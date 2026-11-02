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
import configparser
import io
import json
import os
import re
import shutil
import sys
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from testudos.python_version import version_sort_key
from testudos.tools import tool_version

# Default directory for coverage data storage
COVERAGE_DIR = ".testudos/coverage"

# coverage's exit code for "the report was written, but the total is below
# the fail_under configured in the *project's* own coverage settings". It is
# not a generation failure: the report exists, and testudos' own
# --coverage-fail-under is the threshold testudos judges a run by.
THRESHOLD_NOT_MET = 2

# What to tell someone whose machine has no coverage testudos can run. The
# extra is the documented way to get one, and it is what coverage_command()
# finds; a bare `pip install coverage` only helps if it lands on PATH.
COVERAGE_MISSING_MESSAGE = (
    "coverage not found. Install testudos with the coverage extra: "
    "uv tool install 'testudos[coverage]' (or pip install 'testudos[coverage]')"
)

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


def _str_list(value: object) -> list[str]:
    """The strings in ``value`` if it is a list, else nothing."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str)]


def _table(parent: object, *keys: str) -> dict[str, object]:
    """Walk a chain of TOML tables, returning {} the moment one is missing."""
    current = parent
    for key in keys:
        if not isinstance(current, dict):
            return {}
        current = current.get(key, {})
    return current if isinstance(current, dict) else {}


def _hatch_packages(tool: dict[str, object]) -> list[str]:
    """Hatchling's declared packages, from the wheel target or the global table.

    ``[tool.hatch.build] packages`` applies to every target, so a project
    that sets it there and nothing under ``targets.wheel`` was invisible.
    """
    declared = _str_list(_table(tool, "hatch", "build", "targets", "wheel").get("packages"))
    return declared + _str_list(_table(tool, "hatch", "build").get("packages"))


def _setuptools_packages(tool: dict[str, object]) -> list[str]:
    """Setuptools' declared packages, find-directories and single modules."""
    setuptools = _table(tool, "setuptools")
    found = _str_list(setuptools.get("packages"))
    if not found:
        found += _str_list(_table(setuptools, "packages", "find").get("where"))
    # A py-modules entry is a module name: "mymod" is the file mymod.py.
    # coverage --source takes the importable name, so it is recorded as-is
    # and _source_exists() is what knows to look for the .py.
    return found + _str_list(setuptools.get("py-modules"))


def _poetry_packages(tool: dict[str, object]) -> list[str]:
    """Poetry's ``packages = [{include = "mypkg", from = "lib"}]``."""
    found: list[str] = []
    packages = _table(tool, "poetry").get("packages")
    if not isinstance(packages, list):
        return found
    for entry in packages:
        if not isinstance(entry, dict):
            continue
        include = entry.get("include")
        if not isinstance(include, str) or "*" in include:
            continue
        source = entry.get("from")
        found.append(f"{source}/{include}" if isinstance(source, str) and source else include)
    return found


def _flit_module(tool: dict[str, object]) -> list[str]:
    """Flit's ``[tool.flit.module] name``."""
    name = _table(tool, "flit", "module").get("name")
    return [name] if isinstance(name, str) and name else []


def _pdm_includes(tool: dict[str, object]) -> list[str]:
    """PDM's ``[tool.pdm.build] includes``, minus the glob patterns."""
    return [p for p in _str_list(_table(tool, "pdm", "build").get("includes")) if "*" not in p]


def _declared_packages(pyproject: dict[str, object]) -> list[str]:
    """Package paths a build backend has already been told about.

    A project that spells out where its code lives is the most reliable
    signal there is, so it is consulted before guessing from the layout.
    Every backend the ecosystem actually uses is read: reading only
    hatchling's wheel target and setuptools left Poetry, flit and PDM
    projects falling through to a ``src/`` that does not exist in those
    layouts, which is the exact failure this function exists to prevent.

    The project root is never a source. ``[tool.setuptools.packages.find]
    where = ["."]`` is the documented default, and ``--source=.`` measures
    ``tests/``, ``noxfile.py`` and anything else lying around, diluting the
    total until the threshold means nothing.
    """
    tool = pyproject.get("tool")
    if not isinstance(tool, dict):
        return []

    found = (
        _hatch_packages(tool)
        + _setuptools_packages(tool)
        + _poetry_packages(tool)
        + _flit_module(tool)
        + _pdm_includes(tool)
    )

    seen: set[str] = set()
    unique: list[str] = []
    for entry in found:
        cleaned = entry.strip().rstrip("/")
        if cleaned in ("", ".", "./") or cleaned in seen:
            continue
        seen.add(cleaned)
        unique.append(cleaned)
    return unique


def _source_exists(project_path: Path, source: str) -> bool:
    """Whether a ``--source`` entry names something that is actually there.

    A ``py-modules`` entry is an importable name rather than a path, so
    ``mymod`` is on disk as ``mymod.py``. Checking the bare path alone meant
    such an entry could never survive the existence filter.
    """
    target = project_path / source
    return target.exists() or (target.parent / f"{target.name}.py").exists()


def missing_coverage_sources(project_path: Path, source: list[str] | None) -> list[str]:
    """The ``--source`` entries that do not exist under ``project_path``."""
    return [entry for entry in source or [] if not _source_exists(project_path, entry)]


def _top_level_modules(project_path: Path) -> list[str]:
    """Importable packages and modules sitting at the project root."""
    found: list[str] = []
    for entry in sorted(project_path.iterdir()):
        if entry.name.startswith(".") or entry.name.startswith("_"):
            continue
        if entry.is_dir():
            if entry.name in _NON_SOURCE_DIRS or entry.name.endswith(".egg-info"):
                continue
            # A PEP 420 namespace package has no __init__.py at its root, so
            # requiring one made "myns/sub/__init__.py" invisible and sent
            # detection to a src/ that was not there. A child package is the
            # signal, not any .py file: a directory of loose scripts is not a
            # package, and measuring it would dilute the total.
            if (entry / "__init__.py").exists() or next(
                entry.glob("*/__init__.py"), None
            ) is not None:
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
        declared = [p for p in _declared_packages(pyproject) if _source_exists(project_path, p)]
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


# testudos' own interpreter running coverage. ``-P`` keeps the working
# directory off ``sys.path``: ``-m`` puts it first, and combine and report run
# in the project being tested, so a project with its own ``coverage.py`` or
# ``coverage/`` at the root (coverage.py's own repository, for one) had that
# imported instead.
_INTERPRETER_COVERAGE = (sys.executable, "-P", "-m", "coverage")
_PATH_COVERAGE = ("coverage",)


@lru_cache(maxsize=1)
def _find_coverage() -> tuple[tuple[str, ...], str | None]:
    """The first coverage that runs, and what it said to ``--version``.

    testudos' own interpreter comes first. ``uv tool install
    'testudos[coverage]'`` -- the install the README recommends -- puts
    coverage in the tool's environment and exposes only testudos' own entry
    point, so a bare ``coverage`` looked up on PATH was not found and the
    extra did nothing. ``coverage`` on PATH is the fallback, both for an
    install without the extra and for one whose copy is importable but does
    not run: asking ``find_spec()`` instead only knew the module was there,
    and never tried PATH once it was.

    Cached: every combine, report and summary asks, and the answer cannot
    change while the process lives. Tests reset it with ``cache_clear()``.

    Returns:
        The argv prefix, and its ``--version`` output -- None when neither
        ran, in which case the prefix is the PATH one, for error messages
    """
    for command in (_INTERPRETER_COVERAGE, _PATH_COVERAGE):
        output = tool_version(command)
        if output is not None:
            return command, output
    return _PATH_COVERAGE, None


def coverage_command() -> list[str]:
    """The argv prefix that runs the host's coverage.

    Returns:
        ``[sys.executable, "-P", "-m", "coverage"]`` when testudos' own
        interpreter can run coverage, else ``["coverage"]``
    """
    return list(_find_coverage()[0])


async def _coverage_command_async() -> list[str]:
    """``coverage_command()``, for a coroutine.

    The first call runs the probe, up to two blocking ``--version`` calls of
    up to ``TOOL_CHECK_TIMEOUT`` each. In a thread, so a coverage that hangs
    on the first one stalls only its own caller, not every coroutine on the
    loop -- several reports are generated at once with ``asyncio.gather``.
    """
    return await asyncio.to_thread(coverage_command)


def host_coverage_version() -> str | None:
    """The version of the coverage that ``coverage_command()`` runs, if known.

    Coverage data files carry a schema version, and a newer writer and an
    older reader do not interoperate. The isolated environment used to get
    ``coverage`` unpinned, so it resolved to whatever was newest on PyPI at
    run time, while ``combine`` and ``report`` shell out to the host's copy.
    The first time a machine's pinned coverage fell behind, every project on
    it started failing to combine -- with coverage's own message, which names
    the data file and not the skew.

    Returns:
        A version like "7.13.0", or None if coverage is missing or its output
        cannot be parsed.
    """
    output = _find_coverage()[1]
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
    return _find_coverage()[1] is not None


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


def coverage_data_files(working_dir: Path, version: str) -> list[Path]:
    """Every data file one version's run produced, base name and fragments.

    A project whose own ``[tool.coverage.run] parallel = true`` is set turns
    ``--data-file=X`` into a *base* name: coverage appends a
    machine/pid/random suffix, so nothing is ever written to X itself.
    Testudos looked for X alone, so a run reported "No coverage data files
    found" and exited 1 with the data sitting right there, and the suffixed
    files -- never overwritten -- grew without bound.

    Args:
        working_dir: Project working directory
        version: Python version (e.g., "3.11")

    Returns:
        The files that exist, base name first
    """
    base = get_coverage_data_path(working_dir, version)
    files = [base] if base.exists() else []
    return files + sorted(base.parent.glob(f"{base.name}.*"))


# coverage 7.10 is the first with ``[run] patch = ["subprocess"]``.
_SUBPROCESS_PATCH_VERSION = (7, 10)


@lru_cache(maxsize=1)
def subprocess_measurement_supported() -> bool:
    """Whether a run can measure the processes the suite starts.

    ``coverage run`` measures its own process only, so a suite whose tests run
    in workers -- pytest-xdist above all -- recorded almost nothing: 0% with a
    passing run. coverage's ``patch = ["subprocess"]`` fixes that, but only as
    a config-file setting, so testudos writes one (:func:`write_run_config`).
    Writing it faithfully needs coverage's own config reader, which is here
    when coverage is importable in testudos' interpreter -- the
    ``testudos[coverage]`` install, whose version the environment is pinned
    to. Otherwise the run measures the top process only, as it always did.
    """
    try:
        import coverage
    except ImportError:
        return False
    match = re.match(r"(\d+)\.(\d+)", coverage.__version__)
    return match is not None and (int(match[1]), int(match[2])) >= _SUBPROCESS_PATCH_VERSION


def run_config_path(working_dir: Path) -> Path:
    """Where the config handed to ``coverage run --rcfile`` lives."""
    return working_dir / COVERAGE_DIR / "coveragerc"


def _ini_value(value: object) -> str:
    """One coverage config value, as its INI reader reads it back.

    coverage expands ``$VAR`` in every value it reads, and the values here
    were expanded already, so a literal ``$`` is written as ``$$``.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list | tuple):
        return "".join(f"\n{str(item).replace('$', '$$')}" for item in value)
    return str(value).replace("$", "$$")


def write_run_config(working_dir: Path) -> Path | None:
    """Write the project's coverage config, plus subprocess measurement.

    ``--rcfile`` replaces the project's own configuration rather than adding
    to it, so the project's settings -- omit patterns, exclusions, plugins,
    path remapping -- are read with coverage's own reader, from the files it
    would read in the project, and written back out with ``patch`` extended.
    coverage then hands the merged configuration, ``--data-file``,
    ``--source`` and ``--branch`` included, to every subprocess it starts.

    Args:
        working_dir: Project working directory

    Returns:
        The file written, or None when coverage is not importable here
    """
    if not subprocess_measurement_supported():
        return None
    from coverage.config import CoverageConfig, config_files_to_try
    from coverage.exceptions import CoverageException

    config = CoverageConfig()
    unreadable = None
    try:
        for name, our_file, specified in config_files_to_try(True):
            path = Path(name) if os.path.isabs(name) else working_dir / name
            if config.from_file(str(path), lambda _msg: None, our_file=our_file):
                break
            if specified:
                unreadable = f"{path} could not be read"
                break
    except (CoverageException, OSError, ValueError) as e:
        unreadable = str(e)
    if unreadable is not None:
        # Still written, with subprocess measurement alone: the command names
        # this file, and a missing one fails every version with a message
        # about testudos' file. combine and report read the project's config
        # themselves, and say what is wrong with it in coverage's words.
        config = CoverageConfig()

    defaults = CoverageConfig()
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    for attr, where, *_type in CoverageConfig.CONFIG_FILE_OPTIONS:
        value = getattr(config, attr)
        if attr.startswith("_") or value is None or value == getattr(defaults, attr):
            continue
        section, option = where.split(":")
        if not parser.has_section(section):
            parser.add_section(section)
        parser.set(section, option, _ini_value(value))

    if not parser.has_section("run"):
        parser.add_section("run")
    parser.set("run", "patch", _ini_value([*config.patch, "subprocess"]))
    # The top process of a pytest-xdist run collects nothing -- its workers
    # do -- and coverage warns about that on every run. testudos warns about
    # a run that measured nothing at all, which is the case that matters.
    parser.set(
        "run",
        "disable_warnings",
        _ini_value([*config.disable_warnings, "no-data-collected"]),
    )
    if config.paths:
        parser.add_section("paths")
        for alias, locations in config.paths.items():
            parser.set("paths", alias, _ini_value(locations))
    for plugin, options in config.plugin_options.items():
        if not parser.has_section(plugin):
            parser.add_section(plugin)
        for option, value in options.items():
            parser.set(plugin, option, _ini_value(value))

    buffer = io.StringIO()
    if unreadable is not None:
        buffer.write(f"# The project's coverage config was not used: {unreadable}\n")
    parser.write(buffer)
    target = run_config_path(working_dir)
    ensure_coverage_dir(working_dir)
    target.write_text(
        "# Written by testudos for each coverage run: the project's coverage\n"
        "# configuration, plus subprocess measurement. Edit the project's own.\n"
        + buffer.getvalue()
    )
    return target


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


# What `coverage combine` prints for an input it could not read. It says this
# and carries on, exiting 0, so it is the only signal that a version was
# dropped from the combined data.
_UNCOMBINABLE_PATTERN = re.compile(r"^Couldn't combine data file .+$", re.MULTILINE)


def _uncombinable(output: str) -> list[str]:
    """The inputs ``coverage combine`` reported it could not read.

    Args:
        output: Everything combine wrote, both streams

    Returns:
        One line per skipped input, empty when everything was combined
    """
    return [match.group(0).strip() for match in _UNCOMBINABLE_PATTERN.finditer(output)]


def _with_skew_hint(error: str) -> str:
    """Name the version skew when coverage rejects a data file for it.

    coverage's own message names the data file and the two schema numbers,
    which is not the piece of information needed to fix it: that two
    different coverage versions wrote and read the file.
    """
    if "schema" not in error and "Couldn't use data file" not in error:
        return error
    version = host_coverage_version()
    named = f"coverage {version}" if version else "the host's coverage"
    return (
        f"{error.rstrip()}\n"
        f"This usually means the coverage that wrote the data is a different "
        f"version from the one reading it ({named}). Upgrade the host's "
        f"coverage, or pin one both sides share."
    )


async def run_coverage_combine(
    working_dir: Path,
    data_files: list[Path],
    *,
    target: Path | None = None,
    keep: bool = True,
) -> CoverageResult:
    """Combine multiple coverage data files into one.

    This uses coverage combine to merge data from multiple Python versions.
    The per-version inputs are kept by default: ``coverage combine`` deletes
    what it reads unless told otherwise, which made this callable exactly
    once and threw away the per-version detail the run was collected for.
    ``testudos coverage clean`` is the only thing that removes coverage data.

    Args:
        working_dir: Project working directory
        data_files: List of coverage data files to combine
        target: Where to write the combined data (default: the workspace's
            ``.coverage.combined``). Folding one version's parallel-mode
            fragments back into its own file writes to that file instead.
        keep: Whether to leave the inputs in place. False when the inputs are
            fragments of the file being written, which would otherwise
            accumulate in the coverage directory run after run.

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
    combined_path = target if target is not None else get_combined_coverage_path(working_dir)

    # Remove an existing target, unless it is one of the inputs being folded
    # back into itself.
    if combined_path.exists() and combined_path not in existing_files:
        combined_path.unlink()

    try:
        # Run coverage combine
        proc = await asyncio.create_subprocess_exec(
            *await _coverage_command_async(),
            "combine",
            *(["--keep"] if keep else []),
            f"--data-file={combined_path}",
            *[str(f) for f in existing_files],
            cwd=working_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        # Both streams: combine reports a skipped input on stdout and warns
        # about it on stderr, and a failure with `disable_warnings` set has
        # nothing on stderr at all -- which used to be reported as the
        # entirely uninformative "Unknown error".
        output = "\n".join(part for part in (stdout.decode(), stderr.decode()) if part)

        if proc.returncode != 0:
            reported = output.strip() or "Unknown error"
            return CoverageResult(
                success=False,
                error=f"Failed to combine coverage: {_with_skew_hint(reported)}",
            )

        # `coverage combine` exits 0 when only *some* inputs are unreadable:
        # it names them and moves on. Trusting the exit code alone meant a
        # version silently vanished from the combined report -- and
        # --coverage-fail-under was then checked against the versions that
        # were left, and reported green.
        skipped = _uncombinable(output)
        if skipped:
            reported = "\n".join(skipped)
            return CoverageResult(
                success=False,
                error=f"Failed to combine coverage: {_with_skew_hint(reported)}",
            )

        return CoverageResult(
            success=True,
            data_file=combined_path,
        )

    except FileNotFoundError:
        return CoverageResult(
            success=False,
            error=COVERAGE_MISSING_MESSAGE,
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

    cmd = await _coverage_command_async()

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
            error=COVERAGE_MISSING_MESSAGE,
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
            *await _coverage_command_async(),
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
        # Fragments too: under the project's own parallel mode the run writes
        # suffixed files and never the base name, so deleting only the base
        # would leave the previous run's numbers behind.
        for path in [
            get_coverage_data_path(working_dir, version),
            *coverage_data_files(working_dir, version),
        ]:
            path.unlink(missing_ok=True)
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

    # Match .coverage.X.Y exactly (plus a pre-release suffix like 3.14rc1).
    # Anchored: unanchored, this also matched the machine/pid/random suffixes
    # coverage's parallel mode appends, and coverage_data_version() then
    # yielded "3.11.vm.7140.XPXvIdVx", which version_sort_key sorts last.
    files = [
        f
        for f in coverage_dir.glob(".coverage.*")
        if re.fullmatch(r"\.coverage\.\d+\.\d+(?:(?:a|b|rc)\d+)?", f.name)
    ]
    return sorted(files, key=lambda f: version_sort_key(coverage_data_version(f)))
