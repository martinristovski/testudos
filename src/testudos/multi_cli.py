"""The run path of the CLI, for one package or many.

``cli.py`` owns the typer signatures; everything from building the workspace
to reporting its coverage happens here, whether one package was named or
twenty. It is CLI-layer code — it prints, and it raises ``typer.Exit`` — which
is why it does not live in ``multi_runner.py``: that module orchestrates
runs and knows nothing about how they are displayed.
"""

import asyncio
import contextlib
import time
from collections.abc import Callable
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
    EXIT_INTERRUPTED,
    EXIT_USAGE,
    exit_code_for,
    fail,
    warn_about_config,
    warn_about_untested_floor,
    write_json_or_exit,
)
from testudos.config import TestudosConfig
from testudos.coverage import (
    CoverageResult,
    run_config_problem,
)
from testudos.coverage_cli import (
    CoverageJob,
    CoverageSettings,
    check_coverage_source,
    report_coverage,
    resolve_coverage_settings,
)
from testudos.executor import (
    StatusCallback,
    TestResult,
    TestStatus,
    executed_versions,
    format_seconds,
    interrupted_result,
)
from testudos.junit import write_fallback_report
from testudos.multi_runner import MultiPackageRunner, PackageStatusCallback
from testudos.output import (
    SCHEMA_VERSION,
    build_dry_run_json,
    build_run_result_json,
    build_workspace_result_json,
    generated_by,
)
from testudos.plan import (
    CommandValidationError,
    RunOptions,
    RunPlan,
    junit_path,
    redact_credentials,
    resolve_flag,
)
from testudos.python_version import version_sort_key
from testudos.runner import TestRunner
from testudos.tools import ignoring_termination_signals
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

    One object rather than a parameter per option, so a new option is added
    in one place and cannot be lost on the way, and ``options`` is the same
    ``RunOptions`` every package is planned from.

    Attributes:
        paths: The packages to test
        options: What the user asked for, before any package's config
        explicit_versions: Versions from --python, if given
        include_prerelease: Whether --include-prerelease was passed
        offline: Whether the endoflife.date call is skipped
        strict_versions: Whether a fallback matrix fails the run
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
        affected_by: Why each package that was kept is affected: the file
            that changed, or the package it depends on
    """

    paths: list[Path]
    options: RunOptions
    explicit_versions: list[str] | None = None
    include_prerelease: bool | None = None
    offline: bool | None = None
    strict_versions: bool | None = None
    coverage_report: list[str] | None = None
    coverage_fail_under: float | None = None
    verbose: bool = False
    quiet: bool = False
    format: str = "text"
    output: Path | None = None
    single: bool = False
    changed_since: str | None = None
    not_affected: list[Path] = field(default_factory=list)
    affected_by: dict[Path, str] = field(default_factory=dict)

    @property
    def json_mode(self) -> bool:
        """Whether a JSON document is produced, to stdout or --output."""
        return self.format == "json"

    @property
    def stdout_json(self) -> bool:
        """Whether stdout carries the JSON document and nothing else.

        Only without --output: with it, the terminal gets the human-readable
        run as well.
        """
        return self.json_mode and self.output is None

    def label(self, name: str) -> str | None:
        """A package's name where a workspace names it; None for a single package."""
        return None if self.single else name

    def prefix(self, name: str) -> str:
        """The start of a message about one package: its name, in a workspace."""
        return "" if self.single else f"{name}: "


def _timeout_label(multi_runner: MultiPackageRunner, options: RunOptions) -> str | None:
    """How to describe the per-version timeout a workspace run will use.

    ``--timeout`` overrides every package, so it is reported as the number it
    is. Without it the packages decide for themselves: one number when they
    agree, and a note that it varies when they do not.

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
    when not, so a configured ``parallel = true`` never outvotes an explicit
    ``--no-parallel``. Asked once, so the warning and the labels cannot
    disagree about it.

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

    Read from the packages, not the flag: a workspace whose packages all
    configure ``parallel = true`` runs in parallel without ``--parallel``.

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

    Every step -- configuration, version resolution, coverage settings and
    their checks, the dry run, coverage reporting, the JSON document and the
    exit code -- exists once, here, so the two modes cannot drift apart
    (#216). ``request.single`` only changes how a one-package run is shown
    and driven: its own header, output streamed to the terminal in sequential
    mode, a per-version table, and the single-package JSON shape.

    The run is planned (:func:`_plan_run`), then either shown as a dry run or
    announced, executed (:func:`_execute`) and reported (:func:`_report`).

    Args:
        request: Everything the run needs, assembled by the CLI

    Raises:
        typer.Exit: If the run is invalid, a package fails, or the coverage
            gate fails
    """
    run = _plan_run(request)
    if run.options.dry_run:
        _dry_run(run)
        return
    _announce(run)
    # Spans both: an interrupt during the tests holds SIGTERM off from the
    # moment it is caught until the last report is written.
    with contextlib.ExitStack() as held:
        _report(_execute(run, held), held)


@dataclass
class _Run:
    """A run resolved and planned, before anything executes.

    Built by :func:`_plan_run`, and read by every step after it.
    ``single_run`` is set exactly when ``request.single`` is.

    Attributes:
        request: What the CLI asked for
        options: The run options; a single package's carry its resolved
            coverage settings
        multi_runner: The packages, their configuration and their versions
        version_modes: Whether each package runs its versions in parallel
        package_coverage: Each package's coverage settings
        workspace_plans: A workspace's plans, the unplannable included with
            their errors; None for a single package
        single_run: The one package, its runner and its plan
    """

    request: WorkspaceRequest
    options: RunOptions
    multi_runner: MultiPackageRunner
    version_modes: set[bool]
    package_coverage: dict[str, CoverageSettings]
    workspace_plans: PackagePlans | None
    single_run: tuple[PackageSpec, TestRunner, RunPlan] | None

    @property
    def single(self) -> bool:
        return self.request.single

    @property
    def json_mode(self) -> bool:
        return self.request.json_mode

    @property
    def stdout_json(self) -> bool:
        return self.request.stdout_json

    @property
    def planned(self) -> dict[str, RunPlan]:
        """Each package's plan, for those that could be planned."""
        if self.single_run is not None:
            return {self.single_run[0].display_name: self.single_run[2]}
        plans = self.workspace_plans or {}
        return {name: plan for name, (plan, _) in plans.items() if plan is not None}

    @property
    def any_coverage(self) -> bool:
        return any(settings.enabled for settings in self.package_coverage.values())

    @property
    def unpinned(self) -> dict[str, list[str]]:
        return {name: plan.unpinned_dependencies for name, plan in self.planned.items()}

    def label(self, name: str) -> str | None:
        return self.request.label(name)

    def prefix(self, name: str) -> str:
        return self.request.prefix(name)


def _stop(
    request: WorkspaceRequest,
    message: str,
    cause: BaseException | None = None,
    code: int = EXIT_ERROR,
) -> NoReturn:
    fail(message, json_mode=request.json_mode, output=request.output, cause=cause, code=code)


def _plan_run(request: WorkspaceRequest) -> _Run:
    """Load, resolve and check everything a run needs, and plan it.

    Everything that can stop a run before it starts stops it here.
    """
    options = request.options
    single = request.single
    stdout_json = request.stdout_json

    try:
        workspace_config = WorkspaceConfig.from_paths(paths=request.paths)
    except ValueError as e:
        _stop(request, str(e), code=EXIT_USAGE)

    # A single package may have no pyproject.toml at all -- explicit versions
    # and default settings are a complete run -- so only a workspace is held
    # to the checks that make its packages distinguishable.
    if not single:
        errors = workspace_config.validate()
        if errors:
            for error in errors[:-1]:
                print_error(error)
            _stop(request, errors[-1], code=EXIT_USAGE)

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
        _stop(request, f"Initializing multi-package runner: {e}")
    version_modes = _version_modes(multi_runner, options)

    # Read from the packages, not from the request: offline can come from a
    # package's own [tool.testudos].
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
            _stop(request, f"Loading config: {package_error}", cause, exit_code_for(cause))
        if package_error is not None:
            _stop(request, package_error, cause, exit_code_for(cause))
        if not multi_runner.get_package_versions(only.display_name):
            _stop(request, "No Python versions to test", code=EXIT_USAGE)
        solo = (only, only_runner)

    # Versions are resolved by now (an error was recorded or stopped the run),
    # which is what tells a package which cycles it admits but never tests.
    for pkg in workspace_config.packages:
        if multi_runner.get_package_error(pkg.display_name) is None:
            warn_about_untested_floor(
                multi_runner.get_package_runner(pkg.display_name), request.label(pkg.display_name)
            )

    # Resolve coverage settings per package: CLI options win, and each
    # package's own [tool.testudos] supplies the rest.
    package_coverage = {
        pkg.display_name: resolve_coverage_settings(
            config=multi_runner.get_package_config(pkg.display_name),
            coverage=options.coverage,
            coverage_report=request.coverage_report,
            coverage_fail_under=request.coverage_fail_under,
            coverage_source=options.coverage_source,
        )
        for pkg in workspace_config.packages
    }

    # A coverage source testudos was given that does not exist would measure
    # nothing and reach a coverage verdict on no data. Every package is
    # checked before any is failed, so one run names all of them.
    checked = [
        check_coverage_source(pkg.path, settings, package_name=request.label(pkg.display_name))
        for pkg in workspace_config.packages
        if (settings := package_coverage[pkg.display_name]).enabled
    ]
    if not all(checked):
        _stop(
            request,
            "Coverage source not found; see the source reported above",
            code=EXIT_USAGE,
        )

    # The plan a single package runs from, built now so that an invalid
    # command stops the run before it starts, with coverage as resolved.
    single_run: tuple[PackageSpec, TestRunner, RunPlan] | None = None
    if solo is not None:
        only, runner = solo
        settings = package_coverage[only.display_name]
        options = replace(options, coverage=settings.enabled, coverage_source=settings.source)
        try:
            plan = runner.plan(options)
        except CommandValidationError as e:
            _stop(request, str(e), code=EXIT_USAGE)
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

    # Built once: the workspace dry run renders these same plans.
    workspace_plans = None if single_run is not None else _package_plans(multi_runner, options)

    run = _Run(
        request=request,
        options=options,
        multi_runner=multi_runner,
        version_modes=version_modes,
        package_coverage=package_coverage,
        workspace_plans=workspace_plans,
        single_run=single_run,
    )
    # lowest-direct's oldest releases are worth a warning in a dry run too,
    # which is where such a job is previewed.
    for name, plan in run.planned.items():
        if plan.unbounded_requirements:
            print_warning(
                f"{run.prefix(name)}--resolution lowest-direct installs the oldest "
                f"release of {', '.join(plan.unbounded_requirements)}, which nothing gives a "
                'lower bound. Give one (test-dependencies = ["pytest>=8"]), or install it '
                "from a dependency group that has one."
            )
    return run


def _dry_run(run: _Run) -> None:
    """Show what would run, and write it as JSON when asked to."""
    request = run.request
    if run.single_run is not None:
        _, runner, plan = run.single_run
        if not run.stdout_json:
            _display_dry_run(plan)
            _display_inherited(runner.config)
        if run.json_mode:
            write_json_or_exit(
                _with_not_affected(
                    build_dry_run_json(plan, version_source=runner.version_source), request
                ),
                request.output,
            )
        return
    plans = run.workspace_plans or {}
    if not run.stdout_json:
        _display_multi_package_dry_run(run.multi_runner, run.options, plans, run.version_modes)
    if run.json_mode:
        write_json_or_exit(
            _with_not_affected(
                _build_multi_package_dry_run_json(run.multi_runner, run.options, plans), request
            ),
            request.output,
        )
    # A plan that could not be built for every package is not a plan.
    if any(package_plan is None for package_plan, _ in plans.values()):
        raise typer.Exit(_unplanned_exit_code(run.multi_runner, plans)) from None


def _announce(run: _Run) -> None:
    """Warn about what the run will resolve fresh, and print its header."""
    request = run.request
    # Said before a real run as well as in its document; a dry run lists them
    # itself.
    for name, requirements in run.unpinned.items():
        if requirements:
            print_warning(
                f"{run.prefix(name)}{', '.join(requirements)} "
                f"{'is' if len(requirements) == 1 else 'are'} resolved outside the lockfile, "
                "to the newest release on every run. Pin with ==, or install from a locked "
                "group or extra (test-groups / test-extras); require-pinned refuses them."
            )

    if run.stdout_json:
        return
    if request.not_affected:
        print_info(
            f"[bold]Not affected by changes since {escape(request.changed_since or '')}:"
            f"[/bold] {escape(', '.join(p.name for p in request.not_affected))}"
        )
    if request.verbose:
        for path, why in request.affected_by.items():
            print_info(f"[dim]{escape(path.name)}: {escape(why)}[/dim]")
    if run.options.deadline is not None:
        print_info(f"[bold]Deadline:[/bold] {format_seconds(run.options.deadline)}s for the run")
    if run.single_run is not None:
        _, runner, plan = run.single_run
        _announce_single(plan, run.any_coverage, request.verbose, runner.config)
    else:
        _announce_workspace(
            run.multi_runner, run.options, request, run.version_modes, run.any_coverage
        )


@dataclass
class _Report:
    """What ran, and what reporting has produced so far.

    Made by :func:`_execute`; each reporting step reads it and adds to it.

    Attributes:
        run: The run as planned
        options: The options the run executed with, its deadline set
        workspace_result: Every package's results
        wall_clock_time: How long the run took
        interrupted: Whether an interrupt stopped the run or a step of
            reporting it
        coverage: Each package's coverage result, once reported
    """

    run: _Run
    options: RunOptions
    workspace_result: WorkspaceResult
    wall_clock_time: float
    interrupted: bool
    coverage: dict[str, CoverageResult] = field(default_factory=dict)

    @property
    def coverage_failed(self) -> bool:
        """Whether any package missed its coverage threshold, or failed to report."""
        return any(not result.success for result in self.coverage.values())

    @property
    def results(self) -> dict[str, TestResult]:
        """The one package's results, in a single-package run."""
        assert self.run.single_run is not None, "a workspace has a result per package"
        return self.workspace_result.package_results[self.run.single_run[0].display_name].results


def _execute(run: _Run, held: contextlib.ExitStack) -> _Report:
    """Run the tests, keeping what finished when an interrupt stops them.

    On an interrupt, SIGTERM and SIGHUP are held off at once, in ``held``,
    which stays open while the results are reported: a cancelled CI job's
    SIGTERM follows its SIGINT within seconds.
    """
    multi_runner = run.multi_runner

    # Every result as it arrives, so an interrupted run can still report what
    # had finished: an interrupt unwinds the executors and their return values
    # with them.
    collected: dict[str, dict[str, TestResult]] = {}

    def record(package: str, version: str, result: TestResult | None) -> None:
        if result is not None:
            collected.setdefault(package, {})[version] = result

    interrupted = False
    start_time = time.monotonic()
    options = run.options
    if options.deadline is not None:
        # One moment for every package, measured from the start of the run.
        options = replace(options, deadline_at=start_time + options.deadline)
    try:
        if run.single_run is not None:
            only, runner, plan = run.single_run

            def record_single(version: str, _status: TestStatus, result: TestResult | None) -> None:
                record(only.display_name, version, result)

            # One package runs through its own TestRunner: sequential output
            # can stream to the terminal, since nothing else shares it, and the
            # package's own max-concurrency applies.
            if run.stdout_json:
                results = runner.run(options, on_status_change=record_single)
            elif plan.parallel:
                results = _run_parallel_with_display(runner, options, record_single)
            else:
                results = _run_sequential_with_display(
                    runner, options, plan.versions, run.request.quiet, record_single
                )
            workspace_result = WorkspaceResult(
                package_results={only.display_name: PackageResult(package=only, results=results)}
            )
        else:

            def record_package(
                package: str, version: str, _status: TestStatus, result: TestResult | None
            ) -> None:
                record(package, version, result)

            try:
                if run.stdout_json:
                    workspace_result = multi_runner.run_all(options, record_package)
                else:
                    workspace_result = _run_multi_package_with_display(
                        multi_runner, options, record_package, show_versions=run.request.verbose
                    )
            except Exception as e:
                _stop(run.request, f"Test execution failed: {e}")
    except KeyboardInterrupt:
        # Ctrl-C, or SIGTERM / SIGHUP turned into one: the executors have
        # stopped every test process. What finished is reported, the rest is
        # recorded as interrupted, and the run exits EXIT_INTERRUPTED.
        held.enter_context(ignoring_termination_signals())
        interrupted = True
        github.end_open_verbatim()
        workspace_result = _interrupted_workspace(
            multi_runner, run.single_run[0] if run.single_run else None, collected
        )
        print_warning("Interrupted: reporting the versions that finished")
    return _Report(
        run=run,
        options=options,
        workspace_result=workspace_result,
        wall_clock_time=time.monotonic() - start_time,
        interrupted=interrupted,
    )


def _report(report: _Report, held: contextlib.ExitStack) -> None:
    """Report what ran, one step at a time, and exit with the run's code.

    The first interrupt -- during the tests or in a step -- is reported, not
    obeyed: it ends the step it arrives in, the steps after it still write
    what they can, and SIGTERM and SIGHUP are held off from then on, in
    ``held``, since a cancelled CI job's SIGTERM follows its SIGINT within
    seconds. An interrupt after that stops the run at once.

    Raises:
        typer.Exit: With the run's exit code, when it is not 0
    """
    steps = _REPORTING_STEPS if report.run.json_mode else _REPORTING_STEPS[:-1]
    for step in steps:
        try:
            step(report)
        except KeyboardInterrupt:
            if report.interrupted:
                raise
            report.interrupted = True
            held.enter_context(ignoring_termination_signals())
            github.end_open_verbatim()
            print_warning("Interrupted while reporting: writing what is left of the report")

    if report.interrupted:
        raise typer.Exit(EXIT_INTERRUPTED) from None
    result = report.workspace_result
    if not result.all_passed or report.coverage_failed:
        raise typer.Exit(_run_exit_code(result, report.coverage_failed)) from None


def _report_results(report: _Report) -> None:
    """The results table, the output of what failed, and warnings about how it ran."""
    run = report.run
    if not run.stdout_json:
        print_info("")
        if run.single_run is not None:
            display_results(report.results, wall_clock_time=report.wall_clock_time)
        else:
            display_multi_package_results(
                report.workspace_result, wall_clock_time=report.wall_clock_time
            )
        if not run.request.quiet:
            _show_failed_output(
                report.workspace_result,
                run.single_run[2] if run.single_run else None,
                report.options,
            )
    _warn_about_stray_processes(report.workspace_result, run.single)
    _warn_about_online_tests(report.workspace_result, run.single)


def _report_coverage(report: _Report) -> None:
    """Each package's coverage: combined, reported, and checked against its threshold.

    The packages report concurrently, within the run's ceiling on processes,
    and each one's section is printed whole, in workspace order.
    """
    run = report.run
    if report.interrupted or not run.any_coverage:
        return
    if not run.stdout_json:
        print_info("" if run.single else "\n[bold]Coverage Reports:[/bold]")
    packages = report.workspace_result.package_results
    jobs: dict[str, CoverageJob] = {}
    for name, pkg_result in packages.items():
        settings = run.package_coverage[name]
        # A package that could not be planned never ran and has no data.
        if settings.enabled and not pkg_result.errored:
            # Only the versions that ran: a fail-fast skip measured nothing.
            versions = executed_versions(pkg_result.results)
            # Nor does one whose every version needed a newer uv.
            if not versions and any(r.uv_outdated for r in pkg_result.results.values()):
                continue
            jobs[name] = CoverageJob(pkg_result.package.path, versions, settings)

    def heading(pkg_name: str) -> None:
        if not run.single and not run.stdout_json:
            print_info(f"\n[cyan]{escape(pkg_name)}:[/cyan]")
        problem = run_config_problem(packages[pkg_name].package.path)
        if problem is not None:
            print_warning(
                f"{run.prefix(pkg_name)}The project's coverage configuration "
                f"could not be read ({problem}), so the run measured --coverage-source or "
                "the detected layout, with subprocess measurement, and none of its "
                "settings: its plugins, concurrency and the rest were not applied"
            )

    report_coverage(
        jobs,
        limit=run.multi_runner.max_concurrency(report.options),
        quiet=run.stdout_json,
        deadline_at=report.options.deadline_at,
        heading=heading,
        on_reported=report.coverage.__setitem__,
    )


def _write_junit_reports(report: _Report) -> None:
    """A JUnit report for every version that ran or was meant to.

    pytest wrote its own where it could; testudos fills in the rest.
    """
    multi_runner = report.run.multi_runner
    for pkg_name, pkg_result in report.workspace_result.package_results.items():
        junit_dir = report.options.junit_xml or multi_runner.get_package_config(pkg_name).junit_xml
        if not junit_dir:
            continue
        for version, result in pkg_result.results.items():
            package = multi_runner.junit_package(pkg_name)
            path = junit_path(
                pkg_result.package.path, Path(junit_dir).expanduser(), version, package
            )
            if not path.exists():
                write_fallback_report(path, result, package)
            result.junit_xml = str(path)


def _report_to_github(report: _Report) -> None:
    """GitHub Actions: annotations for what failed, and the summary table.

    The tests that failed come from the JUnit reports; a version they account
    for needs no annotation of its own, and the tests take what is left of
    GitHub's per-step limit.
    """
    run = report.run
    packages = report.workspace_result.package_results
    source = run.single_run[1].version_source if run.single_run else run.multi_runner.version_source
    failed = (
        github.failed_tests(
            {name: (p.package.path, p.results) for name, p in packages.items()},
            single=run.single,
        )
        if github.enabled()
        else []
    )
    explained = github.explained_versions(failed)
    for pkg_name, pkg_result in packages.items():
        label = run.label(pkg_name)
        github.annotate_results(pkg_result.results, label, explained.get(label, set()))
        if pkg_result.errored:
            github.annotate("error", f"{pkg_name}: not run", pkg_result.error or "")
    github.annotate_not_started({run.label(name): p.results for name, p in packages.items()})
    for pkg_name, coverage_result in report.coverage.items():
        github.annotate_coverage(coverage_result, run.label(pkg_name))
    if report.interrupted:
        github.annotate("error", "Interrupted", "The run was stopped before it finished")
    github.annotate_failed_tests(failed)
    github.write_summary(
        {name: p.results for name, p in packages.items()},
        single=run.single,
        coverage=report.coverage,
        errors={name: p.error or "" for name, p in packages.items() if p.errored},
        version_source=source.value if source else None,
        wall_clock_time=report.wall_clock_time,
        interrupted=report.interrupted,
        failed=failed,
    )


def _write_json(report: _Report) -> None:
    """The run's JSON document, to stdout or --output."""
    run = report.run
    if run.single_run is not None:
        only, runner, _ = run.single_run
        payload = build_run_result_json(
            report.results,
            wall_clock_time=report.wall_clock_time,
            coverage=report.coverage.get(only.display_name),
            coverage_fail_under=run.package_coverage[only.display_name].fail_under,
            version_source=runner.version_source,
            unpinned_dependencies=run.unpinned.get(only.display_name),
        )
    else:
        payload = build_workspace_result_json(
            report.workspace_result,
            wall_clock_time=report.wall_clock_time,
            version_source=run.multi_runner.version_source,
            package_coverage=report.coverage,
            package_fail_under={
                name: settings.fail_under for name, settings in run.package_coverage.items()
            },
            package_unpinned=run.unpinned,
        )
    if report.interrupted:
        payload["interrupted"] = True
    write_json_or_exit(_with_not_affected(payload, run.request), run.request.output)


# In order. Coverage is reported whether or not every package passed, so an
# unrelated failure never hides a --coverage-fail-under miss. The JSON
# document is last, and written only in JSON mode.
_REPORTING_STEPS: tuple[Callable[[_Report], None], ...] = (
    _report_results,
    _report_coverage,
    _write_junit_reports,
    _report_to_github,
    _write_json,
)


def _warn_about_stray_processes(workspace_result: WorkspaceResult, single: bool) -> None:
    """Name the versions whose suite left processes running after its tests."""
    for pkg_name, pkg_result in workspace_result.package_results.items():
        for version in sorted(pkg_result.results, key=version_sort_key):
            if pkg_result.results[version].stray_processes:
                label = f"Python {version}" if single else f"{pkg_name} Python {version}"
                print_warning(
                    f"{label} left processes running after its tests finished, and testudos "
                    "stopped them. A test or fixture starts a process it does not stop."
                )


def _warn_about_online_tests(workspace_result: WorkspaceResult, single: bool) -> None:
    """Name the versions whose tests ran online, with uv's credentials."""
    labels = [
        f"Python {version}" if single else f"{pkg_name} Python {version}"
        for pkg_name, pkg_result in workspace_result.package_results.items()
        for version in sorted(pkg_result.results, key=version_sort_key)
        if pkg_result.results[version].ran_online
    ]
    if labels:
        print_warning(
            f"{', '.join(labels)}: the environment could not be rebuilt offline from uv's "
            "cache -- uv keeps no cache (UV_NO_CACHE), or a requirement cannot be resolved "
            "offline -- so the tests ran online, with uv's index credentials in their "
            "environment"
        )


def _interrupted_workspace(
    multi_runner: MultiPackageRunner,
    only: PackageSpec | None,
    collected: dict[str, dict[str, TestResult]],
) -> WorkspaceResult:
    """The workspace as an interrupt left it.

    Every version that was planned is accounted for: the ones that finished
    with their results, the rest as interrupted. A package that could not be
    planned keeps its error.
    """
    packages = [only] if only is not None else multi_runner.packages
    package_results: dict[str, PackageResult] = {}
    for pkg in packages:
        name = pkg.display_name
        error = multi_runner.get_package_error(name)
        if error is not None:
            package_results[name] = PackageResult(
                package=pkg, error=error, cause=multi_runner.get_package_cause(name)
            )
            continue
        finished = collected.get(name, {})
        package_results[name] = PackageResult(
            package=pkg,
            results={
                version: finished.get(version) or interrupted_result(version)
                for version in multi_runner.get_package_versions(name)
            },
        )
    return WorkspaceResult(package_results=package_results)


def _with_not_affected(payload: dict[str, object], request: WorkspaceRequest) -> dict[str, object]:
    """Add what --changed-since decided, when it was given: what it left out, and why
    each package it kept is affected."""
    if request.changed_since:
        payload["not_affected"] = [str(p) for p in request.not_affected]
        payload["affected_by"] = {str(p): why for p, why in request.affected_by.items()}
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

    A version that failed -- its tests, or the setup that installs it -- or a
    missed coverage threshold is the answer CI asked for: EXIT_FAILED. A setup
    failure counts because it is almost always the project's own doing: a
    stale lock under --locked, requirements that do not resolve, a build that
    no longer compiles. Retrying fixes none of those. A version the run's
    deadline kept from starting counts too (``TestResult.failed``): the run did
    not test every version in the time it had, and a retry overruns the same
    way. The exception is a setup that failed because uv has no
    download for the Python asked for (``uv_outdated``): the uv is what needs
    changing, not the project.

    Otherwise something kept a package from running at all -- a
    configuration that will not load, a matrix that could not be resolved --
    and those packages decide, a uv too old beside them or not: EXIT_USAGE
    when every cause is a usage error, since a newer uv leaves a broken
    configuration broken. Last comes a uv too old for a version's Python,
    alone: EXIT_ERROR, as a uv too old to run at all is.
    """
    results = [
        result
        for package in workspace_result.package_results.values()
        for result in package.results.values()
    ]
    if coverage_failed or any(r.failed and not r.uv_outdated for r in results):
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
        command_line = escape(
            redact_credentials(f"{config.test_command} {' '.join(config.test_args)}")
        )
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
    print_info(f"[bold]Testing {len(pkg_names)} packages:[/bold] {escape(', '.join(pkg_names))}")
    print_info(f"[bold]Mode:[/bold] versions={_version_mode_label(version_modes)}")
    if coverage:
        print_info("[bold]Coverage:[/bold] enabled")
    timeout_label = _timeout_label(multi_runner, options)
    if timeout_label:
        print_info(f"[bold]Timeout:[/bold] {timeout_label}")
    print_info(f"[bold]Max concurrent uv processes:[/bold] {multi_runner.max_concurrency(options)}")
    if request.verbose:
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
    never as markup: pytest's parametrize ids are bracketed, and Rich would
    read ``[param1]`` as a style tag.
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
            with github.verbatim():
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
            with github.verbatim():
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
        runner = multi_runner.get_package_runner(pkg.display_name)
        if runner is None:
            plans[pkg.display_name] = (None, "configuration did not load")
            continue
        try:
            plan = runner.plan(options)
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
        "generated_by": generated_by(),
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
    ui.console.print(f"[bold]Version parallelism:[/bold] {_version_mode_label(version_modes)}")
    if options.max_jobs:
        ui.console.print(f"[bold]Max parallel versions:[/bold] {options.max_jobs}")
    ui.console.print(
        f"[bold]Max concurrent uv processes:[/bold] {multi_runner.max_concurrency(options)}"
    )
    ui.console.print(f"[bold]Timeout:[/bold] {_timeout_label(multi_runner, options) or 'none'}")
    ui.console.print("")

    # Per-package details. The commands matter most here: per-package
    # configuration -- a differing test-command, test-dependencies or
    # resolution -- is exactly what a workspace dry-run is for, and it is
    # invisible in the settings above. The JSON rendering carries them too.
    for pkg in packages:
        plan, error = plans[pkg.display_name]
        ui.console.print(f"[bold cyan]{escape(pkg.display_name)}[/bold cyan]")
        ui.console.print(f"  Path: {escape(str(pkg.path))}")
        if plan is None:
            ui.console.print(Text(f"  Cannot be planned: {error}", style="red"))
        else:
            ui.console.print(f"  Versions: {', '.join(plan.versions)}")
            _display_inherited(multi_runner.get_package_config(pkg.display_name), indent="  ")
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
    observe: PackageStatusCallback | None = None,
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
    # redrawn: a live table shows nothing in a CI log until every package has
    # finished.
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
        if observe is not None:
            observe(package_name, version, status, result)

    return await run_with_progress(
        multi_runner.run_all_async(options=options, on_status_change=on_status_change),
        progress.render,
        plain,
    )


def _run_multi_package_with_display(
    multi_runner: MultiPackageRunner,
    options: RunOptions,
    observe: PackageStatusCallback | None = None,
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
    return asyncio.run(
        _run_multi_package_with_display_async(multi_runner, options, observe, show_versions)
    )


def _display_inherited(config: TestudosConfig, indent: str = "") -> None:
    """Say which settings came from the workspace root, and from where."""
    if config.inherited_from is None:
        return
    ui.console.print(
        f"{indent}[dim]Inherited from {escape(str(config.inherited_from))}:[/dim] "
        f"{escape(', '.join(config.inherited_keys))}",
        soft_wrap=True,
    )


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
    table.add_row("Test command", escape(redact_credentials(plan.test_command)))
    table.add_row(
        "Test args",
        escape(redact_credentials(" ".join(plan.test_args))) if plan.test_args else "(none)",
    )
    table.add_row("Working directory", escape(str(plan.working_dir)))
    if not plan.editable:
        table.add_row("Project", "installed as a built wheel (--no-editable)")
    if plan.resolution != "locked" or plan.no_sources:
        table.add_row(
            "Dependencies",
            f"resolved anew ({plan.resolution}"
            f"{', without [tool.uv.sources]' if plan.no_sources else ''}), outside uv.lock",
        )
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
    # which defaults to 80 whenever stdout is not a terminal, and a command
    # broken mid-token by `--dry-run > plan.txt` will not run, which is the
    # one thing --dry-run exists to show.
    #
    # Escaped, because a command is not markup: Rich would take the
    # `[extra]` of `--with 'pkg[extra]'` for a style tag.
    ui.console.print("\n[bold]Commands that would be executed:[/bold]")
    for cmd in plan.commands:
        ui.console.print(f"  [dim]$[/dim] {escape(cmd)}", soft_wrap=True)


async def _run_parallel_with_display_async(
    runner: TestRunner,
    options: RunOptions,
    observe: StatusCallback | None = None,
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
        if observe is not None:
            observe(version, status, result)

    return await run_with_progress(
        runner.run_async(options=options, on_status_change=on_status_change),
        progress.render,
        plain,
    )


def _run_parallel_with_display(
    runner: TestRunner,
    options: RunOptions,
    observe: StatusCallback | None = None,
) -> dict[str, TestResult]:
    """Run tests in parallel with a live progress display.

    This is a synchronous wrapper around the async implementation.

    Args:
        runner: The test runner instance
        options: Run options

    Returns:
        Dictionary of test results
    """
    return asyncio.run(_run_parallel_with_display_async(runner, options, observe))


def _run_sequential_with_display(
    runner: TestRunner,
    options: RunOptions,
    test_versions: list[str],
    quiet: bool,
    observe: StatusCallback | None = None,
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
    # The suite's output streams straight to the terminal between RUNNING and
    # its result, so that is the stretch read verbatim.
    verbatim: str | None = None

    def on_status_change(version: str, status: TestStatus, result: TestResult | None) -> None:
        nonlocal completed, verbatim
        if observe is not None:
            observe(version, status, result)
        if status == TestStatus.RUNNING:
            # On GitHub Actions the version's streamed output folds into one
            # line of the log; elsewhere this prints nothing.
            github.start_group(f"Python {version}")
            if not quiet:
                ui.console.print(f"[bold]Testing Python {version}...[/bold]")
            verbatim = github.start_verbatim()
        elif result is not None:
            if not result.skipped:
                github.end_verbatim(verbatim)
                verbatim = None
                github.end_group()
            completed += 1
            duration = f" ({result.duration:.1f}s)" if result.duration else ""
            if result.no_verdict:
                # A fail-fast skip is not a success, and not a failure either:
                # one failure must not be announced as several.
                marker = "[dim]- Skipped[/dim]"
            elif result.skipped:
                allowed = ", allowed" if result.allowed_failure else ""
                style = "yellow" if result.allowed_failure else "red"
                marker = f"[{style}]✗ Not started (deadline passed){allowed}[/{style}]"
            elif result.allowed_failure:
                marker = f"[yellow]✗ Failed, allowed{duration}[/yellow]"
            elif result.uv_outdated:
                marker = "[red]✗ Setup failed: uv too old for this Python[/red]"
            elif result.setup_failed:
                marker = "[red]✗ Setup failed[/red]"
            elif result.success:
                marker = f"[green]✓ Passed{duration}[/green]"
            else:
                marker = f"[red]✗ Failed{duration}[/red]"
            ui.console.print(f"{marker}  [dim]({completed}/{total} completed)[/dim]")

    return runner.run(options, on_status_change=on_status_change)
