"""Test execution for testudo.

This module handles running tests across multiple Python versions
using uv's isolated environment feature.
"""

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass
class TestResult:
    """Result of running tests for a single Python version.

    Attributes:
        version: The Python version that was tested
        success: Whether the tests passed
        return_code: The exit code from the test command
        output: Captured stdout from the test run (if captured)
        error: Captured stderr from the test run (if captured)
    """

    version: str
    success: bool
    return_code: int
    output: str | None = None
    error: str | None = None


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

    try:
        result = subprocess.run(
            cmd,
            capture_output=capture_output,
            text=True,
            cwd=working_dir,
        )

        return TestResult(
            version=version,
            success=result.returncode == 0,
            return_code=result.returncode,
            output=result.stdout if capture_output else None,
            error=result.stderr if capture_output else None,
        )
    except FileNotFoundError:
        return TestResult(
            version=version,
            success=False,
            return_code=-1,
            error="uv not found. Install from https://docs.astral.sh/uv/",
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


class ExecutorError(Exception):
    """Raised when test execution fails."""

    pass
