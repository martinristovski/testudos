"""Tests for test execution."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from testudo.executor import (
    ExecutorError,
    TestResult,
    TestStatus,
    _build_test_command,
    check_uv_available,
    run_single_test,
    run_tests_parallel,
    run_tests_sequential,
)


class TestTestResult:
    """Tests for TestResult dataclass."""

    def test_success_result(self):
        """Test creating a successful result."""
        result = TestResult(
            version="3.11",
            success=True,
            return_code=0,
        )

        assert result.version == "3.11"
        assert result.success is True
        assert result.return_code == 0
        assert result.output is None
        assert result.error is None

    def test_failure_result(self):
        """Test creating a failed result."""
        result = TestResult(
            version="3.12",
            success=False,
            return_code=1,
            output="test output",
            error="test error",
        )

        assert result.version == "3.12"
        assert result.success is False
        assert result.return_code == 1
        assert result.output == "test output"
        assert result.error == "test error"


class TestCheckUvAvailable:
    """Tests for check_uv_available."""

    def test_uv_available(self):
        """Test when uv is available."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            assert check_uv_available() is True

    def test_uv_not_available(self):
        """Test when uv is not available."""
        with patch("subprocess.run", side_effect=FileNotFoundError):
            assert check_uv_available() is False

    def test_uv_returns_error(self):
        """Test when uv returns non-zero exit code."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1)
            assert check_uv_available() is False


class TestBuildTestCommand:
    """Tests for _build_test_command."""

    def test_basic_command(self):
        """Test building a basic test command."""
        cmd = _build_test_command(
            version="3.11",
            test_command="pytest",
            test_args=[],
        )

        assert cmd == ["uv", "run", "--isolated", "--python=3.11", "pytest"]

    def test_command_with_args(self):
        """Test building command with test arguments."""
        cmd = _build_test_command(
            version="3.12",
            test_command="pytest",
            test_args=["-v", "--tb=short"],
        )

        assert cmd == [
            "uv",
            "run",
            "--isolated",
            "--python=3.12",
            "pytest",
            "-v",
            "--tb=short",
        ]

    def test_command_with_working_dir(self):
        """Test building command with working directory."""
        cmd = _build_test_command(
            version="3.11",
            test_command="pytest",
            test_args=[],
            working_dir=Path("/path/to/project"),
        )

        assert "--directory" in cmd
        assert "/path/to/project" in cmd

    def test_custom_test_command(self):
        """Test with custom test command."""
        cmd = _build_test_command(
            version="3.11",
            test_command="python",
            test_args=["-m", "unittest", "discover"],
        )

        assert cmd == [
            "uv",
            "run",
            "--isolated",
            "--python=3.11",
            "python",
            "-m",
            "unittest",
            "discover",
        ]


class TestRunSingleTest:
    """Tests for run_single_test."""

    def test_successful_run(self):
        """Test successful test run."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0,
                stdout="test output",
                stderr="",
            )

            result = run_single_test(
                version="3.11",
                test_command="pytest",
                test_args=[],
                capture_output=True,
            )

            assert result.success is True
            assert result.return_code == 0
            assert result.version == "3.11"
            mock_run.assert_called_once()

    def test_failed_run(self):
        """Test failed test run."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=1,
                stdout="",
                stderr="test failed",
            )

            result = run_single_test(
                version="3.11",
                test_command="pytest",
                test_args=[],
                capture_output=True,
            )

            assert result.success is False
            assert result.return_code == 1

    def test_uv_not_found(self):
        """Test when uv is not found."""
        with patch("subprocess.run", side_effect=FileNotFoundError):
            result = run_single_test(
                version="3.11",
                test_command="pytest",
                test_args=[],
            )

            assert result.success is False
            assert result.return_code == -1
            assert "uv not found" in result.error

    def test_capture_output_disabled(self):
        """Test with output capture disabled."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)

            result = run_single_test(
                version="3.11",
                test_command="pytest",
                test_args=[],
                capture_output=False,
            )

            assert result.output is None
            assert result.error is None


class TestRunTestsSequential:
    """Tests for run_tests_sequential."""

    def test_all_pass(self):
        """Test when all versions pass."""
        with patch("testudo.executor.run_single_test") as mock_run:
            mock_run.side_effect = [
                TestResult(version="3.11", success=True, return_code=0),
                TestResult(version="3.12", success=True, return_code=0),
                TestResult(version="3.13", success=True, return_code=0),
            ]

            results = run_tests_sequential(
                versions=["3.11", "3.12", "3.13"],
                test_command="pytest",
                test_args=[],
            )

            assert len(results) == 3
            assert all(r.success for r in results.values())

    def test_one_fails_fail_fast(self):
        """Test fail-fast behavior when one version fails."""
        with patch("testudo.executor.run_single_test") as mock_run:
            mock_run.side_effect = [
                TestResult(version="3.11", success=True, return_code=0),
                TestResult(version="3.12", success=False, return_code=1),
                # 3.13 should not be called
            ]

            results = run_tests_sequential(
                versions=["3.11", "3.12", "3.13"],
                test_command="pytest",
                test_args=[],
                fail_fast=True,
            )

            assert len(results) == 2
            assert results["3.11"].success is True
            assert results["3.12"].success is False
            assert "3.13" not in results

    def test_one_fails_continue(self):
        """Test continuing after failure when fail_fast=False."""
        with patch("testudo.executor.run_single_test") as mock_run:
            mock_run.side_effect = [
                TestResult(version="3.11", success=True, return_code=0),
                TestResult(version="3.12", success=False, return_code=1),
                TestResult(version="3.13", success=True, return_code=0),
            ]

            results = run_tests_sequential(
                versions=["3.11", "3.12", "3.13"],
                test_command="pytest",
                test_args=[],
                fail_fast=False,
            )

            assert len(results) == 3
            assert results["3.11"].success is True
            assert results["3.12"].success is False
            assert results["3.13"].success is True

    def test_empty_versions(self):
        """Test with empty versions list."""
        results = run_tests_sequential(
            versions=[],
            test_command="pytest",
            test_args=[],
        )

        assert results == {}

    def test_passes_working_dir(self):
        """Test that working directory is passed correctly."""
        with patch("testudo.executor.run_single_test") as mock_run:
            mock_run.return_value = TestResult(
                version="3.11", success=True, return_code=0
            )
            working_dir = Path("/test/path")

            run_tests_sequential(
                versions=["3.11"],
                test_command="pytest",
                test_args=["-v"],
                working_dir=working_dir,
            )

            mock_run.assert_called_once_with(
                version="3.11",
                test_command="pytest",
                test_args=["-v"],
                working_dir=working_dir,
                capture_output=False,
            )


class TestTestStatus:
    """Tests for TestStatus enum."""

    def test_status_values(self):
        """Test that all status values exist."""
        assert TestStatus.PENDING.value == "pending"
        assert TestStatus.RUNNING.value == "running"
        assert TestStatus.PASSED.value == "passed"
        assert TestStatus.FAILED.value == "failed"


class TestRunTestsParallel:
    """Tests for run_tests_parallel."""

    def test_all_pass(self):
        """Test when all versions pass."""
        with patch("testudo.executor.run_single_test") as mock_run:
            # Return successful results for each version
            def mock_test(version, test_command, test_args, working_dir, capture_output):
                return TestResult(version=version, success=True, return_code=0, duration=1.0)

            mock_run.side_effect = mock_test

            results = run_tests_parallel(
                versions=["3.11", "3.12", "3.13"],
                test_command="pytest",
                test_args=[],
            )

            assert len(results) == 3
            assert all(r.success for r in results.values())
            assert "3.11" in results
            assert "3.12" in results
            assert "3.13" in results

    def test_one_fails(self):
        """Test when one version fails."""
        with patch("testudo.executor.run_single_test") as mock_run:
            def mock_test(version, test_command, test_args, working_dir, capture_output):
                if version == "3.12":
                    return TestResult(version=version, success=False, return_code=1, duration=1.0)
                return TestResult(version=version, success=True, return_code=0, duration=1.0)

            mock_run.side_effect = mock_test

            results = run_tests_parallel(
                versions=["3.11", "3.12", "3.13"],
                test_command="pytest",
                test_args=[],
            )

            # All versions should be tested (no fail-fast in parallel)
            assert len(results) == 3
            assert results["3.11"].success is True
            assert results["3.12"].success is False
            assert results["3.13"].success is True

    def test_empty_versions(self):
        """Test with empty versions list."""
        results = run_tests_parallel(
            versions=[],
            test_command="pytest",
            test_args=[],
        )

        assert results == {}

    def test_max_workers(self):
        """Test that max_workers is respected."""
        call_count = 0

        with patch("testudo.executor.run_single_test") as mock_run:
            def mock_test(version, test_command, test_args, working_dir, capture_output):
                nonlocal call_count
                call_count += 1
                return TestResult(version=version, success=True, return_code=0, duration=0.1)

            mock_run.side_effect = mock_test

            results = run_tests_parallel(
                versions=["3.11", "3.12", "3.13"],
                test_command="pytest",
                test_args=[],
                max_workers=2,  # Limit to 2 workers
            )

            assert len(results) == 3
            assert call_count == 3  # All versions should still be tested

    def test_status_callback(self):
        """Test that status callback is called correctly."""
        status_updates = []

        def track_status(version, status, result):
            status_updates.append((version, status, result))

        with patch("testudo.executor.run_single_test") as mock_run:
            def mock_test(version, test_command, test_args, working_dir, capture_output):
                return TestResult(version=version, success=True, return_code=0, duration=0.1)

            mock_run.side_effect = mock_test

            run_tests_parallel(
                versions=["3.11"],
                test_command="pytest",
                test_args=[],
                on_status_change=track_status,
            )

        # Should have PENDING, RUNNING, and PASSED updates
        statuses = [s[1] for s in status_updates]
        assert TestStatus.PENDING in statuses
        assert TestStatus.RUNNING in statuses
        assert TestStatus.PASSED in statuses

    def test_captures_output(self):
        """Test that output is captured in parallel mode."""
        with patch("testudo.executor.run_single_test") as mock_run:
            def mock_test(version, test_command, test_args, working_dir, capture_output):
                # Verify capture_output is True
                assert capture_output is True
                return TestResult(
                    version=version,
                    success=True,
                    return_code=0,
                    output="captured output",
                    duration=0.1,
                )

            mock_run.side_effect = mock_test

            results = run_tests_parallel(
                versions=["3.11"],
                test_command="pytest",
                test_args=[],
            )

            assert results["3.11"].output == "captured output"

    def test_passes_working_dir(self):
        """Test that working directory is passed correctly."""
        with patch("testudo.executor.run_single_test") as mock_run:
            def mock_test(version, test_command, test_args, working_dir, capture_output):
                assert working_dir == Path("/test/path")
                return TestResult(version=version, success=True, return_code=0, duration=0.1)

            mock_run.side_effect = mock_test

            run_tests_parallel(
                versions=["3.11"],
                test_command="pytest",
                test_args=["-v"],
                working_dir=Path("/test/path"),
            )

            mock_run.assert_called_once()

    def test_handles_exception(self):
        """Test that exceptions in tests are handled gracefully."""
        with patch("testudo.executor.run_single_test") as mock_run:
            def mock_test(version, test_command, test_args, working_dir, capture_output):
                if version == "3.12":
                    raise RuntimeError("Unexpected error")
                return TestResult(version=version, success=True, return_code=0, duration=0.1)

            mock_run.side_effect = mock_test

            results = run_tests_parallel(
                versions=["3.11", "3.12", "3.13"],
                test_command="pytest",
                test_args=[],
            )

            # All versions should have results
            assert len(results) == 3
            assert results["3.11"].success is True
            assert results["3.12"].success is False
            assert "Unexpected error" in results["3.12"].error
            assert results["3.13"].success is True
