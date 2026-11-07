"""CLI entry point for testudos.

This module provides the command-line interface for testudos,
built using typer with rich output formatting.
"""

import functools
import json
import os
import re
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, ParamSpec

import typer

from testudos import github, tools, ui
from testudos.cli_common import (
    EXIT_INTERRUPTED,
    EXIT_USAGE,
    exit_code_for,
    expect_json,
    fail,
    report_crash,
    warn_about_config,
    warn_about_untested_floor,
    write_json_or_exit,
)
from testudos.config import COVERAGE_REPORT_FORMATS
from testudos.coverage_cli import (
    coverage_app,
)
from testudos.executor import (
    UV_MISSING_MESSAGE,
    CommandValidationError,
    check_uv_available,
    parse_duration,
    uv_version_problem,
)
from testudos.multi_cli import WorkspaceRequest, run_workspace
from testudos.multi_runner import MultiPackageRunner
from testudos.output import (
    SCHEMA_VERSION,
    build_versions_json,
)
from testudos.runner import RunOptions, TestRunner
from testudos.tools import (
    HAVE_PROCESS_GROUPS,
    interrupt_on_termination_signals,
)
from testudos.ui import (
    configure_console,
    display_versions_table,
    print_info,
    print_warning,
)
from testudos.versions import (
    VersionResolutionError,
    compatibility_check,
    get_supported_versions_with_source,
)
from testudos.workspace import ChangeDetectionError, WorkspaceConfig, change_impact


def _click_exception(name: str) -> type[Exception]:
    """One of click's exceptions, as the click typer runs on defines it.

    typer 0.26 and later vendor click and no longer depend on it, so
    ``import click`` either fails or finds a copy whose exceptions typer never
    raises. ``typer.BadParameter`` exists in every version and subclasses
    ``UsageError`` and ``ClickException``, so those are read off its MRO.
    """
    for cls in typer.BadParameter.__mro__:
        if cls.__name__ == name:
            return cls
    raise ImportError(f"typer.BadParameter does not derive from {name}")


_UsageError = _click_exception("UsageError")
_ClickException = _click_exception("ClickException")

# Create the typer app
app = typer.Typer(
    name="testudos",
    help="Testudos - Multi-Python version test harness",
    add_completion=True,
)
app.add_typer(coverage_app, name="coverage")


# Values of TESTUDOS_OFFLINE that mean "no", so TESTUDOS_OFFLINE=no turns
# offline mode off rather than on.
_FALSEY_ENV_VALUES = frozenset({"", "0", "false", "no", "off", "n", "f"})


P = ParamSpec("P")


def _interruptible(command: Callable[P, None]) -> Callable[P, None]:
    """Exit with ``EXIT_INTERRUPTED`` when the command is interrupted.

    Ctrl-C, and SIGTERM and SIGHUP through
    ``interrupt_on_termination_signals()``, arrive as KeyboardInterrupt once
    the executors have stopped every test process. typer would exit 130.
    """

    @functools.wraps(command)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            command(*args, **kwargs)
        except KeyboardInterrupt:
            raise typer.Exit(EXIT_INTERRUPTED) from None

    return wrapper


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


# What `testudos run -- ARGS` becomes before click parses it: the optional
# positional PATH would otherwise take the first word after `--`.
TEST_ARG_OPTION = "--test-arg"


def _test_args(given: list[str] | None) -> list[str] | None:
    """The test arguments asked for: --test-arg (or `--`), else TESTUDOS_TEST_ARGS.

    The variable is split as a shell would split it, since a template's
    arguments are a command line (`-m "not slow"`), which typer's own
    whitespace split for list variables would break.
    """
    if given:
        return list(given)
    value = os.environ.get("TESTUDOS_TEST_ARGS", "")
    if not value.strip():
        return None
    try:
        return shlex.split(value)
    except ValueError as e:
        fail(f"TESTUDOS_TEST_ARGS could not be split: {e}", code=EXIT_USAGE)


def _deadline_seconds(value: str | None, *, json_mode: bool, output: Path | None) -> float | None:
    """--deadline as seconds, or a usage error."""
    if value is None or not value.strip():
        return None
    try:
        return parse_duration(value)
    except ValueError as e:
        fail(f"Invalid --deadline: {e}", json_mode=json_mode, output=output, code=EXIT_USAGE)


def _passthrough(argv: list[str]) -> list[str]:
    """Turn ``run ... -- ARGS`` into ``run ... --test-arg=A ...`` for click.

    Raises:
        SystemExit: With EXIT_USAGE, when `--` follows a command other than run
    """
    if "--" not in argv:
        return argv
    split = argv.index("--")
    head, tail = argv[:split], argv[split + 1 :]
    if "run" not in head:
        ui.print_error("Arguments after -- are only for testudos run")
        sys.exit(EXIT_USAGE)
    return [*head, *(f"{TEST_ARG_OPTION}={arg}" for arg in tail)]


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
    single: bool,
    changed_since: str | None = None,
    not_affected: list[Path] | None = None,
    affected_by: dict[Path, str] | None = None,
) -> WorkspaceRequest:
    """Wrap already-built run options in the workspace-scoped ones.

    ``RunOptions`` exists so that a new option is added in one place, so
    this function takes it whole rather than re-packing its fields. What is
    left here is what is genuinely workspace-scoped -- the packages,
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
        single: Whether the run is shown and driven as one package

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
        single=single,
        changed_since=changed_since,
        not_affected=not_affected or [],
        affected_by=affected_by or {},
    )


def _select_packages(
    path: Path,
    *,
    path_given: bool,
    discover: bool,
    package: list[Path] | None,
    changed_since: str | None,
    json_mode: bool,
    output: Path | None,
    exclude: list[str] | None = None,
) -> tuple[list[Path], list[Path], dict[Path, str]]:
    """The packages a command works on: discovered or named, then narrowed.

    ``run`` and ``plan`` select the same way, so a planned matrix holds
    exactly the packages a run would have tested.

    Returns:
        The packages, those --changed-since left out, and why each kept one
        is affected

    Raises:
        typer.Exit: When discovery finds nothing or change detection fails
    """
    # --discover searches for packages, otherwise --package names them, and
    # the positional path joins them only when it was actually given -- which
    # is what `testudos run . --package ./other` means. The same directory
    # named twice is one package.
    if discover:
        discovered_config = WorkspaceConfig.auto_discover(path, exclude_patterns=exclude)
        if not discovered_config.packages:
            fail(
                f"No packages found under {path}",
                json_mode=json_mode,
                output=output,
                code=EXIT_USAGE,
            )
        # --package is "additional package path(s)", under --discover too.
        paths = _unique_paths(
            [pkg.path for pkg in discovered_config.packages] + list(package or [])
        )
    elif package:
        paths = _unique_paths([path, *package] if path_given else list(package))
    else:
        paths = [path]

    # Only what a change since the ref reaches, when asked: in a monorepo,
    # re-testing every package on every Python for every pull request is most
    # of what CI spends.
    if not changed_since:
        return paths, [], {}
    try:
        impact = change_impact(paths, changed_since)
    except ChangeDetectionError as e:
        fail(str(e), json_mode=json_mode, output=output, code=EXIT_USAGE)
    if impact.fallback:
        print_warning(impact.fallback)
    return impact.affected, impact.not_affected, impact.reasons


@app.command()
@_interruptible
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
    exclude: Annotated[
        list[str] | None,
        typer.Option(
            "--exclude",
            "-x",
            help="With --discover, a path glob (relative to path) for directories that are "
            "not packages: fixtures, examples, templates (repeatable)",
        ),
    ] = None,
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
            envvar="TESTUDOS_PYTHON_PREFERENCE",
            help="Which interpreters uv may use: only-managed, managed, system, only-system "
            "(only-managed tests the same patch release on every machine)",
        ),
    ] = None,
    fail_fast: Annotated[
        bool,
        typer.Option(
            "--fail-fast/--no-fail-fast",
            "-f/-F",
            envvar="TESTUDOS_FAIL_FAST",
            help="Stop immediately when a test fails (sequential mode only)",
        ),
    ] = True,
    parallel: Annotated[
        bool | None,
        typer.Option(
            "--parallel/--no-parallel",
            "-P",
            envvar="TESTUDOS_PARALLEL",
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
            envvar="TESTUDOS_JOBS",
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
            envvar="TESTUDOS_PACKAGE_JOBS",
            help="Maximum number of packages to test in parallel",
            min=1,
        ),
    ] = None,
    max_concurrency: Annotated[
        int | None,
        typer.Option(
            "--max-concurrency",
            "-C",
            envvar="TESTUDOS_MAX_CONCURRENCY",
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
            envvar="TESTUDOS_COVERAGE",
            help="Collect test coverage data "
            "(--no-coverage overrides a configured coverage = true)",
            show_default=False,
        ),
    ] = None,
    coverage_report: Annotated[
        list[str] | None,
        typer.Option(
            "--coverage-report",
            envvar="TESTUDOS_COVERAGE_REPORT",
            help="Coverage report format(s): term, term-missing, html, xml, json, lcov",
        ),
    ] = None,
    coverage_fail_under: Annotated[
        float | None,
        typer.Option(
            "--coverage-fail-under",
            envvar="TESTUDOS_COVERAGE_FAIL_UNDER",
            help="Fail if coverage percentage is below this threshold",
            min=0,
            max=100,
        ),
    ] = None,
    deadline: Annotated[
        str | None,
        typer.Option(
            "--deadline",
            envvar="TESTUDOS_DEADLINE",
            help="How long the whole run may take, e.g. 50m or 1h30m: versions not started "
            "by then are skipped, running ones are stopped, and the results are reported. "
            "Set it inside the CI job's own time limit",
        ),
    ] = None,
    allow_failure: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-failure",
            envvar="TESTUDOS_ALLOW_FAILURE",
            help="A version whose failure is reported but does not fail the run, or "
            "'prerelease' / 'freethreaded' for every such version (repeatable; added to "
            "allow-failure in [tool.testudos])",
        ),
    ] = None,
    test_arg: Annotated[
        list[str] | None,
        typer.Option(
            "--test-arg",
            help="An argument for the test command, after the configured test-args "
            "(repeatable; everything after `--` is the same: testudos run -- -m 'not slow'). "
            "TESTUDOS_TEST_ARGS sets them for a shared CI template, split as a shell would",
        ),
    ] = None,
    test_dependency: Annotated[
        list[str] | None,
        typer.Option(
            "--with",
            envvar="TESTUDOS_WITH",
            help="Extra package to install in each isolated environment "
            "(repeatable, e.g. --with pytest-asyncio)",
        ),
    ] = None,
    group: Annotated[
        list[str] | None,
        typer.Option(
            "--group",
            envvar="TESTUDOS_GROUP",
            help="Dependency group ([dependency-groups]) to install in each isolated "
            "environment, from uv.lock when there is one (repeatable)",
        ),
    ] = None,
    extra: Annotated[
        list[str] | None,
        typer.Option(
            "--extra",
            envvar="TESTUDOS_EXTRA",
            help="Optional-dependency extra to install in each isolated environment (repeatable)",
        ),
    ] = None,
    locked: Annotated[
        bool | None,
        typer.Option(
            "--locked/--no-locked",
            envvar="TESTUDOS_LOCKED",
            help="Fail when uv.lock is out of date instead of re-resolving "
            "(default: from [tool.testudos])",
            show_default=False,
        ),
    ] = None,
    frozen: Annotated[
        bool | None,
        typer.Option(
            "--frozen/--no-frozen",
            envvar="TESTUDOS_FROZEN",
            help="Use uv.lock as it is, without checking it against pyproject.toml "
            "(default: from [tool.testudos])",
            show_default=False,
        ),
    ] = None,
    require_pinned: Annotated[
        bool | None,
        typer.Option(
            "--require-pinned/--no-require-pinned",
            envvar="TESTUDOS_REQUIRE_PINNED",
            help="Refuse to run when a test dependency would be resolved outside the "
            "lockfile, unpinned (--with or test-dependencies without ==)",
        ),
    ] = None,
    resolution: Annotated[
        str | None,
        typer.Option(
            "--resolution",
            envvar="TESTUDOS_RESOLUTION",
            help="Which dependency versions to test: 'locked' (uv.lock, the default), or "
            "'highest' / 'lowest-direct', resolved anew outside the lockfile",
        ),
    ] = None,
    no_sources: Annotated[
        bool | None,
        typer.Option(
            "--no-sources/--sources",
            envvar="TESTUDOS_NO_SOURCES",
            help="Ignore [tool.uv.sources] and resolve against the package's published "
            "metadata, not its siblings' working trees",
        ),
    ] = None,
    editable: Annotated[
        bool | None,
        typer.Option(
            "--editable/--no-editable",
            envvar="TESTUDOS_EDITABLE",
            help="--no-editable tests the project installed as a built wheel rather than "
            "imported from the source tree, so packaging mistakes fail the run",
        ),
    ] = None,
    exclude_newer: Annotated[
        str | None,
        typer.Option(
            "--exclude-newer",
            envvar="TESTUDOS_EXCLUDE_NEWER",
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
            envvar="TESTUDOS_TIMEOUT",
            help="Timeout in seconds per Python version test run",
            min=0.1,
        ),
    ] = None,
    setup: Annotated[
        bool | None,
        typer.Option(
            "--setup/--no-setup",
            envvar="TESTUDOS_SETUP",
            help="Install each version's interpreter and environment before its tests, so "
            "--timeout measures the tests and a failure to install is reported as such "
            "(default: on)",
            show_default=False,
        ),
    ] = None,
    setup_timeout: Annotated[
        float | None,
        typer.Option(
            "--setup-timeout",
            envvar="TESTUDOS_SETUP_TIMEOUT",
            help="Timeout in seconds for each version's setup (default: 900)",
            min=0.1,
        ),
    ] = None,
    no_timeout: Annotated[
        bool,
        typer.Option(
            "--no-timeout",
            envvar="TESTUDOS_NO_TIMEOUT",
            help="Disable timeout (overrides config file setting)",
        ),
    ] = False,
    default_index: Annotated[
        str | None,
        typer.Option(
            "--default-index",
            envvar="TESTUDOS_DEFAULT_INDEX",
            help="URL of the default package index (replaces PyPI)",
        ),
    ] = None,
    index: Annotated[
        list[str] | None,
        typer.Option(
            "--index",
            envvar="TESTUDOS_INDEX",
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
    changed_since: Annotated[
        str | None,
        typer.Option(
            "--changed-since",
            envvar="TESTUDOS_CHANGED_SINCE",
            help="Test only the packages affected by changes since this git ref "
            "(e.g. origin/main), and the packages that depend on them",
        ),
    ] = None,
    junit_xml: Annotated[
        str | None,
        typer.Option(
            "--junit-xml",
            envvar="TESTUDOS_JUNIT_XML",
            help="Write a JUnit XML report per Python version into this directory "
            "(relative paths are inside each package)",
        ),
    ] = None,
    ci_format: Annotated[
        str,
        typer.Option(
            "--ci-format",
            envvar="TESTUDOS_CI_FORMAT",
            help="CI integration: 'github' writes log groups, annotations and a job "
            "summary; 'auto' does so when GITHUB_ACTIONS=true; 'none' never",
        ),
    ] = "auto",
    format: Annotated[
        str,
        typer.Option(
            "--format",
            envvar="TESTUDOS_FORMAT",
            help="Output format: 'text' (Rich tables) or 'json' (machine-readable)",
        ),
    ] = "text",
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            envvar="TESTUDOS_OUTPUT",
            help="Write --format json output to this file instead of stdout",
        ),
    ] = None,
    matrix: Annotated[
        str | None,
        typer.Option(
            "--matrix",
            help="Print the GitHub Actions matrix this run would fan out to, one job per "
            "'package' or per 'package-version', and exit without running: every selection "
            "option of the run applies to it",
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
        fail(f"Invalid --format '{format}'. Must be 'text' or 'json'.", code=EXIT_USAGE)
    json_mode = format == "json"

    if matrix is not None:
        # The matrix is stdout's document, whatever --format says, so errors
        # are written as one too.
        if matrix not in MATRIX_GRANULARITIES:
            fail(
                f"Invalid --matrix '{matrix}'. Must be one of: {', '.join(MATRIX_GRANULARITIES)}",
                json_mode=True,
                code=EXIT_USAGE,
            )
        json_mode, output = True, None
    if output is not None and not json_mode:
        fail("--output is only supported with --format json", code=EXIT_USAGE)
    expect_json(json_mode, output)

    if ci_format not in github.CI_FORMATS:
        fail(
            f"Invalid --ci-format '{ci_format}'. Must be one of: {', '.join(github.CI_FORMATS)}",
            code=EXIT_USAGE,
        )
    github.configure(ci_format, stdout_reserved=json_mode and output is None)

    # testudos is supported on Linux and macOS. Elsewhere the tree under `uv`
    # cannot be signalled as a group, so a timeout or an interrupt stops `uv`
    # and can leave the interpreter it started still running the suite.
    if not HAVE_PROCESS_GROUPS and not dry_run:
        print_warning(
            "testudos supports Linux and macOS. On this platform a timeout or an "
            "interrupt stops uv but can leave the test process it started running."
        )

    # Checked before anything runs, as the config schema checks the setting
    # at load time: found at reporting time, after the whole suite, an
    # unknown format would end the report before the summary and the
    # --coverage-fail-under check.
    unknown_formats = [f for f in coverage_report or [] if f not in COVERAGE_REPORT_FORMATS]
    if unknown_formats:
        fail(
            f"Invalid --coverage-report format: {', '.join(unknown_formats)}. "
            f"Valid formats are: {', '.join(sorted(COVERAGE_REPORT_FORMATS))}",
            json_mode=json_mode,
            output=output,
            code=EXIT_USAGE,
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
    # the run. A new flag touches the typer signature and the RunOptions
    # field, and nothing else.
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
        test_args=_test_args(test_arg),
        allow_failure=allow_failure,
        deadline=_deadline_seconds(deadline, json_mode=json_mode, output=output),
        groups=group,
        extras=extra,
        locked=locked,
        frozen=frozen,
        require_pinned=require_pinned,
        resolution=resolution,
        no_sources=no_sources,
        editable=editable,
        exclude_newer=exclude_newer,
        python_preference=python_preference,
        default_index=default_index,
        index=index,
        find_links=find_links,
        no_index=no_index,
        index_strategy=index_strategy,
        capture_output=json_mode,
        setup=setup,
        setup_timeout=setup_timeout,
        junit_xml=junit_xml,
    )

    paths, not_affected, affected_by = _select_packages(
        path,
        path_given=path_given,
        discover=discover,
        package=package,
        changed_since=changed_since,
        json_mode=json_mode,
        output=output,
        exclude=exclude,
    )
    if matrix is not None:
        _emit_matrix(
            paths,
            not_affected,
            affected_by,
            changed_since=changed_since,
            python=python,
            include_prerelease=include_prerelease,
            offline=requested_offline,
            strict_versions=requested_strict,
            options=options,
            granularity=matrix,
            format="github-matrix",
        )
        return
    if changed_since:
        if not paths:
            names = ", ".join(p.name for p in not_affected)
            if json_mode:
                write_json_or_exit(
                    {
                        "schema": SCHEMA_VERSION,
                        "success": True,
                        "not_affected": [str(p) for p in not_affected],
                    },
                    output,
                )
            if not (json_mode and output is None):
                print_info(f"Nothing affected by changes since {changed_since} ({names}).")
            return

    # Check uv is available (skip for dry-run)
    if not dry_run:
        if not check_uv_available():
            fail(UV_MISSING_MESSAGE, json_mode=json_mode, output=output)
        problem = uv_version_problem()
        if problem is not None:
            message, fatal = problem
            if fatal:
                fail(message, json_mode=json_mode, output=output)
            print_warning(message)

    run_workspace(
        _workspace_request(
            paths,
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
            # One package named, and not found by --discover: shown and run
            # as a single package, with its output streamed and its own
            # results table and JSON shape.
            single=len(paths) == 1 and not discover and not not_affected,
            changed_since=changed_since,
            not_affected=not_affected,
            affected_by=affected_by,
        )
    )


# GitHub refuses a matrix with more jobs than this.
GITHUB_MATRIX_LIMIT = 256

MATRIX_GRANULARITIES = ("package-version", "package")


def _matrix_id(*parts: str) -> str:
    """A matrix entry's name, safe in an artifact name and a path component."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", "-".join(parts)).strip("-.") or "package"


def _display_path(path: Path) -> str:
    """A package's path relative to the working directory, where it is inside it."""
    try:
        relative = path.resolve().relative_to(Path.cwd().resolve())
    except ValueError:
        return path.as_posix()
    return relative.as_posix() or "."


def _emit_matrix(
    paths: list[Path],
    not_affected: list[Path],
    affected_by: dict[Path, str],
    *,
    changed_since: str | None,
    python: list[str] | None,
    include_prerelease: bool | None,
    offline: bool | None,
    strict_versions: bool | None,
    options: RunOptions,
    granularity: str,
    format: str,
) -> None:
    """Print the CI matrix for the selected packages, for `plan` and `run --matrix`.

    Each entry says whether its job may fail (``allow-failure``): every
    version it tests is one the run would let fail, from ``allow-failure`` in
    the options or the package's configuration.
    """
    # (name, path, versions, allowed to fail) for each package, in workspace order.
    planned: list[tuple[str, str, list[str], list[str]]] = []
    version_source = None
    if paths:
        try:
            workspace = WorkspaceConfig.from_paths(paths=paths)
        except ValueError as e:
            fail(str(e), json_mode=True, code=EXIT_USAGE)
        multi_runner = MultiPackageRunner(
            config=workspace,
            explicit_versions=python,
            include_prerelease=include_prerelease,
            offline=offline,
            strict_versions=strict_versions,
        )
        for pkg in workspace.packages:
            warn_about_config(multi_runner.get_package_config(pkg.display_name))
            error = multi_runner.get_package_error(pkg.display_name)
            runner = multi_runner.get_package_runner(pkg.display_name)
            if error is not None or runner is None:
                cause = multi_runner.get_package_cause(pkg.display_name)
                fail(
                    f"{pkg.display_name}: {error}",
                    json_mode=True,
                    cause=cause,
                    code=exit_code_for(cause),
                )
            warn_about_untested_floor(runner, pkg.display_name if len(paths) > 1 else None)
            try:
                allowed = runner.plan(options).allow_failure
            except CommandValidationError as e:
                fail(f"{pkg.display_name}: {e}", json_mode=True, cause=e, code=EXIT_USAGE)
            planned.append(
                (
                    pkg.display_name,
                    _display_path(pkg.path),
                    multi_runner.get_package_versions(pkg.display_name),
                    allowed,
                )
            )
        version_source = multi_runner.version_source

    jobs = sum(len(versions) for _, _, versions, _ in planned)
    if granularity == "package-version" and jobs > GITHUB_MATRIX_LIMIT:
        print_warning(
            f"{jobs} package-version jobs exceed GitHub's limit of {GITHUB_MATRIX_LIMIT} per "
            "matrix; planning one job per package instead"
        )
        granularity = "package"
    if len(planned) > GITHUB_MATRIX_LIMIT:
        print_warning(
            f"{len(planned)} packages exceed GitHub's limit of {GITHUB_MATRIX_LIMIT} jobs per "
            "matrix; split the workspace across workflows"
        )

    include: list[dict[str, object]] = []
    for name, where, versions, allowed in planned:
        if granularity == "package":
            include.append(
                {
                    "package": name,
                    "path": where,
                    "python": "all",
                    "versions": " ".join(versions),
                    "id": _matrix_id(name),
                    "allow-failure": bool(versions) and set(versions) <= set(allowed),
                }
            )
            continue
        for version in versions:
            include.append(
                {
                    "package": name,
                    "path": where,
                    "python": version,
                    "id": _matrix_id(name, version),
                    "allow-failure": version in allowed,
                }
            )

    document: dict[str, object] = {"include": include}
    if format == "json":
        document = {
            "schema": SCHEMA_VERSION,
            "matrix": {"include": include},
            "granularity": granularity,
            "packages": [
                {"name": name, "path": where, "versions": versions, "allow_failure": allowed}
                for name, where, versions, allowed in planned
            ],
        }
        if version_source is not None:
            document["version_source"] = version_source.value
        if changed_since:
            document["not_affected"] = [_display_path(p) for p in not_affected]
            document["affected_by"] = {_display_path(p): why for p, why in affected_by.items()}
    # Compact for github-matrix: it goes into $GITHUB_OUTPUT on one line.
    if format == "github-matrix":
        sys.stdout.write(json.dumps(document, separators=(",", ":")) + "\n")
    else:
        write_json_or_exit(document, None)


@app.command()
@_interruptible
def plan(
    path: Annotated[
        Path | None,
        typer.Argument(
            help="Path to the package, or the root to discover packages under",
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
            help="Additional package path(s) (can be repeated)",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ] = None,
    discover: Annotated[
        bool,
        typer.Option("--discover", "-d", help="Discover every package under path"),
    ] = False,
    exclude: Annotated[
        list[str] | None,
        typer.Option(
            "--exclude",
            "-x",
            help="With --discover, a path glob (relative to path) for directories that are "
            "not packages: fixtures, examples, templates (repeatable)",
        ),
    ] = None,
    changed_since: Annotated[
        str | None,
        typer.Option(
            "--changed-since",
            envvar="TESTUDOS_CHANGED_SINCE",
            help="Only the packages affected by changes since this git ref",
        ),
    ] = None,
    python: Annotated[
        list[str] | None,
        typer.Option("--python", "-p", help="Python version(s) to plan (can be repeated)"),
    ] = None,
    include_prerelease: Annotated[
        bool | None,
        typer.Option(
            "--include-prerelease/--no-include-prerelease",
            help="Include pre-release Python versions during auto-detection",
        ),
    ] = None,
    offline: Annotated[
        bool | None,
        typer.Option("--offline/--no-offline", help="Skip the endoflife.date API call"),
    ] = None,
    strict_versions: Annotated[
        bool | None,
        typer.Option(
            "--strict-versions/--no-strict-versions",
            help="Fail instead of planning the bundled fallback list",
            show_default=False,
        ),
    ] = None,
    matrix: Annotated[
        str,
        typer.Option(
            "--matrix",
            help="One entry per package and Python version ('package-version'), or one per "
            "package testing all its versions ('package')",
        ),
    ] = "package-version",
    format: Annotated[
        str,
        typer.Option(
            "--format",
            help="'github-matrix' (for strategy.matrix) or 'json' (the matrix, the packages "
            "and their versions, and what --changed-since left out)",
        ),
    ] = "github-matrix",
) -> None:
    """Plan a CI matrix: the packages and Python versions a run would test.

    The packages are selected exactly as `testudos run` selects them -- named,
    discovered, narrowed by --changed-since -- so each matrix job runs
    `testudos run <path> --python <version>` and the jobs together test what
    one run would have. An empty matrix means nothing to test.

    Examples:
        testudos plan --discover --changed-since origin/main
        testudos plan --discover --matrix package --format json
    """
    if format not in ("github-matrix", "json"):
        fail(f"Invalid --format '{format}'. Must be 'github-matrix' or 'json'.", code=EXIT_USAGE)
    if matrix not in MATRIX_GRANULARITIES:
        fail(
            f"Invalid --matrix '{matrix}'. Must be one of: {', '.join(MATRIX_GRANULARITIES)}",
            code=EXIT_USAGE,
        )
    # stdout is the document whatever the format, so errors write one too.
    expect_json(True, None)
    path_given = path is not None
    path = path if path is not None else Path.cwd()

    paths, not_affected, affected_by = _select_packages(
        path,
        path_given=path_given,
        discover=discover,
        package=package,
        changed_since=changed_since,
        json_mode=True,
        output=None,
        exclude=exclude,
    )

    _emit_matrix(
        paths,
        not_affected,
        affected_by,
        changed_since=changed_since,
        python=python,
        include_prerelease=include_prerelease,
        offline=offline if offline is not None else _offline_from_env(),
        strict_versions=(
            strict_versions
            if strict_versions is not None
            else _flag_from_env("TESTUDOS_STRICT_VERSIONS")
        ),
        options=RunOptions(),
        granularity=matrix,
        format=format,
    )


@app.command()
@_interruptible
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
        fail(f"Invalid --format '{format}'. Must be 'text', 'json' or 'plain'.", code=EXIT_USAGE)
    json_mode = format == "json"
    expect_json(json_mode, None)

    # This command answers "what would `run` test?", so it has to resolve
    # versions the way `run` does: through a TestRunner, which folds in
    # [tool.testudos] (python-versions, offline, include-prerelease), which
    # resolve_test_versions() alone would ignore.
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
        fail(f"Loading config: {e}", json_mode=json_mode, code=exit_code_for(e))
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
        fail(f"Fetching supported versions: {e}", json_mode=json_mode, code=exit_code_for(e))

    runner.use_supported_versions(resolution.versions, resolution.source)

    # Get versions that would be tested
    try:
        test_versions = runner.versions
    except VersionResolutionError as e:
        fail(str(e), json_mode=json_mode, code=exit_code_for(e))

    compatible = compatibility_check(runner.pyproject_path, resolution.versions)
    warn_about_untested_floor(runner)

    if json_mode:
        write_json_or_exit(
            build_versions_json(
                test_versions,
                resolution.versions,
                compatible,
                runner.version_source,
                untested_admitted=runner.untested_admitted,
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
def _print_version(value: bool) -> None:
    """``--version``: testudos', and the uv it would run, for a CI log to record."""
    if not value:
        return
    print(f"testudos {tools.testudos_version()}")
    print(f"uv {tools.uv_version() or 'not found'}")
    raise typer.Exit()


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
    version: Annotated[  # noqa: ARG001 - its eager callback acts on it and exits
        bool,
        typer.Option(
            "--version",
            help="Print the versions of testudos and of the uv it runs, and exit",
            is_eager=True,
            callback=_print_version,
        ),
    ] = False,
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


def entrypoint() -> None:
    """The ``testudos`` console script: ``app``, with exit codes that say why.

    click exits 2 for a usage error -- an unknown option, a bad value --
    which is the code testudos reports an interrupted run with, so the app
    runs outside click's standalone mode and each gets its own code. An
    exception nothing else handled is a crash: ``EXIT_ERROR``, never the 1
    that Python would exit with and CI would read as failing tests.
    """
    try:
        code = app(args=_passthrough(sys.argv[1:]), standalone_mode=False)
    except _UsageError as e:
        e.show()  # type: ignore[attr-defined]
        sys.exit(EXIT_USAGE)
    except _ClickException as e:
        e.show()  # type: ignore[attr-defined]
        sys.exit(e.exit_code)  # type: ignore[attr-defined]
    except typer.Abort:
        sys.exit(EXIT_INTERRUPTED)
    except Exception as e:  # noqa: BLE001 - the last resort, reported and classified
        sys.exit(report_crash(e))
    sys.exit(code if isinstance(code, int) else 0)


if __name__ == "__main__":
    entrypoint()
