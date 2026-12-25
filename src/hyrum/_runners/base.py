"""Runner protocol and the dataclass every runner returns.

Runners deliberately do *not* parse their subprocess's stdout/stderr
yet — Phase 5 of the productisation plan will add structured per-test
results, and a runner-level surface area is the right place to plug
that in later. For now a runner reports pass/fail/no-target/timeout
and the captured output so callers can persist it if they wish.

Runners point the subprocess's stderr at the same pipe as its stdout, so
``RunResult.output`` is a single transcript in the order the process wrote
it — what you would have seen in a terminal. tox, make and uv all
interleave the two streams, and a failing run interleaves them most, so
ordering is worth more when triaging than knowing which stream a line came
from. The choice is made at capture time and cannot be undone: separate
pipes keep the distinction and lose the order.

One cost of merging at capture time: two writes larger than ``PIPE_BUF`` can
interleave mid-line and tear a line in half, which separate pipes cannot do.
That is what a terminal does too, but ``strip_ansi`` and the summary patterns
both work on whole lines, so a torn pytest summary line means no summary at
all for that charm. Rare, and only on noisy concurrent output, but it is the
explanation when a failing run has no one-line summary.
"""

from __future__ import annotations

import dataclasses
import enum
import os
import pathlib
import re
import shlex
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

# tox 4.64 writes a PEP 832 ``.venv`` redirect file into the project root after
# a run, for charms that declare a ``dev`` env or install the project editable.
# uv doesn't read redirect files, and refuses to lock a project whose
# ``.venv`` is a file, so one left by a baseline run breaks the relock in the
# patched run that follows. tox before 4.64 has no such setting and ignores it.
_TOX_NO_VENV_REDIRECT = 'tox.venv_redirect=false'

# Many charms set a tox-uv runner without listing tox-uv in ``requires``, and
# tox exits without running anything if the plugin is missing. Installing tox-uv
# next to tox would fix those charms and break others: it makes uv the default
# runner, and a uv venv has no pip for a charm's ``install_command`` to use. So
# only the charms that ask for a uv runner get it, in the environment that tox
# provisions for ``requires``.
_TOX_REQUIRES_TOX_UV = 'tox.requires+=tox-uv'
_TOX_UV_RUNNER_RE = re.compile(r'^\s*runner\s*=\s*uv-venv', re.MULTILINE)

# tox logs this when it can't install the packages in ``requires``, into the
# environment that it provisions for them. It stops there, so the charm's own
# environment never runs. With ``-v``, it logs an exit of 0 when they do install,
# which has to be left out because the charm's environment can fail after that.
TOX_PROVISION_FAILED_RE = re.compile(rb'^ROOT: exit -?[1-9]\d* ', re.MULTILINE)

# Matches ANSI CSI escape sequences (the `ESC[…<final>` family pytest and
# friends emit for colour). tox sets PY_COLORS=1 for its subprocesses and
# charms hard-code the same in their tox.ini, so we can't reliably disable
# colour at the source — strip it from the captured bytes instead.
_ANSI_CSI_RE = re.compile(rb'\x1b\[[0-?]*[ -/]*[@-~]')


def strip_ansi(data: bytes) -> bytes:
    """Remove ANSI CSI escape sequences from captured runner output."""
    return _ANSI_CSI_RE.sub(b'', data)


class RunStatus(enum.StrEnum):
    """Outcome of one runner invocation in one charm."""

    PASSED = 'passed'
    FAILED = 'failed'
    NO_TARGET = 'no_target'  # tox env or make target does not exist
    TIMEOUT = 'timeout'
    RUNNER_ERROR = 'runner_error'  # could not be launched, or stopped before the target


@dataclasses.dataclass(frozen=True)
class RunResult:
    """Structured result of running one target in one charm repo."""

    repo: pathlib.Path
    runner: str
    target: str
    status: RunStatus
    returncode: int | None
    duration_s: float
    output: bytes = b''
    """Merged stdout and stderr, in the order the subprocess wrote them.

    When the process never started, this carries the launch error instead.
    """

    @property
    def passed(self) -> bool:
        """Whether the runner exited cleanly."""
        return self.status is RunStatus.PASSED


@runtime_checkable
class Runner(Protocol):
    """A backend that knows how to run one target in one charm repo."""

    name: str

    @classmethod
    def detect(cls, repo: pathlib.Path) -> bool:
        """Return ``True`` if this runner can potentially run in ``repo``."""
        ...

    async def run(self, repo: pathlib.Path, target: str) -> RunResult:
        """Run ``target`` in ``repo`` and return the structured result."""
        ...


def launch_failure(
    repo: pathlib.Path,
    *,
    runner: str,
    target: str,
    argv: Sequence[str],
    exc: OSError,
) -> RunResult:
    """Build a ``runner_error`` result for a runner that could not be launched.

    A missing or unexecutable backend is a problem with the host, not with the
    charm, so it gets its own status rather than being folded into ``failed``
    (which reads as a genuine test failure) or into the pool's
    ``patcher_error`` catch-all (which reads as a patching problem).
    """
    return RunResult(
        repo=repo,
        runner=runner,
        target=target,
        status=RunStatus.RUNNER_ERROR,
        returncode=None,
        duration_s=0.0,
        output=f'could not run {argv[0]!r}: {exc}'.encode(),
    )


def subprocess_env(repo: pathlib.Path) -> dict[str, str]:
    """Return hyrum's environment, with the tox overrides that ``repo`` needs.

    Tox is told not to write into the checkout, and to provision tox-uv if the
    charm uses one of its runners. Used for make as well as tox, since some
    charms' Makefiles call tox.
    """
    env = dict(os.environ)
    overrides = [o.strip() for o in env.get('TOX_OVERRIDE', '').split(';') if o.strip()]
    overrides.append(_TOX_NO_VENV_REDIRECT)
    if _uses_tox_uv_runner(repo):
        overrides.append(_TOX_REQUIRES_TOX_UV)
    env['TOX_OVERRIDE'] = ';'.join(overrides)
    return env


def _uses_tox_uv_runner(repo: pathlib.Path) -> bool:
    """Return True if any environment in the charm's ``tox.ini`` sets a tox-uv runner."""
    try:
        tox_ini = (repo / 'tox.ini').read_text(encoding='utf-8', errors='replace')
    except OSError:
        return False
    return _TOX_UV_RUNNER_RE.search(tox_ini) is not None


def split_executable(executable: str | Sequence[str]) -> list[str]:
    """Accept either a shell-quoted string (``'uvx tox'``) or a list."""
    if isinstance(executable, str):
        return shlex.split(executable)
    return list(executable)
