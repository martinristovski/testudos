"""Coverage reporting for the CLI.

Everything the command line does *with* coverage lives here: resolving what
a package's coverage settings are, rendering a report after a run, and the
``testudos coverage`` subcommands. ``coverage.py`` stays the layer that
shells out to coverage.py itself and knows nothing about typer or Rich.

Both run paths report through :func:`report_coverage`, so a package is
treated the same whether it was tested on its own or as one of a workspace.
"""

import asyncio
import contextlib
import tempfile
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Annotated, NamedTuple

import typer
from rich.markup import escape
from rich.text import Text

from testudos import ui
from testudos.cli_common import EXIT_USAGE, fail
from testudos.config import ConfigValidationError, TestudosConfig
from testudos.coverage import (
    COVERAGE_DIR,
    COVERAGE_MISSING_MESSAGE,
    CoverageCommand,
    CoverageResult,
    CoverageSummary,
    clean_coverage_data,
    coverage_data_files,
    coverage_data_version,
    generate_coverage_report,
    get_combined_coverage_path,
    get_coverage_data_path,
    installed_paths_rcfile,
    list_coverage_data_files,
    missing_coverage_sources,
    reporting_python,
    run_config_fail_under,
    run_config_plugins,
    run_coverage_combine,
)
from testudos.executor import installed_pytest, uv_version_problem
from testudos.plan import (
    PYTEST_READINGS,
    CommandValidationError,
    PytestVersion,
    RunOptions,
    RunPlan,
    command_arguments,
    fail_under_depends_on_pytest,
    host_coverage_command,
    pytest_cov_fail_under,
)
from testudos.python_version import version_sort_key
from testudos.ui import (
    display_coverage_reports,
    display_coverage_summary,
    print_error,
    print_info,
    print_warning,
)

coverage_app = typer.Typer(
    name="coverage",
    help="Coverage data management commands",
)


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
        source: testudos' own coverage source, which replaces the project's
            choice of what to measure; None leaves that to the project's
            coverage config, then the layout, when the run's rcfile is
            written (``coverage._measuring()``)
        source_option: Where ``source`` was set, for a message about it
    """

    enabled: bool
    report_formats: list[str]
    fail_under: float | None
    source: list[str] | None
    source_option: str | None = None


# Where a package's coverage source was set, as messages name it.
SOURCE_FROM_CLI = "--coverage-source"
SOURCE_FROM_CONFIG = "coverage-source in [tool.testudos]"


def resolve_coverage_settings(
    config: TestudosConfig,
    coverage: bool | None,
    coverage_report: list[str] | None,
    coverage_fail_under: float | None,
    coverage_source: list[str] | None = None,
) -> CoverageSettings:
    """Merge coverage CLI options over a package's configuration.

    Args:
        config: The package's loaded configuration
        coverage: True for --coverage, False for --no-coverage, None when
            neither was passed and the configuration decides
        coverage_report: Report formats from --coverage-report
        coverage_fail_under: Threshold from --coverage-fail-under
        coverage_source: Sources from --coverage-source

    Returns:
        The settings that apply to this package
    """
    if coverage_source:
        source, option = list(coverage_source), SOURCE_FROM_CLI
    elif config.coverage_source:
        source, option = list(config.coverage_source), SOURCE_FROM_CONFIG
    else:
        source, option = None, None

    return CoverageSettings(
        enabled=config.coverage if coverage is None else coverage,
        report_formats=coverage_report if coverage_report else config.coverage_report,
        fail_under=(
            coverage_fail_under if coverage_fail_under is not None else config.coverage_fail_under
        ),
        source=source,
        source_option=option,
    )


def check_coverage_source(
    project_path: Path,
    settings: CoverageSettings,
    *,
    package_name: str | None = None,
) -> bool:
    """Report entries of testudos' own coverage source that do not exist.

    Coverage collects nothing at all from a source that is not there: the
    test run still exits 0, every report format then fails with "No data to
    report", and nothing in that names the source. So a mistyped
    ``--coverage-source`` stops the run rather than let the build's coverage
    verdict be reached on no data. What the project's own coverage config
    chooses is not checked: coverage warns about an entry it cannot find
    and measures the rest, as in the project's own runs. Nor is the layout
    testudos detects, which names only what exists.

    Every package of a workspace is checked, so a missing
    ``coverage-source`` is caught whether the package is tested on its own
    or alongside its neighbours.

    Args:
        project_path: The package directory the sources are relative to
        settings: The package's coverage settings
        package_name: Names the package in the message, for a workspace run
            where several packages are being checked at once

    Returns:
        True when every source exists, False when at least one does not
    """
    missing = missing_coverage_sources(project_path, settings.source)
    if not missing:
        return True

    where = f"{package_name}: " if package_name else ""
    print_error(
        f"{where}Coverage source not found: {', '.join(missing)} (set by "
        f"{settings.source_option or 'coverage-source'}). Nothing would be measured "
        "there: correct it, or remove it to measure what the project's coverage "
        "config or layout says"
    )
    return False


class Output:
    """Where reporting one package prints, a call per message, table or panel.

    A workspace's packages report concurrently but are printed one at a time,
    in workspace order. The package being printed is live: what it prints
    appears as it comes, so a slow combine still shows progress. The packages
    behind it hold theirs until their turn (:meth:`go_live`).
    """

    def __init__(self) -> None:
        self._held: list[Callable[[], None]] | None = []

    def append(self, print_one: Callable[[], None]) -> None:
        """Print one thing now if this package is live, or hold it until it is."""
        if self._held is None:
            print_one()
        else:
            self._held.append(print_one)

    def go_live(self) -> None:
        """Print what is held, and from now on print as it comes."""
        held, self._held = self._held or [], None
        for print_one in held:
            print_one()


def checked_threshold(
    fail_under: float | None,
    working_dir: Path,
    arguments: Sequence[str] = (),
    pytests: Sequence[PytestVersion | None] = (None,),
) -> float | None:
    """The threshold a package's coverage is held to.

    testudos' own when one was given. Else the project's: the
    ``--cov-fail-under`` in its pytest options or its command's ``arguments``
    (:func:`testudos.plan.command_arguments`), which is the one its own
    ``pytest --cov`` enforces and which ``--no-cov`` switches off (see
    :func:`testudos.plan.pytest_cov_fail_under`), else its coverage
    configuration's ``fail_under``, which coverage itself is run with
    switched off (see :func:`testudos.coverage.run_config_fail_under`).

    ``pytests`` is the pytest of each version measured, None for one that is
    not known. One report covers them all, so where they enforce different
    thresholds it is held to the highest.
    """
    if fail_under is not None:
        return fail_under
    # A release with no pytest-cov override still enforces coverage's own
    # threshold. Expand unknown releases before choosing the strictest gate.
    fallback = run_config_fail_under(working_dir)
    releases = {r for pytest in pytests for r in (PYTEST_READINGS if pytest is None else (pytest,))}
    thresholds = (pytest_cov_fail_under(working_dir, arguments, r) or fallback for r in releases)
    return max((t for t in thresholds if t is not None), default=None)


# Why a threshold is the highest a project's configuration could mean.
HIGHEST_THRESHOLD = (
    "pytest 9 reads configuration files pytest 8 does not, and in this project that changes "
    "--cov-fail-under, so coverage is held to the highest either would enforce."
)


async def _run_threshold(
    fail_under: float | None,
    plan: RunPlan,
    versions: Sequence[str],
    output: Output,
    online: Collection[str] = (),
    known: Mapping[str, PytestVersion] | None = None,
) -> float | None:
    """:func:`checked_threshold` for the pytest each version's tests ran on.

    Each environment is asked only where the answer changes the threshold:
    pytest 9 reads configuration pytest 8 does not
    (:func:`testudos.plan.fail_under_depends_on_pytest`).
    """
    working_dir, arguments = plan.working_dir, plan.arguments
    if fail_under is not None or not fail_under_depends_on_pytest(working_dir, arguments):
        return checked_threshold(fail_under, working_dir, arguments)
    known = known or {}
    pytests = {v: known.get(v) or await installed_pytest(plan, v, v in online) for v in versions}
    unknown = [version for version, pytest in pytests.items() if pytest is None]
    if unknown:
        output.append(
            partial(
                print_warning,
                f"Could not find out which pytest ran on {', '.join(unknown)}. "
                f"{HIGHEST_THRESHOLD} Set --coverage-fail-under to choose",
            )
        )
    return checked_threshold(None, working_dir, arguments, list(pytests.values()) or [None])


def _plugin_command(
    working_dir: Path,
    plan: RunPlan | None,
    versions: list[str],
    online: Collection[str] = (),
) -> CoverageCommand | None:
    """The coverage to combine and report with, when the project's config names plugins.

    coverage imports a project's ``[run] plugins`` for every command, and
    they are installed in its environments, not beside the host's coverage.
    So the commands run in the environment of the newest version that wrote
    data (see :func:`testudos.coverage.reporting_python`), which uv's cache
    holds. None otherwise: the host's own coverage, in no project.

    Args:
        working_dir: Project working directory
        plan: The plan the versions ran from; one is built from the
            project's configuration when None (a ``coverage`` subcommand)
        versions: The versions with coverage data
        online: The versions whose tests had to run online, whose
            environment uv's cache cannot build

    Raises:
        ConfigValidationError, CommandValidationError: The project's
            configuration, read to build a plan, is invalid
    """
    version = reporting_python(versions)
    if version is None or not run_config_plugins(working_dir):
        return None
    if plan is None:
        config = TestudosConfig.from_pyproject(working_dir / "pyproject.toml")
        plan = RunPlan.from_options(
            [version], working_dir, config, RunOptions(coverage=True, setup=False)
        )
    return host_coverage_command(plan, version, online=version in online)


async def _consolidate_fragments(
    working_dir: Path, versions: list[str], command: CoverageCommand | None
) -> dict[str, str]:
    """Fold parallel coverage into one file per version and return failures by version.

    The base can itself be an input. Keep all inputs until coverage confirms
    it read every one, even when it writes partial output and exits zero.
    """
    failures = {}
    for version in versions:
        base = get_coverage_data_path(working_dir, version)
        files = coverage_data_files(working_dir, version)
        if not files or files == [base]:
            continue
        with tempfile.TemporaryDirectory(dir=base.parent) as staging:
            target = Path(staging) / base.name
            result = await run_coverage_combine(
                working_dir, files, target=target, keep=True, command=command
            )
            if not result.success:
                failures[version] = (
                    f"Could not combine coverage fragments for {version}: {result.error}"
                )
                continue
            target.replace(base)
        for fragment in files:
            if fragment != base:
                fragment.unlink(missing_ok=True)
    return failures


async def handle_coverage_reporting_async(
    working_dir: Path,
    versions: list[str],
    report_formats: list[str],
    fail_under: float | None,
    quiet: bool = False,
    *,
    output: Output,
    plan: RunPlan | None = None,
    online: Collection[str] = (),
    pytests: Mapping[str, PytestVersion] | None = None,
    allowed_failures: Collection[str] = (),
) -> CoverageResult:
    """Handle coverage combining and reporting after tests complete.

    Reports on whatever data exists. A version that failed its tests still
    measured them, and a version fail-fast never reached measured nothing;
    either way the report says which versions it covers rather than
    presenting partial data as the whole picture.

    Everything it prints goes through ``output``, which holds it while another
    package is being printed, so that packages reporting at once do not
    interleave (see :func:`report_coverage`).

    Args:
        working_dir: Project working directory
        versions: Python versions that were tested
        report_formats: Report formats to generate
        fail_under: Minimum coverage percentage
        quiet: Suppress Rich console output (``--format json``, where stdout
            must stay pure JSON; the caller still gets the full result)
        output: Where what reporting prints goes, in order
        plan: The plan the versions ran from, for a project whose coverage
            config names plugins (see :func:`_plugin_command`)
        online: The versions whose tests had to run online
        pytests: Releases already identified to select --no-cov
        allowed_failures: Versions whose tests actually failed and were allowed to

    Returns:
        The CoverageResult of the final reporting step, ``success`` set to
        whether the coverage check passed
    """
    # A version whose run wrote parallel-mode fragments gets them folded
    # back into its own data file first, so
    # everything below sees one file per version whatever the project's
    # [tool.coverage.run] settings are.
    command = _plugin_command(
        working_dir, plan, [v for v in versions if coverage_data_files(working_dir, v)], online
    )
    failures = await _consolidate_fragments(working_dir, versions, command)
    # An original base left beside failed fragments is incomplete too.
    covered = [
        v for v in versions if v not in failures and get_coverage_data_path(working_dir, v).exists()
    ]
    # A version that passed still owes a complete measurement, even if
    # the plan would have allowed it to fail.
    for version, error in failures.items():
        if version in allowed_failures:
            output.append(partial(print_warning, f"Allowed failure: {error}"))
    fragment_error = "\n".join(
        error for version, error in failures.items() if version not in allowed_failures
    )
    existing_files = [get_coverage_data_path(working_dir, v) for v in covered]

    if not existing_files:
        return _failed(fragment_error or "No coverage data files found", output, quiet)

    if len(covered) < len(versions):
        missing = [v for v in versions if v not in covered]
        if not quiet:
            output.append(
                partial(
                    print_warning,
                    f"No coverage data for {', '.join(missing)}; "
                    f"the report covers {', '.join(covered)} only",
                )
            )

    # Combined when several versions measured -- a report on one of them
    # would read as the run's -- and always for an installed package
    # (--no-editable), whose data points into a site-packages that no longer
    # exists until combining maps it back.
    installed = installed_paths_rcfile(working_dir)
    if installed is not None or len(existing_files) > 1:
        if not quiet:
            output.append(partial(print_info, "[bold]Combining coverage data...[/bold]"))
        combine_result = await run_coverage_combine(
            working_dir, existing_files, rcfile=installed, command=command
        )
        if not combine_result.success:
            error = combine_result.error or "Failed to combine coverage"
            return _failed("\n".join(filter(None, (fragment_error, error))), output, quiet)
        data_file = combine_result.data_file
    else:
        data_file = existing_files[0]

    if data_file is None:
        return _failed("No coverage data file available", output, quiet)

    try:
        if plan is None:
            fail_under = checked_threshold(fail_under, working_dir)
        else:
            fail_under = await _run_threshold(fail_under, plan, covered, output, online, pytests)

        if not quiet:
            output.append(partial(print_info, "[bold]Generating coverage report...[/bold]"))
        report_result = await generate_coverage_report(
            working_dir,
            data_file,
            report_formats,
            fail_under,
            python=reporting_python(covered),
            command=command,
        )
    finally:
        # A partial report is diagnostic only. Never let a later standalone
        # report mistake its combined file for a complete run.
        if failures and data_file == get_combined_coverage_path(working_dir):
            data_file.unlink(missing_ok=True)
    if fragment_error:
        report_result.success = False
        report_result.error = "\n".join(filter(None, (fragment_error, report_result.error)))
    report_result.fail_under = fail_under
    output.append(partial(_warn_if_nothing_was_measured, report_result.summary))
    if not quiet:
        output.append(partial(_show_report, report_result))
    return report_result


def _failed(error: str, output: Output, quiet: bool) -> CoverageResult:
    """A reporting step that failed, its error printed through ``output``."""
    if not quiet:
        output.append(partial(print_error, error))
    return CoverageResult(success=False, error=error)


def _show_report(result: CoverageResult) -> None:
    """Print a coverage report: coverage's table, the totals, where the files went."""
    # coverage's own table, for term/term-missing -- the formats that write to
    # stdout rather than to a file, and so have nothing in report_paths. It is
    # the per-file breakdown (and, for term-missing, the line numbers) that the
    # format exists to produce; the summary panel below carries the totals
    # --coverage-fail-under is checked against.
    if result.terminal_report:
        print_info("")
        ui.console.print(Text(result.terminal_report.rstrip()), soft_wrap=True)

    if result.summary:
        print_info("")
        display_coverage_summary(result.summary)

    if result.report_paths:
        display_coverage_reports(result.report_paths)

    if not result.success:
        print_error(result.error or "Coverage check failed")


def _warn_if_nothing_was_measured(summary: CoverageSummary | None) -> None:
    """Say so when a run measured none of the code it was pointed at.

    A passing suite that covers nothing is almost never real: the tests ran
    somewhere coverage was not looking, pytest-xdist workers being the usual
    case. Said whether or not a threshold is set. Printed to stderr, so
    ``--format json`` gets it too.
    """
    if summary is None or summary.total_lines == 0 or summary.covered_lines > 0:
        return
    hint = (
        "check that what it measures -- --coverage-source, else the source your "
        "coverage config sets, else the detected layout -- is the code the tests import"
    )
    print_warning(
        f"Coverage measured none of the {summary.total_lines} lines in its source: {hint}."
    )


# How long past the run's deadline reporting may go on. The deadline stops the
# tests; reporting what ran is what the margin left before a CI job's own limit
# is for, so coverage is not given up the moment the tests are stopped.
REPORTING_GRACE = 120.0

# What a package's coverage result says when reporting ran out of that time.
COVERAGE_DEADLINE_MESSAGE = (
    f"Stopped {REPORTING_GRACE:g}s past the run's deadline, before coverage was reported"
)


class CoverageJob(NamedTuple):
    """A package to report on: its directory, the versions that ran, its settings."""

    path: Path
    versions: list[str]
    settings: CoverageSettings
    plan: RunPlan | None = None
    online: frozenset[str] = frozenset()
    pytests: Mapping[str, PytestVersion] | None = None
    allowed_failures: frozenset[str] = frozenset()


def report_coverage(
    packages: dict[str, CoverageJob],
    *,
    limit: int,
    quiet: bool,
    deadline_at: float | None,
    heading: Callable[[str], None],
    on_reported: Callable[[str, CoverageResult], None],
) -> None:
    """Report each package's coverage, all at once, and print each in turn.

    Combining and rendering are coverage's own work, a host process at a time
    per package, so the packages run it concurrently -- at most ``limit`` at
    once, the run's ceiling on processes -- rather than one after another on
    one core. They are printed in the order given, so the output reads as if
    they had run one by one: the package being printed prints as it goes, and
    each one behind it holds its output until every package before it has
    finished. A package that raises fails its own coverage, not the others'.

    ``deadline_at`` (``time.monotonic()``) is the run's deadline. Reporting
    may run :data:`REPORTING_GRACE` past it; a package not finished by then is
    stopped, its commands with it, and recorded as a failure, since a threshold
    that was never checked has not passed. The packages that finished keep
    their results, and the JUnit reports, step summary and JSON that follow
    are still written.

    An interrupt stops every package still reporting -- a cancelled coverage
    command takes its process group with it -- and the packages that had
    finished are printed and handed over before it propagates.

    Args:
        packages: Package display name -> what to report on, in display order
        limit: How many packages may report at once
        quiet: Suppress Rich console output
        deadline_at: The run's deadline, if it has one
        heading: Prints a package's heading, as its output is about to be printed
        on_reported: Called with each package's result once it is printed
    """
    asyncio.run(_report_all(packages, limit, quiet, deadline_at, heading, on_reported))


async def _report_all(
    packages: dict[str, CoverageJob],
    limit: int,
    quiet: bool,
    deadline_at: float | None,
    heading: Callable[[str], None],
    on_reported: Callable[[str, CoverageResult], None],
) -> None:
    limiter = asyncio.Semaphore(limit)
    cutoff = None if deadline_at is None else deadline_at + REPORTING_GRACE
    outputs = {name: Output() for name in packages}
    tasks = {
        name: asyncio.create_task(_report_package(job, outputs[name], limiter, quiet, cutoff))
        for name, job in packages.items()
    }

    def show(name: str) -> None:
        heading(name)
        outputs[name].go_live()

    in_order = iter(tasks.items())
    try:
        for name, task in in_order:
            show(name)
            on_reported(name, await task)
    except asyncio.CancelledError:
        # An interrupt. The packages after this one that had finished are
        # kept, as the deadline keeps them; the rest are stopped below.
        for name, task in in_order:
            if task.done() and not task.cancelled():
                show(name)
                on_reported(name, task.result())
        raise
    finally:
        # Cancelling a package stops the coverage command it is running, and
        # that command's process group (process._run_process_async()).
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


async def _report_package(
    job: CoverageJob,
    output: Output,
    limiter: asyncio.Semaphore,
    quiet: bool,
    cutoff: float | None,
) -> CoverageResult:
    """One package's report, within the run's ceiling and before ``cutoff``.

    An error is the package's failed result rather than an exception: one
    package's read-only directory, or a process that would not start, must
    not take the other packages' reports and the steps after them down with
    it. What the package printed before a failure or a cut-off stays, so it
    reads as it would have reporting alone.
    """

    async def reporting() -> CoverageResult:
        try:
            async with limiter:
                # Checked once a slot is free. Every package's cut-off is the
                # same moment, so the package ahead, stopped by its own, can
                # free the slot before this one's timer has fired.
                if cutoff is not None and time.monotonic() >= cutoff:
                    return _failed(COVERAGE_DEADLINE_MESSAGE, output, quiet)
                return await handle_coverage_reporting_async(
                    job.path,
                    job.versions,
                    job.settings.report_formats,
                    job.settings.fail_under,
                    quiet=quiet,
                    output=output,
                    plan=job.plan,
                    online=job.online,
                    pytests=job.pytests,
                    allowed_failures=job.allowed_failures,
                )
        except Exception as e:
            return _failed(
                f"Failed to report coverage: {str(e) or type(e).__name__}", output, quiet
            )

    if cutoff is None:
        return await reporting()
    remaining = cutoff - time.monotonic()
    if remaining > 0:
        # reporting() returns its own errors, a TimeoutError among them, so a
        # TimeoutError here is the cut-off's.
        with contextlib.suppress(TimeoutError):
            return await asyncio.wait_for(reporting(), remaining)
    return _failed(COVERAGE_DEADLINE_MESSAGE, output, quiet)


def _subcommand_plugin_command(path: Path, versions: list[str]) -> CoverageCommand | None:
    """:func:`_plugin_command` for a ``coverage`` subcommand, which has no plan of a run."""
    try:
        return _plugin_command(path, None, versions)
    except (ConfigValidationError, CommandValidationError) as e:
        print_error(str(e))
        raise typer.Exit(EXIT_USAGE) from None


def _explain_plugin_environment(path: Path, command: CoverageCommand | None) -> None:
    """Say where a ``coverage`` subcommand's environment comes from, after it failed in one.

    The command ran in an environment built from ``[tool.testudos]`` alone
    (:func:`_plugin_command`): what a run was given on its command line --
    ``--group``, ``--extra``, ``--with`` -- is not known here, so a plugin
    installed that way is missing, and coverage's own error does not say why.
    """
    if command is not None:
        print_error(
            f"The project's coverage plugins ({', '.join(run_config_plugins(path))}) are "
            "imported from an environment built from [tool.testudos]. If the run installed "
            "them with --group, --extra or --with, name those in test-groups, test-extras "
            "or test-dependencies"
        )


def _require_uv() -> None:
    """Stop unless uv, which runs coverage, will take the commands testudos gives it.

    The same check ``testudos run`` makes: an older uv rejects the flags that
    install coverage, which would read as coverage failing rather than as
    the upgrade it needs.

    Raises:
        typer.Exit: ``EXIT_ERROR`` when uv is missing or too old
    """
    problem = uv_version_problem(missing=COVERAGE_MISSING_MESSAGE)
    if problem is not None:
        message, fatal = problem
        if fatal:
            fail(message)
        print_warning(message)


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
    _require_uv()

    data_files = list_coverage_data_files(path)
    if not data_files:
        print_error("No coverage data files found. Run tests with --coverage first.")
        raise typer.Exit(1) from None

    print_info(f"[bold]Found {len(data_files)} coverage data file(s)[/bold]")
    for f in data_files:
        print_info(f"  {escape(f.name)}")

    command = _subcommand_plugin_command(path, [coverage_data_version(f) for f in data_files])

    async def do_combine() -> CoverageResult:
        return await run_coverage_combine(
            path, data_files, rcfile=installed_paths_rcfile(path), command=command
        )

    result = asyncio.run(do_combine())

    if result.success:
        print_info(f"\n[green]Combined coverage data:[/green] {escape(str(result.data_file))}")
    else:
        print_error(result.error or "Failed to combine coverage data")
        _explain_plugin_environment(path, command)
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
            help="Fail if coverage percentage is below this threshold (default: the "
            "package's coverage-fail-under)",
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
    _require_uv()

    # The package's own threshold when none is given, as `run` applies it:
    # a CI job combining coverage across jobs reports this way, after every
    # version has run in a job of its own.
    guessed = False
    if fail_under is None:
        try:
            config = TestudosConfig.from_pyproject(path / "pyproject.toml")
            arguments = command_arguments(config.test_command, config.test_args)
        except (ConfigValidationError, CommandValidationError) as e:
            print_error(str(e))
            raise typer.Exit(EXIT_USAGE) from None
        fail_under = checked_threshold(config.coverage_fail_under, path, arguments)
        # The run's environments are gone, and one built from the
        # configuration could hold another pytest than its --with did.
        guessed = config.coverage_fail_under is None and fail_under_depends_on_pytest(
            path, arguments
        )

    combined_path = get_combined_coverage_path(path)
    if combined_path.exists():
        data_file = combined_path
        print_info(f"[bold]Using combined coverage data:[/bold] {escape(str(data_file))}")
        # combine keeps the per-version files, which say what was measured.
        measured = [coverage_data_version(f) for f in list_coverage_data_files(path)]
    else:
        data_files = list_coverage_data_files(path)
        if not data_files:
            print_error("No coverage data found. Run tests with --coverage first.")
            raise typer.Exit(1) from None
        # Genuinely the most recent, not the last name: sorted() on the names
        # puts ".coverage.3.9" last of {3.9, 3.10, 3.13}.
        # Versions of one run finish close enough together that their mtimes
        # can be identical, so the newest Python version breaks the tie
        # rather than leaving it to iteration order.
        data_file = max(
            data_files,
            key=lambda f: (f.stat().st_mtime, version_sort_key(coverage_data_version(f))),
        )
        print_info(f"[bold]Using coverage data:[/bold] {escape(str(data_file))}")
        measured = [coverage_data_version(data_file)]
        if len(data_files) > 1:
            # Reporting on one version out of several, without saying so,
            # looks like a report on the whole run.
            others = ", ".join(coverage_data_version(f) for f in data_files if f != data_file)
            print_warning(
                f"Reporting on Python {coverage_data_version(data_file)} only; "
                f"data for {others} is also present. "
                "Run `testudos coverage combine` first to cover all of them."
            )

    command = _subcommand_plugin_command(path, measured)

    async def do_report() -> CoverageResult:
        # Rendering parses the source: on the newest Python that measured it,
        # as a run's reports are, since testudos' own may be older.
        return await generate_coverage_report(
            path, data_file, format, fail_under, python=reporting_python(measured), command=command
        )

    result = asyncio.run(do_report())
    _show_report(result)
    if not result.success:
        _explain_plugin_environment(path, command)
        if guessed:
            print_warning(
                "This command cannot tell which pytest the tests ran on. "
                f"{HIGHEST_THRESHOLD} Pass --fail-under to choose"
            )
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
    coverage_dir = path / COVERAGE_DIR
    if not coverage_dir.exists():
        print_info("No coverage data to clean")
        return

    clean_coverage_data(path)
    print_info(f"[green]Cleaned coverage data from:[/green] {escape(str(coverage_dir))}")
