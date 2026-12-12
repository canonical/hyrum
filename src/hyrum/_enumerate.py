"""Walk a folder of cloned charm repositories and yield each charm path.

The cache folder is ``<charms-dir>/<owner>/<leaf>``, as ``get-charms``
writes it, so the repositories are the second level down and the depth
budget below is counted from a repository root.

Handles:
  * flat layouts (one charm per repository),
  * bundles (`bundle.yaml` -> iterate `charms/`),
  * monorepos heuristically detected by the presence of `charmcraft.yaml`
    or `metadata.yaml` in a subdirectory, at any depth up to
    :data:`_MAX_DEPTH`,
  * monorepos whose tests run from the root: when the root has a runner and
    a Python manifest and none of the charms below it has both, the root is
    yielded in their place,
  * repositories whose only charms are under a top-level ``examples/``, such
    as ``canonical/operator``.

Reactive and classic hook-based charms are dropped by the ``not_legacy``
filter at the application layer — ``hyrum`` targets ``ops``-based charms.

Charm-collection curation is out of scope for this tool. The cache
folder is assumed to be pre-populated (e.g. by ``get-charms`` or
``git clone`` invoked separately).
"""

from __future__ import annotations

import logging
import pathlib
from collections.abc import Iterator

import yaml

from hyrum import _filters as filt

logger = logging.getLogger(__name__)

# How far below a repository root to look for charms. Genuine multi-charm
# monorepos nest their charms a level or two below the root (``charms/foo``,
# ``operators/foo/bar``), and a single charm is sometimes tucked into a
# ``charm/`` subdirectory of a larger project. Beyond three levels the
# directories that turn up are test fixtures and vendored trees rather than
# charms anyone wants to run.
_MAX_DEPTH = 3

_EXAMPLES_DIR = 'examples'

# Directory names never worth descending into: build output, virtualenvs,
# vendored dependencies, the charm libraries under ``lib/charms/`` (which are
# other people's charms, not this repository's), and the test trees where a
# ``charmcraft.yaml`` belongs to a fixture rather than to a charm anyone wants
# to run.
_PRUNED_DIRS = frozenset({
    '__pycache__',
    'build',
    'demo',
    'dist',
    'docs',
    'example',
    _EXAMPLES_DIR,
    'fixtures',
    'lib',
    'node_modules',
    'site-packages',
    'spread',
    'templates',
    'test',
    'tests',
    'venv',
    'vendor',
})


def _walkable(path: pathlib.Path) -> bool:
    """Return whether ``path`` is a directory worth descending into."""
    # Symlinked directories are skipped rather than followed: they are how a
    # walk of a charm repository turns into a cycle.
    return path.is_dir() and not path.is_symlink() and not path.name.startswith('.')


def _is_charm_dir(path: pathlib.Path) -> bool:
    manifest = path / 'charmcraft.yaml'
    if not manifest.is_file():
        return (path / 'metadata.yaml').exists()
    # A charm can ship a deployment bundle. Only expand it when charmcraft
    # explicitly identifies this directory as the bundle itself.
    if (path / 'bundle.yaml').is_file():
        try:
            doc = yaml.safe_load(manifest.read_text())
        except (OSError, UnicodeError, yaml.YAMLError):
            return True
        if isinstance(doc, dict) and doc.get('type') == 'bundle':
            return False
    return True


def _is_bundle_dir(path: pathlib.Path) -> bool:
    return (path / 'bundle.yaml').exists()


def _has_harness(path: pathlib.Path) -> bool:
    """Return whether ``path`` has both a runner and a Python manifest."""
    return filt.has_runnable_target(path) is None and filt.has_python(path) is None


def _iter_bundle(base: pathlib.Path, *, warn: bool = True) -> Iterator[pathlib.Path]:
    """Yield the charms of the bundle rooted at ``base``.

    ``warn`` is off for a bundle found part-way down a repository: a
    ``bundle.yaml`` in an archive of past releases has no ``charms/`` and
    nothing is wrong with that, and there can be dozens of them in one
    repository. A repository that is *itself* a bundle and has no
    ``charms/`` is worth a line.
    """
    charms_dir = base / 'charms'
    if not charms_dir.exists():
        logger.log(
            logging.WARNING if warn else logging.DEBUG,
            'Bundle %s has no charms/ directory',
            base,
        )
        return
    for child in sorted(charms_dir.iterdir()):
        if child.is_dir() and not child.name.startswith('.'):
            yield child


def _iter_monorepo(base: pathlib.Path, depth: int) -> Iterator[pathlib.Path]:
    """Yield the charms nested under the non-charm directory ``base``.

    Recurses until a charm is found on a branch or ``depth`` runs out,
    whichever comes first: a directory that is itself a charm is yielded
    whole rather than descended into, so a charm's own ``tests/`` and
    ``src/`` trees never get walked.
    """
    if depth <= 0:
        return
    for child in sorted(base.iterdir()):
        if not _walkable(child) or child.name in _PRUNED_DIRS:
            continue
        if _is_charm_dir(child):
            yield child
        elif _is_bundle_dir(child):
            yield from _iter_bundle(child, warn=False)
        else:
            yield from _iter_monorepo(child, depth - 1)


def _iter_examples(repo: pathlib.Path) -> Iterator[pathlib.Path]:
    """Yield the charms under the top-level ``examples/`` of ``repo``."""
    examples = repo / _EXAMPLES_DIR
    if not _walkable(examples):
        return
    if _is_charm_dir(examples):
        yield examples
        return
    yield from _iter_monorepo(examples, _MAX_DEPTH - 1)


def _iter_repos(base: pathlib.Path) -> Iterator[pathlib.Path]:
    """Yield the repository directories in the cache folder ``base``.

    ``get-charms`` clones into ``<charms-dir>/<owner>/<leaf>`` (see
    ``_get_charms.repo_folder``), so a repository is two levels down and the
    top level holds owners. Walking the top level as if it held repositories
    spends a level of the depth budget before the repository root, and
    attributes anything said about a repository to its owner instead.

    A top-level entry that is itself a charm or a bundle is yielded as its own
    repository, so a hand-assembled flat cache still enumerates.
    """
    for entry in sorted(base.iterdir()):
        if not _walkable(entry):
            continue
        if _is_charm_dir(entry) or _is_bundle_dir(entry):
            yield entry
            continue
        for child in sorted(entry.iterdir()):
            if _walkable(child):
                yield child


def iter_charm_repos(base: pathlib.Path) -> Iterator[pathlib.Path]:
    """Yield each charm under ``base``.

    Each yielded path is the charm's root (the directory containing
    ``charmcraft.yaml`` / ``metadata.yaml`` for single-charm repos, or
    the per-charm subdirectory for bundles/monorepos, or the repository root
    for a monorepo whose only test harness is there).

    A repository that contributes no charms is logged rather than passed over
    silently, so the collection's effective size stays visible. The caller
    stops early under ``--limit``, and this is a generator, so on a limited
    run only the repositories actually reached are reported.
    """
    if not base.exists():
        raise FileNotFoundError(f'Cache folder does not exist: {base}')
    if not base.is_dir():
        raise NotADirectoryError(f'Cache folder is not a directory: {base}')

    for repo in _iter_repos(base):
        if _is_charm_dir(repo):
            yield repo
            continue
        if _is_bundle_dir(repo):
            # _iter_bundle says its own piece about a bundle with no charms/.
            yield from _iter_bundle(repo)
            continue
        charms = list(_iter_monorepo(repo, _MAX_DEPTH))
        if not charms:
            # We might be in a repository that is listed for its examples
            # alone, such as canonical/operator. If there are example charms,
            # run them on their own. Don't run the root harness, which tests
            # the library.
            examples = list(_iter_examples(repo))
            if examples:
                yield from examples
                continue
            logger.warning(
                'No charm found in %s (no charmcraft.yaml or metadata.yaml '
                'within %d directory levels)',
                repo,
                _MAX_DEPTH,
            )
            continue
        # Some monorepos keep one test harness at the root for the charms
        # below it. We only run the root if none of the charms can run
        # on its own (due to missing a runner or a Python manifest).
        if _has_harness(repo):
            stranded = sum(1 for c in charms if not _has_harness(c))
            if stranded == len(charms):
                yield repo
                continue
            if stranded:
                logger.info(
                    'Not running the root harness in %s, since some of its charms '
                    'have their own; the %d without one will be skipped',
                    repo,
                    stranded,
                )
        yield from charms
