"""CLI entry point for testudos.

This module provides the command-line interface for testudos,
built using typer with rich output formatting.
"""

import asyncio
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from rich.live import Live
from rich.table import Table

from testudos import ui
from testudos.config import TestudosConfig
from testudos.coverage import (
    CoverageResult,
    check_coverage_available,
    clean_coverage_data,
    generate_coverage_report,
    get_combined_coverage_path,
    list_coverage_data_files,
    run_coverage_combine,
)
from testudos.executor import (
    CommandValidationError,
    TestResult,
    TestStatus,
    check_uv_available,
)
from testudos.multi_runner import MultiPackageRunner
from testudos.output import build_dry_run_json, build_run_result_json, write_json_output
from testudos.runner import RunOptions, RunPlan, TestRunner
from testudos.ui import (
    MultiPackageProgressDisplay,
    ParallelProgressDisplay,
    configure_console,
    display_coverage_reports,
    display_coverage_summary,
    display_multi_package_results,
    display_results,
    display_versions_table,
    print_error,
    print_info,
    print_warning,
)
from testudos.versions import (
    VersionResolutionError,
    get_supported_versions,
    resolve_test_versions,
)
from testudos.workspace import WorkspaceConfig, WorkspaceResult

# Create the typer app
app = typer.Typer(
    name="testudos",
    help="Testudos - Multi-Python version test harness",
    add_completion=True,
)


def _offline_from_env() -> bool:
    """Check whether offline mode is requested via the TESTUDOS_OFFLINE env var."""
    value = os.environ.get("TESTUDOS_OFFLINE", "")
    return value.lower() not in ("", "0", "false")


def _display_dry_run(plan: RunPlan) -> None:
    """Display what would be executed in dry-run mode.

    Args:
        plan: The run plan to display
    """
    ui.console.print("[bold]Dry run mode - no tests will be executed[/bold]\n")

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
    if plan.parallel:
        table.add_row("Max concurrent uv processes", str(plan.max_concurrency))
    table.add_row("Timeout", f"{plan.timeout}s per version" if plan.timeout else "disabled")
    table.add_row("Coverage", "enabled" if plan.coverage else "disabled")

    ui.console.print(table)

    # Commands that would be executed
    ui.console.print("\n[bold]Commands that would be executed:[/bold]")
    for cmd in plan.commands:
        ui.console.print(f"  [dim]$[/dim] {cmd}")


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
    with Live(progress.render(), console=ui.console, refresh_per_second=10) as live:
        # Flag to signal when tests are complete
        tests_complete = asyncio.Event()

        async def update_display() -> None:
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


def _run_sequential_with_display(
    runner: TestRunner,
    options: RunOptions,
    test_versions: list[str],
    quiet: bool,
) -> dict[str, TestResult]:
    """Run tests sequentially, printing progress before/after each version.

    Test output for sequential mode streams directly to the terminal
    (capture_output=False), so a live-updating table isn't usable here.
    Instead, a status line is printed before each version starts and a
    result line (with running progress count) is printed after it finishes.

    Args:
        runner: The test runner instance
        options: Run options
        test_versions: The Python versions being tested (for progress totals)
        quiet: Suppress the "Testing Python X..." header lines

    Returns:
        Dictionary of test results
    """
    total = len(test_versions)
    completed = 0

    def on_status_change(version: str, status: TestStatus, result: TestResult | None) -> None:
        nonlocal completed
        if status == TestStatus.RUNNING:
            if not quiet:
                ui.console.print(f"[bold]Testing Python {version}...[/bold]")
        elif result is not None:
            completed += 1
            duration = f" ({result.duration:.1f}s)" if result.duration else ""
            if result.success:
                marker = f"[green]✓ Passed{duration}[/green]"
            else:
                marker = f"[red]✗ Failed{duration}[/red]"
            ui.console.print(f"{marker}  [dim]({completed}/{total} completed)[/dim]")

    return runner.run(options, on_status_change=on_status_change)


async def _run_multi_package_with_display_async(
    multi_runner: MultiPackageRunner,
    options: RunOptions,
    show_versions: bool = False,
) -> WorkspaceResult:
    """Run tests for multiple packages with a live progress display.

    Args:
        multi_runner: The multi-package runner instance
        options: Run options
        show_versions: Whether to show individual version status

    Returns:
        WorkspaceResult with all package results
    """
    packages = multi_runner.packages
    progress = MultiPackageProgressDisplay(packages, show_versions=show_versions)

    # Register versions for each package before starting
    for pkg in packages:
        try:
            versions = multi_runner.get_package_versions(pkg.display_name)
            progress.register_versions(pkg.display_name, versions)
        except Exception:
            # Will be handled during execution
            pass

    def on_status_change(
        package_name: str,
        version: str,
        status: TestStatus,
        result: TestResult | None,
    ) -> None:
        progress.update(package_name, version, status, result)

    # Run with live display
    with Live(progress.render(), console=ui.console, refresh_per_second=10) as live:
        # Flag to signal when tests are complete
        tests_complete = asyncio.Event()

        async def update_display() -> None:
            """Background task to update the display periodically."""
            while not tests_complete.is_set():
                live.update(progress.render())
                await asyncio.sleep(0.1)

        # Start display updates in background
        display_task = asyncio.create_task(update_display())

        try:
            # Run tests asynchronously
            results = await multi_runner.run_all_async(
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


def _run_multi_package_with_display(
    multi_runner: MultiPackageRunner,
    options: RunOptions,
    show_versions: bool = False,
) -> WorkspaceResult:
    """Run tests for multiple packages with a live progress display.

    This is a synchronous wrapper around the async implementation.

    Args:
        multi_runner: The multi-package runner instance
        options: Run options
        show_versions: Whether to show individual version status

    Returns:
        WorkspaceResult with all package results
    """
    return asyncio.run(_run_multi_package_with_display_async(multi_runner, options, show_versions))


@dataclass
class CoverageSettings:
    """The coverage settings in force for one package.

    CLI options merged over that package's ``[tool.testudos]`` section. Both
    the single-package and the multi-package paths resolve their settings
    here so a package is treated the same way whether it is tested on its
    own or as part of a workspace.

    Attributes:
        enabled: Whether coverage is collected
        report_formats: Report formats to generate
        fail_under: Minimum coverage percentage (None = no threshold)
        combine: Whether per-version data is combined before reporting
        source: Source directories for coverage measurement
    """

    enabled: bool
    report_formats: list[str]
    fail_under: float | None
    combine: bool
    source: list[str] | None


def _resolve_coverage_settings(
    config: TestudosConfig,
    coverage: bool,
    coverage_report: list[str] | None,
    coverage_fail_under: float | None,
    coverage_source: list[str] | None = None,
) -> CoverageSettings:
    """Merge coverage CLI options over a package's configuration.

    Args:
        config: The package's loaded configuration
        coverage: Whether --coverage was passed
        coverage_report: Report formats from --coverage-report
        coverage_fail_under: Threshold from --coverage-fail-under
        coverage_source: Source directories from --coverage-source

    Returns:
        The settings that apply to this package
    """
    return CoverageSettings(
        enabled=coverage or config.coverage,
        report_formats=coverage_report if coverage_report else config.coverage_report,
        fail_under=(
            coverage_fail_under if coverage_fail_under is not None else config.coverage_fail_under
        ),
        combine=config.coverage_combine,
        source=coverage_source if coverage_source else (config.coverage_source or None),
    )


async def _handle_coverage_reporting_async(
    working_dir: Path,
    versions: list[str],
    report_formats: list[str],
    fail_under: float | None,
    combine: bool,
) -> bool:
    """Handle coverage combining and reporting after tests complete.

    Reports on whatever data exists. A version that failed its tests still
    measured them, and a version fail-fast never reached measured nothing;
    either way the report says which versions it covers rather than
    presenting partial data as the whole picture.

    Args:
        working_dir: Project working directory
        versions: Python versions that were tested
        report_formats: Report formats to generate
        fail_under: Minimum coverage percentage
        combine: Whether to combine coverage data

    Returns:
        True if coverage check passed, False if failed
    """
    from testudos.coverage import get_coverage_data_path

    # Get coverage data files
    covered = [v for v in versions if get_coverage_data_path(working_dir, v).exists()]
    existing_files = [get_coverage_data_path(working_dir, v) for v in covered]

    if not existing_files:
        print_error("No coverage data files found")
        return False

    if len(covered) < len(versions):
        missing = [v for v in versions if v not in covered]
        print_warning(
            f"No coverage data for {', '.join(missing)}; "
            f"the report covers {', '.join(covered)} only"
        )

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
    package: Annotated[
        list[Path] | None,
        typer.Option(
            "--package",
            "-k",
            help="Additional package path(s) to test (can be repeated for multi-package testing)",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ] = None,
    discover: Annotated[
        bool,
        typer.Option(
            "--discover",
            "-d",
            help="Auto-discover and test all packages (directories with pyproject.toml) under path",
        ),
    ] = False,
    python: Annotated[
        list[str] | None,
        typer.Option(
            "--python",
            "-p",
            help="Python version(s) to test (can be repeated)",
        ),
    ] = None,
    include_prerelease: Annotated[
        bool,
        typer.Option(
            "--include-prerelease",
            help="Include pre-release Python versions (alpha/beta/rc) during auto-detection",
        ),
    ] = False,
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help="Skip the endoflife.date API call; use cached/bundled Python versions only "
            "(also enabled by setting TESTUDOS_OFFLINE)",
        ),
    ] = False,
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
    parallel_packages: Annotated[
        bool,
        typer.Option(
            "--parallel-packages/--no-parallel-packages",
            help="Run packages in parallel (default: True when multiple packages)",
        ),
    ] = True,
    package_jobs: Annotated[
        int | None,
        typer.Option(
            "--package-jobs",
            "-J",
            help="Maximum number of packages to test in parallel",
            min=1,
        ),
    ] = None,
    max_concurrency: Annotated[
        int | None,
        typer.Option(
            "--max-concurrency",
            "-C",
            help="Ceiling on uv processes running at once, packages and versions "
            "together (default: one per CPU)",
            min=1,
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Show verbose output (version details in multi-package mode)",
        ),
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "--quiet",
            "-q",
            help="Suppress detailed output for failed tests",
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
    test_dependency: Annotated[
        list[str] | None,
        typer.Option(
            "--with",
            help="Extra package to install in each isolated environment "
            "(repeatable, e.g. --with pytest-asyncio)",
        ),
    ] = None,
    coverage_source: Annotated[
        list[str] | None,
        typer.Option(
            "--coverage-source",
            help="Source directories for coverage measurement (can be repeated, default: src)",
        ),
    ] = None,
    timeout: Annotated[
        float | None,
        typer.Option(
            "--timeout",
            "-t",
            help="Timeout in seconds per Python version test run",
            min=0.1,
        ),
    ] = None,
    no_timeout: Annotated[
        bool,
        typer.Option(
            "--no-timeout",
            help="Disable timeout (overrides config file setting)",
        ),
    ] = False,
    default_index: Annotated[
        str | None,
        typer.Option(
            "--default-index",
            help="URL of the default package index (replaces PyPI)",
        ),
    ] = None,
    index: Annotated[
        list[str] | None,
        typer.Option(
            "--index",
            help="Additional package index URLs (can be repeated)",
        ),
    ] = None,
    find_links: Annotated[
        list[str] | None,
        typer.Option(
            "--find-links",
            help="Directories/URLs to search for packages (can be repeated)",
        ),
    ] = None,
    no_index: Annotated[
        bool,
        typer.Option(
            "--no-index",
            help="Ignore registry indexes, use only --find-links",
        ),
    ] = False,
    index_strategy: Annotated[
        str | None,
        typer.Option(
            "--index-strategy",
            help="Index resolution strategy (first-index/unsafe-first-match/unsafe-best-match)",
        ),
    ] = None,
    format: Annotated[
        str,
        typer.Option(
            "--format",
            help="Output format: 'text' (Rich tables) or 'json' (machine-readable)",
        ),
    ] = "text",
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            help="Write --format json output to this file instead of stdout",
        ),
    ] = None,
) -> None:
    """Run tests across multiple Python versions.

    This command runs your test suite using uv's isolated environments
    for each Python version, ensuring clean test execution.

    Single package examples:
        testudos run
        testudos run ./my-package
        testudos run --python 3.11 --python 3.12
        testudos run --python 3.14.0rc1
        testudos run --parallel --jobs 4

    Multi-package examples:
        testudos run --package ./pkg1 --package ./pkg2
        testudos run . --package ./other-pkg
        testudos run --package ./pkg1 --package ./pkg2 --parallel-packages
        testudos run --package ./pkg1 --package ./pkg2 --package-jobs 2

    Auto-discover packages in a directory:
        testudos run ./monorepo --discover
        testudos run --discover --parallel-packages

    Other options:
        testudos run --dry-run
        testudos run --coverage --coverage-report html
        testudos run --coverage --coverage-source mypackage --coverage-source src/other
        testudos run --format json
        testudos run --format json --output results.json
        testudos run --offline
    """
    if format not in ("text", "json"):
        print_error(f"Invalid --format '{format}'. Must be 'text' or 'json'.")
        raise typer.Exit(1) from None
    json_mode = format == "json"

    if output is not None and not json_mode:
        print_error("--output is only supported with --format json")
        raise typer.Exit(1) from None

    if json_mode and (discover or package):
        print_error("--format json is only supported for single-package runs")
        raise typer.Exit(1) from None

    effective_offline = offline or _offline_from_env()
    if effective_offline and not json_mode:
        print_info("[bold]Offline mode:[/bold] using cached/bundled Python versions")

    # Handle auto-discovery mode
    if discover:
        discovered_config = WorkspaceConfig.auto_discover(path)
        if not discovered_config.packages:
            print_error(f"No packages found under {path}")
            raise typer.Exit(1) from None

        # Check uv is available (skip for dry-run)
        if not dry_run and not check_uv_available():
            print_error("uv not found. Install from [link]https://docs.astral.sh/uv/[/link]")
            raise typer.Exit(1) from None

        discovered_paths = [pkg.path for pkg in discovered_config.packages]
        # Determine effective timeout for multi-package
        mp_timeout = None if no_timeout else timeout
        _run_multi_package(
            paths=discovered_paths,
            python_versions=python,
            include_prerelease=include_prerelease,
            offline=effective_offline,
            parallel=parallel,
            jobs=jobs,
            parallel_packages=parallel_packages,
            package_jobs=package_jobs,
            max_concurrency=max_concurrency,
            fail_fast=fail_fast,
            verbose=verbose,
            quiet=quiet,
            dry_run=dry_run,
            timeout=mp_timeout,
            coverage=coverage,
            coverage_report=coverage_report,
            coverage_fail_under=coverage_fail_under,
            coverage_source=coverage_source,
            test_dependencies=test_dependency,
            default_index=default_index,
            index=index,
            find_links=find_links,
            no_index=no_index,
            index_strategy=index_strategy,
        )
        return

    # Collect all package paths
    all_paths = [path]
    if package:
        all_paths.extend(package)

    # Check uv is available (skip for dry-run)
    if not dry_run and not check_uv_available():
        print_error("uv not found. Install from [link]https://docs.astral.sh/uv/[/link]")
        raise typer.Exit(1) from None

    # Route to multi-package or single-package mode
    if len(all_paths) > 1:
        # Determine effective timeout for multi-package
        mp_timeout = None if no_timeout else timeout
        _run_multi_package(
            paths=all_paths,
            python_versions=python,
            include_prerelease=include_prerelease,
            offline=effective_offline,
            parallel=parallel,
            jobs=jobs,
            parallel_packages=parallel_packages,
            package_jobs=package_jobs,
            max_concurrency=max_concurrency,
            fail_fast=fail_fast,
            verbose=verbose,
            quiet=quiet,
            dry_run=dry_run,
            timeout=mp_timeout,
            coverage=coverage,
            coverage_report=coverage_report,
            coverage_fail_under=coverage_fail_under,
            coverage_source=coverage_source,
            test_dependencies=test_dependency,
            default_index=default_index,
            index=index,
            find_links=find_links,
            no_index=no_index,
            index_strategy=index_strategy,
        )
        return

    # Single package mode (existing behavior)
    # Create the test runner
    try:
        runner = TestRunner(
            project_path=path,
            explicit_versions=python,
            include_prerelease=include_prerelease,
            offline=effective_offline,
        )
    except Exception as e:
        print_error(f"Loading config: {e}")
        raise typer.Exit(1) from None

    # Resolve versions
    try:
        test_versions = runner.versions
    except VersionResolutionError as e:
        print_error(str(e))
        raise typer.Exit(1) from None

    if not test_versions:
        print_error("No Python versions to test")
        raise typer.Exit(1) from None

    # Determine coverage settings
    coverage_settings = _resolve_coverage_settings(
        config=runner.config,
        coverage=coverage,
        coverage_report=coverage_report,
        coverage_fail_under=coverage_fail_under,
        coverage_source=coverage_source,
    )
    enable_coverage = coverage_settings.enabled
    if json_mode and enable_coverage:
        print_error("--format json cannot be combined with --coverage")
        raise typer.Exit(1) from None
    effective_coverage_source = coverage_settings.source

    # Warn about coverage source directories that don't exist
    if enable_coverage and effective_coverage_source:
        for source_dir in effective_coverage_source:
            if not (path / source_dir).exists():
                print_warning(f"Coverage source directory not found: {source_dir}")

    # Determine timeout setting
    # --no-timeout explicitly disables, --timeout sets value, otherwise use config
    effective_timeout: float | None = None
    if no_timeout:
        effective_timeout = None
    elif timeout is not None:
        effective_timeout = timeout
    else:
        effective_timeout = runner.config.timeout

    # Check coverage is available if enabled
    if enable_coverage and not dry_run and not check_coverage_available():
        print_error(
            "coverage not found. Install with: pip install coverage\n"
            "Or add coverage to your project dependencies."
        )
        raise typer.Exit(1) from None

    # Create run options
    options = RunOptions(
        parallel=parallel or runner.config.parallel,
        max_jobs=jobs if jobs is not None else runner.config.max_jobs,
        max_concurrency=max_concurrency,
        fail_fast=fail_fast,
        verbose=verbose,
        dry_run=dry_run,
        timeout=effective_timeout,
        coverage=enable_coverage,
        coverage_source=effective_coverage_source,
        test_dependencies=test_dependency,
        default_index=default_index,
        index=index,
        find_links=find_links,
        no_index=no_index,
        index_strategy=index_strategy,
        capture_output=json_mode,
    )

    # Get the execution plan
    try:
        plan = runner.plan(options)
    except CommandValidationError as e:
        print_error(str(e))
        raise typer.Exit(1) from None

    # Handle dry-run mode
    if dry_run:
        if json_mode:
            write_json_output(build_dry_run_json(plan), output)
        else:
            _display_dry_run(plan)
        return

    if not json_mode:
        # Display versions being tested
        mode = "parallel" if options.parallel else "sequential"
        print_info(f"[bold]Testing Python versions:[/bold] {', '.join(test_versions)} ({mode})")
        if enable_coverage:
            print_info("[bold]Coverage:[/bold] enabled")
        if effective_timeout:
            print_info(f"[bold]Timeout:[/bold] {effective_timeout}s per version")
        if verbose:
            test_args = " ".join(runner.config.test_args)
            print_info(f"[dim]Test command:[/dim] {runner.config.test_command} {test_args}")
            print_info(f"[dim]Working directory:[/dim] {path}")
            if options.parallel and options.max_jobs:
                print_info(f"[dim]Max parallel jobs:[/dim] {options.max_jobs}")
            if options.parallel:
                print_info(f"[dim]Max concurrent uv processes:[/dim] {plan.max_concurrency}")
        print_info("")

    # Run tests
    start_time = time.monotonic()
    if json_mode:
        # Skip Rich progress displays entirely so stdout stays clean JSON
        results = runner.run(options)
    elif options.parallel:
        results = _run_parallel_with_display(runner, options)
    else:
        results = _run_sequential_with_display(runner, options, test_versions, quiet)
    wall_clock_time = time.monotonic() - start_time

    if json_mode:
        write_json_output(build_run_result_json(results, wall_clock_time=wall_clock_time), output)
    else:
        # Display results
        print_info("")
        display_results(results, wall_clock_time=wall_clock_time)

    # Show captured output for failed tests in parallel mode (unless --quiet)
    if options.parallel and not quiet and not json_mode:
        failed_results = [r for r in results.values() if not r.success and not r.skipped]
        if failed_results:
            ui.console.print("\n[bold red]Failed test output:[/bold red]")
            for result in failed_results:
                ui.console.print(f"\n[bold]Python {result.version}:[/bold]")
                if result.output:
                    ui.console.print(result.output)
                if result.error:
                    ui.console.print(f"[red]{result.error}[/red]")

    # Handle coverage reporting. This used to be gated on every version
    # passing, which meant --coverage-fail-under never ran on a build that
    # had any other failure: a coverage regression could hide behind an
    # unrelated test failure, and nothing said coverage had been skipped.
    # The two verdicts are independent, and both feed the exit code.
    coverage_failed = False
    if enable_coverage:
        print_info("")
        coverage_success = _handle_coverage_reporting(
            path,
            test_versions,
            coverage_settings.report_formats,
            coverage_settings.fail_under,
            coverage_settings.combine,
        )
        if not coverage_success:
            coverage_failed = True

    # Exit with error if any tests failed or coverage check failed
    if not all(r.success for r in results.values()) or coverage_failed:
        raise typer.Exit(1) from None


def _run_multi_package(
    paths: list[Path],
    python_versions: list[str] | None,
    include_prerelease: bool,
    offline: bool,
    parallel: bool,
    jobs: int | None,
    parallel_packages: bool,
    package_jobs: int | None,
    max_concurrency: int | None,
    fail_fast: bool,
    verbose: bool,
    quiet: bool,
    dry_run: bool,
    timeout: float | None,
    coverage: bool,
    coverage_report: list[str] | None,
    coverage_fail_under: float | None,
    coverage_source: list[str] | None = None,
    test_dependencies: list[str] | None = None,
    default_index: str | None = None,
    index: list[str] | None = None,
    find_links: list[str] | None = None,
    no_index: bool = False,
    index_strategy: str | None = None,
) -> None:
    """Run tests for multiple packages.

    Args:
        paths: List of package paths to test
        python_versions: Explicit Python versions to test
        include_prerelease: Whether to include pre-release versions during auto-detection
        offline: Whether to skip the endoflife.date API call and use cached/bundled versions only
        parallel: Whether to run versions in parallel within each package
        jobs: Max parallel version jobs per package
        parallel_packages: Whether to run packages in parallel
        package_jobs: Max parallel package jobs
        max_concurrency: Ceiling on uv processes in flight at once across the
            whole workspace (None = one per CPU)
        fail_fast: Stop on first failure (sequential mode only)
        verbose: Show verbose output
        quiet: Suppress detailed output for failed tests
        dry_run: Only show what would be executed
        timeout: Timeout in seconds per version (None = no timeout)
        coverage: Enable coverage collection
        coverage_report: Coverage report formats
        coverage_fail_under: Minimum coverage threshold
        coverage_source: Source directories for coverage measurement
        test_dependencies: Extra packages to install in each isolated environment
        default_index: URL of the default package index (replaces PyPI)
        index: List of additional package index URLs
        find_links: List of local/remote directories for packages
        no_index: Whether to disable registry indexes
        index_strategy: Strategy for resolving across multiple indexes
    """
    # Create workspace config
    try:
        workspace_config = WorkspaceConfig.from_paths(
            paths=paths,
            parallel=parallel_packages,
            max_workers=package_jobs,
        )
    except ValueError as e:
        print_error(str(e))
        raise typer.Exit(1) from None

    # Validate workspace
    errors = workspace_config.validate()
    if errors:
        for error in errors:
            print_error(error)
        raise typer.Exit(1) from None

    # Create multi-package runner
    try:
        multi_runner = MultiPackageRunner(
            config=workspace_config,
            explicit_versions=python_versions,
            include_prerelease=include_prerelease,
            offline=offline,
        )
    except Exception as e:
        print_error(f"Initializing multi-package runner: {e}")
        raise typer.Exit(1) from None

    # Resolve coverage settings per package: CLI options win, and each
    # package's own [tool.testudos] supplies the rest, exactly as the
    # single-package path does.
    package_coverage = {
        pkg.display_name: _resolve_coverage_settings(
            config=multi_runner.get_package_config(pkg.display_name),
            coverage=coverage,
            coverage_report=coverage_report,
            coverage_fail_under=coverage_fail_under,
        )
        for pkg in workspace_config.packages
    }

    # Check coverage availability if any package will collect it
    any_coverage = any(s.enabled for s in package_coverage.values())
    if any_coverage and not dry_run and not check_coverage_available():
        print_error(
            "coverage not found. Install with: pip install coverage\n"
            "Or add coverage to your project dependencies."
        )
        raise typer.Exit(1) from None

    # Create run options
    options = RunOptions(
        parallel=parallel,
        max_jobs=jobs,
        max_concurrency=max_concurrency,
        fail_fast=fail_fast,
        verbose=verbose,
        dry_run=dry_run,
        timeout=timeout,
        coverage=coverage,
        coverage_source=coverage_source,
        test_dependencies=test_dependencies,
        default_index=default_index,
        index=index,
        find_links=find_links,
        no_index=no_index,
        index_strategy=index_strategy,
    )

    # Handle dry-run mode
    if dry_run:
        _display_multi_package_dry_run(multi_runner, options, timeout=timeout)
        return

    # Display packages being tested
    pkg_names = [pkg.display_name for pkg in workspace_config.packages]
    pkg_mode = "parallel" if parallel_packages else "sequential"
    version_mode = "parallel" if parallel else "sequential"

    print_info(f"[bold]Testing {len(pkg_names)} packages:[/bold] {', '.join(pkg_names)}")
    print_info(f"[bold]Mode:[/bold] packages={pkg_mode}, versions={version_mode}")
    if any_coverage:
        print_info("[bold]Coverage:[/bold] enabled")
    if timeout:
        print_info(f"[bold]Timeout:[/bold] {timeout}s per version")
    print_info(f"[bold]Max concurrent uv processes:[/bold] {multi_runner.max_concurrency(options)}")
    if verbose:
        if parallel_packages and package_jobs:
            print_info(f"[dim]Max parallel packages:[/dim] {package_jobs}")
        if parallel and jobs:
            print_info(f"[dim]Max parallel versions per package:[/dim] {jobs}")
    print_info("")

    # Run tests with live display
    try:
        workspace_result = _run_multi_package_with_display(
            multi_runner, options, show_versions=verbose
        )
    except Exception as e:
        print_error(f"Test execution failed: {e}")
        raise typer.Exit(1) from None

    # Display results
    print_info("")
    display_multi_package_results(workspace_result)

    # Show captured output for failed tests (unless --quiet)
    if not quiet:
        for pkg_name, pkg_result in workspace_result.package_results.items():
            if not pkg_result.success:
                failed_output = pkg_result.get_failed_output()
                if failed_output:
                    ui.console.print(f"\n[bold red]Failed output for {pkg_name}:[/bold red]")
                    ui.console.print(failed_output)

    # Handle per-package coverage reporting. Reported whether or not every
    # package passed, so --coverage-fail-under is not silently skipped by an
    # unrelated test failure elsewhere in the workspace.
    coverage_failed = False
    if any_coverage:
        print_info("\n[bold]Coverage Reports:[/bold]")
        for pkg_name, pkg_result in workspace_result.package_results.items():
            settings = package_coverage[pkg_name]
            if not settings.enabled:
                continue
            pkg_path = pkg_result.package.path
            versions = list(pkg_result.results.keys())

            print_info(f"\n[cyan]{pkg_name}:[/cyan]")
            success = _handle_coverage_reporting(
                pkg_path,
                versions,
                settings.report_formats,
                settings.fail_under,
                settings.combine,
            )
            if not success:
                coverage_failed = True

    # Exit with error if any tests failed or coverage check failed
    if not workspace_result.all_passed or coverage_failed:
        raise typer.Exit(1) from None


def _display_multi_package_dry_run(
    multi_runner: MultiPackageRunner,
    options: RunOptions,
    timeout: float | None = None,
) -> None:
    """Display what would be executed in multi-package dry-run mode.

    Args:
        multi_runner: The multi-package runner
        options: Run options
        timeout: Timeout in seconds per version
    """
    ui.console.print("[bold]Dry run mode - no tests will be executed[/bold]\n")

    # Summary
    packages = multi_runner.packages
    ui.console.print(f"[bold]Packages to test:[/bold] {len(packages)}")
    ui.console.print(
        f"[bold]Package parallelism:[/bold] "
        f"{'parallel' if multi_runner.config.parallel_packages else 'sequential'}"
    )
    if multi_runner.config.max_package_workers:
        ui.console.print(
            f"[bold]Max parallel packages:[/bold] {multi_runner.config.max_package_workers}"
        )
    ui.console.print(
        f"[bold]Version parallelism:[/bold] {'parallel' if options.parallel else 'sequential'}"
    )
    if options.max_jobs:
        ui.console.print(f"[bold]Max parallel versions:[/bold] {options.max_jobs}")
    ui.console.print(
        f"[bold]Max concurrent uv processes:[/bold] {multi_runner.max_concurrency(options)}"
    )
    ui.console.print(
        f"[bold]Timeout:[/bold] {f'{timeout}s per version' if timeout else 'disabled'}"
    )
    ui.console.print("")

    # Per-package details
    for pkg in packages:
        ui.console.print(f"[bold cyan]{pkg.display_name}[/bold cyan]")
        ui.console.print(f"  Path: {pkg.path}")
        try:
            versions = multi_runner.get_package_versions(pkg.display_name)
            ui.console.print(f"  Versions: {', '.join(versions)}")
        except Exception as e:
            ui.console.print(f"  [red]Error resolving versions: {e}[/red]")
        ui.console.print("")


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
    include_prerelease: Annotated[
        bool,
        typer.Option(
            "--include-prerelease",
            help="Include pre-release Python versions (alpha/beta/rc) during auto-detection",
        ),
    ] = False,
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help="Skip the endoflife.date API call; use cached/bundled Python versions only "
            "(also enabled by setting TESTUDOS_OFFLINE)",
        ),
    ] = False,
) -> None:
    """Show Python versions that would be tested.

    Displays a table showing which Python versions are supported
    and which are compatible with the package's requires-python.

    Example:
        testudos versions
        testudos versions ./my-package
        testudos versions --include-prerelease
        testudos versions --offline
    """
    pyproject_path = path / "pyproject.toml"
    effective_offline = offline or _offline_from_env()
    if effective_offline:
        print_info("[bold]Offline mode:[/bold] using cached/bundled Python versions")

    # Get supported versions
    try:
        supported_versions = get_supported_versions(offline=effective_offline)
    except Exception as e:
        print_error(f"Fetching supported versions: {e}")
        raise typer.Exit(1) from None

    supported = [v.cycle for v in supported_versions]
    prereleases = {v.cycle for v in supported_versions if v.prerelease}

    # Get versions that would be tested
    try:
        test_versions = resolve_test_versions(
            pyproject_path, include_prerelease=include_prerelease, offline=effective_offline
        )
    except VersionResolutionError as e:
        print_error(str(e))
        raise typer.Exit(1) from None

    display_versions_table(supported, test_versions, prereleases)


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
        testudos coverage combine
        testudos coverage combine ./my-package
    """
    if not check_coverage_available():
        print_error("coverage not found. Install with: pip install coverage")
        raise typer.Exit(1) from None

    data_files = list_coverage_data_files(path)
    if not data_files:
        print_error("No coverage data files found. Run tests with --coverage first.")
        raise typer.Exit(1) from None

    print_info(f"[bold]Found {len(data_files)} coverage data file(s)[/bold]")
    for f in data_files:
        print_info(f"  {f.name}")

    async def do_combine() -> CoverageResult:
        return await run_coverage_combine(path, data_files)

    result = asyncio.run(do_combine())

    if result.success:
        print_info(f"\n[green]Combined coverage data:[/green] {result.data_file}")
    else:
        print_error(result.error or "Failed to combine coverage data")
        raise typer.Exit(1) from None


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
        testudos coverage report
        testudos coverage report --format html --format xml
        testudos coverage report --fail-under 80
    """
    if not check_coverage_available():
        print_error("coverage not found. Install with: pip install coverage")
        raise typer.Exit(1) from None

    # Try to find coverage data
    combined_path = get_combined_coverage_path(path)
    if combined_path.exists():
        data_file = combined_path
        print_info(f"[bold]Using combined coverage data:[/bold] {data_file}")
    else:
        data_files = list_coverage_data_files(path)
        if not data_files:
            print_error("No coverage data found. Run tests with --coverage first.")
            raise typer.Exit(1) from None
        data_file = data_files[-1]  # Use most recent
        print_info(f"[bold]Using coverage data:[/bold] {data_file}")

    async def do_report() -> CoverageResult:
        return await generate_coverage_report(path, data_file, format, fail_under)

    result = asyncio.run(do_report())

    if result.summary:
        print_info("")
        display_coverage_summary(result.summary)

    if result.report_paths:
        display_coverage_reports(result.report_paths)

    if not result.success:
        print_error(result.error or "Coverage check failed")
        raise typer.Exit(1) from None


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

    Removes the .testudos/coverage directory and all coverage data.

    Example:
        testudos coverage clean
        testudos coverage clean ./my-package
    """
    from testudos.coverage import COVERAGE_DIR

    coverage_dir = path / COVERAGE_DIR
    if not coverage_dir.exists():
        print_info("No coverage data to clean")
        return

    clean_coverage_data(path)
    print_info(f"[green]Cleaned coverage data from:[/green] {coverage_dir}")


@app.callback()
def main(
    color: Annotated[
        bool | None,
        typer.Option(
            "--color/--no-color",
            help="Force colored or plain text output (default: auto-detect)",
            show_default=False,
        ),
    ] = None,
) -> None:
    """Testudos - Multi-Python version test harness.

    A testing harness for Python packages using uv's isolated environments.
    It automatically determines which Python versions to test based on
    currently supported versions and your package's requires-python setting.
    """
    configure_console(color=color)


if __name__ == "__main__":
    app()
