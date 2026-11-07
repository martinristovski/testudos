"""Coverage reporting for the CLI.

Everything the command line does *with* coverage lives here: resolving what
a package's coverage settings are, rendering a report after a run, and the
``testudos coverage`` subcommands. ``coverage.py`` stays the layer that
shells out to coverage.py itself and knows nothing about typer or Rich.

Both run paths report through :func:`handle_coverage_reporting`, so a package
is treated the same whether it was tested on its own or as one of a
workspace.
"""

import asyncio
import time
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape
from rich.text import Text

from testudos import ui
from testudos.cli_common import EXIT_USAGE
from testudos.config import ConfigValidationError, TestudosConfig
from testudos.coverage import (
    COVERAGE_MISSING_MESSAGE,
    CoverageResult,
    CoverageSummary,
    check_coverage_available,
    clean_coverage_data,
    coverage_data_files,
    coverage_data_version,
    detect_coverage_source,
    generate_coverage_report,
    get_combined_coverage_path,
    get_coverage_data_path,
    installed_paths_rcfile,
    list_coverage_data_files,
    missing_coverage_sources,
    run_coverage_combine,
)
from testudos.plan import CommandValidationError, config_uv_options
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
        combine: Whether per-version data is combined before reporting
        source: Source directories for coverage measurement
    """

    enabled: bool
    report_formats: list[str]
    fail_under: float | None
    combine: bool
    source: list[str] | None


def resolve_coverage_settings(
    config: TestudosConfig,
    coverage: bool | None,
    coverage_report: list[str] | None,
    coverage_fail_under: float | None,
    coverage_source: list[str] | None = None,
    project_path: Path | None = None,
) -> CoverageSettings:
    """Merge coverage CLI options over a package's configuration.

    The source directories are resolved here, defaults included, so the value
    that is warned about is the value that will be measured: a default filled
    in later, downstream of the filesystem check, could name a ``src``
    directory a flat-layout project does not have.

    Args:
        config: The package's loaded configuration
        coverage: True for --coverage, False for --no-coverage, None when
            neither was passed and the configuration decides
        coverage_report: Report formats from --coverage-report
        coverage_fail_under: Threshold from --coverage-fail-under
        coverage_source: Source directories from --coverage-source
        project_path: The package directory, used to detect the layout when
            no source is configured. Without it the source stays None and the
            executor's own fallback applies.

    Returns:
        The settings that apply to this package
    """
    source = coverage_source if coverage_source else (config.coverage_source or None)
    if source is None and project_path is not None:
        source = detect_coverage_source(project_path)

    return CoverageSettings(
        enabled=config.coverage if coverage is None else coverage,
        report_formats=coverage_report if coverage_report else config.coverage_report,
        fail_under=(
            coverage_fail_under if coverage_fail_under is not None else config.coverage_fail_under
        ),
        combine=config.coverage_combine,
        source=source,
    )


def check_coverage_source(
    project_path: Path,
    source: list[str] | None,
    *,
    package_name: str | None = None,
) -> bool:
    """Report coverage source directories that do not exist.

    Coverage collects nothing at all from a source that is not there: the
    test run still exits 0, every report format then fails with "No data to
    report", and nothing in that names the source. So it stops the run
    rather than let the build's coverage verdict be reached on no data.

    Every package of a workspace is checked, so a missing
    ``coverage-source`` is caught whether the package is tested on its own
    or alongside its neighbours.

    Args:
        project_path: The package directory the sources are relative to
        source: The resolved source directories, or None
        package_name: Names the package in the message, for a workspace run
            where several packages are being checked at once

    Returns:
        True when every source exists, False when at least one does not
    """
    missing = missing_coverage_sources(project_path, source)
    if not missing:
        return True

    where = f"{package_name}: " if package_name else ""
    print_error(
        f"{where}Coverage source not found: {', '.join(missing)}. "
        "Nothing would be measured, so the coverage report would be empty "
        "(set coverage-source in [tool.testudos] or pass --coverage-source)"
    )
    return False


async def _consolidate_fragments(
    working_dir: Path, versions: list[str], *, quiet: bool, uv_options: Sequence[str] = ()
) -> None:
    """Fold each version's parallel-mode fragments into its own data file.

    A project with ``[tool.coverage.run] parallel = true`` turns
    ``--data-file=X`` into a base name: coverage writes
    ``X.<machine>.<pid>.<random>`` and never X. Combining those into X here
    means the rest of reporting -- and ``testudos coverage combine`` -- sees
    the file it asked for, and the fragments do not accumulate.

    Args:
        working_dir: Project working directory
        versions: The versions to look for fragments of
        quiet: Suppress Rich console output
        uv_options: The run's index and ``exclude-newer`` options
    """
    for version in versions:
        base = get_coverage_data_path(working_dir, version)
        files = coverage_data_files(working_dir, version)
        if not files or files == [base]:
            continue
        result = await run_coverage_combine(
            working_dir, files, target=base, keep=False, uv_options=uv_options
        )
        if not result.success and not quiet:
            print_warning(f"Could not combine coverage fragments for {version}: {result.error}")


async def handle_coverage_reporting_async(
    working_dir: Path,
    versions: list[str],
    report_formats: list[str],
    fail_under: float | None,
    combine: bool,
    quiet: bool = False,
    uv_options: Sequence[str] = (),
) -> CoverageResult:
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
        quiet: Suppress Rich console output (``--format json``, where stdout
            must stay pure JSON; the caller still gets the full result)
        uv_options: The run's index and ``exclude-newer`` options, for the
            coverage uv runs on the host

    Returns:
        The CoverageResult of the final reporting step, ``success`` set to
        whether the coverage check passed
    """
    # Get coverage data files. A version whose run wrote parallel-mode
    # fragments gets them folded back into its own data file first, so
    # everything below sees one file per version whatever the project's
    # [tool.coverage.run] settings are.
    await _consolidate_fragments(working_dir, versions, quiet=quiet, uv_options=uv_options)
    covered = [v for v in versions if get_coverage_data_path(working_dir, v).exists()]
    existing_files = [get_coverage_data_path(working_dir, v) for v in covered]

    if not existing_files:
        if not quiet:
            print_error("No coverage data files found")
        return CoverageResult(success=False, error="No coverage data files found")

    if len(covered) < len(versions):
        missing = [v for v in versions if v not in covered]
        if not quiet:
            print_warning(
                f"No coverage data for {', '.join(missing)}; "
                f"the report covers {', '.join(covered)} only"
            )

    # Combine coverage if multiple versions or if explicitly requested -- and
    # always for an installed package (--no-editable), whose data points into
    # a site-packages that no longer exists until combining maps it back.
    installed = installed_paths_rcfile(working_dir)
    if installed is not None or (combine and len(existing_files) > 1):
        if not quiet:
            print_info("[bold]Combining coverage data...[/bold]")
        combine_result = await run_coverage_combine(
            working_dir, existing_files, rcfile=installed, uv_options=uv_options
        )
        if not combine_result.success:
            if not quiet:
                print_error(f"Failed to combine coverage: {combine_result.error}")
            return CoverageResult(
                success=False,
                error=f"Failed to combine coverage: {combine_result.error}",
            )
        data_file = combine_result.data_file
    else:
        # Use the first (or only) coverage file
        data_file = existing_files[0]
        if len(covered) > 1 and not quiet:
            # Reporting on one version out of several, without saying so,
            # reads as a report -- and a fail-under verdict -- on the whole
            # run. `testudos coverage report` says so too.
            print_warning(
                f"coverage-combine is off: reporting on Python {covered[0]} only; "
                f"data for {', '.join(covered[1:])} is also present"
            )

    if data_file is None:
        if not quiet:
            print_error("No coverage data file available")
        return CoverageResult(success=False, error="No coverage data file available")

    # Generate reports
    if not quiet:
        print_info("[bold]Generating coverage report...[/bold]")
    report_result = await generate_coverage_report(
        working_dir, data_file, report_formats, fail_under, uv_options=uv_options
    )
    _warn_if_nothing_was_measured(report_result.summary)

    if not quiet:
        # coverage's own table, for the formats that write to stdout. This is
        # the per-file breakdown (and, for term-missing, the line numbers)
        # that the format exists to produce; testudos' summary panel below
        # carries the totals it checks --coverage-fail-under against.
        if report_result.terminal_report:
            print_info("")
            ui.console.print(Text(report_result.terminal_report.rstrip()))

        if report_result.summary:
            print_info("")
            display_coverage_summary(report_result.summary)

        if report_result.report_paths:
            display_coverage_reports(report_result.report_paths)

        if not report_result.success:
            print_error(report_result.error or "Coverage check failed")

    return report_result


def _warn_if_nothing_was_measured(summary: CoverageSummary | None) -> None:
    """Say so when a run measured none of the code it was pointed at.

    A passing suite that covers nothing is almost never real: the tests ran
    somewhere coverage was not looking, pytest-xdist workers being the usual
    case. Said whether or not a threshold is set. Printed to stderr, so
    ``--format json`` gets it too.
    """
    if summary is None or summary.total_lines == 0 or summary.covered_lines > 0:
        return
    hint = "check that --coverage-source names the code the tests import"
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


def handle_coverage_reporting(
    working_dir: Path,
    versions: list[str],
    report_formats: list[str],
    fail_under: float | None,
    combine: bool,
    quiet: bool = False,
    uv_options: Sequence[str] = (),
    deadline_at: float | None = None,
) -> CoverageResult:
    """Synchronous wrapper for coverage reporting.

    ``deadline_at`` (``time.monotonic()``) is the run's deadline. Reporting
    may run :data:`REPORTING_GRACE` past it and is cut off there, its commands
    stopped, as a failure: a threshold that was never checked has not passed.
    The JUnit reports, step summary and JSON that follow are still written.

    Args:
        working_dir: Project working directory
        versions: Python versions that were tested
        report_formats: Report formats to generate
        fail_under: Minimum coverage percentage
        combine: Whether to combine coverage data
        quiet: Suppress Rich console output
        uv_options: The run's index and ``exclude-newer`` options
        deadline_at: The run's deadline, if it has one

    Returns:
        The CoverageResult of the final reporting step, ``success`` set to
        whether the coverage check passed
    """
    reporting = handle_coverage_reporting_async(
        working_dir, versions, report_formats, fail_under, combine, quiet, uv_options
    )
    if deadline_at is None:
        return asyncio.run(reporting)
    cutoff = deadline_at + REPORTING_GRACE
    remaining = cutoff - time.monotonic()
    if remaining <= 0:
        reporting.close()
        return _past_deadline(quiet)
    try:
        return asyncio.run(asyncio.wait_for(reporting, timeout=remaining))
    except TimeoutError:
        # Only the cut-off is the deadline's; a timeout from inside is not.
        if time.monotonic() < cutoff:
            raise
        return _past_deadline(quiet)


def _past_deadline(quiet: bool) -> CoverageResult:
    if not quiet:
        print_error(COVERAGE_DEADLINE_MESSAGE)
    return CoverageResult(success=False, error=COVERAGE_DEADLINE_MESSAGE)


def package_uv_options(path: Path) -> list[str]:
    """The index and ``exclude-newer`` options a package configures.

    The ``coverage`` subcommands have no run to take them from. A
    configuration that will not load gives none: the subcommand then reports
    what it can, and ``run`` is where a broken configuration is an error.
    """
    try:
        return config_uv_options(TestudosConfig.from_pyproject(path / "pyproject.toml"))
    except (ConfigValidationError, CommandValidationError, OSError, tomllib.TOMLDecodeError):
        return []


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
        print_error(COVERAGE_MISSING_MESSAGE)
        raise typer.Exit(1) from None

    data_files = list_coverage_data_files(path)
    if not data_files:
        print_error("No coverage data files found. Run tests with --coverage first.")
        raise typer.Exit(1) from None

    print_info(f"[bold]Found {len(data_files)} coverage data file(s)[/bold]")
    for f in data_files:
        print_info(f"  {escape(f.name)}")

    async def do_combine() -> CoverageResult:
        return await run_coverage_combine(
            path,
            data_files,
            rcfile=installed_paths_rcfile(path),
            uv_options=package_uv_options(path),
        )

    result = asyncio.run(do_combine())

    if result.success:
        print_info(f"\n[green]Combined coverage data:[/green] {escape(str(result.data_file))}")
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
    if not check_coverage_available():
        print_error(COVERAGE_MISSING_MESSAGE)
        raise typer.Exit(1) from None

    # The package's own threshold when none is given, as `run` applies it:
    # a CI job combining coverage across jobs reports this way, after every
    # version has run in a job of its own.
    if fail_under is None:
        try:
            fail_under = TestudosConfig.from_pyproject(path / "pyproject.toml").coverage_fail_under
        except ConfigValidationError as e:
            print_error(str(e))
            raise typer.Exit(EXIT_USAGE) from None

    # Try to find coverage data
    combined_path = get_combined_coverage_path(path)
    if combined_path.exists():
        data_file = combined_path
        print_info(f"[bold]Using combined coverage data:[/bold] {escape(str(data_file))}")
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
        if len(data_files) > 1:
            # Reporting on one version out of several, without saying so,
            # looks like a report on the whole run.
            others = ", ".join(coverage_data_version(f) for f in data_files if f != data_file)
            print_warning(
                f"Reporting on Python {coverage_data_version(data_file)} only; "
                f"data for {others} is also present. "
                "Run `testudos coverage combine` first to cover all of them."
            )

    async def do_report() -> CoverageResult:
        return await generate_coverage_report(
            path, data_file, format, fail_under, uv_options=package_uv_options(path)
        )

    result = asyncio.run(do_report())

    # coverage's own table, for term/term-missing -- the formats that write
    # to stdout rather than to a file, and so have nothing in report_paths.
    if result.terminal_report:
        print_info("")
        ui.console.print(Text(result.terminal_report.rstrip()))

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
    print_info(f"[green]Cleaned coverage data from:[/green] {escape(str(coverage_dir))}")
