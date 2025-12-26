"""CLI entry point for testudo.

This module provides the command-line interface for testudo,
built using typer with rich output formatting.
"""

from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.table import Table

from testudo.config import TestudoConfig
from testudo.executor import (
    ExecutorError,
    TestResult,
    check_uv_available,
    run_tests_sequential,
)
from testudo.versions import (
    VersionResolutionError,
    get_supported_python_versions,
    resolve_test_versions,
)

# Create the typer app
app = typer.Typer(
    name="testudo",
    help="Testudo - Multi-Python version test harness",
    add_completion=False,
)

# Rich console for formatted output
console = Console()


def _display_results(results: dict[str, TestResult]) -> None:
    """Display test results in a formatted table.

    Args:
        results: Dictionary mapping version to TestResult
    """
    table = Table(title="Test Results")
    table.add_column("Python Version", style="cyan")
    table.add_column("Status")

    for version in sorted(results.keys(), key=lambda v: tuple(map(int, v.split(".")))):
        result = results[version]
        if result.success:
            status = "[green]PASSED[/green]"
        else:
            status = f"[red]FAILED[/red] (exit code: {result.return_code})"
        table.add_row(version, status)

    console.print(table)

    # Summary
    passed = sum(1 for r in results.values() if r.success)
    total = len(results)
    console.print(f"\n[bold]Summary:[/bold] {passed}/{total} passed")


@app.command()
def run(
    path: Annotated[
        Path,
        typer.Argument(
            help="Path to the Python package to test",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ] = Path("."),
    python: Annotated[
        Optional[list[str]],
        typer.Option(
            "--python",
            "-p",
            help="Python version(s) to test (can be repeated)",
        ),
    ] = None,
    fail_fast: Annotated[
        bool,
        typer.Option(
            "--fail-fast/--no-fail-fast",
            "-f/-F",
            help="Stop immediately when a test fails",
        ),
    ] = True,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Show verbose output",
        ),
    ] = False,
) -> None:
    """Run tests across multiple Python versions.

    This command runs your test suite using uv's isolated environments
    for each Python version, ensuring clean test execution.

    Example:
        testudo run
        testudo run ./my-package
        testudo run --python 3.11 --python 3.12
    """
    # Check uv is available
    if not check_uv_available():
        console.print(
            "[red]Error:[/red] uv not found. "
            "Install from [link]https://docs.astral.sh/uv/[/link]"
        )
        raise typer.Exit(1)

    pyproject_path = path / "pyproject.toml"

    # Load configuration
    try:
        config = TestudoConfig.from_pyproject(pyproject_path)
    except Exception as e:
        console.print(f"[red]Error loading config:[/red] {e}")
        raise typer.Exit(1)

    # Resolve versions
    try:
        explicit_versions = python or config.python_versions
        test_versions = resolve_test_versions(
            pyproject_path=pyproject_path,
            explicit_versions=explicit_versions,
            include_prerelease=config.include_prerelease,
        )
    except VersionResolutionError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1)

    if not test_versions:
        console.print("[red]Error:[/red] No Python versions to test")
        raise typer.Exit(1)

    # Display versions being tested
    console.print(
        f"[bold]Testing Python versions:[/bold] {', '.join(test_versions)}"
    )
    if verbose:
        console.print(f"[dim]Test command:[/dim] {config.test_command} {' '.join(config.test_args)}")
        console.print(f"[dim]Working directory:[/dim] {path}")
    console.print()

    # Run tests
    try:
        results = run_tests_sequential(
            versions=test_versions,
            test_command=config.test_command,
            test_args=config.test_args,
            working_dir=path,
            fail_fast=fail_fast,
            capture_output=False,  # Show test output in real-time
        )
    except ExecutorError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1)

    # Display results
    console.print()
    _display_results(results)

    # Exit with error if any tests failed
    if not all(r.success for r in results.values()):
        raise typer.Exit(1)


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
) -> None:
    """Show Python versions that would be tested.

    Displays a table showing which Python versions are supported
    and which are compatible with the package's requires-python.

    Example:
        testudo versions
        testudo versions ./my-package
    """
    pyproject_path = path / "pyproject.toml"

    # Get supported versions
    try:
        supported = get_supported_python_versions()
    except Exception as e:
        console.print(f"[red]Error fetching supported versions:[/red] {e}")
        raise typer.Exit(1)

    # Get versions that would be tested
    try:
        test_versions = resolve_test_versions(pyproject_path)
    except VersionResolutionError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1)

    # Build table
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

    # Show summary
    console.print(f"\n[bold]Will test:[/bold] {', '.join(test_versions)}")


@app.callback()
def main() -> None:
    """Testudo - Multi-Python version test harness.

    A testing harness for Python packages that is a thin wrapper
    around just and uv. It automatically determines which Python
    versions to test based on currently supported versions and
    your package's requires-python setting.
    """
    pass


if __name__ == "__main__":
    app()
