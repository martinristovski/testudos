"""CLI entry point for testudo.

This module provides the command-line interface for testudo,
built using typer with rich output formatting.
"""

import threading
import time
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.live import Live

from testudo.config import TestudoConfig
from testudo.executor import (
    ExecutorError,
    TestResult,
    TestStatus,
    check_uv_available,
    run_tests_parallel,
    run_tests_sequential,
)
from testudo.justfile import JustfileGenerationError, init_project
from testudo.ui import (
    ParallelProgressDisplay,
    console,
    display_init_success,
    display_results,
    display_versions_table,
    print_error,
    print_info,
)
from testudo.versions import (
    VersionResolutionError,
    get_supported_python_versions,
    resolve_test_versions,
)

# Create the typer app
app = typer.Typer(
    name="testudo",
    help="Testudo - Multi-Python version test harness",
    add_completion=False,
)


def _run_parallel_with_display(
    test_versions: list[str],
    test_command: str,
    test_args: list[str],
    working_dir: Path,
    max_jobs: int | None,
    verbose: bool,
) -> dict[str, TestResult]:
    """Run tests in parallel with a live progress display.

    Args:
        test_versions: Python versions to test
        test_command: Test command to run
        test_args: Additional test arguments
        working_dir: Working directory
        max_jobs: Maximum parallel jobs
        verbose: Whether to show verbose output

    Returns:
        Dictionary of test results
    """
    progress = ParallelProgressDisplay(test_versions)

    def on_status_change(
        version: str, status: TestStatus, result: TestResult | None
    ) -> None:
        progress.update(version, status, result)

    # Run with live display
    with Live(progress.render(), console=console, refresh_per_second=10) as live:
        # Start parallel execution in a thread so we can update the display
        results: dict[str, TestResult] = {}

        def run_tests():
            nonlocal results
            results = run_tests_parallel(
                versions=test_versions,
                test_command=test_command,
                test_args=test_args,
                working_dir=working_dir,
                max_workers=max_jobs,
                on_status_change=on_status_change,
            )

        test_thread = threading.Thread(target=run_tests)
        test_thread.start()

        # Update display while tests are running
        while test_thread.is_alive():
            live.update(progress.render())
            time.sleep(0.1)

        test_thread.join()
        # Final update
        live.update(progress.render())

    return results


@app.command()
def run(
    path: Annotated[
        Path,
        typer.Argument(
            help="Path to the Python package to test",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ] = Path("."),
    python: Annotated[
        Optional[list[str]],
        typer.Option(
            "--python",
            "-p",
            help="Python version(s) to test (can be repeated)",
        ),
    ] = None,
    fail_fast: Annotated[
        bool,
        typer.Option(
            "--fail-fast/--no-fail-fast",
            "-f/-F",
            help="Stop immediately when a test fails (sequential mode only)",
        ),
    ] = True,
    parallel: Annotated[
        bool,
        typer.Option(
            "--parallel",
            "-P",
            help="Run tests in parallel across Python versions",
        ),
    ] = False,
    jobs: Annotated[
        Optional[int],
        typer.Option(
            "--jobs",
            "-j",
            help="Maximum number of parallel jobs (default: number of versions)",
            min=1,
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Show verbose output",
        ),
    ] = False,
) -> None:
    """Run tests across multiple Python versions.

    This command runs your test suite using uv's isolated environments
    for each Python version, ensuring clean test execution.

    Example:
        testudo run
        testudo run ./my-package
        testudo run --python 3.11 --python 3.12
        testudo run --parallel --jobs 4
    """
    # Check uv is available
    if not check_uv_available():
        print_error(
            "uv not found. Install from [link]https://docs.astral.sh/uv/[/link]"
        )
        raise typer.Exit(1)

    pyproject_path = path / "pyproject.toml"

    # Load configuration
    try:
        config = TestudoConfig.from_pyproject(pyproject_path)
    except Exception as e:
        print_error(f"Loading config: {e}")
        raise typer.Exit(1)

    # Resolve versions
    try:
        explicit_versions = python or config.python_versions
        test_versions = resolve_test_versions(
            pyproject_path=pyproject_path,
            explicit_versions=explicit_versions,
        )
    except VersionResolutionError as e:
        print_error(str(e))
        raise typer.Exit(1)

    if not test_versions:
        print_error("No Python versions to test")
        raise typer.Exit(1)

    # Determine whether to use parallel execution
    use_parallel = parallel or config.parallel
    max_jobs = jobs if jobs is not None else config.max_jobs

    # Display versions being tested
    mode = "parallel" if use_parallel else "sequential"
    print_info(
        f"[bold]Testing Python versions:[/bold] {', '.join(test_versions)} ({mode})"
    )
    if verbose:
        print_info(f"[dim]Test command:[/dim] {config.test_command} {' '.join(config.test_args)}")
        print_info(f"[dim]Working directory:[/dim] {path}")
        if use_parallel and max_jobs:
            print_info(f"[dim]Max parallel jobs:[/dim] {max_jobs}")
    print_info("")

    # Run tests
    try:
        if use_parallel:
            results = _run_parallel_with_display(
                test_versions=test_versions,
                test_command=config.test_command,
                test_args=config.test_args,
                working_dir=path,
                max_jobs=max_jobs,
                verbose=verbose,
            )
        else:
            results = run_tests_sequential(
                versions=test_versions,
                test_command=config.test_command,
                test_args=config.test_args,
                working_dir=path,
                fail_fast=fail_fast,
                capture_output=False,  # Show test output in real-time
            )
    except ExecutorError as e:
        print_error(str(e))
        raise typer.Exit(1)

    # Display results
    print_info("")
    display_results(results)

    # Show captured output for failed tests in parallel mode
    if use_parallel:
        failed_results = [r for r in results.values() if not r.success]
        if failed_results and verbose:
            console.print("\n[bold red]Failed test output:[/bold red]")
            for result in failed_results:
                console.print(f"\n[bold]Python {result.version}:[/bold]")
                if result.output:
                    console.print(result.output)
                if result.error:
                    console.print(f"[red]{result.error}[/red]")

    # Exit with error if any tests failed
    if not all(r.success for r in results.values()):
        raise typer.Exit(1)


@app.command()
def versions(
    path: Annotated[
        Path,
        typer.Argument(
            help="Path to the Python package",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Show Python versions that would be tested.

    Displays a table showing which Python versions are supported
    and which are compatible with the package's requires-python.

    Example:
        testudo versions
        testudo versions ./my-package
    """
    pyproject_path = path / "pyproject.toml"

    # Get supported versions
    try:
        supported = get_supported_python_versions()
    except Exception as e:
        print_error(f"Fetching supported versions: {e}")
        raise typer.Exit(1)

    # Get versions that would be tested
    try:
        test_versions = resolve_test_versions(pyproject_path)
    except VersionResolutionError as e:
        print_error(str(e))
        raise typer.Exit(1)

    display_versions_table(supported, test_versions)


@app.command()
def init(
    path: Annotated[
        Path,
        typer.Argument(
            help="Path to the Python package",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ] = Path("."),
    parallel: Annotated[
        Optional[bool],
        typer.Option(
            "--parallel/--no-parallel",
            "-P",
            help="Use parallel execution in generated Justfile",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="Overwrite existing Justfile",
        ),
    ] = False,
) -> None:
    """Initialize testudo for a project.

    Generates a Justfile with recipes for testing across multiple
    Python versions using uv's isolated environments.

    Example:
        testudo init
        testudo init ./my-package
        testudo init --parallel
        testudo init --force
    """
    try:
        justfile_path = init_project(
            project_path=path,
            parallel=parallel,
            force=force,
        )
        display_init_success(str(justfile_path))
    except JustfileGenerationError as e:
        print_error(str(e))
        raise typer.Exit(1)


@app.callback()
def main() -> None:
    """Testudo - Multi-Python version test harness.

    A testing harness for Python packages that is a thin wrapper
    around just and uv. It automatically determines which Python
    versions to test based on currently supported versions and
    your package's requires-python setting.
    """
    pass


if __name__ == "__main__":
    app()
