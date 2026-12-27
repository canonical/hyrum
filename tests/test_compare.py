from __future__ import annotations

import io
import pathlib

import pytest

from hyrum import _compare, _summary
from hyrum import _pool as pool


def _o(name: str, status: str, summary: str = '', error: str = '') -> pool.Outcome:
    return pool.Outcome(
        repo=pathlib.Path(f'/cache/{name}'), status=status, summary=summary, error=error
    )


def test_diff_new_failure_detected():
    base = [_o('alpha', 'passed')]
    cur = [_o('alpha', 'failed')]
    result = _compare.diff(base, cur)
    assert result.new_failures == ['/cache/alpha']
    assert result.resolved == []
    assert result.new_errors == []


def test_diff_resolved_detected():
    base = [_o('alpha', 'failed')]
    cur = [_o('alpha', 'passed')]
    result = _compare.diff(base, cur)
    assert result.new_failures == []
    assert result.resolved == ['/cache/alpha']


def test_diff_new_error_from_clean_baseline():
    base = [_o('alpha', 'passed')]
    cur = [_o('alpha', 'patcher_error')]
    result = _compare.diff(base, cur)
    assert result.new_errors == ['/cache/alpha']
    # A patcher_error after passing is also not a "failed" transition.
    assert result.new_failures == []


def test_diff_runner_error_counts_as_a_new_error():
    # A host problem — make not installed, a runner that couldn't launch — is
    # an error, not a charm that started failing.
    base = [_o('alpha', 'passed')]
    cur = [_o('alpha', 'runner_error')]
    result = _compare.diff(base, cur)
    assert result.new_errors == ['/cache/alpha']
    assert result.new_failures == []
    # It never ran, so it drops out of the pass-rate denominator entirely.
    assert result.current_ran == 0


def test_diff_persistent_error_not_re_flagged():
    base = [_o('alpha', 'timeout')]
    cur = [_o('alpha', 'timeout')]
    result = _compare.diff(base, cur)
    assert result.new_errors == []


def test_pass_rate_calc_ignores_skipped_and_errored():
    base = [
        _o('a', 'passed'),
        _o('b', 'passed'),
        _o('c', 'failed'),
        _o('d', 'skipped'),
        _o('e', 'patcher_error'),
    ]
    cur = [
        _o('a', 'passed'),
        _o('b', 'failed'),
        _o('c', 'failed'),
        _o('d', 'skipped'),
        _o('e', 'patcher_error'),
    ]
    result = _compare.diff(base, cur)
    # passed + failed + timeout count toward "ran"; skipped/patcher_error don't.
    assert result.baseline_ran == 3
    assert result.baseline_passed == 2
    assert result.current_ran == 3
    assert result.current_passed == 1
    assert result.baseline_pass_rate == pytest.approx(2 / 3)
    assert result.current_pass_rate == pytest.approx(1 / 3)


def test_pass_rate_none_when_no_runs():
    result = _compare.diff([], [])
    assert result.baseline_pass_rate is None
    assert result.current_pass_rate is None


def test_render_quiet_when_no_diffs():
    buf = io.StringIO()
    result = _compare.diff([_o('a', 'passed')], [_o('a', 'passed')])
    _compare.render(result, file=buf)
    assert 'No changes' in buf.getvalue()


def test_render_shows_new_failures():
    buf = io.StringIO()
    result = _compare.diff([_o('alpha', 'passed')], [_o('alpha', 'failed')])
    _compare.render(result, file=buf)
    output = buf.getvalue()
    assert 'NEW FAILURES' in output
    assert 'alpha' in output


def test_markdown_render_omits_all_passing_charms():
    buf = io.StringIO()
    base = [_o('alpha', 'passed')]
    cur = [_o('alpha', 'passed')]
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    output = buf.getvalue()
    assert '_No non-passing charms in either run._' in output
    assert 'alpha' not in output.split('_No')[0].split('Current pass rate')[1]


def test_markdown_render_includes_summaries_and_folds_identical_failures():
    base = [
        _o('alpha', 'failed', summary='3 failed; ValueError: bad'),
        _o('beta', 'passed'),
        _o('gamma', 'patcher_error', summary='patcher: lock failed'),
    ]
    cur = [
        _o('alpha', 'failed', summary='3 failed; ValueError: bad'),
        _o('beta', 'failed', summary='1 failed; KeyError: x'),
        _o('gamma', 'patcher_error', summary='patcher: lock failed'),
    ]
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    output = buf.getvalue()
    changed, folded = output.split('<details>')
    # beta: a brand-new failure, in its own table with both runs.
    assert '## New failures\n\n| Charm | Baseline | Current |' in changed
    assert '| cache/beta | passed | failed: 1 failed; KeyError: x |' in changed
    # alpha and gamma fail the same way in both runs, so they are folded away
    # with one column.
    assert '<summary>Failing the same way in both runs: 2 charms</summary>' in folded
    assert '| Charm | Both runs |' in folded
    assert '| cache/alpha | failed: 3 failed; ValueError: bad |' in folded
    assert '| cache/gamma | patcher_error: patcher: lock failed |' in folded
    assert 'alpha' not in changed


def test_markdown_escapes_pipes_in_summary():
    buf = io.StringIO()
    base = [_o('alpha', 'passed')]
    cur = [_o('alpha', 'failed', summary='a | b')]
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    output = buf.getvalue()
    assert 'a \\| b' in output


def test_markdown_render_handles_charms_missing_from_one_side():
    buf = io.StringIO()
    base = [_o('alpha', 'failed', summary='oops')]
    cur: list[pool.Outcome] = []
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    output = buf.getvalue()
    assert '| _absent_ |' in output


def test_markdown_render_shows_new_failures_resolved_and_errors_sections():
    base = [
        _o('alpha', 'passed'),
        _o('beta', 'failed'),
        _o('gamma', 'passed'),
    ]
    cur = [
        _o('alpha', 'failed'),
        _o('beta', 'passed'),
        _o('gamma', 'patcher_error'),
    ]
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    output = buf.getvalue()
    assert (
        '## New failures\n\n| Charm | Baseline | Current |\n| --- | --- | --- |\n| cache/alpha |'
        in output
    )
    assert (
        '## Resolved\n\n| Charm | Baseline | Current |\n| --- | --- | --- |\n| cache/beta |'
        in output
    )
    assert (
        '## New errors\n\n| Charm | Baseline | Current |\n| --- | --- | --- |\n| cache/gamma |'
        in output
    )
    # Each kind of change is in its own section, worse first.
    assert (
        output.index('## New failures')
        < output.index('## New errors')
        < output.index('## Resolved')
    )


def test_markdown_render_omits_empty_sections():
    base = [_o('alpha', 'passed')]
    cur = [_o('alpha', 'failed')]
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    output = buf.getvalue()
    assert '## New failures' in output
    assert '## Resolved' not in output
    assert '## New errors' not in output


def test_diff_tracks_charms_present_in_only_one_run():
    base = [_o('alpha', 'passed'), _o('beta', 'passed')]
    cur = [_o('alpha', 'passed'), _o('gamma', 'passed')]
    result = _compare.diff(base, cur)
    assert result.only_in_baseline == ['/cache/beta']
    assert result.only_in_current == ['/cache/gamma']
    assert result.common == 1
    assert not result.disjoint


def test_diff_disjoint_when_no_charms_shared():
    result = _compare.diff([_o('alpha', 'passed')], [_o('beta', 'passed')])
    assert result.disjoint


def test_diff_not_disjoint_when_one_run_is_empty():
    # An empty run is a degenerate comparison, not a mismatched charm set:
    # there is nothing to warn the user about re-keying.
    assert not _compare.diff([], [_o('alpha', 'passed')]).disjoint
    assert not _compare.diff([_o('alpha', 'passed')], []).disjoint


def test_diff_new_charm_erroring_is_not_a_new_error():
    # A charm the baseline never ran cannot have regressed against it.
    base = [_o('alpha', 'passed')]
    cur = [_o('alpha', 'passed'), _o('beta', 'timeout')]
    result = _compare.diff(base, cur)
    assert result.new_errors == []
    assert result.only_in_current == ['/cache/beta']


def test_render_warns_when_runs_are_disjoint():
    buf = io.StringIO()
    _compare.render(_compare.diff([_o('alpha', 'passed')], [_o('beta', 'passed')]), file=buf)
    output = buf.getvalue()
    assert 'no charms in common' in output
    assert 'No changes between runs.' not in output


def test_render_notes_charm_set_drift():
    base = [_o('alpha', 'passed'), _o('beta', 'passed')]
    cur = [_o('alpha', 'passed'), _o('gamma', 'passed')]
    buf = io.StringIO()
    _compare.render(_compare.diff(base, cur), file=buf)
    assert '1 charm only in baseline, 1 only in current' in buf.getvalue()


def test_render_omits_drift_note_when_charm_sets_match():
    buf = io.StringIO()
    _compare.render(_compare.diff([_o('alpha', 'passed')], [_o('alpha', 'passed')]), file=buf)
    assert 'only in baseline' not in buf.getvalue()


def test_render_counts_every_kind_of_change():
    base = [_o('alpha', 'passed'), _o('beta', 'passed'), _o('gamma', 'passed')]
    cur = [
        _o('alpha', 'failed', summary='uv resolve: no solution'),
        _o('beta', 'failed', summary='uv resolve: no solution'),
        _o('gamma', 'timeout'),
    ]
    buf = io.StringIO()
    _compare.render(_compare.diff(base, cur), file=buf)
    assert '(0 new failures, 2 unresolvable, 1 new error, 0 resolved)' in buf.getvalue()


def test_render_does_not_say_no_changes_above_an_unrepeated_one():
    base = [_o('alpha', 'passed')]
    result = _compare.recheck(_compare.diff(base, [_o('alpha', 'failed')]), base, base)
    buf = io.StringIO()
    _compare.render(result, file=buf)
    assert '0 resolved, 1 not repeated)' in buf.getvalue()
    assert 'NOT REPEATED WHEN RE-RUN' in buf.getvalue()
    assert 'No changes between runs.' not in buf.getvalue()


def test_render_delta_is_in_percentage_points_with_one_decimal():
    base = [_o(f'c{i}', 'passed') for i in range(1000)]
    cur = [
        *(_o(f'c{i}', 'passed') for i in range(996)),
        *(_o(f'c{i}', 'failed') for i in range(996, 1000)),
    ]
    buf = io.StringIO()
    _compare.render(_compare.diff(base, cur), file=buf)
    # A 0.4-point drop must not round away to '+0%'.
    assert 'delta -0.4 pts' in buf.getvalue()


def test_render_delta_is_n_a_when_a_run_had_nothing_to_measure():
    buf = io.StringIO()
    _compare.render(_compare.diff([], [_o('alpha', 'passed')]), file=buf)
    assert 'delta n/a' in buf.getvalue()


def test_diff_recovery_from_infrastructure_error_is_resolved():
    # new_errors counts entering an error state, so leaving one must be
    # reported too — otherwise fixing a patcher bug reads as "no changes".
    for broken in ('failed', 'timeout', 'patcher_error'):
        result = _compare.diff([_o('alpha', broken)], [_o('alpha', 'passed')])
        assert result.resolved == ['/cache/alpha'], broken
        assert result.new_errors == []


def test_diff_charm_that_started_running_is_not_resolved():
    # Never-ran -> passed is charm-set drift, not a fix.
    for absent in ('skipped', 'no_target'):
        assert _compare.diff([_o('alpha', absent)], [_o('alpha', 'passed')]).resolved == []


def test_render_shortens_absolute_keys_from_older_results_files():
    base = [_o('alpha', 'passed')]
    cur = [_o('alpha', 'failed')]
    buf = io.StringIO()
    _compare.render(_compare.diff(base, cur), file=buf)
    assert '  cache/alpha' in buf.getvalue()
    assert '/cache/alpha' not in buf.getvalue()


def test_render_pluralises_a_single_new_failure():
    buf = io.StringIO()
    _compare.render(_compare.diff([_o('a', 'passed')], [_o('a', 'failed')]), file=buf)
    assert '(1 new failure,' in buf.getvalue()


def test_markdown_render_warns_when_runs_are_disjoint():
    # The stderr warning is lost when stdout is redirected into a PR comment,
    # so the markdown body has to carry it too.
    base = [_o('alpha', 'failed')]
    cur = [_o('beta', 'failed')]
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    assert '> **Warning:** the two runs have no charms in common' in buf.getvalue()


def test_markdown_render_notes_charm_set_drift():
    base = [_o('alpha', 'failed'), _o('beta', 'passed')]
    cur = [_o('alpha', 'failed'), _o('gamma', 'passed')]
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    assert '> **Note:** 1 charm only in baseline, 1 only in current' in buf.getvalue()


def test_markdown_render_omits_drift_note_when_charm_sets_match():
    base = [_o('alpha', 'failed')]
    cur = [_o('alpha', 'failed')]
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    output = buf.getvalue()
    assert '**Note:**' not in output
    assert '**Warning:**' not in output


def test_as_dict_includes_computed_properties():
    result = _compare.diff([_o('alpha', 'passed')], [_o('beta', 'passed')])
    assert result.as_dict()['disjoint'] is True


def test_diff_unresolvable_dependencies_are_not_new_failures():
    base = [_o('alpha', 'passed'), _o('beta', 'passed'), _o('gamma', 'passed')]
    cur = [
        _o('alpha', 'failed', summary='uv resolve: no solution'),
        _o('beta', 'patcher_error', summary='uv lock failed: No solution found when resolving'),
        _o('gamma', 'failed', summary='1 failed; AssertionError x1'),
    ]
    result = _compare.diff(base, cur)
    assert result.new_unresolvable == ['/cache/alpha', '/cache/beta']
    assert result.new_failures == ['/cache/gamma']
    assert result.new_errors == []
    assert result.regressions == ['/cache/alpha', '/cache/beta', '/cache/gamma']


@pytest.mark.parametrize(
    ('output', 'unresolvable'),
    [
        (b'No solution found when resolving dependencies', True),
        (b'Failed to resolve dependencies for `alpha`', True),
        (b'Because alpha depends on ops==2.0, it failed', True),
        (b'So, because alpha depends on ops, version solving failed.', True),
        (b'SolverProblemError', True),
        # Hyrum has to add these to the charm, so this is a problem in hyrum.
        (b'URL dependencies must be expressed as direct requirements', False),
        # Python raises this too, while the tests are running.
        (b'importlib.metadata.PackageNotFoundError: No package metadata was found', False),
    ],
)
def test_only_a_failed_resolve_is_unresolvable(output: bytes, unresolvable: bool):
    summary = _summary.from_run_output(output, status='failed', returncode=1)
    assert ' resolve: ' in summary
    result = _compare.diff([_o('alpha', 'passed')], [_o('alpha', 'failed', summary=summary)])
    assert bool(result.new_unresolvable) is unresolvable
    assert bool(result.new_failures) is not unresolvable


def test_markdown_render_explains_unresolvable_dependencies():
    base = [_o('alpha', 'passed')]
    cur = [_o('alpha', 'failed', summary='uv resolve: no solution')]
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    output = buf.getvalue()
    assert "## Dependencies don't resolve\n\nThese passed in the baseline" in output
    assert '0 new failures, 1 unresolvable' in output


def test_normalise_detail_drops_uv_fetch_progress():
    # The two sides fetch different refs, so the progress lines always differ.
    baseline = (
        'uv lock failed: Using CPython 3.12.16    Updating https://github.com/canonical/operator '
        '(3.10.1)     Updated https://github.com/canonical/operator (d0…'
    )
    current = (
        'uv lock failed: Using CPython 3.12.16    Updating https://github.com/canonical/operator '
        '(release-prep-3.11.0)     Updated https://github.com/canonical…'
    )
    assert _compare.normalise_detail(baseline) == 'uv lock failed:'
    assert _compare.normalise_detail(current) == _compare.normalise_detail(baseline)


def test_normalise_detail_hides_temporary_directory_names():
    first = "command ['maturin', '-i', '/home/runner/.cache/uv/builds-v0/.tmp6LnfM1/bin/python']"
    second = "command ['maturin', '-i', '/home/runner/.cache/uv/builds-v0/.tmpquxXQN/bin/python']"
    assert _compare.normalise_detail(first) == _compare.normalise_detail(second)
    assert '/builds-v0/tmp*/bin/python' in _compare.normalise_detail(first)


@pytest.mark.parametrize(
    'detail',
    [
        'AssertionError: Updated unit-data',
        'ValueError: Updating config (attempt 2) failed',
        'RuntimeError: Using CPython 3.12 is required',
        'FileNotFoundError: /srv/tmpl_config/x',
        'FileNotFoundError: /tmp/tmpl_configs/x',
    ],
)
def test_normalise_detail_keeps_text_that_only_resembles_noise(detail: str):
    assert _compare.normalise_detail(detail) == detail


def test_normalise_detail_hides_tempfile_directory_names():
    assert _compare.normalise_detail('Error: /tmp/tmpab1_d2xy/x') == 'Error: /tmp/tmp*/x'


def test_markdown_render_does_not_fold_different_failures():
    base = [_o('alpha', 'failed', summary='AssertionError: Updated unit-data')]
    cur = [_o('alpha', 'failed', summary='AssertionError: Updated app-data')]
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    output = buf.getvalue()
    assert (
        '| failed: AssertionError: Updated unit-data | failed: AssertionError: Updated app-data |'
        in output
    )
    assert '<details>' not in output


def test_markdown_render_folds_failures_that_differ_only_in_noise():
    base = [_o('alpha', 'failed', summary='Error: /tmp/.tmpAbCdEf/x failed')]
    cur = [_o('alpha', 'failed', summary='Error: /tmp/.tmpZyXwVu/x failed')]
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    output = buf.getvalue()
    assert '## Other changes' not in output
    assert 'Failing the same way in both runs: 1 charm<' in output
    # The text itself is as it was in the current run.
    assert '| failed: Error: /tmp/.tmpZyXwVu/x failed |' in output


def test_markdown_render_lists_other_changes_to_failures():
    base = [_o('alpha', 'failed', summary='69 failed, 335 passed')]
    cur = [_o('alpha', 'failed', summary='4 failed, 415 passed')]
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    output = buf.getvalue()
    assert '## Other changes' in output
    assert (
        '| cache/alpha | failed: 69 failed, 335 passed | failed: 4 failed, 415 passed |' in output
    )
    assert '<details>' not in output


def test_markdown_render_lists_failures_that_only_one_side_ran():
    base = [_o('alpha', 'failed', summary='1 failed'), _o('beta', 'no_target')]
    cur = [
        _o('alpha', 'skipped'),
        _o('beta', 'failed', summary='2 failed'),
        _o('gamma', 'failed', summary='3 failed'),
    ]
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf)
    other = buf.getvalue().split('## Other changes')[1]
    assert "or weren't run on one side." in other
    assert '| cache/alpha | failed: 1 failed | skipped |' in other
    assert '| cache/beta | no target | failed: 2 failed |' in other
    assert '| cache/gamma | _absent_ | failed: 3 failed |' in other


def test_recheck_drops_changes_that_do_not_repeat():
    base = [
        _o('alpha', 'failed'),
        _o('beta', 'passed'),
        _o('gamma', 'passed'),
        _o('epsilon', 'failed'),
    ]
    cur = [
        _o('alpha', 'passed'),
        _o('beta', 'failed'),
        _o('gamma', 'failed'),
        _o('epsilon', 'passed'),
    ]
    result = _compare.diff(base, cur)
    # alpha's fix and beta's break don't happen again. gamma breaks again, and
    # epsilon is fixed again.
    again_base = base
    again_cur = [
        _o('alpha', 'failed'),
        _o('beta', 'passed'),
        _o('gamma', 'failed'),
        _o('epsilon', 'passed'),
    ]
    rechecked = _compare.recheck(result, again_base, again_cur)
    assert rechecked.unrepeatable == ['/cache/alpha', '/cache/beta']
    assert rechecked.resolved == ['/cache/epsilon']
    assert rechecked.new_failures == ['/cache/gamma']
    # The pass rates are still those of the full runs.
    assert rechecked.current_pass_rate == result.current_pass_rate


@pytest.mark.parametrize(
    'again',
    [
        _o('alpha', 'timeout'),
        _o('alpha', 'failed', summary='uv resolve: no solution'),
    ],
)
def test_recheck_keeps_charms_that_got_worse_in_another_way(again: pool.Outcome):
    base = [_o('alpha', 'passed')]
    result = _compare.diff(base, [_o('alpha', 'failed', summary='1 failed')])
    rechecked = _compare.recheck(result, base, [again])
    assert rechecked.new_failures == ['/cache/alpha']
    assert rechecked.regressions == ['/cache/alpha']
    assert rechecked.unrepeatable == []


def test_recheck_drops_a_break_that_was_a_fix_the_second_time():
    result = _compare.diff([_o('alpha', 'passed')], [_o('alpha', 'failed')])
    rechecked = _compare.recheck(result, [_o('alpha', 'failed')], [_o('alpha', 'passed')])
    assert rechecked.regressions == []
    assert rechecked.unrepeatable == ['/cache/alpha']


def test_recheck_keeps_charms_that_were_not_run_again():
    base = [_o('alpha', 'passed')]
    cur = [_o('alpha', 'failed')]
    rechecked = _compare.recheck(_compare.diff(base, cur), [], [])
    assert rechecked.new_failures == ['/cache/alpha']
    assert rechecked.unrepeatable == []


@pytest.mark.parametrize(
    ('again_base', 'again_cur'),
    [('skipped', 'skipped'), ('passed', 'skipped'), ('skipped', 'passed')],
)
def test_recheck_keeps_charms_that_were_skipped_the_second_time(again_base: str, again_cur: str):
    # A run with --repo saves the charms that don't match it as skipped.
    result = _compare.diff([_o('alpha', 'passed')], [_o('alpha', 'failed')])
    rechecked = _compare.recheck(result, [_o('alpha', again_base)], [_o('alpha', again_cur)])
    assert rechecked.new_failures == ['/cache/alpha']
    assert rechecked.unrepeatable == []


_RUNNER_ERROR = _o('alpha', 'runner_error', error='could not launch tox')
_LOCK_TIMEOUT = _o('alpha', 'patcher_error', error='uv lock timed out after 600s')
_NO_SOLUTION = _o('alpha', 'patcher_error', error='uv lock failed: No solution found')


@pytest.mark.parametrize('error', [_RUNNER_ERROR, _LOCK_TIMEOUT])
@pytest.mark.parametrize('side', ['baseline', 'current', 'both'])
def test_recheck_keeps_charms_that_hyrum_could_not_run_again(error: pool.Outcome, side: str):
    passed = _o('alpha', 'passed')
    again_base = passed if side == 'current' else error
    again_cur = passed if side == 'baseline' else error
    assert _compare.rerun_charms([again_base], [again_cur]) == set()
    broken = _compare.diff([passed], [_o('alpha', 'failed')])
    rechecked = _compare.recheck(broken, [again_base], [again_cur])
    assert rechecked.new_failures == ['/cache/alpha']
    assert rechecked.unrepeatable == []


def test_recheck_drops_a_break_when_neither_side_resolves_the_second_time():
    broken = _compare.diff([_o('alpha', 'passed')], [_NO_SOLUTION])
    assert broken.new_unresolvable == ['/cache/alpha']
    rechecked = _compare.recheck(broken, [_NO_SOLUTION], [_NO_SOLUTION])
    assert rechecked.regressions == []
    assert rechecked.unrepeatable == ['/cache/alpha']


@pytest.mark.parametrize(
    'again_base', [_NO_SOLUTION, _o('alpha', 'failed', summary='uv resolve: no solution')]
)
@pytest.mark.parametrize('again_cur', ['failed', 'timeout'])
def test_recheck_keeps_a_break_when_only_the_baseline_does_not_resolve(
    again_base: pool.Outcome, again_cur: str
):
    broken = _compare.diff([_o('alpha', 'passed')], [_o('alpha', 'failed')])
    again = ([again_base], [_o('alpha', again_cur)])
    assert _compare.rerun_charms(*again) == set()
    rechecked = _compare.recheck(broken, *again)
    assert rechecked.new_failures == ['/cache/alpha']
    assert rechecked.unrepeatable == []


def test_recheck_drops_a_break_that_passes_when_the_baseline_does_not_resolve():
    broken = _compare.diff([_o('alpha', 'passed')], [_o('alpha', 'failed')])
    rechecked = _compare.recheck(broken, [_NO_SOLUTION], [_o('alpha', 'passed')])
    assert rechecked.regressions == []
    assert rechecked.unrepeatable == ['/cache/alpha']


def test_recheck_drops_an_error_in_a_charm_without_the_target():
    # The first current run couldn't fetch a dependency, so it never found out
    # that the charm doesn't have the target.
    no_target = _o('alpha', 'no_target')
    result = _compare.diff([no_target], [_LOCK_TIMEOUT])
    assert result.new_errors == ['/cache/alpha']
    rechecked = _compare.recheck(result, [no_target], [no_target])
    assert rechecked.regressions == []
    assert rechecked.unrepeatable == ['/cache/alpha']


def test_markdown_render_shows_the_second_runs_of_unrepeated_changes():
    base = [_o('alpha', 'failed', summary='1 failed')]
    cur = [_o('alpha', 'passed')]
    again = ([_o('alpha', 'passed')], [_o('alpha', 'passed')])
    result = _compare.recheck(_compare.diff(base, cur), *again)
    buf = io.StringIO()
    _compare.render_markdown(base, cur, result, file=buf, rechecked=again)
    output = buf.getvalue()
    assert '0 resolved, 1 not repeated.' in output
    assert '## Not repeated when re-run' in output
    assert '| Charm | Baseline | Current | Baseline again | Current again |' in output
    assert '| cache/alpha | failed: 1 failed | passed | passed | passed |' in output
    assert '## Resolved' not in output


def test_markdown_render_shows_fixes_beside_charms_that_got_worse():
    base = [_o('alpha', 'passed'), _o('beta', 'failed')]
    cur = [_o('alpha', 'failed'), _o('beta', 'passed')]
    fixes = {
        '/cache/alpha': [
            _compare.Fix('https://github.com/canonical/dns-operators/pull/513', 'MERGED'),
        ],
    }
    buf = io.StringIO()
    _compare.render_markdown(base, cur, _compare.diff(base, cur), file=buf, fixes=fixes)
    output = buf.getvalue()
    assert '| Charm | Baseline | Current | Pull requests |' in output
    assert (
        '[canonical/dns-operators#513](https://github.com/canonical/dns-operators/pull/513)'
        ' (merged)' in output
    )
    # Resolved charms don't need a fix, so their table has no such column.
    resolved = output.split('## Resolved')[1]
    assert 'Pull requests' not in resolved


def test_load_fixes_rejects_the_wrong_shape():
    assert _compare.load_fixes({'a/b': [{'url': 'u'}]}) == {'a/b': [_compare.Fix('u')]}
    for bad in ([], {'a/b': 'u'}, {'a/b': [{'state': 'open'}]}):
        with pytest.raises(ValueError):
            _compare.load_fixes(bad)
