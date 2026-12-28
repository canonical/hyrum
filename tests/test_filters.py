from __future__ import annotations

import pathlib

from hyrum import _filters as filters

from .conftest import make_charm


def test_regex_filter_keeps_matching(tmp_path: pathlib.Path):
    f = filters.regex_filter(r'.*-k8s-operator$')
    assert f(tmp_path / 'alertmanager-k8s-operator') is None
    skipped = f(tmp_path / 'loki')
    assert skipped is not None
    assert 'does not match' in skipped


def test_regex_is_case_insensitive(tmp_path: pathlib.Path):
    f = filters.regex_filter(r'PROM.*')
    assert f(tmp_path / 'prometheus-k8s-operator') is None


def test_ignore_filter_skips_by_relative_path(charm_cache: pathlib.Path):
    make_charm(charm_cache / 'expensive-one')
    make_charm(charm_cache / 'cheap-one')
    f = filters.ignore_filter({'expensive': ['expensive-one']}, base=charm_cache)
    assert f(charm_cache / 'expensive-one') == 'ignored (expensive)'
    assert f(charm_cache / 'cheap-one') is None


def test_ignore_filter_skips_by_name_for_monorepo_subcharm(charm_cache: pathlib.Path):
    mono = charm_cache / 'operators'
    mono.mkdir()
    make_charm(mono / 'inner')
    # Configured under just the charm name; should still skip.
    f = filters.ignore_filter({'manual': ['inner']}, base=charm_cache)
    assert f(mono / 'inner') == 'ignored (manual)'


def test_has_runnable_target_with_tox(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a')
    assert filters.has_runnable_target(repo) is None


def test_has_runnable_target_with_makefile(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a', tox=False, makefile=True)
    assert filters.has_runnable_target(repo) is None


def test_has_runnable_target_with_tox_toml(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a', tox=False)
    (repo / 'tox.toml').write_text('[env.unit]\n')
    assert filters.has_runnable_target(repo) is None


def test_has_runnable_target_with_tool_tox_in_pyproject(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a', tox=False)
    with (repo / 'pyproject.toml').open('a') as f:
        f.write('\n[tool.tox.env.unit]\n')
    assert filters.has_runnable_target(repo) is None


def test_has_runnable_target_with_neither(charm_cache: pathlib.Path):
    # make_charm writes a pyproject.toml, but without a [tool.tox] table.
    repo = make_charm(charm_cache / 'a', tox=False)
    assert filters.has_runnable_target(repo) == 'no tox config or Makefile'


def test_has_python_passes_with_pyproject(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a')
    assert filters.has_python(repo) is None


def test_has_python_passes_with_requirements_txt(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a', python=False, requirements=True)
    assert filters.has_python(repo) is None


def test_has_python_skips_go_only_charm(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a', python=False)
    (repo / 'main.go').write_text('package main\n')
    (repo / 'controllers').mkdir()
    (repo / 'controllers' / 'controller.go').write_text('package controllers\n')
    assert filters.has_python(repo) == 'no Python manifest'


def test_not_legacy_passes_ops_charm(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a')
    assert filters.not_legacy(repo) is None


def test_not_legacy_skips_reactive_charm(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a')
    (repo / 'reactive').mkdir()
    assert filters.not_legacy(repo) == 'legacy (reactive/hooks) charm'


def test_not_legacy_skips_classic_hook_charm(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a')
    (repo / 'hooks').mkdir()
    assert filters.not_legacy(repo) == 'legacy (reactive/hooks) charm'


def test_not_legacy_skips_reactive_under_src(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a')
    (repo / 'src' / 'reactive').mkdir(parents=True)
    assert filters.not_legacy(repo) == 'legacy (reactive/hooks) charm'


def test_not_legacy_skips_src_layer_yaml(charm_cache: pathlib.Path):
    repo = make_charm(charm_cache / 'a')
    (repo / 'src').mkdir(exist_ok=True)
    (repo / 'src' / 'layer.yaml').write_text('includes: []\n')
    assert filters.not_legacy(repo) == 'legacy (reactive/hooks) charm'
