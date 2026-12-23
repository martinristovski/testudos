"""Tests for test execution."""

import asyncio
import json
import re
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from packaging.version import Version

from testudos import executor as testudos_executor
from testudos.config import TestudosConfig, read_toml
from testudos.coverage import (
    clear_coverage_data,
    ensure_coverage_dir,
    get_combined_coverage_path,
    get_coverage_data_path,
    run_config_path,
)
from testudos.cpus import (
    FALLBACK_MAX_CONCURRENCY,
    _cgroup_cpu_quota,
    default_max_concurrency,
    resolve_max_concurrency,
)
from testudos.executor import (
    Cause,
    Ending,
    Headline,
    TestResult,
    TestStatus,
    check_uv_available,
    executed_versions,
    format_seconds,
    make_limiter,
    run_single_test,
    run_single_test_async,
    run_tests_parallel_async,
    run_tests_sequential,
    run_tests_sequential_async,
)
from testudos.plan import (
    DEFAULT_SETUP_TIMEOUT,
    DEFAULT_TIMEOUT,
    SETUP_PROBE,
    CommandValidationError,
    RunOptions,
    RunPlan,
    UvWorkspaces,
    build_test_command,
    imports_the_source_tree,
    python_request,
    validate_test_command,
    validate_test_dependency,
    without_uv_credentials,
)
from testudos.process import (
    CAPTURE_HEAD_BYTES,
    CAPTURE_TAIL_BYTES,
    CappedBuffer,
    _Outcome,
    _run_process_async,
    missing_directory_message,
)
from testudos.runner import TestRunner


class fake_stream:  # noqa: N801 - reads as the factory it replaced
    """A pipe already holding `data`, at EOF: all the executor calls is read(n).

    Not an asyncio.StreamReader, which needs an event loop to exist: the sync
    entry points build these before asyncio.run() starts one.
    """

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def read(self, n: int = -1) -> bytes:
        size = len(self._data) if n < 0 else n
        chunk, self._data = self._data[:size], self._data[size:]
        return chunk


def fake_proc(stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0) -> MagicMock:
    """Stand in for an asyncio subprocess the executor reads itself.

    The executor drains `proc.stdout` / `proc.stderr` and then awaits
    `proc.wait()`, rather than calling `communicate()`, so that a timeout can
    still report what the suite printed. These mocks expose that shape.
    """
    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = fake_stream(stdout)
    proc.stderr = fake_stream(stderr)
    proc.wait = AsyncMock(return_value=returncode)
    return proc


class TestTestResult:
    """Tests for TestResult dataclass."""

    def test_success_result(self):
        """Test creating a successful result."""
        result = TestResult(version="3.11", ending=Ending.PASSED, return_code=0)

        assert result.version == "3.11"
        assert result.success is True
        assert result.return_code == 0
        assert result.output is None
        assert result.error is None

    def test_failure_result(self):
        """Test creating a failed result."""
        result = TestResult(
            version="3.12",
            ending=Ending.FAILED,
            return_code=1,
            output="test output",
            error="test error",
        )

        assert result.version == "3.12"
        assert result.success is False
        assert result.return_code == 1
        assert result.output == "test output"
        assert result.error == "test error"


class TestHeadline:
    """What became of a version, in the words every display uses."""

    @pytest.mark.parametrize(
        ("ending", "cause", "allowed", "expected"),
        [
            (Ending.PASSED, None, False, Headline(Ending.PASSED)),
            (Ending.FAILED, None, False, Headline(Ending.FAILED)),
            (Ending.FAILED, None, True, Headline(Ending.FAILED, None, True)),
            (Ending.FAILED, Cause.TIMED_OUT, False, Headline(Ending.FAILED, "timed out")),
            (
                Ending.FAILED,
                Cause.DEADLINE,
                False,
                Headline(Ending.FAILED, "stopped at the deadline"),
            ),
            (Ending.FAILED, Cause.DID_NOT_START, False, Headline(Ending.FAILED, "did not start")),
            (Ending.FAILED, Cause.ERROR, False, Headline(Ending.FAILED, "error")),
            (Ending.SETUP_FAILED, None, False, Headline(Ending.SETUP_FAILED)),
            (
                Ending.SETUP_FAILED,
                Cause.TIMED_OUT,
                False,
                Headline(Ending.SETUP_FAILED, "timed out"),
            ),
            (
                Ending.SETUP_FAILED,
                Cause.UV_OUTDATED,
                True,
                Headline(Ending.SETUP_FAILED, "uv too old for this Python", True),
            ),
            (
                Ending.NOT_STARTED,
                None,
                False,
                Headline(Ending.NOT_STARTED, "deadline passed"),
            ),
            (Ending.SKIPPED, None, False, Headline(Ending.SKIPPED, "fail-fast")),
            (Ending.INTERRUPTED, None, False, Headline(Ending.INTERRUPTED)),
        ],
    )
    def test_each_kind_of_result(self, ending, cause, allowed, expected):
        result = TestResult(
            "3.12",
            ending=ending,
            return_code=0 if ending is Ending.PASSED else 1,
            cause=cause,
            allowed_failure=allowed,
        )

        assert result.headline == expected
        assert isinstance(result.headline.what, Ending)

    def test_each_ending_reads_as_its_words(self):
        assert [f"{ending}" for ending in Ending] == [
            "passed",
            "failed",
            "setup failed",
            "not started",
            "skipped",
            "interrupted",
        ]
        assert Headline(Ending.NOT_STARTED, allowed=True).verdict == "not started, allowed"

    def test_the_verdict_names_an_allowed_failure(self):
        assert Headline(Ending.SETUP_FAILED, allowed=True).verdict == "setup failed, allowed"
        assert Headline(Ending.FAILED).verdict == "failed"

    def test_the_details_are_one_aside(self):
        headline = Headline(Ending.FAILED, "timed out")

        assert headline.details("30.0s") == " (timed out, 30.0s)"
        assert headline.details(None) == " (timed out)"
        assert Headline(Ending.FAILED).details() == ""


class TestTheEndingIsStored:
    """How a version ended is set where it ends, and the flags are read off it."""

    # ending, cause: success, skipped, setup_failed, interrupted,
    # deadline_reached, timed_out, uv_outdated, no_verdict
    @pytest.mark.parametrize(
        ("ending", "cause", "flags"),
        [
            (Ending.PASSED, None, "success"),
            (Ending.FAILED, None, ""),
            (Ending.FAILED, Cause.TIMED_OUT, "timed_out"),
            (Ending.FAILED, Cause.DEADLINE, "deadline_reached"),
            (Ending.FAILED, Cause.DID_NOT_START, ""),
            (Ending.FAILED, Cause.ERROR, ""),
            (Ending.SETUP_FAILED, None, "setup_failed"),
            (Ending.SETUP_FAILED, Cause.TIMED_OUT, "setup_failed timed_out"),
            (Ending.SETUP_FAILED, Cause.DEADLINE, "setup_failed deadline_reached"),
            (Ending.SETUP_FAILED, Cause.UV_OUTDATED, "setup_failed uv_outdated"),
            (Ending.NOT_STARTED, None, "skipped deadline_reached"),
            (Ending.SKIPPED, None, "skipped no_verdict"),
            (Ending.INTERRUPTED, None, "skipped interrupted no_verdict"),
        ],
    )
    def test_the_flags_follow_from_it(self, ending, cause, flags):
        result = TestResult("3.12", ending=ending, return_code=1, cause=cause)
        names = [
            "success",
            "skipped",
            "setup_failed",
            "interrupted",
            "deadline_reached",
            "timed_out",
            "uv_outdated",
            "no_verdict",
        ]

        assert {name for name in names if getattr(result, name)} == set(flags.split())

    @pytest.mark.parametrize(
        ("ending", "cause"),
        [
            (Ending.PASSED, Cause.TIMED_OUT),
            (Ending.SKIPPED, Cause.DEADLINE),
            (Ending.NOT_STARTED, Cause.DEADLINE),
            (Ending.INTERRUPTED, Cause.ERROR),
            (Ending.FAILED, Cause.UV_OUTDATED),
        ],
    )
    def test_a_cause_it_cannot_have_is_refused(self, ending, cause):
        with pytest.raises(ValueError):
            TestResult("3.12", ending=ending, return_code=1, cause=cause)

    def test_a_flag_cannot_be_set_apart_from_it(self):
        result = TestResult("3.12", ending=Ending.FAILED, return_code=1)

        with pytest.raises(AttributeError):
            result.skipped = True  # type: ignore[misc]


class TestCheckUvAvailable:
    """The pre-flight check's answer: `uv --version`, asked once per process."""

    def test_uv_available(self):
        with patch("testudos.executor.tools.uv_version_output", return_value="uv 0.13.0\n"):
            assert check_uv_available() is True

    def test_uv_not_available(self):
        with patch("testudos.executor.tools.uv_version_output", return_value=None):
            assert check_uv_available() is False


class TestBuildTestCommand:
    """Tests for build_test_command."""

    def test_basic_command(self, tmp_path):
        """Test building a basic test command."""
        cmd = build_test_command(RunPlan(test_command="pytest", working_dir=tmp_path), "3.11")

        # --with pytest ensures pytest runs in the isolated environment
        # with access to the project's dependencies
        assert cmd == [
            "uv",
            "run",
            "--isolated",
            "--python=3.11",
            "--with",
            "pytest",
            "--directory",
            str(tmp_path),
            "pytest",
        ]

    def test_command_with_args(self, tmp_path):
        """Test building command with test arguments."""
        cmd = build_test_command(
            RunPlan(test_command="pytest", test_args=["-v", "--tb=short"], working_dir=tmp_path),
            "3.12",
        )

        assert cmd[-3:] == ["pytest", "-v", "--tb=short"]

    def test_command_with_working_dir(self):
        """Test building command with working directory."""
        cmd = build_test_command(
            RunPlan(test_command="pytest", working_dir=Path("/path/to/project")),
            "3.11",
        )

        assert "--directory" in cmd
        assert "/path/to/project" in cmd

    def test_relative_working_dir_is_resolved(self, tmp_path, monkeypatch):
        """uv resolves --directory against cwd, and the executor also sets cwd.

        Regression: a relative working_dir was applied twice, so "pkg" became
        "pkg/pkg" once the subprocess started.
        """
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pkg").mkdir()

        plan = RunPlan(versions=["3.11"], working_dir=Path("pkg"))

        assert plan.working_dir == (tmp_path / "pkg").resolve()
        assert str((tmp_path / "pkg").resolve()) in plan.command_args[0]

    def test_custom_test_command(self, tmp_path):
        """Test with custom test command."""
        cmd = build_test_command(
            RunPlan(
                test_command="python",
                test_args=["-m", "unittest", "discover"],
                working_dir=tmp_path,
            ),
            "3.11",
        )

        # No --with for "python": it is always present in the isolated env.
        assert "--with" not in cmd
        assert cmd[-4:] == ["python", "-m", "unittest", "discover"]


class TestRunSingleTest:
    """Tests for run_single_test: the async path under asyncio.run().

    These patch asyncio.create_subprocess_exec. Every plan is pinned to
    tmp_path rather than the default working directory: with the repo root, a
    patch that stops matching the implementation makes these tests really run
    `uv run ... pytest` on testudos itself, and each level spawns another.
    """

    @staticmethod
    def _run(tmp_path, proc, **kwargs):
        spawn = AsyncMock(return_value=proc)
        with patch("asyncio.create_subprocess_exec", new=spawn):
            result = run_single_test(
                RunPlan(test_command="pytest", test_args=[], working_dir=tmp_path),
                "3.11",
                **kwargs,
            )
        return result, spawn

    def test_successful_run(self, tmp_path):
        result, spawn = self._run(tmp_path, fake_proc(stdout=b"test output"), capture_output=True)

        assert result.success is True
        assert result.return_code == 0
        assert result.version == "3.11"
        assert result.output == "test output"
        spawn.assert_called_once()

    def test_failed_run(self, tmp_path):
        result, _ = self._run(
            tmp_path, fake_proc(stderr=b"test failed", returncode=1), capture_output=True
        )

        assert result.success is False
        assert result.return_code == 1
        assert result.error == "test failed"

    def test_uv_not_found(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PATH", str(tmp_path / "no-uv-here"))
        result = run_single_test(
            RunPlan(test_command="pytest", test_args=[], working_dir=tmp_path), "3.11"
        )

        assert result.success is False
        assert result.return_code == -1
        assert "uv not found" in result.error

    def test_capture_output_disabled(self, tmp_path):
        proc = fake_proc()
        proc.stdout = proc.stderr = None
        result, spawn = self._run(tmp_path, proc, capture_output=False)

        assert result.output is None
        assert result.error is None
        # Nothing is piped when output streams to the terminal.
        assert spawn.call_args.kwargs["stdout"] is None
        assert spawn.call_args.kwargs["stderr"] is None


class TestRunTestsSequential:
    """Tests for run_tests_sequential."""

    def test_all_pass(self):
        """Test when all versions pass."""
        with patch("testudos.executor.run_single_test_async", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = [
                TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                TestResult(version="3.12", ending=Ending.PASSED, return_code=0),
                TestResult(version="3.13", ending=Ending.PASSED, return_code=0),
            ]

            results = run_tests_sequential(
                RunPlan(versions=["3.11", "3.12", "3.13"], test_command="pytest", test_args=[])
            )

            assert len(results) == 3
            assert all(r.success for r in results.values())

    def test_one_fails_fail_fast(self):
        """Test fail-fast behavior when one version fails."""
        with patch("testudos.executor.run_single_test_async", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = [
                TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                TestResult(version="3.12", ending=Ending.FAILED, return_code=1),
                # 3.13 should not be called
            ]

            results = run_tests_sequential(
                RunPlan(
                    versions=["3.11", "3.12", "3.13"],
                    test_command="pytest",
                    test_args=[],
                    fail_fast=True,
                )
            )

            # 3.13 never ran, but it is recorded as skipped rather than
            # silently dropped, so reports can say what was not tested.
            assert len(results) == 3
            assert results["3.11"].success is True
            assert results["3.12"].success is False
            assert results["3.12"].skipped is False
            assert results["3.13"].skipped is True
            assert results["3.13"].success is False

    def test_one_fails_continue(self):
        """Test continuing after failure when fail_fast=False."""
        with patch("testudos.executor.run_single_test_async", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = [
                TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                TestResult(version="3.12", ending=Ending.FAILED, return_code=1),
                TestResult(version="3.13", ending=Ending.PASSED, return_code=0),
            ]

            results = run_tests_sequential(
                RunPlan(
                    versions=["3.11", "3.12", "3.13"],
                    test_command="pytest",
                    test_args=[],
                    fail_fast=False,
                )
            )

            assert len(results) == 3
            assert results["3.11"].success is True
            assert results["3.12"].success is False
            assert results["3.13"].success is True

    def test_empty_versions(self):
        """Test with empty versions list."""
        results = run_tests_sequential(RunPlan(versions=[], test_command="pytest", test_args=[]))

        assert results == {}

    def test_status_callback(self):
        """Test that the status callback fires RUNNING then PASSED/FAILED per version."""
        status_updates = []

        def track_status(version, status, result):
            status_updates.append((version, status, result))

        expected_results = [
            TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
            TestResult(version="3.12", ending=Ending.FAILED, return_code=1),
        ]

        with patch("testudos.executor.run_single_test_async", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = list(expected_results)

            run_tests_sequential(
                RunPlan(
                    versions=["3.11", "3.12"], test_command="pytest", test_args=[], fail_fast=False
                ),
                track_status,
            )

        assert status_updates == [
            ("3.11", TestStatus.RUNNING, None),
            ("3.11", TestStatus.PASSED, expected_results[0]),
            ("3.12", TestStatus.RUNNING, None),
            ("3.12", TestStatus.FAILED, expected_results[1]),
        ]

    def test_status_callback_reports_skipped_after_fail_fast(self):
        """Versions skipped by fail-fast are reported as SKIPPED."""
        status_updates = []

        def track_status(version, status, result):
            status_updates.append((version, status, result))

        with patch("testudos.executor.run_single_test_async", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = [
                TestResult(version="3.11", ending=Ending.FAILED, return_code=1),
            ]

            run_tests_sequential(
                RunPlan(
                    versions=["3.11", "3.12"], test_command="pytest", test_args=[], fail_fast=True
                ),
                track_status,
            )

        assert {v for v, _, _ in status_updates} == {"3.11", "3.12"}
        skipped = [(v, s) for v, s, _ in status_updates if s is TestStatus.SKIPPED]
        assert skipped == [("3.12", TestStatus.SKIPPED)]

    def test_passes_plan_to_each_run(self):
        """The plan is handed to the executor whole, not unpacked field by field."""
        with patch("testudos.executor.run_single_test_async", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = TestResult(version="3.11", ending=Ending.PASSED, return_code=0)
            plan = RunPlan(
                versions=["3.11"],
                test_command="pytest",
                test_args=["-v"],
                working_dir=Path("/test/path"),
            )

            run_tests_sequential(plan)

            mock_run.assert_called_once_with(
                plan, "3.11", slots=1, capture_output=True, run_config_written=True
            )


class TestTestStatus:
    """Tests for TestStatus enum."""

    def test_status_values(self):
        """Test that all status values exist."""
        assert TestStatus.PENDING.value == "pending"
        assert TestStatus.RUNNING.value == "running"
        assert TestStatus.PASSED.value == "passed"
        assert TestStatus.FAILED.value == "failed"


class TestRunSingleTestAsync:
    """Tests for run_single_test_async."""

    async def test_successful_run(self):
        """Test successful async test run."""
        # Create mock process
        mock_proc = fake_proc(stdout=b"test output")

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await run_single_test_async(
                RunPlan(test_command="pytest", test_args=[]), "3.11"
            )

            assert result.success is True
            assert result.return_code == 0
            assert result.version == "3.11"
            assert result.output == "test output"

    async def test_failed_run(self):
        """Test failed async test run."""
        mock_proc = fake_proc(stderr=b"test failed", returncode=1)

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await run_single_test_async(
                RunPlan(test_command="pytest", test_args=[]), "3.11"
            )

            assert result.success is False
            assert result.return_code == 1
            assert result.error == "test failed"

    async def test_uv_not_found(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PATH", str(tmp_path / "no-uv-here"))
        result = await run_single_test_async(
            RunPlan(test_command="pytest", test_args=[], working_dir=tmp_path), "3.11"
        )

        assert result.success is False
        assert result.return_code == -1
        assert "uv not found" in result.error

    async def test_captures_duration(self):
        """Test that duration is captured correctly."""
        mock_proc = fake_proc()

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await run_single_test_async(
                RunPlan(test_command="pytest", test_args=[]), "3.11"
            )

            assert result.duration is not None
            assert result.duration >= 0


class TestNothingToStart:
    """A command that cannot start says which of program and directory is missing."""

    async def test_a_missing_program(self, tmp_path):
        outcome = await _run_process_async(["testudos-no-such-program"], tmp_path, 5)

        assert outcome.missing
        assert outcome.no_directory is None

    async def test_a_missing_directory(self, tmp_path):
        gone = tmp_path / "gone"
        outcome = await _run_process_async(["true"], gone, 5)

        assert not outcome.missing
        assert outcome.no_directory == gone

    async def test_with_both_missing_the_directory_is_reported(self, tmp_path):
        # The child changes into the directory before it looks for the program.
        gone = tmp_path / "gone"
        outcome = await _run_process_async(["testudos-no-such-program"], gone, 5)

        assert not outcome.missing
        assert outcome.no_directory == gone

    async def test_any_other_missing_file_is_raised(self, tmp_path):
        error = FileNotFoundError(2, "No such file or directory", "/somewhere/else")
        with (
            patch("asyncio.create_subprocess_exec", side_effect=error),
            pytest.raises(FileNotFoundError),
        ):
            await _run_process_async(["uv"], tmp_path, 5)

    async def test_a_file_in_the_way_is_not_a_directory(self, tmp_path):
        afile = tmp_path / "afile"
        afile.write_text("")

        for cwd in (afile, afile / "sub"):
            outcome = await _run_process_async(["true"], cwd, 5)

            assert outcome.no_directory == cwd
        assert missing_directory_message(afile) == (
            f"The path to run in is not a directory: {afile}"
        )

    async def test_a_file_on_path_is_a_missing_program(self, tmp_path, monkeypatch):
        afile = tmp_path / "afile"
        afile.write_text("")
        monkeypatch.setenv("PATH", f"{tmp_path / 'nonexistent'}:{afile}")

        outcome = await _run_process_async(["testudos-no-such-program"], tmp_path, 5)

        assert outcome.missing

    @pytest.mark.parametrize("exists", [True, False])
    async def test_an_unnamed_failure_is_told_apart_by_the_directory(self, tmp_path, exists):
        cwd = tmp_path if exists else tmp_path / "gone"
        error = FileNotFoundError(2, "No such file or directory")
        with patch("asyncio.create_subprocess_exec", side_effect=error):
            outcome = await _run_process_async(["uv"], cwd, 5)

        assert outcome.missing is exists
        assert outcome.no_directory == (None if exists else cwd)

    async def test_a_setup_whose_directory_is_gone_does_not_blame_uv(self, tmp_path):
        gone = tmp_path / "gone"
        result = await run_single_test_async(
            RunPlan(test_command="pytest", test_args=[], working_dir=gone, setup=True), "3.11"
        )

        assert result.setup_failed and result.cause is Cause.DID_NOT_START
        assert result.error == f"The directory to run in does not exist: {gone}"

    async def test_without_setup_too(self, tmp_path):
        gone = tmp_path / "gone"
        result = await run_single_test_async(
            RunPlan(test_command="pytest", test_args=[], working_dir=gone, setup=False), "3.11"
        )

        assert result.success is False
        assert not result.setup_failed
        assert result.error == f"The directory to run in does not exist: {gone}"
        # Told by what stopped it, not by the -1 standing in for an exit code.
        assert result.cause is Cause.DID_NOT_START
        assert result.headline == Headline(Ending.FAILED, "did not start")

    async def test_preparing_coverage_and_junit_does_not_recreate_it(self, tmp_path):
        gone = tmp_path / "gone"
        plan = RunPlan(
            test_command="pytest",
            test_args=[],
            working_dir=gone,
            coverage=True,
            junit_dir=Path(".testudos/junit"),
        )

        result = await run_single_test_async(plan, "3.11")

        assert not gone.exists()
        assert result.error == f"The directory to run in does not exist: {gone}"

    def test_its_state_directory_is_not_created_with_it(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            ensure_coverage_dir(tmp_path / "gone")

        assert not (tmp_path / "gone").exists()


class TestRunTestsParallelAsync:
    """Tests for run_tests_parallel_async."""

    async def test_all_pass(self):
        """Test when all versions pass."""
        mock_proc = fake_proc(stdout=b"passed")

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            results = await run_tests_parallel_async(
                RunPlan(versions=["3.11", "3.12", "3.13"], test_command="pytest", test_args=[])
            )

            assert len(results) == 3
            assert all(r.success for r in results.values())
            assert "3.11" in results
            assert "3.12" in results
            assert "3.13" in results

    async def test_one_fails(self):
        """Test when one version fails."""

        def create_mock_proc(*args, **kwargs):
            version = args[3] if len(args) > 3 else ""
            if "3.12" in version:
                return fake_proc(stderr=b"failed", returncode=1)
            return fake_proc(stdout=b"passed")

        with patch("asyncio.create_subprocess_exec", side_effect=create_mock_proc):
            results = await run_tests_parallel_async(
                RunPlan(versions=["3.11", "3.12", "3.13"], test_command="pytest", test_args=[])
            )

            # All versions should be tested (no fail-fast in parallel)
            assert len(results) == 3
            assert results["3.11"].success is True
            assert results["3.12"].success is False
            assert results["3.13"].success is True

    async def test_empty_versions(self):
        """Test with empty versions list."""
        results = await run_tests_parallel_async(
            RunPlan(versions=[], test_command="pytest", test_args=[])
        )

        assert results == {}

    async def test_max_concurrent(self):
        """Test that max_concurrent limits concurrent execution."""
        # Track concurrent execution
        concurrent_count = 0
        max_concurrent_seen = 0

        async def controlled_wait():
            nonlocal concurrent_count, max_concurrent_seen
            concurrent_count += 1
            max_concurrent_seen = max(max_concurrent_seen, concurrent_count)
            await asyncio.sleep(0.05)  # Small delay to test concurrency
            concurrent_count -= 1
            return 0

        def create_mock_proc(*args, **kwargs):
            mock_proc = fake_proc(stdout=b"passed")
            mock_proc.wait = controlled_wait
            return mock_proc

        with patch("asyncio.create_subprocess_exec", side_effect=create_mock_proc):
            results = await run_tests_parallel_async(
                RunPlan(
                    versions=["3.11", "3.12", "3.13", "3.14"],
                    test_command="pytest",
                    test_args=[],
                    max_concurrency=2,
                )
            )

            assert len(results) == 4
            # Should never exceed 2 concurrent
            assert max_concurrent_seen <= 2

    async def test_status_callback(self):
        """Test that status callback is called correctly."""
        status_updates = []

        def track_status(version, status, result):
            status_updates.append((version, status, result))

        mock_proc = fake_proc(stdout=b"passed")

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            await run_tests_parallel_async(
                RunPlan(versions=["3.11"], test_command="pytest", test_args=[]), track_status
            )

        # Should have PENDING, RUNNING, and PASSED updates
        statuses = [s[1] for s in status_updates]
        assert TestStatus.PENDING in statuses
        assert TestStatus.RUNNING in statuses
        assert TestStatus.PASSED in statuses

    async def test_handles_exception(self):
        """Test that exceptions in tests are handled gracefully."""
        call_count = 0

        def create_mock_proc(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise RuntimeError("Unexpected error")
            return fake_proc(stdout=b"passed")

        with patch("asyncio.create_subprocess_exec", side_effect=create_mock_proc):
            results = await run_tests_parallel_async(
                RunPlan(versions=["3.11", "3.12", "3.13"], test_command="pytest", test_args=[])
            )

            # All versions should have results
            assert len(results) == 3
            assert results["3.11"].success is True
            assert results["3.12"].success is False
            assert "Unexpected error" in results["3.12"].error
            assert results["3.13"].success is True

    async def test_passes_working_dir(self):
        """Test that working directory is passed correctly."""
        captured_cwd = None

        def create_mock_proc(*args, **kwargs):
            nonlocal captured_cwd
            captured_cwd = kwargs.get("cwd")
            return fake_proc(stdout=b"passed")

        with patch("asyncio.create_subprocess_exec", side_effect=create_mock_proc):
            await run_tests_parallel_async(
                RunPlan(
                    versions=["3.11"],
                    test_command="pytest",
                    test_args=[],
                    working_dir=Path("/test/path"),
                )
            )

            assert captured_cwd == Path("/test/path")

    async def test_captures_output(self):
        """Test that output is captured in parallel mode."""
        mock_proc = fake_proc(stdout=b"captured stdout", stderr=b"captured stderr")

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            results = await run_tests_parallel_async(
                RunPlan(versions=["3.11"], test_command="pytest", test_args=[])
            )

            assert results["3.11"].output == "captured stdout"
            assert results["3.11"].error == "captured stderr"


class TestConcurrencyCeiling:
    """A run has a ceiling on uv processes, not just a per-level cap.

    ``max_jobs`` bounds versions within one package and the package-level
    semaphore bounds packages, but nothing bounded their product: twenty
    packages across four versions asked for eighty simultaneous environment
    builds. Both async paths take one limiter so the guarantee is a count of
    processes, whatever the shape of the run.
    """

    @staticmethod
    async def _peak_for(plan, limiter=None, sequential=False):
        """Run a plan against fake subprocesses, returning peak concurrency."""
        in_flight = 0
        peak = 0

        async def fake_run(_plan, version, **_kwargs):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        runner = run_tests_sequential_async if sequential else run_tests_parallel_async
        with patch("testudos.executor.run_single_test_async", fake_run):
            await runner(plan, None, limiter)
        return peak

    def test_affinity_beats_the_host_cpu_count(self):
        """A pinned process must not size its ceiling from the whole host."""
        with (
            patch("testudos.cpus.os.cpu_count", return_value=64),
            patch("testudos.cpus.os.process_cpu_count", return_value=2, create=True),
            patch("testudos.cpus._cgroup_cpu_quota", return_value=None),
        ):
            assert default_max_concurrency() == 2

    def test_sched_getaffinity_is_used_before_3_13(self):
        """os.process_cpu_count() only exists from 3.13."""
        with (
            patch("testudos.cpus.os.cpu_count", return_value=64),
            patch("testudos.cpus.os.sched_getaffinity", return_value={0, 1}, create=True),
            patch("testudos.cpus._cgroup_cpu_quota", return_value=None),
        ):
            with patch("testudos.cpus.os.process_cpu_count", None, create=True):
                assert default_max_concurrency() == 2

    def test_a_cgroup_quota_beats_an_unrestricted_affinity_mask(self):
        """A container CPU limit does not narrow the affinity mask."""
        with (
            patch("testudos.cpus.os.cpu_count", return_value=64),
            patch("testudos.cpus.os.process_cpu_count", return_value=64, create=True),
            patch("testudos.cpus._cgroup_cpu_quota", return_value=2),
        ):
            assert default_max_concurrency() == 2

    def test_the_tightest_limit_wins(self):
        with (
            patch("testudos.cpus.os.process_cpu_count", return_value=2, create=True),
            patch("testudos.cpus._cgroup_cpu_quota", return_value=8),
        ):
            assert default_max_concurrency() == 2

    @pytest.mark.parametrize(
        ("cpu_max", "expected"),
        [
            ("200000 100000", 2),
            ("150000 100000", 1),  # a fractional quota still allows one process
            ("max 100000", None),
            ("200000 0", None),  # a zero period must not divide by zero
            ("0 100000", None),
            ("", None),
            ("garbage", None),
        ],
    )
    def test_cgroup_v2_quota_is_read(self, tmp_path, cpu_max, expected):
        cpu_max_file = tmp_path / "cpu.max"
        cpu_max_file.write_text(cpu_max)
        real_read_text = Path.read_text

        def fake_read_text(self, *args, **kwargs):
            if str(self) == "/sys/fs/cgroup/cpu.max":
                return real_read_text(cpu_max_file)
            raise FileNotFoundError(str(self))

        with patch.object(Path, "read_text", fake_read_text):
            assert _cgroup_cpu_quota() == expected

    def test_process_cpu_count_returning_none_falls_through(self):
        """os.process_cpu_count() is documented as possibly undeterminable."""
        with (
            patch("testudos.cpus.os.process_cpu_count", return_value=None, create=True),
            patch("testudos.cpus.os.sched_getaffinity", return_value={0, 1, 2}, create=True),
            patch("testudos.cpus._cgroup_cpu_quota", return_value=None),
        ):
            assert default_max_concurrency() == 3

    def test_no_cgroup_files_is_not_an_error(self):
        def missing(self, *args, **kwargs):
            raise FileNotFoundError(str(self))

        with patch.object(Path, "read_text", missing):
            assert _cgroup_cpu_quota() is None

    def test_default_is_one_process_per_cpu(self):
        """Nothing configured means one uv process per usable CPU."""
        with patch("testudos.cpus._usable_cpus", return_value=6):
            assert default_max_concurrency() == 6

    def test_falls_back_when_the_cpu_count_is_unknown(self):
        """Every source can come back empty on some platforms."""
        with patch("testudos.cpus._usable_cpus", return_value=None):
            assert default_max_concurrency() == FALLBACK_MAX_CONCURRENCY

    def test_resolve_prefers_the_first_value_given(self):
        """CLI beats config beats the default."""
        assert resolve_max_concurrency(2, 8) == 2
        assert resolve_max_concurrency(None, 8) == 8
        with patch("testudos.cpus._usable_cpus", return_value=6):
            assert resolve_max_concurrency(None, None) == 6

    async def test_ceiling_bounds_a_plans_versions(self):
        """The limiter bites however many versions the plan has."""
        plan = RunPlan(
            versions=["3.11", "3.12", "3.13", "3.14"],
            test_command="pytest",
            test_args=[],
            max_concurrency=2,
        )

        assert await self._peak_for(plan) == 2

    async def test_plan_ceiling_applies_without_an_injected_limiter(self):
        """A runner on its own still honours the plan's ceiling."""
        plan = RunPlan(
            versions=["3.11", "3.12", "3.13"],
            test_command="pytest",
            test_args=[],
            max_concurrency=1,
        )

        assert await self._peak_for(plan) == 1

    async def test_one_limiter_bounds_several_plans_together(self):
        """Two plans sharing a limiter never exceed it between them.

        This is the workspace case in miniature: each package runs its own
        plan, and only the shared limiter sees both.
        """
        limiter = make_limiter(2)
        plans = [
            RunPlan(
                versions=["3.11", "3.12", "3.13"],
                test_command="pytest",
                test_args=[],
                max_concurrency=99,
            )
            for _ in range(3)
        ]

        in_flight = 0
        peak = 0

        async def fake_run(_plan, version, **_kwargs):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        with patch("testudos.executor.run_single_test_async", fake_run):
            await asyncio.gather(*(run_tests_parallel_async(plan, None, limiter) for plan in plans))

        assert peak == 2

    async def test_sequential_async_takes_the_limiter_too(self):
        """One version at a time is still one process per package."""
        limiter = make_limiter(1)
        plans = [RunPlan(versions=["3.11"], test_command="pytest", test_args=[]) for _ in range(3)]

        in_flight = 0
        peak = 0

        async def fake_run(_plan, version, **_kwargs):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        with patch("testudos.executor.run_single_test_async", fake_run):
            await asyncio.gather(
                *(run_tests_sequential_async(plan, None, limiter) for plan in plans)
            )

        assert peak == 1

    async def test_every_version_still_runs_under_a_tight_ceiling(self):
        """Bounding concurrency must not drop work."""
        plan = RunPlan(
            versions=["3.11", "3.12", "3.13", "3.14"],
            test_command="pytest",
            test_args=[],
            max_concurrency=1,
        )

        async def fake_run(_plan, version, **_kwargs):
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        with patch("testudos.executor.run_single_test_async", fake_run):
            results = await run_tests_parallel_async(plan)

        assert sorted(results) == ["3.11", "3.12", "3.13", "3.14"]
        assert all(r.success for r in results.values())


class TestSingleCommandBuilder:
    """The dry-run preview and the executed command must come from one builder.

    Regression: RunPlan used to re-implement command construction, so the two
    could (and did) drift apart, and a dry-run skipped validation entirely.
    """

    def test_plan_command_args_match_build_test_command(self, tmp_path):
        from testudos.plan import RunPlan

        plan = RunPlan(
            versions=["3.11", "3.12"],
            test_command="pytest",
            test_args=["-v", "--tb=short"],
            working_dir=tmp_path,
            parallel=True,
            max_concurrency=2,
            groups=["test"],
        )

        for version, argv in zip(plan.versions, plan.command_args, strict=True):
            assert argv == build_test_command(
                RunPlan(
                    test_command="pytest",
                    test_args=["-v", "--tb=short"],
                    working_dir=tmp_path,
                    groups=["test"],
                ),
                version,
            )

    def test_displayed_command_is_shell_quoted(self, tmp_path):
        from testudos.plan import RunPlan

        plan = RunPlan(
            versions=["3.11"],
            test_command="pytest",
            test_args=["-k", "slow tests"],
            working_dir=tmp_path,
            parallel=False,
        )
        # A bare join would print `-k slow tests`, which is two arguments.
        assert "'slow tests'" in plan.commands[0]

    def test_plan_rejects_what_execution_would_reject(self, tmp_path):
        from testudos.plan import RunPlan

        with pytest.raises(CommandValidationError):
            RunPlan(
                versions=["3.11"],
                test_command="-c",
                test_args=[],
                working_dir=tmp_path,
                parallel=False,
            )


class TestCommandValidation:
    """What is validated, and what is deliberately not.

    Commands run as an argv list with shell=False and test arguments sit
    after the command name, where uv stops parsing its own flags. Nothing in
    an argument can reach a shell or reconfigure uv, so arguments are passed
    through untouched. Regression: a regex validator rejected every argument
    containing a `$`, and rejected any command containing a space, which broke
    `python -m unittest discover`.
    """

    @pytest.mark.parametrize(
        "arg",
        [
            "--ignore-glob=*$py.class",  # a documented pytest idiom
            "-W",
            "error:.*deprecated$:UserWarning",  # an anchored warning-filter regex
            "not (slow or net)",
            "--deselect=tests/test_x.py::test_y",
            "--rootdir=$PWD",
            "$(whoami)",
            "`whoami`",
            "a && b",
        ],
    )
    def test_arguments_are_passed_through(self, arg, tmp_path):
        """Every argument reaches the command as written."""
        cmd = build_test_command(
            RunPlan(test_command="pytest", test_args=[arg], working_dir=tmp_path), "3.11"
        )

        assert cmd[-1] == arg
        # And it lands after the command name, where uv passes it through.
        assert cmd.index(arg) > cmd.index("pytest")

    def test_command_may_carry_its_own_arguments(self, tmp_path):
        """`python -m unittest discover` no longer has to be split by hand."""
        cmd = build_test_command(
            RunPlan(test_command="python -m unittest discover", working_dir=tmp_path), "3.11"
        )

        assert cmd[-4:] == ["python", "-m", "unittest", "discover"]

    def test_interpreter_is_not_installed_as_a_package(self, tmp_path):
        """Only the program is a package, and an interpreter is always there."""
        cmd = build_test_command(
            RunPlan(test_command="python -m unittest discover", working_dir=tmp_path), "3.11"
        )

        assert "--with" not in cmd

    def test_only_the_program_is_installed(self, tmp_path):
        """A command's arguments are not package names."""
        cmd = build_test_command(
            RunPlan(test_command="pytest --strict-markers", working_dir=tmp_path), "3.11"
        )

        assert cmd[cmd.index("--with") + 1] == "pytest"
        assert "--strict-markers" not in cmd[: cmd.index("--directory")]

    def test_quoted_words_survive_splitting(self, tmp_path):
        """shlex keeps a quoted argument as one word."""
        cmd = build_test_command(
            RunPlan(test_command='pytest -k "slow tests"', working_dir=tmp_path), "3.11"
        )

        assert cmd[-3:] == ["pytest", "-k", "slow tests"]

    @pytest.mark.parametrize("command", ["", "   "])
    def test_empty_command_is_rejected(self, command):
        with pytest.raises(CommandValidationError, match="cannot be empty"):
            validate_test_command(command)

    def test_unbalanced_quotes_are_rejected(self):
        """shlex cannot split it, so say so rather than raising ValueError."""
        with pytest.raises(CommandValidationError, match="could not be parsed"):
            validate_test_command("pytest -k 'unclosed")

    @pytest.mark.parametrize("command", ["-c", "--python=3.9"])
    def test_command_starting_with_a_dash_is_rejected(self, command):
        """uv run would read it as one of its own options, not as the command.

        This is the one command-side input that genuinely misbehaves, and the
        old character-class check let `-c` through.
        """
        with pytest.raises(CommandValidationError, match="uv run"):
            validate_test_command(command)


class TestCoverageTarget:
    """`coverage run` is the interpreter, so it cannot be handed one."""

    def test_module_command_drops_the_interpreter(self, tmp_path):
        """`python -m unittest` must not become `-m python -m unittest`."""
        cmd = build_test_command(
            RunPlan(
                test_command="python -m unittest discover",
                working_dir=tmp_path,
                coverage=True,
            ),
            "3.11",
        )

        assert cmd[-3:] == ["-m", "unittest", "discover"]
        assert "python" not in cmd[cmd.index("coverage") :]

    def test_script_command_drops_the_interpreter(self, tmp_path):
        """A script is run directly, with no -m."""
        cmd = build_test_command(
            RunPlan(test_command="python run_tests.py", working_dir=tmp_path, coverage=True),
            "3.11",
        )

        assert cmd[-1] == "run_tests.py"
        assert cmd[-2] != "-m"

    def test_console_script_is_run_as_a_module(self, tmp_path):
        """The existing pytest shape is unchanged."""
        cmd = build_test_command(
            RunPlan(test_command="pytest", working_dir=tmp_path, coverage=True), "3.11"
        )

        assert cmd[-2:] == ["-m", "pytest"]

    def test_console_script_keeps_its_own_arguments(self, tmp_path):
        cmd = build_test_command(
            RunPlan(test_command="pytest -x", working_dir=tmp_path, coverage=True), "3.11"
        )

        assert cmd[-3:] == ["-m", "pytest", "-x"]


class TestAProgramNamedByPathIsNotInstalled:
    """Regression: `test-command = "./run-tests"` became `--with ./run-tests`.

    uv parses a `--with` value containing a slash as a wheel or sdist path,
    so the documented command failed every run with "Expected path ... to
    end in a supported file extension".
    """

    @pytest.mark.parametrize("program", ["./run-tests", "scripts/test.sh", "/opt/ci/run"])
    def test_no_with_for_a_path(self, tmp_path, program):
        cmd = build_test_command(RunPlan(test_command=program, working_dir=tmp_path), "3.11")

        assert program not in cmd[: cmd.index("--directory")]
        assert cmd[-1] == program

    def test_a_command_name_is_still_installed(self, tmp_path):
        cmd = build_test_command(RunPlan(test_command="pytest", working_dir=tmp_path), "3.11")

        assert cmd[cmd.index("--with") + 1] == "pytest"

    def test_under_coverage_it_is_run_as_a_script(self, tmp_path):
        """`-m ./run-tests` names no module."""
        cmd = build_test_command(
            RunPlan(test_command="./run-tests --fast", working_dir=tmp_path, coverage=True),
            "3.11",
        )

        assert cmd[-2:] == ["./run-tests", "--fast"]
        assert cmd[-3].startswith("--data-file=")


class TestTestDependencies:
    """Extra packages for the isolated environment.

    `uv run --isolated` installs the project and its runtime dependencies
    only, so a suite needing pytest plugins has to name them.
    """

    def test_dependencies_become_with_flags(self, tmp_path):
        cmd = build_test_command(
            RunPlan(test_dependencies=["pytest-asyncio", "pytest-cov>=7"], working_dir=tmp_path),
            "3.11",
        )
        assert cmd.count("--with") == 3  # pytest, plus the two named packages
        assert "pytest-asyncio" in cmd
        assert "pytest-cov>=7" in cmd

    def test_no_dependencies_adds_nothing(self, tmp_path):
        cmd = build_test_command(RunPlan(working_dir=tmp_path), "3.11")
        assert cmd.count("--with") == 1

    @pytest.mark.parametrize(
        "requirement",
        [
            "pytest-asyncio",
            "pytest-cov>=7.0.0",
            "pkg[extra]",
            "pkg==1.2.3",
            "pkg; python_version < '3.11'",
        ],
    )
    def test_accepts_pep508_requirements(self, requirement):
        assert validate_test_dependency(requirement) == requirement

    @pytest.mark.parametrize("requirement", ["", "   ", "pkg`whoami`", "pkg$(id)", "pkg&&ls"])
    def test_rejects_what_is_not_a_requirement(self, requirement):
        """Not because a shell would run it -- this is one argv element and
        never reaches one -- but because uv would reject it too, later and
        less clearly."""
        with pytest.raises(CommandValidationError):
            validate_test_dependency(requirement)

    @pytest.mark.parametrize(
        "requirement",
        [
            # The standard way to install from a monorepo subdirectory, and
            # the standard way to pin a wheel by hash. Both were rejected at
            # plan time, with no workaround, because the character class this
            # replaced omitted `#`.
            "pkg @ git+https://github.com/o/r.git@main#subdirectory=libs/pkg",
            "pkg @ https://example.com/pkg-1.0-py3-none-any.whl#sha256=deadbeef",
            "pkg @ file:///wheels/pkg-1.0-py3-none-any.whl",
        ],
    )
    def test_accepts_direct_references(self, requirement):
        assert validate_test_dependency(requirement) == requirement

    @pytest.mark.parametrize(
        "requirement",
        ["C:\\wheels\\pkg.whl", "./local/wheelhouse/pkg.whl", "~/wheels/pkg.whl", "../sibling"],
    )
    def test_accepts_paths_uv_can_install_from(self, requirement):
        """`--with` takes a wheel or a directory as readily as a name."""
        assert validate_test_dependency(requirement) == requirement

    def test_whitespace_is_stripped_rather_than_forwarded(self, requirement="  pytest-cov  "):
        """The emptiness check stripped and the pattern match did not, so a
        padded value was accepted and passed to uv with its spaces."""
        assert validate_test_dependency(requirement) == "pytest-cov"

    def test_an_option_is_not_a_package(self):
        with pytest.raises(CommandValidationError, match="reads as one of its own options"):
            validate_test_dependency("--index-url=https://evil.example")

    def test_the_message_names_the_value_and_a_good_shape(self):
        with pytest.raises(CommandValidationError) as exc:
            validate_test_dependency("pytest cov")

        assert "pytest cov" in str(exc.value)
        assert "pytest-cov>=7" in str(exc.value)

    def test_cli_with_flag_adds_to_configured_dependencies(self, tmp_path):
        from testudos.config import TestudosConfig
        from testudos.plan import RunOptions

        plan = RunPlan.from_options(
            versions=["3.11"],
            working_dir=tmp_path,
            config=TestudosConfig(test_dependencies=["from-config"]),
            options=RunOptions(test_dependencies=["from-cli"]),
        )
        assert plan.test_dependencies == ["from-config", "from-cli"]


class TestStaleCoverageDataIsCleared:
    """A run's coverage data is its own.

    Regression: `coverage run --data-file=X` only truncates X for a version
    that actually executes, so a fail-fast skipped version left the previous
    run's file in place and the report — which picks data files by existence
    — folded a run-old number into this run's `--coverage-fail-under`
    verdict.
    """

    @staticmethod
    def _plan(tmp_path, **kwargs):
        return RunPlan(
            versions=["3.11", "3.12"],
            test_command="pytest",
            test_args=[],
            working_dir=tmp_path,
            coverage=True,
            **kwargs,
        )

    @staticmethod
    def _stale(tmp_path):
        ensure_coverage_dir(tmp_path)
        for version in ("3.11", "3.12"):
            get_coverage_data_path(tmp_path, version).write_text("stale")
        get_combined_coverage_path(tmp_path).write_text("stale")

    def test_sequential_clears_before_the_first_version_runs(self, tmp_path):
        self._stale(tmp_path)
        seen = {}

        async def record(plan, version, **_kwargs):
            seen[version] = get_coverage_data_path(tmp_path, "3.12").exists()
            return TestResult(version=version, ending=Ending.FAILED, return_code=1)

        with patch("testudos.executor.run_single_test_async", side_effect=record):
            results = run_tests_sequential(self._plan(tmp_path, fail_fast=True))

        # 3.12 was skipped, so nothing rewrote its file: it must be gone.
        assert seen == {"3.11": False}
        assert results["3.12"].skipped is True
        assert not get_coverage_data_path(tmp_path, "3.12").exists()
        assert not get_combined_coverage_path(tmp_path).exists()

    async def test_sequential_async_clears_too(self, tmp_path):
        self._stale(tmp_path)

        with patch(
            "testudos.executor.run_single_test_async",
            new=AsyncMock(
                return_value=TestResult(version="3.11", ending=Ending.FAILED, return_code=1)
            ),
        ):
            await run_tests_sequential_async(self._plan(tmp_path, fail_fast=True))

        assert not get_coverage_data_path(tmp_path, "3.12").exists()

    async def test_parallel_clears_too(self, tmp_path):
        self._stale(tmp_path)

        async def never_runs(plan, version, **_kwargs):
            raise AssertionError("the subprocess should not be reached")

        with patch("testudos.executor.run_single_test_async", side_effect=never_runs):
            await run_tests_parallel_async(self._plan(tmp_path))

        assert not get_coverage_data_path(tmp_path, "3.11").exists()
        assert not get_coverage_data_path(tmp_path, "3.12").exists()

    def test_a_run_without_coverage_leaves_the_data_alone(self, tmp_path):
        self._stale(tmp_path)

        with patch(
            "testudos.executor.run_single_test_async",
            new=AsyncMock(
                return_value=TestResult(version="3.11", ending=Ending.PASSED, return_code=0)
            ),
        ):
            run_tests_sequential(
                RunPlan(
                    versions=["3.11"],
                    test_command="pytest",
                    test_args=[],
                    working_dir=tmp_path,
                    coverage=False,
                )
            )

        assert get_coverage_data_path(tmp_path, "3.11").exists()


class TestUndecodableOutputIsReported:
    """A byte the locale cannot decode is a diagnostic, not a crash.

    Under `LC_ALL=C`, a check mark in a plugin's summary line is enough to
    make strict decoding raise UnicodeDecodeError and take down the whole run,
    losing the versions that had already passed.
    """

    UNDECODABLE = b"collected 3 items\nok \xff\xfe done\n"

    @staticmethod
    def _output(tmp_path, stdout):
        with patch(
            "asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=fake_proc(stdout=stdout)),
        ):
            return run_single_test(
                RunPlan(test_command="pytest", test_args=[], working_dir=tmp_path),
                "3.11",
                capture_output=True,
            )

    def test_the_bytes_are_replaced(self, tmp_path):
        result = self._output(tmp_path, self.UNDECODABLE)

        assert result.success is True
        assert result.output is not None
        assert "collected 3 items" in result.output

    def test_carriage_returns_survive(self, tmp_path):
        """pytest's progress rewrites are kept as written."""
        assert self._output(tmp_path, b"25%\r50%\r100%\n").output == "25%\r50%\r100%\n"


class TestCapturedOutputIsCapped:
    """Unbounded capture is a plausible OOM, so both ends are kept.

    Regression: every byte a suite wrote was accumulated with no cap, held in
    the result until the process exited, and then serialised into the JSON
    payload. Concurrency multiplies it -- a workspace of twenty packages
    across four versions holds eighty of these buffers at once.
    """

    def test_short_output_is_kept_whole(self):
        buf = CappedBuffer(head_limit=10, tail_limit=10)
        buf.extend(b"hello")

        assert buf.text() == "hello"
        assert buf.truncated is False

    def test_a_character_across_the_heads_limit_is_kept_whole(self):
        """Nothing was dropped, so nothing was cut: head and tail are one stream."""
        buf = CappedBuffer(head_limit=2, tail_limit=10)
        buf.extend("aé".encode())

        assert buf.text() == "aé"
        assert buf.truncated is False

    def test_nothing_written_is_none(self):
        assert CappedBuffer().text() is None

    def test_the_head_and_the_tail_survive_the_middle(self):
        buf = CappedBuffer(head_limit=4, tail_limit=4)
        buf.extend(b"HEAD" + b"x" * 100 + b"TAIL")

        text = buf.text()
        assert text is not None
        assert text.startswith("HEAD")
        assert text.endswith("TAIL")
        assert buf.dropped == 100
        assert "elided 100 bytes" in text

    def test_it_caps_across_chunk_boundaries(self):
        """A stream arrives in reads, not in one piece."""
        buf = CappedBuffer(head_limit=4, tail_limit=4)
        for chunk in (b"HE", b"AD", b"junk", b"more junk", b"TAIL"):
            buf.extend(chunk)

        text = buf.text()
        assert text is not None
        assert text.startswith("HEAD")
        assert text.endswith("TAIL")

    def test_memory_is_bounded_by_the_limits(self):
        buf = CappedBuffer(head_limit=1024, tail_limit=1024)
        buf.extend(b"z" * (8 * 1024 * 1024))

        assert len(buf) == 2048

    async def test_the_async_path_caps_as_it_reads(self, tmp_path):
        loud = b"y" * (CAPTURE_HEAD_BYTES + CAPTURE_TAIL_BYTES + 4096)

        with patch(
            "asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=fake_proc(stdout=loud)),
        ):
            result = await run_single_test_async(
                RunPlan(test_command="pytest", test_args=[], working_dir=tmp_path), "3.11"
            )

        assert result.output is not None
        assert result.output_truncated is True
        assert "elided" in result.output

    def test_untruncated_output_says_so(self):
        result = TestResult(version="3.11", ending=Ending.PASSED, return_code=0, output="all of it")

        assert result.output_truncated is False

    def test_truncation_in_stderr_counts_too(self):
        buf = CappedBuffer(head_limit=1, tail_limit=1)
        buf.extend(b"abcdef")
        result = TestResult(version="3.11", ending=Ending.FAILED, return_code=1, error=buf.text())

        assert result.output_truncated is True


class TestConcurrencyHasAFloor:
    """A ceiling below one is a deadlock, not a narrower run.

    ``resolve_max_concurrency`` returned the first value it was given with no
    lower bound, so a caller building ``RunOptions`` in code with
    ``max_concurrency=0`` got an ``asyncio.Semaphore(0)``: one that never
    admits anyone. The run never completed and never spawned a process. A
    negative value raised ValueError from the constructor mid-run rather than
    at plan time. The CLI declares ``min=1`` and the config schema rejects
    anything below 1, but ``RunOptions`` is a public export, so the library
    boundary has to hold on its own.
    """

    @pytest.mark.parametrize("requested", [0, -1, -64])
    def test_a_nonsense_ceiling_becomes_one(self, requested):
        assert resolve_max_concurrency(requested) == 1

    def test_a_sensible_ceiling_is_untouched(self):
        assert resolve_max_concurrency(7) == 7

    def test_the_floor_applies_to_whichever_source_answers(self):
        """Sources are consulted in order; the floor applies to the winner."""
        assert resolve_max_concurrency(None, 0) == 1
        assert resolve_max_concurrency(None, 2) == 2
        assert resolve_max_concurrency(3, 0) == 3

    def test_no_source_at_all_falls_back_to_the_cpu_count(self):
        with patch("testudos.cpus.default_max_concurrency", return_value=5):
            assert resolve_max_concurrency(None, None) == 5

    def test_a_zero_reaches_the_plan_as_one(self, tmp_path):
        from testudos.config import TestudosConfig
        from testudos.plan import RunOptions

        plan = RunPlan.from_options(
            versions=["3.11"],
            working_dir=tmp_path,
            config=TestudosConfig(),
            options=RunOptions(max_concurrency=0),
        )

        assert plan.max_concurrency == 1

    async def test_a_zero_ceiling_still_runs_the_tests(self, tmp_path):
        """A ceiling of zero admits one at a time, rather than none forever."""
        from testudos.config import TestudosConfig
        from testudos.plan import RunOptions

        plan = RunPlan.from_options(
            versions=["3.11", "3.12"],
            working_dir=tmp_path,
            config=TestudosConfig(),
            options=RunOptions(max_concurrency=0, parallel=True),
        )

        async def fake_run(_plan, version, **_kwargs):
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        with patch("testudos.executor.run_single_test_async", fake_run):
            results = await asyncio.wait_for(run_tests_parallel_async(plan), timeout=10)

        assert sorted(results) == ["3.11", "3.12"]


class TestDurationsAreMonotonic:
    """A wall-clock step must not turn a duration negative.

    Measured with `time.time()`, an NTP step or any clock adjustment during a
    long matrix run produces a negative or wildly inflated duration in the
    results table and the JSON payload.
    """

    async def test_a_clock_step_does_not_reach_it(self, tmp_path):
        with (
            patch(
                "asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=fake_proc()),
            ),
            patch("time.time", side_effect=[10_000.0, 6_400.0]),
        ):
            result = await run_single_test_async(
                RunPlan(test_command="pytest", test_args=[], working_dir=tmp_path), "3.11"
            )

        assert result.duration is not None
        assert result.duration >= 0


class TestExecutedVersions:
    """Which versions a results dict says actually ran."""

    def test_skipped_versions_are_excluded_in_planned_order(self):
        results = {
            "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
            "3.12": TestResult(version="3.12", ending=Ending.FAILED, return_code=1),
            "3.13": TestResult(version="3.13", ending=Ending.SKIPPED, return_code=-2),
        }

        assert executed_versions(results) == ["3.11", "3.12"]

    def test_no_results_is_no_versions(self):
        assert executed_versions({}) == []

    def test_a_uv_too_old_for_a_version_ran_nothing(self):
        """uv refused it before it looked at the project: no coverage is due."""
        results = {
            "3.15": TestResult(version="3.15", ending=Ending.SETUP_FAILED, return_code=2),
            "3.16": TestResult(
                "3.16", ending=Ending.SETUP_FAILED, cause=Cause.UV_OUTDATED, return_code=2
            ),
        }

        assert executed_versions(results) == ["3.15"]


class TestOnlyASequentialRunChoosesToCapture:
    """A plan field that meant "maybe" on one path and nothing on two.

    Concurrent runs always pipe -- they would otherwise interleave -- so
    capture is not a property of the plan, which `--dry-run` renders and
    `RunPlan` exports: it is an argument of the sequential path, the one
    that has the choice.
    """

    def test_the_plan_no_longer_carries_it(self):
        assert not hasattr(RunPlan(), "capture_output")

    def test_the_option_still_does(self):
        """It is what the user asked for; the plan is what will happen."""
        from testudos.plan import RunOptions

        assert RunOptions(capture_output=True).capture_output is True

    def test_the_sequential_path_passes_it_through(self, tmp_path):
        seen = {}

        async def record(plan, version, *, slots, capture_output, **_kwargs):
            seen[version] = capture_output
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        plan = RunPlan(versions=["3.11"], test_command="pytest", working_dir=tmp_path)
        with patch("testudos.executor.run_single_test_async", record):
            run_tests_sequential(plan, capture_output=True)

        assert seen == {"3.11": True}

    @pytest.mark.parametrize(
        "takes_it",
        [run_single_test, run_single_test_async, run_tests_sequential, run_tests_sequential_async],
    )
    def test_the_sync_and_async_functions_share_one_default(self, takes_it):
        """Capturing: streaming is the CLI's choice, which it makes explicitly (#436)."""
        import inspect

        assert inspect.signature(takes_it).parameters["capture_output"].default is True

    def test_so_do_the_options(self):
        from testudos.plan import RunOptions

        assert RunOptions().capture_output is True

    def test_the_output_is_captured_unless_a_caller_asks_to_stream(self, tmp_path):
        plan = RunPlan(test_command="pytest", test_args=[], working_dir=tmp_path)
        spawn = AsyncMock(return_value=fake_proc())
        with patch("asyncio.create_subprocess_exec", new=spawn):
            run_single_test(plan, "3.11")
            captured = spawn.call_args.kwargs["stdout"]
            run_single_test(plan, "3.11", capture_output=False)
            streamed = spawn.call_args.kwargs["stdout"]

        assert captured == asyncio.subprocess.PIPE
        assert streamed is None


class TestTheRunnerHandsOnTheCaptureChoice:
    """`run()` and `run_async()` act on `RunOptions.capture_output` alike (#436).

    A caller moving from one to the other gets its output in the same place.
    """

    @staticmethod
    def _seen(tmp_path, *, sync: bool, options: RunOptions | None) -> dict[str, bool]:
        seen: dict[str, bool] = {}

        async def record(plan, version, *, slots, capture_output, **_kwargs):
            seen[version] = capture_output
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n')
        runner = TestRunner(tmp_path, explicit_versions=["3.11"])
        with patch("testudos.executor.run_single_test_async", record):
            if sync:
                runner.run(options)
            else:
                asyncio.run(runner.run_async(options))
        return seen

    @pytest.mark.parametrize("sync", [True, False], ids=["run", "run_async"])
    @pytest.mark.parametrize("capture", [True, False], ids=["capture", "stream"])
    def test_an_explicit_choice_reaches_the_sequential_path(self, tmp_path, sync, capture):
        options = RunOptions(parallel=False, capture_output=capture)

        assert self._seen(tmp_path, sync=sync, options=options) == {"3.11": capture}

    @pytest.mark.parametrize("sync", [True, False], ids=["run", "run_async"])
    def test_both_capture_by_default(self, tmp_path, sync):
        assert self._seen(tmp_path, sync=sync, options=None) == {"3.11": True}


class TestFormatSeconds:
    """`--timeout 300` arrives as 300.0, and was printed that way."""

    @pytest.mark.parametrize(
        ("value", "expected"), [(300.0, "300"), (300, "300"), (0.5, "0.5"), (12.25, "12.25")]
    )
    def test_no_redundant_fraction(self, value, expected):
        assert format_seconds(value) == expected


class TestDependencySelection:
    """Groups, extras and the lockfile reach `uv run` (#209-#211)."""

    def test_flags_follow_the_python_selector(self, tmp_path):
        plan = RunPlan(
            versions=["3.12"],
            working_dir=tmp_path,
            groups=["test"],
            extras=["fast", "speedups"],
            locked=True,
        )

        assert plan.command_args[0][:11] == [
            "uv",
            "run",
            "--isolated",
            "--python=3.12",
            "--locked",
            "--group",
            "test",
            "--extra",
            "fast",
            "--extra",
            "speedups",
        ]

    def test_frozen(self, tmp_path):
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, frozen=True)

        assert "--frozen" in plan.command_args[0]
        assert "--locked" not in plan.command_args[0]

    def test_locked_and_frozen_conflict(self, tmp_path):
        with pytest.raises(CommandValidationError, match="cannot be combined"):
            RunPlan(versions=["3.12"], working_dir=tmp_path, locked=True, frozen=True)

    @pytest.mark.parametrize("name", ["-x", "a b", ""])
    def test_bad_group_names_are_rejected(self, tmp_path, name):
        with pytest.raises(CommandValidationError, match="group"):
            RunPlan(versions=["3.12"], working_dir=tmp_path, groups=[name])

    def test_options_add_to_the_configuration(self, tmp_path):
        config = TestudosConfig(test_groups=["test"], test_extras=["fast"], locked=True)

        plan = RunPlan.from_options(
            ["3.12"],
            tmp_path,
            config,
            RunOptions(groups=["lint", "test"], extras=None, locked=False),
        )

        assert plan.groups == ["test", "lint"]
        assert plan.extras == ["fast"]
        assert plan.locked is False  # --no-locked refuses a configured true


class TestUnpinnedDependencies:
    """--with requirements resolved fresh are named (#210)."""

    def test_open_ranges_and_the_runner_are_unpinned(self, tmp_path):
        plan = RunPlan(
            working_dir=tmp_path,
            test_dependencies=[
                "pytest-asyncio>=1.3",
                "pytest-mock==3.14.0",
                "pkg @ git+https://example.com/pkg.git@v1",
                "./wheels/local-1.0-py3-none-any.whl",
                "plain",
            ],
        )

        assert plan.unpinned_dependencies == ["pytest", "pytest-asyncio>=1.3", "plain"]

    def test_an_interpreter_or_script_is_not_a_dependency(self, tmp_path):
        assert (
            RunPlan(working_dir=tmp_path, test_command="python -m unittest").unpinned_dependencies
            == []
        )
        assert RunPlan(working_dir=tmp_path, test_command="./run-tests").unpinned_dependencies == []

    def test_a_runner_pinned_in_test_dependencies_is_pinned(self, tmp_path):
        """The test command adds a bare `pytest`; `pytest==8.4.2` beside it decides (#379)."""
        plan = RunPlan(working_dir=tmp_path, test_dependencies=["pytest==8.4.2", "plain"])

        assert plan.unpinned_dependencies == ["plain"]

    def test_require_pinned_accepts_a_runner_pinned_in_test_dependencies(self, tmp_path):
        config = TestudosConfig(test_dependencies=["pytest==8.4.2"], require_pinned=True)

        plan = RunPlan.from_options(["3.12"], tmp_path, config, RunOptions())

        assert plan.unpinned_dependencies == []

    LOCK = '[[package]]\nname = "PyTest"\nversion = "8.3.0"\n\n[[package]]\nname = "x"\n'

    def test_what_the_lockfile_pins_is_not_unpinned(self, tmp_path):
        """The environment already has it at its locked version (#307)."""
        (tmp_path / "uv.lock").write_text(self.LOCK)
        plan = RunPlan(working_dir=tmp_path, test_dependencies=["pytest-asyncio"])

        assert plan.unpinned_dependencies == ["pytest-asyncio"]

    def test_a_members_lockfile_is_its_workspaces(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text('[tool.uv.workspace]\nmembers = ["pkg"]\n')
        (tmp_path / "uv.lock").write_text(self.LOCK)
        (tmp_path / "pkg").mkdir()

        assert RunPlan(working_dir=tmp_path / "pkg").unpinned_dependencies == []

    @pytest.mark.parametrize(
        ("requirement", "unpinned"),
        [
            ("pytest>=8", False),
            ("pytest==8.*", False),
            ("PyTest<9", False),
            ("pytest>=9", True),
            ("pytest==9.*", True),
            ("pytest<8", True),
        ],
    )
    def test_the_lock_pins_only_what_admits_its_version(self, tmp_path, requirement, unpinned):
        """uv takes the locked version where it can, and the newest where it cannot (#487)."""
        (tmp_path / "uv.lock").write_text(self.LOCK)
        plan = RunPlan(working_dir=tmp_path, test_dependencies=[requirement])

        assert plan.unpinned_dependencies == ([requirement] if unpinned else [])

    def test_every_version_a_forked_lock_holds_must_be_admitted(self, tmp_path):
        """Which one an environment gets depends on its markers (#487)."""
        (tmp_path / "uv.lock").write_text(
            '[[package]]\nname = "pytest"\nversion = "8.3.5"\n\n'
            '[[package]]\nname = "pytest"\nversion = "9.0.0"\n'
        )
        plan = RunPlan(working_dir=tmp_path, test_dependencies=["pytest>=8", "pytest>=9"])

        assert plan.unpinned_dependencies == ["pytest>=9"]

    def test_a_lock_entry_without_a_version_admits_only_a_bare_name(self, tmp_path):
        """A local project's dynamic version is not in the lock."""
        (tmp_path / "uv.lock").write_text(self.LOCK)
        plan = RunPlan(working_dir=tmp_path, test_dependencies=["x", "x>=1"])

        assert plan.unpinned_dependencies == ["x>=1"]

    @pytest.mark.parametrize(
        ("requirement", "unpinned"),
        [
            ("pytest==8.*", True),
            ("pytest==8.4.*,!=8.4.1", True),
            ("pytest==8.4.2", False),
            ("pytest===8.4.2", False),
            ("pytest==8.*,==8.4.2", False),
        ],
    )
    def test_a_wildcard_is_a_range(self, tmp_path, requirement, unpinned):
        """`==8.*` takes the newest 8 on the day; `==8.4.2` pins the bare runner too (#487)."""
        plan = RunPlan(working_dir=tmp_path, test_dependencies=[requirement])

        assert plan.unpinned_dependencies == (["pytest", requirement] if unpinned else [])

    @pytest.mark.parametrize(
        ("versions", "unpinned"),
        [
            (["3.11"], []),
            (["3.12"], ["pytest", "pytest==9.*"]),
            (["3.11", "3.12"], ["pytest", "pytest==9.*"]),
        ],
        ids=" ".join,
    )
    def test_a_pin_counts_only_where_its_marker_applies(self, tmp_path, versions, unpinned):
        """uv skips the pin on 3.12, so nothing there decides the wildcard (#487)."""
        plan = RunPlan(
            versions=versions,
            working_dir=tmp_path,
            test_dependencies=["pytest==8.3.5; python_version < '3.12'", "pytest==9.*"],
        )

        assert plan.unpinned_dependencies == unpinned

    @pytest.mark.parametrize(
        ("versions", "applies"),
        [(["3.12"], False), (["3.13"], True), (["3.12", "3.13"], True)],
        ids=["3.12", "3.13", "both"],
    )
    def test_a_requirement_counts_only_where_its_marker_applies(self, tmp_path, versions, applies):
        """uv skips it on 3.12, and takes the locked pytest (#487)."""
        (tmp_path / "uv.lock").write_text(self.LOCK)
        requirement = "pytest>=9; python_version >= '3.13'"
        plan = RunPlan(versions=versions, working_dir=tmp_path, test_dependencies=[requirement])

        assert plan.unpinned_dependencies == ([requirement] if applies else [])

    @pytest.mark.parametrize(
        ("version", "requires_python", "applies"),
        [
            ("3.12.3", None, False),
            ("3.12.4", None, True),
            ("3.12", None, True),
            ("3.12", "<3.12.4", False),
            ("3.11", None, False),
        ],
    )
    def test_a_cycle_stands_for_every_release_uv_can_pick(
        self, tmp_path, version, requires_python, applies
    ):
        requirement = "pytest-mock>=3; python_full_version >= '3.12.4'"
        plan = RunPlan(
            versions=[version],
            working_dir=tmp_path,
            test_command="python -m pytest",
            test_dependencies=[requirement],
            requires_python=requires_python,
        )

        assert plan.unpinned_dependencies == ([requirement] if applies else [])

    def test_pins_that_split_a_cycle_between_them_cover_it(self, tmp_path):
        plan = RunPlan(
            versions=["3.12"],
            working_dir=tmp_path,
            test_dependencies=[
                "pytest==8.3.5; python_full_version < '3.12.4'",
                "pytest==9.0.0; python_full_version >= '3.12.4'",
            ],
        )

        assert plan.unpinned_dependencies == []

    @pytest.mark.parametrize("version", ["pypy3.11", "pypy3.11.17"])
    def test_a_pypy_release_is_independent_of_its_python_version(self, tmp_path, version):
        requirement = "pytest==9.*; implementation_version >= '7'"
        options = RunOptions(test_dependencies=[requirement])
        config = TestudosConfig(test_command="python -m pytest", require_pinned=True)
        with pytest.raises(CommandValidationError, match="pytest==9"):
            RunPlan.from_options([version], tmp_path, config, options)

        assert RunPlan.from_options(["3.11"], tmp_path, config, options).unpinned_dependencies == []

    def test_an_unknown_pypy_pin_cannot_cover_an_open_requirement(self, tmp_path):
        plan = RunPlan(
            versions=["pypy3.11"],
            working_dir=tmp_path,
            test_dependencies=["pytest==8.3.5; implementation_version < '7'", "pytest==9.*"],
        )
        assert plan.unpinned_dependencies == ["pytest", "pytest==9.*"]

    def test_a_pypy_lock_must_cover_each_possible_implementation_release(self, tmp_path):
        (tmp_path / "uv.lock").write_text(
            """[[package]]
name = "pytest"
version = "9.0.0"
resolution-markers = ["implementation_version < '7'"]
[[package]]
name = "pytest"
version = "8.3.5"
resolution-markers = ["implementation_version >= '7'"]
"""
        )
        plan = RunPlan(versions=["pypy3.11"], working_dir=tmp_path, test_dependencies=["pytest>=9"])
        assert plan.unpinned_dependencies == ["pytest>=9"]
        assert RunPlan(versions=["pypy3.11"], working_dir=tmp_path).unpinned_dependencies == []

    def test_the_marker_is_evaluated_for_the_requested_implementation(self, tmp_path):
        requirement = "pytest-mock; platform_python_implementation == 'PyPy'"
        fields = {"working_dir": tmp_path, "test_dependencies": ["pytest==9.0.0", requirement]}

        assert RunPlan(versions=["pypy3.11"], **fields).unpinned_dependencies == [requirement]
        assert RunPlan(versions=["3.11"], **fields).unpinned_dependencies == []

    @pytest.mark.parametrize(
        ("version", "requirement", "unpinned"),
        [
            ("3.12", "pytest>=9", False),
            ("3.11", "pytest>=9", True),
            ("3.12", "pytest<9", True),
            ("3.11", "pytest<9", False),
        ],
    )
    def test_a_forked_lock_pins_each_version_to_its_own_entry(
        self, tmp_path, version, requirement, unpinned
    ):
        (tmp_path / "uv.lock").write_text(
            '[[package]]\nname = "pytest"\nversion = "8.3.5"\n'
            "resolution-markers = [\"python_full_version < '3.12'\"]\n\n"
            '[[package]]\nname = "pytest"\nversion = "9.0.0"\n'
            "resolution-markers = [\"python_full_version >= '3.12'\"]\n"
        )
        plan = RunPlan(versions=[version], working_dir=tmp_path, test_dependencies=[requirement])

        assert plan.unpinned_dependencies == ([requirement] if unpinned else [])

    def test_an_unreadable_lockfile_pins_nothing(self, tmp_path):
        (tmp_path / "uv.lock").write_text("not [ toml")
        assert RunPlan(working_dir=tmp_path).unpinned_dependencies == ["pytest"]


class TestRequirePinned:
    """A policy can refuse requirements resolved outside the lockfile (#307)."""

    def test_the_configuration_refuses_unpinned_requirements(self, tmp_path):
        config = TestudosConfig(require_pinned=True, test_dependencies=["pytest-mock"])

        with pytest.raises(CommandValidationError, match="pytest, pytest-mock") as raised:
            RunPlan.from_options(["3.12"], tmp_path, config, RunOptions())
        assert "test-groups" in str(raised.value)

    def test_the_command_line_can_refuse_a_configured_true(self, tmp_path):
        config = TestudosConfig(require_pinned=True)
        RunPlan.from_options(["3.12"], tmp_path, config, RunOptions(require_pinned=False))

    def test_the_command_line_can_ask_for_it(self, tmp_path):
        with pytest.raises(CommandValidationError, match="require-pinned"):
            RunPlan.from_options(
                ["3.12"], tmp_path, TestudosConfig(), RunOptions(require_pinned=True)
            )

    @pytest.mark.parametrize("requirement", ["pytest>=9", "pytest==9.*"])
    def test_a_requirement_the_lock_does_not_admit_is_refused(self, tmp_path, requirement):
        """Locked at 8, it would resolve to the newest 9 on every run (#487)."""
        (tmp_path / "uv.lock").write_text('[[package]]\nname = "pytest"\nversion = "8.3.5"\n')

        with pytest.raises(CommandValidationError, match=re.escape(requirement)):
            RunPlan.from_options(
                ["3.12"],
                tmp_path,
                TestudosConfig(require_pinned=True),
                RunOptions(test_dependencies=[requirement]),
            )

    def test_only_what_applies_to_a_tested_version_is_refused(self, tmp_path):
        (tmp_path / "uv.lock").write_text('[[package]]\nname = "pytest"\nversion = "8.3.5"\n')
        config = TestudosConfig(
            require_pinned=True, test_dependencies=["pytest>=9; python_version >= '3.13'"]
        )

        plan = RunPlan.from_options(["3.12"], tmp_path, config, RunOptions())
        assert plan.unpinned_dependencies == []
        with pytest.raises(CommandValidationError, match="pytest>=9"):
            RunPlan.from_options(["3.12", "3.13"], tmp_path, config, RunOptions())

    def test_pinned_and_locked_requirements_pass(self, tmp_path):
        (tmp_path / "uv.lock").write_text('[[package]]\nname = "pytest"\nversion = "8"\n')
        config = TestudosConfig(require_pinned=True, test_dependencies=["pytest-mock==3.14"])

        plan = RunPlan.from_options(["3.12"], tmp_path, config, RunOptions())

        assert plan.unpinned_dependencies == []


class TestResolution:
    """Dependency versions other than the lock's, and published metadata (#303, #305)."""

    def test_the_default_is_the_lock(self, tmp_path):
        plan = RunPlan.from_options(["3.12"], tmp_path, TestudosConfig(), RunOptions())
        assert plan.resolution == "locked" and "--resolution" not in plan.command_args[0]

    @pytest.mark.parametrize("resolution", ["highest", "lowest-direct"])
    def test_a_fresh_resolution_upgrades_past_the_lock(self, tmp_path, resolution):
        plan = RunPlan.from_options(
            ["3.12"], tmp_path, TestudosConfig(), RunOptions(resolution=resolution)
        )

        argv = plan.command_args[0]
        i = argv.index("--resolution")
        assert argv[i - 1] == "--upgrade" and argv[i + 1] == resolution
        online = [arg for arg in argv if arg != "--offline"]
        assert (
            plan.setup_command_for("3.12")[: online.index("--with")]
            == online[: online.index("--with")]
        ), "setup builds the same environment"

    def test_no_sources(self, tmp_path):
        plan = RunPlan.from_options(
            ["3.12"], tmp_path, TestudosConfig(no_sources=True), RunOptions()
        )
        assert "--no-sources" in plan.command_args[0]
        no = RunPlan.from_options(
            ["3.12"], tmp_path, TestudosConfig(no_sources=True), RunOptions(no_sources=False)
        )
        assert "--no-sources" not in no.command_args[0]

    @pytest.mark.parametrize(
        "options", [RunOptions(resolution="highest"), RunOptions(no_sources=True)]
    )
    def test_a_configured_lock_gives_way(self, tmp_path, options):
        config = TestudosConfig(locked=True, frozen=False)

        plan = RunPlan.from_options(["3.12"], tmp_path, config, options)

        assert not plan.locked and "--locked" not in plan.command_args[0]

    def test_a_configured_frozen_gives_way_too(self, tmp_path):
        """--frozen would install the lock and ignore --resolution, in silence."""
        plan = RunPlan.from_options(
            ["3.12"], tmp_path, TestudosConfig(frozen=True), RunOptions(resolution="highest")
        )
        assert not plan.frozen and "--frozen" not in plan.command_args[0]

    @pytest.mark.parametrize(
        "options",
        [
            RunOptions(resolution="lowest-direct", locked=True),
            RunOptions(resolution="highest", frozen=True),
            RunOptions(no_sources=True, locked=True),
        ],
    )
    def test_asking_for_the_lock_as_well_is_an_error(self, tmp_path, options):
        with pytest.raises(CommandValidationError, match="outside uv.lock"):
            RunPlan.from_options(["3.12"], tmp_path, TestudosConfig(), options)

    def test_a_plan_built_directly_is_checked(self, tmp_path):
        with pytest.raises(CommandValidationError, match="Invalid resolution"):
            RunPlan(working_dir=tmp_path, versions=["3.12"], resolution="newest")
        with pytest.raises(CommandValidationError, match="--locked or --frozen"):
            RunPlan(working_dir=tmp_path, versions=["3.12"], resolution="highest", locked=True)

    def test_an_invalid_configured_resolution_is_refused(self, tmp_path):
        from testudos.config import ConfigValidationError

        (tmp_path / "pyproject.toml").write_text('[tool.testudos]\nresolution = "newest"\n')
        with pytest.raises(ConfigValidationError, match="resolution"):
            TestudosConfig.from_pyproject(tmp_path / "pyproject.toml")

    def test_a_fresh_resolution_unpins_what_the_lock_pinned(self, tmp_path):
        (tmp_path / "uv.lock").write_text('[[package]]\nname = "pytest"\nversion = "8"\n')

        assert RunPlan(working_dir=tmp_path).unpinned_dependencies == []
        assert RunPlan(working_dir=tmp_path, resolution="highest").unpinned_dependencies == [
            "pytest"
        ]


class TestUnboundedUnderLowestDirect:
    """lowest-direct would install a requirement with no floor at its first release (#303)."""

    def test_an_unbounded_runner_is_named(self, tmp_path):
        plan = RunPlan(working_dir=tmp_path, resolution="lowest-direct", test_dependencies=["mock"])
        assert plan.unbounded_requirements == ["pytest", "mock"]

    def test_a_floor_anywhere_the_environment_installs_counts(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "x"\noptional-dependencies = { test = ["mock>=5"] }\n'
            '[dependency-groups]\ndev = ["pytest>=8"]\n'
        )
        plan = RunPlan(
            working_dir=tmp_path,
            resolution="lowest-direct",
            test_dependencies=["mock", "rich>=13", "./wheel.whl"],
            extras=["test"],
        )
        assert plan.unbounded_requirements == []

    def test_only_lowest_direct_cares(self, tmp_path):
        assert RunPlan(working_dir=tmp_path, resolution="highest").unbounded_requirements == []


class TestTheInstalledPackage:
    """--no-editable installs the project as a built wheel (#304)."""

    def test_editable_is_the_default(self, tmp_path):
        plan = RunPlan.from_options(["3.12"], tmp_path, TestudosConfig(), RunOptions())
        assert plan.editable and "--no-editable" not in plan.command_args[0]

    def test_the_configuration_or_the_command_line_turns_it_off(self, tmp_path):
        config = TestudosConfig(editable=False)

        plan = RunPlan.from_options(["3.12"], tmp_path, config, RunOptions())
        assert "--no-editable" in plan.command_args[0]
        assert "--no-editable" in plan.setup_command_for("3.12")
        back = RunPlan.from_options(["3.12"], tmp_path, config, RunOptions(editable=True))
        assert "--no-editable" not in back.command_args[0]

    @staticmethod
    def _refreshed(command: list[str]) -> list[str]:
        return [command[i + 1] for i, arg in enumerate(command) if arg == "--refresh-package"]

    def test_the_wheel_is_rebuilt_wherever_uv_may_build(self, tmp_path):
        """uv keeps a local project's wheel until pyproject.toml changes (#370)."""
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "pkg"\nversion = "0"\n')

        plan = RunPlan.from_options(
            ["3.12"], tmp_path, TestudosConfig(), RunOptions(editable=False, setup=True)
        )

        assert self._refreshed(plan.setup_command_for("3.12")) == ["pkg"]
        # Offline, the check and the tests reuse what setup built.
        assert self._refreshed(plan.command_for("3.12")) == []
        assert self._refreshed(plan.offline_check_command_for("3.12")) == []
        assert self._refreshed(plan.online_command_for("3.12")) == ["pkg"]

    def test_without_a_setup_the_test_command_rebuilds(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "pkg"\nversion = "0"\n')

        plan = RunPlan.from_options(
            ["3.12"], tmp_path, TestudosConfig(), RunOptions(editable=False, setup=False)
        )

        assert self._refreshed(plan.command_for("3.12")) == ["pkg"]

    def test_every_member_of_a_uv_workspace_is_rebuilt(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text('[tool.uv.workspace]\nmembers = ["libs/*"]\n')
        for name in ("core", "app"):
            (tmp_path / "libs" / name).mkdir(parents=True)
            (tmp_path / "libs" / name / "pyproject.toml").write_text(
                f'[project]\nname = "{name}"\nversion = "0"\n'
            )

        plan = RunPlan.from_options(
            ["3.12"], tmp_path / "libs" / "app", TestudosConfig(), RunOptions(editable=False)
        )

        assert self._refreshed(plan.setup_command_for("3.12")) == ["app", "core"]

    def test_an_editable_install_is_not_rebuilt(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "pkg"\nversion = "0"\n')

        plan = RunPlan.from_options(["3.12"], tmp_path, TestudosConfig(), RunOptions())

        assert self._refreshed(plan.setup_command_for("3.12")) == []

    def test_the_working_directory_stays_off_sys_path(self, monkeypatch):
        """`coverage run -m pytest` would import a root-level package's source (#370)."""
        monkeypatch.delenv("PYTHONSAFEPATH", raising=False)

        assert testudos_executor._child_environment(1, safe_path=True)["PYTHONSAFEPATH"] == "1"
        assert "PYTHONSAFEPATH" not in testudos_executor._child_environment(1)

    def test_a_safe_path_the_user_set_is_left_alone(self, monkeypatch):
        monkeypatch.setenv("PYTHONSAFEPATH", "")

        assert testudos_executor._child_environment(1, safe_path=True)["PYTHONSAFEPATH"] == ""

    @pytest.mark.parametrize(
        ("test_command", "coverage", "expected"),
        [
            ("pytest", False, False),
            ("pytest", True, True),
            ("python -m pytest", False, True),
            ("python -m unittest", True, True),
            ("python -u -m pytest", False, True),
            ("python -c 'import pkg'", False, True),
            ("python check.py", False, True),
            ("python check.py", True, True),
            ("python -W error -X dev check.py", False, True),
            ("python -P check.py", False, False),
            ("python -Im pytest", False, False),
            ("python tools/check.py", False, False),
            ("python tools/check.py", True, False),
            ("python tools", False, False),
            ("./check.py", False, True),
            ("./run-tests", False, True),
            ("./run-tests", True, True),
            ("tools/check.py", False, False),
            ("./shell-tests", False, False),
            ("./missing", False, False),
        ],
    )
    def test_only_a_command_that_imports_the_source_tree_needs_it(
        self, tmp_path, test_command, coverage, expected
    ):
        """The variable reaches every process the suite starts, scripts included (#408).

        A script puts its own directory first, which here is the source tree
        only at the project root (#488).
        """
        (tmp_path / "pkg").mkdir()
        (tmp_path / "tools").mkdir()
        for name, text in {
            "pkg/__init__.py": "",
            "check.py": "",
            "tools/check.py": "",
            "run-tests": "#!/usr/bin/env python3\n",
            "shell-tests": "#!/bin/sh\n",
        }.items():
            (tmp_path / name).write_text(text)
        plan = RunPlan(working_dir=tmp_path, test_command=test_command, coverage=coverage)

        assert imports_the_source_tree(plan) is expected

    @pytest.mark.parametrize(
        ("package", "script", "expected"),
        [
            ("src/pkg", "check.py", False),
            ("src/pkg", "src/check.py", True),
            ("src/pkg", "tools/check.py", False),
            ("pkg", "check.py", True),
            ("pkg", "pkg/check.py", False),
            ("namespace/pkg", "check.py", True),
            (None, "check.py", True),
        ],
    )
    def test_where_a_script_finds_the_source_is_the_layouts(
        self, tmp_path, package, script, expected
    ):
        """In a src layout, a root script imports its neighbours and not the package (#488)."""
        if package is not None:
            (tmp_path / package).mkdir(parents=True)
            (tmp_path / package / "__init__.py").write_text("")
        (tmp_path / script).parent.mkdir(exist_ok=True)
        (tmp_path / script).write_text("")
        plan = RunPlan(working_dir=tmp_path, test_command=f"python {script}")

        assert imports_the_source_tree(plan) is expected

    @pytest.mark.parametrize(
        ("name", "files", "expected"),
        [
            ("example", ["example/__init__.py", "src/foo.c"], True),
            ("my-example", ["my_example/__init__.py", "src/lib.rs"], True),
            ("example", ["example.py", "src/foo.c"], True),
            ("other-name", ["example/__init__.py", "src/foo.c"], True),
            # Python under src/ as well: the project's own package is at the root.
            ("example", ["example/__init__.py", "src/build_ffi.py"], True),
            ("ns.example", ["ns/example/__init__.py", "src/build_ffi.py"], True),
            # Genuine src layouts: what is at the root is the script's neighbours.
            ("example", ["src/example/__init__.py"], False),
            ("example", ["src/example/__init__.py", "helper.py", "helpers/__init__.py"], False),
            ("example", ["src/example/__init__.py", "src/example/_ext.c"], False),
            ("example", ["src/example/__init__.py", "example/demo.py"], False),
        ],
    )
    def test_a_package_beside_an_unrelated_src_directory(self, tmp_path, name, files, expected):
        """A `src/` of C or Rust does not make a src layout (#488)."""
        (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "0"\n')
        for file in [*files, "check.py"]:
            (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / file).write_text("")
        plan = RunPlan(working_dir=tmp_path, test_command="python check.py")

        assert imports_the_source_tree(plan) is expected

    def test_a_script_named_in_the_test_arguments_counts(self, tmp_path):
        plan = RunPlan(working_dir=tmp_path, test_command="python", test_args=["check.py"])

        assert imports_the_source_tree(plan)
        assert not imports_the_source_tree(RunPlan(working_dir=tmp_path, test_command="python"))

    def test_a_link_counts_as_the_script_it_names(self, tmp_path):
        """Python puts the real file's directory on the path."""
        (tmp_path / "tools").mkdir()
        (tmp_path / "tools" / "check.py").write_text("")
        (tmp_path / "check.py").symlink_to("tools/check.py")
        plan = RunPlan(working_dir=tmp_path, test_command="python check.py")

        assert not imports_the_source_tree(plan)

    @pytest.mark.parametrize("editable", [True, False])
    async def test_coverage_measures_import_names(self, tmp_path, editable):
        from testudos.executor import _prepare_coverage_async

        (tmp_path / "src" / "pkg").mkdir(parents=True)
        (tmp_path / "src" / "pkg" / "__init__.py").write_text("")
        plan = RunPlan(working_dir=tmp_path, versions=["3.12"], coverage=True, editable=editable)

        await _prepare_coverage_async(plan)

        text = run_config_path(tmp_path).read_text()
        assert "source = \n\tsrc\n" in text
        assert ("source_pkgs = \n\tpkg\n" in text) is not editable, "by name when installed"


class TestUvVersion:
    """An old uv is named as the problem, not reported as the project's (#308)."""

    @pytest.mark.parametrize(
        ("printed", "expected"),
        [
            ("uv 0.13.4 (x86_64-unknown-linux-gnu)", None),
            ("uv 0.13.0", None),
            ("uv 0.12.4 (abc123 2026-10-01)", True),
            (None, True),
            ("not a version", False),
        ],
    )
    def test_the_verdict(self, printed, expected):
        from testudos.executor import uv_version_problem

        with patch("testudos.executor.tools.uv_version_output", return_value=printed):
            problem = uv_version_problem()

        if expected is None:
            assert problem is None
        else:
            assert problem is not None and problem[1] is expected

    def test_too_old_says_what_to_do(self):
        from testudos.executor import uv_version_problem

        with patch("testudos.executor.tools.uv_version_output", return_value="uv 0.4.0"):
            message, _ = uv_version_problem() or ("", False)
        assert "0.4.0" in message and "0.13.0" in message and "uv self update" in message

    def test_a_missing_uv_is_said_in_the_callers_terms(self):
        from testudos.executor import UV_MISSING_MESSAGE, uv_version_problem

        with patch("testudos.executor.tools.uv_version_output", return_value=None):
            assert uv_version_problem() == (UV_MISSING_MESSAGE, True)
            assert uv_version_problem(missing="no coverage") == ("no coverage", True)

    def test_ci_runs_the_smoke_project_at_the_floor(self):
        """Every other workflow runs the newest uv; this leg is all that tests the floor."""
        from testudos.executor import MIN_UV_VERSION

        workflow = Path(__file__).parent.parent / ".github" / "workflows" / "install-check.yml"
        pinned = re.findall(r'^\s*version:\s*"([^"]+)"', workflow.read_text(), re.MULTILINE)

        assert pinned == [str(MIN_UV_VERSION)]


def _listing(*entries):
    """`uv python list --output-format json` output, one entry per (implementation,
    version, variant, installed)."""
    return json.dumps(
        [
            {
                "key": f"{impl}-{version}-linux-x86_64-gnu",
                "version": version,
                "path": f"/usr/bin/python{version}" if installed else None,
                "variant": variant,
                "implementation": impl,
            }
            for impl, version, variant, installed in entries
        ]
    )


# What uv 0.13.0 lists, trimmed: its newest downloads, and an installed 3.12.
UV_0_13_0_PYTHONS = _listing(
    ("cpython", "3.15.0", "default", False),
    ("cpython", "3.15.0", "freethreaded", False),
    ("cpython", "3.14.8", "default", False),
    ("cpython", "3.13.16", "freethreaded", False),
    ("cpython", "3.12.15", "default", False),
    ("cpython", "3.12.3", "default", True),
    ("cpython", "3.8.20", "default", False),
    ("cpython", "3.15.0", "debug", False),
    ("pypy", "3.12.14", "default", False),
    ("graalpy", "3.13.0", "default", False),
)


class TestUvOutdated:
    """A Python released after the uv in use is uv's to fix, not the project's."""

    # What uv 0.13.0 and 0.13.4 print alike when the request is not among the
    # downloads they embed: `uv run --isolated --python 3.99 python -c 1`.
    HINT = (
        "hint: uv embeds available Python downloads and may require an update to install "
        "new versions. Consider retrying on a newer version of uv."
    )
    ERROR = (
        "error: No interpreter found for Python {} in virtual environments, managed "
        "installations, or search path"
    )

    @classmethod
    def _failing_setup(cls, version, stderr=None):
        """A `_run_process_async` whose setup of ``version`` fails as uv's does,
        and whose `uv python list` prints what uv 0.13.0 does."""
        if stderr is None:
            stderr = f"{cls.ERROR.format(version)}\n\n{cls.HINT}\n"

        async def run(cmd, cwd, timeout, **_kwargs):
            if cmd == testudos_executor._PYTHON_LIST_COMMAND:
                return _Outcome(0, UV_0_13_0_PYTHONS, "", 0.01)
            if any(arg.startswith(f"--python={version}") for arg in cmd):
                return _Outcome(2, None, stderr, 0.1)
            return _Outcome(0, "3.12.1\n", "", 0.1)

        return patch("testudos.executor._run_process_async", new=AsyncMock(side_effect=run))

    def _setup(self, tmp_path, version, stderr=None, **plan):
        plan = RunPlan(versions=[version], working_dir=tmp_path, setup=True, **plan)
        with self._failing_setup(version, stderr):
            return run_tests_sequential(plan)[version]

    @pytest.mark.parametrize(
        "error",
        [
            # UV_PYTHON_PREFERENCE=only-managed
            "No interpreter found for Python 3.16 in virtual environments or managed installations",
            # uv's default preference
            "No interpreter found for Python 3.16 in virtual environments, managed "
            "installations, or search path",
            # A cycle requires-python narrows
            "No interpreter found for Python ==3.16.*, >=3.16.1 in virtual environments, "
            "managed installations, or search path",
        ],
    )
    def test_both_wordings_are_recognised(self, tmp_path, error):
        result = self._setup(tmp_path, "3.16", f"error: {error}\n\n{self.HINT}\n")

        assert result.uv_outdated and result.setup_failed and result.failed
        first = (result.error or "").splitlines()[0]
        assert "uv 0.13.4" in first and "Python 3.16" in first and "uv self update" in first
        assert "the newest it can download is 3.15.0" in first
        assert self.HINT in (result.error or ""), "what uv said is kept"

    @pytest.mark.parametrize(
        ("version", "newest"),
        [("3.16t", "3.15.0t"), ("pypy3.13", "pypy3.12.14"), ("3.16rc1", "3.15.0")],
    )
    def test_a_build_is_measured_against_its_own_downloads(self, tmp_path, version, newest):
        result = self._setup(tmp_path, version)

        assert result.uv_outdated
        assert f"the newest it can download is {newest}." in (result.error or "")

    def test_a_patch_release_past_them_is_not_said_to_exist(self, tmp_path):
        first = (self._setup(tmp_path, "3.16.1").error or "").splitlines()[0]

        assert first.startswith(
            "Setup failed: uv 0.13.4 has no download for Python 3.16.1; "
            "the newest it can download is 3.15.0."
        )
        assert "3.16.1 was" not in first and "3.16.1 is" not in first

    def test_a_hint_wrapped_across_lines_still_matches(self, tmp_path):
        wrapped = self.HINT.replace(" may require", "\n  may require")

        result = self._setup(tmp_path, "3.16", f"error: No interpreter found\n{wrapped}\n")

        assert result.uv_outdated

    @pytest.mark.parametrize(
        "version",
        [
            # Older than every download: a newer uv has fewer, not more.
            "3.7",
            "pypy3.7",
            # A patch of a cycle uv has: whether it exists cannot be told.
            "3.12.99",
            "3.15.99",
            # A free-threaded build of a cycle that has none.
            "3.12t",
        ],
    )
    def test_uv_says_the_same_of_pythons_no_newer_uv_has(self, tmp_path, version):
        result = self._setup(tmp_path, version)

        assert result.setup_failed and not result.uv_outdated
        assert (result.error or "").startswith("Setup failed: uv could not provide")

    @pytest.mark.parametrize(
        "listing",
        [
            # Downloads off, or only-system: uv lists none.
            _listing(("cpython", "3.12.3", "default", True)),
            # An interpreter of that cycle is installed.
            _listing(
                ("cpython", "3.15.0", "default", False), ("cpython", "3.16.2", "default", True)
            ),
            # Something other than the listing expected.
            "not json",
            '{"version": "3.15.0"}',
        ],
        ids=["no-downloads", "installed", "unreadable", "not-a-list"],
    )
    def test_only_a_listing_that_agrees_marks_it(self, tmp_path, listing):
        async def run(cmd, cwd, timeout, **_kwargs):
            if cmd == testudos_executor._PYTHON_LIST_COMMAND:
                return _Outcome(0, listing, "", 0.01)
            return _Outcome(2, None, f"{self.ERROR.format('3.16')}\n\n{self.HINT}\n", 0.1)

        plan = RunPlan(versions=["3.16"], working_dir=tmp_path, setup=True)
        with patch("testudos.executor._run_process_async", new=AsyncMock(side_effect=run)):
            result = run_tests_sequential(plan)["3.16"]

        assert result.setup_failed and not result.uv_outdated

    def test_a_listing_that_fails_marks_nothing(self, tmp_path):
        async def run(cmd, cwd, timeout, **_kwargs):
            if cmd == testudos_executor._PYTHON_LIST_COMMAND:
                return _Outcome(2, UV_0_13_0_PYTHONS, "error: unexpected argument", 0.01)
            return _Outcome(2, None, f"{self.ERROR.format('3.16')}\n\n{self.HINT}\n", 0.1)

        plan = RunPlan(versions=["3.16"], working_dir=tmp_path, setup=True)
        with patch("testudos.executor._run_process_async", new=AsyncMock(side_effect=run)):
            assert not run_tests_sequential(plan)["3.16"].uv_outdated

    @pytest.mark.parametrize("first", ["raises", "exits 2", "times out"])
    async def test_a_read_that_failed_is_read_again(self, tmp_path, first):
        """The listing only refines a setup failure: one that failed is no answer
        to keep, and the next version to ask reads it again."""
        reads = 0

        async def run(cmd, cwd, timeout, **_kwargs):
            nonlocal reads
            if cmd == testudos_executor._PYTHON_LIST_COMMAND:
                reads += 1
                if reads > 1:
                    return _Outcome(0, UV_0_13_0_PYTHONS, "", 0.01)
                if first == "raises":
                    raise OSError("the pipe closed")
                if first == "times out":
                    return _Outcome(-1, None, None, 10.0, timed_out=True)
                return _Outcome(2, None, "error: unexpected argument", 0.01)
            return _Outcome(2, None, f"{self.ERROR.format('3.16')}\n\n{self.HINT}\n", 0.1)

        plan = RunPlan(versions=["3.16"], working_dir=tmp_path, setup=True)
        with patch("testudos.executor._run_process_async", new=AsyncMock(side_effect=run)):
            before = await run_single_test_async(plan, "3.16")
            after = await run_single_test_async(plan, "3.16")

        # Without the listing, the setup failure stands as uv reported it.
        assert before.setup_failed and not before.uv_outdated
        assert (before.error or "").startswith("Setup failed: uv could not provide")
        assert after.uv_outdated
        assert reads == 2

    async def test_versions_waiting_on_a_read_that_raised_keep_their_failures(self, tmp_path):
        reads = 0

        async def run(cmd, cwd, timeout, **_kwargs):
            nonlocal reads
            if cmd == testudos_executor._PYTHON_LIST_COMMAND:
                reads += 1
                await asyncio.sleep(0.05)
                raise OSError("the pipe closed")
            return _Outcome(2, None, f"{self.ERROR.format('3.16')}\n\n{self.HINT}\n", 0.1)

        plan = RunPlan(versions=["3.16", "3.16t"], working_dir=tmp_path, setup=True)
        with patch("testudos.executor._run_process_async", new=AsyncMock(side_effect=run)):
            results = await run_tests_parallel_async(plan)

        assert reads == 1, "both waited on the one read"
        assert all(r.setup_failed and r.cause is None for r in results.values())

    @pytest.mark.parametrize(
        "stderr",
        [
            # Downloads disabled (UV_PYTHON_DOWNLOADS=never), --offline, or
            # only-system: the same error, no hint, and no newer uv would help.
            "error: No interpreter found for Python 3.16 in virtual environments, managed "
            "installations, or search path\n",
            "error: No interpreter found for Python 3.16 in virtual environments or search path\n",
            # A hint uv rewords is an ordinary setup failure.
            "error: No interpreter found for Python 3.16\n\n"
            "hint: uv ships its Python downloads; a newer uv may have this one.\n",
            # Resolution failures, the exclude-newer hint included.
            "error: No solution found when resolving `--with` dependencies\n"
            "hint: `coverage` was filtered by `exclude-newer` to only include packages "
            "uploaded before 2026-06-01T00:00:00Z.\n",
            "error: The lockfile at `uv.lock` needs to be updated, but `--locked` was "
            "provided.\n\nhint: To update the lockfile, run `uv lock`.\n",
        ],
    )
    def test_other_setup_failures_are_not(self, tmp_path, stderr):
        result = self._setup(tmp_path, "3.16", stderr)

        assert result.setup_failed and not result.uv_outdated
        assert result.error is not None and result.error.startswith("Setup failed: uv could not")

    def test_a_suite_that_prints_the_hint_is_a_test_failure(self, tmp_path):
        """Only setup is read: what a suite prints is its own."""
        plan = RunPlan(versions=["3.16"], working_dir=tmp_path)

        with self._failing_setup("3.16", self.HINT):
            result = run_tests_sequential(plan)["3.16"]

        assert not result.uv_outdated and not result.setup_failed

    async def test_the_list_is_read_once_and_not_on_the_event_loop(self, tmp_path):
        """Two versions failing at once wait for one read, a later one reuses
        it, and `uv --version` is asked off the loop: its cache may be cold."""
        threads = []

        def uv_version():
            threads.append(threading.current_thread())
            return "0.13.4"

        plan = RunPlan(versions=["3.16", "3.16t"], working_dir=tmp_path, setup=True)
        with (
            self._failing_setup("3.16") as run,
            patch("testudos.tools.uv_version", side_effect=uv_version),
        ):
            results = await run_tests_parallel_async(plan)
            later = await run_single_test_async(plan, "3.16")

        assert all(r.uv_outdated for r in [*results.values(), later])
        listed = [c for c in run.await_args_list if c.args[0][:3] == ["uv", "python", "list"]]
        assert len(listed) == 1
        assert threads and threading.main_thread() not in threads

    def test_fail_fast_does_not_stop_at_it(self, tmp_path):
        """The version after it still runs: a real failure there is the answer."""
        plan = RunPlan(versions=["3.16", "3.11"], working_dir=tmp_path, setup=True, fail_fast=True)

        with self._failing_setup("3.16"):
            results = run_tests_sequential(plan)

        assert results["3.16"].uv_outdated
        assert not results["3.11"].skipped

    def test_a_real_failure_still_stops_fail_fast(self, tmp_path):
        plan = RunPlan(versions=["3.12", "3.11"], working_dir=tmp_path, setup=True, fail_fast=True)

        with self._failing_setup("3.12", "error: No solution found\n"):
            results = run_tests_sequential(plan)

        assert results["3.11"].skipped


class TestDefaultTimeout:
    """A hung suite stops well inside a CI job's limit (#219)."""

    def test_nothing_said_is_the_default(self, tmp_path):
        plan = RunPlan.from_options(["3.12"], tmp_path, TestudosConfig(), RunOptions())

        assert plan.timeout == DEFAULT_TIMEOUT == 1800

    def test_zero_in_config_disables_it(self, tmp_path):
        plan = RunPlan.from_options(["3.12"], tmp_path, TestudosConfig(timeout=0), RunOptions())

        assert plan.timeout is None

    def test_configured_and_requested_values_win(self, tmp_path):
        config = TestudosConfig(timeout=300)

        assert RunPlan.from_options(["3.12"], tmp_path, config, RunOptions()).timeout == 300
        assert (
            RunPlan.from_options(["3.12"], tmp_path, config, RunOptions(timeout=20)).timeout == 20
        )
        assert (
            RunPlan.from_options(["3.12"], tmp_path, config, RunOptions(timeout=0)).timeout is None
        )


class TestSetupPlanning:
    """The setup command is the test command's environment with a probe (#218)."""

    def test_on_by_default_from_options(self, tmp_path):
        plan = RunPlan.from_options(["3.12"], tmp_path, TestudosConfig(), RunOptions())

        assert plan.setup is True
        assert plan.setup_timeout == DEFAULT_SETUP_TIMEOUT
        assert len(plan.setup_commands) == 1

    def test_config_and_option_turn_it_off(self, tmp_path):
        off = RunPlan.from_options(["3.12"], tmp_path, TestudosConfig(setup=False), RunOptions())
        refused = RunPlan.from_options(
            ["3.12"], tmp_path, TestudosConfig(), RunOptions(setup=False)
        )

        assert off.setup is False and off.setup_commands == []
        assert refused.setup is False

    def test_the_setup_command_shares_the_environment(self, tmp_path):
        plan = RunPlan(
            versions=["3.12"],
            working_dir=tmp_path,
            groups=["test"],
            test_dependencies=["pytest-mock"],
            setup=True,
        )

        setup = plan.setup_command_for("3.12")
        test = plan.command_for("3.12")
        # The one difference before the command: the tests run from the cache
        # setup filled.
        assert test[:4] == ["uv", "run", "--isolated", "--offline"]
        assert "--offline" not in setup
        test.remove("--offline")
        directory = test.index("--directory")
        assert setup[: directory + 2] == test[: directory + 2]
        assert setup[directory + 2 :] == ["python", "-c", SETUP_PROBE]

    def test_without_a_setup_the_tests_go_online(self, tmp_path):
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, setup=False)
        assert "--offline" not in plan.command_for("3.12")


class TestCredentialsStayOutOfTheSuite:
    """After setup the suite runs offline, without uv's credential variables."""

    CREDENTIALS = {
        "UV_INDEX_INTERNAL_USERNAME": "user",
        "UV_INDEX_INTERNAL_PASSWORD": "token",
        "UV_INDEX_MY_CORP_2_PASSWORD": "token",
        "UV_PUBLISH_TOKEN": "pypi-token",
        "UV_PUBLISH_USERNAME": "user",
        "UV_PUBLISH_PASSWORD": "token",
        "UV_GITHUB_TOKEN": "ghs_token",
        "UV_API_KEY": "key",
        "UV_AUTH_TOKEN": "token",
        "PYX_API_KEY": "key",
        "PYX_AUTH_TOKEN": "token",
    }
    KEPT = {
        "UV_INDEX": "internal=https://pypi.internal.example/simple",
        "UV_INDEX_STRATEGY": "first-index",
        "UV_CACHE_DIR": "/cache",
        "TEST_INDEX_TOKEN": "the suite's own",
        "PATH": "/usr/bin",
    }

    def test_only_credential_variables_are_dropped(self):
        env = without_uv_credentials({**self.CREDENTIALS, **self.KEPT})
        assert env == self.KEPT

    @pytest.mark.parametrize(
        ("name", "value", "expected"),
        [
            (
                "UV_DEFAULT_INDEX",
                "internal=https://user:s3cr3t@pypi.internal.example/simple",
                "internal=https://pypi.internal.example/simple",
            ),
            (
                "UV_INDEX",
                "a=https://s3cr3t@a.example/simple b=https://u:s3cr3t@b.example/simple",
                "a=https://a.example/simple b=https://b.example/simple",
            ),
            ("UV_INDEX_URL", "https://u:s3cr3t@x.example/simple", "https://x.example/simple"),
            ("UV_EXTRA_INDEX_URL", "https://u:s3cr3t@x.example/s", "https://x.example/s"),
            ("UV_DEFAULT_INDEX", "https://u:s3@cr3t@x.example/simple", "https://x.example/simple"),
            ("UV_PYTHON_INSTALL_MIRROR", "https://u:s3cr3t@m.example/py", "https://m.example/py"),
            ("UV_PYPY_INSTALL_MIRROR", "https://u:s3cr3t@m.example/pypy", "https://m.example/pypy"),
            ("UV_PUBLISH_URL", "https://u:s3cr3t@up.example/legacy/", "https://up.example/legacy/"),
            (
                "UV_PUBLISH_CHECK_URL",
                "https://s3cr3t@up.example/simple",
                "https://up.example/simple",
            ),
        ],
    )
    def test_index_urls_lose_their_credentials(self, name, value, expected):
        """uv finds what setup cached under the URL without them."""
        assert testudos_executor.without_uv_credentials({name: value}) == {name: expected}

    def test_a_find_links_url_keeps_them(self):
        """uv caches a find-links page under the URL as written: without them, a miss."""
        env = {"UV_FIND_LINKS": "https://u:s3cr3t@x.example/wheels/"}
        assert testudos_executor.without_uv_credentials(env) == env

    def test_the_offline_test_phase_gets_none(self, monkeypatch):
        for name, value in {**self.CREDENTIALS, **self.KEPT}.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("UV_DEFAULT_INDEX", "https://u:s3cr3t@pypi.internal.example/simple")

        offline = testudos_executor._child_environment(2, offline=True)
        online = testudos_executor._child_environment(2)

        assert not set(self.CREDENTIALS) & set(offline)
        assert set(self.KEPT) <= set(offline)
        assert offline["UV_DEFAULT_INDEX"] == "https://pypi.internal.example/simple"
        assert set(self.CREDENTIALS) <= set(online), "no setup ran, so uv still needs them"
        assert "s3cr3t" in online["UV_DEFAULT_INDEX"]

    @pytest.mark.parametrize("setup", [True, False])
    def test_the_executor_passes_them_only_without_a_setup(self, tmp_path, monkeypatch, setup):
        monkeypatch.setenv("UV_INDEX_INTERNAL_PASSWORD", "token")
        seen: list[dict[str, str] | None] = []

        async def fake_run(cmd, cwd, timeout, *, capture=True, env=None, deadline=None):
            seen.append(env)
            return _Outcome(0, "3.12.1\n", "", 0.1)

        monkeypatch.setattr(testudos_executor, "_run_process_async", fake_run)
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, setup=setup)
        testudos_executor.run_single_test(plan, "3.12", capture_output=True)

        test_env = seen[-1]
        assert test_env is not None
        assert ("UV_INDEX_INTERNAL_PASSWORD" in test_env) is not setup
        if setup:
            assert seen[0] is None, "setup inherits the environment, credentials included"

    def test_the_offline_check_and_the_online_command(self, tmp_path):
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, setup=True)

        check = plan.offline_check_command_for("3.12")
        assert "--offline" in check
        assert [a for a in check if a != "--offline"] == plan.setup_command_for("3.12")
        online = plan.online_command_for("3.12")
        assert "--offline" not in online
        assert online == [a for a in plan.command_for("3.12") if a != "--offline"]

    @staticmethod
    def _record_runs(monkeypatch, check_code):
        """Fake every phase; the offline check (the probe run --offline) exits check_code."""
        runs: list[tuple[list[str], dict[str, str] | None]] = []

        async def fake_run(cmd, cwd, timeout, *, capture=True, env=None, deadline=None):
            runs.append((cmd, env))
            is_check = "--offline" in cmd and SETUP_PROBE in cmd
            return _Outcome(check_code if is_check else 0, "3.12.1\n", "", 0.1)

        monkeypatch.setattr(testudos_executor, "_run_process_async", fake_run)
        monkeypatch.setenv("UV_INDEX_INTERNAL_PASSWORD", "token")
        return runs

    @pytest.mark.parametrize("run_async", [False, True])
    def test_tests_run_offline_when_the_check_passes(self, tmp_path, monkeypatch, run_async):
        runs = self._record_runs(monkeypatch, check_code=0)
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, setup=True)

        result = (
            asyncio.run(testudos_executor.run_single_test_async(plan, "3.12"))
            if run_async
            else testudos_executor.run_single_test(plan, "3.12", capture_output=True)
        )

        (setup, _), (check, check_env), (test, test_env) = runs
        assert check == plan.offline_check_command_for("3.12")
        assert check_env is not None and "UV_INDEX_INTERNAL_PASSWORD" not in check_env, (
            "the check runs as the tests will"
        )
        assert test == plan.command_for("3.12")
        assert test_env is not None and "UV_INDEX_INTERNAL_PASSWORD" not in test_env
        assert result.success and not result.ran_online

    @pytest.mark.parametrize("run_async", [False, True])
    def test_tests_run_online_when_the_cache_cannot_rebuild_it(
        self, tmp_path, monkeypatch, run_async
    ):
        """UV_NO_CACHE, or a requirement uv cannot resolve offline: not a failure."""
        runs = self._record_runs(monkeypatch, check_code=1)
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, setup=True)

        result = (
            asyncio.run(testudos_executor.run_single_test_async(plan, "3.12"))
            if run_async
            else testudos_executor.run_single_test(plan, "3.12", capture_output=True)
        )

        test, test_env = runs[-1]
        assert test == plan.online_command_for("3.12")
        assert test_env is not None and test_env["UV_INDEX_INTERNAL_PASSWORD"] == "token"
        assert result.success and result.ran_online and not result.setup_failed

    @pytest.mark.parametrize(
        ("stdout", "expected"),
        [("3.12.7\n", "3.12.7"), ("noise\n3.14.0rc1\n", "3.14.0rc1"), ("", None), ("x", None)],
    )
    def test_the_probe_output_is_parsed(self, stdout, expected):
        assert testudos_executor._probed_python(stdout) == expected


class TestAPatchFloorNarrowsThePythonRequest:
    """``--python=3.12`` takes any installed 3.12, which a patch floor can refuse.

    Ubuntu 24.04 -- ``ubuntu-latest`` -- ships 3.12.3, so ``>=3.12.4`` failed
    every 3.12 setup there: uv found 3.12.3, then refused it.
    """

    @pytest.mark.parametrize(
        ("version", "requires", "expected"),
        [
            ("3.12", ">=3.12.4", ">=3.12.4,==3.12.*"),
            ("3.13", ">=3.12.4", "3.13"),
            ("3.12", ">=3.11", "3.12"),
            ("3.12", ">=3.11,!=3.12.5", "!=3.12.5,>=3.11,==3.12.*"),
            ("3.12", None, "3.12"),
            ("3.12", "not a specifier", "3.12"),
            # Asked for as written.
            ("3.12.3", ">=3.12.4", "3.12.3"),
            ("3.13t", ">=3.13.2", "3.13t"),
            ("pypy3.10", ">=3.10.4", "pypy3.10"),
        ],
    )
    def test_the_request(self, version, requires, expected):
        assert python_request(version, requires) == expected

    def test_the_plan_reads_requires_python(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nrequires-python = ">=3.12.4"\n'
        )

        plan = RunPlan.from_options(
            ["3.12", "3.13"], tmp_path, TestudosConfig(), RunOptions(setup=True)
        )

        assert "--python=>=3.12.4,==3.12.*" in plan.command_for("3.12")
        assert "--python=>=3.12.4,==3.12.*" in plan.setup_command_for("3.12")
        assert "--python=3.13" in plan.command_for("3.13")
        assert "'--python=>=3.12.4,==3.12.*'" in plan.commands[0]

    @staticmethod
    def _uv_workspace(root, members, exclude=()):
        root.joinpath("pyproject.toml").write_text(
            f"[tool.uv.workspace]\nmembers = {list(members)!r}\nexclude = {list(exclude)!r}\n"
        )
        floors = {"a": ">=3.11", "b": ">=3.12.4", "c": ">=3.13.9"}
        for name, floor in floors.items():
            (root / name).mkdir()
            (root / name / "pyproject.toml").write_text(
                f'[project]\nname = "{name}"\nrequires-python = "{floor}"\n'
            )

    def test_a_uv_workspace_narrows_by_every_member(self, tmp_path):
        """uv checks a member's interpreter against the whole workspace's."""
        self._uv_workspace(tmp_path, ["a", "b"])

        plan = RunPlan.from_options(["3.12"], tmp_path / "a", TestudosConfig(), RunOptions())
        python = next(a for a in plan.command_for("3.12") if a.startswith("--python="))

        assert ">=3.12.4" in python and ">=3.11" in python and python.endswith(",==3.12.*")

    def test_an_excluded_directory_is_not_a_member(self, tmp_path):
        self._uv_workspace(tmp_path, ["*"], exclude=["b", "c"])

        plan = RunPlan.from_options(["3.12"], tmp_path / "a", TestudosConfig(), RunOptions())

        assert plan.requires_python == ">=3.11"
        assert "--python=3.12" in plan.command_for("3.12")

    def test_a_testudos_workspace_is_not_uvs(self, tmp_path):
        """Only uv validates interpreters against its siblings."""
        self._uv_workspace(tmp_path, ["a", "b"])
        tmp_path.joinpath("pyproject.toml").write_text(
            '[tool.testudos.workspace]\nmembers = ["a", "b"]\n'
        )

        plan = RunPlan.from_options(["3.12"], tmp_path / "a", TestudosConfig(), RunOptions())

        assert plan.requires_python == ">=3.11"

    def test_no_pyproject_asks_for_the_cycle(self, tmp_path):
        plan = RunPlan.from_options(["3.12"], tmp_path, TestudosConfig(), RunOptions())

        assert plan.requires_python is None
        assert "--python=3.12" in plan.command_for("3.12")


class TestTheLockIsReadOncePerVersion:
    """Every workspace member shares the root's uv.lock, so it is parsed once
    for all of them, and again only when the file changes."""

    LOCK = '[[package]]\nname = "Pytest"\nversion = "8.0.0"\n'

    def test_it_is_parsed_once(self, tmp_path):
        import tomllib

        from testudos.plan import LockedPackage, locked_versions

        (tmp_path / "uv.lock").write_text(self.LOCK)
        with patch("testudos.plan.tomllib.load", wraps=tomllib.load) as load:
            first = locked_versions(tmp_path)
            second = locked_versions(tmp_path)

        assert first == second == {"pytest": {LockedPackage(Version("8.0.0"))}}
        assert load.call_count == 1

    def test_a_changed_lock_is_read_again(self, tmp_path):
        import os

        from testudos.plan import LockedPackage, locked_versions

        lock = tmp_path / "uv.lock"
        lock.write_text(self.LOCK)
        assert locked_versions(tmp_path) == {"pytest": {LockedPackage(Version("8.0.0"))}}

        lock.write_text('[[package]]\nname = "pluggy"\nversion = "1.0.0"\n')
        stat = lock.stat()
        os.utime(lock, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

        assert locked_versions(tmp_path) == {"pluggy": {LockedPackage(Version("1.0.0"))}}

    def test_an_unreadable_lock_is_none(self, tmp_path):
        from testudos.plan import locked_versions

        (tmp_path / "uv.lock").write_text("not = [toml")

        assert locked_versions(tmp_path) == {}


class TestAUvWorkspaceIsWorkedOutOncePerRun:
    """Every member's plan joins the whole workspace's requires-python. Plans
    that share a UvWorkspaces glob and read the members once for all of them;
    a plan on its own reads the workspace as it is now."""

    @staticmethod
    def _workspace(root, count):
        root.joinpath("pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["packages/*"]\n'
        )
        members = []
        for i in range(count):
            member = root / "packages" / f"p{i}"
            member.mkdir(parents=True)
            member.joinpath("pyproject.toml").write_text(
                f'[project]\nname = "p{i}"\nrequires-python = ">=3.{11 + i % 3}"\n'
            )
            members.append(member)
        return members

    @staticmethod
    def _plan(member, uv_workspaces=None):
        return RunPlan.from_options(
            ["3.12"], member, TestudosConfig(), RunOptions(), uv_workspaces=uv_workspaces
        )

    def test_shared_plans_read_each_member_once(self, tmp_path):
        from collections import Counter

        members = self._workspace(tmp_path, 30)
        shared = UvWorkspaces()

        with patch("testudos.plan.read_toml", wraps=read_toml) as read:
            plans = [self._plan(member, shared) for member in members]

        # Once as its own plan looks for the workspace root, and once as the
        # workspace is worked out: not once more per sibling's plan.
        reads = Counter(c.args[0] for c in read.call_args_list)
        assert {reads[m.resolve() / "pyproject.toml"] for m in members} == {2}
        assert {plan.requires_python for plan in plans} == {">=3.11,>=3.12,>=3.13"}

    def test_a_plan_on_its_own_sees_the_workspace_as_it_is(self, tmp_path):
        """A long-lived caller plans again after a sibling changes."""
        a, b = self._workspace(tmp_path, 2)
        assert "--python=3.12" in self._plan(a).command_for("3.12")

        b.joinpath("pyproject.toml").write_text(
            '[project]\nname = "p1"\nrequires-python = ">=3.12.4"\n'
        )
        assert self._plan(a).requires_python == ">=3.11,>=3.12.4"

        added = tmp_path / "packages" / "p2"
        added.mkdir()
        added.joinpath("pyproject.toml").write_text(
            '[project]\nname = "p2"\nrequires-python = ">=3.12.6"\n'
        )
        assert self._plan(a).requires_python == ">=3.11,>=3.12.4,>=3.12.6"

        tmp_path.joinpath("pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["packages/*"]\nexclude = ["packages/p1"]\n'
        )
        assert self._plan(a).requires_python == ">=3.11,>=3.12.6"


class TestCredentialsAreNeverRendered:
    """A URL's credentials stay out of every rendering (#252)."""

    SECRET = "s3cr3t-token"

    def _plan(self, tmp_path, **kwargs):
        from testudos.plan import RunPlan

        return RunPlan(versions=["3.12"], working_dir=tmp_path, setup=True, **kwargs)

    WHEEL = "https://__token__:{}@pypi.x/files/pkg-1.0-py3-none-any.whl"

    def test_the_argv_keeps_them(self, tmp_path):
        wheel = self.WHEEL.format(self.SECRET)
        plan = self._plan(tmp_path, test_dependencies=[wheel])

        assert wheel in plan.command_args[0]

    def test_the_renderings_do_not(self, tmp_path):
        plan = self._plan(
            tmp_path,
            test_dependencies=[
                self.WHEEL.format(self.SECRET),
                f"pkg @ git+https://oauth2:{self.SECRET}@git.x/r.git@main",
            ],
            test_args=[f"--db=postgres://u:{self.SECRET}@db/x"],
        )

        rendered = " ".join([*plan.commands, *plan.setup_commands, *plan.unpinned_dependencies])
        assert self.SECRET not in rendered
        assert "https://****@pypi.x/files/" in rendered

    def test_the_dry_run_json_does_not(self, tmp_path):
        import json

        from testudos.output import build_dry_run_json

        plan = self._plan(
            tmp_path,
            test_dependencies=[self.WHEEL.format(self.SECRET)],
            test_args=[f"--db=postgres://u:{self.SECRET}@db/x"],
        )

        assert self.SECRET not in json.dumps(build_dry_run_json(plan))

    @pytest.mark.parametrize(
        "field",
        [
            {"test_dependencies": ["--extra-index-url=https://u:{}@pypi.x/simple"]},
            {"test_command": "--index-url=https://u:{}@pypi.x/simple pytest"},
            {"test_command": "pytest --db=postgres://u:{}@db/x '"},
        ],
        ids=["dependency-flag", "command-flag", "unparseable-command"],
    )
    def test_a_validation_error_does_not(self, tmp_path, field):
        from testudos.plan import CommandValidationError

        ((name, value),) = field.items()
        if isinstance(value, list):
            value = [v.format(self.SECRET) for v in value]
        else:
            value = value.format(self.SECRET)

        with pytest.raises(CommandValidationError) as raised:
            self._plan(tmp_path, **{name: value})

        assert self.SECRET not in str(raised.value)
        assert "****@" in str(raised.value)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("https://u:p@h/x", "https://****@h/x"),
            ("git+https://tok@h/r.git@main", "git+https://****@h/r.git@main"),
            ("https://github.com/org/repo.git@main", "https://github.com/org/repo.git@main"),
            ("pkg @ https://h/x.whl", "pkg @ https://h/x.whl"),
            ("a https://u:p@h b http://v@k", "a https://****@h b http://****@k"),
            ("https://u:p@ss@h/x", "https://****@h/x"),
            ("https://h/x?next=a@b", "https://h/x?next=a@b"),
        ],
    )
    def test_redaction(self, text, expected):
        from testudos.plan import redact_credentials

        assert redact_credentials(text) == expected


class TestXdistIsSizedToTheConcurrency:
    """`-n auto` shares the CPUs among the suites running at once (#256)."""

    def test_the_cpus_are_shared_out(self):
        from testudos.cpus import xdist_workers

        with patch("testudos.cpus._usable_cpus", return_value=8):
            assert xdist_workers(1) == 8
            assert xdist_workers(4) == 2
            assert xdist_workers(16) == 1

    def test_a_value_the_user_set_is_kept(self, monkeypatch):
        from testudos.cpus import XDIST_WORKERS_ENV
        from testudos.executor import _child_environment

        monkeypatch.setenv(XDIST_WORKERS_ENV, "3")

        assert _child_environment(4)[XDIST_WORKERS_ENV] == "3"

    def test_a_parallel_plan_counts_its_overlapping_versions(self, tmp_path):
        from testudos.executor import plan_slots

        versions = ["3.11", "3.12", "3.13", "3.14"]
        assert plan_slots(RunPlan(versions=versions, working_dir=tmp_path)) == 1
        assert (
            plan_slots(
                RunPlan(versions=versions, working_dir=tmp_path, parallel=True, max_concurrency=8)
            )
            == 4
        )
        assert (
            plan_slots(
                RunPlan(
                    versions=versions,
                    working_dir=tmp_path,
                    parallel=True,
                    max_concurrency=2,
                )
            )
            == 2
        )

    async def test_the_child_gets_the_variable(self, tmp_path):
        from testudos.cpus import XDIST_WORKERS_ENV
        from testudos.executor import run_tests_parallel_async

        plan = RunPlan(
            versions=["3.11", "3.12"], working_dir=tmp_path, parallel=True, max_concurrency=8
        )
        seen: list[str] = []

        async def fake_process(cmd, cwd, timeout, *, capture=True, env=None, deadline=None):
            seen.append((env or {}).get(XDIST_WORKERS_ENV, ""))
            from testudos.process import _Outcome

            return _Outcome(0, None, None, 0.1)

        with (
            patch("testudos.cpus._usable_cpus", return_value=8),
            patch("testudos.executor._run_process_async", fake_process),
        ):
            await run_tests_parallel_async(plan)

        assert seen == ["4", "4"]


class TestAWorkspaceSizesXdistFromItsWholeDemand:
    def test_demand_counts_overlapping_packages(self, tmp_path):
        from testudos.multi_runner import MultiPackageRunner
        from testudos.workspace import WorkspaceConfig

        paths = []
        for name in ("a", "b", "c"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
            paths.append(tmp_path / name)

        runner = MultiPackageRunner(
            WorkspaceConfig.from_paths(paths), explicit_versions=["3.12", "3.13"]
        )

        assert runner.concurrent_demand(RunOptions(parallel=True)) == 6
        assert runner.concurrent_demand(RunOptions(parallel=False)) == 3


class TestAllowedFailures:
    """Versions that may fail report without gating the run (#266)."""

    def test_matching(self):
        from testudos.plan import allowed_failures

        versions = ["3.12", "3.13", "3.13t", "3.14", "3.15", "3.15.0b1"]
        assert allowed_failures(versions, ["3.15"]) == ["3.15", "3.15.0b1"]
        assert allowed_failures(versions, ["freethreaded"]) == ["3.13t"]
        assert allowed_failures(versions, ["prerelease"]) == ["3.15.0b1"]
        assert allowed_failures(versions, ["prerelease"], frozenset({"3.15"})) == [
            "3.15",
            "3.15.0b1",
        ]
        assert allowed_failures(versions, ["3.13"]) == ["3.13"]

    def test_an_unreleased_cycle_matches_by_cycle(self):
        """Its free-threaded build too, and not a PyPy of the same number (#294)."""
        from testudos.plan import allowed_failures

        versions = ["3.15", "3.16", "3.16t", "pypy3.16"]
        assert allowed_failures(versions, ["prerelease"], frozenset({"3.16"})) == [
            "3.16",
            "3.16t",
        ]

    def test_named_versions_learn_which_cycles_are_unreleased(self, tmp_path):
        """`--python 3.16`, as a fanned-out job runs, still matches prerelease (#294)."""
        from testudos.runner import TestRunner
        from testudos.versions import SupportedVersion, VersionResolution, VersionSource

        (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n')
        resolution = VersionResolution(
            [
                SupportedVersion("3.15", latest="3.15.0"),
                SupportedVersion("3.16", prerelease=True, latest="3.16.0a1"),
            ],
            VersionSource.API,
        )
        named = TestRunner(tmp_path, explicit_versions=["3.15", "3.16"])

        with patch(
            "testudos.versions.get_supported_versions_with_source", return_value=resolution
        ) as fetch:
            plan = named.plan(RunOptions(allow_failure=["prerelease"]))
            named.plan(RunOptions(allow_failure=["prerelease"]))

        assert plan.allow_failure == ["3.16"]
        assert fetch.call_count == 1, "fetched once per runner"
        assert named.version_source is None, "named versions still report no source"

    def test_named_versions_fetch_nothing_unless_prerelease_is_asked_for(self, tmp_path):
        from testudos.runner import TestRunner

        (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n')
        with patch("testudos.versions.get_supported_versions_with_source") as fetch:
            TestRunner(tmp_path, explicit_versions=["3.16"]).plan(
                RunOptions(allow_failure=["3.16"])
            )
        assert not fetch.called

    def test_no_version_data_counts_a_named_cycle_as_released(self, tmp_path):
        from testudos.runner import TestRunner
        from testudos.versions import VersionResolutionError

        (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n')
        with patch(
            "testudos.versions.get_supported_versions_with_source",
            side_effect=VersionResolutionError("bad TESTUDOS_PYTHON_VERSIONS"),
        ):
            plan = TestRunner(tmp_path, explicit_versions=["3.16"]).plan(
                RunOptions(allow_failure=["prerelease"])
            )
        assert plan.allow_failure == []

    @pytest.mark.parametrize(
        ("offline", "cause"),
        [(False, "No usable version data from endoflife.date"), (True, "Offline mode")],
    )
    def test_the_fallback_is_said_for_what_it_costs_named_versions(self, tmp_path, offline, cause):
        """The matrix is the user's; what the bundled list guesses is which are pre-releases."""
        from testudos.runner import TestRunner
        from testudos.versions import SupportedVersion, VersionResolution, VersionSource

        (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n')
        fallback = VersionResolution(
            [SupportedVersion("3.16")], VersionSource.FALLBACK, "the matrix is a guess"
        )
        named = TestRunner(tmp_path, explicit_versions=["3.16"], offline=offline)

        with patch("testudos.versions.get_supported_versions_with_source", return_value=fallback):
            plan = named.plan(RunOptions(allow_failure=["prerelease"]))

        warning = named.version_warning or ""
        assert plan.allow_failure == []
        assert warning.startswith(cause)
        assert 'allow-failure "prerelease" lets none of them fail' in warning
        assert "guess" not in warning

    def test_a_bad_entry_is_rejected(self):
        from testudos.plan import CommandValidationError, allowed_failures

        with pytest.raises(CommandValidationError, match="allow-failure"):
            allowed_failures(["3.12"], ["nightly"])

    def test_config_and_options_combine(self, tmp_path):
        config = TestudosConfig(allow_failure=["3.15"])

        plan = RunPlan.from_options(
            ["3.13", "3.13t", "3.15"],
            tmp_path,
            config,
            RunOptions(allow_failure=["freethreaded"]),
        )

        assert plan.allow_failure == ["3.13t", "3.15"]

    def test_an_allowed_failure_is_marked_and_does_not_stop_fail_fast(self, tmp_path):
        plan = RunPlan(versions=["3.15", "3.13"], working_dir=tmp_path, allow_failure=["3.15"])
        outcomes = iter([_Outcome(1, None, None, 0.1), _Outcome(0, None, None, 0.1)])

        with patch(
            "testudos.executor._run_process_async", side_effect=lambda *a, **k: next(outcomes)
        ):
            results = run_tests_sequential(plan)

        assert results["3.15"].allowed_failure is True
        assert results["3.15"].failed is False
        assert results["3.13"].success is True

    def test_a_pass_is_not_marked(self, tmp_path):
        plan = RunPlan(versions=["3.15"], working_dir=tmp_path, allow_failure=["3.15"])

        with patch(
            "testudos.executor._run_process_async",
            new=AsyncMock(return_value=_Outcome(0, None, None, 0.1)),
        ):
            results = run_tests_sequential(plan)

        assert results["3.15"].allowed_failure is False


class TestDeadlines:
    """--deadline parsing and the cap it puts on each phase (#267)."""

    @pytest.mark.parametrize(
        ("text", "seconds"),
        [
            ("90", 90),
            ("90s", 90),
            ("50m", 3000),
            ("1h", 3600),
            ("1h30m", 5400),
            ("2m5s", 125),
            ("1h30s", 3630),
            (" 25m ", 1500),
        ],
    )
    def test_durations(self, text, seconds):
        from testudos.plan import parse_duration

        assert parse_duration(text) == seconds

    @pytest.mark.parametrize(("text", "tail"), [("1h30", "30"), ("5m30", "30"), ("1h5m7", "7")])
    def test_a_number_after_a_unit_needs_its_own(self, text, tail):
        """`1h30` reads as an hour and a half or as 1h 30s, so it is refused, and says why."""
        from testudos.plan import parse_duration

        with pytest.raises(ValueError, match=f"{tail} needs a unit"):
            parse_duration(text)

    @pytest.mark.parametrize("text", ["9" * 400, "9" * 400 + "h", "9" * 5000])
    def test_one_too_long_to_count_is_refused(self, text):
        from testudos.plan import parse_duration

        with pytest.raises(ValueError, match="too long to be a deadline"):
            parse_duration(text)

    @pytest.mark.parametrize("text", ["\u0669\u0660", "\uff11\uff12m"])
    def test_only_ascii_digits_count(self, text):
        """Arabic-Indic and full-width digits match `\\d`, and int() reads them."""
        from testudos.plan import parse_duration

        with pytest.raises(ValueError, match="not a duration like"):
            parse_duration(text)

    @pytest.mark.parametrize("text", ["", "0", "0m", "soon", "5x", "-5"])
    def test_bad_durations(self, text):
        from testudos.plan import parse_duration

        with pytest.raises(ValueError):
            parse_duration(text)

    def test_the_cap(self, tmp_path):
        import time

        from testudos.executor import _capped

        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, deadline_at=time.monotonic() + 10)

        limit, by_deadline = _capped(1800, plan)
        assert by_deadline and 9 < limit <= 10
        assert _capped(5, plan) == (5, False)
        assert _capped(None, RunPlan(versions=["3.12"], working_dir=tmp_path)) == (None, False)

    def test_a_past_deadline_skips_without_running(self, tmp_path):
        import time

        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, deadline_at=time.monotonic() - 1)

        with patch("testudos.executor._run_process_async", new_callable=AsyncMock) as never:
            result = run_tests_sequential(plan)["3.12"]

        never.assert_not_called()
        assert result.skipped and "deadline" in (result.error or "")
        assert result.deadline_reached

    def test_the_versions_after_the_deadline_are_marked(self, tmp_path):
        """What the sequential executor records once the deadline passes mid-run."""
        import time

        plan = RunPlan(
            versions=["3.11", "3.12", "3.13"],
            working_dir=tmp_path,
            deadline_at=time.monotonic() + 3600,
        )

        async def first_runs_past_it(_plan, version, **_kwargs):
            plan.deadline_at = time.monotonic() - 1
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        with patch("testudos.executor.run_single_test_async", side_effect=first_runs_past_it):
            results = run_tests_sequential(plan)

        assert not results["3.11"].deadline_reached
        for version in ("3.12", "3.13"):
            assert results[version].skipped and results[version].deadline_reached
            # Due to run in the run's time, and did not: a failure, not a skip.
            assert results[version].failed and not results[version].no_verdict

    def test_an_allowed_version_the_deadline_kept_from_starting(self, tmp_path):
        """allow-failure covers it as it covers a version the deadline stopped."""
        import time

        plan = RunPlan(
            versions=["3.13", "3.14", "3.15"],
            working_dir=tmp_path,
            deadline_at=time.monotonic() + 3600,
            allow_failure=["3.15"],
        )

        async def second_runs_past_it(_plan, version, **_kwargs):
            if version == "3.14":
                plan.deadline_at = time.monotonic() - 1
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        with patch("testudos.executor.run_single_test_async", side_effect=second_runs_past_it):
            results = run_tests_sequential(plan)

        assert results["3.15"].skipped and results["3.15"].deadline_reached
        assert results["3.15"].allowed_failure and not results["3.15"].failed

    def test_a_version_the_deadline_kept_from_starting_is_not_announced(self, tmp_path):
        """Checked before RUNNING: no "started" line, Running row or log group
        for a version that never ran."""
        import time

        plan = RunPlan(
            versions=["3.11", "3.12"], working_dir=tmp_path, deadline_at=time.monotonic() + 3600
        )
        statuses: list[tuple[str, TestStatus]] = []

        async def first_runs_past_it(_plan, version, **_kwargs):
            plan.deadline_at = time.monotonic() - 1
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        with patch("testudos.executor.run_single_test_async", side_effect=first_runs_past_it):
            run_tests_sequential(plan, lambda v, status, _r: statuses.append((v, status)))

        assert statuses == [
            ("3.11", TestStatus.RUNNING),
            ("3.11", TestStatus.PASSED),
            ("3.12", TestStatus.FAILED),
        ]

    async def test_a_queued_version_past_the_deadline_is_not_announced(self, tmp_path):
        """In parallel, a version waiting for a slot when the deadline passes
        is recorded as not started, without being announced as running."""
        import time

        plan = RunPlan(
            versions=["3.11", "3.12"],
            working_dir=tmp_path,
            parallel=True,
            max_concurrency=1,
            deadline_at=time.monotonic() + 3600,
            allow_failure=["3.12"],
        )
        statuses: list[tuple[str, TestStatus]] = []

        async def first_runs_past_it(_plan, version, **_kwargs):
            plan.deadline_at = time.monotonic() - 1
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        with patch("testudos.executor.run_single_test_async", side_effect=first_runs_past_it):
            results = await run_tests_parallel_async(
                plan, lambda v, status, _r: statuses.append((v, status))
            )

        assert ("3.12", TestStatus.RUNNING) not in statuses
        assert results["3.12"].skipped and results["3.12"].deadline_reached
        assert results["3.12"].allowed_failure

    def test_a_fail_fast_skip_is_not_marked(self, tmp_path):
        plan = RunPlan(versions=["3.11", "3.12"], working_dir=tmp_path, fail_fast=True)

        with patch(
            "testudos.executor._run_process_async",
            new=AsyncMock(return_value=_Outcome(1, None, None, 0.1)),
        ):
            results = run_tests_sequential(plan)

        assert results["3.12"].skipped and not results["3.12"].deadline_reached

    @pytest.mark.parametrize("setup", [True, False])
    def test_a_stop_at_the_deadline_is_marked(self, tmp_path, setup):
        """In setup or in the tests, a phase the deadline cut short is a failure."""
        import time

        plan = RunPlan(
            versions=["3.12"], working_dir=tmp_path, setup=setup, deadline_at=time.monotonic() + 5
        )
        stopped = _Outcome(-1, None, None, 5.0, timed_out=True)

        with patch("testudos.executor._run_process_async", new=AsyncMock(return_value=stopped)):
            result = run_tests_sequential(plan)["3.12"]

        assert result.deadline_reached and result.failed and not result.skipped
        assert not result.timed_out
        assert result.setup_failed is setup
        assert "Stopped at the run's deadline" in (result.error or "")

    @pytest.mark.parametrize("setup", [True, False])
    def test_a_timeout_is_not_marked(self, tmp_path, setup):
        """A version's own timeout, well inside the deadline, is not the deadline's."""
        import time

        plan = RunPlan(
            versions=["3.12"],
            working_dir=tmp_path,
            setup=setup,
            timeout=5,
            setup_timeout=5,
            deadline_at=time.monotonic() + 3600,
        )
        stopped = _Outcome(-1, None, None, 5.0, timed_out=True)

        with patch("testudos.executor._run_process_async", new=AsyncMock(return_value=stopped)):
            result = run_tests_sequential(plan)["3.12"]

        assert not result.deadline_reached
        assert result.timed_out and result.setup_failed is setup
        assert "timed out" in (result.error or "")

    def test_the_cli_rejects_a_bad_deadline(self, tmp_path):
        from typer.testing import CliRunner

        from testudos.cli import app

        (tmp_path / "pyproject.toml").write_text('[project]\nname = "p"\n')
        result = CliRunner().invoke(app, ["run", str(tmp_path), "-p", "3.12", "--deadline", "soon"])

        assert result.exit_code == 4


class TestPytestCovInTheProjectsOwnOptions:
    """`--cov` in addopts starts a second coverage that takes over: 0% from a passing run (#373)."""

    @staticmethod
    def _command(tmp_path, *, coverage=True, test_args=None, test_command="pytest"):
        plan = RunPlan(
            versions=["3.12"],
            working_dir=tmp_path,
            coverage=coverage,
            test_args=test_args or [],
            test_command=test_command,
        )
        return plan.command_for("3.12")

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            (
                "pyproject.toml",
                '[tool.pytest.ini_options]\naddopts = "-q --cov=pkg --cov-report=xml"\n',
            ),
            ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = ["-q", "--cov"]\n'),
            ("pyproject.toml", '[tool.pytest]\naddopts = ["--cov=pkg"]\n'),
            ("pytest.toml", '[pytest]\naddopts = ["--cov=pkg"]\n'),
            (".pytest.toml", '[pytest]\naddopts = ["--cov=pkg"]\n'),
            ("pytest.ini", "[pytest]\naddopts = --cov=pkg\n"),
            ("tox.ini", "[pytest]\naddopts = --cov-report=term-missing\n"),
            ("setup.cfg", "[tool:pytest]\naddopts =\n    -q\n    --cov=pkg\n"),
        ],
    )
    def test_it_is_switched_off(self, tmp_path, name, text):
        (tmp_path / name).write_text(text)

        assert self._command(tmp_path)[-1] == "--no-cov"

    @pytest.mark.parametrize(
        ("release", "disable"), [("8.3.5", False), ("9.2.0", True), ("", False)]
    )
    async def test_only_the_active_configuration_can_enable_the_plugin(
        self, tmp_path, release, disable
    ):
        (tmp_path / "pytest.toml").write_text('[pytest]\naddopts = ["--cov=foo"]\n')
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -q\n")
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, coverage=True)
        answers = [_Outcome(0, release, "", 0.1), _Outcome(0, "", "", 0.1)]
        with patch("testudos.executor._run_process_async", side_effect=answers) as run:
            result = await run_single_test_async(plan, "3.12", run_config_written=True)
        assert ("--no-cov" in run.call_args.args[0]) is disable
        assert result.pytest_version == (
            tuple(map(int, release.split(".")[:2])) if release else None
        )

    def test_in_the_runs_own_arguments_or_the_environment(self, tmp_path, monkeypatch):
        assert "--no-cov" in self._command(tmp_path, test_args=["--cov=pkg"])
        assert "--no-cov" in self._command(tmp_path, test_command="pytest --cov=pkg")

        monkeypatch.setenv("PYTEST_ADDOPTS", "--cov")
        assert "--no-cov" in self._command(tmp_path)

    def test_a_suite_that_does_not_ask_for_it_is_left_alone(self, tmp_path):
        """pytest rejects --no-cov when pytest-cov is not installed."""
        (tmp_path / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\naddopts = "-q --covfefe"\n'
        )

        assert "--no-cov" not in self._command(tmp_path)

    def test_a_file_pytest_does_not_read_says_nothing(self, tmp_path):
        """pytest.ini wins over tox.ini, so tox.ini's --cov is never passed."""
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -q\n")
        (tmp_path / "tox.ini").write_text("[pytest]\naddopts = --cov\n")

        assert "--no-cov" not in self._command(tmp_path)

    def test_only_under_coverage_and_only_for_pytest(self, tmp_path):
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --cov=pkg\n")

        assert "--no-cov" not in self._command(tmp_path, coverage=False)
        assert "--no-cov" not in self._command(tmp_path, test_command="python -m unittest")
        assert "--no-cov" in self._command(tmp_path, test_command="python -m pytest")


class TestBranchCoverageIsTheProjectsChoice:
    """`--branch` was forced, so the percentage differed from the project's own (#374)."""

    def test_the_command_does_not_ask_for_it(self, tmp_path):
        command = RunPlan(versions=["3.12"], working_dir=tmp_path, coverage=True).command_for(
            "3.12"
        )

        assert "--branch" not in command
        assert any(arg.startswith("--rcfile=") for arg in command)


class TestFilesLeftByAVersionNoLongerTested:
    """Kept between runs, a dropped version's files are not this run's (#410)."""

    @staticmethod
    def _leftovers(tmp_path):
        coverage_dir = ensure_coverage_dir(tmp_path)
        for name in (".coverage.3.11", ".coverage.3.13", ".coverage.3.13.host.1.abc"):
            (coverage_dir / name).write_text("old")
        junit = tmp_path / ".testudos" / "junit"
        junit.mkdir(parents=True)
        for name in ("3.11.xml", "3.13.xml", "notes.xml"):
            (junit / name).write_text("<old/>")
        return coverage_dir, junit

    def test_the_whole_matrix_clears_them(self, tmp_path):
        coverage_dir, junit = self._leftovers(tmp_path)
        plan = RunPlan(
            versions=["3.11", "3.12"],
            working_dir=tmp_path,
            junit_dir=Path(".testudos/junit"),
            whole_matrix=True,
        )

        clear_coverage_data(tmp_path, plan.versions, others=plan.whole_matrix)
        testudos_executor._clear_stale_junit(plan)

        assert [p.name for p in coverage_dir.iterdir() if p.name.startswith(".coverage")] == []
        # A planned version's report goes too (#462); a file that is no version's stays.
        assert sorted(p.name for p in junit.iterdir()) == ["notes.xml"]

    def test_versions_a_caller_picked_leave_the_others(self, tmp_path):
        """A fan-out leg, or runs made a version at a time and then combined."""
        coverage_dir, junit = self._leftovers(tmp_path)
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, junit_dir=Path(".testudos/junit"))

        clear_coverage_data(tmp_path, plan.versions, others=plan.whole_matrix)
        testudos_executor._clear_stale_junit(plan)

        assert (coverage_dir / ".coverage.3.13").exists() and (
            coverage_dir / ".coverage.3.11"
        ).exists()
        assert sorted(p.name for p in junit.iterdir()) == ["3.11.xml", "3.13.xml", "notes.xml"]

    def test_versions_a_caller_picked_lose_their_own_reports(self, tmp_path):
        _, junit = self._leftovers(tmp_path)
        plan = RunPlan(versions=["3.13"], working_dir=tmp_path, junit_dir=Path(".testudos/junit"))

        testudos_executor._clear_stale_junit(plan)

        assert sorted(p.name for p in junit.iterdir()) == ["3.11.xml", "notes.xml"]

    def test_a_runner_knows_which_it_is(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.12"\n'
            '[tool.testudos]\npython-versions = ["3.12"]\n'
        )

        assert TestRunner(tmp_path).plan().whole_matrix is True
        assert TestRunner(tmp_path, explicit_versions=["3.13"]).plan().whole_matrix is False


class TestAVersionThatNeverStartsKeepsNoOldReport:
    """A report that exists after a run is read as this run's (#462).

    Each version removed its report as it started, so one that never started
    kept an earlier run's: the reporting step then wrote no fallback, pointed
    ``junit_xml`` at it, and annotated its old failures.
    """

    @staticmethod
    def _leftover(tmp_path, version):
        report = tmp_path / "r" / f"{version}.xml"
        report.parent.mkdir(exist_ok=True)
        report.write_text("<old/>")
        return report

    def test_skipped_by_fail_fast(self, tmp_path):
        leftover = self._leftover(tmp_path, "3.13")
        plan = RunPlan(versions=["3.12", "3.13"], working_dir=tmp_path, junit_dir=Path("r"))
        failing = AsyncMock(return_value=TestResult("3.12", ending=Ending.FAILED, return_code=1))

        with patch("testudos.executor.run_single_test_async", failing):
            results = run_tests_sequential(plan)

        assert results["3.13"].skipped and results["3.13"].no_verdict
        assert not leftover.exists()

    async def test_kept_from_starting_by_the_deadline(self, tmp_path):
        import time

        leftover = self._leftover(tmp_path, "3.12")
        plan = RunPlan(
            versions=["3.12"],
            working_dir=tmp_path,
            junit_dir=Path("r"),
            parallel=True,
            deadline_at=time.monotonic() - 1,
        )

        results = await run_tests_parallel_async(plan)

        assert results["3.12"].skipped and results["3.12"].deadline_reached
        assert not leftover.exists()

    def test_only_this_packages_reports_go(self, tmp_path):
        """Under a shared absolute directory, a workspace's packages each have their own."""
        shared = tmp_path / "reports"
        mine = shared / "core" / "3.12.xml"
        theirs = shared / "other" / "3.12.xml"
        for report in (mine, theirs):
            report.parent.mkdir(parents=True)
            report.write_text("<old/>")
        plan = RunPlan(
            versions=["3.12"], working_dir=tmp_path / "core", junit_dir=shared, package="core"
        )

        testudos_executor._clear_stale_junit(plan)

        assert not mine.exists() and theirs.exists()


class TestAVersionThatRaisesIsItsOwnFailure:
    """Both executors keep the versions that finished (#465).

    The sequential one let the exception escape, taking every finished result
    with it: a one-package run crashed, and a workspace package read as not run.
    """

    @staticmethod
    def _raising_on(failing: str):
        async def run(_plan, version, **_kwargs):
            if version == failing:
                raise PermissionError(13, "Permission denied", ".testudos")
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        return run

    @pytest.mark.parametrize("parallel", [False, True])
    async def test_the_others_keep_their_results(self, tmp_path, parallel):
        plan = RunPlan(versions=["3.12", "3.13"], working_dir=tmp_path, parallel=parallel)
        statuses = []
        execute = run_tests_parallel_async if parallel else run_tests_sequential_async

        with patch("testudos.executor.run_single_test_async", self._raising_on("3.13")):
            results = await execute(plan, lambda v, status, _r: statuses.append((v, status)))

        assert results["3.12"].success
        assert results["3.13"].failed and results["3.13"].return_code == -1
        assert results["3.13"].headline == Headline(Ending.FAILED, "error")
        assert "Permission denied" in (results["3.13"].error or "")
        assert ("3.13", TestStatus.FAILED) in statuses

    async def test_fail_fast_stops_at_it(self, tmp_path):
        plan = RunPlan(versions=["3.12", "3.13", "3.14"], working_dir=tmp_path)

        with patch("testudos.executor.run_single_test_async", self._raising_on("3.13")):
            results = await run_tests_sequential_async(plan)

        assert results["3.13"].failed
        assert results["3.14"].no_verdict

    async def test_a_version_allowed_to_fail_may_raise(self, tmp_path):
        plan = RunPlan(versions=["3.12", "3.13"], working_dir=tmp_path, allow_failure=["3.13"])

        with patch("testudos.executor.run_single_test_async", self._raising_on("3.13")):
            results = await run_tests_sequential_async(plan)

        assert results["3.13"].allowed_failure and not results["3.13"].failed

    async def test_an_exception_with_no_message_is_named(self, tmp_path):
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path)

        with patch("testudos.executor.run_single_test_async", side_effect=RuntimeError):
            results = await run_tests_sequential_async(plan)

        assert results["3.12"].error == "RuntimeError"

    async def test_a_cancellation_still_stops_the_run(self, tmp_path):
        """How Ctrl-C reaches an executor: it is not a version's failure."""
        plan = RunPlan(versions=["3.12", "3.13"], working_dir=tmp_path)

        with (
            patch("testudos.executor.run_single_test_async", side_effect=asyncio.CancelledError),
            pytest.raises(asyncio.CancelledError),
        ):
            await run_tests_sequential_async(plan)


class TestTheRunConfigIsThisPlans:
    """The rcfile the command names is written for the plan that runs (#466).

    A version run on its own used whatever rcfile was there, whichever run
    wrote it; the executors write it once for all their versions.
    """

    @staticmethod
    def _project(tmp_path):
        (tmp_path / "src" / "pkg").mkdir(parents=True)
        (tmp_path / "src" / "pkg" / "__init__.py").write_text("")
        ensure_coverage_dir(tmp_path)
        run_config_path(tmp_path).write_text("[run]\nsource =\n\telsewhere\n")

    async def test_a_version_run_on_its_own_replaces_an_earlier_one(self, tmp_path):
        self._project(tmp_path)
        plan = RunPlan(working_dir=tmp_path, versions=["3.12"], coverage=True, editable=False)
        passed = AsyncMock(return_value=_Outcome(0, None, None, 0.1))

        with patch("testudos.executor._run_process_async", passed):
            result = await run_single_test_async(plan, "3.12")

        assert result.success
        text = run_config_path(tmp_path).read_text()
        assert "elsewhere" not in text
        assert "source_pkgs = \n\tpkg\n" in text, "the installed package, by import name"

    @pytest.mark.parametrize("parallel", [False, True])
    async def test_the_executors_write_it_once(self, tmp_path, parallel):
        self._project(tmp_path)
        plan = RunPlan(
            working_dir=tmp_path, versions=["3.12", "3.13"], coverage=True, parallel=parallel
        )
        passed = AsyncMock(return_value=_Outcome(0, None, None, 0.1))
        execute = run_tests_parallel_async if parallel else run_tests_sequential_async

        with (
            patch("testudos.executor._run_process_async", passed),
            patch("testudos.executor.write_run_config_async", new_callable=AsyncMock) as write,
        ):
            results = await execute(plan)

        assert all(result.success for result in results.values())
        write.assert_awaited_once()
