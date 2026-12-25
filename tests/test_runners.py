from __future__ import annotations

import asyncio
import dataclasses
import itertools
import os
import pathlib
import signal
import typing

import pytest

from hyrum import _runners as runners

# ---- fake asyncio subprocess plumbing ----------------------------------------


@dataclasses.dataclass
class FakeProc:
    """Minimal stand-in for asyncio.subprocess.Process.

    ``stdout`` and ``stderr`` are what the process writes to each stream. A
    caller that asked for ``stderr=STDOUT`` gets them as one buffer with
    ``None`` for stderr, which is what asyncio does when both descriptors
    share a pipe; ``merged`` overrides the interleaving for callers that care
    about the order lines arrive in.
    """

    returncode: int = 0
    stdout: bytes = b''
    stderr: bytes = b''
    merged: bytes | None = None
    raise_timeout: bool = False
    # Never a real pid: the fake killpg below swallows every signal anyway.
    pid: int = dataclasses.field(default_factory=itertools.count(1_000_000).__next__)
    killed: bool = dataclasses.field(default=False, init=False)
    signals: list[int] = dataclasses.field(default_factory=list[int], init=False)
    merge_streams: bool = dataclasses.field(default=False, init=False)

    async def communicate(self):
        if self.raise_timeout and not self.killed:
            # Block until the test kills our group; then the drain returns.
            await asyncio.sleep(3600)
        if self.merge_streams:
            merged = self.stdout + self.stderr if self.merged is None else self.merged
            return merged, None
        return self.stdout, self.stderr

    async def wait(self) -> int:
        if self.raise_timeout and not self.killed:
            await asyncio.sleep(3600)
        return self.returncode


class FakeSpawner:
    """Hand FakeProc instances to consecutive create_subprocess_exec calls.

    A queued exception is raised instead of returned, which is how a missing
    or unexecutable runner binary shows up.

    Records each invocation as (argv, cwd) for assertion, and the full
    keyword arguments in ``kwargs`` so tests can check the stream wiring.
    """

    def __init__(self, procs: list[FakeProc | OSError]):
        self._procs = list(procs)
        self.calls: list[tuple[tuple[str, ...], str]] = []
        self.kwargs: list[dict[str, object]] = []
        self.spawned: dict[int, FakeProc] = {}

    async def __call__(self, *args: str, **kwargs: object) -> FakeProc:
        self.calls.append((tuple(args), str(kwargs.get('cwd'))))
        self.kwargs.append(dict(kwargs))
        if not self._procs:
            raise AssertionError('FakeSpawner exhausted')
        proc = self._procs.pop(0)
        if isinstance(proc, OSError):
            raise proc
        proc.merge_streams = kwargs.get('stderr') is asyncio.subprocess.STDOUT
        self.spawned[proc.pid] = proc
        return proc

    def killpg(self, pgid: int, sig: int) -> None:
        """Stand in for os.killpg: record the signal and mark the leader as exited.

        Any signal ends a fake process, an interrupt included, but nothing is
        actually sent.
        """
        if pgid in self.spawned:
            self.spawned[pgid].signals.append(sig)
            self.spawned[pgid].killed = True


class SpawnerFactory(typing.Protocol):
    def __call__(self, *new_procs: FakeProc | OSError) -> FakeSpawner: ...


@pytest.fixture
def spawner(monkeypatch: pytest.MonkeyPatch) -> SpawnerFactory:
    procs: list[FakeProc | OSError] = []
    fake = FakeSpawner(procs)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', fake)
    monkeypatch.setattr(os, 'killpg', fake.killpg)

    def _setup(*new_procs: FakeProc | OSError) -> FakeSpawner:
        fake._procs.extend(new_procs)
        return fake

    return _setup


def _missing(program: str) -> FileNotFoundError:
    return FileNotFoundError(2, 'No such file or directory', program)


# ---- ToxRunner ---------------------------------------------------------------


def test_tox_runner_detects_tox_ini(tmp_path: pathlib.Path):
    (tmp_path / 'tox.ini').write_text('[tox]\n')
    assert runners.ToxRunner.detect(tmp_path)


def test_tox_runner_does_not_detect_without_tox_ini(tmp_path: pathlib.Path):
    assert not runners.ToxRunner.detect(tmp_path)


async def test_tox_runner_pass(tmp_path: pathlib.Path, spawner: SpawnerFactory):
    spawner(FakeProc(returncode=0))
    result = await runners.ToxRunner(executable='tox').run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.PASSED
    assert result.passed
    assert result.returncode == 0
    assert result.runner == 'tox'
    assert result.target == 'unit'


async def test_tox_runner_fail(tmp_path: pathlib.Path, spawner: SpawnerFactory):
    spawner(FakeProc(returncode=1, stderr=b'AssertionError'))
    result = await runners.ToxRunner().run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.FAILED
    assert result.output == b'AssertionError'


async def test_tox_runner_merges_stderr_into_stdout(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # Both descriptors must point at the same pipe: the order tox and its
    # subprocesses wrote in is only available at capture time, and a log that
    # sections the two streams cannot recover it.
    transcript = (
        b'py: install_deps> uv sync\n'
        b'Resolved 42 packages\n'  # uv writes this to stderr
        b'== 1 failed, 2 passed in 0.10s ==\n'  # pytest, on stdout
        b'py: exit 1\n'
        b'ERROR: py: commands failed\n'  # tox's summary, on stderr
    )
    s = spawner(FakeProc(returncode=1, merged=transcript))
    result = await runners.ToxRunner().run(tmp_path, 'unit')
    assert s.kwargs[0]['stderr'] is asyncio.subprocess.STDOUT
    assert result.output == transcript


async def test_tox_runner_strips_ansi_from_captured_output(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # tox sets PY_COLORS=1 for its subprocesses (charms hard-code it too),
    # so pytest emits CSI sequences even when stdout is a pipe. Strip at the
    # runner so log files and the summary extractor see plain text.
    spawner(
        FakeProc(
            returncode=1,
            stdout=b'\x1b[31mFAILED\x1b[0m tests/test_x.py::test_y\n',
            stderr=b'\x1b[1mE\x1b[0m AssertionError\n',
        )
    )
    result = await runners.ToxRunner().run(tmp_path, 'unit')
    assert result.output == b'FAILED tests/test_x.py::test_y\nE AssertionError\n'


async def test_tox_runner_strips_ansi_with_intermediate_bytes(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # CSI sequences may include intermediate bytes (0x20-0x2F) between the
    # parameter and final bytes, e.g. `ESC[1 q` (set cursor style).
    spawner(FakeProc(returncode=0, stdout=b'before\x1b[1 qafter\n'))
    result = await runners.ToxRunner().run(tmp_path, 'unit')
    assert result.output == b'beforeafter\n'


# What tox writes when it's asked for an environment that tox.ini doesn't have.
_TOX_NO_ENV = b'ROOT: HandledError| provided environments not found in configuration file:\nunit\n'


@pytest.mark.parametrize(
    'output, status',
    [
        (_TOX_NO_ENV, runners.RunStatus.NO_TARGET),
        # tox colours its log prefix on a terminal, or with FORCE_COLOR set.
        (
            b'\x1b[1m\x1b[35mROOT:\x1b[0m\x1b[31m HandledError| provided environments not found '
            b'in configuration file:\nunit\x1b[0m\n',
            runners.RunStatus.NO_TARGET,
        ),
        (
            b"ROOT: HandledError| runner 'bogus' for environment 'unit' is not available "
            b'(plugin may not be installed)\n',
            runners.RunStatus.RUNNER_ERROR,
        ),
        # The charm's own command can exit with 254 too.
        (b'unit: exit 254 (0.02 seconds) /charm> pytest\n', runners.RunStatus.FAILED),
    ],
)
async def test_tox_runner_reads_the_output_when_rc_254(
    tmp_path: pathlib.Path, spawner: SpawnerFactory, output: bytes, status: runners.RunStatus
):
    spawner(FakeProc(returncode=254, stderr=output))
    result = await runners.ToxRunner().run(tmp_path, 'unit')
    assert result.status is status
    assert result.returncode == 254


@pytest.mark.parametrize(
    'output, status',
    [
        # tox couldn't install tox-uv, so the charm's environment never ran.
        (
            b'ROOT: install_deps> python -I -m pip install tox tox-uv\n'
            b'ERROR: No matching distribution found for tox\n'
            b'ROOT: exit 1 (0.83 seconds) /charm> python -I -m pip install tox tox-uv pid=1\n',
            runners.RunStatus.RUNNER_ERROR,
        ),
        # The same, with the colours that tox adds with FORCE_COLOR set.
        (
            b'\x1b[1m\x1b[35mROOT:\x1b[0m\x1b[31m exit 1 (0.83 seconds) /charm> '
            b'python -I -m pip install tox tox-uv pid=1\x1b[0m\n',
            runners.RunStatus.RUNNER_ERROR,
        ),
        # It installed tox-uv, and then the charm's tests failed.
        (
            b'ROOT: install_deps> python -I -m pip install tox tox-uv\n'
            b'ROOT: provision> .tox/.tox/bin/python -P -m tox -e unit\n'
            b'unit: commands[0]> pytest\n'
            b'unit: exit 1 (0.02 seconds) /charm> pytest pid=1\n',
            runners.RunStatus.FAILED,
        ),
        # The same with -v, where tox also logs that the install worked.
        (
            b'ROOT: exit 0 (1.95 seconds) /charm> python -I -m pip install tox tox-uv pid=1\n'
            b'unit: exit 1 (0.02 seconds) /charm> pytest pid=1\n',
            runners.RunStatus.FAILED,
        ),
        # The charm's own dependencies are what a patch changes, so not being able
        # to install them is a result.
        (
            b'unit: install_deps> python -I -m pip install ops\n'
            b'unit: exit 1 (0.82 seconds) /charm> python -I -m pip install ops pid=1\n',
            runners.RunStatus.FAILED,
        ),
    ],
)
async def test_tox_runner_failure_to_install_requires_is_a_runner_error(
    tmp_path: pathlib.Path, spawner: SpawnerFactory, output: bytes, status: runners.RunStatus
):
    spawner(FakeProc(returncode=1, stderr=output))
    result = await runners.ToxRunner().run(tmp_path, 'unit')
    assert result.status is status


async def test_tox_runner_timeout_kills_process(tmp_path: pathlib.Path, spawner: SpawnerFactory):
    proc = FakeProc(raise_timeout=True)
    spawner(proc)
    result = await runners.ToxRunner(timeout=0).run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.TIMEOUT
    assert proc.killed
    assert result.returncode is None


@pytest.mark.parametrize('runner', [runners.ToxRunner, runners.MakeRunner])
async def test_runner_starts_its_own_process_group(
    tmp_path: pathlib.Path, spawner: SpawnerFactory, runner: type[runners.ToxRunner]
):
    # Its own group is what lets a timeout reach the poetry or pytest that tox
    # or make started, rather than leaving them running under init.
    fake = spawner(FakeProc(returncode=0), FakeProc(returncode=0))
    await runner().run(tmp_path, 'unit')
    assert fake.kwargs
    assert all(kw.get('start_new_session') is True for kw in fake.kwargs)


async def test_tox_runner_cancelled_kills_process_group(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # Ctrl-C cancels the pool's tasks; the subprocesses are in their own
    # groups and don't see the SIGINT, so cancelling has to pass it on and
    # then kill whatever is left.
    proc = FakeProc(raise_timeout=True)
    spawner(proc)
    task = asyncio.create_task(runners.ToxRunner(timeout=3600).run(tmp_path, 'unit'))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.signals == [signal.SIGINT, signal.SIGKILL]


async def test_tox_runner_missing_executable_is_a_runner_error(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # A missing tox is a host problem, not a charm problem: it must not be
    # reported as `failed` (a test failure) or escape to the pool's catch-all
    # (which records it as a patcher problem).
    spawner(_missing('tox'))
    result = await runners.ToxRunner().run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.RUNNER_ERROR
    assert result.returncode is None
    assert b"could not run 'tox'" in result.output


async def test_tox_runner_passes_executable_through(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    s = spawner(FakeProc(returncode=0))
    await runners.ToxRunner(executable='uvx tox').run(tmp_path, 'lint')
    argv, _ = s.calls[0]
    assert argv[:4] == ('uvx', 'tox', '-e', 'lint')


def _tox_overrides(spawner_call_kwargs: dict[str, object]) -> list[str]:
    env = spawner_call_kwargs['env']
    assert isinstance(env, dict)
    return env['TOX_OVERRIDE'].split(';')


async def test_tox_runner_tells_tox_not_to_write_a_venv_redirect(
    tmp_path: pathlib.Path, spawner: SpawnerFactory, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv('TOX_OVERRIDE', raising=False)
    fake = spawner(FakeProc(returncode=0))
    await runners.ToxRunner().run(tmp_path, 'unit')
    assert _tox_overrides(fake.kwargs[0]) == ['tox.venv_redirect=false']
    assert fake.kwargs[0]['env']['PATH'] == os.environ['PATH']


async def test_tox_runner_keeps_existing_tox_overrides(
    tmp_path: pathlib.Path, spawner: SpawnerFactory, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv('TOX_OVERRIDE', 'testenv:unit.pass_env+=FOO;')
    fake = spawner(FakeProc(returncode=0))
    await runners.ToxRunner().run(tmp_path, 'unit')
    assert _tox_overrides(fake.kwargs[0]) == [
        'testenv:unit.pass_env+=FOO',
        'tox.venv_redirect=false',
    ]


@pytest.mark.parametrize(
    'tox_ini',
    [
        '[testenv]\nrunner = uv-venv-runner\n',
        '[testenv:unit]\nrunner=uv-venv-lock-runner\n',
        '[testenv]\nrunner =\n    uv-venv-runner\n',
    ],
)
async def test_tox_runner_adds_tox_uv_for_a_uv_runner(
    tmp_path: pathlib.Path,
    spawner: SpawnerFactory,
    monkeypatch: pytest.MonkeyPatch,
    tox_ini: str,
):
    monkeypatch.delenv('TOX_OVERRIDE', raising=False)
    (tmp_path / 'tox.ini').write_text(tox_ini)
    fake = spawner(FakeProc(returncode=0))
    await runners.ToxRunner().run(tmp_path, 'unit')
    assert _tox_overrides(fake.kwargs[0]) == [
        'tox.venv_redirect=false',
        'tox.requires+=tox-uv',
    ]


@pytest.mark.parametrize(
    'tox_ini',
    [
        '[testenv]\ninstall_command = pip install {opts} {packages}\n',
        '[testenv]\n# runner = uv-venv-runner\n',
        '[testenv]\nrunner = virtualenv\n',
        # Not UTF-8, so it can't be decoded strictly.
        b'[testenv]\ndescription = \xe9\n',
    ],
)
async def test_tox_runner_leaves_other_charms_without_tox_uv(
    tmp_path: pathlib.Path,
    spawner: SpawnerFactory,
    monkeypatch: pytest.MonkeyPatch,
    tox_ini: str | bytes,
):
    monkeypatch.delenv('TOX_OVERRIDE', raising=False)
    (tmp_path / 'tox.ini').write_bytes(tox_ini if isinstance(tox_ini, bytes) else tox_ini.encode())
    fake = spawner(FakeProc(returncode=0))
    await runners.ToxRunner().run(tmp_path, 'unit')
    assert _tox_overrides(fake.kwargs[0]) == ['tox.venv_redirect=false']


# ---- MakeRunner --------------------------------------------------------------


def test_make_runner_detects_makefile(tmp_path: pathlib.Path):
    (tmp_path / 'Makefile').write_text('unit:\n\ttrue\n')
    assert runners.MakeRunner.detect(tmp_path)


def test_make_runner_also_detects_lowercase_makefile(tmp_path: pathlib.Path):
    (tmp_path / 'makefile').write_text('unit:\n\ttrue\n')
    assert runners.MakeRunner.detect(tmp_path)


async def test_make_runner_pass(tmp_path: pathlib.Path, spawner: SpawnerFactory):
    # Probe says target exists (rc 0 or 1 from -nq), then the real run passes.
    spawner(FakeProc(returncode=0), FakeProc(returncode=0))
    result = await runners.MakeRunner().run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.PASSED


async def test_make_runner_tells_a_nested_tox_not_to_write_a_venv_redirect(
    tmp_path: pathlib.Path, spawner: SpawnerFactory, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv('TOX_OVERRIDE', raising=False)
    fake = spawner(FakeProc(returncode=0), FakeProc(returncode=0))
    await runners.MakeRunner().run(tmp_path, 'unit')
    assert _tox_overrides(fake.kwargs[1]) == ['tox.venv_redirect=false']


async def test_make_runner_adds_tox_uv_for_a_nested_tox(
    tmp_path: pathlib.Path, spawner: SpawnerFactory, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv('TOX_OVERRIDE', raising=False)
    (tmp_path / 'tox.ini').write_text('[testenv]\nrunner = uv-venv-runner\n')
    fake = spawner(FakeProc(returncode=0), FakeProc(returncode=0))
    await runners.MakeRunner().run(tmp_path, 'unit')
    for kwargs in fake.kwargs[:2]:
        assert 'tox.requires+=tox-uv' in _tox_overrides(kwargs)


async def test_make_runner_no_target_via_probe(tmp_path: pathlib.Path, spawner: SpawnerFactory):
    spawner(FakeProc(returncode=2, stderr=b"make: *** No rule to make target 'unit'.  Stop.\n"))
    result = await runners.MakeRunner().run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.NO_TARGET
    # The probe was enough; no real run launched.
    # (Only one fake was queued; if a second had been requested we'd assert.)


async def test_make_runner_failure(tmp_path: pathlib.Path, spawner: SpawnerFactory):
    spawner(
        FakeProc(returncode=1),  # probe: rule needs work but exists
        FakeProc(returncode=1, stderr=b'FAILED tests'),  # real run: test failure
    )
    result = await runners.MakeRunner().run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.FAILED


async def test_make_runner_nested_tox_failure_to_install_requires_is_a_runner_error(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    output = (
        b'ROOT: exit 1 (0.83 seconds) /charm> python -I -m pip install tox tox-uv pid=1\n'
        b'make: *** [Makefile:2: unit] Error 1\n'
    )
    spawner(FakeProc(returncode=1), FakeProc(returncode=2, stderr=output))
    result = await runners.MakeRunner().run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.RUNNER_ERROR
    assert result.returncode == 2


async def test_make_runner_no_target_from_real_run_output(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # Edge case: probe couldn't confirm (e.g. weird Makefile), but the real
    # run's own message is canonical. It arrives on the merged buffer, since
    # the real invocation points stderr at the stdout pipe.
    spawner(
        FakeProc(returncode=1),  # probe (no marker)
        FakeProc(returncode=2, stderr=b"make: *** No rule to make target 'mystery'.  Stop.\n"),
    )
    result = await runners.MakeRunner().run(tmp_path, 'mystery')
    assert result.status is runners.RunStatus.NO_TARGET


async def test_make_runner_marker_in_recipe_output_is_still_a_failure(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # The real invocation merges stderr into stdout, so a recipe that prints
    # the words itself reaches the missing-target check. Without make's own
    # `make:` prefix it is a failing test, not an absent target, and reporting
    # it as absent would drop a broken charm out of the tally entirely.
    spawner(
        FakeProc(returncode=1),  # probe: target exists
        FakeProc(
            returncode=2,
            stdout=b"FAILED tests/test_make.py::test_missing - 'No rule to make target'\n",
        ),
    )
    result = await runners.MakeRunner().run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.FAILED


async def test_make_runner_nested_missing_target_is_a_failure(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # A sub-make reporting a missing target says nothing about the target we
    # asked for, which does exist and did run.
    spawner(
        FakeProc(returncode=1),  # probe: target exists
        FakeProc(
            returncode=2,
            stdout=b"make[1]: *** No rule to make target 'inner'.  Stop.\n",
        ),
    )
    result = await runners.MakeRunner().run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.FAILED


async def test_make_runner_probe_keeps_streams_apart_but_run_merges(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # The `-nq` probe reads stderr as a signal, so it keeps its own pipe; the
    # real invocation is captured for a human, so it merges.
    s = spawner(FakeProc(returncode=1), FakeProc(returncode=0))
    await runners.MakeRunner().run(tmp_path, 'unit')
    assert s.kwargs[0]['stderr'] is asyncio.subprocess.PIPE
    assert s.kwargs[1]['stderr'] is asyncio.subprocess.STDOUT


async def test_make_runner_missing_executable_is_a_runner_error(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # The `-nq` probe swallows the launch failure so the real invocation can
    # report it with its own status; both calls raise here.
    spawner(_missing('make'), _missing('make'))
    result = await runners.MakeRunner().run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.RUNNER_ERROR
    assert b"could not run 'make'" in result.output


async def test_make_runner_timeout(tmp_path: pathlib.Path, spawner: SpawnerFactory):
    proc = FakeProc(raise_timeout=True)
    spawner(FakeProc(returncode=0), proc)
    result = await runners.MakeRunner(timeout=0).run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.TIMEOUT
    assert proc.killed


# ---- by_name + auto ----------------------------------------------------------


def test_by_name_known():
    assert runners.by_name('tox') is runners.ToxRunner
    assert runners.by_name('make') is runners.MakeRunner


def test_by_name_unknown_raises():
    with pytest.raises(ValueError):
        runners.by_name('ninja')


async def test_auto_picks_tox_when_only_tox_present(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    (tmp_path / 'tox.ini').write_text('[tox]\n')
    spawner(FakeProc(returncode=0))
    result = await runners.auto().run(tmp_path, 'unit')
    assert result.runner == 'tox'
    assert result.status is runners.RunStatus.PASSED


async def test_auto_picks_make_when_only_makefile_present(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    (tmp_path / 'Makefile').write_text('unit:\n\ttrue\n')
    spawner(FakeProc(returncode=0), FakeProc(returncode=0))
    result = await runners.auto().run(tmp_path, 'unit')
    assert result.runner == 'make'
    assert result.status is runners.RunStatus.PASSED


async def test_auto_falls_back_to_make_when_tox_lacks_target(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    (tmp_path / 'tox.ini').write_text('[tox]\n')
    (tmp_path / 'Makefile').write_text('unit:\n\ttrue\n')
    # tox -e unit returns 254 (no env); make probe + real both succeed.
    spawner(
        FakeProc(returncode=254, stderr=_TOX_NO_ENV),  # tox attempt
        FakeProc(returncode=0),  # make probe
        FakeProc(returncode=0),  # make real
    )
    result = await runners.auto().run(tmp_path, 'unit')
    assert result.runner == 'make'
    assert result.status is runners.RunStatus.PASSED


async def test_auto_reports_no_target_when_no_runner_can_run(tmp_path: pathlib.Path):
    # No tox.ini, no Makefile.
    result = await runners.auto().run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.NO_TARGET
    assert result.runner == 'auto'


async def test_auto_falls_back_to_make_when_tox_cannot_launch(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    (tmp_path / 'tox.ini').write_text('[tox]\n')
    (tmp_path / 'Makefile').write_text('unit:\n\ttrue\n')
    spawner(
        _missing('tox'),  # tox attempt: not installed
        FakeProc(returncode=0),  # make probe
        FakeProc(returncode=0),  # make real
    )
    result = await runners.auto().run(tmp_path, 'unit')
    assert result.runner == 'make'
    assert result.status is runners.RunStatus.PASSED


async def test_auto_keeps_toxs_failure_to_install_requires_when_make_calls_tox(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    (tmp_path / 'tox.ini').write_text('[tox]\n')
    (tmp_path / 'Makefile').write_text('unit:\n\ttox -e unit\n')
    output = b'ROOT: exit 1 (0.83 seconds) /charm> python -I -m pip install tox tox-uv pid=1\n'
    spawner(
        FakeProc(returncode=1, stderr=output),
        FakeProc(returncode=1),  # The ``make -nq`` probe: the target exists.
        FakeProc(returncode=2, stderr=output + b'make: *** [Makefile:2: unit] Error 1\n'),
    )
    result = await runners.auto().run(tmp_path, 'unit')
    assert result.runner == 'tox'
    assert result.status is runners.RunStatus.RUNNER_ERROR


async def test_auto_prefers_launch_failure_over_no_target(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # "tox is not installed" is more actionable than make's "no such target".
    (tmp_path / 'tox.ini').write_text('[tox]\n')
    (tmp_path / 'Makefile').write_text('lint:\n\ttrue\n')
    spawner(
        _missing('tox'),
        FakeProc(returncode=2, stderr=b"make: *** No rule to make target 'unit'.  Stop.\n"),
    )
    result = await runners.auto().run(tmp_path, 'unit')
    assert result.status is runners.RunStatus.RUNNER_ERROR
    assert b"could not run 'tox'" in result.output


async def test_auto_prefer_order_respected(tmp_path: pathlib.Path, spawner: SpawnerFactory):
    (tmp_path / 'tox.ini').write_text('[tox]\n')
    (tmp_path / 'Makefile').write_text('unit:\n\ttrue\n')
    # When user asks make-first, even with tox.ini present we should hit make.
    spawner(FakeProc(returncode=0), FakeProc(returncode=0))
    result = await runners.auto(prefer=('make', 'tox')).run(tmp_path, 'unit')
    assert result.runner == 'make'


async def test_auto_prefers_tox_when_a_charm_has_both(
    tmp_path: pathlib.Path, spawner: SpawnerFactory
):
    # The common real layout: a Makefile that mostly delegates, and a tox.ini
    # that holds the actual environments.
    (tmp_path / 'tox.ini').write_text('[testenv:unit]\n')
    (tmp_path / 'Makefile').write_text('unit:\n\ttrue\n')
    spawner(FakeProc(returncode=0))
    result = await runners.auto().run(tmp_path, 'unit')
    assert result.runner == 'tox'
    assert result.status is runners.RunStatus.PASSED
