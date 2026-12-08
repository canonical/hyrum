# AGENTS.md

This file provides guidance to AI agents when working with code in this repository.

## Project Overview

`hyrum` bulk-runs a check (typically lint or unit tests) across many charm
repositories, optionally swapping out one of their dependencies first — for
example, pointing every charm's `ops` dependency at a development branch of
the [operator](https://github.com/canonical/operator) repo to see which charms
it breaks. The runner backend is either `tox` or `make`, auto-detected per
charm.

Named for [Hyrum's law](https://www.hyrumslaw.com/): the tool exists to
surface the consumers who depend on observable behaviour of an upstream
dependency before that behaviour changes.

## Common Commands

```bash
make lint    # ruff check + ruff format --check + codespell + pyright (strict)
make unit    # pytest with coverage
make format  # apply ruff formatting
make all     # format + lint + unit
make help    # list every target
```

`uv` is the dependency manager (see `pyproject.toml`'s `[dependency-groups]`).
Each `make` target runs `uv run …`, which auto-syncs the default groups.
Pre-commit hooks mirror the CI checks; install them with `pre-commit install`.

## Code and Documentation Style

This project follows the Charm Tech team style guides. Read them if more
clarification is required:

- [Documentation and docstring style](https://github.com/canonical/charm-tech/blob/main/style/docs.md)
- [Python style](https://github.com/canonical/charm-tech/blob/main/style/python.md)

Ensure that `pre-commit` is installed (with the user's permission) so that
style is enforced with every commit. If the user does not permit using
`pre-commit`, *always* ensure `make all` shows no issues
before committing.

Avoid writing prose documentation: that is a task for humans. When reviewing
documentation, pay particular attention to consistency with the style guides
above.

## Architecture

- Entry point: `hyrum._cli:main` — an `argparse` parser with three
  subcommands: `check` (the core bulk-runner), `get-charms` (clones/pulls
  every repository listed in `charm-list/charms.csv` into the cache
  folder), and `compare` (diffs two saved runs).
- `results` / `compare` — run persistence and run-to-run diff. `check`
  saves outcomes as JSON (`--save` / `--auto-save`, rolling by target);
  `compare` diffs two such files as text, markdown, or JSON. Charms are
  keyed by `owner/name`, not cache path, so runs from different hosts
  compare. Exit codes: 0 clean, 1 regression (with
  `--fail-on-regression`), 2 bad input or no charms in common.
- `enumerate` / `filters` / `frameworks` / `config` — repo selection. The
  `hyrum check` subcommand does not curate the charm collection; it
  expects a pre-populated cache folder. `hyrum get-charms` populates it.
  The cache is `<charms-dir>/<owner>/<leaf>`, so a repository is the
  *second* level down: the depth budget for finding charms in a monorepo,
  and the "no charm found" warning, are both counted per repository rather
  than per owner. Counting from the top level instead spends a level of
  the budget before the repo root, and attributes the warning to an owner,
  which never fires because some repo under it has charms.
- `get_charms` — distributed cache-population subcommand: shallow-clones
  or pulls every repository in the CSV concurrently via `asyncio`.
- `patchers/` — `Patcher` protocol, `NullPatcher`, `PatcherStack`,
  `OpsSourcePatcher`. The protocol is deliberately narrow so a future
  charm-library patcher (vendored `lib/charms/…/v<n>/<file>.py` swapped from a
  git source) can slot in without changes elsewhere.
- `runners/` — `ToxRunner`, `MakeRunner`, `auto()` per-charm with fallback.
  GNU make's missing-target ambiguity is handled by probing with
  `make -nq` and falling back to inspecting the run's output. Runners
  capture stderr into the stdout pipe, so `RunResult.output` is a single
  transcript in the order the process wrote it; the `-nq` probe is the one
  place that keeps the streams apart, because it reads stderr as a signal.
- `pool` — async worker pool, `Outcome` dataclass with `patcher_error` and
  `runner_error` as statuses distinct from `failed` (so infrastructure
  problems don't get mis-attributed to the charm). The `check` subcommand
  preflights `--patch` git refs and the runner executables before the pool
  starts, so a typo or a missing tool fails once, not once per charm.
- `report` — Rich tally + verbose offender lists.
- `.workshop/` — the `dev` workshop definition and the in-project `hyrum`
  SDK behind it. The SDK's hooks install the development tooling and the
  build dependencies the curated charm list needs; the store `pi` SDK adds
  the Pi coding agent. The workshop's actions wrap the `make` targets, the
  CLI, and Pi. `CONTRIBUTING.md` has the commands.
- `tools/` — stdlib-only maintenance scripts that are **not** shipped in the
  hyrum wheel. `tools/update_charm_list.py` refreshes
  `charm-list/charms.csv` from Charmhub. Keep additions stdlib-only so they
  can run without a wheel install.

Scope during the 26.10 cycle is **lint and unit tests only**. Do not add
integration-test support.

## Testing

- Unit tests live in `tests/` and follow the layout of `src/hyrum/`.
- Subprocess-driven runners are tested with a `FakeProc` / `FakeSpawner`
  pair (see `tests/test_runners.py`) that monkeypatches
  `asyncio.create_subprocess_exec`, so the runner tests spawn no real
  subprocesses.
- `tests/test_process.py` is the exception: a few of its tests run `sh` for
  real, because killing a whole process group (grandchildren included) is
  what `hyrum._process` is for, and a fake can't show that. Keep real
  processes to that file, and keep them short-lived.
- The ops-source patcher's lockfile regeneration is monkeypatched out (the
  `_run_lock` helper) so unit tests don't spawn `poetry` / `uv`.

## Documentation

`docs/` is the Canonical Sphinx stack with its own pip venv (`docs/.venv`), not
`uv`; `make -C docs help` lists the targets. `linkcheck`, `spelling`, `vale` and
`woke` all run in CI. Read the Docs builds the HTML (`docs/.readthedocs.yaml`)
and the site is proxied at `https://canonical.com/juju/docs/hyrum/`.

- `docs/_dev/` is vendored stack tooling: never edit or reformat it.
  `make -C docs update` diffs it against upstream.
- Add unknown words to `docs/.custom_wordlist.txt` (keep the trailing newline).
- Prefer wording that avoids UK/US spelling splits; where there is no
  alternative, use UK spelling and add the word to the wordlist.
