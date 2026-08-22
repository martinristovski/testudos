"""The multi-package half of the CLI.

``cli.py`` owns the typer signatures; once more than one package is named,
everything from building the workspace to reporting its coverage happens
here. It is CLI-layer code — it prints, and it raises ``typer.Exit`` — which
is why it does not live in ``multi_runner.py``: that module orchestrates
runs and knows nothing about how they are displayed.
"""

import asyncio
from dataclasses import dataclass
from pathlib import Path

import typer
from rich.live import Live

from testudos import ui
from testudos.coverage import check_coverage_available
from testudos.coverage_cli import handle_coverage_reporting, resolve_coverage_settings
from testudos.executor import TestResult, TestStatus
from testudos.multi_runner import MultiPackageRunner
from testudos.runner import RunOptions
from testudos.ui import (
    MultiPackageProgressDisplay,
    display_multi_package_results,
    print_error,
    print_info,
)
from testudos.workspace import WorkspaceConfig, WorkspaceResult


@dataclass
class WorkspaceRequest:
    """One workspace run, as the command line asked for it.

    The multi-package path used to be reached through twenty-four separate
    parameters forwarded by hand, which is how ``--no-timeout`` came to be
    collapsed into ``timeout=None`` on the way and silently lost. Grouping
    them means a new option is added in one place, and ``options`` is the
    same ``RunOptions`` every package is planned from.

    Attributes:
        paths: The packages to test
        options: What the user asked for, before any package's config
        explicit_versions: Versions from --python, if given
        include_prerelease: Whether --include-prerelease was passed
        offline: Whether the endoflife.date call is skipped
        parallel_packages: Whether packages run concurrently
        package_jobs: Ceiling on concurrent packages
        coverage_report: Report formats from --coverage-report
        coverage_fail_under: Threshold from --coverage-fail-under
        verbose: Show per-version status and extra detail
        quiet: Suppress captured output from failed packages
    """

    paths: list[Path]
    options: RunOptions
    explicit_versions: list[str] | None = None
    include_prerelease: bool = False
    offline: bool = False
    parallel_packages: bool = True
    package_jobs: int | None = None
    coverage_report: list[str] | None = None
    coverage_fail_under: float | None = None
    verbose: bool = False
    quiet: bool = False


def run_workspace(request: WorkspaceRequest) -> None:
    """Run tests for every package in a workspace.

    Args:
        request: Everything the workspace run needs, assembled by the CLI

    Raises:
        typer.Exit: If the workspace is invalid, a package fails, or the
            coverage gate fails
    """
    options = request.options

    # Create workspace config
    try:
        workspace_config = WorkspaceConfig.from_paths(
            paths=request.paths,
            parallel=request.parallel_packages,
            max_workers=request.package_jobs,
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
            explicit_versions=request.explicit_versions,
            include_prerelease=request.include_prerelease,
            offline=request.offline,
        )
    except Exception as e:
        print_error(f"Initializing multi-package runner: {e}")
        raise typer.Exit(1) from None

    # Resolve coverage settings per package: CLI options win, and each
    # package's own [tool.testudos] supplies the rest, exactly as the
    # single-package path does.
    package_coverage = {
        pkg.display_name: resolve_coverage_settings(
            config=multi_runner.get_package_config(pkg.display_name),
            coverage=options.coverage,
            coverage_report=request.coverage_report,
            coverage_fail_under=request.coverage_fail_under,
        )
        for pkg in workspace_config.packages
    }

    # Check coverage availability if any package will collect it
    any_coverage = any(s.enabled for s in package_coverage.values())
    if any_coverage and not options.dry_run and not check_coverage_available():
        print_error(
            "coverage not found. Install with: pip install coverage\n"
            "Or add coverage to your project dependencies."
        )
        raise typer.Exit(1) from None

    # Handle dry-run mode
    if options.dry_run:
        _display_multi_package_dry_run(multi_runner, options)
        return

    # Display packages being tested
    pkg_names = [pkg.display_name for pkg in workspace_config.packages]
    pkg_mode = "parallel" if request.parallel_packages else "sequential"
    version_mode = "parallel" if options.parallel else "sequential"

    print_info(f"[bold]Testing {len(pkg_names)} packages:[/bold] {', '.join(pkg_names)}")
    print_info(f"[bold]Mode:[/bold] packages={pkg_mode}, versions={version_mode}")
    if any_coverage:
        print_info("[bold]Coverage:[/bold] enabled")
    if options.timeout and not options.no_timeout:
        print_info(f"[bold]Timeout:[/bold] {options.timeout}s per version")
    print_info(f"[bold]Max concurrent uv processes:[/bold] {multi_runner.max_concurrency(options)}")
    if request.verbose:
        if request.parallel_packages and request.package_jobs:
            print_info(f"[dim]Max parallel packages:[/dim] {request.package_jobs}")
        if options.parallel and options.max_jobs:
            print_info(f"[dim]Max parallel versions per package:[/dim] {options.max_jobs}")
    print_info("")

    # Run tests with live display
    try:
        workspace_result = _run_multi_package_with_display(
            multi_runner, options, show_versions=request.verbose
        )
    except Exception as e:
        print_error(f"Test execution failed: {e}")
        raise typer.Exit(1) from None

    # Display results
    print_info("")
    display_multi_package_results(workspace_result)

    # Show captured output for failed tests (unless --quiet)
    if not request.quiet:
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
            success = handle_coverage_reporting(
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
) -> None:
    """Display what would be executed in multi-package dry-run mode.

    The timeout shown is what the CLI asked for. Each package's own
    configuration can still supply one, which is why a workspace dry-run
    reports the request rather than a single resolved number.

    Args:
        multi_runner: The multi-package runner
        options: Run options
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
    if options.no_timeout:
        timeout_label = "disabled"
    elif options.timeout:
        timeout_label = f"{options.timeout}s per version"
    else:
        timeout_label = "per-package configuration"
    ui.console.print(f"[bold]Timeout:[/bold] {timeout_label}")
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
