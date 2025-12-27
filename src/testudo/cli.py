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

from testudo.coverage import (
    CoverageError,
    check_coverage_available,
    generate_coverage_report,
    get_combined_coverage_path,
    list_coverage_data_files,
    run_coverage_combine,
    clean_coverage_data,
)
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
    display_coverage_reports,
    display_coverage_summary,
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
    table.add_row("Coverage", "enabled" if plan.coverage else "disabled")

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


async def _handle_coverage_reporting_async(
    working_dir: Path,
    versions: list[str],
    report_formats: list[str],
    fail_under: float | None,
    combine: bool,
) -> bool:
    """Handle coverage combining and reporting after tests complete.

    Args:
        working_dir: Project working directory
        versions: Python versions that were tested
        report_formats: Report formats to generate
        fail_under: Minimum coverage percentage
        combine: Whether to combine coverage data

    Returns:
        True if coverage check passed, False if failed
    """
    from testudo.coverage import get_coverage_data_path

    # Get coverage data files
    data_files = [get_coverage_data_path(working_dir, v) for v in versions]
    existing_files = [f for f in data_files if f.exists()]

    if not existing_files:
        print_error("No coverage data files found")
        return False

    # Combine coverage if multiple versions or if explicitly requested
    if combine and len(existing_files) > 1:
        print_info("[bold]Combining coverage data...[/bold]")
        combine_result = await run_coverage_combine(working_dir, existing_files)
        if not combine_result.success:
            print_error(f"Failed to combine coverage: {combine_result.error}")
            return False
        data_file = combine_result.data_file
    else:
        # Use the first (or only) coverage file
        data_file = existing_files[0]

    if data_file is None:
        print_error("No coverage data file available")
        return False

    # Generate reports
    print_info("[bold]Generating coverage report...[/bold]")
    report_result = await generate_coverage_report(
        working_dir, data_file, report_formats, fail_under
    )

    if report_result.summary:
        print_info("")
        display_coverage_summary(report_result.summary)

    if report_result.report_paths:
        display_coverage_reports(report_result.report_paths)

    if not report_result.success:
        print_error(report_result.error or "Coverage check failed")
        return False

    return True


def _handle_coverage_reporting(
    working_dir: Path,
    versions: list[str],
    report_formats: list[str],
    fail_under: float | None,
    combine: bool,
) -> bool:
    """Synchronous wrapper for coverage reporting.

    Args:
        working_dir: Project working directory
        versions: Python versions that were tested
        report_formats: Report formats to generate
        fail_under: Minimum coverage percentage
        combine: Whether to combine coverage data

    Returns:
        True if coverage check passed, False if failed
    """
    return asyncio.run(
        _handle_coverage_reporting_async(working_dir, versions, report_formats, fail_under, combine)
    )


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
    coverage: Annotated[
        bool,
        typer.Option(
            "--coverage",
            "-c",
            help="Collect test coverage data",
        ),
    ] = False,
    coverage_report: Annotated[
        list[str] | None,
        typer.Option(
            "--coverage-report",
            help="Coverage report format(s): term, term-missing, html, xml, json, lcov",
        ),
    ] = None,
    coverage_fail_under: Annotated[
        float | None,
        typer.Option(
            "--coverage-fail-under",
            help="Fail if coverage percentage is below this threshold",
            min=0,
            max=100,
        ),
    ] = None,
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
        testudo run --coverage --coverage-report html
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

    # Determine coverage settings
    enable_coverage = coverage or runner.config.coverage
    report_formats = coverage_report if coverage_report else runner.config.coverage_report
    fail_under = coverage_fail_under if coverage_fail_under is not None else runner.config.coverage_fail_under

    # Check coverage is available if enabled
    if enable_coverage and not dry_run and not check_coverage_available():
        print_error(
            "coverage not found. Install with: pip install coverage\n"
            "Or add coverage to your project dependencies."
        )
        raise typer.Exit(1)

    # Create run options
    options = RunOptions(
        parallel=parallel or runner.config.parallel,
        max_jobs=jobs if jobs is not None else runner.config.max_jobs,
        fail_fast=fail_fast,
        verbose=verbose,
        dry_run=dry_run,
        coverage=enable_coverage,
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
    if enable_coverage:
        print_info("[bold]Coverage:[/bold] enabled")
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

    # Handle coverage reporting
    coverage_failed = False
    if enable_coverage and all(r.success for r in results.values()):
        print_info("")
        coverage_success = _handle_coverage_reporting(
            path, test_versions, report_formats, fail_under, runner.config.coverage_combine
        )
        if not coverage_success:
            coverage_failed = True

    # Exit with error if any tests failed or coverage check failed
    if not all(r.success for r in results.values()) or coverage_failed:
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


# Coverage subcommand group
coverage_app = typer.Typer(
    name="coverage",
    help="Coverage data management commands",
)
app.add_typer(coverage_app, name="coverage")


@coverage_app.command("combine")
def coverage_combine(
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
    """Combine coverage data from multiple Python versions.

    This command combines coverage data files generated by running
    tests with --coverage across multiple Python versions.

    Example:
        testudo coverage combine
        testudo coverage combine ./my-package
    """
    if not check_coverage_available():
        print_error("coverage not found. Install with: pip install coverage")
        raise typer.Exit(1)

    data_files = list_coverage_data_files(path)
    if not data_files:
        print_error("No coverage data files found. Run tests with --coverage first.")
        raise typer.Exit(1)

    print_info(f"[bold]Found {len(data_files)} coverage data file(s)[/bold]")
    for f in data_files:
        print_info(f"  {f.name}")

    async def do_combine():
        return await run_coverage_combine(path, data_files)

    result = asyncio.run(do_combine())

    if result.success:
        print_info(f"\n[green]Combined coverage data:[/green] {result.data_file}")
    else:
        print_error(result.error or "Failed to combine coverage data")
        raise typer.Exit(1)


@coverage_app.command("report")
def coverage_report_cmd(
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
    format: Annotated[
        list[str],
        typer.Option(
            "--format",
            "-f",
            help="Report format(s): term, term-missing, html, xml, json, lcov",
        ),
    ] = ["term"],
    fail_under: Annotated[
        float | None,
        typer.Option(
            "--fail-under",
            help="Fail if coverage percentage is below this threshold",
            min=0,
            max=100,
        ),
    ] = None,
) -> None:
    """Generate coverage report from collected data.

    Generates a coverage report from the combined coverage data.
    If no combined data exists, uses the most recent version-specific data.

    Example:
        testudo coverage report
        testudo coverage report --format html --format xml
        testudo coverage report --fail-under 80
    """
    if not check_coverage_available():
        print_error("coverage not found. Install with: pip install coverage")
        raise typer.Exit(1)

    # Try to find coverage data
    combined_path = get_combined_coverage_path(path)
    if combined_path.exists():
        data_file = combined_path
        print_info(f"[bold]Using combined coverage data:[/bold] {data_file}")
    else:
        data_files = list_coverage_data_files(path)
        if not data_files:
            print_error("No coverage data found. Run tests with --coverage first.")
            raise typer.Exit(1)
        data_file = data_files[-1]  # Use most recent
        print_info(f"[bold]Using coverage data:[/bold] {data_file}")

    async def do_report():
        return await generate_coverage_report(path, data_file, format, fail_under)

    result = asyncio.run(do_report())

    if result.summary:
        print_info("")
        display_coverage_summary(result.summary)

    if result.report_paths:
        display_coverage_reports(result.report_paths)

    if not result.success:
        print_error(result.error or "Coverage check failed")
        raise typer.Exit(1)


@coverage_app.command("clean")
def coverage_clean(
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
    """Remove all coverage data files.

    Removes the .testudo/coverage directory and all coverage data.

    Example:
        testudo coverage clean
        testudo coverage clean ./my-package
    """
    from testudo.coverage import COVERAGE_DIR

    coverage_dir = path / COVERAGE_DIR
    if not coverage_dir.exists():
        print_info("No coverage data to clean")
        return

    clean_coverage_data(path)
    print_info(f"[green]Cleaned coverage data from:[/green] {coverage_dir}")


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
