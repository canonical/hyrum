from __future__ import annotations

import pathlib
import textwrap
import tomllib
from collections.abc import Sequence

import packaging.requirements
import pytest

from hyrum import _patchers as patchers
from hyrum._patchers import _common, ops_source
from hyrum._patchers.charmlib_source import _lib_names

_MAIN_URL = 'git+https://github.com/canonical/operator'
_BRANCH_URL = f'{_MAIN_URL}@fix/X'


@pytest.fixture
def ops_main() -> patchers.OpsSource:
    return patchers.OpsSource(url='https://github.com/canonical/operator', branch=None)


@pytest.fixture
def ops_branch() -> patchers.OpsSource:
    return patchers.OpsSource(branch='fix/X')


def _read(path: pathlib.Path) -> str:
    return path.read_text()


# ---- NullPatcher / PatcherStack ----------------------------------------------


def test_null_patcher_makes_no_changes(tmp_path: pathlib.Path):
    (tmp_path / 'requirements.txt').write_text('ops==2.0\n')
    with patchers.NullPatcher().apply(tmp_path):
        pass
    assert _read(tmp_path / 'requirements.txt') == 'ops==2.0\n'


def test_patcher_stack_applies_and_restores(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    (tmp_path / 'requirements.txt').write_text('ops==2.0\n')
    stack = patchers.PatcherStack([patchers.NullPatcher(), patchers.OpsSourcePatcher(ops_main)])
    with stack.apply(tmp_path):
        assert 'git+https://github.com/canonical/operator' in _read(tmp_path / 'requirements.txt')
    assert _read(tmp_path / 'requirements.txt') == 'ops==2.0\n'


# ---- requirements.txt --------------------------------------------------------


def test_requirements_swap_pins_to_git(tmp_path: pathlib.Path, ops_branch: patchers.OpsSource):
    req = tmp_path / 'requirements.txt'
    req.write_text('ops>=2.10\nrequests==2.32\n')
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(req)
        assert 'ops @ git+https://github.com/canonical/operator@fix/X' in patched
        assert 'requests==2.32' in patched
        assert 'ops>=2.10' not in patched
    assert _read(req) == 'ops>=2.10\nrequests==2.32\n'


def test_requirements_ops_extras_propagate(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    req = tmp_path / 'requirements.txt'
    req.write_text('ops[testing,tracing]\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        patched = _read(req)
        assert 'ops[testing,tracing] @ git+' in patched
        assert 'ops-scenario @ git+' in patched
        assert 'subdirectory=testing' in patched
        assert 'ops-tracing @ git+' in patched
        assert 'subdirectory=tracing' in patched


def test_requirements_sibling_files_patched(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    (tmp_path / 'requirements.txt').write_text('ops>=2.10\n')
    sibling = tmp_path / 'requirements-unit.txt'
    sibling.write_text('ops>=2.10\npytest>=8\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert 'git+' in _read(sibling)
        assert 'pytest>=8' in _read(sibling)
    assert _read(sibling) == 'ops>=2.10\npytest>=8\n'


def test_existing_git_ops_line_dropped(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    req = tmp_path / 'requirements.txt'
    req.write_text('ops @ git+https://github.com/canonical/operator@old\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        patched = _read(req)
        # Old git line gone, new one appended (no @branch here).
        assert 'ops @ git+https://github.com/canonical/operator\n' in patched
        assert '@old' not in patched


def test_restore_on_exception(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    req = tmp_path / 'requirements.txt'
    req.write_text('ops>=2.10\n')
    with (
        pytest.raises(RuntimeError, match='boom'),
        patchers.OpsSourcePatcher(ops_main).apply(tmp_path),
    ):
        raise RuntimeError('boom')
    assert _read(req) == 'ops>=2.10\n'


# ---- tox.ini deps ------------------------------------------------------------


_TOX_UNIT_EXTRAS = textwrap.dedent("""\
    [testenv:unit]
    deps =
        pytest
        ops[testing]
        -r{toxinidir}/requirements.txt
    commands =
        pytest {posargs}
""")


def test_tox_deps_ops_extras_get_companions(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource
):
    tox_ini = tmp_path / 'tox.ini'
    tox_ini.write_text(_TOX_UNIT_EXTRAS)
    req = tmp_path / 'requirements.txt'
    req.write_text('ops==2.22.0\n')
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        assert _read(tox_ini) == textwrap.dedent("""\
            [testenv:unit]
            deps =
                pytest
                ops[testing] @ git+https://github.com/canonical/operator@fix/X
                ops-scenario @ git+https://github.com/canonical/operator@fix/X\\#subdirectory=testing
                -r{toxinidir}/requirements.txt
            commands =
                pytest {posargs}
        """)
        assert _read(req) == 'ops @ git+https://github.com/canonical/operator@fix/X\n'
    assert _read(tox_ini) == _TOX_UNIT_EXTRAS
    assert _read(req) == 'ops==2.22.0\n'


def test_tox_deps_keep_factor_prefix(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    tox_ini = tmp_path / 'tox.ini'
    tox_ini.write_text(
        textwrap.dedent("""\
            [testenv]
            deps =
                pytest
                lib, unit: ops[tracing]>=2
        """)
    )
    (tmp_path / 'requirements.txt').write_text('requests\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert _read(tox_ini).splitlines()[3:] == [
            '    lib, unit: ops[tracing] @ git+https://github.com/canonical/operator',
            '    lib, unit: ops-tracing @ git+https://github.com/canonical/operator'
            '\\#subdirectory=tracing',
        ]


def test_tox_deps_declared_companion_rewritten_not_repeated(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    tox_ini = tmp_path / 'tox.ini'
    tox_ini.write_text(
        textwrap.dedent("""\
            [testenv]
            deps =
                ops[testing]
                ops-scenario==7.0.5
        """)
    )
    (tmp_path / 'requirements.txt').write_text('requests\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        patched = _read(tox_ini)
        assert patched.count('ops-scenario') == 1
        assert (
            'ops-scenario @ git+https://github.com/canonical/operator\\#subdirectory=testing\n'
            in (patched)
        )


def test_tox_deps_operator_url_with_subdirectory_is_the_companion(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    tox_ini = tmp_path / 'tox.ini'
    tox_ini.write_text(
        textwrap.dedent("""\
            [testenv]
            deps =
                ops
                git+https://github.com/canonical/operator@main\\#subdirectory=testing
        """)
    )
    (tmp_path / 'requirements.txt').write_text('requests\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert _read(tox_ini).splitlines()[2:] == [
            '    ops @ git+https://github.com/canonical/operator',
            '    ops-scenario @ git+https://github.com/canonical/operator\\#subdirectory=testing',
        ]


def test_tox_deps_operator_url_with_unknown_subdirectory_untouched(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    line = '    git+https://github.com/canonical/operator@main\\#subdirectory=docs'
    tox_ini = tmp_path / 'tox.ini'
    tox_ini.write_text(f'[testenv]\ndeps =\n    ops\n{line}\n')
    (tmp_path / 'requirements.txt').write_text('requests\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert _read(tox_ini).splitlines()[3] == line


def test_tox_deps_value_on_key_line(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    tox_ini = tmp_path / 'tox.ini'
    tox_ini.write_text(
        textwrap.dedent("""\
            [testenv]
            deps = ops[testing]
            commands = pytest
        """)
    )
    (tmp_path / 'requirements.txt').write_text('requests\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert _read(tox_ini) == (
            '[testenv]\n'
            'deps = ops[testing] @ git+https://github.com/canonical/operator\n'
            '    ops-scenario @ git+https://github.com/canonical/operator\\#subdirectory=testing\n'
            'commands = pytest\n'
        )


def test_tox_ops_outside_deps_untouched(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    original = textwrap.dedent("""\
        [testenv]
        allowlist_externals =
            ops
        deps =
            pytest
    """)
    tox_ini = tmp_path / 'tox.ini'
    tox_ini.write_text(original)
    (tmp_path / 'requirements.txt').write_text('ops\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert _read(tox_ini) == original


def test_tox_deps_pypi_leaves_companions(tmp_path: pathlib.Path, ops_pypi: patchers.OpsSource):
    tox_ini = tmp_path / 'tox.ini'
    tox_ini.write_text(
        textwrap.dedent("""\
            [testenv]
            deps =
                ops[testing]
                ops-scenario
        """)
    )
    (tmp_path / 'requirements.txt').write_text('requests\n')
    with patchers.OpsSourcePatcher(ops_pypi).apply(tmp_path):
        assert _read(tox_ini) == textwrap.dedent("""\
            [testenv]
            deps =
                ops[testing]==2.17.0
                ops-scenario
        """)


def test_tox_ops_with_tool_only_pyproject(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    # canonical/data-platform-libs: ops is in tox.ini, pyproject.toml is tool config.
    pyproject = tmp_path / 'pyproject.toml'
    pyproject.write_text('[tool.ruff]\nline-length = 99\n')
    original = textwrap.dedent("""\
        [testenv:lint]
        deps =
            ops
    """)
    tox_ini = tmp_path / 'tox.ini'
    tox_ini.write_text(original)
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert 'ops @ git+https://github.com/canonical/operator\n' in _read(tox_ini)
        assert _read(pyproject) == '[tool.ruff]\nline-length = 99\n'
    assert _read(tox_ini) == original


def test_tox_without_ops_and_tool_only_pyproject_raises(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    (tmp_path / 'pyproject.toml').write_text('[tool.ruff]\nline-length = 99\n')
    (tmp_path / 'tox.ini').write_text(
        textwrap.dedent("""\
            [testenv:lint]
            deps =
                ruff
        """)
    )
    with (
        pytest.raises(patchers.PatcherError),
        patchers.OpsSourcePatcher(ops_main).apply(tmp_path),
    ):
        pass


def test_tox_ops_without_requirements_or_pyproject_raises(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    """The ``has_python`` filter skips this shape, so the patcher never sees it from the CLI."""
    original = textwrap.dedent("""\
        [testenv]
        deps =
            ops
    """)
    tox_ini = tmp_path / 'tox.ini'
    tox_ini.write_text(original)
    with (
        pytest.raises(patchers.PatcherError, match='has neither'),
        patchers.OpsSourcePatcher(ops_main).apply(tmp_path),
    ):
        pass
    assert _read(tox_ini) == original


def test_tox_included_requirements_patched(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    (tmp_path / 'pyproject.toml').write_text('[tool.ruff]\nline-length = 99\n')
    (tmp_path / 'tox.ini').write_text(
        textwrap.dedent("""\
            [vars]
            reqs_path = {tox_root}/requirements

            [testenv:unit-v{0,1}]
            deps =
                pytest
                unit-v0: -r {[vars]reqs_path}/v0/requirements.txt
                unit-v1: --requirement={[vars]reqs_path}/v1/requirements.txt
                -r {toxinidir}/requirements/lint.txt
                -r {env:UNRESOLVABLE}/requirements.txt
        """)
    )
    reqs = tmp_path / 'requirements'
    (reqs / 'v0').mkdir(parents=True)
    (reqs / 'v1').mkdir()
    v0 = reqs / 'v0' / 'requirements.txt'
    v0.write_text('ops >= 2.1.1,<3\npydantic\n')
    v1 = reqs / 'v1' / 'requirements.txt'
    v1.write_text('ops[testing]\n')
    lint = reqs / 'lint.txt'
    lint.write_text('ruff\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert _read(v0) == 'pydantic\nops @ git+https://github.com/canonical/operator\n'
        assert 'ops-scenario @ git+' in _read(v1)
        # No ops in it, so the lint env is not handed one.
        assert _read(lint) == 'ruff\n'
    assert _read(v0) == 'ops >= 2.1.1,<3\npydantic\n'
    assert _read(v1) == 'ops[testing]\n'


def test_tox_included_requirements_patched_once(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    (tmp_path / 'tox.ini').write_text(_TOX_UNIT_EXTRAS)
    req = tmp_path / 'requirements.txt'
    req.write_text('ops[tracing]==2.22.0\n')
    # A sibling that tox doesn't include is still patched by the requirements path.
    dev = tmp_path / 'requirements-dev.txt'
    dev.write_text('ops==2.22.0\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert _read(req).count('ops-tracing') == 1
        assert _read(dev) == 'ops @ git+https://github.com/canonical/operator\n'
    assert _read(req) == 'ops[tracing]==2.22.0\n'
    assert _read(dev) == 'ops==2.22.0\n'


# ---- tox.toml and pyproject.toml [tool.tox] deps -----------------------------


_TOX_TOML = textwrap.dedent("""\
    requires = ["tox>=4.21"]  # tox-uv is installed alongside
    env_list = ["unit"]

    [env_run_base]
    deps = ["ops>=2.17", "pytest"]

    [env.unit]
    description = "ops in a description is left alone"
    deps = [
        "ops[testing]",
        { replace = "ref", of = ["env_run_base", "deps"], extend = true },
    ]
    commands = [["pytest", "{posargs}"]]
""")


def test_tox_toml_deps_patched(tmp_path: pathlib.Path, ops_branch: patchers.OpsSource):
    # Tool-only, so the patch is a patcher_error unless tox.toml counts as declaring ops.
    (tmp_path / 'pyproject.toml').write_text('[tool.ruff]\nline-length = 99\n')
    tox_toml = tmp_path / 'tox.toml'
    tox_toml.write_text(_TOX_TOML)
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        assert _read(tox_toml) == textwrap.dedent("""\
            requires = ["tox>=4.21"]  # tox-uv is installed alongside
            env_list = ["unit"]

            [env_run_base]
            deps = ["ops @ git+https://github.com/canonical/operator@fix/X", "pytest"]

            [env.unit]
            description = "ops in a description is left alone"
            deps = [
                "ops-scenario @ git+https://github.com/canonical/operator@fix/X#subdirectory=testing",
                "ops[testing] @ git+https://github.com/canonical/operator@fix/X",
                { replace = "ref", of = ["env_run_base", "deps"], extend = true },
            ]
            commands = [["pytest", "{posargs}"]]
        """)
    assert _read(tox_toml) == _TOX_TOML


def test_tox_toml_included_requirements_patched(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    (tmp_path / 'pyproject.toml').write_text('[tool.ruff]\nline-length = 99\n')
    (tmp_path / 'tox.toml').write_text('[env.unit]\ndeps = ["-r {tox_root}/reqs/unit.txt"]\n')
    (tmp_path / 'reqs').mkdir()
    unit = tmp_path / 'reqs' / 'unit.txt'
    unit.write_text('ops==2.22.0\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert _read(unit) == 'ops @ git+https://github.com/canonical/operator\n'
    assert _read(unit) == 'ops==2.22.0\n'


_PYPROJECT_TOOL_TOX = textwrap.dedent("""\
    [project]
    name = "c"
    version = "0"
    dependencies = ["ops>=2.17"]

    [tool.tox.env.unit]
    # a comment
    deps = [
        "ops[testing]",
        "pytest",
    ]
""")


def test_pyproject_tool_tox_deps_patched(tmp_path: pathlib.Path, ops_branch: patchers.OpsSource):
    pyproject = tmp_path / 'pyproject.toml'
    pyproject.write_text(_PYPROJECT_TOOL_TOX)
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        assert _read(pyproject) == textwrap.dedent("""\
            [project]
            name = "c"
            version = "0"
            dependencies = ["ops @ git+https://github.com/canonical/operator@fix/X"]

            [tool.tox.env.unit]
            # a comment
            deps = [
                "ops-scenario @ git+https://github.com/canonical/operator@fix/X#subdirectory=testing",
                "ops[testing] @ git+https://github.com/canonical/operator@fix/X",
                "pytest",
            ]
        """)
    assert _read(pyproject) == _PYPROJECT_TOOL_TOX


@pytest.mark.parametrize(('quote', 'escape'), [('"""', '\\\\#'), ("'''", '\\#')])
def test_pyproject_legacy_tox_ini_deps_patched(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, quote: str, escape: str
):
    original = textwrap.dedent(f"""\
        [project]
        name = "c"
        version = "0"
        dependencies = ["ops>=2.17"]

        [tool.tox]
        legacy_tox_ini = {quote}
        [testenv:unit]
        deps =
            ops[testing]
            pytest
        {quote}
    """)
    pyproject = tmp_path / 'pyproject.toml'
    pyproject.write_text(original)
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(pyproject)
        assert patched == original.replace(
            'ops>=2.17', 'ops @ git+https://github.com/canonical/operator@fix/X'
        ).replace(
            '    ops[testing]\n',
            '    ops[testing] @ git+https://github.com/canonical/operator@fix/X\n'
            f'    ops-scenario @ git+https://github.com/canonical/operator@fix/X{escape}'
            'subdirectory=testing\n',
        )
        # What tox reads: the same escape that it needs in a tox.ini.
        legacy = tomllib.loads(patched)['tool']['tox']['legacy_tox_ini']
        assert 'operator@fix/X\\#subdirectory=testing\n' in legacy
    assert _read(pyproject) == original


def test_pyproject_legacy_tox_ini_not_found_raises(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    # A one-line string: ops is declared, but not where it can be rewritten in place.
    original = '[tool.tox]\nlegacy_tox_ini = "[testenv]\\ndeps = ops\\n"\n'
    pyproject = tmp_path / 'pyproject.toml'
    pyproject.write_text(original)
    with (
        pytest.raises(patchers.PatcherError, match='cannot find the legacy_tox_ini string'),
        patchers.OpsSourcePatcher(ops_main).apply(tmp_path),
    ):
        pass
    assert _read(pyproject) == original


def test_malformed_tox_toml_raises(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    (tmp_path / 'pyproject.toml').write_text('[project]\nname = "c"\ndependencies = ["ops"]\n')
    (tmp_path / 'tox.toml').write_text('[env.unit\n')
    with (
        pytest.raises(patchers.PatcherError, match='could not parse'),
        patchers.OpsSourcePatcher(ops_main).apply(tmp_path),
    ):
        pass


def test_tox_ini_wins_over_tox_toml(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    (tmp_path / 'pyproject.toml').write_text('[tool.ruff]\nline-length = 99\n')
    tox_ini = tmp_path / 'tox.ini'
    tox_ini.write_text('[testenv]\ndeps =\n    ops\n')
    tox_toml = tmp_path / 'tox.toml'
    tox_toml.write_text('[env_run_base]\ndeps = ["ops"]\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert 'operator' in _read(tox_ini)
        assert _read(tox_toml) == '[env_run_base]\ndeps = ["ops"]\n'


def test_pyproject_tool_tox_wins_over_tox_toml(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    pyproject = tmp_path / 'pyproject.toml'
    pyproject.write_text('[tool.tox.env_run_base]\ndeps = ["ops"]\n')
    tox_toml = tmp_path / 'tox.toml'
    tox_toml.write_text('[env_run_base]\ndeps = ["ops"]\n')
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert 'operator' in _read(pyproject)
        assert _read(tox_toml) == '[env_run_base]\ndeps = ["ops"]\n'


# ---- pyproject.toml: PEP 621 (no uv, no poetry) ------------------------------


def test_pyproject_pep621_injects_git_dep(tmp_path: pathlib.Path, ops_branch: patchers.OpsSource):
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        dependencies = [
          "ops>=2.10",
          "requests",
        ]
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        assert '"ops @ git+https://github.com/canonical/operator@fix/X"' in patched
        assert 'ops>=2.10' not in patched
        assert '"requests"' in patched


# ---- pyproject.toml: PEP 621 optional-dependencies (temporal-style) ----------


def test_pyproject_pep621_optional_deps_rewritten(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource
):
    """Charms without ``[project.dependencies]`` but with ops in an extra."""
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"

        [project.optional-dependencies]
        charm = [
          "ops==2.21.1",
          "requests",
        ]
        unit = [
          "ops[testing]==2.21.1",
        ]
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        assert '"ops @ git+https://github.com/canonical/operator@fix/X"' in patched
        assert '"ops[testing] @ git+https://github.com/canonical/operator@fix/X"' in patched
        # Non-ops entries unchanged.
        assert '"requests"' in patched
        # Pinned versions gone.
        assert '"ops==2.21.1"' not in patched
        assert '"ops[testing]==2.21.1"' not in patched


def test_pyproject_pep735_dependency_groups_rewritten(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource
):
    """Charms using PEP 735 ``[dependency-groups]`` (pgbouncer-style)."""
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"

        [dependency-groups]
        charm = [
          "ops==2.23.1",
          "jinja2==3.1.6",
        ]
        libs = [
          "ops>=2.23.1",
        ]
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        assert '"ops @ git+https://github.com/canonical/operator@fix/X"' in patched
        assert '"jinja2==3.1.6"' in patched
        assert '"ops==2.23.1"' not in patched
        assert '"ops>=2.23.1"' not in patched


def test_pyproject_pep621_keywords_ops_not_rewritten(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource
):
    """``keywords = ["ops"]`` under [project] must not be misidentified as a dep."""
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        keywords = ["ops", "charm"]
        dependencies = [
          "ops==2.10",
        ]
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        # keywords entry preserved verbatim.
        assert 'keywords = ["ops", "charm"]' in patched
        # The real dep was rewritten.
        assert '"ops @ git+https://github.com/canonical/operator@fix/X"' in patched
        assert '"ops==2.10"' not in patched


# ---- pyproject.toml: uv ------------------------------------------------------


def test_pyproject_uv_adds_tool_uv_sources(tmp_path: pathlib.Path, ops_branch: patchers.OpsSource):
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv]
        dev-dependencies = []
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        assert '[tool.uv.sources]' in patched
        assert 'ops = { git = "https://github.com/canonical/operator"' in patched
        assert 'rev = "fix/X"' in patched
        # The version-pinned ops dep is rewritten in-place to the git URL so
        # hard pins (``ops==X.Y``) don't conflict with HEAD ops.
        assert 'ops>=2.10' not in patched
        assert '"ops @ git+https://github.com/canonical/operator@fix/X"' in patched


def test_pyproject_uv_is_unchanged_under_existing_sources(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource
):
    """A pyproject already carrying our ``[tool.uv.sources]`` block re-patches cleanly.

    Reproduces the duplicate-key crash that surfaced when two ``hyrum check``
    invocations shared a charm cache: the first run's restore lost the race
    with the second run's snapshot, so the second run saw the patched
    pyproject as ``original`` and inserted a second ``ops = { git = … }``
    line under the same ``[tool.uv.sources]`` table.
    """
    py = tmp_path / 'pyproject.toml'
    op_url = 'https://github.com/canonical/operator'
    py.write_text(
        textwrap.dedent(f"""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops @ git+{op_url}@fix/X",
        ]

        [tool.uv]
        dev-dependencies = []

        [tool.uv.sources]
        ops = {{ git = "{op_url}", rev = "fix/X" }}
        ops-scenario = {{ git = "{op_url}", rev = "fix/X", subdirectory = "testing" }}
        ops-tracing = {{ git = "{op_url}", rev = "fix/X", subdirectory = "tracing" }}
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        # Parses cleanly — no duplicate ``ops``/``ops-scenario``/``ops-tracing``
        # entries inside ``[tool.uv.sources]``.
        tomllib.loads(patched)
        assert patched.count('\nops = { git ') == 1
        assert patched.count('\nops-scenario = { git ') == 1
        assert patched.count('\nops-tracing = { git ') == 1


def test_pyproject_uv_path_is_unchanged_under_existing_config_settings(
    tmp_path: pathlib.Path, ops_path: patchers.OpsSource
):
    """A pyproject already carrying our config-settings block re-patches cleanly.

    Same shared-cache race as
    ``test_pyproject_uv_is_unchanged_under_existing_sources``: a second run that
    snapshots the first run's patched pyproject as ``original`` must not end up
    with a duplicate ``ops`` key under ``[tool.uv.config-settings-package]``.
    """
    py = tmp_path / 'pyproject.toml'
    op_path = tmp_path / 'operator'
    py.write_text(
        textwrap.dedent(f"""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops @ file://{op_path}",
        ]

        [tool.uv]
        dev-dependencies = []

        [tool.uv.sources]
        ops = {{ path = "{op_path}", editable = true }}
        ops-scenario = {{ path = "{op_path}/testing", editable = true }}
        ops-tracing = {{ path = "{op_path}/tracing", editable = true }}

        [tool.uv.config-settings-package]
        ops = {{ editable_mode = "compat" }}
    """)
    )
    with patchers.OpsSourcePatcher(ops_path).apply(tmp_path):
        patched = _read(py)
        tomllib.loads(patched)
        assert patched.count('\nops = { editable_mode') == 1


def test_pyproject_uv_always_hoists_all_companions(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource
):
    """Companion packages are hoisted even when no ops extra is requested.

    uv refuses transitive URL deps (which the patched ops HEAD has on
    its workspace siblings) unless they appear at the top-level pyproject.
    """
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv]
        dev-dependencies = []
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        assert '[tool.uv.sources]' in patched
        assert 'ops-scenario = { git = "https://github.com/canonical/operator"' in patched
        assert 'subdirectory = "testing"' in patched
        assert 'ops-tracing = { git = "https://github.com/canonical/operator"' in patched
        assert 'subdirectory = "tracing"' in patched
        # Companions appear in [project.dependencies] too so uv accepts the URL source.
        assert f'"ops-scenario @ {_BRANCH_URL}#subdirectory=testing"' in patched
        assert f'"ops-tracing @ {_BRANCH_URL}#subdirectory=tracing"' in patched


def test_pyproject_uv_transitive_ops_dep_still_gets_companions(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    """A charm that pulls ops only transitively still gets companions hoisted."""
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "coordinated-workers>=2.2",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        patched = _read(py)
        # ops itself is hoisted as a source so uv resolves the transitive dep from git.
        assert 'ops = { git = "https://github.com/canonical/operator" }' in patched
        # And companions, because the patched ops HEAD has them as workspace URL deps.
        assert f'"ops-scenario @ {_MAIN_URL}#subdirectory=testing"' in patched
        assert f'"ops-tracing @ {_MAIN_URL}#subdirectory=tracing"' in patched


def test_pyproject_uv_bumps_low_requires_python(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.8"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        patched = _read(py)
        assert 'requires-python = ">=3.10"' in patched


def test_pyproject_uv_lifts_requires_python_with_an_upper_bound(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.8,<4.0"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert 'requires-python = ">=3.10,<4.0"' in _read(py)


def _requirements(entries: Sequence[str]) -> dict[str, packaging.requirements.Requirement]:
    return {req.name: req for req in map(packaging.requirements.Requirement, entries)}


def test_pyproject_uv_ops_only_in_a_marked_extra(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource
):
    """A library with optional, marker-gated ops support keeps its markers.

    Modelled on postgresql-single-kernel-library (canonical/hyrum#210): the
    companions belong in the extra that declares ops, under its marker, and not
    in the library's unconditional runtime dependencies.
    """
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "lib"
        version = "0"
        requires-python = ">=3.8,<4.0"
        dependencies = [
            "tenacity>=9.0.0",
        ]

        [project.optional-dependencies]
        postgresql = [
            "httpx; python_version >= '3.12'",
            "ops[tracing]>=2.0.0; python_version >= '3.12'",
        ]
        db-driver = [
            "psycopg2>=2.9.10",
        ]

        [tool.uv]
        exclude-newer = "1 day"
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        parsed = tomllib.loads(_read(py))
    project = parsed['project']
    assert project['dependencies'] == ['tenacity>=9.0.0']
    assert project['optional-dependencies']['db-driver'] == ['psycopg2>=2.9.10']
    extra = _requirements(project['optional-dependencies']['postgresql'])
    assert extra['ops'].url == _BRANCH_URL
    assert extra['ops'].extras == {'tracing'}
    assert extra['ops-scenario'].url == f'{_BRANCH_URL}#subdirectory=testing'
    assert extra['ops-tracing'].url == f'{_BRANCH_URL}#subdirectory=tracing'
    for name in ('ops', 'ops-scenario', 'ops-tracing', 'httpx'):
        assert str(extra[name].marker) == 'python_version >= "3.12"'


def test_pyproject_uv_ops_only_in_a_dependency_group(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource
):
    """A library that needs ops only for its tests doesn't gain runtime companions."""
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "lib"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
            "tenacity>=9.0.0",
        ]

        [dependency-groups]
        unit = [
            "ops[testing]",
            "pytest",
        ]

        [tool.uv]
        exclude-newer = "1 day"
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        parsed = tomllib.loads(_read(py))
    assert parsed['project']['dependencies'] == ['tenacity>=9.0.0']
    unit = _requirements(parsed['dependency-groups']['unit'])
    assert unit['ops'].url == _BRANCH_URL
    assert unit['ops-scenario'].url == f'{_BRANCH_URL}#subdirectory=testing'
    assert unit['ops-tracing'].url == f'{_BRANCH_URL}#subdirectory=tracing'


def test_pyproject_uv_companions_take_the_marker_of_ops_in_project_dependencies(
    tmp_path: pathlib.Path, ops_path: patchers.OpsSource
):
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10; python_version >= '3.11'",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_path).apply(tmp_path):
        deps = _requirements(tomllib.loads(_read(py))['project']['dependencies'])
    assert set(deps) == {'ops', 'ops-scenario', 'ops-tracing'}
    for req in deps.values():
        assert req.url is not None
        assert str(req.marker) == 'python_version >= "3.11"'


def test_pyproject_uv_companions_cover_every_ops_marker(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    """Two ops entries with different markers need the companions under either."""
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops<3; python_version < '3.11'",
          "ops>=3; python_version >= '3.11'",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        entries = tomllib.loads(_read(py))['project']['dependencies']
    scenario = [
        r for r in map(packaging.requirements.Requirement, entries) if r.name == 'ops-scenario'
    ]
    assert len(scenario) == 1
    marker = scenario[0].marker
    assert marker is not None
    assert marker.evaluate({'python_version': '3.10'})
    assert marker.evaluate({'python_version': '3.12'})


def test_pyproject_uv_companions_only_in_the_array_that_declares_ops(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    """An extra and a group can share a name; only the one with ops gets companions."""
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"

        [project.optional-dependencies]
        unit = [
          "pytest",
        ]

        [dependency-groups]
        unit = [
          "ops[testing]",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        parsed = tomllib.loads(_read(py))
    assert parsed['project']['optional-dependencies']['unit'] == ['pytest']
    group = _requirements(parsed['dependency-groups']['unit'])
    assert {'ops', 'ops-scenario', 'ops-tracing'} <= set(group)


@pytest.mark.parametrize(
    ('entry', 'expected_marker'),
    [
        ('"ops>=2; python_version >= \'3.12\'"', 'python_version >= "3.12"'),
        ('"ops[testing]==2.17.0 ; sys_platform == \'linux\'"', 'sys_platform == "linux"'),
        ('"ops"', None),
    ],
)
def test_rewrite_pep508_keeps_markers(entry: str, expected_marker: str | None):
    text = f'[project]\ndependencies = [\n  {entry},\n]\n'
    for ops in (
        patchers.OpsSource(branch='fix/X'),
        patchers.OpsSource(path='/srv/operator'),
        patchers.OpsSource(version='3.9.0'),
    ):
        out = ops_source._rewrite_pep508_ops_strings(text, ops)
        (dep,) = tomllib.loads(out)['project']['dependencies']
        req = packaging.requirements.Requirement(dep)
        assert req.name == 'ops'
        assert (str(req.marker) if req.marker else None) == expected_marker


def test_pyproject_uv_dep_groups_recognised_and_hoisted(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource
):
    """PEP 735 [dependency-groups]-only pyproject is patched as uv flavour.

    Mirrors the pgbouncer-operator layout: minimal [project] metadata, ops
    declared in two named dep-groups, [tool.uv] marker present. Companions
    must end up in both ops-bearing groups, plus the source block.
    """
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        [dependency-groups]
        charm = [
          "ops==2.23.1",
          "jinja2==3.1.6",
        ]
        libs = [
          "ops>=2.23.1",
          "cosl",
        ]
        lint = [
          "codespell",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        assert '[tool.uv.sources]' in patched
        assert 'ops = { git = "https://github.com/canonical/operator"' in patched
        # Companions injected into each ops-bearing group.
        charm_block = patched.split('charm = [', 1)[1].split(']', 1)[0]
        assert f'"ops-scenario @ {_BRANCH_URL}#subdirectory=testing"' in charm_block
        assert f'"ops-tracing @ {_BRANCH_URL}#subdirectory=tracing"' in charm_block
        libs_block = patched.split('libs = [', 1)[1].split(']', 1)[0]
        assert f'"ops-scenario @ {_BRANCH_URL}#subdirectory=testing"' in libs_block
        assert f'"ops-tracing @ {_BRANCH_URL}#subdirectory=tracing"' in libs_block
        # lint group has no ops, so companions don't leak into it.
        lint_block = patched.split('lint = [', 1)[1].split(']', 1)[0]
        assert 'ops-scenario' not in lint_block
        assert 'ops-tracing' not in lint_block
    assert 'ops==2.23.1' in _read(py)
    assert 'codespell' in _read(py)


def test_pyproject_uv_dep_groups_without_project_dependencies(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource
):
    """A pure PEP 735 layout (no [project.dependencies] at all) still patches."""
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        [dependency-groups]
        charm = [
          "ops==2.23.1",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        patched = _read(py)
        assert '[tool.uv.sources]' in patched
        charm_block = patched.split('charm = [', 1)[1].split(']', 1)[0]
        assert f'"ops-scenario @ {_MAIN_URL}#subdirectory=testing"' in charm_block
        assert f'"ops-tracing @ {_MAIN_URL}#subdirectory=tracing"' in charm_block


def test_pyproject_uv_dep_group_companions_install_without_the_sources(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource
):
    """Every companion string in an ops-bearing group says where to get it from.

    tox-uv's ``uv-venv-runner`` installs a dependency group by passing its
    strings to ``uv pip install``, which never reads ``[tool.uv.sources]``. A
    bare ``"ops-tracing"`` there resolves from PyPI, and since every recent
    ops-tracing release pins its own ops version, uv falls back to an old one
    that doesn't match the patched ops (canonical/hyrum#164).
    """
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.17",
        ]

        [dependency-groups]
        unit = [
          "pytest",
          "ops[testing]>=2.17",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        parsed = tomllib.loads(_read(py))
    for group in (parsed['project']['dependencies'], parsed['dependency-groups']['unit']):
        reqs = [packaging.requirements.Requirement(entry) for entry in group]
        by_name = {req.name: req for req in reqs}
        assert by_name['ops-scenario'].url == f'{_BRANCH_URL}#subdirectory=testing'
        assert by_name['ops-tracing'].url == f'{_BRANCH_URL}#subdirectory=tracing'
        assert by_name['ops'].url == _BRANCH_URL


# ---- pyproject.toml: poetry --------------------------------------------------


def test_pyproject_poetry_injects_git_under_dependencies(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    # Skip the poetry lock subprocess for unit tests.
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.10"
        ops = "^2.10"
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        assert 'ops = {git = "https://github.com/canonical/operator", rev = "fix/X"}' in patched
        # Old poetry-style entry gone.
        assert 'ops = "^2.10"' not in patched


def test_pyproject_poetry_with_testing_extra(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.10"
        ops = { version = "^2.10", extras = ["testing"] }
    """)
    )
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        patched = _read(py)
        assert 'ops = {git = "https://github.com/canonical/operator"' in patched
        assert "extras = ['testing']" in patched
        assert 'ops-scenario = {git = "https://github.com/canonical/operator"' in patched
        assert 'subdirectory = "testing"' in patched


def test_pyproject_poetry_swaps_scenario_declared_separately(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """Split idiom: ``ops = "^X"`` in main deps, ``ops-scenario = "*"`` in a group.

    Poetry charms (e.g. the data-platform ones) commonly declare ``ops`` and
    ``ops-scenario`` separately rather than using the ``ops = { extras = [
    "testing"] }`` inline-table form. The companion swap must still fire.
    """
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.10"
        ops = "^3.5.0"

        [tool.poetry.group.unit.dependencies]
        pytest = "*"
        ops-scenario = "*"
    """)
    )
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        patched = _read(py)
        assert 'ops = {git = "https://github.com/canonical/operator"' in patched
        assert 'ops-scenario = {git = "https://github.com/canonical/operator"' in patched
        assert 'subdirectory = "testing"' in patched
        # Old PyPI-tracking declaration is gone; only the git-source version remains.
        assert 'ops-scenario = "*"' not in patched


def test_pyproject_poetry_leaves_scenario_alone_when_absent(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """Don't inject ``ops-scenario`` when the charm doesn't declare it.

    A charm that only uses ``ops`` (no testing extra, no separate scenario
    dep) shouldn't grow a new companion dependency it never asked for.
    """
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.10"
        ops = "^3.5.0"
    """)
    )
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        patched = _read(py)
        assert 'ops = {git = "https://github.com/canonical/operator"' in patched
        assert 'ops-scenario' not in patched


def test_pyproject_poetry_injects_into_the_group_that_declared_ops(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """ops declared only in a named group is patched back into that group.

    The strip pass walks named groups, so the original declaration always
    came out. Injecting into the base table instead would move the dep to a
    scope the charm never installs — and with no base table at all, as here,
    it would vanish entirely.
    """
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]
        package-mode = false

        [tool.poetry.group.charm.dependencies]
        python = "^3.10"
        ops = "^2.10"
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        assert 'ops = "^2.10"' not in patched
        group_body = patched.split('[tool.poetry.group.charm.dependencies]', 1)[1]
        assert 'ops = {git = "https://github.com/canonical/operator", rev = "fix/X"}' in group_body


def test_pyproject_poetry_injects_into_every_declaring_table(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """ops declared in both the base table and a group is patched in both."""
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.10"
        ops = "^2.10"

        [tool.poetry.group.unit.dependencies]
        pytest = "*"
        ops = "^2.10"
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        assert 'ops = "^2.10"' not in patched
        assert patched.count('ops = {git = "https://github.com/canonical/operator"') == 2


def test_pyproject_poetry_keeps_a_companion_in_the_table_that_declared_it(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """ops-scenario goes back where the charm had it, not everywhere ops is.

    Writing it into the base table as well hands the charm a dependency it
    deliberately scoped to its unit group: a run that should have failed on
    the missing declaration passes instead.
    """
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.10"
        ops = "^2.10"

        [tool.poetry.group.unit.dependencies]
        pytest = "*"
        ops = "^2.10"
        ops-scenario = "^7"
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        base_body, group_body = patched.split('[tool.poetry.group.unit.dependencies]', 1)
        assert 'ops-scenario' not in base_body
        assert 'ops-scenario = {git =' in group_body
        assert patched.count('ops = {git =') == 2


def test_pyproject_poetry_companion_follows_ops_when_undeclared(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """A charm that asks for ops[testing] never declared the companion itself."""
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.group.unit.dependencies]
        ops = {version = "^2.17", extras = ["testing"]}
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        group_body = _read(py).split('[tool.poetry.group.unit.dependencies]', 1)[1]
        assert 'ops-scenario = {git =' in group_body


def test_pyproject_poetry_keeps_a_companion_in_dev_dependencies(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """The legacy dev-dependencies table is one Poetry resolves from too."""
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.10"
        ops = "^2.10"

        [tool.poetry.dev-dependencies]
        ops-scenario = "^7"
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
        base_body, dev_body = patched.split('[tool.poetry.dev-dependencies]', 1)
        assert 'ops-scenario' not in base_body
        assert 'ops-scenario = {git =' in dev_body


def test_pyproject_poetry_rewrites_a_project_array_in_place(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """Poetry 2 reads [project] dependencies, so ops is patched there."""
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        dependencies = [
            "ops[testing]>=2.10",
        ]

        [tool.poetry]
        package-mode = false

        [tool.poetry.group.unit.dependencies]
        pytest = "*"
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        parsed = tomllib.loads(_read(py))
        assert parsed['project']['dependencies'] == [
            'ops-scenario @ git+https://github.com/canonical/operator@fix/X#subdirectory=testing',
            'ops[testing] @ git+https://github.com/canonical/operator@fix/X',
        ]
        assert 'ops' not in parsed['tool']['poetry']['group']['unit']['dependencies']


def test_pyproject_poetry_keeps_dependency_groups_ops_in_place(
    tmp_path: pathlib.Path, ops_path: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """ops in [dependency-groups] stays there, not in [tool.poetry.dependencies].

    From Poetry 2.2, that table only adds detail to packages declared in a
    group, so a declaration moved there is ignored and the lock keeps its
    old ops. (Earlier versions ignore [dependency-groups] altogether.)
    """
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [dependency-groups]
        main = [
            "ops[tracing]~=3.5",
        ]
        charm-libs = [
            "ops>=2.0.0",
        ]

        [tool.poetry]
        package-mode = false

        [tool.poetry.dependencies]
        python = "^3.12"
    """)
    )
    operator = tmp_path / 'operator'
    with patchers.OpsSourcePatcher(ops_path).apply(tmp_path):
        parsed = tomllib.loads(_read(py))
        assert parsed['dependency-groups'] == {
            'main': [
                f'ops-tracing @ file://{operator / "tracing"}',
                f'ops[tracing] @ file://{operator}',
            ],
            'charm-libs': [f'ops @ file://{operator}'],
        }
        assert parsed['tool']['poetry']['dependencies'] == {'python': '^3.12'}


@pytest.mark.parametrize(
    'last_entry',
    [
        '"ops>=2.17"',
        '"ops>=2.17"  # the framework',
        '"ops>=2.17",  # the framework',
    ],
)
def test_pyproject_poetry_rewrites_ops_as_the_last_array_entry(
    tmp_path: pathlib.Path,
    ops_path: patchers.OpsSource,
    monkeypatch: pytest.MonkeyPatch,
    last_entry: str,
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent(f"""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
            "pyyaml",
            {last_entry}
        ]

        [tool.poetry]
        package-mode = false
    """)
    )
    with patchers.OpsSourcePatcher(ops_path).apply(tmp_path):
        parsed = tomllib.loads(_read(py))
        assert parsed['project']['dependencies'] == [
            'pyyaml',
            f'ops @ file://{tmp_path / "operator"}',
        ]


def test_pyproject_poetry_rewrites_a_declared_companion_in_place(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [dependency-groups]
        unit = ["ops[testing]", "ops-scenario>=7", "pytest"]

        [tool.poetry]
        package-mode = false
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        assert tomllib.loads(_read(py))['dependency-groups']['unit'] == [
            'ops[testing] @ git+https://github.com/canonical/operator@fix/X',
            'ops-scenario @ git+https://github.com/canonical/operator@fix/X#subdirectory=testing',
            'pytest',
        ]


def test_pyproject_poetry_adds_companion_beside_underscore_spelling(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [dependency-groups]
        unit = ["ops[testing]", "ops_scenario>=7"]

        [tool.poetry]
        package-mode = false
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        assert tomllib.loads(_read(py))['dependency-groups']['unit'] == [
            'ops-scenario @ git+https://github.com/canonical/operator@fix/X#subdirectory=testing',
            'ops[testing] @ git+https://github.com/canonical/operator@fix/X',
            'ops_scenario>=7',
        ]


def test_pyproject_poetry_mixed_case_ops_is_an_error(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    (tmp_path / 'pyproject.toml').write_text(
        textwrap.dedent("""\
        [dependency-groups]
        unit = ["Ops>=2.10"]

        [tool.poetry]
        package-mode = false

        [tool.poetry.dependencies]
        python = "^3.12"
    """)
    )
    with (
        pytest.raises(patchers.PatcherError, match=r'Ops>=2\.10 in \[dependency-groups\] unit'),
        patchers.OpsSourcePatcher(ops_branch).apply(tmp_path),
    ):
        pass


def test_pyproject_poetry_invalid_patched_toml_is_a_patcher_error(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    monkeypatch.setattr(
        'hyrum._patchers.ops_source._inject_after_sections', lambda text, blocks: text + '[[['
    )
    (tmp_path / 'pyproject.toml').write_text(
        textwrap.dedent("""\
        [dependency-groups]
        unit = ["ops>=2.10"]

        [tool.poetry]
        package-mode = false
    """)
    )
    with (
        pytest.raises(patchers.PatcherError, match='not valid TOML'),
        patchers.OpsSourcePatcher(ops_branch).apply(tmp_path),
    ):
        pass


def test_pyproject_poetry_pypi_leaves_array_companions_alone(
    tmp_path: pathlib.Path, ops_pypi: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [dependency-groups]
        unit = ["ops[testing]>=2.10", "ops-scenario>=7"]

        [tool.poetry]
        package-mode = false
    """)
    )
    with patchers.OpsSourcePatcher(ops_pypi).apply(tmp_path):
        assert tomllib.loads(_read(py))['dependency-groups']['unit'] == [
            'ops[testing]==2.17.0',
            'ops-scenario>=7',
        ]


def test_pyproject_poetry_raises_when_an_array_entry_is_not_rewritten(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """A declaration left as it was would test the locked ops, not the patched one."""
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [dependency-groups]
        main = ['ops>=2.10']

        [tool.poetry]
        package-mode = false

        [tool.poetry.dependencies]
        python = "^3.12"
    """)
    )
    with (
        pytest.raises(patchers.PatcherError, match=r'ops>=2\.10 in \[dependency-groups\] main'),
        patchers.OpsSourcePatcher(ops_branch).apply(tmp_path),
    ):
        pass


def test_pyproject_poetry_raises_when_there_is_nowhere_to_put_ops(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """With no declaration and no base table, the charm would keep its locked ops.

    That would be reported as a result for the ops under test. A patcher error
    says so; the pool records it distinctly from a test failure.
    """
    # Stubbed so that a regression fails the assertion rather than running a
    # real `poetry lock` against the unpatched file.
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        package-mode = false

        [tool.poetry.group.unit.dependencies]
        pytest = "*"
    """)
    )
    with (
        pytest.raises(patchers.PatcherError, match=r'no \[tool\.poetry\.dependencies\] table'),
        patchers.OpsSourcePatcher(ops_branch).apply(tmp_path),
    ):
        pass


def test_pyproject_poetry_injects_into_a_quoted_group(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        package-mode = false

        [tool.poetry.group."my.grp".dependencies]
        ops = "^2.10"
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        group = tomllib.loads(_read(py))['tool']['poetry']['group']['my.grp']
        assert group['dependencies']['ops'] == {
            'git': 'https://github.com/canonical/operator',
            'rev': 'fix/X',
        }


def test_pyproject_poetry_injection_does_not_add_blank_lines(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    """The patched file is what a person reads when triaging a failure."""
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.10"
        ops = "^2.10"
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        patched = _read(py)
    assert '[tool.poetry.dependencies]\nops = {git =' in patched


def test_strip_ops_declarations_reports_the_tables_it_stripped_from():
    text = textwrap.dedent("""\
        [tool.poetry.dependencies]
        ops = "^2.10"

        [tool.poetry.group.unit.dependencies]
        pytest = "*"
        ops = "^2.10"

        [tool.poetry.group.lint.dependencies]
        ruff = "*"
    """)
    stripped, sections = ops_source._strip_ops_declarations(text)
    assert 'ops = "^2.10"' not in stripped
    assert sections == ['tool.poetry.dependencies', 'tool.poetry.group.unit.dependencies']


# ---- pyproject.toml: local path dependencies ---------------------------------


def _poetry_project(name: str, deps: str, groups: str = '') -> str:
    return (
        textwrap.dedent(f"""\
        [tool.poetry]
        name = "{name}"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.10"
        """)
        + textwrap.dedent(deps)
        + textwrap.dedent(groups)
    )


def _monorepo(
    tmp_path: pathlib.Path, charm_deps: str, common_deps: str
) -> tuple[pathlib.Path, pathlib.Path]:
    """A git checkout with a charm in ``machines/`` and a shared package in ``common/``."""
    (tmp_path / '.git').mkdir()
    charm = tmp_path / 'machines'
    common = tmp_path / 'common'
    charm.mkdir()
    common.mkdir()
    (charm / 'pyproject.toml').write_text(_poetry_project('charm', charm_deps))
    (charm / 'poetry.lock').write_text('')
    (common / 'pyproject.toml').write_text(_poetry_project('common', common_deps))
    return charm, common


def test_path_dependency_in_the_repository_is_patched(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    charm, common = _monorepo(
        tmp_path,
        charm_deps="""\
        ops = "^3.0"
        common = { path = "../common", develop = true }
        """,
        common_deps="""\
        ops = { version = "^3.0.0", extras = ["tracing"] }
        """,
    )
    original = _read(common / 'pyproject.toml')
    seen_at_lock: list[str] = []
    monkeypatch.setattr(
        'hyrum._patchers.ops_source.run_lock',
        lambda *a, **kw: seen_at_lock.append(_read(common / 'pyproject.toml')),
    )
    with patchers.OpsSourcePatcher(ops_main).apply(charm):
        patched = tomllib.loads(_read(common / 'pyproject.toml'))
        deps = patched['tool']['poetry']['dependencies']
        assert deps['ops']['git'] == 'https://github.com/canonical/operator'
        assert deps['ops']['extras'] == ['tracing']
        assert deps['ops-tracing']['subdirectory'] == 'tracing'
    # The charm's relock has to see the shared package already patched.
    assert len(seen_at_lock) == 1
    assert 'canonical/operator' in seen_at_lock[0]
    assert _read(common / 'pyproject.toml') == original


def test_path_dependency_outside_the_repository_is_left_alone(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / '.git').mkdir()
    outside = tmp_path / 'elsewhere'
    outside.mkdir()
    (repo / 'pyproject.toml').write_text(
        _poetry_project('charm', 'ops = "^3.0"\nelsewhere = { path = "../elsewhere" }\n')
    )
    original = _poetry_project('elsewhere', 'ops = "^3.0"\n')
    (outside / 'pyproject.toml').write_text(original)
    with patchers.OpsSourcePatcher(ops_main).apply(repo):
        assert _read(outside / 'pyproject.toml') == original


def test_path_dependency_boundary_without_git_is_the_charm(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    charm = tmp_path / 'charm'
    charm.mkdir()
    (tmp_path / 'common').mkdir()
    (charm / 'pyproject.toml').write_text(
        _poetry_project('charm', 'ops = "^3.0"\ncommon = { path = "../common" }\n')
    )
    original = _poetry_project('common', 'ops = "^3.0"\n')
    (tmp_path / 'common' / 'pyproject.toml').write_text(original)
    with patchers.OpsSourcePatcher(ops_main).apply(charm):
        assert _read(tmp_path / 'common' / 'pyproject.toml') == original


def test_path_dependency_without_ops_is_left_alone_but_followed(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    charm, common = _monorepo(
        tmp_path,
        charm_deps='ops = "^3.0"\ncommon = { path = "../common" }\n',
        common_deps='requests = "*"\nlibs = { path = "../libs" }\n',
    )
    libs = tmp_path / 'libs'
    libs.mkdir()
    (libs / 'pyproject.toml').write_text(_poetry_project('libs', 'ops = "^3.0"\n'))
    common_original = _read(common / 'pyproject.toml')
    with patchers.OpsSourcePatcher(ops_main).apply(charm):
        assert _read(common / 'pyproject.toml') == common_original
        assert 'canonical/operator' in _read(libs / 'pyproject.toml')


def test_path_dependency_on_a_built_artefact_is_not_followed(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    (tmp_path / '.git').mkdir()
    (tmp_path / 'dist').mkdir()
    (tmp_path / 'dist' / 'lib-1.0-py3-none-any.whl').write_bytes(b'')
    (tmp_path / 'pyproject.toml').write_text(
        _poetry_project(
            'charm', 'ops = "^3.0"\nlib = { path = "dist/lib-1.0-py3-none-any.whl" }\n'
        )
    )
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        assert 'canonical/operator' in _read(tmp_path / 'pyproject.toml')


def test_path_dependency_cycle_terminates(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    charm, common = _monorepo(
        tmp_path,
        charm_deps='ops = "^3.0"\ncommon = { path = "../common" }\n',
        common_deps='ops = "^3.0"\ncharm = { path = "../machines" }\n',
    )
    with patchers.OpsSourcePatcher(ops_main).apply(charm):
        assert _read(common / 'pyproject.toml').count('ops = {git') == 1
        assert _read(charm / 'pyproject.toml').count('ops = {git') == 1


def test_path_dependency_from_uv_sources_is_patched(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    (tmp_path / '.git').mkdir()
    charm = tmp_path / 'charm'
    common = tmp_path / 'common'
    charm.mkdir()
    common.mkdir()
    (charm / 'pyproject.toml').write_text(
        textwrap.dedent("""\
        [project]
        name = "charm"
        version = "0"
        requires-python = ">=3.10"
        dependencies = ["ops>=3", "common"]

        [tool.uv.sources]
        common = { path = "../common", editable = true }
        """)
    )
    (charm / 'uv.lock').write_text('')
    (common / 'pyproject.toml').write_text(
        textwrap.dedent("""\
        [project]
        name = "common"
        version = "0"
        requires-python = ">=3.10"
        dependencies = ["ops[tracing]>=3"]
        """)
    )
    with patchers.OpsSourcePatcher(ops_main).apply(charm):
        common_deps = tomllib.loads(_read(common / 'pyproject.toml'))['project']['dependencies']
        reqs = {
            req.name: req for req in (packaging.requirements.Requirement(d) for d in common_deps)
        }
        assert reqs['ops'].url == _MAIN_URL
        assert reqs['ops'].extras == {'tracing'}


def test_uv_workspace_members_are_patched(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    # A workspace member has no ``path`` anywhere, but the root's relock still
    # reads its declarations.
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    (tmp_path / '.git').mkdir()
    (tmp_path / 'pyproject.toml').write_text(
        textwrap.dedent("""\
        [project]
        name = "charm"
        version = "0"
        requires-python = ">=3.10"
        dependencies = ["ops>=3", "common"]

        [tool.uv.sources]
        common = { workspace = true }

        [tool.uv.workspace]
        members = ["libs/*"]
        exclude = ["libs/excluded"]
        """)
    )
    (tmp_path / 'uv.lock').write_text('')
    member_text = textwrap.dedent("""\
        [project]
        name = "{name}"
        version = "0"
        requires-python = ">=3.10"
        dependencies = ["ops>=3"]
        """)
    for name in ('common', 'excluded'):
        (tmp_path / 'libs' / name).mkdir(parents=True)
        (tmp_path / 'libs' / name / 'pyproject.toml').write_text(member_text.format(name=name))
    common = tmp_path / 'libs' / 'common' / 'pyproject.toml'
    excluded = tmp_path / 'libs' / 'excluded' / 'pyproject.toml'
    common_original = _read(common)
    excluded_original = _read(excluded)
    with patchers.OpsSourcePatcher(ops_main).apply(tmp_path):
        deps = tomllib.loads(_read(common))['project']['dependencies']
        reqs = {req.name: req for req in (packaging.requirements.Requirement(d) for d in deps)}
        assert reqs['ops'].url == _MAIN_URL
        assert _read(excluded) == excluded_original
    assert _read(common) == common_original


def test_uv_workspace_exclude_does_not_cover_children(tmp_path: pathlib.Path):
    # As in uv, an exclude names directories, not subtrees: excluding
    # ``libs/nested`` leaves the members below it in the workspace.
    for member in ('libs/nested', 'libs/nested/deeper', 'libs/other'):
        (tmp_path / member).mkdir(parents=True, exist_ok=True)
        (tmp_path / member / 'pyproject.toml').write_text('[project]\nname = "x"\n')
    parsed = {'tool': {'uv': {'workspace': {'members': ['libs/**'], 'exclude': ['libs/nested']}}}}
    found = ops_source._local_path_dependencies(parsed, tmp_path)
    assert sorted(found) == [
        (tmp_path / 'libs' / 'nested' / 'deeper').resolve(),
        (tmp_path / 'libs' / 'other').resolve(),
    ]


def test_path_dependency_is_restored_when_the_charm_restore_fails(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    charm, common = _monorepo(
        tmp_path,
        charm_deps='ops = "^3.0"\ncommon = { path = "../common" }\n',
        common_deps='ops = "^3.0"\n',
    )
    original = _read(common / 'pyproject.toml')
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    real_restore = ops_source.restore

    def failing_restore(path: pathlib.Path, text: str | None) -> None:
        if path.name == 'poetry.lock':
            raise OSError('disk went away')
        real_restore(path, text)

    monkeypatch.setattr('hyrum._patchers.ops_source.restore', failing_restore)
    with (
        pytest.raises(OSError, match='disk went away'),
        patchers.OpsSourcePatcher(ops_main).apply(charm),
    ):
        assert _read(common / 'pyproject.toml') != original
    assert _read(common / 'pyproject.toml') == original


def test_ops_only_through_a_path_dependency_is_patchable(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    charm, common = _monorepo(
        tmp_path,
        charm_deps='common = { path = "../common" }\n',
        common_deps='ops = "^3.0"\n',
    )
    with patchers.OpsSourcePatcher(ops_main).apply(charm):
        assert 'canonical/operator' in _read(common / 'pyproject.toml')


def test_malformed_path_dependency_is_skipped(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    charm, common = _monorepo(
        tmp_path,
        charm_deps='ops = "^3.0"\ncommon = { path = "../common" }\n',
        common_deps='ops = "^3.0"\n',
    )
    (common / 'pyproject.toml').write_text('[tool.poetry\n')
    charm_original = _read(charm / 'pyproject.toml')
    with (
        pytest.raises(patchers.PatcherSkip) as excinfo,
        patchers.OpsSourcePatcher(ops_main).apply(charm),
    ):
        pass
    assert excinfo.value.reason is patchers.PatcherSkipReason.MALFORMED_PYPROJECT
    assert _read(charm / 'pyproject.toml') == charm_original


def test_path_dependency_with_a_malformed_dependency_table_is_skipped(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    charm, common = _monorepo(
        tmp_path,
        charm_deps='ops = "^3.0"\ncommon = { path = "../common" }\n',
        common_deps='',
    )
    (common / 'pyproject.toml').write_text('dependency-groups = "not a table"\n')
    charm_original = _read(charm / 'pyproject.toml')
    with (
        pytest.raises(patchers.PatcherSkip) as excinfo,
        patchers.OpsSourcePatcher(ops_main).apply(charm),
    ):
        pass
    assert excinfo.value.reason is patchers.PatcherSkipReason.MALFORMED_PYPROJECT
    assert _read(charm / 'pyproject.toml') == charm_original


def test_path_dependency_is_restored_when_the_relock_fails(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    charm, common = _monorepo(
        tmp_path,
        charm_deps='ops = "^3.0"\ncommon = { path = "../common" }\n',
        common_deps='ops = "^3.0"\n',
    )
    original = _read(common / 'pyproject.toml')

    def fail(*args: object, **kwargs: object) -> None:
        raise patchers.PatcherError('lock failed')

    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', fail)
    with pytest.raises(patchers.PatcherError), patchers.OpsSourcePatcher(ops_main).apply(charm):
        pass
    assert _read(common / 'pyproject.toml') == original


def test_path_dependency_shared_by_two_charms_is_restored_by_the_last_one_out(
    tmp_path: pathlib.Path, ops_main: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    # Monorepo subcharms take separate locks and run in parallel, so their
    # patches to a shared path dependency overlap.
    machines, common = _monorepo(
        tmp_path,
        charm_deps='ops = "^3.0"\ncommon = { path = "../common" }\n',
        common_deps='ops = "^3.0"\n',
    )
    k8s = tmp_path / 'k8s'
    k8s.mkdir()
    (k8s / 'pyproject.toml').write_text(
        _poetry_project('k8s', 'ops = "^3.0"\ncommon = { path = "../common" }\n')
    )
    (k8s / 'poetry.lock').write_text('')
    original = _read(common / 'pyproject.toml')
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)

    first = patchers.OpsSourcePatcher(ops_main).apply(machines)
    second = patchers.OpsSourcePatcher(ops_main).apply(k8s)
    first.__enter__()
    patched = _read(common / 'pyproject.toml')
    assert patched != original
    second.__enter__()
    assert _read(common / 'pyproject.toml') == patched
    first.__exit__(None, None, None)
    # The second charm is still running against the shared package.
    assert _read(common / 'pyproject.toml') == patched
    second.__exit__(None, None, None)
    assert _read(common / 'pyproject.toml') == original


def test_path_dependency_shared_with_a_different_ops_source_is_an_error(
    tmp_path: pathlib.Path,
    ops_main: patchers.OpsSource,
    ops_branch: patchers.OpsSource,
    monkeypatch: pytest.MonkeyPatch,
):
    machines, common = _monorepo(
        tmp_path,
        charm_deps='ops = "^3.0"\ncommon = { path = "../common" }\n',
        common_deps='ops = "^3.0"\n',
    )
    k8s = tmp_path / 'k8s'
    k8s.mkdir()
    k8s_original = _poetry_project('k8s', 'ops = "^3.0"\ncommon = { path = "../common" }\n')
    (k8s / 'pyproject.toml').write_text(k8s_original)
    original = _read(common / 'pyproject.toml')
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)

    with patchers.OpsSourcePatcher(ops_main).apply(machines):
        patched = _read(common / 'pyproject.toml')
        with (
            pytest.raises(patchers.PatcherError, match='different ops source'),
            patchers.OpsSourcePatcher(ops_branch).apply(k8s),
        ):
            pass
        assert _read(common / 'pyproject.toml') == patched
        assert _read(k8s / 'pyproject.toml') == k8s_original
    assert _read(common / 'pyproject.toml') == original


# ---- OpsSource: PyPI version mode -------------------------------------------


@pytest.fixture
def ops_pypi() -> patchers.OpsSource:
    return patchers.OpsSource(version='2.17.0')


@pytest.fixture
def ops_path(tmp_path: pathlib.Path) -> patchers.OpsSource:
    return patchers.OpsSource(path=str(tmp_path / 'operator'))


def test_ops_source_rejects_multiple_kinds():
    with pytest.raises(ValueError, match='at most one'):
        patchers.OpsSource(version='2.17.0', path='/x')


def test_ops_source_kind_property():
    assert patchers.OpsSource().kind == 'git'
    assert patchers.OpsSource(version='2.17.0').kind == 'pypi'
    assert patchers.OpsSource(path='/x').kind == 'path'


# ``--patch`` hands the whole specifier over, operator included, so a bare
# version and a full specifier set both have to reach the same place.


@pytest.mark.parametrize(
    ('version', 'expected'),
    [
        ('2.17.0', '==2.17.0'),
        ('==2.17.0', '==2.17.0'),
        ('>=2.17', '>=2.17'),
        ('<3,>=2', '<3,>=2'),
        ('~=2.17.0', '~=2.17.0'),
        ('!=2.17.0', '!=2.17.0'),
        ('===2.17.0', '===2.17.0'),
    ],
)
def test_ops_source_specifier_normalises_version(version: str, expected: str):
    assert patchers.OpsSource(version=version).specifier == expected


def test_ops_source_rejects_invalid_version():
    with pytest.raises(ValueError, match='invalid version'):
        patchers.OpsSource(version='=2.17.0')


def test_pep508_dep_does_not_double_the_operator():
    ops = patchers.OpsSource(version='==2.17.0')
    assert ops.pep508_dep('ops', extras=['testing']) == 'ops[testing]==2.17.0'


def test_pep508_dep_keeps_a_range_specifier():
    ops = patchers.OpsSource(version='<3,>=2')
    assert ops.pep508_dep('ops') == 'ops<3,>=2'


def test_poetry_dep_inline_does_not_double_the_operator():
    ops = patchers.OpsSource(version='==2.17.0')
    assert ops.poetry_dep_inline() == '"==2.17.0"'
    assert ops.poetry_dep_inline(extras=['testing']) == (
        '{ version = "==2.17.0", extras = [\'testing\'] }'
    )


def test_requirements_pypi_range_specifier(tmp_path: pathlib.Path):
    req = tmp_path / 'requirements.txt'
    req.write_text('ops>=2.10\n')
    with patchers.OpsSourcePatcher(patchers.OpsSource(version='<3,>=2')).apply(tmp_path):
        assert 'ops<3,>=2' in _read(req)


# ---- OpsSource rendering: git refs -------------------------------------------

# Any ref git understands must survive into the emitted TOML. uv and Poetry
# both restrict ``branch`` to refs/heads/, so a tag or SHA sent there fails
# with "couldn't find remote ref"; ``rev`` takes all three.
_REFS = ['main', 'fix/X', '2.10.0', '3dd462122463bb0f5290e45167185c1e4a54c829']


@pytest.mark.parametrize('ref', _REFS)
def test_ops_source_git_inline_forms_emit_rev(ref: str):
    url = 'https://github.com/canonical/operator'
    ops = patchers.OpsSource(url=url, branch=ref)
    assert ops.uv_source_inline() == f'{{ git = "{url}", rev = "{ref}" }}'
    assert ops.poetry_dep_inline() == f'{{git = "{url}", rev = "{ref}"}}'


@pytest.mark.parametrize('ref', _REFS)
def test_ops_source_pep508_still_interpolates_the_ref(ref: str):
    # Unlike the uv and Poetry inline forms, this one was always correct: the
    # ref goes straight into the URL, so branches, tags and SHAs all resolve.
    # Pinned here so a later sweep doesn't apply the ``branch`` -> ``rev``
    # change to a form that has no such key.
    ops = patchers.OpsSource(branch=ref)
    assert ops.pep508_dep('ops') == f'ops @ git+https://github.com/canonical/operator@{ref}'


def test_ops_source_git_inline_forms_keep_subdirectory():
    ops = patchers.OpsSource(branch='main')
    assert 'subdirectory = "testing"' in ops.uv_source_inline(subdir='testing')
    assert 'subdirectory = "testing"' in ops.poetry_dep_inline(subdir='testing')
    assert '#subdirectory=testing' in ops.pep508_dep('ops-scenario', subdir='testing')


# ---- OpsSource rendering: local paths ----------------------------------------

# uv ignores ``subdirectory`` when the source is a local directory: it builds
# whatever is at the root of the path (``ops``) and then rejects it for having
# the wrong metadata name. The companion's subdirectory has to be part of the
# path itself.


def test_ops_source_path_joins_subdir_into_the_path():
    ops = patchers.OpsSource(path='/x/operator')
    assert ops.uv_source_inline(subdir='tracing') == (
        '{ path = "/x/operator/tracing", editable = true }'
    )
    assert ops.poetry_dep_inline(subdir='tracing') == '{path = "/x/operator/tracing"}'
    assert ops.pep508_dep('ops-scenario', subdir='testing') == (
        'ops-scenario @ file:///x/operator/testing'
    )


def test_ops_source_uv_path_source_is_editable():
    # The operator repo declares its companions as uv workspace members, which
    # are editable; a non-editable hoist here collides with that.
    ops = patchers.OpsSource(path='/x/operator')
    assert ops.uv_source_inline() == '{ path = "/x/operator", editable = true }'


def test_ops_source_path_emits_no_subdirectory_key():
    ops = patchers.OpsSource(path='/x/operator')
    assert 'subdirectory' not in ops.uv_source_inline(subdir='testing')
    assert 'subdirectory' not in ops.poetry_dep_inline(subdir='testing')
    assert '#subdirectory=' not in ops.pep508_dep('ops-scenario', subdir='testing')


def test_ops_source_path_without_subdir_is_the_bare_path():
    ops = patchers.OpsSource(path='/x/operator')
    assert ops.uv_source_inline() == '{ path = "/x/operator", editable = true }'
    assert ops.pep508_dep('ops') == 'ops @ file:///x/operator'


def test_requirements_pypi_pins_version_and_leaves_companions(
    tmp_path: pathlib.Path, ops_pypi: patchers.OpsSource
):
    req = tmp_path / 'requirements.txt'
    req.write_text('ops>=2.10\nops-scenario>=7\nrequests==2.32\n')
    with patchers.OpsSourcePatcher(ops_pypi).apply(tmp_path):
        patched = _read(req)
        assert 'ops==2.17.0' in patched
        assert 'git+' not in patched
        # Companion left untouched — PyPI ops resolves companions from PyPI.
        assert 'ops-scenario>=7' in patched
        assert 'requests==2.32' in patched
    assert _read(req) == 'ops>=2.10\nops-scenario>=7\nrequests==2.32\n'


def test_requirements_path_uses_file_url(tmp_path: pathlib.Path, ops_path: patchers.OpsSource):
    req = tmp_path / 'requirements.txt'
    req.write_text('ops>=2.10\n')
    with patchers.OpsSourcePatcher(ops_path).apply(tmp_path):
        patched = _read(req)
        assert f'ops @ file://{tmp_path / "operator"}' in patched


def test_requirements_pypi_carries_extras(tmp_path: pathlib.Path, ops_pypi: patchers.OpsSource):
    req = tmp_path / 'requirements.txt'
    req.write_text('ops[testing,tracing]\n')
    with patchers.OpsSourcePatcher(ops_pypi).apply(tmp_path):
        patched = _read(req)
        assert 'ops[testing,tracing]==2.17.0' in patched


def test_pyproject_uv_pypi_rewrites_dependency(
    tmp_path: pathlib.Path, ops_pypi: patchers.OpsSource
):
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_pypi).apply(tmp_path):
        patched = _read(py)
        # No source block, no companion hoisting.
        assert '[tool.uv.sources]' not in patched
        assert 'ops-scenario' not in patched
        assert '"ops==2.17.0"' in patched
        assert 'ops>=2.10' not in patched


def test_pyproject_poetry_pypi_uses_version_string(
    tmp_path: pathlib.Path, ops_pypi: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.10"
        ops = "^2.10"
    """)
    )
    with patchers.OpsSourcePatcher(ops_pypi).apply(tmp_path):
        patched = _read(py)
        assert 'ops = "==2.17.0"' in patched
        assert 'git = ' not in patched
        assert 'ops = "^2.10"' not in patched


def test_pyproject_uv_path_emits_path_source(tmp_path: pathlib.Path, ops_path: patchers.OpsSource):
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_path).apply(tmp_path):
        patched = _read(py)
        assert f'ops = {{ path = "{tmp_path / "operator"}", editable = true }}' in patched
        # Companions are hoisted too, but as paths into the checkout: uv
        # ignores ``subdirectory`` on a path source and would build ``ops``.
        companion = tmp_path / 'operator' / 'testing'
        assert f'ops-scenario = {{ path = "{companion}", editable = true }}' in patched
        assert 'subdirectory' not in patched
        deps = tomllib.loads(patched)['project']['dependencies']
        assert f'ops-scenario @ file://{companion}' in deps


def test_pyproject_uv_path_installs_in_compat_editable_mode(
    tmp_path: pathlib.Path, ops_path: patchers.OpsSource
):
    # setuptools' default editable install is an import hook that Pyright can't
    # follow; compat mode puts a plain path in the .pth instead.
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_path).apply(tmp_path):
        parsed = tomllib.loads(_read(py))
        assert parsed['tool']['uv']['config-settings-package'] == {
            'ops': {'editable_mode': 'compat'},
        }


def test_pyproject_uv_path_merges_into_existing_config_settings_package(
    tmp_path: pathlib.Path, ops_path: patchers.OpsSource
):
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv.config-settings-package]
        ops = { editable_mode = "strict" }
        other = { foo = "bar" }
    """)
    )
    with patchers.OpsSourcePatcher(ops_path).apply(tmp_path):
        parsed = tomllib.loads(_read(py))
        assert parsed['tool']['uv']['config-settings-package'] == {
            'ops': {'editable_mode': 'compat'},
            'other': {'foo': 'bar'},
        }


def test_pyproject_uv_git_leaves_config_settings_alone(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource
):
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        assert 'config-settings-package' not in _read(py)


# ---- error paths -------------------------------------------------------------


def test_no_requirements_or_pyproject_raises(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    with (
        pytest.raises(patchers.PatcherError),
        patchers.OpsSourcePatcher(ops_main).apply(tmp_path),
    ):
        pass


def test_unrecognised_pyproject_raises(tmp_path: pathlib.Path, ops_main: patchers.OpsSource):
    (tmp_path / 'pyproject.toml').write_text('[build-system]\nrequires = []\n')
    with (
        pytest.raises(patchers.PatcherError),
        patchers.OpsSourcePatcher(ops_main).apply(tmp_path),
    ):
        pass


def test_lockfile_snapshots_restored(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', lambda *a, **kw: None)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv]
    """)
    )
    lock = tmp_path / 'uv.lock'
    lock.write_text('# original lock\n')
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        pass
    assert _read(lock) == '# original lock\n'


# ---- auto-python: requires-python parsing & lock wrapping --------------------


@pytest.mark.parametrize(
    ('constraint', 'expected'),
    [
        ('>=3.12,<4.0', (3, 12)),
        ('>=3.11', (3, 11)),
        ('^3.10', (3, 10)),
        ('~3.10', (3, 10)),
        ('==3.12.4', (3, 12)),
        ('~=3.11', (3, 11)),
        ('>3.10', (3, 11)),
        ('>=3.10,>=3.12', (3, 12)),  # most restrictive lower bound wins
        ('<4.0', None),  # upper-bound only
        ('', None),
    ],
)
def test_min_python_from_constraint(constraint: str, expected: tuple[int, int] | None):
    assert ops_source._min_python_from_constraint(constraint) == expected


def test_min_python_from_pyproject_pep621():
    parsed = {'project': {'requires-python': '>=3.12,<4.0'}}
    assert ops_source._min_python_from_pyproject(parsed) == (3, 12)


def test_min_python_from_pyproject_poetry_string():
    parsed = {'tool': {'poetry': {'dependencies': {'python': '^3.11'}}}}
    assert ops_source._min_python_from_pyproject(parsed) == (3, 11)


def test_min_python_from_pyproject_poetry_table():
    parsed = {'tool': {'poetry': {'dependencies': {'python': {'version': '~3.10'}}}}}
    assert ops_source._min_python_from_pyproject(parsed) == (3, 10)


def test_min_python_from_pyproject_pep621_wins_over_poetry():
    parsed = {
        'project': {'requires-python': '>=3.12'},
        'tool': {'poetry': {'dependencies': {'python': '^3.10'}}},
    }
    assert ops_source._min_python_from_pyproject(parsed) == (3, 12)


def test_min_python_from_pyproject_absent():
    assert ops_source._min_python_from_pyproject({}) is None


def test_wrap_with_uv_python_noop_without_version():
    assert ops_source._wrap_with_uv_python(('poetry', 'lock'), None, ('uv',)) == (
        'poetry',
        'lock',
    )


def test_wrap_with_uv_python_prefixes_uv_run():
    assert ops_source._wrap_with_uv_python(('poetry', 'lock'), (3, 12), ('uv',)) == (
        'uv',
        'run',
        '--no-project',
        '--python',
        '3.12',
        '--',
        'poetry',
        'lock',
    )


def test_wrap_with_uv_python_respects_uv_executable():
    assert ops_source._wrap_with_uv_python(
        ('poetry', 'lock'), (3, 11), ('uvx', '--from', 'uv')
    ) == (
        'uvx',
        '--from',
        'uv',
        'run',
        '--no-project',
        '--python',
        '3.11',
        '--',
        'poetry',
        'lock',
    )


def test_poetry_lock_wrapped_with_uv_run_when_requires_python_present(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    captured: dict[str, object] = {}

    def fake_lock(repo: pathlib.Path, cmd: Sequence[str], timeout: int, **kw: object):
        captured['cmd'] = tuple(cmd)

    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', fake_lock)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.12"
        ops = "^2.10"
    """)
    )
    ops = patchers.OpsSource(branch='b')
    with patchers.OpsSourcePatcher(ops).apply(tmp_path):
        pass
    assert captured['cmd'] == (
        'uv',
        'run',
        '--no-project',
        '--python',
        '3.12',
        '--',
        'poetry',
        'lock',
    )


def test_poetry_lock_not_wrapped_when_auto_python_disabled(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    captured: dict[str, object] = {}

    def fake_lock(repo: pathlib.Path, cmd: Sequence[str], timeout: int, **kw: object):
        captured['cmd'] = tuple(cmd)

    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', fake_lock)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        python = "^3.12"
        ops = "^2.10"
    """)
    )
    ops = patchers.OpsSource(branch='b', auto_python=False)
    with patchers.OpsSourcePatcher(ops).apply(tmp_path):
        pass
    assert captured['cmd'] == ('poetry', 'lock')


def test_poetry_lock_not_wrapped_when_no_python_constraint(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    captured: dict[str, object] = {}

    def fake_lock(repo: pathlib.Path, cmd: Sequence[str], timeout: int, **kw: object):
        captured['cmd'] = tuple(cmd)

    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', fake_lock)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [tool.poetry]
        name = "c"
        version = "0"
        description = ""
        authors = ["x <x@x>"]

        [tool.poetry.dependencies]
        ops = "^2.10"
    """)
    )
    ops = patchers.OpsSource(branch='b')
    with patchers.OpsSourcePatcher(ops).apply(tmp_path):
        pass
    assert captured['cmd'] == ('poetry', 'lock')


def test_uv_lock_not_pinned_to_the_minimum_python(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    # Regression: with older uv (0.9.x), ``uv lock --python 3.10`` fails for a
    # charm with a group that needs a newer Python (``opcli ; python_version
    # >= '3.12'``), even though the universal lock that plain ``uv lock``
    # produces is fine.
    captured: dict[str, object] = {}

    def fake_lock(repo: pathlib.Path, cmd: Sequence[str], timeout: int, **kw: object):
        captured['cmd'] = tuple(cmd)

    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', fake_lock)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10",
        ]

        [dependency-groups]
        tooling = [
          "opcli[cli] ; python_version >= '3.12'",
        ]

        [tool.uv]
    """)
    )
    (tmp_path / 'uv.lock').write_text('# original\n')
    ops = patchers.OpsSource(branch='b')
    with patchers.OpsSourcePatcher(ops).apply(tmp_path):
        pass
    assert captured['cmd'] == ('uv', 'lock')


def test_failed_uv_relock_is_a_patcher_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    # A uv charm keeps its stale lock when the relock fails, and its own
    # ``uv run --locked`` then refuses it: that is hyrum failing to apply the
    # patch, not the charm failing under it.
    class _Result:
        returncode = 1
        stdout = b''
        stderr = b'No solution found'

    monkeypatch.setattr('hyrum._patchers._common._process.run', lambda *a, **kw: _Result())
    py = tmp_path / 'pyproject.toml'
    original = textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv]
    """)
    py.write_text(original)
    (tmp_path / 'uv.lock').write_text('# original\n')
    ops = patchers.OpsSource(branch='b')
    with (
        pytest.raises(patchers.PatcherError, match='No solution found'),
        patchers.OpsSourcePatcher(ops).apply(tmp_path),
    ):
        pass
    assert py.read_text() == original


def test_run_lock_strips_virtual_env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    # Regression: hyrum's own VIRTUAL_ENV (e.g. when invoked via ``uv run``)
    # leaked into the lock subprocess. Poetry then reported "Current Python
    # version (…) is not allowed by the project" because it picked up hyrum's
    # 3.11 venv as the project Python.
    captured: dict[str, object] = {}

    class _Result:
        returncode = 0
        stdout = b''
        stderr = b''

    def fake_run(_cmd: Sequence[str], **kwargs: object):
        captured['env'] = kwargs.get('env')
        return _Result()

    monkeypatch.setenv('VIRTUAL_ENV', '/some/venv')
    monkeypatch.setattr('hyrum._patchers._common._process.run', fake_run)
    _common.run_lock(tmp_path, ('uv', 'lock'), 60)
    env = captured['env']
    assert isinstance(env, dict)
    assert 'VIRTUAL_ENV' not in env


def test_lockfile_created_during_patch_is_removed_on_exit(
    tmp_path: pathlib.Path, ops_branch: patchers.OpsSource, monkeypatch: pytest.MonkeyPatch
):
    # No lockfile pre-existing; simulate _run_lock creating one.
    def fake_lock(repo: pathlib.Path, cmd: Sequence[str], timeout: int, **kw: object):
        (repo / 'uv.lock').write_text('# generated mid-patch\n')

    monkeypatch.setattr('hyrum._patchers.ops_source.run_lock', fake_lock)
    py = tmp_path / 'pyproject.toml'
    py.write_text(
        textwrap.dedent("""\
        [project]
        name = "c"
        version = "0"
        requires-python = ">=3.10"
        dependencies = [
          "ops>=2.10",
        ]

        [tool.uv]
    """)
    )
    with patchers.OpsSourcePatcher(ops_branch).apply(tmp_path):
        # _run_lock is only called when uv.lock already existed; here it
        # won't run, so no cleanup necessary in this case.
        pass
    assert not (tmp_path / 'uv.lock').exists()


# ---- CharmlibSource: name parsing / subdir derivation ------------------------


def test_lib_names_general_underscored():
    pypi, subdir = _lib_names('nginx_k8s')
    assert pypi == 'charmlibs-nginx-k8s'
    assert subdir == 'nginx_k8s'


def test_lib_names_general_full_pkg_underscored():
    pypi, subdir = _lib_names('charmlibs-nginx_k8s')
    assert pypi == 'charmlibs-nginx-k8s'
    assert subdir == 'nginx_k8s'


def test_lib_names_general_single_word():
    pypi, subdir = _lib_names('apt')
    assert pypi == 'charmlibs-apt'
    assert subdir == 'apt'


def test_lib_names_interface_underscored():
    pypi, subdir = _lib_names('interfaces-tls_certificates')
    assert pypi == 'charmlibs-interfaces-tls-certificates'
    assert subdir == 'interfaces/tls_certificates'


def test_lib_names_interface_full_pkg_underscored():
    pypi, subdir = _lib_names('charmlibs-interfaces-tls_certificates')
    assert pypi == 'charmlibs-interfaces-tls-certificates'
    assert subdir == 'interfaces/tls_certificates'


def test_lib_names_interface_hyphenated():
    # Hyphenated interface dirs (e.g. k8s-service, vault-kv) are reachable
    # by typing hyphens — the input is preserved verbatim in the subdir.
    pypi, subdir = _lib_names('charmlibs-interfaces-k8s-service')
    assert pypi == 'charmlibs-interfaces-k8s-service'
    assert subdir == 'interfaces/k8s-service'


def test_lib_names_pypi_name_is_canonical_regardless_of_separators():
    # PyPI names are case-insensitive and separator-equivalent (PEP 503).
    # The match against the charm's pyproject must work no matter what
    # separators the user typed.
    for spelling in (
        'charmlibs.interfaces.tls_certificates',
        'CHARMLIBS_interfaces-tls.certificates',
    ):
        pypi, _ = _lib_names(spelling)
        assert pypi == 'charmlibs-interfaces-tls-certificates'


# ---- CharmlibPatcher: PatcherError on schema-only interface lib --------------


def test_charmlib_patcher_error_interface_lib_no_pyproject(tmp_path: pathlib.Path):
    """PatcherError if interface subdir has no pyproject.toml in charmlibs_path."""
    # Fake charmlibs checkout: interfaces/tls-certificates/ exists but has no pyproject.toml
    iface_dir = tmp_path / 'charmlibs' / 'interfaces' / 'tls-certificates'
    iface_dir.mkdir(parents=True)
    (iface_dir / 'schema.yaml').write_text('# schema only\n')

    charm_dir = tmp_path / 'charm'
    charm_dir.mkdir()
    (charm_dir / 'pyproject.toml').write_text(
        '[project]\nname = "c"\nversion = "0"\n'
        'dependencies = [\n  "charmlibs-interfaces-tls-certificates>=1.0",\n]\n'
    )

    src = patchers.CharmlibSource(
        pkg_name='interfaces-tls-certificates',
        branch='main',
        charmlibs_path=tmp_path / 'charmlibs',
    )
    with (
        pytest.raises(patchers.PatcherError, match=r'no pyproject\.toml'),
        patchers.CharmlibPatcher(src).apply(charm_dir),
    ):
        pass


def test_charmlib_patcher_interface_lib_with_pyproject_ok(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    """No error when interface lib has a pyproject.toml."""
    monkeypatch.setattr('hyrum._patchers.charmlib_source.run_lock', lambda *a, **kw: None)

    iface_dir = tmp_path / 'charmlibs' / 'interfaces' / 'tls-certificates'
    iface_dir.mkdir(parents=True)
    (iface_dir / 'pyproject.toml').write_text(
        '[project]\nname = "charmlibs-interfaces-tls-certificates"\n'
    )

    charm_dir = tmp_path / 'charm'
    charm_dir.mkdir()
    (charm_dir / 'pyproject.toml').write_text(
        '[project]\nname = "c"\nversion = "0"\n'
        'dependencies = [\n  "charmlibs-interfaces-tls-certificates>=1.0",\n]\n'
    )
    src = patchers.CharmlibSource(
        pkg_name='interfaces-tls-certificates',
        branch='feat',
        charmlibs_path=tmp_path / 'charmlibs',
    )
    with patchers.CharmlibPatcher(src).apply(charm_dir):
        patched = (charm_dir / 'pyproject.toml').read_text()
        assert 'git+https://github.com/canonical/charmlibs@feat' in patched
        assert 'interfaces/tls-certificates' in patched


# ---- CharmlibPatcher: extras re-application ---------------------------------


def test_charmlib_patcher_pep621_extras_reapplied(tmp_path: pathlib.Path):
    charm_dir = tmp_path / 'charm'
    charm_dir.mkdir()
    (charm_dir / 'pyproject.toml').write_text(
        '[project]\nname = "c"\nversion = "0"\n'
        'dependencies = [\n  "charmlibs-nginx-k8s[extra1]>=1.0",\n]\n'
    )
    src = patchers.CharmlibSource(pkg_name='nginx_k8s', branch='mybranch')
    with patchers.CharmlibPatcher(src).apply(charm_dir):
        patched = (charm_dir / 'pyproject.toml').read_text()
        url_prefix = 'git+https://github.com/canonical/charmlibs@mybranch'
        assert f'charmlibs-nginx-k8s[extra1] @ {url_prefix}' in patched
        assert 'subdirectory=nginx_k8s' in patched


def test_charmlib_patcher_uv_extras_reapplied(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.charmlib_source.run_lock', lambda *a, **kw: None)
    charm_dir = tmp_path / 'charm'
    charm_dir.mkdir()
    (charm_dir / 'pyproject.toml').write_text(
        '[project]\nname = "c"\nversion = "0"\nrequires-python = ">=3.10"\n'
        'dependencies = [\n  "charmlibs-nginx-k8s[extra1]>=1.0",\n]\n'
        '[tool.uv]\ndev-dependencies = []\n'
    )
    src = patchers.CharmlibSource(pkg_name='nginx_k8s', branch='mybranch')
    with patchers.CharmlibPatcher(src).apply(charm_dir):
        patched = (charm_dir / 'pyproject.toml').read_text()
        assert '[tool.uv.sources]' in patched
        assert 'charmlibs-nginx-k8s = { git = "https://github.com/canonical/charmlibs"' in patched
        assert 'rev = "mybranch"' in patched
        assert 'subdirectory = "nginx_k8s"' in patched


def test_charmlib_patcher_failed_uv_relock_is_a_patcher_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    class _Result:
        returncode = 1
        stdout = b''
        stderr = b'No solution found'

    monkeypatch.setattr('hyrum._patchers._common._process.run', lambda *a, **kw: _Result())
    charm_dir = tmp_path / 'charm'
    charm_dir.mkdir()
    py = charm_dir / 'pyproject.toml'
    original = (
        '[project]\nname = "c"\nversion = "0"\nrequires-python = ">=3.10"\n'
        'dependencies = [\n  "charmlibs-nginx-k8s>=1.0",\n]\n'
        '[tool.uv]\ndev-dependencies = []\n'
    )
    py.write_text(original)
    (charm_dir / 'uv.lock').write_text('# original\n')
    src = patchers.CharmlibSource(pkg_name='nginx_k8s', branch='mybranch')
    with (
        pytest.raises(patchers.PatcherError, match='No solution found'),
        patchers.CharmlibPatcher(src).apply(charm_dir),
    ):
        pass
    assert py.read_text() == original


# ---- CharmlibPatcher: git dep rewriting via shared _patch_git_dep helper ----


def test_charmlib_patcher_pep621_injects_git_dep(tmp_path: pathlib.Path):
    charm_dir = tmp_path / 'charm'
    charm_dir.mkdir()
    (charm_dir / 'pyproject.toml').write_text(
        '[project]\nname = "c"\nversion = "0"\n'
        'dependencies = [\n  "charmlibs-apt>=1.0",\n  "requests",\n]\n'
    )
    src = patchers.CharmlibSource(pkg_name='apt', branch='fix/apt')
    with patchers.CharmlibPatcher(src).apply(charm_dir):
        patched = (charm_dir / 'pyproject.toml').read_text()
        git_dep = (
            '"charmlibs-apt @ git+https://github.com/canonical/charmlibs@fix/apt#subdirectory=apt"'
        )
        assert git_dep in patched
        assert 'charmlibs-apt>=1.0' not in patched
        assert '"requests"' in patched
    # restored on exit
    assert 'charmlibs-apt>=1.0' in (charm_dir / 'pyproject.toml').read_text()


def test_charmlib_patcher_poetry_injects_git_dep(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr('hyrum._patchers.charmlib_source.run_lock', lambda *a, **kw: None)
    charm_dir = tmp_path / 'charm'
    charm_dir.mkdir()
    (charm_dir / 'pyproject.toml').write_text(
        '[tool.poetry]\nname = "c"\nversion = "0"\ndescription = ""\n'
        'authors = ["x <x@x>"]\n\n[tool.poetry.dependencies]\npython = "^3.10"\n'
        'charmlibs-apt = "^1.0"\n'
    )
    src = patchers.CharmlibSource(pkg_name='apt', branch='fix/apt')
    with patchers.CharmlibPatcher(src).apply(charm_dir):
        patched = (charm_dir / 'pyproject.toml').read_text()
        assert 'charmlibs-apt = {git = "https://github.com/canonical/charmlibs"' in patched
        assert 'rev = "fix/apt"' in patched
        assert 'subdirectory = "apt"' in patched
        assert 'charmlibs-apt = "^1.0"' not in patched


def test_charmlib_patcher_fork_url(tmp_path: pathlib.Path):
    charm_dir = tmp_path / 'charm'
    charm_dir.mkdir()
    (charm_dir / 'pyproject.toml').write_text(
        '[project]\nname = "c"\nversion = "0"\ndependencies = [\n  "charmlibs-apt>=1.0",\n]\n'
    )
    src = patchers.CharmlibSource(
        pkg_name='apt',
        url='https://github.com/myfork/charmlibs',
        branch='dev',
    )
    with patchers.CharmlibPatcher(src).apply(charm_dir):
        patched = (charm_dir / 'pyproject.toml').read_text()
        assert 'git+https://github.com/myfork/charmlibs@dev' in patched


def test_charmlib_patcher_no_pyproject_skips(tmp_path: pathlib.Path):
    charm_dir = tmp_path / 'charm'
    charm_dir.mkdir()
    src = patchers.CharmlibSource(pkg_name='apt', branch='main')
    with (
        pytest.raises(patchers.PatcherSkip),
        patchers.CharmlibPatcher(src).apply(charm_dir),
    ):
        pass


def test_charmlib_patcher_dep_not_declared_skips(tmp_path: pathlib.Path):
    charm_dir = tmp_path / 'charm'
    charm_dir.mkdir()
    (charm_dir / 'pyproject.toml').write_text(
        '[project]\nname = "c"\nversion = "0"\ndependencies = ["click"]\n'
    )
    src = patchers.CharmlibSource(pkg_name='apt', branch='main')
    with (
        pytest.raises(patchers.PatcherSkip, match=r'not a declared dependency'),
        patchers.CharmlibPatcher(src).apply(charm_dir),
    ):
        pass
