"""Test execution for testudo.

This module handles running tests across multiple Python versions
using uv's isolated environment feature.
"""

import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable


class TestStatus(Enum):
    """Status of a test run."""

    PENDING = "pending"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"


@dataclass
class TestResult:
    """Result of running tests for a single Python version.

    Attributes:
        version: The Python version that was tested
        success: Whether the tests passed
        return_code: The exit code from the test command
        output: Captured stdout from the test run (if captured)
        error: Captured stderr from the test run (if captured)
        duration: How long the test took in seconds (if measured)
    """

    version: str
    success: bool
    return_code: int
    output: str | None = None
    error: str | None = None
    duration: float | None = None


def check_uv_available() -> bool:
    """Check if uv is available on the system.

    Returns:
        True if uv is available, False otherwise
    """
    try:
        result = subprocess.run(
            ["uv", "--version"],
            capture_output=True,
            text=True,
        )
        return result.returncode == 0
    except FileNotFoundError:
        return False


def _build_test_command(
    version: str,
    test_command: str,
    test_args: list[str],
    working_dir: Path | None = None,
) -> list[str]:
    """Build the uv run command for a specific Python version.

    Args:
        version: Python version (e.g., "3.11")
        test_command: Test command to run (e.g., "pytest")
        test_args: Additional arguments for the test command
        working_dir: Working directory (optional, for setting --directory)

    Returns:
        List of command arguments
    """
    cmd = [
        "uv",
        "run",
        "--isolated",
        f"--python={version}",
    ]

    if working_dir:
        cmd.extend(["--directory", str(working_dir)])

    cmd.append(test_command)
    cmd.extend(test_args)

    return cmd


def run_single_test(
    version: str,
    test_command: str,
    test_args: list[str],
    working_dir: Path | None = None,
    capture_output: bool = False,
) -> TestResult:
    """Run tests for a single Python version.

    Args:
        version: Python version to test (e.g., "3.11")
        test_command: Test command to run (e.g., "pytest")
        test_args: Additional arguments for the test command
        working_dir: Working directory for test execution
        capture_output: Whether to capture stdout/stderr

    Returns:
        TestResult with the outcome
    """
    cmd = _build_test_command(version, test_command, test_args, working_dir)

    start_time = time.time()
    try:
        result = subprocess.run(
            cmd,
            capture_output=capture_output,
            text=True,
            cwd=working_dir,
        )
        duration = time.time() - start_time

        return TestResult(
            version=version,
            success=result.returncode == 0,
            return_code=result.returncode,
            output=result.stdout if capture_output else None,
            error=result.stderr if capture_output else None,
            duration=duration,
        )
    except FileNotFoundError:
        duration = time.time() - start_time
        return TestResult(
            version=version,
            success=False,
            return_code=-1,
            error="uv not found. Install from https://docs.astral.sh/uv/",
            duration=duration,
        )


def run_tests_sequential(
    versions: list[str],
    test_command: str,
    test_args: list[str],
    working_dir: Path | None = None,
    fail_fast: bool = True,
    capture_output: bool = False,
) -> dict[str, TestResult]:
    """Run tests sequentially on each Python version.

    Args:
        versions: List of Python versions to test
        test_command: Test command to run (e.g., "pytest")
        test_args: Additional arguments for the test command
        working_dir: Working directory for test execution
        fail_fast: Stop immediately when a test fails (default: True)
        capture_output: Whether to capture stdout/stderr (default: False)

    Returns:
        Dictionary mapping version to TestResult
    """
    results: dict[str, TestResult] = {}

    for version in versions:
        result = run_single_test(
            version=version,
            test_command=test_command,
            test_args=test_args,
            working_dir=working_dir,
            capture_output=capture_output,
        )
        results[version] = result

        if fail_fast and not result.success:
            # Stop on first failure
            break

    return results


def run_tests_parallel(
    versions: list[str],
    test_command: str,
    test_args: list[str],
    working_dir: Path | None = None,
    max_workers: int | None = None,
    on_status_change: Callable[[str, TestStatus, TestResult | None], None] | None = None,
) -> dict[str, TestResult]:
    """Run tests in parallel across Python versions.

    Uses ThreadPoolExecutor to run tests concurrently. Output is captured
    to avoid interleaved output. Progress can be tracked via the callback.

    Args:
        versions: List of Python versions to test
        test_command: Test command to run (e.g., "pytest")
        test_args: Additional arguments for the test command
        working_dir: Working directory for test execution
        max_workers: Maximum number of parallel jobs (default: number of versions)
        on_status_change: Optional callback for status updates.
            Called with (version, status, result) where result is None for
            PENDING/RUNNING status and TestResult for PASSED/FAILED.

    Returns:
        Dictionary mapping version to TestResult
    """
    results: dict[str, TestResult] = {}

    if not versions:
        return results

    # Initialize all versions as pending
    if on_status_change:
        for version in versions:
            on_status_change(version, TestStatus.PENDING, None)

    def run_single(version: str) -> TestResult:
        # Notify that we're starting
        if on_status_change:
            on_status_change(version, TestStatus.RUNNING, None)

        result = run_single_test(
            version=version,
            test_command=test_command,
            test_args=test_args,
            working_dir=working_dir,
            capture_output=True,  # Always capture for parallel to avoid interleaving
        )

        # Notify completion
        if on_status_change:
            status = TestStatus.PASSED if result.success else TestStatus.FAILED
            on_status_change(version, status, result)

        return result

    # Use the specified max_workers, or default to number of versions
    workers = max_workers if max_workers is not None else len(versions)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        # Submit all tasks
        future_to_version = {
            executor.submit(run_single, version): version for version in versions
        }

        # Collect results as they complete
        for future in as_completed(future_to_version):
            version = future_to_version[future]
            try:
                result = future.result()
                results[version] = result
            except Exception as e:
                # Handle unexpected errors
                results[version] = TestResult(
                    version=version,
                    success=False,
                    return_code=-1,
                    error=str(e),
                )

    return results


class ExecutorError(Exception):
    """Raised when test execution fails."""

    pass
