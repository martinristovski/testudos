"""The run path of the CLI, for one package or many.

``cli.py`` owns the typer signatures; everything from building the workspace
to reporting its coverage happens here, whether one package was named or
twenty. It is CLI-layer code — it prints, and it raises ``typer.Exit`` — which
is why it does not live in ``multi_runner.py``: that module orchestrates
runs and knows nothing about how they are displayed.
"""

import asyncio
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NoReturn, TypeAlias

import typer
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from testudos import github, ui
from testudos.cli_common import (
    EXIT_ERROR,
    EXIT_FAILED,
    EXIT_USAGE,
    exit_code_for,
    fail,
    warn_about_config,
    write_json_or_exit,
)
from testudos.config import TestudosConfig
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
    CommandValidationError,
    TestResult,
    TestStatus,
    executed_versions,
    format_seconds,
    junit_path,
    resolve_flag,
)
from testudos.junit import write_fallback_report
from testudos.multi_runner import MultiPackageRunner
from testudos.output import (
    SCHEMA_VERSION,
    build_dry_run_json,
    build_run_result_json,
    build_workspace_result_json,
)
from testudos.runner import RunOptions, RunPlan, TestRunner
from testudos.ui import (
    MultiPackageProgressDisplay,
    ParallelProgressDisplay,
    PlainProgress,
    display_multi_package_results,
    display_results,
    print_debug,
    print_error,
    print_info,
    print_warning,
    run_with_progress,
)
from testudos.workspace import PackageResult, PackageSpec, WorkspaceConfig, WorkspaceResult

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
        single: Show and drive the run as one package rather than a
            workspace -- the CLI sets it when one package was named and
            --discover was not passed
        changed_since: The git ref --changed-since measured changes from
        not_affected: Packages left out because no change since that ref
            reaches them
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
    single: bool = False
    changed_since: str | None = None
    not_affected: list[Path] = field(default_factory=list)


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
        timeout = next(iter(configured))
        return "disabled" if timeout is None else f"{format_seconds(timeout)}s per version"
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
    """Run tests for one package or many: the only run path there is.

    A single package used to have a path of its own in ``cli.run()``, a
    second copy of every step here -- configuration, version resolution,
    coverage settings and their checks, the dry run, coverage reporting, the
    JSON document and the exit code -- and fixes kept landing in one copy and
    not the other. Now every run goes through here. ``request.single`` only
    changes how a one-package run is shown and driven: its own header,
    output streamed to the terminal in sequential mode, a per-version table,
    and the single-package JSON shape.

    Args:
        request: Everything the run needs, assembled by the CLI

    Raises:
        typer.Exit: If the run is invalid, a package fails, or the coverage
            gate fails
    """
    options = request.options
    json_mode = request.format == "json"
    # stdout carries the JSON document only without --output; with it, the
    # terminal gets the human-readable run as well. Treating the two as one
    # left `--format json --output results.json` printing nothing at all.
    stdout_json = json_mode and request.output is None
    single = request.single

    def stop(message: str, cause: BaseException | None = None, code: int = EXIT_ERROR) -> NoReturn:
        fail(message, json_mode=json_mode, output=request.output, cause=cause, code=code)

    # Create workspace config
    try:
        workspace_config = WorkspaceConfig.from_paths(
            paths=request.paths,
            parallel=request.parallel_packages,
            max_workers=request.package_jobs,
        )
    except ValueError as e:
        stop(str(e), code=EXIT_USAGE)

    # A single package may have no pyproject.toml at all -- explicit versions
    # and default settings are a complete run -- so only a workspace is held
    # to the checks that make its packages distinguishable.
    if not single:
        errors = workspace_config.validate()
        if errors:
            for error in errors[:-1]:
                print_error(error)
            stop(errors[-1], code=EXIT_USAGE)

    # Create multi-package runner
    try:
        multi_runner = MultiPackageRunner(
            config=workspace_config,
            explicit_versions=request.explicit_versions,
            include_prerelease=request.include_prerelease,
            offline=request.offline,
            strict_versions=request.strict_versions,
        )
        for pkg in workspace_config.packages:
            warn_about_config(multi_runner.get_package_config(pkg.display_name))
    except Exception as e:
        stop(f"Initializing multi-package runner: {e}")
    version_modes = _version_modes(multi_runner, options)

    # Read from the packages, not from the request: offline can come from a
    # package's own [tool.testudos], and the run was silent about it while
    # `testudos versions`, which reads the resolved setting, said so.
    if multi_runner.offline and not stdout_json:
        print_info("[bold]Offline mode:[/bold] using cached/bundled Python versions")

    # A package that cannot be planned is that package's failure in a
    # workspace, recorded so the rest still runs. On its own there is no
    # "rest": it stops the run, before anything else is checked.
    solo: tuple[PackageSpec, TestRunner] | None = None
    if single:
        only = workspace_config.packages[0]
        package_error = multi_runner.get_package_error(only.display_name)
        only_runner = multi_runner.get_package_runner(only.display_name)
        cause = multi_runner.get_package_cause(only.display_name)
        if only_runner is None:
            stop(f"Loading config: {package_error}", cause, exit_code_for(cause))
        if package_error is not None:
            stop(package_error, cause, exit_code_for(cause))
        if not multi_runner.get_package_versions(only.display_name):
            stop("No Python versions to test", code=EXIT_USAGE)
        solo = (only, only_runner)

    # Resolve coverage settings per package: CLI options win, and each
    # package's own [tool.testudos] supplies the rest.
    package_coverage = {
        pkg.display_name: resolve_coverage_settings(
            config=multi_runner.get_package_config(pkg.display_name),
            coverage=options.coverage,
            coverage_report=request.coverage_report,
            coverage_fail_under=request.coverage_fail_under,
            # Resolved with the same inputs the plan builder uses, so these
            # settings describe what will really be measured.
            coverage_source=options.coverage_source,
            project_path=pkg.path,
        )
        for pkg in workspace_config.packages
    }
    any_coverage = any(s.enabled for s in package_coverage.values())

    # A source that does not exist would measure nothing and reach a coverage
    # verdict on no data. Every package is checked before any is failed, so
    # one run names all of them.
    checked = [
        check_coverage_source(
            pkg.path, settings.source, package_name=None if single else pkg.display_name
        )
        for pkg in workspace_config.packages
        if (settings := package_coverage[pkg.display_name]).enabled
    ]
    if not all(checked):
        stop("Coverage would measure nothing; see the source reported above", code=EXIT_USAGE)

    if any_coverage and not options.dry_run and not check_coverage_available():
        stop(COVERAGE_MISSING_MESSAGE)

    # The plan a single package runs from, built now so that an invalid
    # command stops the run before it starts. Coverage is passed resolved:
    # the detected default is what will be measured.
    single_run: tuple[PackageSpec, TestRunner, RunPlan] | None = None
    if solo is not None:
        only, runner = solo
        settings = package_coverage[only.display_name]
        options = replace(options, coverage=settings.enabled, coverage_source=settings.source)
        try:
            plan = runner.plan(options)
        except CommandValidationError as e:
            stop(str(e), code=EXIT_USAGE)
        single_run = (only, runner, plan)
        version_modes = {plan.parallel}

    # --jobs caps concurrency within the parallel executor and does nothing on
    # a sequential run. Any package whose own [tool.testudos] turns
    # parallelism on makes it meaningful, so the warning asks every package.
    if options.max_jobs is not None and not stdout_json and True not in version_modes:
        print_warning(
            "--jobs has no effect without --parallel; the run is sequential"
            if single
            else "--jobs has no effect without --parallel; every package runs its "
            "versions sequentially"
        )

    if options.dry_run:
        if single_run is not None:
            _, runner, plan = single_run
            if not stdout_json:
                _display_dry_run(plan)
            if json_mode:
                write_json_or_exit(
                    _with_not_affected(
                        build_dry_run_json(plan, version_source=runner.version_source), request
                    ),
                    request.output,
                )
            return
        # Built once and handed to both renderers and the exit-code check.
        plans = _package_plans(multi_runner, options)
        if not stdout_json:
            _display_multi_package_dry_run(multi_runner, options, plans, version_modes)
        if json_mode:
            write_json_or_exit(
                _with_not_affected(
                    _build_multi_package_dry_run_json(multi_runner, options, plans), request
                ),
                request.output,
            )
        # A plan that could not be built for every package is not a plan.
        if any(package_plan is None for package_plan, _ in plans.values()):
            raise typer.Exit(_unplanned_exit_code(multi_runner, plans)) from None
        return

    if not stdout_json:
        if request.not_affected:
            print_info(
                f"[bold]Not affected by changes since {escape(request.changed_since or '')}:"
                f"[/bold] {escape(', '.join(p.name for p in request.not_affected))}"
            )
        if single_run is not None:
            _, runner, plan = single_run
            _announce_single(plan, any_coverage, request.verbose, runner.config)
        else:
            _announce_workspace(multi_runner, options, request, version_modes, any_coverage)

    start_time = time.monotonic()
    if single_run is not None:
        only, runner, plan = single_run
        # One package runs through its own TestRunner: sequential output is
        # streamed to the terminal, which the shared async path cannot do,
        # and the package's own max-concurrency applies.
        if stdout_json:
            results = runner.run(options)
        elif plan.parallel:
            results = _run_parallel_with_display(runner, options)
        else:
            results = _run_sequential_with_display(runner, options, plan.versions, request.quiet)
        workspace_result = WorkspaceResult(
            package_results={only.display_name: PackageResult(package=only, results=results)}
        )
    else:
        try:
            if stdout_json:
                workspace_result = multi_runner.run_all(options)
            else:
                workspace_result = _run_multi_package_with_display(
                    multi_runner, options, show_versions=request.verbose
                )
        except Exception as e:
            stop(f"Test execution failed: {e}")
    wall_clock_time = time.monotonic() - start_time

    if not stdout_json:
        print_info("")
        if single_run is not None:
            display_results(results, wall_clock_time=wall_clock_time)
        else:
            display_multi_package_results(workspace_result, wall_clock_time=wall_clock_time)
        if not request.quiet:
            _show_failed_output(workspace_result, single_run[2] if single_run else None, options)

    # Coverage is reported whether or not every package passed, so
    # --coverage-fail-under is not silently skipped by an unrelated failure.
    coverage_failed = False
    package_coverage_results: dict[str, CoverageResult] = {}
    if any_coverage and not stdout_json:
        print_info("" if single else "\n[bold]Coverage Reports:[/bold]")
    for pkg_name, pkg_result in workspace_result.package_results.items():
        settings = package_coverage[pkg_name]
        # A package that could not be planned never ran and has no data.
        if not settings.enabled or pkg_result.errored:
            continue
        if not single and not stdout_json:
            print_info(f"\n[cyan]{escape(pkg_name)}:[/cyan]")
        coverage_result = handle_coverage_reporting(
            pkg_result.package.path,
            # Only the versions that ran: a fail-fast skip measured nothing.
            executed_versions(pkg_result.results),
            settings.report_formats,
            settings.fail_under,
            settings.combine,
            quiet=stdout_json,
        )
        package_coverage_results[pkg_name] = coverage_result
        if not coverage_result.success:
            coverage_failed = True

    # A JUnit report for every version that ran or was meant to: pytest wrote
    # its own where it could, and testudos fills in the rest.
    for pkg_name, pkg_result in workspace_result.package_results.items():
        junit_dir = options.junit_xml or multi_runner.get_package_config(pkg_name).junit_xml
        if not junit_dir:
            continue
        for version, result in pkg_result.results.items():
            report = junit_path(pkg_result.package.path, Path(junit_dir).expanduser(), version)
            if not report.exists():
                write_fallback_report(report, result)
            result.junit_xml = str(report)

    # GitHub Actions: annotations for what failed, and the summary table.
    source = single_run[1].version_source if single_run else multi_runner.version_source
    for pkg_name, pkg_result in workspace_result.package_results.items():
        github.annotate_results(pkg_result.results, None if single else pkg_name)
        if pkg_result.errored:
            github.annotate("error", f"{pkg_name}: not run", pkg_result.error or "")
    for pkg_name, coverage_result in package_coverage_results.items():
        github.annotate_coverage(coverage_result, None if single else pkg_name)
    github.write_summary(
        {name: p.results for name, p in workspace_result.package_results.items()},
        single=single,
        coverage=package_coverage_results,
        errors={
            name: p.error or "" for name, p in workspace_result.package_results.items() if p.errored
        },
        version_source=source.value if source else None,
        wall_clock_time=wall_clock_time,
    )

    if json_mode:
        if single_run is not None:
            only, runner, _ = single_run
            payload = build_run_result_json(
                results,
                wall_clock_time=wall_clock_time,
                coverage=package_coverage_results.get(only.display_name),
                coverage_fail_under=package_coverage[only.display_name].fail_under,
                version_source=runner.version_source,
            )
        else:
            payload = build_workspace_result_json(
                workspace_result,
                wall_clock_time=wall_clock_time,
                version_source=multi_runner.version_source,
                package_coverage=package_coverage_results,
                package_fail_under={
                    name: settings.fail_under for name, settings in package_coverage.items()
                },
            )
        write_json_or_exit(_with_not_affected(payload, request), request.output)

    if not workspace_result.all_passed or coverage_failed:
        raise typer.Exit(_run_exit_code(workspace_result, coverage_failed)) from None


def _with_not_affected(payload: dict[str, object], request: WorkspaceRequest) -> dict[str, object]:
    """Add the packages --changed-since left out, when it was given."""
    if request.changed_since:
        payload["not_affected"] = [str(p) for p in request.not_affected]
    return payload


def _unplanned_exit_code(multi_runner: MultiPackageRunner, plans: PackagePlans) -> int:
    """The exit code for a dry run in which some package could not be planned."""
    causes = []
    for pkg in multi_runner.packages:
        if multi_runner.get_package_error(pkg.display_name) is not None:
            causes.append(multi_runner.get_package_cause(pkg.display_name))
        elif plans[pkg.display_name][0] is None:
            # The plan would not build: an invalid command or argument.
            causes.append(CommandValidationError())
    return _worst_exit_code(causes)


def _worst_exit_code(causes: list[BaseException | None]) -> int:
    """A usage error only when every cause is one; otherwise an error.

    A broken configuration or a requires-python nothing satisfies is fixed by
    editing a file; anything else that kept a package from running -- an
    outage, a crash -- is not.
    """
    codes = {exit_code_for(cause) for cause in causes}
    return EXIT_USAGE if codes == {EXIT_USAGE} else EXIT_ERROR


def _run_exit_code(workspace_result: WorkspaceResult, coverage_failed: bool) -> int:
    """The exit code for a run that did not pass.

    A failing test or coverage threshold is the answer CI asked for, so it
    wins; otherwise something kept versions from running -- a package that
    could not be planned, an environment uv could not install.
    """
    results = [
        result
        for package in workspace_result.package_results.values()
        for result in package.results.values()
    ]
    if coverage_failed or any(
        not r.success and not r.skipped and not r.setup_failed for r in results
    ):
        return EXIT_FAILED
    errored = [p for p in workspace_result.package_results.values() if p.errored]
    if errored:
        return _worst_exit_code([p.cause for p in errored])
    return EXIT_ERROR


def _announce_single(plan: RunPlan, coverage: bool, verbose: bool, config: TestudosConfig) -> None:
    """The header of a one-package run."""
    mode = "parallel" if plan.parallel else "sequential"
    print_info(f"[bold]Testing Python versions:[/bold] {', '.join(plan.versions)} ({mode})")
    if coverage:
        print_info("[bold]Coverage:[/bold] enabled")
    if plan.timeout:
        print_info(f"[bold]Timeout:[/bold] {format_seconds(plan.timeout)}s per version")
    if verbose:
        command_line = escape(f"{config.test_command} {' '.join(config.test_args)}")
        print_info(f"[dim]Test command:[/dim] {command_line}")
        print_info(f"[dim]Working directory:[/dim] {escape(str(plan.working_dir))}")
        if plan.parallel and plan.max_jobs:
            print_info(f"[dim]Max parallel jobs:[/dim] {plan.max_jobs}")
        if plan.parallel:
            print_info(f"[dim]Max concurrent uv processes:[/dim] {plan.max_concurrency}")
    print_info("")


def _announce_workspace(
    multi_runner: MultiPackageRunner,
    options: RunOptions,
    request: WorkspaceRequest,
    version_modes: set[bool],
    coverage: bool,
) -> None:
    """The header of a workspace run."""
    pkg_names = [pkg.display_name for pkg in multi_runner.packages]
    pkg_mode = "parallel" if request.parallel_packages else "sequential"
    print_info(f"[bold]Testing {len(pkg_names)} packages:[/bold] {escape(', '.join(pkg_names))}")
    print_info(
        f"[bold]Mode:[/bold] packages={pkg_mode}, versions={_version_mode_label(version_modes)}"
    )
    if coverage:
        print_info("[bold]Coverage:[/bold] enabled")
    timeout_label = _timeout_label(multi_runner, options)
    if timeout_label:
        print_info(f"[bold]Timeout:[/bold] {timeout_label}")
    print_info(f"[bold]Max concurrent uv processes:[/bold] {multi_runner.max_concurrency(options)}")
    if request.verbose:
        if request.parallel_packages and request.package_jobs:
            print_info(f"[dim]Max parallel packages:[/dim] {request.package_jobs}")
        if options.max_jobs and True in version_modes:
            print_info(f"[dim]Max parallel versions per package:[/dim] {options.max_jobs}")
    print_info("")


def _show_failed_output(
    workspace_result: WorkspaceResult, plan: RunPlan | None, options: RunOptions
) -> None:
    """Print what the failing runs printed, when it was captured.

    A workspace captures every package's output, and so do the parallel
    executor and a sequential run writing JSON to --output; a plain
    sequential run of one package streamed it already. Printed as Text,
    never as markup: pytest's parametrize ids are bracketed, and `[param1]`
    vanished as a style tag while `[/tmp/x]` raised a MarkupError.
    """
    if plan is not None:
        results = next(iter(workspace_result.package_results.values())).results
        # A setup is always captured, so its failure is shown even when the
        # suite's own output was streamed.
        captured = plan.parallel or options.capture_output
        failed = [
            r
            for r in results.values()
            if not r.success and not r.skipped and (captured or r.setup_failed)
        ]
        if failed:
            ui.console.print("\n[bold red]Failed test output:[/bold red]")
        for result in failed:
            ui.console.print(f"\n[bold]Python {result.version}:[/bold]")
            github.start_group(f"Python {result.version} output")
            if result.output:
                ui.console.print(Text(result.output))
            if result.error:
                ui.console.print(Text(result.error, style="red"))
            github.end_group()
        return

    for pkg_name, pkg_result in workspace_result.package_results.items():
        if pkg_result.success:
            continue
        failed_output = pkg_result.get_failed_output()
        if failed_output:
            ui.console.print(f"\n[bold red]Failed output for {escape(pkg_name)}:[/bold red]")
            github.start_group(f"{pkg_name} output")
            ui.console.print(Text(failed_output))
            github.end_group()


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

    # Escaped: a table cell given a str is rendered as markup, so a test
    # argument like `test_a[param1]` lost its brackets here too.
    table.add_row("Python versions", ", ".join(plan.versions))
    table.add_row("Test command", escape(plan.test_command))
    table.add_row("Test args", escape(" ".join(plan.test_args)) if plan.test_args else "(none)")
    table.add_row("Working directory", escape(str(plan.working_dir)))
    table.add_row("Execution mode", "parallel" if plan.parallel else "sequential")
    if plan.parallel and plan.max_jobs:
        table.add_row("Max parallel jobs", str(plan.max_jobs))
    if plan.parallel:
        table.add_row("Max concurrent uv processes", str(plan.max_concurrency))
    table.add_row(
        "Timeout", f"{format_seconds(plan.timeout)}s per version" if plan.timeout else "disabled"
    )
    table.add_row("Coverage", "enabled" if plan.coverage else "disabled")
    table.add_row(
        "Setup",
        f"enabled ({format_seconds(plan.setup_timeout or 0)}s per version)"
        if plan.setup
        else "disabled",
    )
    if plan.unpinned_dependencies:
        table.add_row(
            "Unpinned --with",
            escape(", ".join(plan.unpinned_dependencies))
            + " (newest release each run, unless uv.lock provides it)",
        )

    ui.console.print(table)

    # Commands that would be executed.
    #
    # soft_wrap: these are data, not prose. The console wraps at its width,
    # which defaults to 80 whenever stdout is not a terminal, so a moderately
    # long project path came back broken mid-token -- `--dry-run > plan.txt`
    # produced a command that will not run, which is the one thing --dry-run
    # exists to show.
    #
    # Escaped, because a command is not markup: `--with 'pkg[extra]'` was
    # printed as `--with 'pkg'`, Rich having taken `[extra]` for a style tag.
    ui.console.print("\n[bold]Commands that would be executed:[/bold]")
    for cmd in plan.commands:
        ui.console.print(f"  [dim]$[/dim] {escape(cmd)}", soft_wrap=True)


async def _run_parallel_with_display_async(
    runner: TestRunner,
    options: RunOptions,
) -> dict[str, TestResult]:
    """Run tests in parallel, showing progress as they go.

    A live table on a terminal; one line per started or finished version, with
    a heartbeat, anywhere else -- a CI log cannot be redrawn in place.

    Args:
        runner: The test runner instance
        options: Run options

    Returns:
        Dictionary of test results
    """
    progress = ParallelProgressDisplay(runner.versions)
    plain = None if ui.live_display_supported() else PlainProgress(len(runner.versions))

    def on_status_change(version: str, status: TestStatus, result: TestResult | None) -> None:
        progress.update(version, status, result)
        if plain is not None:
            plain.update(f"Python {version}", status, result)

    return await run_with_progress(
        runner.run_async(options=options, on_status_change=on_status_change),
        progress.render,
        plain,
    )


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
            # On GitHub Actions the version's streamed output folds into one
            # line of the log; elsewhere this prints nothing.
            github.start_group(f"Python {version}")
            if not quiet:
                ui.console.print(f"[bold]Testing Python {version}...[/bold]")
        elif result is not None:
            if not result.skipped:
                github.end_group()
            completed += 1
            duration = f" ({result.duration:.1f}s)" if result.duration else ""
            if result.skipped:
                # A fail-fast skip is not a success, so it fell through to
                # "Failed" -- one failure was announced as several.
                marker = "[dim]- Skipped[/dim]"
            elif result.setup_failed:
                marker = "[red]✗ Setup failed[/red]"
            elif result.success:
                marker = f"[green]✓ Passed{duration}[/green]"
            else:
                marker = f"[red]✗ Failed{duration}[/red]"
            ui.console.print(f"{marker}  [dim]({completed}/{total} completed)[/dim]")

    return runner.run(options, on_status_change=on_status_change)
