from __future__ import annotations

import logging
import pathlib

import pytest

from hyrum import _enumerate

from .conftest import make_charm


@pytest.fixture
def cache(tmp_path: pathlib.Path) -> pathlib.Path:
    """A cache folder shaped the way ``get-charms`` writes it."""
    folder = tmp_path / 'cache'
    folder.mkdir()
    return folder


@pytest.fixture
def owner(cache: pathlib.Path) -> pathlib.Path:
    """The owner directory repositories are cloned under."""
    folder = cache / 'canonical'
    folder.mkdir()
    return folder


def test_flat_layout(charm_cache: pathlib.Path):
    make_charm(charm_cache / 'alpha')
    make_charm(charm_cache / 'beta')
    found = sorted(p.name for p in _enumerate.iter_charm_repos(charm_cache))
    assert found == ['alpha', 'beta']


def test_dotdirs_ignored(charm_cache: pathlib.Path):
    make_charm(charm_cache / 'alpha')
    make_charm(charm_cache / '.git')
    found = [p.name for p in _enumerate.iter_charm_repos(charm_cache)]
    assert found == ['alpha']


def test_bundle_expands_to_inner_charms(charm_cache: pathlib.Path):
    bundle = charm_cache / 'my-bundle'
    bundle.mkdir()
    (bundle / 'bundle.yaml').write_text('applications: {}\n')
    make_charm(bundle / 'charms' / 'inner-a')
    make_charm(bundle / 'charms' / 'inner-b')
    found = sorted(p.name for p in _enumerate.iter_charm_repos(charm_cache))
    assert found == ['inner-a', 'inner-b']


@pytest.mark.parametrize('nested', [False, True])
def test_bundle_with_charmcraft_expands_children(
    owner: pathlib.Path, cache: pathlib.Path, nested: bool
):
    bundle = owner / 'repo'
    if nested:
        bundle /= 'subproject'
    bundle.mkdir(parents=True)
    (bundle / 'charmcraft.yaml').write_text('type: bundle\n')
    (bundle / 'bundle.yaml').write_text('applications: {}\n')
    first = make_charm(bundle / 'charms' / 'controller')
    second = make_charm(bundle / 'charms' / 'worker')
    assert list(_enumerate.iter_charm_repos(cache)) == [first, second]


@pytest.mark.parametrize('nested', [False, True])
def test_charm_with_deployment_bundle_is_yielded(
    owner: pathlib.Path, cache: pathlib.Path, nested: bool
):
    charm = owner / 'repo'
    if nested:
        charm /= 'subproject'
    charm.mkdir(parents=True)
    (charm / 'charmcraft.yaml').write_text('type: charm\n')
    (charm / 'bundle.yaml').write_text('applications: {}\n')
    assert list(_enumerate.iter_charm_repos(cache)) == [charm]


def test_monorepo_with_charm_subdirs(charm_cache: pathlib.Path):
    mono = charm_cache / 'operators'
    mono.mkdir()
    make_charm(mono / 'controller')
    make_charm(mono / 'agent')
    # Bare subdir without charm markers is ignored.
    (mono / 'docs').mkdir()
    found = sorted(p.name for p in _enumerate.iter_charm_repos(charm_cache))
    assert found == ['agent', 'controller']


def test_legacy_charms_yielded_for_filter_layer(charm_cache: pathlib.Path):
    """Enumeration is layout-only; the not_legacy filter drops these."""
    legacy = make_charm(charm_cache / 'legacy')
    (legacy / 'reactive').mkdir()
    make_charm(charm_cache / 'modern')
    found = [p.name for p in _enumerate.iter_charm_repos(charm_cache)]
    assert found == ['legacy', 'modern']


def test_missing_cache_raises(tmp_path: pathlib.Path):
    with pytest.raises(FileNotFoundError):
        list(_enumerate.iter_charm_repos(tmp_path / 'missing'))


def test_monorepo_charms_nested_deeper_than_one_level(owner: pathlib.Path, cache: pathlib.Path):
    """Charms below the first directory level are found, not silently dropped."""
    mono = owner / 'operators'
    make_charm(mono / 'charms' / 'controller')
    make_charm(mono / 'stacks' / 'observability' / 'agent')
    found = sorted(p.name for p in _enumerate.iter_charm_repos(cache))
    assert found == ['agent', 'controller']


def test_single_charm_in_a_subdirectory(owner: pathlib.Path, cache: pathlib.Path):
    """A charm tucked into a subdirectory of a larger repo is found."""
    make_charm(owner / 'some-project' / 'charm')
    found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['charm']


def test_depth_is_counted_from_the_repository_root(owner: pathlib.Path, cache: pathlib.Path):
    """_MAX_DEPTH is three levels below a repo, not below the cache folder.

    The cache has an owner level (get-charms clones into <owner>/<leaf>), so
    counting from the cache folder would spend the budget one level early and
    leave this charm - the shape the PR was written for - undiscovered.
    """
    make_charm(owner / 'repo' / 'stacks' / 'observability' / 'agent')
    found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['agent']


def test_recursion_stops_at_the_depth_bound(owner: pathlib.Path, cache: pathlib.Path):
    make_charm(owner / 'deep' / 'a' / 'b' / 'c' / 'too-far')
    found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == []


def test_recursion_does_not_descend_into_a_found_charm(owner: pathlib.Path, cache: pathlib.Path):
    """A charm is yielded whole; its own nested charm dirs are not walked."""
    outer = owner / 'repo' / 'outer'
    make_charm(outer)
    make_charm(outer / 'tests' / 'integration' / 'fixture')
    found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['outer']


def test_pruned_directories_are_not_searched(owner: pathlib.Path, cache: pathlib.Path):
    make_charm(owner / 'repo' / 'lib' / 'charms' / 'vendored')
    make_charm(owner / 'repo' / 'tests' / 'fixture')
    make_charm(owner / 'repo' / 'charms' / 'real')
    found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['real']


@pytest.mark.parametrize('pruned', ['examples', 'demo', 'spread', 'templates', 'fixtures'])
def test_fixture_charms_are_not_run_as_charms(
    pruned: str, owner: pathlib.Path, cache: pathlib.Path
):
    """A charm under examples/ is a fixture, and running lint on it is noise.

    It fails quietly if enumerated: the tally gains a failed charm keyed
    <owner>/<repo>/examples/<name>, and `compare` reads it as charm-set drift
    the next time someone adds or removes a fixture.
    """
    make_charm(owner / 'repo' / pruned / 'fixture')
    make_charm(owner / 'repo' / 'charms' / 'real')
    found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['real']


def test_examples_are_run_when_they_are_the_only_charms(owner: pathlib.Path, cache: pathlib.Path):
    """canonical/operator is in the collection for its example charms."""
    # Pruned, as operator's test charms are; the exact list below checks that.
    make_charm(owner / 'operator' / 'test' / 'charms' / 'fixture')
    make_charm(owner / 'operator' / 'examples' / 'k8s-1-minimal')
    make_charm(owner / 'operator' / 'examples' / 'machine-tinyproxy')
    found = [p.relative_to(cache).as_posix() for p in _enumerate.iter_charm_repos(cache)]
    assert found == [
        'canonical/operator/examples/k8s-1-minimal',
        'canonical/operator/examples/machine-tinyproxy',
    ]


def test_an_examples_dir_that_is_a_charm_is_run(owner: pathlib.Path, cache: pathlib.Path):
    make_charm(owner / 'repo' / 'examples')
    found = [p.relative_to(cache).as_posix() for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['canonical/repo/examples']


def test_a_library_root_harness_is_not_run_in_place_of_its_examples(
    owner: pathlib.Path, cache: pathlib.Path
):
    """operator's root tox.ini tests ops itself, not the example charms.

    The examples are yielded even though none can run by itself, and the
    runner filters skip them, rather than the library's tests being run as
    if they were a charm's.
    """
    repo = owner / 'operator'
    make_charm(repo / 'examples' / 'k8s-1-minimal', tox=False)
    make_charm(repo / 'examples' / 'machine-tinyproxy', tox=False)
    (repo / 'tox.ini').write_text('[tox]\nenvlist = unit\n')
    (repo / 'pyproject.toml').write_text('[project]\nname = "ops"\n')
    found = [p.relative_to(cache).as_posix() for p in _enumerate.iter_charm_repos(cache)]
    assert found == [
        'canonical/operator/examples/k8s-1-minimal',
        'canonical/operator/examples/machine-tinyproxy',
    ]


def test_nested_examples_are_not_a_fallback(owner: pathlib.Path, cache: pathlib.Path):
    make_charm(owner / 'repo' / 'docs' / 'examples' / 'fixture')
    make_charm(owner / 'repo' / 'src' / 'examples' / 'fixture')
    found = list(_enumerate.iter_charm_repos(cache))
    assert found == []


def test_a_repo_with_only_empty_examples_is_logged(
    owner: pathlib.Path, cache: pathlib.Path, caplog: pytest.LogCaptureFixture
):
    (owner / 'repo' / 'examples' / 'not-a-charm').mkdir(parents=True)
    with caplog.at_level(logging.WARNING):
        found = list(_enumerate.iter_charm_repos(cache))
    assert found == []
    assert 'No charm found in' in caplog.text


def test_symlinked_directories_are_not_followed(owner: pathlib.Path, cache: pathlib.Path):
    repo = owner / 'repo'
    make_charm(repo / 'charms' / 'real')
    (repo / 'loop').symlink_to(repo, target_is_directory=True)
    found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['real']


def test_repo_with_no_charms_is_logged(
    owner: pathlib.Path, cache: pathlib.Path, caplog: pytest.LogCaptureFixture
):
    """The warning names the repository, which is the unit the count is of."""
    (owner / 'not-a-charm' / 'docs').mkdir(parents=True)
    make_charm(owner / 'alpha')
    with caplog.at_level(logging.WARNING, logger='hyrum._enumerate'):
        found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['alpha']
    assert 'No charm found in' in caplog.text
    assert str(owner / 'not-a-charm') in caplog.text


def test_a_charmless_repo_under_a_productive_owner_is_still_logged(
    owner: pathlib.Path, cache: pathlib.Path, caplog: pytest.LogCaptureFixture
):
    """The owner having charms must not hide a repo that has none.

    Nearly every repo in the collection sits under one of a handful of owners,
    so a warning attributed to the owner never fires in practice.
    """
    make_charm(owner / 'has-a-charm')
    (owner / 'has-none' / 'docs').mkdir(parents=True)
    with caplog.at_level(logging.WARNING, logger='hyrum._enumerate'):
        list(_enumerate.iter_charm_repos(cache))
    assert 'has-none' in caplog.text


def test_a_nested_bundle_without_charms_is_not_warned_about(
    owner: pathlib.Path, cache: pathlib.Path, caplog: pytest.LogCaptureFixture
):
    """An archive of past releases holds dozens of them, and none is a problem."""
    make_charm(owner / 'repo' / 'charms' / 'real')
    for release in ('1.14', '1.15'):
        old = owner / 'repo' / 'bundle' / 'releases' / release
        old.mkdir(parents=True)
        (old / 'bundle.yaml').write_text('applications: {}\n')
    with caplog.at_level(logging.WARNING, logger='hyrum._enumerate'):
        found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['real']
    assert caplog.text == ''


def test_a_repo_that_is_a_bundle_without_charms_is_warned_about_once(
    owner: pathlib.Path, cache: pathlib.Path, caplog: pytest.LogCaptureFixture
):
    """One line, and it says the bundle has no charms/ rather than guessing."""
    bundle = owner / 'my-bundle'
    bundle.mkdir(parents=True)
    (bundle / 'bundle.yaml').write_text('applications: {}\n')
    with caplog.at_level(logging.WARNING, logger='hyrum._enumerate'):
        assert list(_enumerate.iter_charm_repos(cache)) == []
    assert len(caplog.records) == 1
    assert 'has no charms/ directory' in caplog.text


def test_a_root_harness_runs_charms_that_cannot_run_by_themselves(
    owner: pathlib.Path, cache: pathlib.Path
):
    """The canonical/k8s-operator shape: a charm in a charm, tests at the root.

    The walk stops at ``charms/worker``, which has no manifest, and never sees
    ``charms/worker/k8s``, which has no runner. The root's ``tox.ini`` is what
    runs the tests. The root's ``pyproject.toml`` is a symlink to the charm's,
    as it is in k8s-operator, but enumeration only needs the file to exist.
    """
    repo = owner / 'k8s-operator'
    make_charm(repo / 'charms' / 'worker', tox=False, python=False)
    make_charm(repo / 'charms' / 'worker' / 'k8s', tox=False)
    (repo / 'tox.ini').write_text('[tox]\nenvlist = unit\n')
    (repo / 'pyproject.toml').symlink_to('charms/worker/k8s/pyproject.toml')
    assert list(_enumerate.iter_charm_repos(cache)) == [repo]


def test_a_root_harness_is_not_used_when_a_charm_can_run_by_itself(
    owner: pathlib.Path, cache: pathlib.Path, caplog: pytest.LogCaptureFixture
):
    """A monorepo's charms keep their own outcomes when they have their own harness.

    The charms without one are then skipped, which is logged so that the root
    harness being passed over is visible.
    """
    repo = owner / 'operators'
    make_charm(repo / 'charms' / 'alpha')
    make_charm(repo / 'charms' / 'beta', tox=False)
    (repo / 'tox.ini').write_text('[tox]\nenvlist = unit\n')
    (repo / 'pyproject.toml').write_text('[project]\nname = "operators"\nversion = "0"\n')
    with caplog.at_level(logging.INFO, logger='hyrum._enumerate'):
        found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['alpha', 'beta']
    assert len(caplog.records) == 1
    assert f'Not running the root harness in {repo}' in caplog.text
    assert 'the 1 without one will be skipped' in caplog.text


def test_a_root_harness_is_not_logged_when_every_charm_can_run_by_itself(
    owner: pathlib.Path, cache: pathlib.Path, caplog: pytest.LogCaptureFixture
):
    repo = owner / 'operators'
    make_charm(repo / 'charms' / 'alpha')
    make_charm(repo / 'charms' / 'beta')
    (repo / 'tox.ini').write_text('[tox]\nenvlist = unit\n')
    (repo / 'pyproject.toml').write_text('[project]\nname = "operators"\nversion = "0"\n')
    with caplog.at_level(logging.INFO, logger='hyrum._enumerate'):
        found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['alpha', 'beta']
    assert caplog.text == ''


@pytest.mark.parametrize('root_file', ['tox.ini', 'pyproject.toml'])
def test_a_root_needs_a_runner_and_a_manifest_to_run_the_charms(
    owner: pathlib.Path, cache: pathlib.Path, root_file: str
):
    """With only half a harness at the root, the charms are yielded for the filters."""
    repo = owner / 'operators'
    make_charm(repo / 'charms' / 'alpha', tox=False)
    (repo / root_file).write_text('')
    found = [p.name for p in _enumerate.iter_charm_repos(cache)]
    assert found == ['alpha']


def test_a_root_harness_with_no_charms_below_it_is_not_run(
    owner: pathlib.Path, cache: pathlib.Path, caplog: pytest.LogCaptureFixture
):
    """A Python project with tests is not a charm unless there is a charm in it."""
    repo = owner / 'library'
    (repo / 'src').mkdir(parents=True)
    (repo / 'tox.ini').write_text('[tox]\nenvlist = unit\n')
    (repo / 'pyproject.toml').write_text('[project]\nname = "library"\nversion = "0"\n')
    with caplog.at_level(logging.WARNING, logger='hyrum._enumerate'):
        assert list(_enumerate.iter_charm_repos(cache)) == []
    assert 'No charm found in' in caplog.text
