"""Patcher that points a charm's ``ops`` dependency at a git source.

Rewrites the charm's pip / Poetry / uv dependency declarations so that
``ops`` — and, when the charm uses them, its optional ``testing`` and
``tracing`` companion packages — are pulled from a git URL/branch
instead of from PyPI. The companion packages live in subdirectories of
the operator monorepo (``ops-scenario`` -> ``testing/``,
``ops-tracing`` -> ``tracing/``).

The patch is applied in a context manager and reversed on exit so the
cache folder stays clean across runs.

This module preserves the substantive behaviour of the original
``charm-analysis/tools/hyrum.py::patch_ops`` while splitting it into
smaller helpers. The string-based rewriting of pyproject.toml is
intentional: the stdlib only reads TOML, and a third-party round-trip
writer would alter the file's formatting (changing diffs in unrelated
places and breaking lockfile assumptions).
"""

from __future__ import annotations

import configparser
import contextlib
import dataclasses
import itertools
import logging
import pathlib
import re
import shlex
import threading
import tomllib
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from typing import Any

import packaging.markers
import packaging.requirements
import packaging.specifiers
import packaging.utils

from hyrum import _tox_config
from hyrum._patchers import _common, base
from hyrum._patchers._common import (
    detect_pyproject_flavour,
    restore,
    run_lock,
    snapshot,
)

logger = logging.getLogger(__name__)


_SPECIFIER_OPERATOR_RE = re.compile(r'\s*(===|==|!=|~=|<=|>=|<|>|=)')
"""Leading PEP 440 comparison operator, if the version pin carries its own.

A lone ``=`` is not a PEP 440 operator, but matching it means ``=2.17.0``
is rejected as the typo it is rather than silently becoming ``===2.17.0``.
"""


# Optional extras on the ``ops`` package map to companion packages that
# also live in the operator monorepo. When a charm asks for one of these
# extras, the companion must be sourced from the same git ref.
_COMPANION_PACKAGES: dict[str, tuple[str, str]] = {
    'testing': ('ops-scenario', 'testing'),
    'tracing': ('ops-tracing', 'tracing'),
}

_SUBDIRECTORY_RE = re.compile(r'[#&]subdirectory=([^&\s]+)')


@dataclasses.dataclass(frozen=True)
class OpsSource:
    """Where to pull ``ops`` from when patching a charm.

    Three source kinds, picked by which fields are set:

    - **git** (default): ``url`` plus optional ``branch`` — pulled via
      PEP 508 ``git+<url>[@branch]`` URLs. Companions come from the
      same ref via ``#subdirectory=<sub>``. Despite the name, ``branch``
      accepts any ref git understands: it is interpolated raw into the
      PEP 508 URL, and rendered as uv/Poetry's ``rev`` key, which takes
      branches, tags and commit SHAs alike.
    - **path**: ``path`` — local operator checkout, expressed as a
      ``file://`` URL. Companions live in subdirectories of that
      checkout, so their subdirectory is joined onto the path.
    - **pypi**: ``version`` — pin ops to a PyPI version. Accepts a bare
      version (``2.17.0``, taken as ``==2.17.0``) or any PEP 440
      specifier set (``>=2,<3``, ``~=2.17``). Companion packages are
      left untouched, since their versioning is independent of ``ops``.
    """

    url: str = 'https://github.com/canonical/operator'
    branch: str | None = None
    version: str | None = None
    path: str | None = None
    poetry_executable: Sequence[str] = dataclasses.field(default_factory=lambda: ('poetry',))
    uv_executable: Sequence[str] = dataclasses.field(default_factory=lambda: ('uv',))
    lock_timeout: int = 600
    auto_python: bool = True
    """If True, run ``poetry lock`` under an interpreter that satisfies the
    charm's declared Python constraint, via ``uv run --python X.Y``.

    Charms commonly declare a ``requires-python`` higher than hyrum's own
    interpreter, which causes ``poetry lock`` to abort with "Current Python
    version (…) is not allowed by the project". Wrapping with ``uv run`` lets
    uv fetch or select a satisfying interpreter on demand.
    """

    def __post_init__(self) -> None:
        if self.version is not None and self.path is not None:
            raise ValueError('OpsSource: set at most one of `version` and `path`')
        if self.version is not None:
            # Fail here rather than several minutes into a run, when a
            # malformed pin surfaces as an opaque ``uv lock`` warning.
            try:
                packaging.specifiers.SpecifierSet(self.specifier)
            except packaging.specifiers.InvalidSpecifier as exc:
                raise ValueError(f'OpsSource: invalid version {self.version!r}: {exc}') from exc

    @property
    def specifier(self) -> str:
        """The ``version`` pin as a PEP 440 specifier set, operator included.

        ``version`` may be a bare version number (``2.17.0``) or a whole
        specifier set (``==2.17.0``, ``>=2,<3``). A bare version is taken
        as an exact pin.
        """
        assert self.version is not None
        if _SPECIFIER_OPERATOR_RE.match(self.version):
            return self.version
        return f'=={self.version}'

    @property
    def kind(self) -> str:
        """Which source kind is in use: ``'git'``, ``'path'``, or ``'pypi'``."""
        if self.version is not None:
            return 'pypi'
        if self.path is not None:
            return 'path'
        return 'git'

    def _source_url(self, *, subdir: str | None = None) -> str:
        if self.kind == 'path':
            # uv ignores ``#subdirectory=`` on a ``file://`` directory URL and
            # builds whatever sits at the root of the path — which is ``ops``,
            # so a companion is rejected for having the wrong metadata name.
            # Point straight at the companion's directory instead.
            return f'file://{self._companion_path(subdir)}'
        url = f'git+{self.url}'
        if self.branch:
            url = f'{url}@{self.branch}'
        if subdir:
            url = f'{url}#subdirectory={subdir}'
        return url

    def _companion_path(self, subdir: str | None) -> str:
        """Absolute path to ``subdir`` within the local operator checkout."""
        assert self.path is not None
        if not subdir:
            return self.path
        return str(pathlib.PurePosixPath(self.path) / subdir)

    def pep508_dep(
        self, name: str, *, extras: Sequence[str] = (), subdir: str | None = None
    ) -> str:
        """Full PEP 508 requirement line for ``name``."""
        extras_str = f'[{",".join(sorted(extras))}]' if extras else ''
        if self.kind == 'pypi':
            return f'{name}{extras_str}{self.specifier}'
        return f'{name}{extras_str} @ {self._source_url(subdir=subdir)}'

    def overrides_companions(self) -> bool:
        """Whether companion packages should be swapped in alongside ops.

        Git/path point at an operator checkout whose companions are URL
        workspace deps and must come from the same ref. PyPI ops resolves
        companions from PyPI normally.
        """
        return self.kind != 'pypi'

    def uv_source_inline(self, *, subdir: str | None = None) -> str:
        """Right-hand side for ``pkg = ...`` in ``[tool.uv.sources]``."""
        if self.kind == 'path':
            # As in _source_url: uv ignores ``subdirectory`` for a path source.
            # ``editable`` matches how the operator repo declares its own
            # companions — as uv workspace members, which are editable — so the
            # hoisted top-level source doesn't conflict with ops's declaration
            # ("conflicting URLs for package `ops-scenario`").
            return f'{{ path = "{self._companion_path(subdir)}", editable = true }}'
        parts = [f'git = "{self.url}"']
        if self.branch:
            parts.append(f'{_common.GIT_REF_KEY} = "{self.branch}"')
        if subdir:
            parts.append(f'subdirectory = "{subdir}"')
        return '{ ' + ', '.join(parts) + ' }'

    def poetry_dep_inline(self, *, extras: Sequence[str] = (), subdir: str | None = None) -> str:
        """Right-hand side for ``pkg = ...`` in ``[tool.poetry.dependencies]``."""
        if self.kind == 'pypi':
            if not extras:
                return f'"{self.specifier}"'
            extras_repr = ', '.join(repr(e) for e in sorted(extras))
            return f'{{ version = "{self.specifier}", extras = [{extras_repr}] }}'
        if self.kind == 'path':
            parts = [f'path = "{self._companion_path(subdir)}"']
        else:
            parts = [f'git = "{self.url}"']
            if self.branch:
                parts.append(f'{_common.GIT_REF_KEY} = "{self.branch}"')
            if subdir:
                parts.append(f'subdirectory = "{subdir}"')
        if extras:
            extras_repr = ', '.join(repr(e) for e in sorted(extras))
            parts.append(f'extras = [{extras_repr}]')
        return '{' + ', '.join(parts) + '}'


@dataclasses.dataclass(frozen=True)
class _ToxPatch:
    """What patching a charm's tox configuration touched."""

    patched: frozenset[pathlib.Path]
    """Resolved paths of the tox config and the requirements files it includes, where changed."""
    declares_ops: bool
    """Whether the tox config declares ops (or a companion), directly or by inclusion."""


class OpsSourcePatcher:
    """Point a charm at a development ``ops`` source for the duration of a run."""

    def __init__(self, ops: OpsSource):
        self.ops = ops

    @contextlib.contextmanager
    def apply(self, repo: pathlib.Path) -> Generator[None, None, None]:
        """Patch ``repo``'s ops dep to ``self.ops``; restore every touched file on exit."""
        requirements = repo / 'requirements.txt'
        pyproject = repo / 'pyproject.toml'

        # The tox ``deps`` go first: many charms declare ops (or just its
        # extras) only there, and whether they do decides what counts as a
        # charm with no ops declaration at all.
        with self._apply_tox(repo) as tox:
            if requirements.exists():
                yield from self._apply_requirements(repo, requirements, tox.patched)
            elif pyproject.exists():
                yield from self._apply_pyproject(repo, pyproject, tox.declares_ops)
            else:
                raise base.PatcherError(f'{repo} has neither requirements.txt nor pyproject.toml')

    @contextlib.contextmanager
    def _apply_tox(self, repo: pathlib.Path) -> Generator[_ToxPatch, None, None]:
        """Patch ops in the tox ``deps``, and in the requirements files they include."""
        config = _tox_config.find(repo)
        if config is None:
            yield _ToxPatch(patched=frozenset(), declares_ops=False)
            return
        original = config.read_text()
        new_text, declares_ops, includes = _patch_tox_config(config, original, self.ops)
        snapshots: dict[pathlib.Path, str | None] = {}
        if new_text != original:
            snapshots[config] = original
        for include in includes:
            text = include.read_text()
            # Only an include that names ops: appending ops to, say, a lint
            # env's requirements would install it where the charm does not.
            if include not in snapshots and _requirements_declare_ops(text):
                snapshots[include] = text
                declares_ops = True
        try:
            if config in snapshots:
                config.write_text(new_text)
            for path in snapshots:
                if path != config:
                    _patch_requirements_file(path, self.ops)
            yield _ToxPatch(
                patched=frozenset(path.resolve() for path in snapshots),
                declares_ops=declares_ops,
            )
        finally:
            for path, original_text in snapshots.items():
                restore(path, original_text)

    def _apply_requirements(
        self,
        repo: pathlib.Path,
        requirements: pathlib.Path,
        already_patched: frozenset[pathlib.Path] = frozenset(),
    ) -> Generator[None, None, None]:
        snapshots: dict[pathlib.Path, str | None] = {}
        # Sibling requirements files often pin ops too; patch them all.
        for path in itertools.chain(
            (requirements,),
            repo.glob('requirements-*.txt'),
            repo.glob('*-requirements.txt'),
            repo.glob('requirements*.in'),
        ):
            if path in snapshots or path.resolve() in already_patched:
                continue
            snapshots[path] = path.read_text()
        try:
            for path in snapshots:
                _patch_requirements_file(path, self.ops)
            yield
        finally:
            for path, original in snapshots.items():
                restore(path, original)

    def _rewrite_pyproject(self, text: str, parsed: dict[str, Any], flavour: str) -> str:
        """Return ``text`` with its ops declarations pointed at ``self.ops``."""
        ops_extras = _collect_pyproject_ops_extras(parsed)
        if flavour == 'uv':
            return _patch_pyproject_uv(text, parsed, self.ops, ops_extras)
        if flavour == 'poetry':
            return _patch_pyproject_poetry(text, parsed, self.ops, ops_extras)
        return _patch_pyproject_pep621(text, self.ops, ops_extras)

    def _patch_path_dependencies(
        self,
        repo: pathlib.Path,
        parsed: dict[str, Any],
        shared: list[pathlib.Path],
    ) -> None:
        """Patch the local projects that ``repo`` depends on by path, recursively.

        A charm that keeps its shared code in an in-repo package (kafka-operator's
        ``common/``, say) gets ops through that package, and patching only the
        charm leaves the package asking for ops from PyPI, so the relock can't
        reconcile the two. Each patched file is appended to ``shared``, and the
        caller hands it back to :data:`_SHARED_PATCHES` when it is done.

        Only projects inside the charm's repository are followed: hyrum didn't
        clone anything outside it, so it has no business writing there.
        """
        root = _repository_root(repo)
        seen = {repo.resolve()}
        pending = _local_path_dependencies(parsed, repo)
        while pending:
            project = pending.pop(0)
            if project in seen:
                continue
            seen.add(project)
            if not project.is_relative_to(root):
                logger.info('not patching %s: it is outside the repository %s', project, root)
                continue
            pyproject = project / 'pyproject.toml'
            # Another charm in the same repository may have this patched
            # already; what it declares is the original, not the patched file.
            text = _SHARED_PATCHES.original(pyproject)
            try:
                dep_parsed = tomllib.loads(text)
            except tomllib.TOMLDecodeError as exc:
                # The charm can't install a project its tools can't parse
                # either, so this is the same skip as a malformed charm.
                raise base.PatcherSkip(
                    base.PatcherSkipReason.MALFORMED_PYPROJECT,
                    f'could not parse {pyproject}: {exc}',
                ) from exc
            # A project without ops can still depend on one that has it.
            pending.extend(_local_path_dependencies(dep_parsed, project))
            if not _pyproject_declares_ops(dep_parsed):
                continue
            # Declaring ops means having a Poetry table or a PEP 621 / 735
            # array, so this is always one of the patchable flavours.
            flavour = detect_pyproject_flavour(dep_parsed, (project / 'uv.lock').exists())
            assert flavour in _PATCHABLE_FLAVOURS, flavour
            _SHARED_PATCHES.acquire(
                pyproject, text, self._rewrite_pyproject(text, dep_parsed, flavour)
            )
            shared.append(pyproject)
            logger.debug('patched path dependency %s', pyproject)

    def _apply_pyproject(
        self, repo: pathlib.Path, pyproject: pathlib.Path, ops_in_tox: bool = False
    ) -> Generator[None, None, None]:
        poetry_lock = repo / 'poetry.lock'
        uv_lock = repo / 'uv.lock'
        snapshots: dict[pathlib.Path, str | None] = {
            pyproject: pyproject.read_text(),
            poetry_lock: snapshot(poetry_lock),
            uv_lock: snapshot(uv_lock),
        }
        shared: list[pathlib.Path] = []

        try:
            parsed = tomllib.loads(snapshots[pyproject] or '')
        except tomllib.TOMLDecodeError as exc:
            raise base.PatcherSkip(
                base.PatcherSkipReason.MALFORMED_PYPROJECT,
                f'could not parse {pyproject}: {exc}',
            ) from exc

        try:
            flavour = detect_pyproject_flavour(parsed, uv_lock.exists())
            original_text = snapshots[pyproject] or ''

            if flavour in _PATCHABLE_FLAVOURS:
                new_text = self._rewrite_pyproject(original_text, parsed, flavour)
            elif ops_in_tox:
                # A pyproject.toml that only holds tool config: the charm
                # declares ops in its tox config, which is already patched.
                new_text = original_text
            else:
                raise base.PatcherError(
                    f'{pyproject} has no recognisable [project] or [tool.poetry] deps'
                )

            pyproject.write_text(new_text)
            # Before the re-lock below, which reads the dependency projects'
            # declarations as well as the charm's own.
            self._patch_path_dependencies(repo, parsed, shared)

            if flavour == 'poetry':
                py_version = _min_python_from_pyproject(parsed) if self.ops.auto_python else None
                base_cmd = (*shlex.split(' '.join(self.ops.poetry_executable)), 'lock')
                run_lock(
                    repo,
                    _wrap_with_uv_python(base_cmd, py_version, self.ops.uv_executable),
                    self.ops.lock_timeout,
                    on_failure_remove=poetry_lock,
                )
            # Only re-lock when uv.lock is checked in; otherwise the charm
            # regenerates it on demand and our re-lock would be wasted work.
            # No ``--python``: the uv lock is universal, so it doesn't need an
            # interpreter pin.
            elif flavour == 'uv' and uv_lock.exists():
                run_lock(
                    repo,
                    (*self.ops.uv_executable, 'lock'),
                    self.ops.lock_timeout,
                )

            yield
        finally:
            try:
                for path, original in snapshots.items():
                    restore(path, original)
            finally:
                # Another charm may still hold these, so a failed restore of
                # this charm's own files mustn't leave them patched for good.
                for path in shared:
                    _SHARED_PATCHES.release(path)


_PATCHABLE_FLAVOURS = frozenset({'uv', 'poetry', 'pep621'})


@dataclasses.dataclass
class _SharedPatch:
    original: str
    patched: str
    holders: int


class _SharedPatches:
    """Patches to files that more than one charm can depend on at once.

    The per-charm lock covers the charm's own directory, and monorepo subcharms
    lock separately so that they can run in parallel. A path dependency they
    share (``common/``) is outside both, so snapshot-and-restore would let the
    second charm take the first's patched file as its original, and the last
    one out would leave it patched in the cache. Instead the first charm to
    arrive snapshots and writes, later ones join it, and the last to leave
    restores.

    This is per process: every charm in a run shares one :class:`OpsSource`,
    so they all write the same content, and a mismatch is an error rather than
    a silent overwrite.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._patches: dict[pathlib.Path, _SharedPatch] = {}

    def original(self, path: pathlib.Path) -> str:
        """Return ``path``'s unpatched content, whether or not it is patched now."""
        with self._lock:
            patch = self._patches.get(path.resolve())
            return patch.original if patch is not None else path.read_text()

    def acquire(self, path: pathlib.Path, original: str, patched: str) -> None:
        """Make sure ``path`` holds ``patched`` until a matching :meth:`release`."""
        key = path.resolve()
        with self._lock:
            patch = self._patches.get(key)
            if patch is None:
                path.write_text(patched)
                self._patches[key] = _SharedPatch(original, patched, holders=1)
                return
            if patch.original != original or patch.patched != patched:
                raise base.PatcherError(
                    f'{path} is already patched to a different ops source by another charm'
                )
            patch.holders += 1

    def release(self, path: pathlib.Path) -> None:
        """Drop one hold on ``path``, restoring it when the last one goes."""
        key = path.resolve()
        with self._lock:
            patch = self._patches[key]
            patch.holders -= 1
            if patch.holders == 0:
                del self._patches[key]
                restore(path, patch.original)


_SHARED_PATCHES = _SharedPatches()


def _repository_root(charm: pathlib.Path) -> pathlib.Path:
    """The root of the git checkout that holds ``charm``.

    A charm can sit in a subdirectory of a monorepo, and its path dependencies
    can point at a sibling (``path = "../common"``), so the charm's own
    directory is too narrow a boundary. Without a ``.git`` (a file, for a
    worktree or submodule) anywhere above it, the charm directory is the only
    boundary there is.
    """
    charm = charm.resolve()
    for directory in (charm, *charm.parents):
        if (directory / '.git').exists():
            return directory
    return charm


def _path_sources(spec: Any, project_dir: pathlib.Path) -> list[pathlib.Path]:
    """The ``path`` entries of a Poetry dependency or uv source specification.

    Both tools allow a list of specifications, one per marker or platform.
    Each path is relative to ``project_dir``.
    """
    specs: list[Any] = spec if isinstance(spec, list) else [spec]
    return [
        project_dir / item['path']
        for item in specs
        if isinstance(item, dict) and isinstance(item.get('path'), str)
    ]


def _local_path_dependencies(
    parsed: dict[str, Any], project_dir: pathlib.Path
) -> list[pathlib.Path]:
    """The local projects that a pyproject depends on by path.

    These are Poetry ``path`` dependencies and ``[tool.uv.sources]`` ``path``
    entries that name a directory holding a ``pyproject.toml``, and the members
    of a ``[tool.uv.workspace]`` the pyproject is the root of. A path to a
    wheel or an sdist is a built artefact rather than something to patch.
    """
    tool: Any = parsed.get('tool', {})
    poetry: Any = tool.get('poetry', {}) if isinstance(tool, dict) else {}
    # Each table maps a package name to its specification, which may be a
    # local ``path``. A table the pyproject doesn't have is ``None``.
    dependency_tables: list[Any] = []
    if isinstance(poetry, dict):
        dependency_tables.extend(poetry.get(key) for key in ('dependencies', 'dev-dependencies'))
        groups: Any = poetry.get('group', {})
        if isinstance(groups, dict):
            dependency_tables.extend(
                group.get('dependencies') for group in groups.values() if isinstance(group, dict)
            )
    uv: Any = tool.get('uv', {}) if isinstance(tool, dict) else {}
    if isinstance(uv, dict):
        dependency_tables.append(uv.get('sources'))

    candidates: list[pathlib.Path] = []
    for table in dependency_tables:
        if not isinstance(table, dict):
            continue
        for spec in table.values():
            candidates.extend(_path_sources(spec, project_dir))
    if isinstance(uv, dict):
        candidates.extend(_uv_workspace_members(uv.get('workspace'), project_dir))

    found: list[pathlib.Path] = []
    for candidate in candidates:
        path = candidate.resolve()
        if (path / 'pyproject.toml').is_file() and path not in found:
            found.append(path)
    return found


def _uv_workspace_members(workspace: Any, root: pathlib.Path) -> list[pathlib.Path]:
    """The member directories of a ``[tool.uv.workspace]`` table rooted at ``root``.

    A workspace member is depended on with ``{ workspace = true }`` rather than
    a ``path``, but ``uv lock`` at the root resolves every member's
    declarations, so each one is as much a path dependency as a ``path`` entry.
    ``members`` and ``exclude`` are globs relative to the root.
    """
    if not isinstance(workspace, dict):
        return []

    def expand(key: str) -> list[pathlib.Path]:
        patterns: Any = workspace.get(key, [])
        if not isinstance(patterns, list):
            return []
        return [
            match.resolve()
            for pattern in patterns
            if isinstance(pattern, str)
            for match in sorted(root.glob(pattern))
            if match.is_dir()
        ]

    excluded = set(expand('exclude'))
    return [member for member in expand('members') if member not in excluded]


def _pyproject_declares_ops(parsed: dict[str, Any]) -> bool:
    """Does the pyproject declare ``ops`` or one of its companions anywhere?

    Raises :class:`~hyrum._patchers.base.PatcherSkip` for a malformed
    dependency table, as it would for the charm's own pyproject: the relock
    would fail on it anyway.
    """
    names = ('ops', *(pkg for pkg, _ in _COMPANION_PACKAGES.values()))
    return any(_common.pkg_is_declared(parsed, name) for name in names)


def _ops_extras_from_pep508_line(line: str) -> set[str]:
    try:
        req = packaging.requirements.Requirement(line)
    except packaging.requirements.InvalidRequirement:
        return set()
    if req.name != 'ops':
        return set()
    return set(req.extras)


def _patch_requirements_file(path: pathlib.Path, ops: OpsSource) -> None:
    """Rewrite a pip-style requirements file in place.

    Removes any existing ``ops`` line, retains any other git-source
    line, and appends ``ops`` (with discovered extras) from ``ops``'s
    git URL. Companion packages for active extras are also appended.
    """
    original_lines = path.read_text().splitlines()
    kept: list[str] = []
    ops_extras: set[str] = set()

    for raw in original_lines:
        line = raw.split('#', 1)[0].strip()
        if not line or line.startswith('--hash'):
            kept.append(raw)
            continue
        if line.startswith('git+https://github.com/canonical/operator'):
            # Already an ops git source — drop; we'll re-add ours below.
            continue
        if line.startswith('git+https://'):
            kept.append(raw)
            continue
        if line.startswith('-r '):
            # Recursive includes: leave alone; the loop driver patches each
            # requirements*.txt sibling, so transitively-included files
            # are handled when they are themselves enumerated.
            kept.append(raw)
            continue
        try:
            req = packaging.requirements.Requirement(line)
        except packaging.requirements.InvalidRequirement:
            kept.append(raw)
            continue
        if req.name == 'ops':
            ops_extras.update(req.extras)
            continue
        # Drop companion packages only when we'll re-add them from the
        # patched source below; for PyPI mode they resolve normally.
        if ops.overrides_companions() and req.name in {
            pkg for pkg, _ in _COMPANION_PACKAGES.values()
        }:
            continue
        kept.append(raw)

    kept.append(ops.pep508_dep('ops', extras=sorted(ops_extras)))
    if ops.overrides_companions():
        for extra, (pkg, subdir) in _COMPANION_PACKAGES.items():
            if extra in ops_extras:
                kept.append(ops.pep508_dep(pkg, subdir=subdir))

    path.write_text('\n'.join(kept) + '\n')


def _requirement_names_ops(line: str) -> str | None:
    """Which of ``ops`` and its companions a requirement line declares, if any.

    The operator repo's own git URL, with no PEP 508 name in front of it, is
    taken to be ``ops``: that is the package at its root. With a
    ``subdirectory`` fragment, it is the companion that lives there, or
    nothing if no companion does.
    """
    if line.startswith('git+https://github.com/canonical/operator'):
        subdir = _SUBDIRECTORY_RE.search(line)
        if subdir is None:
            return 'ops'
        return next(
            (pkg for pkg, sub in _COMPANION_PACKAGES.values() if sub == subdir.group(1)),
            None,
        )
    try:
        req = packaging.requirements.Requirement(line)
    except packaging.requirements.InvalidRequirement:
        return None
    companions = {pkg for pkg, _ in _COMPANION_PACKAGES.values()}
    if req.name == 'ops' or req.name in companions:
        return req.name
    return None


def _requirements_declare_ops(text: str) -> bool:
    """Does a requirements file declare ``ops`` or one of its companions?"""
    return any(
        _requirement_names_ops(raw.split('#', 1)[0].strip()) is not None
        for raw in text.splitlines()
    )


_INI_SECTION_RE = re.compile(r'^\[([^\]]+)\]\s*$')
_INI_KEY_RE = re.compile(r'^(?P<key>[^\s=:#;][^=:]*?)\s*[=:]\s*(?P<value>.*)$')

_TOX_FACTOR_RE = re.compile(
    r"""
    ^ (?P<factors> [\w.*?!{},-]+ (?: \s*,\s* [\w.*?!{},-]+ )* )  # e.g. lint, py3{10,11}-unit
    \s* : (?: \s+ | $ )   # tox only takes the colon as a factor marker before a space
    """,
    re.VERBOSE,
)
_TOX_COMMENT_RE = re.compile(r'\s*(?<!\\)#.*')
"""A comment in a tox.ini value: tox strips any unescaped ``#``, not only ``' #'``."""

_TOX_INCLUDE_RE = re.compile(r'^(?:-r|--requirement)(?:\s*=\s*|\s*)(?P<path>\S+)$')


def _patch_tox_ini(
    original: str, ops: OpsSource, escape: Callable[[str], str] | None = None
) -> tuple[str, bool, list[str]]:
    """Point the ops lines in every ``deps`` of a ``tox.ini`` at ``ops``.

    A ``deps`` entry that declares ``ops`` is rewritten in place, keeping its
    extras and any tox factor prefix (``unit: ops[testing]``), and is followed
    by the companions those extras pull in, unless the same ``deps`` declares
    them itself. Without the companions, pip resolves ``ops[testing]`` from
    the patched source and then looks on PyPI for the development version of
    ``ops-scenario`` that it pins.

    ``escape`` is applied to each requirement written, in place of
    :func:`_tox_escape`.

    Returns the new text, whether ``ops`` or a companion is declared at all,
    and the raw paths of the requirements files that the ``deps`` include.
    """
    escape = escape or _tox_escape
    out: list[str] = []
    includes: list[str] = []
    declares_ops = False
    in_deps = False
    # Companions to add after the ops line, keyed by the line's position in
    # ``out``; added once the block is complete, so that a companion the
    # charm declares further down is rewritten rather than repeated.
    pending: list[tuple[int, str, set[str]]] = []
    declared: set[str] = set()

    def flush() -> None:
        for index, lead, extras in reversed(pending):
            added = [
                f'{lead}{escape(ops.pep508_dep(pkg, subdir=subdir))}\n'
                for extra, (pkg, subdir) in _COMPANION_PACKAGES.items()
                if extra in extras and pkg not in declared
            ]
            out[index + 1 : index + 1] = added
        pending.clear()
        declared.clear()

    for raw in original.splitlines(keepends=True):
        stripped = raw.strip()
        if _INI_SECTION_RE.match(raw):
            flush()
            in_deps = False
            out.append(raw)
            continue
        if raw[:1] not in ('', ' ', '\t') and not stripped.startswith(('#', ';')):
            # Not indented, so not a continuation: a new key.
            flush()
            key = _INI_KEY_RE.match(raw)
            in_deps = key is not None and key.group('key').strip() == 'deps'
            if key is None or not in_deps:
                out.append(raw)
                continue
            value = key.group('value')
            lead = raw[: key.start('value')]
            continuation = '    '
        elif in_deps and stripped and not stripped.startswith(('#', ';')):
            value = raw.strip()
            lead = raw[: len(raw) - len(raw.lstrip())]
            continuation = lead
        else:
            out.append(raw)
            continue

        factors = _TOX_FACTOR_RE.match(value)
        prefix = factors.group(0) if factors else ''
        entry = _TOX_COMMENT_RE.sub('', value[len(prefix) :]).replace('\\#', '#').strip()
        include = _TOX_INCLUDE_RE.match(entry)
        if include:
            includes.append(include.group('path'))
        name = _requirement_names_ops(entry)
        if name is None:
            out.append(raw)
            continue
        declares_ops = True
        if name == 'ops':
            extras = _ops_extras_from_pep508_line(entry)
            dep = ops.pep508_dep('ops', extras=sorted(extras))
            out.append(f'{lead}{prefix}{escape(dep)}\n')
            if ops.overrides_companions():
                pending.append((len(out) - 1, f'{continuation}{prefix}', extras))
            continue
        if not ops.overrides_companions():
            out.append(raw)
            continue
        declared.add(name)
        subdir = next(sub for pkg, sub in _COMPANION_PACKAGES.values() if pkg == name)
        out.append(f'{lead}{prefix}{escape(ops.pep508_dep(name, subdir=subdir))}\n')
    flush()
    return ''.join(out), declares_ops, includes


def _tox_escape(dep: str) -> str:
    """Escape ``#`` so tox does not strip a ``#subdirectory=`` URL fragment."""
    return dep.replace('#', '\\#')


_TOX_SUBSTITUTION_RE = re.compile(
    r"""
    \{ (?:
        \[ (?P<section> [^\]]+ ) \] (?P<key> [^{}]+ )  # a reference: {[vars]reqs_path}
        | (?P<name> [^{}]* )                            # a name: {toxinidir}, {/}
    ) \}
    """,
    re.VERBOSE,
)


def _resolve_tox_includes(
    raw_paths: Sequence[str], repo: pathlib.Path, tox_text: str
) -> list[pathlib.Path]:
    """Resolve the ``-r`` paths of tox ``deps`` to requirements files in ``repo``.

    Handles the substitutions charms use in these paths: ``{toxinidir}``,
    ``{tox_root}``, and ``{[section]key}`` references. A path with any other
    substitution, or that does not lead to a file inside ``repo``, is skipped.
    """
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(tox_text)
    except configparser.Error:
        # Use an empty parser rather than a partly read one, so that no
        # ``{[section]key}`` reference resolves and those includes are skipped.
        parser = configparser.ConfigParser(interpolation=None)

    def substitute(match: re.Match[str]) -> str:
        if match.group('name') in ('toxinidir', 'tox_root'):
            return str(repo)
        if match.group('name') == '/':
            return '/'
        section, key = match.group('section'), match.group('key')
        if section and parser.has_option(section, key):
            return parser.get(section, key).strip()
        return match.group(0)

    resolved: list[pathlib.Path] = []
    root = repo.resolve()
    for raw in raw_paths:
        text = raw
        for _ in range(10):
            substituted = _TOX_SUBSTITUTION_RE.sub(substitute, text)
            if substituted == text:
                break
            text = substituted
        if '{' in text:
            logger.debug('cannot resolve tox include %r in %s', raw, repo)
            continue
        path = (repo / text).resolve()
        if path.is_file() and path.is_relative_to(root) and path not in resolved:
            resolved.append(path)
    return resolved


def _patch_tox_config(
    path: pathlib.Path, original: str, ops: OpsSource
) -> tuple[str, bool, list[pathlib.Path]]:
    """Point the ops entries in the ``deps`` of a charm's tox config at ``ops``.

    ``path`` is the file :func:`hyrum._tox_config.find` returns. Returns the
    new text, whether ``ops`` or a companion is declared at all, and the
    requirements files that the ``deps`` include.
    """
    if path.name == 'tox.ini':
        new_text, declares_ops, includes = _patch_tox_ini(original, ops)
        return new_text, declares_ops, _resolve_tox_includes(includes, path.parent, original)
    try:
        parsed = tomllib.loads(original)
    except tomllib.TOMLDecodeError as exc:
        raise base.PatcherError(f'could not parse {path}: {exc}') from exc
    if path.name == 'tox.toml':
        new_text, declares_ops, includes = _patch_tox_toml(original, parsed, ops)
        ini = ''
    elif set(config := parsed['tool']['tox']) - {'legacy_tox_ini'}:
        # tox reads [tool.tox] as TOML if it has anything else in it.
        new_text, declares_ops, includes = _patch_tox_toml(original, config, ops, 'tool.tox.')
        ini = ''
    else:
        ini = config['legacy_tox_ini']
        new_text, declares_ops, includes = _patch_legacy_tox_ini(original, ini, ops)
    # ``{[section]key}`` references in the include paths are looked up in ``ini``.
    return new_text, declares_ops, _resolve_tox_includes(includes, path.parent, ini)


_TOX_DEPS_OPENER_RE = re.compile(r'\s*deps\s*=\s*\[')


def _patch_tox_toml(
    original: str, config: dict[str, Any], ops: OpsSource, prefix: str = ''
) -> tuple[str, bool, list[str]]:
    """Point the ops entries in every ``deps`` of a TOML tox config at ``ops``.

    ``config`` is the tox table, parsed: the whole of a ``tox.toml``, or the
    ``[tool.tox]`` of a ``pyproject.toml``, in which case ``prefix`` is
    ``tool.tox.``. Each entry is rewritten in place, as in a PEP 621 array.
    As in a ``tox.ini``, the companions that the ops extras pull in are added
    to the same ``deps``, unless it declares them. Only the arrays under a
    table header (``[env.unit]``) are patched, not ones in dotted keys or
    inline tables.

    Returns the new text, whether ``ops`` or a companion is declared at all,
    and the raw paths of the requirements files that the ``deps`` include.
    """

    def opens_deps(section: str, raw: str) -> bool:
        env = section == f'{prefix}env_run_base' or section.startswith(f'{prefix}env.')
        return env and _TOX_DEPS_OPENER_RE.match(raw) is not None

    text = _rewrite_pep508_ops_strings(original, ops, opens_deps)
    envs: Any = config.get('env', {})
    tables = [('env_run_base', config.get('env_run_base'))]
    if isinstance(envs, dict):
        tables.extend((f'env.{name}', table) for name, table in envs.items())
    declares_ops = False
    includes: list[str] = []
    for name, table in tables:
        deps: Any = table.get('deps') if isinstance(table, dict) else None
        if not isinstance(deps, list):
            continue
        declared: set[str] = set()
        extras: set[str] = set()
        for entry in (d.strip() for d in deps if isinstance(d, str)):
            if include := _TOX_INCLUDE_RE.match(entry):
                includes.append(include.group('path'))
            if (pkg := _requirement_names_ops(entry)) is not None:
                declared.add(pkg)
                extras |= _ops_extras_from_pep508_line(entry)
        declares_ops = declares_ops or bool(declared)
        companions = [
            ops.pep508_dep(pkg, subdir=subdir)
            for extra, (pkg, subdir) in _COMPANION_PACKAGES.items()
            if extra in extras and pkg not in declared
        ]
        if companions and ops.overrides_companions():
            text = _prepend_to_array(text, f'{prefix}{name}', 'deps', companions)
    return text, declares_ops, includes


_LEGACY_TOX_INI_RE = re.compile(
    r"""
    ^[ \t]* legacy_tox_ini \s* = \s* (?P<quote> \"\"\" | ''' ) \n?
    (?P<body> .*? ) (?P=quote)
    """,
    re.MULTILINE | re.DOTALL | re.VERBOSE,
)


def _toml_basic_escape(dep: str) -> str:
    """Escape a ``tox.ini`` requirement for a TOML basic string, where a backslash escapes."""
    return _tox_escape(dep).replace('\\', '\\\\')


def _patch_legacy_tox_ini(original: str, ini: str, ops: OpsSource) -> tuple[str, bool, list[str]]:
    """Point the ops lines in the ``legacy_tox_ini`` string of a ``pyproject.toml`` at ``ops``.

    ``ini`` is the string's value. It is patched as a ``tox.ini``, where it is
    in ``original``, so that the rest of the file is left as it was. A charm
    that declares ops in a string written some other way is a patcher error,
    rather than a run against ops from PyPI.
    """
    match = _LEGACY_TOX_INI_RE.search(original)
    if match is None:
        _, declares_ops, includes = _patch_tox_ini(ini, ops)
        if declares_ops:
            raise base.PatcherError('cannot find the legacy_tox_ini string that declares ops')
        return original, False, includes
    escape = _tox_escape if match.group('quote') == "'''" else _toml_basic_escape
    body, declares_ops, includes = _patch_tox_ini(match.group('body'), ops, escape)
    return (
        original[: match.start('body')] + body + original[match.end('body') :],
        declares_ops,
        includes,
    )


def _collect_pyproject_ops_extras(data: dict[str, Any]) -> set[str]:
    extras: set[str] = set()

    # tomllib returns nested Any; cast each step to a typed view so we can
    # destructure without lighting up pyright-strict.
    poetry: dict[str, Any] = data.get('tool', {}).get('poetry', {})
    for section in ('dependencies', 'dev-dependencies'):
        deps: Any = poetry.get(section, {})
        if isinstance(deps, dict):
            dep: Any = deps.get('ops')
            if isinstance(dep, dict) and 'extras' in dep:
                extras.update(str(e) for e in dep['extras'])
    for group in poetry.get('group', {}).values():
        group_deps: Any = group.get('dependencies', {})
        if isinstance(group_deps, dict):
            dep = group_deps.get('ops')
            if isinstance(dep, dict) and 'extras' in dep:
                extras.update(str(e) for e in dep['extras'])

    project: dict[str, Any] = data.get('project', {})
    for dep_str in project.get('dependencies', []):
        extras.update(_ops_extras_from_pep508_line(str(dep_str)))
    for opts in project.get('optional-dependencies', {}).values():
        for dep_str in opts:
            extras.update(_ops_extras_from_pep508_line(str(dep_str)))

    # PEP 735 [dependency-groups]: same shape as optional-dependencies but at
    # top-level. Used by uv-managed charms that don't put deps under [project].
    dep_groups: Any = data.get('dependency-groups', {})
    if isinstance(dep_groups, dict):
        for group_value in dep_groups.values():
            if isinstance(group_value, list):
                for dep_str in group_value:
                    extras.update(_ops_extras_from_pep508_line(str(dep_str)))

    return extras


_OPS_LINE_RE = re.compile(r'^ops\s*=')


def _is_top_level_ops_dep_line(stripped: str) -> bool:
    """Heuristic: does this stripped line declare ``ops`` as a dep?"""
    if stripped == 'ops':
        return True
    for prefix in ('ops ', 'ops=', 'ops>', 'ops<', 'ops~', 'ops['):
        if stripped.startswith(prefix):
            return True
    return bool(_OPS_LINE_RE.match(stripped))


def _strip_ops_declarations(
    original: str, in_section: Callable[[str], bool] | None = None
) -> tuple[str, list[str]]:
    """Remove explicit ``ops`` declarations from pyproject.toml text.

    String-level edit; intentionally conservative (lines that mention
    ``ops`` in unrelated ways — table headers, etc. — are left alone).
    If ``in_section`` is given, only tables it accepts are touched.

    Returns the stripped text along with the names of the TOML tables the
    declarations came out of, in file order and without duplicates, so the
    caller can put the patched declaration back where it found the
    original rather than assuming the base dependency table.
    """
    out_lines: list[str] = []
    sections: list[str] = []
    section = ''
    for raw in original.splitlines(keepends=True):
        header = _SECTION_HEADER_RE.match(raw)
        if header:
            section = header.group(1).strip()
            out_lines.append(raw)
            continue
        stripped = raw.split('#', 1)[0].strip().strip('"').strip("'")
        if (in_section is None or in_section(section)) and _is_top_level_ops_dep_line(stripped):
            if section not in sections:
                sections.append(section)
            continue
        out_lines.append(raw)
    return ''.join(out_lines), sections


_POETRY_GROUP_DEPS_RE = re.compile(
    r"""
    ^ tool\.poetry\.group\.
    (?: "[^"]*" | '[^']*' | [^.]+ )  # the group name, which may be quoted
    \.dependencies $
    """,
    re.VERBOSE,
)


def _is_poetry_dep_section(section: str) -> bool:
    """Is ``section`` a table Poetry reads dependencies out of?"""
    return section in ('tool.poetry.dependencies', 'tool.poetry.dev-dependencies') or bool(
        _POETRY_GROUP_DEPS_RE.match(section)
    )


def _inject_after_sections(content: str, blocks: Mapping[str, str]) -> str:
    """Insert each table's block immediately after its ``[section]`` header."""
    out_lines: list[str] = []
    for raw in content.splitlines(keepends=True):
        header = _SECTION_HEADER_RE.match(raw)
        block = blocks.get(header.group(1).strip()) if header else None
        if block and not raw.endswith('\n'):
            raw += '\n'
        out_lines.append(raw)
        if block:
            out_lines.append(block)
    return ''.join(out_lines)


def _has_section(content: str, name: str) -> bool:
    """Is there a ``[name]`` table header in ``content``?"""
    return any(
        (header := _SECTION_HEADER_RE.match(raw)) and header.group(1).strip() == name
        for raw in content.splitlines()
    )


def _line_declares_poetry_pkg(stripped: str, pkg_name: str, pep_re: re.Pattern[str]) -> bool:
    return (
        stripped == pkg_name
        or stripped.startswith(f'{pkg_name} ')
        or stripped.startswith(f'{pkg_name}=')
        or bool(pep_re.match(stripped))
    )


_UV_OPS_KEY_RE = re.compile(r'^(ops|ops-scenario|ops-tracing)\s*=')

_UV_SOURCES = 'tool.uv.sources'
_UV_CONFIG_SETTINGS_PACKAGE = 'tool.uv.config-settings-package'


def _strip_uv_table_ops_entries(text: str, section_name: str = _UV_SOURCES) -> str:
    """Remove ``ops``/``ops-scenario``/``ops-tracing`` entries from a ``[tool.uv.*]`` table.

    Makes :func:`_patch_pyproject_uv` idempotent. If a previous run (or a sibling
    process sharing the charm cache) has left ``ops = { git = … }`` lines behind,
    scrub them so that patching doesn't produce duplicate TOML keys.
    """
    out_lines: list[str] = []
    section = ''
    for raw in text.splitlines(keepends=True):
        header = _SECTION_HEADER_RE.match(raw)
        if header:
            section = header.group(1).strip()
            out_lines.append(raw)
            continue
        if section == section_name:
            stripped = raw.split('#', 1)[0].strip()
            if _UV_OPS_KEY_RE.match(stripped):
                continue
        out_lines.append(raw)
    return ''.join(out_lines)


def _strip_companion_declarations(content: str, pkg_name: str) -> tuple[str, list[str]]:
    """Remove ``pkg_name`` declarations from Poetry tables, and report which.

    Same contract as :func:`_strip_ops_declarations`: the companion goes back
    where the charm had it, which is not always where ``ops`` is. A charm that
    keeps ``ops-scenario`` in its unit group and ``ops`` in the base table
    would otherwise have the companion written into the base table as well,
    supplying a dependency the charm never declared there.
    """
    out_lines: list[str] = []
    sections: list[str] = []
    section = ''
    pep_re = re.compile(rf'^{re.escape(pkg_name)}\s*=')
    for raw in content.splitlines(keepends=True):
        header = _SECTION_HEADER_RE.match(raw)
        if header:
            section = header.group(1).strip()
            out_lines.append(raw)
            continue
        stripped = raw.split('#', 1)[0].strip().strip('"').strip("'")
        if _is_poetry_dep_section(section) and _line_declares_poetry_pkg(
            stripped, pkg_name, pep_re
        ):
            if section not in sections:
                sections.append(section)
            continue
        out_lines.append(raw)
    return ''.join(out_lines), sections


# Match quoted PEP 508 ops entries inside TOML arrays. The trailing lookahead
# constrains the match to a spot where TOML actually expects an array element
# — closing quote followed by a comma or array-close — so config values that
# just happen to be ``"ops"`` (like ``keywords = ["ops"]``) are skipped unless
# we're already inside a dep section.
_OPS_PEP508_RE = re.compile(
    r"""
    "               # opening quote of the array element
    \s* ops         # the package name (TOML allows leading whitespace in the string)
    (?![\w-])       # not followed by a name char: excludes ops-scenario, ops_helper, ...
    (\[[^\]"]*\])?  # capture the optional extras, e.g. [testing]
    [^"]*           # rest of the spec: version, marker, URL, ...
    "               # closing quote
    (?= \s* (?: [,\]\#] | $ ) )  # array-element context: a comma, closing bracket,
                                 # comment, or line end follows
    """,
    re.VERBOSE,
)
_OPS_SCENARIO_PEP508_RE = re.compile(
    r"""
    "  \s* ops-scenario (?![\w-])  # the package name, not a longer namesake
    [^"]*  "                       # rest of the spec, then closing quote
    (?= \s* (?: [,\]\#] | $ ) )    # array-element context
    """,
    re.VERBOSE,
)
_OPS_TRACING_PEP508_RE = re.compile(
    r"""
    "  \s* ops-tracing (?![\w-])
    [^"]*  "
    (?= \s* (?: [,\]\#] | $ ) )
    """,
    re.VERBOSE,
)

_SECTION_HEADER_RE = re.compile(r'^\s*\[([^\]]+)\]\s*$')
_DEPS_ARRAY_OPENER_RE = re.compile(r'\s*dependencies\s*=\s*\[')
_NAMED_ARRAY_OPENER_RE = re.compile(r'\s*[A-Za-z_][\w-]*\s*=\s*\[')


def _marker_text(marker: packaging.markers.Marker) -> str:
    """Render ``marker`` for a TOML basic string.

    ``packaging`` normalises marker values to double quotes, which would end
    the TOML string the requirement is written into.
    """
    return str(marker).replace('"', "'")


def _entry_marker(quoted: str) -> str | None:
    """The environment marker of a quoted PEP 508 array element, if it has one."""
    entry = quoted.strip().strip('"')
    try:
        marker = packaging.requirements.Requirement(entry).marker
    except packaging.requirements.InvalidRequirement:
        # Not ours to judge: keep whatever follows the separator, as uv will.
        _, sep, rest = entry.partition(';')
        return (rest.strip() or None) if sep else None
    return _marker_text(marker) if marker is not None else None


def _with_marker(dep: str, marker: str | None) -> str:
    """Append ``marker`` to a PEP 508 requirement.

    The space before the separator is required after a URL, where a bare
    ``;`` would be read as part of the URL; it is also valid after a version.
    """
    return f'{dep} ; {marker}' if marker else dep


def _ops_marker(entries: object) -> tuple[bool, str | None]:
    """Whether a dependency array declares ops, and the marker the ops entries share.

    An array may declare ops more than once, for example a different pin per
    Python version. The companions are needed wherever any of those entries
    applies, so the markers are combined with ``or``; an unconditional entry
    makes the whole thing unconditional.
    """
    if not isinstance(entries, list):
        return False, None
    markers: list[str | None] = []
    for entry in entries:
        if not isinstance(entry, str):
            continue
        try:
            req = packaging.requirements.Requirement(entry)
        except packaging.requirements.InvalidRequirement:
            continue
        if req.name == 'ops':
            markers.append(_marker_text(req.marker) if req.marker is not None else None)
    if not markers:
        return False, None
    if None in markers:
        return True, None
    unique = list(dict.fromkeys(m for m in markers if m is not None))
    if len(unique) == 1:
        return True, unique[0]
    return True, ' or '.join(f'({m})' for m in unique)


def _prepend_to_array(text: str, section: str, array: str, entries: Sequence[str]) -> str:
    """Insert ``entries`` at the start of the ``array`` array in ``[section]``.

    Matching on the section as well as the array name matters because the
    same name is often used for an extra and for a dependency group (``unit``,
    say), and the companions belong only in the one that declares ops.
    """
    opener = re.compile(rf'^\s*{re.escape(array)}\s*=\s*\[')
    current = ''
    out: list[str] = []
    done = False
    for raw in text.splitlines(keepends=True):
        header = _SECTION_HEADER_RE.match(raw)
        if header:
            current = header.group(1).strip()
        elif not done and current == section and (match := opener.match(raw)):
            joined = ', '.join(f'"{entry}"' for entry in entries)
            raw = f'{raw[: match.end()]}\n    {joined},{raw[match.end() :]}'
            done = True
        out.append(raw)
    return ''.join(out)


def _opens_pep621_dep_array(section: str, raw: str) -> bool:
    """Does ``raw`` open a PEP 621 or PEP 735 dependency array in ``[section]``?"""
    # Under [project] only ``dependencies = [`` qualifies; under opt-deps /
    # dep-groups any ``name = [`` is a dep array by structure.
    if section == 'project':
        return _DEPS_ARRAY_OPENER_RE.match(raw) is not None
    opt_or_group = (
        section == 'project.optional-dependencies'
        or section.startswith('project.optional-dependencies.')
        or section == 'dependency-groups'
        or section.startswith('dependency-groups.')
    )
    return opt_or_group and _NAMED_ARRAY_OPENER_RE.match(raw) is not None


def _rewrite_pep508_ops_strings(
    text: str,
    ops: OpsSource,
    is_dep_array_opener: Callable[[str, str], bool] = _opens_pep621_dep_array,
) -> str:
    """Rewrite quoted PEP 508 ops entries in-place to point at the git source.

    Targets ``"ops..."`` / ``"ops-scenario..."`` / ``"ops-tracing..."``
    strings inside sections that hold dep arrays — by default ``[project]``
    ``dependencies``, ``[project.optional-dependencies]``, and
    ``[dependency-groups]``; otherwise, the arrays opened by the lines for
    which ``is_dep_array_opener(section, line)`` is true. Other quoted
    ops-mentions (e.g. ``keywords = ["ops"]``, ``description = "ops charm"``)
    are left alone. The companions are left alone too when ``ops`` is from
    PyPI, since their versioning is independent of ``ops``.
    """
    companions = ops.overrides_companions()

    def repl_ops(match: re.Match[str]) -> str:
        raw_extras = match.group(1) or ''
        extras = [e.strip() for e in raw_extras.strip('[]').split(',') if e.strip()]
        dep = ops.pep508_dep('ops', extras=extras)
        return f'"{_with_marker(dep, _entry_marker(match.group(0)))}"'

    def repl_scenario(match: re.Match[str]) -> str:
        dep = ops.pep508_dep('ops-scenario', subdir='testing')
        return f'"{_with_marker(dep, _entry_marker(match.group(0)))}"'

    def repl_tracing(match: re.Match[str]) -> str:
        dep = ops.pep508_dep('ops-tracing', subdir='tracing')
        return f'"{_with_marker(dep, _entry_marker(match.group(0)))}"'

    section = ''
    bracket_depth = 0
    in_dep_array = False
    out_lines: list[str] = []

    for raw in text.splitlines(keepends=True):
        header = _SECTION_HEADER_RE.match(raw)
        if header:
            section = header.group(1).strip()
            bracket_depth = 0
            in_dep_array = False
            out_lines.append(raw)
            continue

        # Detect the start of a dep array on this line.
        opens_dep_array = bracket_depth == 0 and is_dep_array_opener(section, raw)

        line_in_dep_array = in_dep_array or opens_dep_array
        if line_in_dep_array:
            raw = _OPS_PEP508_RE.sub(repl_ops, raw)
            if companions:
                raw = _OPS_SCENARIO_PEP508_RE.sub(repl_scenario, raw)
                raw = _OPS_TRACING_PEP508_RE.sub(repl_tracing, raw)

        # Update bracket depth from the (possibly rewritten) line.
        opens = raw.count('[')
        closes = raw.count(']')
        bracket_depth = max(0, bracket_depth + opens - closes)
        if opens_dep_array and bracket_depth > 0:
            in_dep_array = True
        if bracket_depth == 0:
            in_dep_array = False

        out_lines.append(raw)
    return ''.join(out_lines)


def _patch_pyproject_pep621(original: str, ops: OpsSource, ops_extras: set[str]) -> str:
    """Patch a PEP 621 pyproject (non-uv).

    Handles deps in any of the standard PEP 621 / PEP 735 locations:
    ``[project.dependencies]``, ``[project.optional-dependencies]``, and
    ``[dependency-groups]``. Each ``"ops..."`` PEP 508 string in those
    arrays is replaced in-place with the git-source form; the
    surrounding extras (e.g. ``[testing]``) are preserved.
    """
    out = _rewrite_pep508_ops_strings(original, ops)
    # If the rewrite didn't touch anything but ops *should* be present
    # (callers told us the charm uses ops, via discovered extras or by the
    # mere fact we're here), fall back to injecting a top-level dep so the
    # tox run picks ours up. This preserves prior behaviour for charms with
    # ``dependencies = [\n  "ops",\n  ...]`` where the literal string never
    # appeared because the line was something like ``"ops>=2.10",`` — the
    # rewriter handles that natively, so this fallback is mainly for empty
    # / unusual layouts.
    if out == original:
        ops_pep508 = ops.pep508_dep('ops', extras=sorted(ops_extras))
        out = out.replace(
            'dependencies = [',
            f'dependencies = [\n  "{ops_pep508}",',
            1,
        )
    return out


def _ops_bearing_dep_group_names(parsed: dict[str, Any]) -> list[str]:
    """Names of PEP 735 ``[dependency-groups]`` arrays that list ``ops``.

    Only direct declarations count; an entry like ``{include-group = "x"}``
    that transitively pulls ops is not picked up.
    """
    names: list[str] = []
    groups: Any = parsed.get('dependency-groups', {})
    if not isinstance(groups, dict):
        return names
    for name, entries in groups.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, str):
                continue
            try:
                req = packaging.requirements.Requirement(entry)
            except packaging.requirements.InvalidRequirement:
                continue
            if req.name == 'ops':
                names.append(str(name))
                break
    return names


def _patch_pyproject_uv(
    original: str,
    parsed: dict[str, Any],
    ops: OpsSource,
    ops_extras: set[str],
) -> str:
    """Patch a uv-managed pyproject.

    uv resolves the dependency graph itself, so the canonical way to
    point ``ops`` at a git source is ``[tool.uv.sources]``. Companion
    packages are always added as direct dependencies plus sources,
    regardless of whether the charm asked for the matching extra: the
    patched ``ops`` HEAD declares its companions as workspace URL deps,
    and uv requires URL deps on transitive packages to be hoisted to
    the top-level pyproject. A charm that pulls ``ops`` transitively
    (e.g. via ``coordinated-workers``) otherwise fails ``uv lock`` with
    "URL dependencies must be expressed as direct requirements".

    The companion direct-deps are injected into every dep-list that
    declares ``ops`` — ``[project.dependencies]``, any
    ``[project.optional-dependencies]`` extra, and any PEP 735
    ``[dependency-groups].<name>`` array — so the hoist sits in the same
    resolution scope as ``ops`` itself, under the same environment marker.
    ``[project.dependencies]`` also gets them when ops isn't declared
    anywhere, for the transitive case above.

    Direct ``"ops..."`` PEP 508 strings under
    ``[project.optional-dependencies]`` / ``[dependency-groups]`` are
    rewritten to their git-source forms so hard version pins
    (``"ops==2.21.1"``) don't conflict with the dev ops version uv would
    otherwise have to satisfy.
    """
    if ops.kind == 'pypi':
        # PyPI ops pulls companions from PyPI normally — no source block,
        # no companion hoisting. Just rewrite the ops version pin in
        # [project.dependencies].
        stripped, _ = _strip_ops_declarations(original)
        ops_pep508 = ops.pep508_dep('ops', extras=sorted(ops_extras))
        return stripped.replace(
            'dependencies = [',
            f'dependencies = [\n  "{ops_pep508}",',
            1,
        )

    del ops_extras  # uv hoists all companions, whichever extras are asked for.
    source_lines: list[str] = [f'ops = {ops.uv_source_inline()}']
    companion_direct: list[str] = []
    for pkg, subdir in _COMPANION_PACKAGES.values():
        source_lines.append(f'{pkg} = {ops.uv_source_inline(subdir=subdir)}')
        # The URL as well as the source: ``[tool.uv.sources]`` only applies to
        # ``uv lock`` / ``uv sync``. tox-uv's ``uv-venv-runner`` installs the
        # group's strings with ``uv pip install``, where a bare name resolves
        # from PyPI and lands on a companion release that doesn't match ops.
        # This is added even when the array already has the companion, as a
        # backstop for an entry the in-place rewrite didn't match.
        companion_direct.append(ops.pep508_dep(pkg, subdir=subdir))

    out = _rewrite_pep508_ops_strings(original, ops)
    out = _strip_uv_table_ops_entries(out)
    out = _add_to_uv_table(out, _UV_SOURCES, source_lines)

    if ops.kind == 'path':
        # A path source is installed editable (see ``OpsSource.uv_source_inline``).
        # Hatchling (operator main since 3.x) writes a plain path to the ``.pth``,
        # but ops 2.23 uses setuptools, whose flat-layout editable install is an
        # import hook that Pyright can't follow. ``compat`` mode makes setuptools
        # write a plain path too; hatchling ignores the setting.
        out = _strip_uv_table_ops_entries(out, _UV_CONFIG_SETTINGS_PACKAGE)
        out = _add_to_uv_table(
            out, _UV_CONFIG_SETTINGS_PACKAGE, ['ops = { editable_mode = "compat" }']
        )

    project: Any = parsed.get('project', {})
    targets: list[tuple[str, str, str | None]] = []
    extras_with_ops: list[tuple[str, str | None]] = []
    optional: Any = project.get('optional-dependencies', {})
    if isinstance(optional, dict):
        for name, entries in optional.items():
            declares, marker = _ops_marker(entries)
            if declares:
                extras_with_ops.append((str(name), marker))
    group_names = _ops_bearing_dep_group_names(parsed)
    if 'dependencies' in project:
        declares, marker = _ops_marker(project['dependencies'])
        # Without a direct declaration the companions still go here, because
        # ops may only arrive transitively (through coordinated-workers, for
        # example) and uv needs the URL deps hoisted to the top level. The
        # exception is a project that declares ops only in an extra or a
        # dependency group, like a library whose ops support is optional or
        # only needed for its tests: making the companions unconditional
        # runtime dependencies there is wrong, and with no marker they can
        # make the project unresolvable for older Pythons it supports
        # (canonical/hyrum#210).
        if declares or not (extras_with_ops or group_names):
            targets.append(('project', 'dependencies', marker))
    targets.extend(('project.optional-dependencies', n, m) for n, m in extras_with_ops)
    groups: Any = parsed.get('dependency-groups', {})
    for group_name in group_names:
        _, marker = _ops_marker(groups[group_name])
        targets.append(('dependency-groups', group_name, marker))
    for section, array, marker in targets:
        entries = [_with_marker(dep, marker) for dep in companion_direct]
        out = _prepend_to_array(out, section, array, entries)

    # ops HEAD requires Python >=3.10; uv validates against every declared
    # interpreter version, so a lower requires-python causes spurious fails.
    out = re.sub(
        r"""(?x)
        requires-python \s* = \s*
        "                          # opening quote of the version specifier
        [~>] = 3 \. [89]           # ~=3.8/3.9 or >=3.8/3.9 — the values we lift
        (?: \. \d+ )?              # optional patch component, e.g. >=3.9.2
        ( , [^"]* )?               # any further clauses, e.g. ,<4.0, kept as they are
        "                          # closing quote
        """,
        r'requires-python = ">=3.10\1"',
        out,
    )
    return out


def _add_to_uv_table(text: str, section_name: str, lines: Sequence[str]) -> str:
    """Add ``lines`` to the ``[section_name]`` table, creating it at the end if absent."""
    block = '\n'.join(lines)
    header = f'[{section_name}]'
    if header in text:
        return text.replace(header, f'{header}\n{block}', 1)
    return text.rstrip('\n') + f'\n\n{header}\n{block}\n'


_BASE_POETRY_DEPS = 'tool.poetry.dependencies'


def _pep508_dep_arrays(parsed: dict[str, Any]) -> Iterator[tuple[str, str, list[str]]]:
    """Yield ``(table, key, entries)`` for every PEP 508 dependency array.

    These are ``[project]``'s ``dependencies``, each
    ``[project.optional-dependencies]`` array, and each PEP 735
    ``[dependency-groups]`` array. Entries that aren't strings, such as
    ``{include-group = "x"}``, are skipped.
    """
    project: Any = parsed.get('project', {})
    if isinstance(project, dict):
        deps: Any = project.get('dependencies')
        if isinstance(deps, list):
            yield 'project', 'dependencies', [str(d) for d in deps if isinstance(d, str)]
        optional: Any = project.get('optional-dependencies', {})
        if isinstance(optional, dict):
            for name, entries in optional.items():
                if isinstance(entries, list):
                    yield (
                        'project.optional-dependencies',
                        str(name),
                        [str(d) for d in entries if isinstance(d, str)],
                    )
    groups: Any = parsed.get('dependency-groups', {})
    if isinstance(groups, dict):
        for name, entries in groups.items():
            if isinstance(entries, list):
                yield (
                    'dependency-groups',
                    str(name),
                    [str(d) for d in entries if isinstance(d, str)],
                )


def _pep508_requirements(entries: Sequence[str]) -> Iterator[packaging.requirements.Requirement]:
    for entry in entries:
        try:
            yield packaging.requirements.Requirement(entry)
        except packaging.requirements.InvalidRequirement:
            continue


def _prepend_to_pep508_array(text: str, table: str, key: str, entries: Sequence[str]) -> str:
    """Add ``entries`` to the start of the ``key`` array in ``[table]``."""
    opener = re.compile(
        rf"""^\s*(?:{re.escape(key)}|"{re.escape(key)}"|'{re.escape(key)}')\s*=\s*\["""
    )
    added = ''.join(f'\n    "{entry}",' for entry in entries)
    out_lines: list[str] = []
    section = ''
    done = False
    for raw in text.splitlines(keepends=True):
        header = _SECTION_HEADER_RE.match(raw)
        if header:
            section = header.group(1).strip()
        elif not done and section == table and (match := opener.match(raw)):
            raw = raw[: match.end()] + added + raw[match.end() :]
            done = True
        out_lines.append(raw)
    return ''.join(out_lines)


def _patch_pep508_arrays_for_poetry(text: str, parsed: dict[str, Any], ops: OpsSource) -> str:
    """Point ``ops`` in the PEP 508 arrays Poetry 2 reads at ``ops``'s source.

    Poetry 2 resolves ``[project]`` and ``[dependency-groups]`` arrays as well
    as its own tables, and a declaration there has to stay there: moving it
    into a ``[tool.poetry.*]`` table, which only adds detail to packages
    declared elsewhere, leaves the charm locked to its old ``ops``. Each entry
    is rewritten in place as a direct reference. An array whose ``ops`` asks
    for an extra also gets the companion, if it doesn't already list it, as
    otherwise Poetry looks for the development version on PyPI.
    """
    text = _rewrite_pep508_ops_strings(text, ops)
    if not ops.overrides_companions():
        return text
    for table, key, entries in _pep508_dep_arrays(parsed):
        reqs = list(_pep508_requirements(entries))
        # Not canonicalised: the rewrite only matches ``ops-scenario`` as spelt,
        # so an ``ops_scenario`` entry needs the direct reference added alongside.
        declared = {req.name for req in reqs}
        extras = {
            extra
            for req in reqs
            if packaging.utils.canonicalize_name(req.name) == 'ops'
            for extra in req.extras
        }
        missing = [
            ops.pep508_dep(pkg, subdir=subdir)
            for extra, (pkg, subdir) in _COMPANION_PACKAGES.items()
            if extra in extras and pkg not in declared
        ]
        if missing:
            text = _prepend_to_pep508_array(text, table, key, missing)
    return text


def _unpatched_pep508_ops(parsed: dict[str, Any], ops: OpsSource) -> list[str]:
    """``ops`` entries in PEP 508 arrays that don't point at ``ops``'s source."""
    unpatched: list[str] = []
    for table, key, entries in _pep508_dep_arrays(parsed):
        for req in _pep508_requirements(entries):
            if packaging.utils.canonicalize_name(req.name) != 'ops':
                continue
            expected = packaging.requirements.Requirement(
                ops.pep508_dep('ops', extras=sorted(req.extras))
            )
            if req != expected:
                unpatched.append(f'{req} in [{table}] {key}')
    return unpatched


def _patch_pyproject_poetry(
    original: str, parsed: dict[str, Any], ops: OpsSource, ops_extras: set[str]
) -> str:
    content = _patch_pep508_arrays_for_poetry(original, parsed, ops)
    in_pep508_arrays = any(
        packaging.utils.canonicalize_name(req.name) == 'ops'
        for _, _, entries in _pep508_dep_arrays(parsed)
        for req in _pep508_requirements(entries)
    )
    content, ops_targets = _strip_ops_declarations(content, _is_poetry_dep_section)

    # Put the patched declaration back into every table the original was taken
    # out of. A charm that declares ops only under a named group
    # (``[tool.poetry.group.unit.dependencies]``) has no base declaration to
    # replace, so injecting into the base table would move the dep to a scope
    # the charm never installs.
    if not ops_targets and not in_pep508_arrays:
        if not _has_section(content, _BASE_POETRY_DEPS):
            # Injecting nothing would leave the charm running against
            # whatever ops its lockfile already pins, and reporting that as a
            # result for the ops under test.
            raise base.PatcherError(
                f'cannot place the patched ops dependency: ops is not declared in '
                f'a dependency table or array, and there is no [{_BASE_POETRY_DEPS}] table'
            )
        # ops is only pulled in transitively.
        ops_targets = [_BASE_POETRY_DEPS]

    blocks: dict[str, str] = {
        section: f'ops = {ops.poetry_dep_inline(extras=sorted(ops_extras))}\n'
        for section in ops_targets
    }
    if ops.overrides_companions():
        for extra, (pkg, subdir) in _COMPANION_PACKAGES.items():
            # Swap the companion when either (a) the charm asked for the
            # matching ``ops`` extra, as ``ops`` tries to pull the extra in
            # from PyPI even when ``ops`` is being sourced from git,
            # or (b) the charm declares the companion as a top-level poetry
            # dep in its own right (``ops-scenario = "*"``).
            if extra not in ops_extras and not _pyproject_declares_poetry_pkg(content, pkg):
                continue
            content, companion_in = _strip_companion_declarations(content, pkg)
            # The companion goes back into its own tables, not into every
            # table ops was in: those are often different, and writing it
            # where the charm did not declare it hands the charm a dependency
            # it deliberately scoped elsewhere. It follows ops only when the
            # charm never declared it at all, which is case (a).
            targets = companion_in or ops_targets
            line = f'{pkg} = {ops.poetry_dep_inline(subdir=subdir)}\n'
            for section in targets:
                blocks[section] = blocks.get(section, '') + line

    content = _inject_after_sections(content, blocks)
    try:
        patched = tomllib.loads(content)
    except tomllib.TOMLDecodeError as exc:
        raise base.PatcherError(f'the patched pyproject.toml is not valid TOML: {exc}') from exc
    unpatched = _unpatched_pep508_ops(patched, ops)
    if unpatched:
        raise base.PatcherError(
            f'could not rewrite the ops dependency in place: {", ".join(unpatched)}'
        )
    return content


def _pyproject_declares_poetry_pkg(content: str, pkg_name: str) -> bool:
    """Return True if ``pkg_name`` is declared in a Poetry dependency table."""
    _, sections = _strip_companion_declarations(content, pkg_name)
    return bool(sections)


_PYTHON_BOUND_RE = re.compile(r'(>=|>|==|~=|~|\^)\s*(\d+)\.(\d+)')


def _min_python_from_constraint(constraint: str) -> tuple[int, int] | None:
    """Return the lowest ``(major, minor)`` Python that satisfies ``constraint``.

    Accepts PEP 440 specifiers (``>=3.12,<4.0``) and Poetry shorthand
    (``^3.10``, ``~3.10``). Only lower-bound operators are considered;
    upper bounds (``<``, ``<=``) are ignored because they don't widen the
    set of acceptable interpreters.

    Returns ``None`` if no lower bound is present.
    """
    bounds: list[tuple[int, int]] = []
    for op, major_s, minor_s in _PYTHON_BOUND_RE.findall(constraint):
        major, minor = int(major_s), int(minor_s)
        if op == '>':
            minor += 1
        bounds.append((major, minor))
    if not bounds:
        return None
    return max(bounds)


def _min_python_from_pyproject(parsed: dict[str, Any]) -> tuple[int, int] | None:
    """Extract the project's minimum Python from a parsed pyproject.toml."""
    project: dict[str, Any] = parsed.get('project', {})
    requires_python = project.get('requires-python')
    if isinstance(requires_python, str):
        bound = _min_python_from_constraint(requires_python)
        if bound is not None:
            return bound
    poetry: dict[str, Any] = parsed.get('tool', {}).get('poetry', {})
    python_dep: Any = poetry.get('dependencies', {}).get('python')
    if isinstance(python_dep, str):
        return _min_python_from_constraint(python_dep)
    if isinstance(python_dep, dict):
        version = python_dep.get('version')
        if isinstance(version, str):
            return _min_python_from_constraint(version)
    return None


def _wrap_with_uv_python(
    cmd: Sequence[str],
    py_version: tuple[int, int] | None,
    uv_executable: Sequence[str],
) -> tuple[str, ...]:
    """Prefix ``cmd`` with ``uv run --no-project --python X.Y --`` when ``py_version`` is set.

    ``--no-project`` keeps uv from interpreting the charm's ``pyproject.toml``
    as a uv project: some charms have a ``[project]`` table without a
    ``version`` (legal under Poetry's ``package-mode = false``, rejected by
    uv), which would otherwise abort ``uv run`` before it ever gets to
    invoke poetry.
    """
    if py_version is None:
        return tuple(cmd)
    return (
        *uv_executable,
        'run',
        '--no-project',
        '--python',
        f'{py_version[0]}.{py_version[1]}',
        '--',
        *cmd,
    )
