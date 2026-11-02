"""The multi-package half of the CLI.

``cli.py`` owns the typer signatures; once more than one package is named,
everything from building the workspace to reporting its coverage happens
here. It is CLI-layer code — it prints, and it raises ``typer.Exit`` — which
is why it does not live in ``multi_runner.py``: that module orchestrates
runs and knows nothing about how they are displayed.
"""

import asyncio
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

import typer
from rich.markup import escape
from rich.text import Text

from testudos import ui
from testudos.cli_common import fail, warn_about_config, write_json_or_exit
from testudos.coverage import (
    COVERAGE_MISSING_MESSAGE,
    CoverageResult,
    check_coverage_available,
)
from testudos.coverage_cli import (
    check_coverage_source,
    handle_coverage_reporting,
    resolve_coverage_settings,
)
from testudos.executor import (
    TestResult,
    TestStatus,
    executed_versions,
    format_seconds,
    resolve_flag,
)
from testudos.multi_runner import MultiPackageRunner
from testudos.output import (
    SCHEMA_VERSION,
    build_dry_run_json,
    build_workspace_result_json,
)
from testudos.runner import RunOptions, RunPlan
from testudos.ui import (
    MultiPackageProgressDisplay,
    PlainProgress,
    display_multi_package_results,
    print_debug,
    print_error,
    print_info,
    print_warning,
    run_with_progress,
)
from testudos.workspace import WorkspaceConfig, WorkspaceResult

# Package display name -> (plan, error); exactly one of the two is not None.
# Built once per dry run and passed to whichever renderer runs, so the text
# and JSON outputs describe the same plans and nothing is planned twice.
PackagePlans: TypeAlias = dict[str, "tuple[RunPlan | None, str | None]"]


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
        strict_versions: Whether a fallback matrix fails the run
        parallel_packages: Whether packages run concurrently
        package_jobs: Ceiling on concurrent packages
        coverage_report: Report formats from --coverage-report
        coverage_fail_under: Threshold from --coverage-fail-under
        verbose: Show per-version status and extra detail
        quiet: Suppress captured output from failed packages
        format: 'text' (Rich tables) or 'json' (machine-readable)
        output: Write --format json output to this file instead of stdout
    """

    paths: list[Path]
    options: RunOptions
    explicit_versions: list[str] | None = None
    include_prerelease: bool | None = None
    offline: bool | None = None
    strict_versions: bool | None = None
    parallel_packages: bool = True
    package_jobs: int | None = None
    coverage_report: list[str] | None = None
    coverage_fail_under: float | None = None
    verbose: bool = False
    quiet: bool = False
    format: str = "text"
    output: Path | None = None


def _timeout_label(multi_runner: MultiPackageRunner, options: RunOptions) -> str | None:
    """How to describe the per-version timeout a workspace run will use.

    ``--timeout`` overrides every package, so it is reported as the number it
    is. Without it the packages decide for themselves, and reading only the
    flag said nothing at all about a workspace that configures one -- a
    single number would be a lie when they disagree, so the count is named
    instead.

    Args:
        multi_runner: The workspace runner, asked what its packages configure
        options: The run options the workspace will be run with

    Returns:
        The label, or None when there is no timeout to report
    """
    if options.no_timeout:
        return "disabled"
    if options.timeout:
        return f"{format_seconds(options.timeout)}s per version"

    configured = multi_runner.configured_timeouts()
    if not configured:
        return None
    if len(configured) == 1:
        return f"{format_seconds(next(iter(configured)))}s per version, from package configuration"
    return "per-package configuration"


def _version_modes(multi_runner: MultiPackageRunner, options: RunOptions) -> set[bool]:
    """Whether each package runs its versions in parallel, as a set.

    Merged per package the way the plan builder merges it: ``--parallel`` or
    ``--no-parallel`` decides when given, the package's own ``parallel``
    when not. Combining the two with ``or`` let a configured ``parallel =
    true`` outvote an explicit ``--no-parallel``, so ``--no-parallel --jobs
    2`` ran sequentially without the warning the single-package path gives.
    Asked once, so the warning and the labels cannot disagree about it.

    Args:
        multi_runner: The workspace runner, asked what its packages configure
        options: The run options the workspace will be run with

    Returns:
        ``{True}``, ``{False}``, both when the packages disagree, or empty for
        a workspace with no packages
    """
    return {
        resolve_flag(options.parallel, multi_runner.get_package_config(pkg.display_name).parallel)
        for pkg in multi_runner.packages
    }


def _version_mode_label(modes: set[bool]) -> str:
    """How a workspace run will schedule each package's versions.

    Reading only the flag reported "sequential" for a workspace whose
    packages all configure ``parallel = true``, which is the mistake the
    single-package path fixed by reading its plan.

    Args:
        modes: What :func:`_version_modes` returned

    Returns:
        "parallel", "sequential", or "per-package configuration" when the
        packages disagree
    """
    if modes == {True}:
        return "parallel"
    if True in modes:
        return "per-package configuration"
    return "sequential"


def run_workspace(request: WorkspaceRequest) -> None:
    """Run tests for every package in a workspace.

    Args:
        request: Everything the workspace run needs, assembled by the CLI

    Raises:
        typer.Exit: If the workspace is invalid, a package fails, or the
            coverage gate fails
    """
    options = request.options
    json_mode = request.format == "json"
    # stdout carries the JSON document only without --output; with it, the
    # terminal gets the human-readable run as well. See cli.run().
    stdout_json = json_mode and request.output is None

    # Create workspace config
    try:
        workspace_config = WorkspaceConfig.from_paths(
            paths=request.paths,
            parallel=request.parallel_packages,
            max_workers=request.package_jobs,
        )
    except ValueError as e:
        fail(str(e), json_mode=json_mode, output=request.output)

    # Validate workspace
    errors = workspace_config.validate()
    if errors:
        for error in errors[:-1]:
            print_error(error)
        fail(errors[-1], json_mode=json_mode, output=request.output)

    # Create multi-package runner
    try:
        multi_runner = MultiPackageRunner(
            config=workspace_config,
            explicit_versions=request.explicit_versions,
            include_prerelease=request.include_prerelease,
            offline=request.offline,
            strict_versions=request.strict_versions,
        )
    except Exception as e:
        fail(f"Initializing multi-package runner: {e}", json_mode=json_mode, output=request.output)
    for pkg in workspace_config.packages:
        warn_about_config(multi_runner.get_package_config(pkg.display_name))
    version_modes = _version_modes(multi_runner, options)

    # Resolve coverage settings per package: CLI options win, and each
    # package's own [tool.testudos] supplies the rest, exactly as the
    # single-package path does.
    package_coverage = {
        pkg.display_name: resolve_coverage_settings(
            config=multi_runner.get_package_config(pkg.display_name),
            coverage=options.coverage,
            coverage_report=request.coverage_report,
            coverage_fail_under=request.coverage_fail_under,
            # Resolved with the same inputs the plan builder uses, so these
            # settings describe what will really be measured. Omitted, the
            # source came out None and nothing checked it -- the executed
            # command was right, which is exactly why the gap was invisible.
            coverage_source=options.coverage_source,
            project_path=pkg.path,
        )
        for pkg in workspace_config.packages
    }

    # Check coverage availability if any package will collect it
    any_coverage = any(s.enabled for s in package_coverage.values())

    # The same check the single-package path runs. Without it, a package
    # whose coverage-source pointed at a missing directory collected nothing
    # and reported "No data to report" -- warned when tested on its own, and
    # silent when tested alongside its neighbours. Every package is checked
    # before any is failed, so one run names all of them.
    checked = [
        check_coverage_source(pkg.path, settings.source, package_name=pkg.display_name)
        for pkg in workspace_config.packages
        if (settings := package_coverage[pkg.display_name]).enabled
    ]
    if not all(checked):
        fail(
            "Coverage would measure nothing; see the sources reported above",
            json_mode=json_mode,
            output=request.output,
        )

    if any_coverage and not options.dry_run and not check_coverage_available():
        fail(
            COVERAGE_MISSING_MESSAGE,
            json_mode=json_mode,
            output=request.output,
        )

    # Same check the single-package path makes: --jobs caps concurrency
    # within the parallel executor and does nothing on a sequential run. Any
    # package whose own [tool.testudos] turns parallelism on makes it
    # meaningful, so the warning asks every package rather than the flag.
    if options.max_jobs is not None and not stdout_json:
        if True not in version_modes:
            print_warning(
                "--jobs has no effect without --parallel; every package runs its "
                "versions sequentially"
            )

    # Read from the packages, not from the request: offline can come from a
    # package's own [tool.testudos], and the run was silent about it while
    # `testudos versions`, which reads the resolved setting, said so. Before
    # the dry-run branch, since a dry run resolves versions the same way.
    if multi_runner.offline and not stdout_json:
        print_info("[bold]Offline mode:[/bold] using cached/bundled Python versions")

    # Handle dry-run mode
    if options.dry_run:
        # Built once and handed to both the renderer and the exit-code
        # check. Calling _package_plans() again for the check rebuilt every
        # package's plan, and RunPlan.__post_init__ renders and validates the
        # argv for every version -- so the whole workspace was planned twice,
        # and any future side effect in plan construction would have run
        # twice with it.
        plans = _package_plans(multi_runner, options)
        if not stdout_json:
            _display_multi_package_dry_run(multi_runner, options, plans, version_modes)
        if json_mode:
            write_json_or_exit(
                _build_multi_package_dry_run_json(multi_runner, options, plans), request.output
            )
        # A plan that could not be built for every package is not a plan.
        # This used to leave the command through an unhandled exception,
        # which also exited non-zero; now the whole workspace is shown
        # first and every unplannable package is named.
        if any(plan is None for plan, _ in plans.values()):
            raise typer.Exit(1) from None
        return

    if not stdout_json:
        # Display packages being tested
        pkg_names = [pkg.display_name for pkg in workspace_config.packages]
        pkg_mode = "parallel" if request.parallel_packages else "sequential"
        version_mode = _version_mode_label(version_modes)

        print_info(
            f"[bold]Testing {len(pkg_names)} packages:[/bold] {escape(', '.join(pkg_names))}"
        )
        print_info(f"[bold]Mode:[/bold] packages={pkg_mode}, versions={version_mode}")
        if any_coverage:
            print_info("[bold]Coverage:[/bold] enabled")
        timeout_label = _timeout_label(multi_runner, options)
        if timeout_label:
            print_info(f"[bold]Timeout:[/bold] {timeout_label}")
        print_info(
            f"[bold]Max concurrent uv processes:[/bold] {multi_runner.max_concurrency(options)}"
        )
        if request.verbose:
            if request.parallel_packages and request.package_jobs:
                print_info(f"[dim]Max parallel packages:[/dim] {request.package_jobs}")
            if options.max_jobs and True in version_modes:
                print_info(f"[dim]Max parallel versions per package:[/dim] {options.max_jobs}")
        print_info("")

    # Run tests. JSON mode skips the Rich Live display entirely, the same
    # way the single-package path does, so stdout stays clean JSON.
    start_time = time.monotonic()
    try:
        if stdout_json:
            workspace_result = multi_runner.run_all(options)
        else:
            workspace_result = _run_multi_package_with_display(
                multi_runner, options, show_versions=request.verbose
            )
    except Exception as e:
        fail(f"Test execution failed: {e}", json_mode=json_mode, output=request.output)
    wall_clock_time = time.monotonic() - start_time

    if not stdout_json:
        # Display results
        print_info("")
        display_multi_package_results(workspace_result, wall_clock_time=wall_clock_time)

        # Show captured output for failed tests (unless --quiet)
        if not request.quiet:
            for pkg_name, pkg_result in workspace_result.package_results.items():
                if not pkg_result.success:
                    failed_output = pkg_result.get_failed_output()
                    if failed_output:
                        ui.console.print(
                            f"\n[bold red]Failed output for {escape(pkg_name)}:[/bold red]"
                        )
                        # As Text: test output is not markup. See cli.run().
                        ui.console.print(Text(failed_output))

    # Handle per-package coverage reporting. Reported whether or not every
    # package passed, so --coverage-fail-under is not silently skipped by an
    # unrelated test failure elsewhere in the workspace.
    coverage_failed = False
    package_coverage_results: dict[str, CoverageResult] = {}
    if any_coverage:
        if not stdout_json:
            print_info("\n[bold]Coverage Reports:[/bold]")
        for pkg_name, pkg_result in workspace_result.package_results.items():
            settings = package_coverage[pkg_name]
            if not settings.enabled:
                continue
            # A package that could not be planned never ran, so it has no
            # coverage data and reporting on it produced "No coverage data
            # files found" plus a second, misleading failure for a package
            # whose real failure is already recorded.
            if pkg_result.errored:
                continue
            pkg_path = pkg_result.package.path
            # Only the versions this package actually ran: a fail-fast
            # skipped version has no coverage data of its own.
            versions = executed_versions(pkg_result.results)

            if not stdout_json:
                print_info(f"\n[cyan]{escape(pkg_name)}:[/cyan]")
            coverage_result = handle_coverage_reporting(
                pkg_path,
                versions,
                settings.report_formats,
                settings.fail_under,
                settings.combine,
                quiet=stdout_json,
            )
            package_coverage_results[pkg_name] = coverage_result
            if not coverage_result.success:
                coverage_failed = True

    if json_mode:
        write_json_or_exit(
            build_workspace_result_json(
                workspace_result,
                wall_clock_time=wall_clock_time,
                version_source=multi_runner.version_source,
                package_coverage=package_coverage_results,
                package_fail_under={
                    name: settings.fail_under for name, settings in package_coverage.items()
                },
            ),
            request.output,
        )

    # Exit with error if any tests failed or coverage check failed
    if not workspace_result.all_passed or coverage_failed:
        raise typer.Exit(1) from None


def _package_plans(
    multi_runner: MultiPackageRunner,
    options: RunOptions,
) -> PackagePlans:
    """Build every package's plan, or record why there isn't one.

    Both dry-run renderings go through here, so the text output cannot show
    something the JSON output does not. Building a plan renders the argv, so
    an invalid test-command or version surfaces here too -- as that package's
    error, not as an exception out of the command.

    Returns:
        Package display name -> (plan, error); exactly one is not None.
    """
    plans: dict[str, tuple[RunPlan | None, str | None]] = {}
    for pkg in multi_runner.packages:
        error = multi_runner.get_package_error(pkg.display_name)
        if error is not None:
            plans[pkg.display_name] = (None, error)
            continue
        try:
            plan = RunPlan.from_options(
                versions=multi_runner.get_package_versions(pkg.display_name),
                working_dir=pkg.path,
                config=multi_runner.get_package_config(pkg.display_name),
                options=options,
            )
        except Exception as e:  # noqa: BLE001 - recorded as this package's error
            plans[pkg.display_name] = (None, str(e))
        else:
            plans[pkg.display_name] = (plan, None)
    return plans


def _build_multi_package_dry_run_json(
    multi_runner: MultiPackageRunner,
    options: RunOptions,
    plans: PackagePlans,
) -> dict[str, object]:
    """Build the JSON-serializable payload for a multi-package dry run.

    Args:
        multi_runner: The multi-package runner
        options: Run options, for the workspace's resolved ceiling
        plans: Every package's plan, built once by the caller

    Returns:
        A dict with each package's plan, shaped like the single-package
        ``--dry-run --format json`` payload.
    """
    packages: dict[str, object] = {}
    for name, (plan, error) in plans.items():
        if plan is None:
            # An empty version list would read as "nothing to do" rather
            # than "this package could not be planned".
            packages[name] = {"dry_run": True, "error": error}
        else:
            # Without the per-package ceiling: each plan carries what that
            # package would get on its own, and a workspace enforces one
            # shared limiter instead. Reported once below, as the text
            # rendering has always done.
            packages[name] = build_dry_run_json(plan, include_max_concurrency=False)

    payload: dict[str, object] = {
        "schema": SCHEMA_VERSION,
        "dry_run": True,
        "max_concurrency": multi_runner.max_concurrency(options),
        "packages": packages,
    }
    # Workspace-wide: the supported-version list is fetched once for the
    # whole run, so it belongs beside the packages rather than inside each.
    if multi_runner.version_source is not None:
        payload["version_source"] = multi_runner.version_source.value
    return payload


def _display_multi_package_dry_run(
    multi_runner: MultiPackageRunner,
    options: RunOptions,
    plans: PackagePlans,
    version_modes: set[bool],
) -> None:
    """Display what would be executed in multi-package dry-run mode.

    The timeout shown is what the CLI asked for. Each package's own
    configuration can still supply one, which is why a workspace dry-run
    reports the request rather than a single resolved number.

    Args:
        multi_runner: The multi-package runner
        options: Run options
        plans: Every package's plan, built once by the caller
        version_modes: What :func:`_version_modes` returned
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
    ui.console.print(f"[bold]Version parallelism:[/bold] {_version_mode_label(version_modes)}")
    if options.max_jobs:
        ui.console.print(f"[bold]Max parallel versions:[/bold] {options.max_jobs}")
    ui.console.print(
        f"[bold]Max concurrent uv processes:[/bold] {multi_runner.max_concurrency(options)}"
    )
    ui.console.print(f"[bold]Timeout:[/bold] {_timeout_label(multi_runner, options) or 'none'}")
    ui.console.print("")

    # Per-package details. The commands matter most here: per-package
    # configuration -- a differing test-command, test-dependencies or index
    # setting -- is exactly what a workspace dry-run is for, and it is
    # invisible in the settings above. The JSON rendering carried them all
    # along; only this one did not show them.
    for pkg in packages:
        plan, error = plans[pkg.display_name]
        ui.console.print(f"[bold cyan]{escape(pkg.display_name)}[/bold cyan]")
        ui.console.print(f"  Path: {escape(str(pkg.path))}")
        if plan is None:
            ui.console.print(Text(f"  Cannot be planned: {error}", style="red"))
        else:
            ui.console.print(f"  Versions: {', '.join(plan.versions)}")
            if plan.unpinned_dependencies:
                ui.console.print(
                    "  Unpinned --with: "
                    f"{escape(', '.join(plan.unpinned_dependencies))} "
                    "(newest release each run, unless uv.lock provides it)"
                )
            ui.console.print("  Commands that would be executed:")
            for cmd in plan.commands:
                # soft_wrap: a command is data. See _display_dry_run().
                ui.console.print(f"    [dim]$[/dim] {escape(cmd)}", soft_wrap=True)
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
        except Exception as e:  # noqa: BLE001 - the run reports it properly
            # A package whose versions will not resolve is recorded as that
            # package's error during execution, which is where it belongs.
            # Pre-registering it here is only for the live display.
            print_debug(f"{pkg.display_name}: not registered in the display: {e}")

    # One line per started or finished version when the output cannot be
    # redrawn: the live table showed nothing in a CI log until every package
    # had finished.
    plain = None
    if not ui.live_display_supported():
        known = [len(versions) for versions in progress.statuses.values()]
        plain = PlainProgress(sum(known) or None)

    def on_status_change(
        package_name: str,
        version: str,
        status: TestStatus,
        result: TestResult | None,
    ) -> None:
        progress.update(package_name, version, status, result)
        if plain is not None:
            plain.update(f"{package_name} {version}", status, result)

    return await run_with_progress(
        multi_runner.run_all_async(options=options, on_status_change=on_status_change),
        progress.render,
        plain,
    )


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
