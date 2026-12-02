"""``make`` backend.

GNU make has no dedicated exit code for "target does not exist": it
emits exit code 2 along with ``No rule to make target '<target>'`` on
stderr, which is the same exit code it uses for other errors. We
detect the "no such target" case from that message so the tool can
record it as a skip rather than a failure — matching tox's 254
behaviour.

We probe targets with ``make -nq <target>`` (dry-run, question-mode)
before invoking the real recipe: it has no side effects, returns 2 if
the target does not exist, and lets us distinguish that case cleanly
even when the Makefile is non-trivial. The probe keeps its two streams
on separate pipes, because it reads stderr as a signal rather than for
a human; the real invocation merges them so the captured transcript
keeps its order.
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import re
import time
from collections.abc import Sequence

from hyrum import _process
from hyrum._runners import base

logger = logging.getLogger(__name__)

# make prefixes its own diagnostics with `make:`, so anchoring to that keeps
# recipe output that happens to mention a missing target from being read as
# one - the real invocation captures stdout and stderr on one pipe, so the
# recipe's own output reaches this check too. A sub-make's `make[1]:` prefix
# is deliberately not matched: a nested target being absent does not mean the
# target we asked for is.
_NO_RULE_RE = re.compile(rb'(?mi)^make: \*\*\* No rule to make target\b')


class MakeRunner:
    """Run a target via ``make <target>``."""

    name = 'make'

    def __init__(
        self,
        *,
        executable: str | Sequence[str] = 'make',
        timeout: int = 1800,
        python: base.PythonSelector | None = None,
    ):
        self._executable = base.split_executable(executable)
        self._timeout = timeout
        self._python = python

    @classmethod
    def detect(cls, repo: pathlib.Path) -> bool:
        """Return True if ``repo`` has a Makefile (either case)."""
        return (repo / 'Makefile').exists() or (repo / 'makefile').exists()

    async def run(self, repo: pathlib.Path, target: str) -> base.RunResult:
        """Probe with ``-nq`` for the target, then invoke make and capture."""
        python = self._python(repo) if self._python is not None else None
        return await self.run_with_python(repo, target, python)

    async def run_with_python(
        self, repo: pathlib.Path, target: str, python: str | None
    ) -> base.RunResult:
        """Like `run`, with the interpreter already chosen (``None`` for no override)."""
        if await self._target_missing(repo, target, python):
            return base.RunResult(
                repo=repo,
                runner=self.name,
                target=target,
                status=base.RunStatus.NO_TARGET,
                returncode=None,
                duration_s=0.0,
            )

        argv = [*self._executable, target]
        logger.info('make %s in %s%s', target, repo, base.describe_python(python))
        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=repo.resolve(),
                stdout=asyncio.subprocess.PIPE,
                # Same pipe for both streams so the captured transcript keeps
                # the order make and its recipes actually wrote in.
                stderr=asyncio.subprocess.STDOUT,
                # A make target usually runs the tox env of the same name. If it
                # doesn't, tox ignores the override for the missing section.
                env=base.subprocess_env(python, tox_env=target),
                # Its own process group, so a timeout or Ctrl-C can kill what it
                # spawns as well -- see hyrum._process.
                start_new_session=True,
            )
        except OSError as exc:
            logger.error('could not launch %s in %s: %s', argv[0], repo, exc)
            return base.launch_failure(repo, runner=self.name, target=target, argv=argv, exc=exc)
        try:
            output, _ = await _process.communicate(proc, self._timeout)
        except TimeoutError:
            return base.RunResult(
                repo=repo,
                runner=self.name,
                target=target,
                status=base.RunStatus.TIMEOUT,
                returncode=None,
                duration_s=time.monotonic() - started,
                python=python,
            )

        duration = time.monotonic() - started
        output = base.strip_ansi(output)
        rc = proc.returncode
        if rc == 0:
            status = base.RunStatus.PASSED
        elif _looks_like_missing_target(output):
            status = base.RunStatus.NO_TARGET
        else:
            status = base.RunStatus.FAILED
        return base.RunResult(
            repo=repo,
            runner=self.name,
            target=target,
            status=status,
            returncode=rc,
            duration_s=duration,
            output=output,
            python=python,
        )

    async def _target_missing(self, repo: pathlib.Path, target: str, python: str | None) -> bool:
        """Return True if ``make -nq <target>`` reports the target unknown."""
        argv = [*self._executable, '-nq', target]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=repo.resolve(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # make still runs ``+`` recipe lines under -n and -q, so a
                # ``+tox`` recipe would run here too.
                env=base.subprocess_env(python, tox_env=target),
                # Its own process group, so a timeout or Ctrl-C can kill what it
                # spawns as well -- see hyrum._process.
                start_new_session=True,
            )
        except OSError:
            # make can't be launched; let the real invocation report it as a
            # runner_error rather than swallowing the cause here.
            return False
        try:
            _, stderr = await _process.communicate(proc, 30)
        except TimeoutError:
            return False
        return _looks_like_missing_target(stderr)


def _looks_like_missing_target(output: bytes) -> bool:
    return _NO_RULE_RE.search(output) is not None
