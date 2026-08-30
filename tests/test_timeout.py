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
"""

import asyncio
import os
import time
from pathlib import Path

import pytest

from testudos.executor import (
    TestResult,
    run_single_test,
    run_single_test_async,
    run_tests_parallel_async,
)
from testudos.runner import RunPlan

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="process-group termination is POSIX-only"
)

# Long enough that the grandchild is unambiguously still running when the
# timeout fires, short enough that the suite stays quick.
TIMEOUT = 1.0
STUB_LIFETIME = 600


@pytest.fixture
def fake_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a stub `uv` on PATH that forks a grandchild and waits on it.

    Returns the marker file the grandchild appends to.
    """
    marker = tmp_path / "grandchild.log"
    bindir = tmp_path / "bin"
    bindir.mkdir()

    stub = bindir / "uv"
    stub.write_text(
        "#!/bin/sh\n"
        "# Stand in for `uv run`: the work happens in a forked grandchild that\n"
        "# inherits our stdout/stderr, exactly as the real interpreter does.\n"
        f'( while true; do echo tick >> "{marker}"; sleep 0.05; done ) &\n'
        f"sleep {STUB_LIFETIME}\n"
    )
    stub.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return marker


def plan_for(tmp_path: Path, *, timeout: float | None = TIMEOUT) -> RunPlan:
    return RunPlan(
        versions=["3.12"],
        working_dir=tmp_path,
        timeout=timeout,
        capture_output=True,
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

    def test_sequential_timeout_kills_the_tree(self, tmp_path: Path, fake_uv: Path):
        started = time.monotonic()
        result = run_single_test(plan_for(tmp_path), "3.12")
        elapsed = time.monotonic() - started

        assert_timed_out(result)
        assert elapsed < STUB_LIFETIME / 10, f"took {elapsed:.1f}s; the timeout did not end it"
        assert_tree_is_dead(fake_uv)

    async def test_async_timeout_kills_the_tree(self, tmp_path: Path, fake_uv: Path):
        # Bounded so a regression fails the test instead of hanging the suite --
        # an unbounded wait here is the bug under test.
        started = time.monotonic()
        result = await asyncio.wait_for(
            run_single_test_async(plan_for(tmp_path), "3.12"), timeout=30
        )
        elapsed = time.monotonic() - started

        assert_timed_out(result)
        assert elapsed < STUB_LIFETIME / 10, f"took {elapsed:.1f}s; the timeout did not end it"
        assert_tree_is_dead(fake_uv)

    async def test_parallel_timeout_kills_the_tree(self, tmp_path: Path, fake_uv: Path):
        """The path most runs take: --parallel goes through the async executor."""
        plan = RunPlan(
            versions=["3.11", "3.12"],
            working_dir=tmp_path,
            timeout=TIMEOUT,
            parallel=True,
        )
        results = await asyncio.wait_for(run_tests_parallel_async(plan), timeout=30)

        assert set(results) == {"3.11", "3.12"}
        for result in results.values():
            assert_timed_out(result)
        assert_tree_is_dead(fake_uv)


class TestTimeoutKeepsWhatWasPrinted:
    """Where the suite got to before it hung is usually the only clue."""

    def test_output_produced_before_the_kill_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        stub = bindir / "uv"
        stub.write_text(
            f"#!/bin/sh\necho 'collected 3 items'\necho 'a warning' >&2\nsleep {STUB_LIFETIME}\n"
        )
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

        result = run_single_test(plan_for(tmp_path), "3.12")

        assert_timed_out(result)
        assert "collected 3 items" in (result.output or "")
        assert "a warning" in (result.error or "")


class TestCancellationKillsTheTree:
    """Ctrl-C must not leave the suite running."""

    async def test_cancelling_the_run_kills_the_tree(self, tmp_path: Path, fake_uv: Path):
        # No timeout: cancellation, not expiry, is what stops this one.
        task = asyncio.create_task(run_single_test_async(plan_for(tmp_path, timeout=None), "3.12"))

        # Let the stub get far enough to fork its grandchild.
        while not fake_uv.exists():
            await asyncio.sleep(0.05)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=30)

        assert_tree_is_dead(fake_uv)


class TestTimeoutIsStillOptional:
    """A run without a timeout is unaffected by any of the above."""

    def test_no_timeout_runs_to_completion(self, tmp_path: Path, monkeypatch):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        stub = bindir / "uv"
        stub.write_text("#!/bin/sh\necho ran\nexit 0\n")
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

        result = run_single_test(plan_for(tmp_path, timeout=None), "3.12")

        assert result.success is True
        assert result.return_code == 0
        assert "ran" in (result.output or "")
