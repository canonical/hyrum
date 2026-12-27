"""``tox`` backend."""

from __future__ import annotations

import asyncio
import logging
import pathlib
import time
from collections.abc import Sequence

from hyrum import _process
from hyrum._runners import base

logger = logging.getLogger(__name__)

# tox exits with this for every error that it reports itself, as a
# ``HandledError``, before it runs the environment. One of those is that the
# charm's tox.ini doesn't have the requested environment, which we treat as a
# skip rather than a failure. Others, such as a runner whose plugin isn't
# installed, mean the charm was never tested. A charm's own command can exit with
# 254 as well, so only the output tells these apart.
_TOX_HANDLED_ERROR_RETURNCODE = 254
_TOX_HANDLED_ERROR = b'HandledError|'
_TOX_NO_ENV = b'HandledError| provided environments not found'


class ToxRunner:
    """Run a target via ``tox -e <target>``."""

    name = 'tox'

    def __init__(
        self,
        *,
        executable: str | Sequence[str] = 'tox',
        timeout: int = 1800,
    ):
        self._executable = base.split_executable(executable)
        self._timeout = timeout

    @classmethod
    def detect(cls, repo: pathlib.Path) -> bool:
        """Return True if ``repo`` has a ``tox.ini``."""
        return (repo / 'tox.ini').exists()

    async def run(self, repo: pathlib.Path, target: str) -> base.RunResult:
        """Invoke ``tox -e <target>`` in ``repo`` and capture the result."""
        argv = [*self._executable, '-e', target]
        logger.info('tox %s in %s', target, repo)
        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=repo.resolve(),
                stdout=asyncio.subprocess.PIPE,
                # Same pipe for both streams so the captured transcript keeps
                # the order tox and its subprocesses actually wrote in.
                stderr=asyncio.subprocess.STDOUT,
                env=base.subprocess_env(repo),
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
            )

        duration = time.monotonic() - started
        # Before looking for tox's messages, since tox can colour its log prefix.
        output = base.strip_ansi(output)
        rc = proc.returncode
        if rc == 0:
            status = base.RunStatus.PASSED
        elif rc == _TOX_HANDLED_ERROR_RETURNCODE and _TOX_NO_ENV in output:
            status = base.RunStatus.NO_TARGET
        elif (
            rc == _TOX_HANDLED_ERROR_RETURNCODE and _TOX_HANDLED_ERROR in output
        ) or base.TOX_PROVISION_FAILED_RE.search(output):
            status = base.RunStatus.RUNNER_ERROR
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
        )
