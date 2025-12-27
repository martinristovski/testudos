"""UI components for testudo.

This module provides the display and progress components for the CLI,
including Rich-based tables and live progress displays.
"""

import threading
from pathlib import Path

from rich.console import Console
from rich.table import Table
from rich.text import Text

from testudo.coverage import CoverageSummary
from testudo.executor import TestResult, TestStatus

# Rich console for formatted output
console = Console()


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
            for version in sorted(self.versions, key=lambda v: tuple(map(int, v.split(".")))):
                status = self.statuses[version]
                result = self.results[version]

                if status == TestStatus.PENDING:
                    status_text = Text("○ Pending", style="dim")
                elif status == TestStatus.RUNNING:
                    # Use a spinner character for running tests
                    status_text = Text("⠋ Running...", style="yellow")
                elif status == TestStatus.PASSED:
                    duration = f" ({result.duration:.1f}s)" if result and result.duration else ""
                    status_text = Text(f"✓ Passed{duration}", style="green")
                else:  # FAILED
                    duration = f" ({result.duration:.1f}s)" if result and result.duration else ""
                    status_text = Text(f"✗ Failed{duration}", style="red")

                table.add_row(version, status_text)

        return table


def display_results(results: dict[str, TestResult]) -> None:
    """Display test results in a formatted table.

    Args:
        results: Dictionary mapping version to TestResult
    """
    table = Table(title="Test Results")
    table.add_column("Python Version", style="cyan")
    table.add_column("Status")
    table.add_column("Duration", justify="right")

    for version in sorted(results.keys(), key=lambda v: tuple(map(int, v.split(".")))):
        result = results[version]
        if result.success:
            status = "[green]PASSED[/green]"
        else:
            status = f"[red]FAILED[/red] (exit code: {result.return_code})"
        duration = f"{result.duration:.1f}s" if result.duration else "-"
        table.add_row(version, status, duration)

    console.print(table)

    # Summary
    passed = sum(1 for r in results.values() if r.success)
    total = len(results)
    total_duration = sum(r.duration or 0 for r in results.values())
    console.print(f"\n[bold]Summary:[/bold] {passed}/{total} passed in {total_duration:.1f}s")


def display_versions_table(supported: list[str], test_versions: list[str]) -> None:
    """Display a table showing Python versions and their compatibility.

    Args:
        supported: List of all supported Python versions
        test_versions: List of versions that will be tested
    """
    table = Table(title="Python Versions")
    table.add_column("Version", style="cyan")
    table.add_column("Supported", justify="center")
    table.add_column("Compatible", justify="center")
    table.add_column("Will Test", justify="center", style="bold")

    for version in supported:
        is_compatible = version in test_versions
        table.add_row(
            version,
            "[green]✓[/green]",
            "[green]✓[/green]" if is_compatible else "[red]✗[/red]",
            "[green]✓[/green]" if is_compatible else "",
        )

    console.print(table)
    console.print(f"\n[bold]Will test:[/bold] {', '.join(test_versions)}")


def display_init_success(justfile_path: str) -> None:
    """Display success message after Justfile initialization.

    Args:
        justfile_path: Path to the created Justfile
    """
    console.print(f"[green]Created Justfile at:[/green] {justfile_path}")
    console.print()
    console.print("[bold]Available recipes:[/bold]")
    console.print("  just test-all    - Run tests on all Python versions")
    console.print("  just test-311    - Run tests on Python 3.11")
    console.print("  just versions    - Show Python versions")
    console.print()
    console.print("[dim]Run 'just --list' to see all available recipes.[/dim]")


def print_error(message: str) -> None:
    """Print an error message.

    Args:
        message: Error message to display
    """
    console.print(f"[red]Error:[/red] {message}")


def print_info(message: str) -> None:
    """Print an info message.

    Args:
        message: Info message to display
    """
    console.print(message)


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
        console.print(f"  {fmt}: {path}")
