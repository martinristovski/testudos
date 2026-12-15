"""Timeouts must end a run, and take the whole process tree with them.

`uv run` forks the interpreter that actually runs the tests, so a real run is
`testudos -> uv -> python`. Killing only the direct child left the test process
alive and holding the inherited pipes, which made the async executor's wait
never return: the timeout hung the run instead of ending it (#67), and every
path orphaned the runaway suite (#68).

Nothing here needs `uv` or the network. A stub `uv` on PATH forks a grandchild
that outlives it, which is the shape that matters -- the grandchild keeps
appending to a marker file, so "did the tree actually die?" is answered by
whether that file stops growing rather than by inspecting process state, which
varies with how the sandbox reaps orphans.

Two stub shapes matter. In one `uv` waits on the interpreter, as the real
`uv run` does, and the timeout fires while it is still running. In the other it
exits leaving a process behind that holds the pipes: what a suite looks like
when a test starts a server and never stops it. uv's exit ends that run -- it
is not a timeout -- and what was left is stopped. Only the second catches a
group id derived with os.getpgid(): once the leader is reaped its pid no longer
resolves to a group, so what it left would never be signalled.
"""

import asyncio
import contextlib
import errno
import gc
import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from testudos.executor import (
    Ending,
    TestResult,
    run_single_test,
    run_single_test_async,
    run_tests_parallel_async,
    run_tests_sequential,
    run_tests_sequential_async,
)
from testudos.plan import RunPlan
from testudos.process import LEFTOVER_GRACE
from testudos.tools import interrupt_on_termination_signals

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="process-group termination is POSIX-only"
)

# Long enough that the grandchild is unambiguously still running when the
# timeout fires, short enough that the suite stays quick.
TIMEOUT = 1.0
STUB_LIFETIME = 600

StubFactory = Callable[[str], Path]


@pytest.fixture
def stub_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[StubFactory]:
    """Put a stub `uv` on PATH, and make sure nothing it forked outlives the test.

    The teardown matters as much as the fixture: these stubs deliberately fork
    processes built to survive their parent, so a failing assertion -- exactly
    what a regression here produces -- would otherwise leak a spinning process
    into the developer's machine or the CI runner.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()

    def make(body: str) -> Path:
        """Write the stub and return the marker its grandchild appends to."""
        marker = tmp_path / "grandchild.log"
        stub = bindir / "uv"
        stub.write_text(body.format(marker=marker, lifetime=STUB_LIFETIME))
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        return marker

    yield make

    _kill_survivors(tmp_path)


def _kill_survivors(tmp_path: Path) -> None:
    """Kill anything still referencing this test's tmp_path.

    The stubs fork processes designed to outlive their parent, so a failed
    assertion would otherwise leak one that spins forever.
    """
    proc_fs = Path("/proc")
    if not proc_fs.is_dir():  # pragma: no cover - Linux-only best effort
        return
    for entry in proc_fs.iterdir():
        if not entry.name.isdigit():
            continue
        with contextlib.suppress(OSError):
            if str(tmp_path) in (entry / "cmdline").read_bytes().decode(errors="replace"):
                os.kill(int(entry.name), signal.SIGKILL)


# `uv` waits on the interpreter it forked: the leader is still alive when the
# timeout fires.
UV_WAITS = (
    "#!/bin/sh\n"
    "# Stand in for `uv run`: the work happens in a forked grandchild that\n"
    "# inherits our stdout/stderr, exactly as the real interpreter does.\n"
    '( while true; do echo tick >> "{marker}"; sleep 0.05; done ) &\n'
    "sleep {lifetime}\n"
)

# `uv` exits, leaving a process that holds the pipes: a suite whose test
# started something and never stopped it. The leader is reaped before anything
# is signalled, so its pid no longer resolves to a group.
UV_EXITS = '#!/bin/sh\n( while true; do echo tick >> "{marker}"; sleep 0.05; done ) &\nexit 0\n'


def plan_for(
    tmp_path: Path,
    *,
    timeout: float | None = TIMEOUT,
    versions: list[str] | None = None,
    parallel: bool = False,
) -> RunPlan:
    # Built in one go: RunPlan.__post_init__ renders the argv per version, so
    # assigning .versions afterwards leaves those commands stale.
    return RunPlan(
        versions=versions or ["3.12"],
        working_dir=tmp_path,
        timeout=timeout,
        parallel=parallel,
    )


def assert_tree_is_dead(marker: Path) -> None:
    """The grandchild has stopped running, so the marker stops growing."""
    # A process killed microseconds ago may still have a write in flight.
    time.sleep(0.3)
    before = marker.stat().st_size if marker.exists() else 0
    time.sleep(0.5)
    after = marker.stat().st_size if marker.exists() else 0
    assert after == before, (
        "the process tree outlived the run: the grandchild is still writing "
        f"({before} -> {after} bytes)"
    )


def assert_timed_out(result: TestResult) -> None:
    assert result.success is False
    assert "timed out" in (result.error or "")


class TestTimeoutEndsTheRun:
    """A timeout returns promptly and leaves nothing behind."""

    @pytest.mark.parametrize("capture", [True, False], ids=["captured", "streamed"])
    def test_sequential_timeout_kills_the_tree(
        self, tmp_path: Path, stub_uv: StubFactory, capture: bool
    ):
        marker = stub_uv(UV_WAITS)

        started = time.monotonic()
        result = run_single_test(plan_for(tmp_path), "3.12", capture_output=capture)
        elapsed = time.monotonic() - started

        assert_timed_out(result)
        assert elapsed < STUB_LIFETIME / 10, f"took {elapsed:.1f}s; the timeout did not end it"
        assert_tree_is_dead(marker)

    async def test_async_timeout_kills_the_tree(self, tmp_path: Path, stub_uv: StubFactory):
        marker = stub_uv(UV_WAITS)

        # Bounded so a regression fails the test instead of hanging the suite --
        # an unbounded wait here is the bug under test.
        started = time.monotonic()
        result = await asyncio.wait_for(
            run_single_test_async(plan_for(tmp_path), "3.12"), timeout=30
        )
        elapsed = time.monotonic() - started

        assert_timed_out(result)
        assert elapsed < STUB_LIFETIME / 10, f"took {elapsed:.1f}s; the timeout did not end it"
        assert_tree_is_dead(marker)

    async def test_parallel_timeout_kills_the_tree(self, tmp_path: Path, stub_uv: StubFactory):
        """The path most runs take: --parallel goes through the async executor."""
        marker = stub_uv(UV_WAITS)

        plan = plan_for(tmp_path, versions=["3.11", "3.12"], parallel=True)
        results = await asyncio.wait_for(run_tests_parallel_async(plan), timeout=30)

        assert set(results) == {"3.11", "3.12"}
        for result in results.values():
            assert_timed_out(result)
        assert_tree_is_dead(marker)


class TestMultiVersionOrchestratorsTimeOut:
    """The orchestrators, not just the single-version calls beneath them.

    ``run_tests_sequential_async()`` is the path a workspace takes when
    several ``TestRunner``s run at once, and it is the one where a blocking
    wait would serialise them; ``run_tests_sequential()`` is the plain
    multi-version path. Both were the last executor entry points with no
    timeout test of their own.
    """

    def test_sequential_records_a_timeout_per_version(self, tmp_path: Path, stub_uv: StubFactory):
        marker = stub_uv(UV_WAITS)
        plan = plan_for(tmp_path, versions=["3.11", "3.12"])
        plan.fail_fast = False

        started = time.monotonic()
        results = run_tests_sequential(plan, capture_output=True)
        elapsed = time.monotonic() - started

        assert set(results) == {"3.11", "3.12"}
        for result in results.values():
            assert_timed_out(result)
        assert elapsed < STUB_LIFETIME / 10, f"took {elapsed:.1f}s; the timeout did not end it"
        assert_tree_is_dead(marker)

    def test_fail_fast_skips_the_rest_after_a_timeout(self, tmp_path: Path, stub_uv: StubFactory):
        """A timeout is a failure, so fail-fast stops -- and says it skipped."""
        marker = stub_uv(UV_WAITS)
        plan = plan_for(tmp_path, versions=["3.11", "3.12"])
        plan.fail_fast = True

        results = run_tests_sequential(plan, capture_output=True)

        assert_timed_out(results["3.11"])
        assert results["3.12"].skipped is True
        assert_tree_is_dead(marker)

    async def test_sequential_async_records_a_timeout_per_version(
        self, tmp_path: Path, stub_uv: StubFactory
    ):
        marker = stub_uv(UV_WAITS)
        plan = plan_for(tmp_path, versions=["3.11", "3.12"])
        plan.fail_fast = False

        results = await asyncio.wait_for(run_tests_sequential_async(plan), timeout=60)

        assert set(results) == {"3.11", "3.12"}
        for result in results.values():
            assert_timed_out(result)
        assert_tree_is_dead(marker)

    async def test_a_timeout_does_not_block_a_concurrent_runner(
        self, tmp_path: Path, stub_uv: StubFactory
    ):
        """The reason this path is async: a blocking wait would serialise it.

        Two sequential runs are started together; if the timing-out one held
        the event loop, the quick one could not finish first.
        """
        marker = stub_uv(UV_WAITS)
        slow = plan_for(tmp_path, versions=["3.12"])

        finished: list[str] = []

        async def quick() -> None:
            await asyncio.sleep(0)
            finished.append("quick")

        async def timing_out() -> None:
            await run_tests_sequential_async(slow)
            finished.append("slow")

        await asyncio.wait_for(asyncio.gather(timing_out(), quick()), timeout=60)

        assert finished == ["quick", "slow"]
        assert_tree_is_dead(marker)


class TestWhatTheSuiteLeftBehind:
    """uv's exit ends a run; what it left running is stopped, not waited for.

    A process the suite started and never stopped holds the output pipes after
    uv and the tests have exited. Waiting for the pipes to close turned a
    passing run into a timeout, after the full timeout -- and only when output
    was captured, so the same suite passed sequentially and failed with
    --parallel.
    """

    # Long enough that waiting for it would be unmistakable.
    LONG_TIMEOUT = 60.0
    # The leftover grace, the SIGTERM wait and slack: well under the timeout.
    PROMPTLY = 15.0

    def _check(self, result: TestResult, marker: Path, elapsed: float) -> None:
        assert result.success is True, result.error
        assert result.return_code == 0
        assert result.stray_processes is True
        assert elapsed < self.PROMPTLY, f"waited {elapsed:.1f}s for the leftover process"
        # The suite's time, not the cleanup's: uv exited at once.
        assert result.duration is not None and result.duration < LEFTOVER_GRACE
        assert_tree_is_dead(marker)

    @pytest.mark.parametrize("capture", [True, False], ids=["captured", "streamed"])
    def test_sequential(self, tmp_path: Path, stub_uv: StubFactory, capture: bool):
        marker = stub_uv(UV_EXITS)

        start = time.monotonic()
        result = run_single_test(
            plan_for(tmp_path, timeout=self.LONG_TIMEOUT), "3.12", capture_output=capture
        )

        self._check(result, marker, time.monotonic() - start)

    async def test_async(self, tmp_path: Path, stub_uv: StubFactory):
        marker = stub_uv(UV_EXITS)

        start = time.monotonic()
        result = await asyncio.wait_for(
            run_single_test_async(plan_for(tmp_path, timeout=self.LONG_TIMEOUT), "3.12"),
            timeout=30,
        )

        self._check(result, marker, time.monotonic() - start)

    async def test_parallel(self, tmp_path: Path, stub_uv: StubFactory):
        marker = stub_uv(UV_EXITS)

        start = time.monotonic()
        plan = plan_for(
            tmp_path, timeout=self.LONG_TIMEOUT, versions=["3.11", "3.12"], parallel=True
        )
        results = await asyncio.wait_for(run_tests_parallel_async(plan), timeout=30)

        for result in results.values():
            self._check(result, marker, time.monotonic() - start)

    @pytest.mark.parametrize("path", ["sync", "async"])
    def test_the_deadline_bounds_the_cleanup(self, tmp_path: Path, stub_uv: StubFactory, path: str):
        """Cleanup comes after the timeout stops counting; the deadline still holds."""
        marker = stub_uv(UV_EXITS)
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, timeout=self.LONG_TIMEOUT)
        plan.deadline_at = time.monotonic() + 0.5

        start = time.monotonic()
        if path == "sync":
            result = run_single_test(plan, "3.12", capture_output=True)
        else:
            result = asyncio.run(asyncio.wait_for(run_single_test_async(plan, "3.12"), 30))
        elapsed = time.monotonic() - start

        assert result.success is True and result.stray_processes is True
        assert elapsed < LEFTOVER_GRACE, f"cleanup ran {elapsed:.1f}s past the deadline"
        assert_tree_is_dead(marker)

    def test_the_exit_code_is_uvs(self, tmp_path: Path, stub_uv: StubFactory):
        stub_uv("#!/bin/sh\n( sleep {lifetime} ) &\nexit 3\n")

        result = run_single_test(
            plan_for(tmp_path, timeout=self.LONG_TIMEOUT), "3.12", capture_output=True
        )

        assert result.success is False
        assert result.return_code == 3
        assert result.stray_processes is True
        assert "timed out" not in (result.error or "")

    def test_a_clean_run_reports_nothing_left(self, tmp_path: Path, stub_uv: StubFactory):
        stub_uv("#!/bin/sh\necho ran\nexit 0\n")

        result = run_single_test(plan_for(tmp_path), "3.12", capture_output=True)

        assert result.success is True
        assert result.stray_processes is False

    async def test_a_holder_outside_the_group_is_given_up_on(
        self, tmp_path: Path, stub_uv: StubFactory
    ):
        """setsid puts it beyond the group's reach; the run still ends, output kept."""
        stub_uv(
            "#!/bin/sh\n"
            "echo 'collected 3 items'\n"
            "setsid sh -c 'while true; do echo tick >> \"{marker}\"; sleep 0.05; done' &\n"
            "exit 0\n"
        )

        result = await asyncio.wait_for(
            run_single_test_async(plan_for(tmp_path, timeout=self.LONG_TIMEOUT), "3.12"),
            timeout=30,
        )

        assert result.success is True
        assert result.stray_processes is True
        assert "collected 3 items" in (result.output or "")

    def test_the_json_and_a_warning_name_it(self, tmp_path: Path):
        from testudos.multi_cli import _warn_about_stray_processes
        from testudos.output import build_run_result_json
        from testudos.workspace import PackageResult, PackageSpec, WorkspaceResult

        result = TestResult(
            version="3.12", ending=Ending.PASSED, return_code=0, stray_processes=True
        )
        clean = TestResult(version="3.13", ending=Ending.PASSED, return_code=0)
        workspace = WorkspaceResult(
            package_results={
                "pkg": PackageResult(
                    package=PackageSpec(path=tmp_path, name="pkg"),
                    results={"3.12": result, "3.13": clean},
                )
            }
        )

        payload = build_run_result_json({"3.12": result, "3.13": clean})
        with patch("testudos.multi_cli.print_warning") as warn:
            _warn_about_stray_processes(workspace, single=True)

        assert payload["results"]["3.12"]["stray_processes"] is True  # type: ignore[index]
        assert "stray_processes" not in payload["results"]["3.13"]  # type: ignore[operator]
        assert warn.call_count == 1
        assert "Python 3.12 left processes running" in warn.call_args.args[0]


class TestTheCleanupIsCareful:
    async def test_a_run_that_exited_is_not_a_timeout(self):
        """Output closed and uv exited, but the clock is past the timeout by the
        time anyone looks: still a finished run."""
        from testudos.process import CappedBuffer, _communicate_into

        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_data(b"1 passed\n")
        stdout.feed_eof()
        stderr.feed_eof()
        proc = MagicMock(stdout=stdout, stderr=stderr, returncode=0)
        out = CappedBuffer()

        stray, _ = await _communicate_into(proc, out, CappedBuffer(), timeout=0)

        assert stray is False
        assert out.text() == "1 passed\n"
        proc.wait.assert_not_called()

    async def test_a_group_seen_empty_is_not_killed(self):
        """Once its last member is gone the id may belong to someone else."""
        from testudos import process

        alive = iter([True, False, False])
        with (
            patch.object(process, "group_alive", side_effect=lambda _pgid: next(alive)),
            patch.object(process, "signal_group") as signalled,
        ):
            assert await process._stop_leftovers_async(4242) is True

        assert [c.args[1] for c in signalled.call_args_list] == [signal.SIGTERM]


class TestTimeoutKeepsWhatWasPrinted:
    """Where the suite got to before it hung is usually the only clue."""

    PRINTS_THEN_HANGS = (
        "#!/bin/sh\necho 'collected 3 items'\necho 'a warning' >&2\nsleep {lifetime}\n"
    )

    def test_sequential_reports_output_produced_before_the_kill(
        self, tmp_path: Path, stub_uv: StubFactory
    ):
        stub_uv(self.PRINTS_THEN_HANGS)

        result = run_single_test(plan_for(tmp_path), "3.12", capture_output=True)

        assert_timed_out(result)
        assert "collected 3 items" in (result.output or "")
        assert "a warning" in (result.error or "")

    async def test_async_reports_output_produced_before_the_kill(
        self, tmp_path: Path, stub_uv: StubFactory
    ):
        """The path most runs take: --parallel and every workspace run.

        Cancelling ``communicate()`` used to discard what it had already read,
        so this -- the common case -- was the one with no diagnostic at all.
        """
        stub_uv(self.PRINTS_THEN_HANGS)

        result = await asyncio.wait_for(
            run_single_test_async(plan_for(tmp_path), "3.12"), timeout=30
        )

        assert_timed_out(result)
        assert "collected 3 items" in (result.output or "")
        assert "a warning" in (result.error or "")

    # A suite that leaves a process outside the group -- a double-forking
    # daemon, a fixture using start_new_session -- keeps the inherited write
    # ends open, so the drain after the kill times out in turn. The bytes read
    # before it gave up were dropped on the floor.
    PRINTS_THEN_LEAVES_A_PIPE_HOLDER = (
        "#!/bin/sh\n"
        "echo 'collected 3 items'\n"
        "echo 'a warning' >&2\n"
        "setsid sh -c 'while true; do echo tick >> \"{marker}\"; sleep 0.05; done' &\n"
        "sleep {lifetime}\n"
    )

    def test_sequential_keeps_output_when_the_drain_times_out_too(
        self, tmp_path: Path, stub_uv: StubFactory
    ):
        """The pipes outlive the kill, so the drain after it times out too."""
        stub_uv(self.PRINTS_THEN_LEAVES_A_PIPE_HOLDER)

        result = run_single_test(plan_for(tmp_path), "3.12", capture_output=True)

        assert_timed_out(result)
        assert "collected 3 items" in (result.output or "")
        assert "a warning" in (result.error or "")

    async def test_parallel_reports_output_produced_before_the_kill(
        self, tmp_path: Path, stub_uv: StubFactory
    ):
        stub_uv(self.PRINTS_THEN_HANGS)

        plan = plan_for(tmp_path, versions=["3.11", "3.12"], parallel=True)
        results = await asyncio.wait_for(run_tests_parallel_async(plan), timeout=30)

        assert set(results) == {"3.11", "3.12"}
        for result in results.values():
            assert_timed_out(result)
            assert "collected 3 items" in (result.output or "")


class TestTimeoutDuration:
    """A timed-out result must not claim it ran longer than its own timeout."""

    IGNORES_SIGTERM = "#!/bin/sh\ntrap '' TERM\necho started\nsleep {lifetime}\n"

    def test_duration_excludes_the_time_spent_killing(self, tmp_path: Path, stub_uv: StubFactory):
        stub_uv(self.IGNORES_SIGTERM)

        result = run_single_test(plan_for(tmp_path), "3.12", capture_output=True)

        assert_timed_out(result)
        # The stub ignores SIGTERM, so termination burns the whole grace
        # period; the reported duration is the run, not the cleanup.
        assert result.duration is not None
        assert result.duration < TIMEOUT * 3, (
            f"duration {result.duration:.1f}s includes the termination grace period"
        )


class TestCancellationKillsTheTree:
    """Ctrl-C must not leave the suite running."""

    @pytest.mark.parametrize("capture", [True, False], ids=["captured", "streamed"])
    async def test_cancelling_the_run_kills_the_tree(
        self, tmp_path: Path, stub_uv: StubFactory, capture: bool
    ):
        marker = stub_uv(UV_WAITS)

        # No timeout: cancellation, not expiry, is what stops this one.
        task = asyncio.create_task(
            run_single_test_async(plan_for(tmp_path, timeout=None), "3.12", capture_output=capture)
        )

        # Let the stub get far enough to fork its grandchild -- bounded, since
        # an unbounded wait is exactly the failure mode this module is about.
        deadline = time.monotonic() + 30
        while not marker.exists():
            assert time.monotonic() < deadline, "the stub never ran; is it on PATH?"
            await asyncio.sleep(0.05)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=30)

        assert_tree_is_dead(marker)

    @staticmethod
    async def _cancel_once_running(task: asyncio.Task[TestResult], marker: Path) -> float:
        """Cancel ``task`` once the stub has started; how long it took to stop."""
        deadline = time.monotonic() + 30
        while not marker.exists():
            assert time.monotonic() < deadline, "the stub never ran; is it on PATH?"
            await asyncio.sleep(0.05)
        start = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=30)
        return time.monotonic() - start

    async def test_a_pipe_holder_outside_the_group_does_not_hold_up_the_stop(
        self, tmp_path: Path, stub_uv: StubFactory
    ):
        """uv and its group exit on the interrupt; something outside the group
        still holds the pipes. ``proc.wait()``, which on some Python versions
        waits for the pipes too, would spend the whole grace period on it."""
        from testudos.tools import TERMINATE_GRACE_PERIOD

        marker = stub_uv(
            "#!/bin/sh\n"
            "setsid sh -c 'while true; do echo tick >> \"{marker}\"; sleep 0.05; done' &\n"
            "sleep {lifetime}\n"
        )
        task = asyncio.create_task(run_single_test_async(plan_for(tmp_path, timeout=None), "3.12"))

        assert await self._cancel_once_running(task, marker) < TERMINATE_GRACE_PERIOD / 2

    async def test_the_suite_gets_its_grace_period_to_tear_down(
        self, tmp_path: Path, stub_uv: StubFactory
    ):
        """uv exits on the interrupt while a worker it started is still
        tearing down. The worker finishes, rather than being killed with uv."""
        from testudos.tools import TERMINATE_GRACE_PERIOD

        worker = tmp_path / "worker.py"
        worker.write_text(
            "import pathlib, signal, sys, time\n"
            "marker = pathlib.Path(sys.argv[1])\n"
            "def stop(*_):\n"
            "    time.sleep(1)\n"
            "    marker.with_suffix('.teardown').write_text('done')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGINT, stop)\n"
            "while True:\n"
            "    with marker.open('a') as f:\n"
            "        f.write('tick')\n"
            "    time.sleep(0.05)\n"
        )
        marker = stub_uv(
            f'#!/bin/sh\n"{sys.executable}" "{worker}" "{{marker}}" &\nsleep {{lifetime}}\n'
        )
        task = asyncio.create_task(run_single_test_async(plan_for(tmp_path, timeout=None), "3.12"))

        elapsed = await self._cancel_once_running(task, marker)

        assert marker.with_suffix(".teardown").read_text() == "done"
        assert 1 <= elapsed < TERMINATE_GRACE_PERIOD
        assert_tree_is_dead(marker)

    async def test_an_interrupt_during_a_timeouts_stop_still_ends_the_run(
        self, tmp_path: Path, stub_uv: StubFactory
    ):
        """The version timed out and its group is being given its grace period
        -- a child ignores SIGTERM -- when Ctrl-C arrives. The run ends, rather
        than recording a timeout and going on to the next version."""
        marker = stub_uv(
            "#!/bin/sh\n"
            "( trap '' TERM; while true; do echo tick >> \"{marker}\"; sleep 0.05; done ) &\n"
            "sleep {lifetime}\n"
        )
        task = asyncio.create_task(run_single_test_async(plan_for(tmp_path, timeout=0.5), "3.12"))
        deadline = time.monotonic() + 30
        while not marker.exists():
            assert time.monotonic() < deadline, "the stub never ran; is it on PATH?"
            await asyncio.sleep(0.05)
        # Past the timeout, inside the grace period the TERM-ignoring child holds.
        await asyncio.sleep(1.5)
        assert not task.done(), "the stop should still be waiting on the group"

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=30)

        assert_tree_is_dead(marker)

    async def test_cancelling_during_subprocess_creation_kills_the_tree(
        self, tmp_path: Path, stub_uv: StubFactory, monkeypatch: pytest.MonkeyPatch
    ):
        """The window between the fork and the transport is still covered.

        asyncio forks the child well before it hands the transport back. A
        cancellation arriving in between never reached the code that kills the
        tree, so Ctrl-C during startup leaked the whole `uv` tree -- rarely on
        an idle machine, readily on a loaded one. Holding the transport back
        puts the cancellation in that window every time.
        """
        marker = stub_uv(UV_WAITS)

        real_exec = asyncio.create_subprocess_exec

        async def slow_handback(*args: object, **kwargs: object):
            proc = await real_exec(*args, **kwargs)  # type: ignore[arg-type]
            await asyncio.sleep(2)  # the fork has happened; the caller waits
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", slow_handback)

        task = asyncio.create_task(run_single_test_async(plan_for(tmp_path, timeout=None), "3.12"))

        # The marker means the grandchild is running, so we are inside the
        # window: the child exists but `run_single_test_async` has no handle.
        deadline = time.monotonic() + 30
        while not marker.exists():
            assert time.monotonic() < deadline, "the stub never ran; is it on PATH?"
            await asyncio.sleep(0.05)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=30)

        assert_tree_is_dead(marker)


class TestTimeoutIsStillOptional:
    """A run without a timeout is unaffected by any of the above."""

    def test_no_timeout_runs_to_completion(self, tmp_path: Path, stub_uv: StubFactory):
        stub_uv("#!/bin/sh\necho ran\nexit 0\n")

        result = run_single_test(plan_for(tmp_path, timeout=None), "3.12", capture_output=True)

        assert result.success is True
        assert result.return_code == 0
        assert "ran" in (result.output or "")


# A stub that answers the pre-flight `uv --version` and otherwise behaves like
# UV_WAITS, so the whole CLI can run against it.
UV_FOR_THE_CLI = (
    "#!/bin/sh\n"
    'if [ "$1" = "--version" ]; then echo "uv 0.13.6"; exit 0; fi\n'
    '( while true; do echo tick >> "{marker}"; sleep 0.05; done ) &\n'
    "sleep {lifetime}\n"
)


class TestTerminationSignalsStopTheRun:
    """SIGTERM and SIGHUP stop a run the way Ctrl-C does (#204).

    Test processes lead their own sessions, so a signal sent to testudos never
    reaches them. Before testudos handled these, Python's default action ended
    testudos at once and left every running suite orphaned -- which is what a
    cancelled CI job, `docker stop` or `timeout(1)` produced.
    """

    @pytest.mark.parametrize(
        ("signum", "mode", "output"),
        [
            (signal.SIGTERM, "--no-parallel", ["--format", "json"]),
            (signal.SIGTERM, "--parallel", ["--format", "json"]),
            (signal.SIGHUP, "--no-parallel", ["--format", "json"]),
            # Streamed to the terminal: the default sequential run.
            (signal.SIGTERM, "--no-parallel", []),
        ],
        ids=["term-sequential", "term-parallel", "hup-sequential", "term-streamed"],
    )
    def test_signal_kills_the_tree(
        self, tmp_path: Path, stub_uv: StubFactory, signum: int, mode: str, output: list[str]
    ):
        marker = stub_uv(UV_FOR_THE_CLI)
        project = tmp_path / "project"
        project.mkdir()

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from testudos.cli import app; app()",
                "run",
                str(project),
                mode,
                "-p",
                "3.11",
                "-p",
                "3.12",
                *output,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 30
            while not marker.exists():
                assert proc.poll() is None, "testudos exited before the suite started"
                assert time.monotonic() < deadline, "the stub never ran; is it on PATH?"
                time.sleep(0.05)

            proc.send_signal(signum)
            returncode = proc.wait(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()

        assert returncode == 2
        assert_tree_is_dead(marker)

    @pytest.mark.parametrize("mode", ["--no-parallel", "--parallel"])
    def test_an_interrupted_run_still_writes_its_document(
        self, tmp_path: Path, stub_uv: StubFactory, mode: str
    ):
        """What a cancelled CI job leaves behind is a report, not nothing (#248)."""
        marker = stub_uv(UV_FOR_THE_CLI)
        project = tmp_path / "project"
        project.mkdir()

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from testudos.cli import app; app()",
                *("run", str(project), mode, "-p", "3.11", "-p", "3.12", "--format", "json"),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 30
            while not marker.exists():
                assert proc.poll() is None, "testudos exited before the suite started"
                assert time.monotonic() < deadline, "the stub never ran; is it on PATH?"
                time.sleep(0.05)

            proc.send_signal(signal.SIGTERM)
            stdout, _ = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()

        assert proc.returncode == 2
        payload = json.loads(stdout)
        assert payload["interrupted"] is True
        assert set(payload["results"]) == {"3.11", "3.12"}
        assert all(r["interrupted"] for r in payload["results"].values())
        assert_tree_is_dead(marker)

    def test_a_sigterm_after_ctrl_c_leaves_the_graceful_stop_alone(
        self, tmp_path: Path, stub_uv: StubFactory
    ):
        """A cancelled CI job sends SIGINT, then SIGTERM seconds later. The
        SIGTERM lands while the suite is still tearing down on the SIGINT, and
        the teardown finishes rather than being killed half way."""
        worker = tmp_path / "worker.py"
        worker.write_text(
            "import pathlib, signal, sys, time\n"
            "marker = pathlib.Path(sys.argv[1])\n"
            "def stop(*_):\n"
            "    time.sleep(1.5)\n"
            "    marker.with_suffix('.teardown').write_text('done')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGINT, stop)\n"
            "while True:\n"
            "    with marker.open('a') as f:\n"
            "        f.write('tick')\n"
            "    time.sleep(0.05)\n"
        )
        marker = stub_uv(
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then echo "uv 0.13.6"; exit 0; fi\n'
            f'"{sys.executable}" "{worker}" "{{marker}}" &\n'
            "sleep {lifetime}\n"
        )
        project = tmp_path / "project"
        project.mkdir()

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from testudos.cli import app; app()",
                *("run", str(project), "--no-parallel", "-p", "3.12"),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 30
            while not marker.exists():
                assert proc.poll() is None, "testudos exited before the suite started"
                assert time.monotonic() < deadline, "the stub never ran; is it on PATH?"
                time.sleep(0.05)

            proc.send_signal(signal.SIGINT)
            # Inside the worker's teardown, well before it ends.
            time.sleep(0.5)
            proc.send_signal(signal.SIGTERM)
            returncode = proc.wait(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()

        assert returncode == 2
        assert marker.with_suffix(".teardown").read_text() == "done"
        assert_tree_is_dead(marker)

    def test_handlers_are_restored(self):
        before = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}

        with interrupt_on_termination_signals():
            assert signal.getsignal(signal.SIGTERM) is not before[signal.SIGTERM]

        assert {sig: signal.getsignal(sig) for sig in before} == before

    def test_an_ignored_signal_stays_ignored(self):
        """SIGHUP under nohup is ignored on purpose; that is not overridden."""
        previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            with interrupt_on_termination_signals():
                assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
        finally:
            signal.signal(signal.SIGHUP, previous)


def _setup_stub(probe: str, run: str) -> str:
    """A stub `uv` that answers the setup probe with one body and tests with another."""
    return (
        f'#!/bin/sh\ncase "$*" in\n  *platform.python_version*) {probe} ;;\n  *) {run} ;;\nesac\n'
    )


class TestSetupPhase:
    """Setup installs the environment first, under its own timeout (#218, #222)."""

    @staticmethod
    def _plan(tmp_path: Path, **kwargs: object) -> RunPlan:
        return RunPlan(versions=["3.12"], working_dir=tmp_path, setup=True, **kwargs)  # type: ignore[arg-type]

    def test_the_interpreter_is_reported(self, tmp_path: Path, stub_uv: StubFactory):
        stub_uv(_setup_stub('echo "3.12.7"; exit 0', "echo ran; exit 0"))

        result = run_single_test(self._plan(tmp_path), "3.12", capture_output=True)

        assert result.success is True
        assert result.python == "3.12.7"
        assert result.setup_duration is not None
        assert "ran" in (result.output or "")

    async def test_the_interpreter_is_reported_async(self, tmp_path: Path, stub_uv: StubFactory):
        stub_uv(_setup_stub('echo "3.12.7"; exit 0', "echo ran; exit 0"))

        result = await run_single_test_async(self._plan(tmp_path), "3.12")

        assert result.success is True
        assert result.python == "3.12.7"

    def test_a_failed_setup_runs_no_test(self, tmp_path: Path, stub_uv: StubFactory):
        marker = stub_uv(
            _setup_stub("echo 'error: no index' >&2; exit 2", 'echo ran >> "{marker}"; exit 0')
        )

        result = run_single_test(self._plan(tmp_path), "3.12", capture_output=True)

        assert result.success is False
        assert result.setup_failed is True
        assert "Setup failed" in (result.error or "")
        assert "no index" in (result.error or "")
        assert not marker.exists()

    async def test_a_failed_setup_runs_no_test_async(self, tmp_path: Path, stub_uv: StubFactory):
        stub_uv(_setup_stub("echo 'error: no index' >&2; exit 2", "exit 0"))

        result = await run_single_test_async(self._plan(tmp_path), "3.12")

        assert result.setup_failed is True
        assert "no index" in (result.error or "")

    def test_a_hung_setup_is_killed_with_its_tree(self, tmp_path: Path, stub_uv: StubFactory):
        marker = stub_uv(
            _setup_stub(
                '( while true; do echo tick >> "{marker}"; sleep 0.05; done ) & sleep {lifetime}',
                "exit 0",
            )
        )

        result = run_single_test(
            self._plan(tmp_path, setup_timeout=TIMEOUT), "3.12", capture_output=True
        )

        assert result.setup_failed is True
        assert "Setup timed out" in (result.error or "")
        assert_tree_is_dead(marker)

    def test_the_test_timeout_does_not_count_the_setup(self, tmp_path: Path, stub_uv: StubFactory):
        """A slow first install no longer eats into the suite's budget."""
        stub_uv(_setup_stub('sleep 1.5; echo "3.12.7"', "echo ran; exit 0"))

        result = run_single_test(self._plan(tmp_path, timeout=TIMEOUT), "3.12", capture_output=True)

        assert result.success is True, result.error
        assert (result.setup_duration or 0) >= 1.5
        assert (result.duration or 0) < TIMEOUT

    def test_a_plan_built_directly_runs_no_setup(self, tmp_path: Path, stub_uv: StubFactory):
        marker = stub_uv(_setup_stub('echo probe >> "{marker}"', "exit 0"))

        result = run_single_test(plan_for(tmp_path), "3.12", capture_output=True)

        assert result.success is True
        assert result.python is None
        assert not marker.exists()


class TestTheRunsDeadline:
    """A run-wide deadline stops the run and leaves the rest recorded (#267)."""

    def test_sequential(self, tmp_path: Path, stub_uv: StubFactory):
        marker = stub_uv(UV_WAITS)
        plan = RunPlan(
            versions=["3.12", "3.13"],
            working_dir=tmp_path,
            timeout=60,
            deadline_at=time.monotonic() + 1.0,
        )

        started = time.monotonic()
        results = run_tests_sequential(plan, capture_output=True)

        assert time.monotonic() - started < 15
        assert "Stopped at the run's deadline" in (results["3.12"].error or "")
        assert results["3.12"].deadline_reached and results["3.12"].failed
        assert results["3.13"].skipped and results["3.13"].deadline_reached
        assert "deadline" in (results["3.13"].error or "")
        assert_tree_is_dead(marker)

    async def test_parallel_with_a_queue(self, tmp_path: Path, stub_uv: StubFactory):
        marker = stub_uv(UV_WAITS)
        plan = RunPlan(
            versions=["3.11", "3.12", "3.13"],
            working_dir=tmp_path,
            timeout=60,
            parallel=True,
            max_concurrency=1,
            deadline_at=time.monotonic() + 1.0,
        )

        results = await run_tests_parallel_async(plan)

        stopped = [
            v for v, r in results.items() if "Stopped at the run's deadline" in (r.error or "")
        ]
        skipped = [v for v, r in results.items() if r.skipped]
        assert len(stopped) == 1 and len(skipped) == 2
        assert all(r.deadline_reached for r in results.values())
        assert_tree_is_dead(marker)


@contextlib.contextmanager
def asyncio_reports_nothing(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Fail if asyncio reports an outcome nobody read.

    Unread, a cancelled read's CancelledError surfaces on stderr as an
    "exception was never retrieved" traceback once it is collected. Garbage is
    collected before as well as after, so what an earlier test in this worker
    left is not blamed on this one.
    """
    gc.collect()
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="asyncio"):
        yield
        gc.collect()
    assert "never retrieved" not in caplog.text


class TestStoppedReadsLeaveNothingUnread:
    """Stopping a version's reads must not leave asyncio reporting their outcome."""

    def test_a_timeout(
        self, tmp_path: Path, stub_uv: StubFactory, caplog: pytest.LogCaptureFixture
    ):
        stub_uv(TestTimeoutKeepsWhatWasPrinted.PRINTS_THEN_HANGS)

        with asyncio_reports_nothing(caplog):
            result = run_single_test(plan_for(tmp_path), "3.12", capture_output=True)

        assert_timed_out(result)

    async def test_an_interrupt_during_the_read_after_a_timeout(
        self, tmp_path: Path, stub_uv: StubFactory, caplog: pytest.LogCaptureFixture
    ):
        """A holder outside the group keeps the pipes open, so the read that
        follows a timeout's stop is still waiting when Ctrl-C arrives."""
        marker = stub_uv(TestTimeoutKeepsWhatWasPrinted.PRINTS_THEN_LEAVES_A_PIPE_HOLDER)

        with asyncio_reports_nothing(caplog):
            task = asyncio.create_task(
                run_single_test_async(plan_for(tmp_path, timeout=0.5), "3.12")
            )
            deadline = time.monotonic() + 30
            while not marker.exists():
                assert time.monotonic() < deadline, "the stub never ran; is it on PATH?"
                await asyncio.sleep(0.05)
            # Past the timeout and the group's stop; the read waits on the holder.
            await asyncio.sleep(1.5)
            assert not task.done(), "the read after the stop should still be waiting"
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=30)


class TestAFailedReadStopsTheTree:
    """A pipe whose read fails ends the run with that error, and stops its tree."""

    async def test_the_error_is_raised(
        self,
        tmp_path: Path,
        stub_uv: StubFactory,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        marker = stub_uv(UV_WAITS)
        real_exec = asyncio.create_subprocess_exec
        failures: set[asyncio.Task[None]] = set()

        async def fail_once_running(stream: asyncio.StreamReader) -> None:
            while not marker.exists():
                await asyncio.sleep(0.05)
            # What the pipe transport does when reading the pipe fails.
            stream.set_exception(OSError(errno.EIO, "Input/output error"))

        async def exec_then_fail(*args: object, **kwargs: object):
            proc = await real_exec(*args, **kwargs)  # type: ignore[arg-type]
            assert proc.stdout is not None
            failures.add(asyncio.create_task(fail_once_running(proc.stdout)))
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_then_fail)

        with asyncio_reports_nothing(caplog), pytest.raises(OSError, match="Input/output"):
            await asyncio.wait_for(
                run_single_test_async(plan_for(tmp_path, timeout=None), "3.12"), timeout=30
            )

        assert_tree_is_dead(marker)
