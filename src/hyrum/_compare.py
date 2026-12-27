"""Run-to-run diff: compare two sets of hyrum results."""

from __future__ import annotations

import dataclasses
import pathlib
import re
import sys
from collections.abc import Mapping, Sequence
from typing import TextIO

from hyrum import _ansi, _percent
from hyrum import _pool as pool

# Version of the `hyrum compare --format json` payload, independent of the
# results-file schema version. 2 moved charms whose dependencies stopped
# resolving out of `new_failures` and `new_errors` into `new_unresolvable`,
# and added `unrepeatable`.
JSON_FORMAT_VERSION = 2

# ``runner_error`` and ``patcher_error`` are host problems rather than charm
# results, so they count as errors but are not "ran": leaving them out of the
# denominator keeps a run that couldn't launch tox from inflating the pass rate.
_ERROR_STATUSES: frozenset[str] = frozenset({'patcher_error', 'runner_error', 'timeout'})
_RAN_STATUSES: frozenset[str] = frozenset({'passed', 'failed', 'timeout'})
# Statuses that mean the charm was actually broken, as opposed to never
# reaching the runner at all (`skipped`, `no_target`). Recovering from any of
# these counts as resolved; starting to run again after being skipped does not.
_NON_PASSING: frozenset[str] = frozenset({
    'failed',
    'timeout',
    'patcher_error',
    'runner_error',
})


# The summaries that say the charm's dependencies didn't resolve, so its tests
# never ran. `_summary` has two more labels for resolvers that are left out. uv
# asking for a direct requirement means that hyrum didn't patch the charm
# properly, and Poetry's "package not found" also matches the error Python
# raises when an installed package's metadata is missing.
_UNRESOLVABLE_SUMMARIES: frozenset[str] = frozenset({
    'uv resolve: no solution',
    'uv resolve: failed to resolve dependencies',
    'uv resolve: dependency conflict',
    'poetry resolve: version solving failed',
    'poetry resolve: solver error',
})

# What a relock prints when nothing satisfies the patched requirements. A
# relock that fails is a `patcher_error` (see canonical/hyrum#179), so the
# text is in the error rather than in a resolver summary.
_UNRESOLVABLE_RELOCK = ('No solution found', 'version solving failed')

# Noise that differs between two runs of the same failure, and that would
# otherwise make a charm that fails the same way look changed.
_DETAIL_NOISE: tuple[tuple[re.Pattern[str], str], ...] = (
    # uv's progress lines when it fetches a git source, which name the ref and
    # the commit (canonical/hyrum#253). A truncated summary can end partway
    # through one, so the bracketed ref, and its closing bracket, are optional.
    # The URL is not, since a test can say that it updated something too.
    (re.compile(r'\s*(?:Updating|Updated) [a-z+]+://\S+(?: \([^)\s]*\)?)?'), ''),
    (re.compile(r'\s*Using CPython \d+\.\d+\.\d+\S*(?: interpreter at: \S+)?'), ''),
    # The random part of a temporary directory: `.tmp` and six characters from
    # uv, and `tmp` and eight from tempfile, which has to be directly in /tmp
    # because `tmpl_config` has the same shape.
    (re.compile(r'(?<=/)\.tmp[A-Za-z0-9]{6}(?!\w)|(?<=/tmp/)tmp[a-z0-9_]{8}(?!\w)'), 'tmp*'),
    (re.compile(r'\s+'), ' '),
)


def normalise_detail(detail: str) -> str:
    """Return a failure summary with the parts that differ from run to run removed."""
    for pattern, replacement in _DETAIL_NOISE:
        detail = pattern.sub(replacement, detail)
    return detail.strip()


def is_unresolvable(outcome: pool.Outcome) -> bool:
    """Say whether a charm's dependencies didn't resolve, so its tests never ran."""
    if outcome.status == 'failed':
        return outcome.summary in _UNRESOLVABLE_SUMMARIES
    if outcome.status == 'patcher_error':
        text = f'{outcome.summary} {outcome.error}'
        return any(marker in text for marker in _UNRESOLVABLE_RELOCK)
    return False


def _plural(n: int, singular: str, plural: str = '') -> str:
    """Return ``"<n> <word>"`` with *word* agreeing with *n*."""
    return f'{n} {singular}' if n == 1 else f'{n} {plural or singular + "s"}'


@dataclasses.dataclass
class CompareResult:
    """Status-level diff between two hyrum runs."""

    new_failures: list[str]
    resolved: list[str]
    new_errors: list[str]
    # Passed in the baseline, and the current run couldn't resolve the charm's
    # dependencies, so its tests never ran. Kept apart from new failures,
    # because the cause is as often an exact pin elsewhere in the charm's
    # dependencies as a real break.
    new_unresolvable: list[str]
    only_in_baseline: list[str]
    only_in_current: list[str]
    common: int
    baseline_pass_rate: float | None
    current_pass_rate: float | None
    baseline_passed: int
    baseline_ran: int
    current_passed: int
    current_ran: int
    # Charms that changed between the two runs, but didn't change the same
    # way when both sides were run again (see `recheck`).
    unrepeatable: list[str] = dataclasses.field(default_factory=list[str])

    @property
    def regressions(self) -> list[str]:
        """Every charm that got worse, whatever the kind of change."""
        return sorted({*self.new_failures, *self.new_errors, *self.new_unresolvable})

    @property
    def disjoint(self) -> bool:
        """Both runs have charms, but none in common — the comparison is meaningless."""
        return self.common == 0 and bool(self.only_in_baseline) and bool(self.only_in_current)

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-ready mapping, including the computed properties.

        ``dataclasses.asdict`` silently omits properties, so serialising
        through it would quietly drop ``disjoint`` and anything added later.
        """
        payload: dict[str, object] = dataclasses.asdict(self)
        payload['disjoint'] = self.disjoint
        return payload


def diff(baseline: list[pool.Outcome], current: list[pool.Outcome]) -> CompareResult:
    """Compute the status-level diff between *baseline* and *current* run results."""
    base_by_key = {str(o.repo): o for o in baseline}
    cur_by_key = {str(o.repo): o for o in current}

    new_failures: list[str] = []
    resolved: list[str] = []
    new_errors: list[str] = []
    new_unresolvable: list[str] = []

    for key in sorted(cur_by_key):
        cur = cur_by_key[key]
        base = base_by_key.get(key)
        if base is None:
            # A charm the baseline never ran cannot have regressed against it:
            # counting its timeout as a "new error" would trip
            # --fail-on-regression the first time a charm joins the collection.
            continue
        base_status = base.status
        cur_status = cur.status

        if base_status == 'passed' and is_unresolvable(cur):
            new_unresolvable.append(key)
        elif base_status == 'passed' and cur_status == 'failed':
            new_failures.append(key)
        elif base_status in _NON_PASSING and cur_status == 'passed':
            # Any broken -> passing transition, not just failed -> passed:
            # new_errors counts entering an error state, so leaving one has to
            # be reported too, or fixing a patcher bug across the fleet renders
            # as "No changes between runs".
            resolved.append(key)
        elif cur_status in _ERROR_STATUSES and base_status not in _ERROR_STATUSES:
            new_errors.append(key)

    base_ran = sum(1 for o in baseline if o.status in _RAN_STATUSES)
    cur_ran = sum(1 for o in current if o.status in _RAN_STATUSES)
    base_passed = sum(1 for o in baseline if o.status == 'passed')
    cur_passed = sum(1 for o in current if o.status == 'passed')

    base_keys = set(base_by_key)
    cur_keys = set(cur_by_key)

    return CompareResult(
        new_failures=new_failures,
        resolved=resolved,
        new_errors=new_errors,
        new_unresolvable=new_unresolvable,
        only_in_baseline=sorted(base_keys - cur_keys),
        only_in_current=sorted(cur_keys - base_keys),
        common=len(base_keys & cur_keys),
        baseline_pass_rate=base_passed / base_ran if base_ran else None,
        current_pass_rate=cur_passed / cur_ran if cur_ran else None,
        baseline_passed=base_passed,
        baseline_ran=base_ran,
        current_passed=cur_passed,
        current_ran=cur_ran,
    )


def rerun_charms(baseline: Sequence[pool.Outcome], current: Sequence[pool.Outcome]) -> set[str]:
    """Return the charms that a second run of both sides ran again on each side.

    A `runner_error`, or a `patcher_error` that isn't about the charm's
    dependencies, says nothing about the charm, so it doesn't count. `no_target`
    does: a charm that has no target both times didn't break.

    A charm whose tests failed on the current side doesn't count if its
    dependencies didn't resolve on the baseline side. The baseline's tests never
    ran, so they can't show that the charm fails without the change.
    """

    def rerun(outcomes: Sequence[pool.Outcome]) -> set[str]:
        return {
            str(o.repo)
            for o in outcomes
            if o.status in _RAN_STATUSES or o.status == 'no_target' or is_unresolvable(o)
        }

    baseline_unresolvable = {str(o.repo) for o in baseline if is_unresolvable(o)}
    current_failed = {
        str(o.repo)
        for o in current
        if o.status in {'failed', 'timeout'} and not is_unresolvable(o)
    }
    return (rerun(baseline) & rerun(current)) - (baseline_unresolvable & current_failed)


def recheck(
    result: CompareResult,
    baseline: Sequence[pool.Outcome],
    current: Sequence[pool.Outcome],
) -> CompareResult:
    """Keep only the changes that a second run of both sides repeats.

    *baseline* and *current* are a second run of each side, usually of only the
    charms that changed the first time, and ideally both on the same machine.
    A charm whose change the second runs don't repeat moves to
    `unrepeatable`: a flaky test, or one that depends on the machine it ran
    on (canonical/hyrum#261), rather than anything the change did. A charm
    that got worse both times has repeated, even if it failed one time and
    timed out the other, and stays where the first runs put it. A charm that
    wasn't run again, on either side, keeps its first result. That includes
    one that was skipped, which is how a run with `--repo` saves the charms
    that don't match, and one that hyrum couldn't run (see `rerun_charms`).

    The pass rates are still those of the first runs, which ran every charm.
    """
    again = diff(list(baseline), list(current))
    rerun = rerun_charms(baseline, current)
    repeated = {
        *(set(result.regressions) & set(again.regressions)),
        *(set(result.resolved) & set(again.resolved)),
    }
    unrepeatable = sorted(({*result.regressions, *result.resolved} & rerun) - repeated)

    def keep(charms: list[str]) -> list[str]:
        return [charm for charm in charms if charm not in unrepeatable]

    return dataclasses.replace(
        result,
        new_failures=keep(result.new_failures),
        resolved=keep(result.resolved),
        new_errors=keep(result.new_errors),
        new_unresolvable=keep(result.new_unresolvable),
        unrepeatable=unrepeatable,
    )


def _section(file: TextIO, title: str, charms: list[str], tint_code: str, use_color: bool) -> None:
    if not charms:
        return
    bold = _ansi.BOLD if use_color else ''
    tint = tint_code if use_color else ''
    reset = _ansi.RESET if use_color else ''
    print(file=file)
    print(f'{bold}{title.upper()}{reset}', file=file)
    print(file=file)
    for charm in charms:
        print(f'  {tint}{_short(charm)}{reset}', file=file)


# Both renderers share these, so a warning added to one cannot go missing from
# the other — `--format markdown` is redirected into PR comments, where a lost
# warning reads as "nothing changed".
_DISJOINT_WARNING = 'the two runs have no charms in common — this comparison is meaningless.'
_UNRESOLVABLE_HEADING = "Dependencies don't resolve"
_UNREPEATABLE_HEADING = 'Not repeated when re-run'


def _counts(result: CompareResult) -> str:
    """Say how many charms changed in each way."""
    counts = (
        f'{_plural(len(result.new_failures), "new failure")}, '
        f'{len(result.new_unresolvable)} unresolvable, '
        f'{_plural(len(result.new_errors), "new error")}, '
        f'{len(result.resolved)} resolved'
    )
    # The pass rates are from the first runs, so without these the numbers
    # wouldn't add up. There are only any after a recheck.
    if result.unrepeatable:
        counts += f', {len(result.unrepeatable)} not repeated'
    return counts


def _drift_sentence(result: CompareResult) -> str:
    """Describe the charms that appear in only one of the two runs."""
    return (
        f'{_plural(len(result.only_in_baseline), "charm")} only in baseline, '
        f'{len(result.only_in_current)} only in current — these cannot regress '
        f"or resolve, but each one counts towards its own run's pass rate."
    )


def _fmt_pct(rate: float | None) -> str:
    # One decimal, to match the percentage-point delta: at whole-number
    # precision a single regression across a few hundred charms is invisible.
    return 'n/a' if rate is None else _percent.format_pct(rate, decimals=1)


def render(result: CompareResult, *, file: TextIO | None = None) -> None:
    """Print a plain-text diff summary of *result* to *file* (defaults to stdout)."""
    out: TextIO = file if file is not None else sys.stdout
    use_color = _ansi.use_colour(out)
    bold = _ansi.BOLD if use_color else ''
    green = _ansi.GREEN if use_color else ''
    reset = _ansi.RESET if use_color else ''

    current_pct = _fmt_pct(result.current_pass_rate)
    baseline_pct = _fmt_pct(result.baseline_pass_rate)
    if result.current_pass_rate is None or result.baseline_pass_rate is None:
        delta_str = 'n/a'
    else:
        # Percentage *points*, to one decimal: a 0.4-point regression must not
        # round away to '+0%', and suffixing '%' instead of 'pts' would be
        # ambiguous — 50% -> 60% is +10 points but +20% relative.
        delta_pts = (result.current_pass_rate - result.baseline_pass_rate) * 100
        sign = '+' if delta_pts >= 0 else ''
        delta_str = f'{sign}{delta_pts:.1f} pts'
    print(
        f'Pass rate: {bold}{current_pct}{reset} '
        f'(was {baseline_pct}) '
        f'delta {bold}{delta_str}{reset} '
        f'({_counts(result)})',
        file=out,
    )

    _section(out, 'New failures', result.new_failures, _ansi.RED, use_color)
    _section(out, _UNRESOLVABLE_HEADING, result.new_unresolvable, _ansi.RED, use_color)
    _section(out, 'Resolved', result.resolved, _ansi.GREEN, use_color)
    _section(out, 'New errors', result.new_errors, _ansi.BRIGHT_RED, use_color)
    _section(out, _UNREPEATABLE_HEADING, result.unrepeatable, '', use_color)

    if result.disjoint:
        red = _ansi.BRIGHT_RED if use_color else ''
        print(f'{red}Warning: {_DISJOINT_WARNING}{reset}', file=out)
    elif not result.regressions and not result.resolved and not result.unrepeatable:
        print(f'{green}No changes between runs.{reset}', file=out)

    if result.only_in_baseline or result.only_in_current:
        print(file=out)
        print(f'Note: {_drift_sentence(result)}', file=out)


def _short(repo: str) -> str:
    """Shorten a charm key for the table.

    Keys saved by current hyrum are already charms-dir-relative
    (``owner/charm``, or deeper for a charm inside a monorepo) and pass
    through unchanged. Absolute paths from older results files keep their
    last two segments so different owners' charms of the same name stay
    distinguishable.
    """
    path = pathlib.PurePosixPath(repo)
    if not path.is_absolute():
        return repo
    return '/'.join(path.parts[-2:]) if len(path.parts) > 2 else repo


def _md_escape(s: str) -> str:
    return s.replace('|', '\\|').replace('\n', ' ').replace('\r', ' ')


def _cell(outcome: pool.Outcome | None) -> str:
    if outcome is None:
        return '_absent_'
    if outcome.status == 'passed':
        return 'passed'
    if outcome.status == 'skipped':
        return f'skipped ({outcome.skip_reason})' if outcome.skip_reason else 'skipped'
    if outcome.status == 'no_target':
        return 'no target'
    detail = ' '.join((outcome.summary or outcome.error or '').split())
    return f'{outcome.status}: {detail}' if detail else outcome.status


def _same_failure(baseline: pool.Outcome, current: pool.Outcome) -> bool:
    """Say whether a charm failed the same way in both runs, apart from noise."""
    return normalise_detail(_cell(baseline)) == normalise_detail(_cell(current))


@dataclasses.dataclass(frozen=True)
class Fix:
    """A pull request in a charm's repository that may fix its failure."""

    url: str
    state: str = ''

    @property
    def label(self) -> str:
        """`owner/repo#N`, from a pull request URL, or the URL if it isn't one."""
        match = re.search(r'github\.com/([^/]+/[^/]+)/pull/(\d+)', self.url)
        return f'{match[1]}#{match[2]}' if match else self.url


def load_fixes(data: object) -> dict[str, list[Fix]]:
    """Read the `--fixes` mapping of charm to pull requests.

    The JSON is an object from charm key (as in the comparison) to a list of
    pull requests, each an object with a `url` and, optionally, a `state`.
    """
    if not isinstance(data, dict):
        raise ValueError('the fixes file must hold a JSON object')
    fixes: dict[str, list[Fix]] = {}
    for key, entries in data.items():
        if not isinstance(key, str) or not isinstance(entries, list):
            raise ValueError('each charm in the fixes file must map to a list')
        found: list[Fix] = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get('url'), str):
                raise ValueError(f'each fix for {key} must be an object with a url')
            state = entry.get('state', '')
            found.append(Fix(url=entry['url'], state=state if isinstance(state, str) else ''))
        fixes[key] = found
    return fixes


def _fix_cell(fixes: Sequence[Fix]) -> str:
    return ', '.join(
        f'[{fix.label}]({fix.url})' + (f' ({fix.state.lower()})' if fix.state else '')
        for fix in fixes
    )


def _table(
    out: TextIO,
    keys: Sequence[str],
    columns: Sequence[tuple[str, Mapping[str, pool.Outcome]]],
    fixes: Mapping[str, Sequence[Fix]] | None = None,
) -> None:
    """Print a table with a row per charm and a column per run."""
    headings = ['Charm', *(name for name, _ in columns)]
    if fixes is not None:
        headings.append('Pull requests')
    print('| ' + ' | '.join(headings) + ' |', file=out)
    print('|' + ' --- |' * len(headings), file=out)
    for key in keys:
        cells = [_short(key), *(_cell(outcomes.get(key)) for _, outcomes in columns)]
        if fixes is not None:
            cells.append(_fix_cell(fixes.get(key, ())))
        print('| ' + ' | '.join(_md_escape(cell) for cell in cells) + ' |', file=out)
    print(file=out)


# Each section of the Markdown, in the order they are printed: its heading,
# the list it comes from, and a sentence saying what it means, if it needs one.
_MARKDOWN_SECTIONS: tuple[tuple[str, str, str], ...] = (
    ('New failures', 'new_failures', ''),
    (
        _UNRESOLVABLE_HEADING,
        'new_unresolvable',
        "These passed in the baseline, but their dependencies didn't resolve in the current "
        "run, so their tests didn't run. That's a break if the charm allows the new version, "
        'and noise if a dependency pins an exact version of the patched package.',
    ),
    ('New errors', 'new_errors', ''),
    ('Resolved', 'resolved', ''),
)


def render_markdown(
    baseline: list[pool.Outcome],
    current: list[pool.Outcome],
    result: CompareResult,
    *,
    file: TextIO | None = None,
    title: str = 'hyrum run comparison',
    rechecked: tuple[list[pool.Outcome], list[pool.Outcome]] | None = None,
    fixes: Mapping[str, Sequence[Fix]] | None = None,
) -> None:
    """Print the comparison as Markdown, with a table for each kind of change.

    The charms that fail the same way in both runs say nothing about what
    changed, so they are folded away at the end, with one column, since the
    two runs agree. *rechecked* is the second run of each side that
    `recheck` was given, for the table of changes that didn't repeat.
    *fixes* adds a column of pull requests to the tables of charms that got
    worse.
    """
    out: TextIO = file if file is not None else sys.stdout
    base_by_key = {str(o.repo): o for o in baseline}
    cur_by_key = {str(o.repo): o for o in current}
    runs = [('Baseline', base_by_key), ('Current', cur_by_key)]

    print(f'# {title}', file=out)
    print(file=out)
    print(
        f'Baseline pass rate: **{_fmt_pct(result.baseline_pass_rate)}** '
        f'({result.baseline_passed}/{result.baseline_ran}). '
        f'Current pass rate: **{_fmt_pct(result.current_pass_rate)}** '
        f'({result.current_passed}/{result.current_ran}). '
        f'{_counts(result)}.',
        file=out,
    )
    print(file=out)

    if result.disjoint:
        print(f'> **Warning:** {_DISJOINT_WARNING}', file=out)
        print(file=out)
    if result.only_in_baseline or result.only_in_current:
        print(f'> **Note:** {_drift_sentence(result)}', file=out)
        print(file=out)

    shown: set[str] = set()
    for heading, attribute, explanation in _MARKDOWN_SECTIONS:
        charms: list[str] = getattr(result, attribute)
        if not charms:
            continue
        print(f'## {heading}', file=out)
        print(file=out)
        if explanation:
            print(explanation, file=out)
            print(file=out)
        worse = attribute != 'resolved'
        _table(out, sorted(charms, key=_short), runs, fixes if worse else None)
        shown.update(charms)

    if result.unrepeatable:
        print(f'## {_UNREPEATABLE_HEADING}', file=out)
        print(file=out)
        print(
            'These got worse or better between the two runs, but not when both sides were '
            'run again, so the change is more likely a flaky test or a difference between '
            'machines than anything in the current run.',
            file=out,
        )
        print(file=out)
        columns = list(runs)
        if rechecked is not None:
            columns += [
                ('Baseline again', {str(o.repo): o for o in rechecked[0]}),
                ('Current again', {str(o.repo): o for o in rechecked[1]}),
            ]
        _table(out, sorted(result.unrepeatable, key=_short), columns)
        shown.update(result.unrepeatable)

    keys = sorted(set(base_by_key) | set(cur_by_key), key=_short)
    failing = [
        key
        for key in keys
        if key not in shown
        and any(
            o is not None and o.status in _NON_PASSING
            for o in (base_by_key.get(key), cur_by_key.get(key))
        )
    ]
    same = [
        key
        for key in failing
        if key in base_by_key
        and key in cur_by_key
        and _same_failure(base_by_key[key], cur_by_key[key])
    ]
    other = [key for key in failing if key not in same]

    if other:
        print('## Other changes', file=out)
        print(file=out)
        print(
            "These failed in at least one run, but not in the same way in both, or weren't run "
            'on one side.',
            file=out,
        )
        print(file=out)
        _table(out, other, runs)

    if not shown and not other and not same:
        print('_No non-passing charms in either run._', file=out)
        return

    if same:
        print(
            '<details><summary>Failing the same way in both runs: '
            f'{_plural(len(same), "charm")}</summary>',
            file=out,
        )
        print(file=out)
        _table(out, same, [('Both runs', cur_by_key)])
        print('</details>', file=out)
