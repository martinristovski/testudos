"""CLI entry point for testudo.

This module provides the command-line interface for testudo,
built using typer with rich output formatting.
"""

import asyncio
from pathlib import Path
from typing import Annotated

import typer
from rich.live import Live
from rich.table import Table

from testudo.executor import (
    ExecutorError,
    TestResult,
    TestStatus,
    check_uv_available,
)
from testudo.justfile import JustfileGenerationError, init_project
from testudo.runner import RunOptions, RunPlan, TestRunner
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


def _display_dry_run(plan: RunPlan) -> None:
    """Display what would be executed in dry-run mode.

    Args:
        plan: The run plan to display
    """
    console.print("[bold]Dry run mode - no tests will be executed[/bold]\n")

    # Summary table
    table = Table(title="Test Plan")
    table.add_column("Setting", style="cyan")
    table.add_column("Value")

    table.add_row("Python versions", ", ".join(plan.versions))
    table.add_row("Test command", plan.test_command)
    table.add_row("Test args", " ".join(plan.test_args) if plan.test_args else "(none)")
    table.add_row("Working directory", str(plan.working_dir))
    table.add_row("Execution mode", "parallel" if plan.parallel else "sequential")
    if plan.parallel and plan.max_jobs:
        table.add_row("Max parallel jobs", str(plan.max_jobs))

    console.print(table)

    # Commands that would be executed
    console.print("\n[bold]Commands that would be executed:[/bold]")
    for cmd in plan.commands:
        console.print(f"  [dim]$[/dim] {cmd}")


async def _run_parallel_with_display_async(
    runner: TestRunner,
    options: RunOptions,
) -> dict[str, TestResult]:
    """Run tests in parallel with a live progress display using asyncio.

    Uses asyncio for test execution and a background task for display updates,
    eliminating the nested threading model used in the sync version.

    Args:
        runner: The test runner instance
        options: Run options

    Returns:
        Dictionary of test results
    """
    progress = ParallelProgressDisplay(runner.versions)

    def on_status_change(version: str, status: TestStatus, result: TestResult | None) -> None:
        progress.update(version, status, result)

    # Run with live display
    with Live(progress.render(), console=console, refresh_per_second=10) as live:
        # Flag to signal when tests are complete
        tests_complete = asyncio.Event()

        async def update_display():
            """Background task to update the display periodically."""
            while not tests_complete.is_set():
                live.update(progress.render())
                await asyncio.sleep(0.1)

        # Start display updates in background
        display_task = asyncio.create_task(update_display())

        try:
            # Run tests asynchronously
            results = await runner.run_async(
                options=options,
                on_status_change=on_status_change,
            )
        finally:
            # Signal display task to stop and wait for it
            tests_complete.set()
            await display_task

        # Final update
        live.update(progress.render())

    return results


def _run_parallel_with_display(
    runner: TestRunner,
    options: RunOptions,
) -> dict[str, TestResult]:
    """Run tests in parallel with a live progress display.

    This is a synchronous wrapper around the async implementation.

    Args:
        runner: The test runner instance
        options: Run options

    Returns:
        Dictionary of test results
    """
    return asyncio.run(_run_parallel_with_display_async(runner, options))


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
        list[str] | None,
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
        int | None,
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
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            "-n",
            help="Show what would be executed without running tests",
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
        testudo run --dry-run
    """
    # Check uv is available (skip for dry-run)
    if not dry_run and not check_uv_available():
        print_error("uv not found. Install from [link]https://docs.astral.sh/uv/[/link]")
        raise typer.Exit(1)

    # Create the test runner
    try:
        runner = TestRunner(
            project_path=path,
            explicit_versions=python,
        )
    except Exception as e:
        print_error(f"Loading config: {e}")
        raise typer.Exit(1)

    # Resolve versions
    try:
        test_versions = runner.versions
    except VersionResolutionError as e:
        print_error(str(e))
        raise typer.Exit(1)

    if not test_versions:
        print_error("No Python versions to test")
        raise typer.Exit(1)

    # Create run options
    options = RunOptions(
        parallel=parallel or runner.config.parallel,
        max_jobs=jobs if jobs is not None else runner.config.max_jobs,
        fail_fast=fail_fast,
        verbose=verbose,
        dry_run=dry_run,
    )

    # Get the execution plan
    plan = runner.plan(options)

    # Handle dry-run mode
    if dry_run:
        _display_dry_run(plan)
        return

    # Display versions being tested
    mode = "parallel" if options.parallel else "sequential"
    print_info(f"[bold]Testing Python versions:[/bold] {', '.join(test_versions)} ({mode})")
    if verbose:
        print_info(
            f"[dim]Test command:[/dim] {runner.config.test_command} {' '.join(runner.config.test_args)}"
        )
        print_info(f"[dim]Working directory:[/dim] {path}")
        if options.parallel and options.max_jobs:
            print_info(f"[dim]Max parallel jobs:[/dim] {options.max_jobs}")
    print_info("")

    # Run tests
    try:
        if options.parallel:
            results = _run_parallel_with_display(runner, options)
        else:
            results = runner.run(options)
    except ExecutorError as e:
        print_error(str(e))
        raise typer.Exit(1)

    # Display results
    print_info("")
    display_results(results)

    # Show captured output for failed tests in parallel mode
    if options.parallel:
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
        bool | None,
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
