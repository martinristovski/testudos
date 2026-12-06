"""UI components for testudos.

This module provides the display and progress components for the CLI,
including Rich-based tables and live progress displays.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from rich.console import Console, RenderableType
from rich.live import Live
from rich.table import Table
from rich.text import Text

from testudos import github
from testudos.coverage import CoverageSummary
from testudos.executor import Ending, Headline, TestResult, TestStatus
from testudos.python_version import version_sort_key

if TYPE_CHECKING:
    from testudos.workspace import PackageSpec, WorkspaceResult

T = TypeVar("T")

# Rich console for formatted output.
#
# Read it as ``ui.console`` — through the module — never
# ``from testudos.ui import console``. configure_console() rebinds this name,
# and a by-value import keeps whichever console existed at import time, which
# `--no-color` would then never reach.
console = Console()

# Rich console for anything that is not the run's output. Errors and warnings
# go here so that ``--format json`` keeps stdout parseable: a degraded version
# matrix, or a failure, has to be reported *and* must not be reported into the
# middle of a JSON document. Read it through the module, for the same reason
# as ``console``.
err_console = Console(stderr=True)


# Whether to show the detail behind a failure: the traceback a handler would
# otherwise collapse into one line, and the reasons for the things a run
# quietly skips. Off by default -- a stack trace is noise to someone whose
# pyproject.toml simply has a typo -- and read through the module, like the
# consoles.
_debug = False


def set_debug(enabled: bool) -> None:
    """Turn debug output on or off for the process."""
    global _debug
    _debug = enabled


def debug_enabled() -> bool:
    """Whether debug output is on."""
    return _debug


def print_debug(message: str) -> None:
    """Print a debug message to stderr, if debug output is on.

    For the things a run decides not to fail on, such as a display
    registration that did not apply. Carrying on is right; ``--debug`` is
    how to ask what was skipped.

    Args:
        message: What was skipped, and why
    """
    if _debug:
        err_console.print(Text.assemble(("Debug:", "dim"), " ", message), soft_wrap=True)


def configure_console(*, color: bool | None = None) -> None:
    """Configure the global consoles' color output mode.

    This rebinds the module-level ``console`` and ``err_console``, so every
    caller has to reach them through the module for the new setting to apply.

    Args:
        color: Color mode setting
            - True: Force colored output even if not a TTY
            - False: Disable colored output
            - None: Auto-detect based on terminal (default behavior)
    """
    global console, err_console
    if color is True:
        console = Console(force_terminal=True)
        err_console = Console(stderr=True, force_terminal=True)
    elif color is False:
        console = Console(force_terminal=False, no_color=True)
        err_console = Console(stderr=True, force_terminal=False, no_color=True)
    else:
        console = Console()
        err_console = Console(stderr=True)


def live_display_supported() -> bool:
    """Whether the run's output can be redrawn in place.

    Colour and animation are separate questions. ``FORCE_COLOR`` (which CI
    setups set for coloured logs) and ``--color`` make Rich treat any stream as
    a terminal, and a live display would then write every redraw into the log
    -- ten copies of the table a second, since a log viewer cannot move the
    cursor back. Only a stream that really is a TTY can be redrawn.
    """
    if not console.is_terminal or console.is_dumb_terminal:
        return False
    try:
        return console.file.isatty()
    except (AttributeError, ValueError):
        return False


# How often a non-interactive run says which versions are still going, when
# nothing has finished. A version can run for many minutes, and a log with no
# new line in that time is indistinguishable from a hung job.
HEARTBEAT_INTERVAL = 60.0


def _elapsed(seconds: float) -> str:
    """A duration as ``4m05s``, or ``12s`` under a minute."""
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}m{secs:02d}s" if minutes else f"{secs}s"


class PlainProgress:
    """Progress as one line per state change, for output that cannot redraw.

    The live table renders only its final frame when stdout is not a
    terminal, so a parallel or workspace run in CI would print nothing
    between its header and its results -- for as long as the slowest version
    took. This says when each version starts and finishes, as it happens.
    """

    def __init__(self, total: int | None = None) -> None:
        self.total = total
        self.done = 0
        self.started_at = time.monotonic()
        self._running: dict[str, None] = {}
        self._lock = threading.Lock()

    def update(self, label: str, status: TestStatus, result: TestResult | None) -> None:
        """Print a line for a version that started or finished."""
        with self._lock:
            if status == TestStatus.RUNNING:
                self._running[label] = None
                console.print(Text.assemble((label, "cyan"), " started"), soft_wrap=True)
                return
            if status == TestStatus.PENDING:
                return
            self._running.pop(label, None)
            self.done += 1
            duration = f" ({result.duration:.1f}s)" if result and result.duration else ""
            if status == TestStatus.SKIPPED:
                outcome = Text("skipped", style="dim")
            elif status == TestStatus.PASSED:
                outcome = Text("passed", style="green")
            elif result is None:
                outcome = Text("FAILED", style="red")
            else:
                # How long its tests ran goes in the same brackets as why.
                headline, ran = result.headline, _ran_for(result)
                outcome = Text(
                    f"{headline.verdict.upper()}{headline.details(ran)}", style=_style(headline)
                )
                duration = ""
            count = f"  {self.done}/{self.total}" if self.total else ""
            console.print(
                Text.assemble((label, "cyan"), " ", outcome, duration, (count, "dim")),
                soft_wrap=True,
            )

    def heartbeat(self) -> None:
        """Say what is still running, if anything is."""
        with self._lock:
            running = list(self._running)
        if running:
            console.print(
                Text(
                    f"Still running after {_elapsed(time.monotonic() - self.started_at)}: "
                    + ", ".join(running),
                    style="dim",
                ),
                soft_wrap=True,
            )


async def run_with_progress(
    work: Coroutine[Any, Any, T],
    render: Callable[[], RenderableType],
    plain: PlainProgress | None,
) -> T:
    """Await a run while showing its progress.

    With ``plain`` None the progress is a live table, redrawn ten times a
    second; otherwise the caller routes status changes to ``plain`` and this
    adds a heartbeat while nothing finishes.

    Args:
        work: The run itself
        render: Builds the live table from the current state
        plain: The line-per-event reporter, when the output cannot redraw

    Returns:
        Whatever the run returns
    """
    finished = asyncio.Event()

    if plain is not None:

        async def beat() -> None:
            while True:
                try:
                    await asyncio.wait_for(finished.wait(), timeout=HEARTBEAT_INTERVAL)
                    return
                except TimeoutError:
                    plain.heartbeat()

        beating = asyncio.create_task(beat())
        try:
            return await work
        finally:
            finished.set()
            await beating

    with Live(render(), console=console, refresh_per_second=10) as live:

        async def redraw() -> None:
            while not finished.is_set():
                live.update(render())
                await asyncio.sleep(0.1)

        drawing = asyncio.create_task(redraw())
        try:
            result = await work
        finally:
            finished.set()
            await drawing
        live.update(render())
    return result


def _style(headline: Headline) -> str:
    """The colour of a version that did not pass: yellow if the run allows it."""
    return "yellow" if headline.allowed else "red"


def _ran_for(result: TestResult) -> str | None:
    """How long a version's tests ran, "30.0s", or None when they did not run."""
    return f"{result.duration:.1f}s" if result.duration and not result.skipped else None


def failure_line(result: TestResult, *, brief: bool = False) -> Text:
    """A finished version that did not pass, as the progress displays put it.

    Its :attr:`~testudos.executor.TestResult.headline` in sentence case, with
    how long its tests ran: "✗ Failed, allowed (timed out, 30.0s)", in yellow
    when the run allows it and red otherwise. ``brief`` leaves out why, for a
    live table's narrow column; the results table that follows says it.
    """
    headline = result.headline
    if brief:
        headline = headline._replace(why=None)
    verdict = headline.verdict
    return Text(
        f"✗ {verdict[:1].upper()}{verdict[1:]}{headline.details(_ran_for(result))}",
        style=_style(headline),
    )


def _failed_text(result: TestResult | None) -> Text:
    """A live table's cell for a version that finished FAILED."""
    if result is None:
        return Text("✗ Failed", style="red")
    return failure_line(result, brief=True)


class ParallelProgressDisplay:
    """Manages the live display for parallel test execution.

    This class uses Rich's Live display to show real-time progress
    of parallel test execution with spinners and status updates.
    """

    def __init__(self, versions: list[str]) -> None:
        """Initialize the progress display.

        Args:
            versions: List of Python versions being tested
        """
        self.versions = versions
        self.statuses: dict[str, TestStatus] = {v: TestStatus.PENDING for v in versions}
        self.results: dict[str, TestResult | None] = {v: None for v in versions}
        self._lock = threading.Lock()

    def update(self, version: str, status: TestStatus, result: TestResult | None) -> None:
        """Update the status for a specific version.

        Args:
            version: Python version
            status: New status
            result: Test result (for completed tests)
        """
        with self._lock:
            self.statuses[version] = status
            self.results[version] = result

    def render(self) -> Table:
        """Render the current progress as a Rich Table.

        Returns:
            Rich Table with current status of all versions
        """
        table = Table(title="Test Progress", show_header=True)
        table.add_column("Python Version", style="cyan", width=16)
        table.add_column("Status", width=30)

        with self._lock:
            for version in sorted(self.versions, key=version_sort_key):
                status = self.statuses[version]
                result = self.results[version]

                if status == TestStatus.PENDING:
                    status_text = Text("○ Pending", style="dim")
                elif status == TestStatus.RUNNING:
                    # Use a spinner character for running tests
                    status_text = Text("⠋ Running...", style="yellow")
                elif status == TestStatus.SKIPPED:
                    status_text = Text("- Skipped", style="dim")
                elif status == TestStatus.PASSED:
                    duration = f" ({result.duration:.1f}s)" if result and result.duration else ""
                    status_text = Text(f"✓ Passed{duration}", style="green")
                else:  # FAILED
                    status_text = _failed_text(result)

                table.add_row(version, status_text)

        return table


# A live table's status for a package that cannot be planned.
_NOT_PLANNED = Text("✗ Not planned", style="red")


class MultiPackageProgressDisplay:
    """Manages the live display for multi-package parallel test execution.

    Shows progress for multiple packages, with each package showing
    aggregate status across its Python versions.

    Attributes:
        packages: List of package specifications being tested
        show_versions: Whether to show individual version status (expanded view)
    """

    def __init__(
        self,
        packages: list[PackageSpec],
        show_versions: bool = False,
    ) -> None:
        """Initialize the multi-package progress display.

        Args:
            packages: List of package specifications being tested
            show_versions: Whether to show individual versions (default: collapsed)
        """
        self.packages = packages
        self.show_versions = show_versions
        # Nested status: package_name -> version -> status
        self.statuses: dict[str, dict[str, TestStatus]] = {}
        self.results: dict[str, dict[str, TestResult | None]] = {}
        # Packages that cannot be planned, so run no version. Apart from
        # ``statuses``: no versions also describes one not registered yet.
        self._not_planned: set[str] = set()
        self._lock = threading.Lock()

        # Initialize for each package
        for pkg in packages:
            self.statuses[pkg.display_name] = {}
            self.results[pkg.display_name] = {}

    def register_versions(self, package_name: str, versions: list[str]) -> None:
        """Register the Python versions being tested for a package.

        Args:
            package_name: Name of the package
            versions: List of version strings to be tested
        """
        with self._lock:
            if package_name not in self.statuses:
                self.statuses[package_name] = {}
                self.results[package_name] = {}
            for v in versions:
                self.statuses[package_name][v] = TestStatus.PENDING
                self.results[package_name][v] = None

    def register_not_planned(self, package_name: str) -> None:
        """Record a package that cannot be planned, so will run no version.

        Its row says so for the whole run, rather than reading as a package
        whose versions are still to come.

        Args:
            package_name: Name of the package
        """
        with self._lock:
            self._not_planned.add(package_name)
            self.statuses[package_name] = {}
            self.results[package_name] = {}

    def update(
        self,
        package_name: str,
        version: str,
        status: TestStatus,
        result: TestResult | None,
    ) -> None:
        """Update the status for a specific package/version combination.

        Args:
            package_name: Name of the package
            version: Python version string
            status: New test status
            result: Test result (for completed tests)
        """
        with self._lock:
            if package_name not in self.statuses:
                self.statuses[package_name] = {}
                self.results[package_name] = {}
            self.statuses[package_name][version] = status
            self.results[package_name][version] = result

    def render(self) -> Table:
        """Render the current progress as a Rich Table.

        Returns:
            Rich Table with current status of all packages/versions
        """
        if self.show_versions:
            return self._render_expanded()
        return self._render_collapsed()

    def _render_collapsed(self) -> Table:
        """Render collapsed view (one row per package with aggregate status)."""
        table = Table(title="Multi-Package Test Progress", show_header=True)
        table.add_column("Package", style="cyan", width=30)
        table.add_column("Progress", width=10)
        table.add_column("Status", width=30)

        with self._lock:
            for pkg in self.packages:
                pkg_name = pkg.display_name
                if pkg_name in self._not_planned:
                    table.add_row(Text(pkg_name), Text("–", style="dim"), _NOT_PLANNED)
                    continue
                pkg_statuses = self.statuses.get(pkg_name, {})
                pkg_results = self.results.get(pkg_name, {})

                # Calculate aggregate status. SKIPPED is a terminal state
                # like the other two: a package that fail-fasted on its first
                # version has finished, and leaving its skips out of `done`
                # would pin it at "1/3" for the rest of the run.
                total = len(pkg_statuses)
                running = sum(1 for s in pkg_statuses.values() if s == TestStatus.RUNNING)
                passed = sum(1 for s in pkg_statuses.values() if s == TestStatus.PASSED)
                skipped = sum(1 for s in pkg_statuses.values() if s == TestStatus.SKIPPED)
                pending = sum(1 for s in pkg_statuses.values() if s == TestStatus.PENDING)
                # FAILED is every finished version that did not pass; the
                # result says whether the run allows it (allow-failure), as
                # it does for every other display.
                finished_failing = [
                    pkg_results.get(version)
                    for version, s in pkg_statuses.items()
                    if s == TestStatus.FAILED
                ]
                allowed = sum(1 for r in finished_failing if r is not None and not r.failed)
                failed = len(finished_failing) - allowed

                # Progress text
                if total == 0:
                    progress = Text("...", style="dim")
                else:
                    done = passed + failed + allowed + skipped
                    progress = Text(f"{done}/{total}")

                skipped_note = f", {skipped} skipped" if skipped else ""
                allowed_note = f", {allowed} allowed to fail" if allowed else ""

                # Status text with appropriate styling
                if failed > 0:
                    status_text = Text(
                        f"✗ {failed} failed{allowed_note}{skipped_note}", style="red"
                    )
                elif running > 0:
                    status_text = Text(f"⠋ Running ({running})...", style="yellow")
                elif pending > 0 and passed > 0:
                    status_text = Text(f"✓ {passed} passed, {pending} pending", style="yellow")
                elif pending == total and total > 0:
                    status_text = Text("○ Pending", style="dim")
                elif total == 0:
                    status_text = Text("○ Initializing...", style="dim")
                elif pending > 0:
                    status_text = Text(f"○ {pending} pending", style="dim")
                elif allowed:
                    # Nothing fails the run, but not everything passed: in
                    # yellow, as a version's own "✗ Failed, allowed" is.
                    counts = (
                        f"✓ {passed} passed{allowed_note}"
                        if passed
                        else f"✗ {allowed} allowed to fail"
                    )
                    status_text = Text(f"{counts}{skipped_note}", style="yellow")
                elif skipped and not passed:
                    # Every version skipped: nothing passed, so "All 0 passed"
                    # would be a strange way to say it.
                    status_text = Text(f"○ {skipped} skipped", style="dim")
                else:
                    status_text = Text(f"✓ All {passed} passed{skipped_note}", style="green")

                table.add_row(Text(pkg_name), progress, status_text)

        return table

    def _render_expanded(self) -> Table:
        """Render expanded view with individual version status per package."""
        table = Table(title="Multi-Package Test Progress", show_header=True)
        table.add_column("Package", style="cyan", width=25)
        table.add_column("Version", style="cyan", width=10)
        table.add_column("Status", width=25)

        with self._lock:
            for pkg in self.packages:
                pkg_name = pkg.display_name
                pkg_statuses = self.statuses.get(pkg_name, {})
                pkg_results = self.results.get(pkg_name, {})

                versions = sorted(pkg_statuses.keys(), key=version_sort_key)
                if pkg_name in self._not_planned:
                    table.add_row(Text(pkg_name), Text("–", style="dim"), _NOT_PLANNED)

                for i, version in enumerate(versions):
                    status = pkg_statuses[version]
                    result = pkg_results.get(version)

                    # Package name only on first row for this package
                    pkg_cell = Text(pkg_name) if i == 0 else ""

                    # Status text (same format as ParallelProgressDisplay)
                    if status == TestStatus.PENDING:
                        status_text = Text("○ Pending", style="dim")
                    elif status == TestStatus.RUNNING:
                        status_text = Text("⠋ Running...", style="yellow")
                    elif status == TestStatus.SKIPPED:
                        status_text = Text("- Skipped", style="dim")
                    elif status == TestStatus.PASSED:
                        duration = (
                            f" ({result.duration:.1f}s)" if result and result.duration else ""
                        )
                        status_text = Text(f"✓ Passed{duration}", style="green")
                    else:  # FAILED
                        status_text = _failed_text(result)

                    table.add_row(pkg_cell, version, status_text)

                # Add empty row between packages for visual separation
                if pkg != self.packages[-1] and (versions or pkg_name in self._not_planned):
                    table.add_row("", "", "")

        return table


def _status_cell(result: TestResult) -> str:
    """The results table's status for a version (:attr:`TestResult.headline`)."""
    headline = result.headline
    if headline.what is Ending.INTERRUPTED:
        return "[yellow]INTERRUPTED[/yellow]"
    if headline.what is Ending.SKIPPED:
        return "[dim]SKIPPED[/dim]"
    if headline.what is Ending.PASSED:
        return "[green]PASSED[/green]"
    # An ordinary failure says what the suite exited with.
    exit_code = (
        f"exit code: {result.return_code}"
        if headline.what is Ending.FAILED and headline.why is None
        else None
    )
    style = _style(headline)
    return f"[{style}]{headline.verdict.upper()}[/{style}]{headline.details(exit_code)}"


def display_results(
    results: dict[str, TestResult],
    *,
    wall_clock_time: float | None = None,
) -> None:
    """Display test results in a formatted table.

    Args:
        results: Dictionary mapping version to TestResult
        wall_clock_time: Actual elapsed wall-clock time (for parallel runs)
    """
    table = Table(title="Test Results")
    table.add_column("Python Version", style="cyan")
    table.add_column("Status")
    table.add_column("Duration", justify="right")

    for version in sorted(results.keys(), key=version_sort_key):
        result = results[version]
        status = _status_cell(result)
        duration = f"{result.duration:.1f}s" if result.duration else "-"
        # The exact interpreter, when the setup phase reported it: the patch
        # release a cycle resolves to depends on the machine.
        label = f"{version} ({result.python})" if result.python else version
        table.add_row(label, status, duration)

    console.print(table)

    # Summary
    passed = sum(1 for r in results.values() if r.success)
    skipped = sum(1 for r in results.values() if r.no_verdict)
    total = len(results)
    # Use wall-clock time if provided, otherwise sum individual durations
    if wall_clock_time is not None:
        total_duration = wall_clock_time
    else:
        total_duration = sum(r.duration or 0 for r in results.values())
    skipped_note = f", {skipped} skipped" if skipped else ""
    allowed = sum(1 for r in results.values() if r.allowed_failure)
    allowed_note = f", {allowed} failed but allowed to" if allowed else ""
    console.print(
        f"\n[bold]Summary:[/bold] {passed}/{total} passed{skipped_note}{allowed_note} "
        f"in {total_duration:.1f}s"
    )


def display_versions_table(
    supported: list[str],
    test_versions: list[str],
    prereleases: set[str] | None = None,
    compatible: Callable[[str], bool] | None = None,
) -> None:
    """Display a table showing Python versions and their compatibility.

    Args:
        supported: List of all supported Python versions
        test_versions: List of versions that will be tested
        prereleases: Versions with no stable release yet, marked as such
        compatible: Whether ``requires-python`` admits a cycle, asked of each
            row. Distinct from ``test_versions``: with ``python-versions``
            pinned, a cycle can be compatible and still not tested, and
            reading the column off the test list marked every unpinned cycle
            incompatible. None when ``requires-python`` could not be read, in
            which case the test list is all there is to go on.
    """
    prereleases = prereleases or set()
    if compatible is None:
        compatible = set(test_versions).__contains__

    table = Table(title="Python Versions")
    table.add_column("Version", style="cyan")
    table.add_column("Release", justify="center")
    table.add_column("Compatible", justify="center")
    table.add_column("Will Test", justify="center", style="bold")

    # A pinned ``python-versions`` matrix may name a cycle endoflife.date no
    # longer supports, and those versions are tested all the same. Listing
    # only the supported ones would print a "Will test" line naming a version
    # with no row in the table above it.
    rows = sorted(set(supported) | set(test_versions), key=version_sort_key)

    for version in rows:
        is_compatible = compatible(version)
        will_test = version in test_versions
        if version not in supported:
            release = "[dim]unsupported[/dim]"
        elif version in prereleases:
            release = "[yellow]pre-release[/yellow]"
        else:
            release = "[green]stable[/green]"
        table.add_row(
            version,
            release,
            "[green]✓[/green]" if is_compatible else "[red]✗[/red]",
            "[green]✓[/green]" if will_test else "",
        )

    console.print(table)
    console.print(f"\n[bold]Will test:[/bold] {', '.join(test_versions)}")

    skipped_prereleases = sorted(prereleases - set(test_versions), key=version_sort_key)
    if skipped_prereleases:
        console.print(
            f"[dim]Pre-release versions not tested: {', '.join(skipped_prereleases)} "
            f"(use --include-prerelease)[/dim]"
        )


def print_error(message: str) -> None:
    """Print an error message, to stderr.

    Not stdout: under ``--format json`` stdout carries nothing but the
    document, and an error must not land where a parser expects it.

    The message is plain text, never markup. It is almost always built from
    something testudos did not write -- an exception, a path, coverage's own
    output -- and as markup, ``[tool.testudos] must be a table`` would lose
    the one word that says where to look to a style tag.

    Args:
        message: Error message to display
    """
    err_console.print(Text.assemble(("Error:", "red"), " ", message), soft_wrap=True)


def print_info(message: str) -> None:
    """Print an info message.

    Args:
        message: Info message to display
    """
    console.print(message)


def print_warning(message: str) -> None:
    """Print a warning message, to stderr.

    Not stdout: ``--format json`` promises a parseable document there, and a
    warning about a degraded version matrix is exactly the thing that must
    reach the user without breaking the promise.

    Plain text, like :func:`print_error` and for the same reason.

    Args:
        message: Warning message to display
    """
    err_console.print(Text.assemble(("Warning:", "yellow"), " ", message), soft_wrap=True)
    # On GitHub Actions a warning is an annotation too, on the run's summary
    # page: a fallback matrix should not need the log opened to be seen.
    github.annotate("warning", "testudos", message)


def display_coverage_summary(summary: CoverageSummary) -> None:
    """Display coverage summary in a formatted table.

    Args:
        summary: Coverage summary data
    """
    table = Table(title="Coverage Summary")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    table.add_row("Lines covered", str(summary.covered_lines))
    table.add_row("Lines total", str(summary.total_lines))
    table.add_row("Lines missed", str(summary.missed_lines))

    # Show branch coverage if available
    if summary.total_branches is not None:
        table.add_row("Branches covered", str(summary.covered_branches or 0))
        table.add_row("Branches total", str(summary.total_branches))

    # Coverage percentage with color coding
    percent = summary.percent_covered
    if percent >= 80:
        percent_style = "green"
    elif percent >= 60:
        percent_style = "yellow"
    else:
        percent_style = "red"

    table.add_row(
        "Coverage",
        Text(f"{percent:.1f}%", style=percent_style),
    )

    console.print(table)


def display_coverage_reports(report_paths: dict[str, Path]) -> None:
    """Display paths to generated coverage reports.

    Args:
        report_paths: Dictionary mapping format to report path
    """
    if not report_paths:
        return

    console.print("\n[bold]Coverage Reports:[/bold]")
    for fmt, path in sorted(report_paths.items()):
        console.print(Text(f"  {fmt}: {path}"), soft_wrap=True)


def display_multi_package_results(
    workspace_result: WorkspaceResult,
    wall_clock_time: float | None = None,
) -> None:
    """Display test results for multiple packages in a formatted table.

    Args:
        workspace_result: WorkspaceResult containing all package results
        wall_clock_time: Actual elapsed time for the whole workspace run.
            Without it the summary reports the sum of every version's
            duration, which is not elapsed time once anything runs
            concurrently -- and the overstatement grows with the
            concurrency ceiling.
    """
    table = Table(title="Multi-Package Test Results")
    table.add_column("Package", style="cyan")
    table.add_column("Versions", justify="center")
    table.add_column("Passed", justify="center")
    table.add_column("Failed", justify="center")
    # Without this column a package that fail-fast stopped on its first
    # version would render a row whose numbers do not reconcile: 4 versions,
    # 0 passed, 1 failed, and nothing saying where the other three went.
    table.add_column("Skipped", justify="center")
    table.add_column("Duration", justify="right")
    table.add_column("Status")

    for pkg_name in sorted(workspace_result.package_results.keys()):
        pkg_result = workspace_result.package_results[pkg_name]

        total = len(pkg_result.results)
        passed = pkg_result.passed_count
        failed = pkg_result.failed_count
        skipped = pkg_result.skipped_count
        duration = f"{pkg_result.total_duration:.1f}s"

        if pkg_result.errored:
            # This package never ran; "0 failed of 0 versions" would read as
            # if there had been nothing to do.
            status = "[red]NOT PLANNED[/red]"
        elif pkg_result.interrupted and not failed:
            # Stopped before it finished, with nothing failed by then: not a
            # failure, as its counts say. One that had failed reads FAILED.
            status = "[yellow]INTERRUPTED[/yellow]"
        elif pkg_result.success:
            status = "[green]PASSED[/green]"
        else:
            status = "[red]FAILED[/red]"

        table.add_row(
            Text(pkg_name),
            str(total),
            f"[green]{passed}[/green]" if passed > 0 else "0",
            f"[red]{failed}[/red]" if failed > 0 else "0",
            f"[dim]{skipped}[/dim]" if skipped > 0 else "0",
            duration,
            status,
        )

    console.print(table)

    # Summary
    summary = workspace_result.get_summary()
    errored = summary["errored_packages"]
    errored_note = f", {errored} could not be planned" if errored else ""
    skipped = summary["skipped_versions"]
    skipped_note = f", {skipped} skipped" if skipped else ""
    total_duration = (
        wall_clock_time if wall_clock_time is not None else workspace_result.total_duration
    )
    console.print(
        f"\n[bold]Summary:[/bold] "
        f"{summary['passed_packages']}/{summary['total_packages']} packages passed"
        f"{errored_note}, "
        f"{summary['passed_versions']}/{summary['total_versions']} version tests passed"
        f"{skipped_note} "
        f"in {total_duration:.1f}s"
    )

    for pkg_name in sorted(workspace_result.package_results):
        pkg_result = workspace_result.package_results[pkg_name]
        if pkg_result.error:
            console.print(Text.assemble((f"{pkg_name}:", "red"), " ", pkg_result.error))
