"""CLI entry point for testudos.

This module provides the command-line interface for testudos,
built using typer with rich output formatting.
"""

import asyncio
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from testudos import ui
from testudos.cli_common import fail, warn_about_config, write_json_or_exit
from testudos.config import COVERAGE_REPORT_FORMATS
from testudos.coverage import (
    COVERAGE_MISSING_MESSAGE,
    CoverageResult,
    check_coverage_available,
)
from testudos.coverage_cli import (
    check_coverage_source,
    coverage_app,
    handle_coverage_reporting,
    resolve_coverage_settings,
)
from testudos.executor import (
    UV_MISSING_MESSAGE,
    CommandValidationError,
    TestResult,
    TestStatus,
    check_uv_available,
    executed_versions,
    format_seconds,
)
from testudos.multi_cli import WorkspaceRequest, run_workspace
from testudos.output import (
    build_dry_run_json,
    build_run_result_json,
    build_versions_json,
)
from testudos.runner import RunOptions, RunPlan, TestRunner
from testudos.tools import HAVE_PROCESS_GROUPS, interrupt_on_termination_signals
from testudos.ui import (
    ParallelProgressDisplay,
    PlainProgress,
    configure_console,
    display_results,
    display_versions_table,
    print_error,
    print_info,
    print_warning,
    run_with_progress,
)
from testudos.versions import (
    VersionResolutionError,
    compatibility_check,
    get_supported_versions_with_source,
)
from testudos.workspace import WorkspaceConfig

# Create the typer app
app = typer.Typer(
    name="testudos",
    help="Testudos - Multi-Python version test harness",
    add_completion=True,
)
app.add_typer(coverage_app, name="coverage")


# Values of TESTUDOS_OFFLINE that mean "no". Treating everything outside a
# short deny-list as "yes" meant TESTUDOS_OFFLINE=no turned offline mode ON --
# silently, and in the direction opposite to what the user asked for.
_FALSEY_ENV_VALUES = frozenset({"", "0", "false", "no", "off", "n", "f"})


def _debug_from_env() -> bool:
    """Whether TESTUDOS_TRACEBACK asks for debug output.

    Read like TESTUDOS_OFFLINE, minus the third answer: nothing defers to
    here, so unset and "no" are the same.
    """
    value = os.environ.get("TESTUDOS_TRACEBACK", "")
    return value.strip().lower() not in _FALSEY_ENV_VALUES


def _flag_from_env(name: str) -> bool | None:
    """What a tri-state boolean environment variable says, if anything.

    Unset is None -- the variable said nothing, so the configuration decides.
    Anything in the falsey set is False, including the bare ``NAME=`` CI
    systems produce for a set-but-empty variable; anything else is True.
    """
    value = os.environ.get(name)
    if value is None:
        return None
    return value.strip().lower() not in _FALSEY_ENV_VALUES


def _offline_from_env() -> bool | None:
    """What TESTUDOS_OFFLINE says about offline mode, if anything.

    Three answers, not two. Unset is None -- the variable said nothing, so
    the project's own ``offline`` setting decides. Anything that plainly
    means "no" is False, whitespace and case aside, including the bare
    ``TESTUDOS_OFFLINE=`` that CI systems produce for a set-but-empty
    variable; that is a refusal and overrides a configured ``true``, the same
    way ``--no-offline`` does. Anything else -- ``1``, ``true``, ``yes`` --
    is True.
    """
    return _flag_from_env("TESTUDOS_OFFLINE")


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
            if not quiet:
                ui.console.print(f"[bold]Testing Python {version}...[/bold]")
        elif result is not None:
            completed += 1
            duration = f" ({result.duration:.1f}s)" if result.duration else ""
            if result.skipped:
                # A fail-fast skip is not a success, so it fell through to
                # "Failed" -- one failure was announced as several.
                marker = "[dim]- Skipped[/dim]"
            elif result.success:
                marker = f"[green]✓ Passed{duration}[/green]"
            else:
                marker = f"[red]✗ Failed{duration}[/red]"
            ui.console.print(f"{marker}  [dim]({completed}/{total} completed)[/dim]")

    return runner.run(options, on_status_change=on_status_change)


def _unique_paths(paths: list[Path]) -> list[Path]:
    """The packages named, each once, in the order first named.

    Compared resolved, so `.` and the absolute path of the current
    directory are the same package.
    """
    return list(dict.fromkeys(p.resolve() for p in paths))


def _workspace_request(
    paths: list[Path],
    options: RunOptions,
    *,
    python: list[str] | None,
    include_prerelease: bool | None,
    offline: bool | None,
    strict_versions: bool | None,
    parallel_packages: bool,
    package_jobs: int | None,
    coverage_report: list[str] | None,
    coverage_fail_under: float | None,
    verbose: bool,
    quiet: bool,
    format: str,
    output: Path | None,
) -> WorkspaceRequest:
    """Wrap already-built run options in the workspace-scoped ones.

    ``RunOptions`` exists so that a new option is added in one place. This
    function used to take 28 parameters and re-pack the very fields that
    object already groups, with ``run()`` forwarding every one of them by
    hand at two call sites and building a third ``RunOptions`` inline for
    single-package mode. Adding ``--index-strategy`` touched six places in
    this file alone, and the two paths had already drifted apart:
    ``capture_output`` was set in the inline construction only.

    What is left here is what is genuinely workspace-scoped -- the packages,
    how they are scheduled against each other, and how the run reports
    itself. Everything about a single package's run travels in ``options``.

    Args:
        paths: The packages to test
        options: What the user asked for, built once by ``run()``
        python: Explicit versions from ``--python``
        include_prerelease: Whether to include pre-release cycles
        offline: Whether to skip the endoflife.date call
        strict_versions: Whether a fallback matrix fails the run
        parallel_packages: Whether packages run concurrently
        package_jobs: Ceiling on concurrent packages
        coverage_report: Report formats from ``--coverage-report``
        coverage_fail_under: Threshold from ``--coverage-fail-under``
        verbose: Whether to show verbose output
        quiet: Whether to suppress captured output
        format: ``text`` or ``json``
        output: Where a JSON document is written, if not stdout

    Returns:
        The request ``run_workspace()`` takes
    """
    return WorkspaceRequest(
        paths=paths,
        options=options,
        explicit_versions=python,
        include_prerelease=include_prerelease,
        offline=offline,
        strict_versions=strict_versions,
        parallel_packages=parallel_packages,
        package_jobs=package_jobs,
        coverage_report=coverage_report,
        coverage_fail_under=coverage_fail_under,
        verbose=verbose,
        quiet=quiet,
        format=format,
        output=output,
    )


@app.command()
def run(
    path: Annotated[
        Path | None,
        typer.Argument(
            help="Path to the Python package to test",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            show_default=".",
        ),
    ] = None,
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
        bool | None,
        typer.Option(
            "--include-prerelease/--no-include-prerelease",
            help="Include pre-release Python versions (alpha/beta/rc) during auto-detection "
            "(default: from [tool.testudos])",
        ),
    ] = None,
    offline: Annotated[
        bool | None,
        typer.Option(
            "--offline/--no-offline",
            help="Skip the endoflife.date API call; use cached/bundled Python versions only "
            "(also set by TESTUDOS_OFFLINE; default: from [tool.testudos])",
        ),
    ] = None,
    strict_versions: Annotated[
        bool | None,
        typer.Option(
            "--strict-versions/--no-strict-versions",
            help="Fail instead of testing the bundled fallback list when no version data "
            "is available (also set by TESTUDOS_STRICT_VERSIONS; default: from "
            "[tool.testudos])",
            show_default=False,
        ),
    ] = None,
    python_preference: Annotated[
        str | None,
        typer.Option(
            "--python-preference",
            help="Which interpreters uv may use: only-managed, managed, system, only-system "
            "(only-managed tests the same patch release on every machine)",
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
        bool | None,
        typer.Option(
            "--parallel/--no-parallel",
            "-P",
            help="Run tests in parallel across Python versions "
            "(--no-parallel overrides a configured parallel = true)",
            show_default=False,
        ),
    ] = None,
    jobs: Annotated[
        int | None,
        typer.Option(
            "--jobs",
            "-j",
            help="Maximum number of parallel jobs; requires --parallel "
            "(default: number of versions)",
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
        bool | None,
        typer.Option(
            "--coverage/--no-coverage",
            "-c",
            help="Collect test coverage data "
            "(--no-coverage overrides a configured coverage = true)",
            show_default=False,
        ),
    ] = None,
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
    group: Annotated[
        list[str] | None,
        typer.Option(
            "--group",
            help="Dependency group ([dependency-groups]) to install in each isolated "
            "environment, from uv.lock when there is one (repeatable)",
        ),
    ] = None,
    extra: Annotated[
        list[str] | None,
        typer.Option(
            "--extra",
            help="Optional-dependency extra to install in each isolated environment (repeatable)",
        ),
    ] = None,
    locked: Annotated[
        bool | None,
        typer.Option(
            "--locked/--no-locked",
            help="Fail when uv.lock is out of date instead of re-resolving "
            "(default: from [tool.testudos])",
            show_default=False,
        ),
    ] = None,
    frozen: Annotated[
        bool | None,
        typer.Option(
            "--frozen/--no-frozen",
            help="Use uv.lock as it is, without checking it against pyproject.toml "
            "(default: from [tool.testudos])",
            show_default=False,
        ),
    ] = None,
    exclude_newer: Annotated[
        str | None,
        typer.Option(
            "--exclude-newer",
            help="Ignore packages released after this date (e.g. 2026-10-01), so "
            "unpinned dependencies resolve the same way every run",
        ),
    ] = None,
    coverage_source: Annotated[
        list[str] | None,
        typer.Option(
            "--coverage-source",
            help="Source directories for coverage measurement (can be repeated; "
            "default: detected from the project layout)",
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
        bool | None,
        typer.Option(
            # --index is already taken (it names an extra index URL), so the
            # off switch for a configured no-index = true is --use-index.
            "--no-index/--use-index",
            help="Ignore registry indexes, use only --find-links "
            "(--use-index overrides a configured no-index = true)",
            show_default=False,
        ),
    ] = None,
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

    Multi-package examples (the current directory is tested only when named):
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
    # The positional path is optional so that "was it given?" can be
    # distinguished from "it defaulted to the current directory". With a
    # Path(".") default, `--package a --package b` seeded the package list
    # with the cwd and tested three packages -- or failed on a directory the
    # user never named, if the cwd was not a package at all.
    path_given = path is not None
    path = path if path is not None else Path.cwd()

    if format not in ("text", "json"):
        print_error(f"Invalid --format '{format}'. Must be 'text' or 'json'.")
        raise typer.Exit(1) from None
    json_mode = format == "json"
    # Whether stdout is reserved for the JSON document. With --output it goes
    # to a file instead, and the terminal -- the CI log -- gets the same
    # human-readable run it would get without --format json. Treating the
    # two as one left `--format json --output results.json` printing nothing
    # at all, so a job could keep a JSON artifact or a readable log, not both.
    stdout_json = json_mode and output is None

    if output is not None and not json_mode:
        fail("--output is only supported with --format json")

    # testudos is supported on Linux and macOS. Elsewhere the tree under `uv`
    # cannot be signalled as a group, so a timeout or an interrupt stops `uv`
    # and can leave the interpreter it started still running the suite.
    if not HAVE_PROCESS_GROUPS and not dry_run:
        print_warning(
            "testudos supports Linux and macOS. On this platform a timeout or an "
            "interrupt stops uv but can leave the test process it started running."
        )

    # Checked before anything runs. The config schema rejects an unknown
    # format at load time, but the flag was only read once reporting began --
    # after the whole suite had run -- and an unknown format then ended the
    # report before the summary and the --coverage-fail-under check.
    unknown_formats = [f for f in coverage_report or [] if f not in COVERAGE_REPORT_FORMATS]
    if unknown_formats:
        fail(
            f"Invalid --coverage-report format: {', '.join(unknown_formats)}. "
            f"Valid formats are: {', '.join(sorted(COVERAGE_REPORT_FORMATS))}",
            json_mode=json_mode,
            output=output,
        )

    # Tri-state, all the way down: the flag if it was given, else the
    # environment if it said anything, else the project's own setting -- which
    # only the runner knows, so the announcement waits until it exists.
    requested_offline = offline if offline is not None else _offline_from_env()
    requested_strict = (
        strict_versions
        if strict_versions is not None
        else _flag_from_env("TESTUDOS_STRICT_VERSIONS")
    )

    # One RunOptions, built once from what the user asked for and handed to
    # whichever branch runs. Forwarding these by hand gave run() 29
    # parameters, a 28-parameter packer that re-packed the fields this object
    # already groups, and a third construction inline for single-package
    # mode -- and the paths had drifted: capture_output was set in the inline
    # one only. A new flag now touches the typer signature and the RunOptions
    # field, which is what the design promised.
    options = RunOptions(
        parallel=parallel,
        max_jobs=jobs,
        max_concurrency=max_concurrency,
        fail_fast=fail_fast,
        verbose=verbose,
        dry_run=dry_run,
        timeout=timeout,
        no_timeout=no_timeout,
        coverage=coverage,
        coverage_source=coverage_source,
        test_dependencies=test_dependency,
        groups=group,
        extras=extra,
        locked=locked,
        frozen=frozen,
        exclude_newer=exclude_newer,
        python_preference=python_preference,
        default_index=default_index,
        index=index,
        find_links=find_links,
        no_index=no_index,
        index_strategy=index_strategy,
        capture_output=json_mode,
    )

    # Handle auto-discovery mode
    if discover:
        discovered_config = WorkspaceConfig.auto_discover(path)
        if not discovered_config.packages:
            fail(f"No packages found under {path}", json_mode=json_mode, output=output)

        # Check uv is available (skip for dry-run)
        if not dry_run and not check_uv_available():
            fail(
                UV_MISSING_MESSAGE,
                json_mode=json_mode,
                output=output,
            )

        # --package is "additional package path(s)", and it is additional
        # here too: it used to be dropped without a word under --discover.
        discovered_paths = _unique_paths(
            [pkg.path for pkg in discovered_config.packages] + list(package or [])
        )
        run_workspace(
            _workspace_request(
                discovered_paths,
                options,
                python=python,
                include_prerelease=include_prerelease,
                offline=requested_offline,
                strict_versions=requested_strict,
                parallel_packages=parallel_packages,
                package_jobs=package_jobs,
                coverage_report=coverage_report,
                coverage_fail_under=coverage_fail_under,
                verbose=verbose,
                quiet=quiet,
                format=format,
                output=output,
            )
        )
        return

    # Collect all package paths. --package names the packages to test; the
    # positional path joins them only when it was actually given, which is
    # what `testudos run . --package ./other` means and `--discover`
    # already does.
    #
    # The same directory named twice is one package. `run . --package .`
    # otherwise gave two packages one name, and the workspace aborted with
    # "Duplicate package name: pkg (.)" -- a disambiguation that could not
    # disambiguate, for a run that only ever named one directory.
    if package:
        all_paths = _unique_paths([path, *package] if path_given else list(package))
    else:
        all_paths = [path]

    # Below this point single-package mode reads `path`, so it has to be the
    # package that was actually collected: `testudos run --package ./other`
    # names one package, and it is not the current directory.
    path = all_paths[0]

    # Check uv is available (skip for dry-run)
    if not dry_run and not check_uv_available():
        fail(
            UV_MISSING_MESSAGE,
            json_mode=json_mode,
            output=output,
        )

    # Route to multi-package or single-package mode
    if len(all_paths) > 1:
        run_workspace(
            _workspace_request(
                all_paths,
                options,
                python=python,
                include_prerelease=include_prerelease,
                offline=requested_offline,
                strict_versions=requested_strict,
                parallel_packages=parallel_packages,
                package_jobs=package_jobs,
                coverage_report=coverage_report,
                coverage_fail_under=coverage_fail_under,
                verbose=verbose,
                quiet=quiet,
                format=format,
                output=output,
            )
        )
        return

    # Single package mode (existing behavior)
    # Create the test runner
    try:
        runner = TestRunner(
            project_path=path,
            explicit_versions=python,
            include_prerelease=include_prerelease,
            offline=requested_offline,
            strict_versions=requested_strict,
        )
    except Exception as e:
        fail(f"Loading config: {e}", json_mode=json_mode, output=output)
    warn_about_config(runner.config)

    # Announced from the runner, not from the flag: offline can come from
    # `[tool.testudos]` alone, and reading the request meant `run` stayed
    # silent about a run it was resolving offline while `versions`, which
    # reads the runner, said so.
    if runner.offline and not stdout_json:
        print_info("[bold]Offline mode:[/bold] using cached/bundled Python versions")

    # Resolve versions
    try:
        test_versions = runner.versions
    except VersionResolutionError as e:
        fail(str(e), json_mode=json_mode, output=output)

    if not test_versions:
        fail("No Python versions to test", json_mode=json_mode, output=output)

    # Determine coverage settings
    coverage_settings = resolve_coverage_settings(
        config=runner.config,
        coverage=coverage,
        coverage_report=coverage_report,
        coverage_fail_under=coverage_fail_under,
        coverage_source=coverage_source,
        project_path=path,
    )
    enable_coverage = coverage_settings.enabled
    effective_coverage_source = coverage_settings.source

    # Stop on coverage source directories that don't exist. The settings
    # carry the resolved default too, so the directory that will actually be
    # measured is the one checked here. Continuing would measure nothing and
    # reach a coverage verdict on no data at all.
    if enable_coverage and not check_coverage_source(path, effective_coverage_source):
        fail(
            "Coverage would measure nothing; see the source reported above",
            json_mode=json_mode,
            output=output,
        )

    # Check coverage is available if enabled
    if enable_coverage and not dry_run and not check_coverage_available():
        fail(
            COVERAGE_MISSING_MESSAGE,
            json_mode=json_mode,
            output=output,
        )

    # Coverage is the one thing this path knows better than the CLI did: it
    # has been resolved against this project's configuration just above, and
    # the resolved default is what will actually be measured. Everything else
    # is the options built once at the top.
    options = replace(
        options,
        coverage=enable_coverage,
        coverage_source=effective_coverage_source,
    )

    # Get the execution plan
    try:
        plan = runner.plan(options)
    except CommandValidationError as e:
        fail(str(e), json_mode=json_mode, output=output)

    # --jobs caps concurrency within the parallel executor and is read
    # nowhere else, so on a sequential run it does nothing. Checked against
    # the plan rather than the flag, because [tool.testudos] can turn
    # parallelism on without --parallel being passed.
    if jobs is not None and not plan.parallel and not stdout_json:
        print_warning("--jobs has no effect without --parallel; the run is sequential")

    # Handle dry-run mode
    if dry_run:
        if not stdout_json:
            _display_dry_run(plan)
        if json_mode:
            write_json_or_exit(
                build_dry_run_json(plan, version_source=runner.version_source), output
            )
        return

    if not stdout_json:
        # Display versions being tested
        mode = "parallel" if plan.parallel else "sequential"
        print_info(f"[bold]Testing Python versions:[/bold] {', '.join(test_versions)} ({mode})")
        if enable_coverage:
            print_info("[bold]Coverage:[/bold] enabled")
        if plan.timeout:
            print_info(f"[bold]Timeout:[/bold] {format_seconds(plan.timeout)}s per version")
        if verbose:
            test_args = " ".join(runner.config.test_args)
            command_line = escape(f"{runner.config.test_command} {test_args}")
            print_info(f"[dim]Test command:[/dim] {command_line}")
            print_info(f"[dim]Working directory:[/dim] {escape(str(path))}")
            if plan.parallel and plan.max_jobs:
                print_info(f"[dim]Max parallel jobs:[/dim] {plan.max_jobs}")
            if plan.parallel:
                print_info(f"[dim]Max concurrent uv processes:[/dim] {plan.max_concurrency}")
        print_info("")

    # Run tests
    start_time = time.monotonic()
    if stdout_json:
        # Skip Rich progress displays entirely so stdout stays clean JSON
        results = runner.run(options)
    elif plan.parallel:
        results = _run_parallel_with_display(runner, options)
    else:
        results = _run_sequential_with_display(runner, options, test_versions, quiet)
    wall_clock_time = time.monotonic() - start_time

    if not stdout_json:
        # Display results
        print_info("")
        display_results(results, wall_clock_time=wall_clock_time)

    # Show captured output for failed tests (unless --quiet): the parallel
    # executor always captures, and so does a sequential run writing JSON to
    # --output, since the document carries each version's output. Read the
    # plan, not the flag: parallelism can come from [tool.testudos] alone, and
    # gating this on the raw flag would swallow a failing run's output.
    if (plan.parallel or options.capture_output) and not quiet and not stdout_json:
        failed_results = [r for r in results.values() if not r.success and not r.skipped]
        if failed_results:
            ui.console.print("\n[bold red]Failed test output:[/bold red]")
            for result in failed_results:
                ui.console.print(f"\n[bold]Python {result.version}:[/bold]")
                # As Text, never as markup. The suite's output is arbitrary,
                # and pytest's own parametrize ids are bracketed: `[param1]`
                # vanished as an unknown style tag, and `[/tmp/x]` raised a
                # MarkupError that ended the run in a traceback before its
                # coverage was reported.
                if result.output:
                    ui.console.print(Text(result.output))
                if result.error:
                    ui.console.print(Text(result.error, style="red"))

    # Handle coverage reporting. This used to be gated on every version
    # passing, which meant --coverage-fail-under never ran on a build that
    # had any other failure: a coverage regression could hide behind an
    # unrelated test failure, and nothing said coverage had been skipped.
    # The two verdicts are independent, and both feed the exit code.
    coverage_result: CoverageResult | None = None
    if enable_coverage:
        if not stdout_json:
            print_info("")
        # The versions that ran, not the versions that were requested: a
        # fail-fast skipped version measured nothing this run, and asking for
        # a report on it would only produce a warning about data it never
        # had.
        coverage_result = handle_coverage_reporting(
            path,
            executed_versions(results),
            coverage_settings.report_formats,
            coverage_settings.fail_under,
            coverage_settings.combine,
            quiet=stdout_json,
        )

    if json_mode:
        write_json_or_exit(
            build_run_result_json(
                results,
                wall_clock_time=wall_clock_time,
                coverage=coverage_result,
                coverage_fail_under=coverage_settings.fail_under,
                version_source=runner.version_source,
            ),
            output,
        )

    # Exit with error if any tests failed or coverage check failed
    coverage_failed = coverage_result is not None and not coverage_result.success
    if not all(r.success for r in results.values()) or coverage_failed:
        raise typer.Exit(1) from None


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
        bool | None,
        typer.Option(
            "--include-prerelease/--no-include-prerelease",
            help="Include pre-release Python versions (alpha/beta/rc) during auto-detection "
            "(default: from [tool.testudos])",
        ),
    ] = None,
    offline: Annotated[
        bool | None,
        typer.Option(
            "--offline/--no-offline",
            help="Skip the endoflife.date API call; use cached/bundled Python versions only "
            "(also set by TESTUDOS_OFFLINE; default: from [tool.testudos])",
        ),
    ] = None,
    strict_versions: Annotated[
        bool | None,
        typer.Option(
            "--strict-versions/--no-strict-versions",
            help="Fail instead of reporting the bundled fallback list when no version data "
            "is available (also set by TESTUDOS_STRICT_VERSIONS)",
            show_default=False,
        ),
    ] = None,
    format: Annotated[
        str,
        typer.Option(
            "--format",
            help="Output format: 'text' (a table), 'json' (for CI matrices), or 'plain' "
            "(the versions to test, space-separated, for shell use)",
        ),
    ] = "text",
) -> None:
    """Show Python versions that would be tested.

    Displays a table showing which Python versions are supported
    and which are compatible with the package's requires-python.

    Example:
        testudos versions
        testudos versions ./my-package
        testudos versions --include-prerelease
        testudos versions --offline
        testudos versions --format json
        uv python install $(testudos versions --format plain)
    """
    if format not in ("text", "json", "plain"):
        fail(f"Invalid --format '{format}'. Must be 'text', 'json' or 'plain'.")
    json_mode = format == "json"

    # This command answers "what would `run` test?", so it has to resolve
    # versions the way `run` does: through a TestRunner, which folds in
    # [tool.testudos] (python-versions, offline, include-prerelease). Asking
    # resolve_test_versions() directly used to ignore all three, so a pinned
    # matrix was reported wrong and a project configured offline still hit
    # the network.
    try:
        runner = TestRunner(
            project_path=path,
            include_prerelease=include_prerelease,
            offline=offline if offline is not None else _offline_from_env(),
            strict_versions=(
                strict_versions
                if strict_versions is not None
                else _flag_from_env("TESTUDOS_STRICT_VERSIONS")
            ),
        )
    except Exception as e:
        fail(f"Loading config: {e}", json_mode=json_mode)
    warn_about_config(runner.config)

    requested_offline = runner.offline
    if requested_offline and format == "text":
        print_info("[bold]Offline mode:[/bold] using cached/bundled Python versions")

    # Get supported versions. Fetching them here and handing them to the
    # runner keeps this to a single resolution, so the API is consulted once
    # and any fallback warning is emitted once.
    try:
        resolution = get_supported_versions_with_source(offline=requested_offline)
    except Exception as e:
        fail(f"Fetching supported versions: {e}", json_mode=json_mode)

    runner.use_supported_versions(resolution.versions, resolution.source)

    # Get versions that would be tested
    try:
        test_versions = runner.versions
    except VersionResolutionError as e:
        fail(str(e), json_mode=json_mode)

    compatible = compatibility_check(runner.pyproject_path, resolution.versions)

    if json_mode:
        write_json_or_exit(
            build_versions_json(
                test_versions, resolution.versions, compatible, runner.version_source
            ),
            None,
        )
    elif format == "plain":
        # print(), not the console: nothing here is markup, and a console
        # would wrap a long list at 80 columns when stdout is a pipe.
        print(" ".join(test_versions))
    else:
        supported = [v.cycle for v in resolution.versions]
        prereleases = {v.cycle for v in resolution.versions if v.prerelease}
        display_versions_table(supported, test_versions, prereleases, compatible)


# Coverage subcommand group
@app.callback()
def main(
    ctx: typer.Context,
    color: Annotated[
        bool | None,
        typer.Option(
            "--color/--no-color",
            help="Force colored or plain text output (default: auto-detect)",
            show_default=False,
        ),
    ] = None,
    debug: Annotated[
        bool | None,
        typer.Option(
            "--debug/--no-debug",
            help="Show the traceback behind a failure, and what a run skipped "
            "(also set by TESTUDOS_TRACEBACK)",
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
    ui.set_debug(debug if debug is not None else _debug_from_env())
    # Held for the whole command and released when it ends, so a SIGTERM from
    # a cancelled CI job stops the test processes instead of orphaning them.
    ctx.with_resource(interrupt_on_termination_signals())


if __name__ == "__main__":
    app()
