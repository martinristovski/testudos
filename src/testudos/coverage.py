"""Coverage collection and aggregation for testudos.

This module provides functionality for collecting test coverage data
across multiple Python versions and combining them into unified reports.

The coverage workflow:
1. Run tests with coverage for each Python version
2. Store coverage data per version in .testudos/coverage/
3. Combine all coverage data into a single file
4. Generate reports in requested formats
"""

import asyncio
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from testudos.python_version import version_sort_key
from testudos.tools import TOOL_CHECK_TIMEOUT, tool_available

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore[import-not-found]

# Default directory for coverage data storage
COVERAGE_DIR = ".testudos/coverage"

# coverage's exit code for "the report was written, but the total is below
# the fail_under configured in the *project's* own coverage settings". It is
# not a generation failure: the report exists, and testudos' own
# --coverage-fail-under is the threshold testudos judges a run by.
THRESHOLD_NOT_MET = 2

# Directories that are never the code under measurement, so a layout scan
# must not offer them as a coverage source.
_NON_SOURCE_DIRS = frozenset(
    {
        "build",
        "dist",
        "docs",
        "examples",
        "scripts",
        "site",
        "test",
        "tests",
        "venv",
    }
)

# Top-level modules that are project plumbing rather than the code under test.
_NON_SOURCE_MODULES = frozenset({"conftest", "noxfile", "setup", "tasks"})


@dataclass
class CoverageSummary:
    """Summary of coverage data.

    Attributes:
        covered_lines: Number of lines covered by tests
        total_lines: Total number of executable lines
        percent_covered: Coverage percentage (0-100)
        covered_branches: Number of branches covered (if branch coverage enabled)
        total_branches: Total number of branches (if branch coverage enabled)
        missing_lines: Lines not covered (file -> list of line numbers)
    """

    covered_lines: int
    total_lines: int
    percent_covered: float
    covered_branches: int | None = None
    total_branches: int | None = None
    missing_lines: dict[str, list[int]] = field(default_factory=dict)

    @property
    def missed_lines(self) -> int:
        """Number of lines not covered."""
        return self.total_lines - self.covered_lines


@dataclass
class CoverageResult:
    """Result of a coverage operation.

    Attributes:
        success: Whether the operation succeeded
        summary: Coverage summary data (if available)
        report_paths: Paths to generated reports (format -> path)
        terminal_report: What ``term``/``term-missing`` printed. Those formats
            write to stdout rather than to a file, so they have no
            ``report_paths`` entry; captured and dropped, they made both
            formats no-ops.
        error: Error message (if operation failed)
        data_file: Path to the coverage data file
    """

    success: bool
    summary: CoverageSummary | None = None
    report_paths: dict[str, Path] = field(default_factory=dict)
    terminal_report: str | None = None
    error: str | None = None
    data_file: Path | None = None


def _declared_packages(pyproject: dict[str, object]) -> list[str]:
    """Package paths a build backend has already been told about.

    A project that spells out where its code lives is the most reliable
    signal there is, so it is consulted before guessing from the layout.
    """
    tool = pyproject.get("tool")
    if not isinstance(tool, dict):
        return []

    found: list[str] = []

    hatch = tool.get("hatch")
    if isinstance(hatch, dict):
        wheel = hatch.get("build", {})
        if isinstance(wheel, dict):
            targets = wheel.get("targets", {})
            if isinstance(targets, dict):
                packages = targets.get("wheel", {})
                if isinstance(packages, dict):
                    declared = packages.get("packages")
                    if isinstance(declared, list):
                        found += [p for p in declared if isinstance(p, str)]

    setuptools = tool.get("setuptools")
    if isinstance(setuptools, dict):
        packages = setuptools.get("packages")
        if isinstance(packages, list):
            found += [p for p in packages if isinstance(p, str)]
        elif isinstance(packages, dict):
            find = packages.get("find", {})
            if isinstance(find, dict):
                where = find.get("where")
                if isinstance(where, list):
                    found += [w for w in where if isinstance(w, str)]
        py_modules = setuptools.get("py-modules")
        if isinstance(py_modules, list):
            found += [m for m in py_modules if isinstance(m, str)]

    return found


def _top_level_modules(project_path: Path) -> list[str]:
    """Importable packages and modules sitting at the project root."""
    found: list[str] = []
    for entry in sorted(project_path.iterdir()):
        if entry.name.startswith(".") or entry.name.startswith("_"):
            continue
        if entry.is_dir():
            if entry.name in _NON_SOURCE_DIRS or entry.name.endswith(".egg-info"):
                continue
            if (entry / "__init__.py").exists():
                found.append(entry.name)
        elif entry.suffix == ".py" and entry.stem not in _NON_SOURCE_MODULES:
            # coverage --source takes directories or importable names, so a
            # single-module project contributes "mymod", not "mymod.py".
            found.append(entry.stem)
    return found


def detect_coverage_source(project_path: Path) -> list[str]:
    """Work out what to measure when no coverage source is configured.

    ``["src"]`` used to be assumed unconditionally, which measured nothing at
    all on a flat-layout project: coverage collected no data, every report
    format then failed, and nothing in the output mentioned ``src``. The
    layout is knowable, so it is read rather than assumed:

    1. what the build backend has been told the packages are
    2. ``src/``, if it exists
    3. the importable packages and modules at the project root

    Only if none of those turn anything up does it fall back to ``["src"]``,
    which the caller then warns about because it does not exist.

    Args:
        project_path: The package directory being tested

    Returns:
        Source arguments for ``coverage run --source``, never empty
    """
    pyproject_path = project_path / "pyproject.toml"
    if pyproject_path.exists():
        try:
            with open(pyproject_path, "rb") as f:
                pyproject = tomllib.load(f)
        except (OSError, ValueError):
            pyproject = {}
        declared = [p for p in _declared_packages(pyproject) if (project_path / p).exists()]
        if declared:
            return declared

    if (project_path / "src").is_dir():
        return ["src"]

    try:
        top_level = _top_level_modules(project_path)
    except OSError:
        top_level = []
    if top_level:
        return top_level

    return ["src"]


def _run_coverage_version() -> str | None:
    """Ask the host's ``coverage`` for its version string."""
    try:
        result = subprocess.run(
            ["coverage", "--version"],
            capture_output=True,
            text=True,
            timeout=TOOL_CHECK_TIMEOUT,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


@lru_cache(maxsize=1)
def host_coverage_version() -> str | None:
    """The version of the ``coverage`` on the host's PATH, if it can be read.

    Coverage data files carry a schema version, and a newer writer and an
    older reader do not interoperate. The isolated environment used to get
    ``coverage`` unpinned, so it resolved to whatever was newest on PyPI at
    run time, while ``combine`` and ``report`` shell out to the host's copy.
    The first time a machine's pinned coverage fell behind, every project on
    it started failing to combine -- with coverage's own message, which names
    the data file and not the skew.

    Cached: this is asked once per version in a run, and the answer cannot
    change while the process lives. Tests reset it with ``cache_clear()``.

    Returns:
        A version like "7.13.0", or None if coverage is missing or its output
        cannot be parsed.
    """
    output = _run_coverage_version()
    if output is None:
        return None
    # "Coverage.py, version 7.13.0 with C extension"
    match = re.search(r"version\s+(\S+)", output)
    return match.group(1) if match else None


def host_coverage_pin() -> str | None:
    """The host's coverage version, when it is safe to pin the env to it.

    Only a plain release is pinnable. A host running a pre-release, a dev
    build or a locally patched coverage would otherwise have the isolated
    environment ask PyPI for a version that is not there, turning a run that
    used to work into a resolution failure -- a worse outcome than the skew
    this pin exists to prevent, which at least only affects combining.

    Returns:
        A version like "7.13.0", or None to leave coverage unpinned.
    """
    version = host_coverage_version()
    if version is None or not re.fullmatch(r"\d+(?:\.\d+){0,2}", version):
        return None
    return version


def check_coverage_available() -> bool:
    """Check if coverage.py is available.

    Returns:
        True if coverage is available, False otherwise
    """
    return tool_available("coverage")


def ensure_coverage_dir(working_dir: Path) -> Path:
    """Create the coverage data directory and return it.

    Kept separate from the path getters so that merely asking where a
    coverage file *would* go — as ``--dry-run`` does — never touches the
    user's project.

    Args:
        working_dir: Project working directory

    Returns:
        Path to the coverage data directory
    """
    coverage_dir = working_dir / COVERAGE_DIR
    coverage_dir.mkdir(parents=True, exist_ok=True)
    return coverage_dir


def get_coverage_data_path(working_dir: Path, version: str) -> Path:
    """Get the path for storing coverage data for a specific Python version.

    This only computes a path. Call :func:`ensure_coverage_dir` before
    writing to it.

    Args:
        working_dir: Project working directory
        version: Python version (e.g., "3.11")

    Returns:
        Path to the coverage data file
    """
    return working_dir / COVERAGE_DIR / f".coverage.{version}"


def get_combined_coverage_path(working_dir: Path) -> Path:
    """Get the path for the combined coverage data file.

    This only computes a path. Call :func:`ensure_coverage_dir` before
    writing to it.

    Args:
        working_dir: Project working directory

    Returns:
        Path to the combined coverage data file
    """
    return working_dir / COVERAGE_DIR / ".coverage.combined"


def _with_skew_hint(error: str) -> str:
    """Name the version skew when coverage rejects a data file for it.

    coverage's own message names the data file and the two schema numbers,
    which is not the piece of information needed to fix it: that two
    different coverage versions wrote and read the file.
    """
    if "schema" not in error and "Couldn't use data file" not in error:
        return error
    version = host_coverage_version()
    named = f"coverage {version}" if version else "the coverage on PATH"
    return (
        f"{error.rstrip()}\n"
        f"This usually means the coverage that wrote the data is a different "
        f"version from the one reading it ({named}). Upgrade the host's "
        f"coverage, or pin one both sides share."
    )


async def run_coverage_combine(
    working_dir: Path,
    data_files: list[Path],
) -> CoverageResult:
    """Combine multiple coverage data files into one.

    This uses coverage combine to merge data from multiple Python versions.
    The per-version inputs are kept: ``coverage combine`` deletes what it
    reads unless told otherwise, which made this callable exactly once and
    threw away the per-version detail the run was collected for.
    ``testudos coverage clean`` is the only thing that removes coverage data.

    Args:
        working_dir: Project working directory
        data_files: List of coverage data files to combine

    Returns:
        CoverageResult with the combined data file path
    """
    if not data_files:
        return CoverageResult(
            success=False,
            error="No coverage data files to combine",
        )

    # Filter to only existing files
    existing_files = [f for f in data_files if f.exists()]
    if not existing_files:
        return CoverageResult(
            success=False,
            error="No coverage data files found. Did tests run with coverage?",
        )

    ensure_coverage_dir(working_dir)
    combined_path = get_combined_coverage_path(working_dir)

    # Remove existing combined file if present
    if combined_path.exists():
        combined_path.unlink()

    try:
        # Run coverage combine
        proc = await asyncio.create_subprocess_exec(
            "coverage",
            "combine",
            "--keep",
            f"--data-file={combined_path}",
            *[str(f) for f in existing_files],
            cwd=working_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()

        if proc.returncode != 0:
            error_msg = stderr.decode() if stderr else "Unknown error"
            return CoverageResult(
                success=False,
                error=f"Failed to combine coverage: {_with_skew_hint(error_msg)}",
            )

        return CoverageResult(
            success=True,
            data_file=combined_path,
        )

    except FileNotFoundError:
        return CoverageResult(
            success=False,
            error="coverage command not found. Install with: pip install coverage",
        )


async def generate_coverage_report(
    working_dir: Path,
    data_file: Path,
    formats: list[str],
    fail_under: float | None = None,
) -> CoverageResult:
    """Generate coverage reports in specified formats.

    Args:
        working_dir: Project working directory
        data_file: Path to coverage data file
        formats: List of report formats (term, html, xml, json, lcov)
        fail_under: Minimum coverage percentage (optional)

    Returns:
        CoverageResult with report paths and summary
    """
    if not data_file.exists():
        return CoverageResult(
            success=False,
            error=f"Coverage data file not found: {data_file}",
        )

    report_paths: dict[str, Path] = {}

    terminal_reports: list[str] = []
    for fmt in formats:
        result = await _generate_single_report(working_dir, data_file, fmt)
        if not result.success:
            return result
        if result.report_paths:
            report_paths.update(result.report_paths)
        if result.terminal_report:
            terminal_reports.append(result.terminal_report)

    terminal_report = "\n".join(terminal_reports) if terminal_reports else None

    # Always read the summary from the JSON report. The terminal report rounds
    # its percentage to a whole number, so scraping it made the fail-under
    # check depend on which report formats happened to be requested: at 79.6%
    # coverage a term report says 80% and --coverage-fail-under 80 passed.
    summary = await _get_coverage_summary(working_dir, data_file)

    # Check fail-under threshold
    if fail_under is not None:
        if summary is None:
            return CoverageResult(
                success=False,
                report_paths=report_paths,
                terminal_report=terminal_report,
                error=(
                    "Could not read coverage totals, so the "
                    f"--coverage-fail-under {fail_under} threshold cannot be checked"
                ),
                data_file=data_file,
            )
        if summary.percent_covered < fail_under:
            return CoverageResult(
                success=False,
                summary=summary,
                report_paths=report_paths,
                terminal_report=terminal_report,
                error=f"Coverage {summary.percent_covered:.1f}% is below threshold {fail_under}%",
                data_file=data_file,
            )

    return CoverageResult(
        success=True,
        summary=summary,
        report_paths=report_paths,
        terminal_report=terminal_report,
        data_file=data_file,
    )


async def _generate_single_report(
    working_dir: Path,
    data_file: Path,
    fmt: str,
) -> CoverageResult:
    """Generate a single coverage report.

    The fail-under threshold is checked by the caller against exact totals,
    not here against a rendered report.

    Args:
        working_dir: Project working directory
        data_file: Path to coverage data file
        fmt: Report format

    Returns:
        CoverageResult with report path
    """
    coverage_dir = ensure_coverage_dir(working_dir)
    report_paths: dict[str, Path] = {}

    cmd = ["coverage"]

    if fmt in ("term", "term-missing"):
        cmd.append("report")
        if fmt == "term-missing":
            cmd.append("--show-missing")
    elif fmt == "html":
        cmd.append("html")
        html_dir = coverage_dir / "htmlcov"
        cmd.extend(["--directory", str(html_dir)])
        report_paths["html"] = html_dir / "index.html"
    elif fmt == "xml":
        cmd.append("xml")
        xml_path = coverage_dir / "coverage.xml"
        cmd.extend(["-o", str(xml_path)])
        report_paths["xml"] = xml_path
    elif fmt == "json":
        cmd.append("json")
        json_path = coverage_dir / "coverage.json"
        cmd.extend(["-o", str(json_path)])
        report_paths["json"] = json_path
    elif fmt == "lcov":
        cmd.append("lcov")
        lcov_path = coverage_dir / "coverage.lcov"
        cmd.extend(["-o", str(lcov_path)])
        report_paths["lcov"] = lcov_path
    else:
        return CoverageResult(
            success=False,
            error=f"Unknown coverage format: {fmt}",
        )

    cmd.extend([f"--data-file={data_file}"])

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=working_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()

        if proc.returncode not in (0, THRESHOLD_NOT_MET):
            error_msg = stderr.decode() if stderr else stdout.decode()
            return CoverageResult(
                success=False,
                error=f"Failed to generate {fmt} report: {error_msg}",
            )

        # term/term-missing print to stdout and produce no file, so the
        # captured output is the whole report. Dropping it made both formats
        # no-ops -- and made them indistinguishable from each other, which
        # is the entire difference term-missing exists for.
        return CoverageResult(
            success=True,
            report_paths=report_paths,
            terminal_report=stdout.decode() if fmt in ("term", "term-missing") else None,
        )

    except FileNotFoundError:
        return CoverageResult(
            success=False,
            error="coverage command not found. Install with: pip install coverage",
        )


def _leading_json(text: str) -> dict[str, Any] | None:
    """The JSON object at the start of ``text``, ignoring anything after it.

    ``coverage json -o -`` writes the payload to stdout and then, when the
    project's own ``fail_under`` is not met, appends its ``Coverage failure:
    ...`` line to the same stream. ``json.loads`` rejects the whole thing
    over that trailing line, which is how an unmet project threshold used to
    make testudos' own threshold unevaluable.
    """
    try:
        data, _ = json.JSONDecoder().raw_decode(text.lstrip())
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


async def _get_coverage_summary(working_dir: Path, data_file: Path) -> CoverageSummary | None:
    """Get coverage summary from a data file.

    Args:
        working_dir: Project working directory
        data_file: Path to coverage data file

    Returns:
        CoverageSummary or None if failed
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "coverage",
            "json",
            f"--data-file={data_file}",
            "-o",
            "-",  # Output to stdout
            cwd=working_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()

        # Exit 2 is "the report was written, the project's own fail_under was
        # not met" -- the totals are in the payload either way.
        if proc.returncode not in (0, THRESHOLD_NOT_MET):
            return None

        data = _leading_json(stdout.decode())
        if data is None:
            return None
        totals = data.get("totals", {})

        # The per-file missing lines are already in this payload, so the
        # field that documented them stops being one nothing ever assigned.
        missing_lines: dict[str, list[int]] = {}
        files = data.get("files")
        if isinstance(files, dict):
            for name, entry in files.items():
                if not isinstance(entry, dict):
                    continue
                missing = entry.get("missing_lines")
                if isinstance(missing, list) and missing:
                    missing_lines[name] = [line for line in missing if isinstance(line, int)]

        return CoverageSummary(
            covered_lines=totals.get("covered_lines", 0),
            total_lines=totals.get("num_statements", 0),
            percent_covered=totals.get("percent_covered", 0.0),
            covered_branches=totals.get("covered_branches"),
            total_branches=totals.get("num_branches"),
            missing_lines=missing_lines,
        )

    except FileNotFoundError:
        return None


def clear_coverage_data(working_dir: Path, versions: Iterable[str]) -> None:
    """Delete the data files a coverage run is about to write.

    ``coverage run --data-file=X`` only truncates ``X`` for a version that
    actually executes. A version that fail-fast skipped, or that was killed
    by the timeout, therefore leaves the *previous* run's file in place, and
    the reporting step -- which selects data files by existence -- folds it
    into this run's totals. A ``--coverage-fail-under`` gate then passes on
    numbers that are a run old.

    Clearing every planned version up front makes existence mean "this run
    measured it". The combined file goes too: it is this run's output as
    much as the per-version files are, and a stale one would otherwise be
    picked up by ``testudos coverage report``.

    Args:
        working_dir: Project working directory
        versions: The Python versions this run intends to measure
    """
    for version in versions:
        get_coverage_data_path(working_dir, version).unlink(missing_ok=True)
    get_combined_coverage_path(working_dir).unlink(missing_ok=True)


def clean_coverage_data(working_dir: Path) -> None:
    """Remove all coverage data files.

    Args:
        working_dir: Project working directory
    """
    coverage_dir = working_dir / COVERAGE_DIR
    if coverage_dir.exists():
        shutil.rmtree(coverage_dir)


def coverage_data_version(data_file: Path) -> str:
    """The Python version a per-version data file holds coverage for."""
    return data_file.name.removeprefix(".coverage.")


def list_coverage_data_files(working_dir: Path) -> list[Path]:
    """List version-specific coverage data files, oldest Python version first.

    Sorted by version rather than by name: a plain sort on the filename puts
    "3.10" before "3.9", and would put "3.14rc1" wherever the string happens
    to fall. ``version_sort_key`` is the project's one answer to that.

    Args:
        working_dir: Project working directory

    Returns:
        List of coverage data file paths, in Python version order
    """
    coverage_dir = working_dir / COVERAGE_DIR
    if not coverage_dir.exists():
        return []

    # Match .coverage.X.Y pattern (version-specific files)
    files = [
        f for f in coverage_dir.glob(".coverage.*") if re.match(r"\.coverage\.\d+\.\d+", f.name)
    ]
    return sorted(files, key=lambda f: version_sort_key(coverage_data_version(f)))
