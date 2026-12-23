"""Coverage collection and aggregation for testudos.

This module provides functionality for collecting test coverage data
across multiple Python versions and combining them into unified reports.

The coverage workflow:
1. Run tests with coverage for each Python version
2. Store coverage data per version in .testudos/coverage/
3. Combine all coverage data into a single file
4. Generate reports in requested formats
"""

import configparser
import contextlib
import glob
import io
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import takewhile
from pathlib import Path
from typing import NamedTuple

from packaging.utils import canonicalize_name

from testudos.config import read_toml, toml_strings, toml_table
from testudos.process import _Outcome, _run_process_async
from testudos.python_version import InvalidPythonVersionError, PythonVersion, version_sort_key

# Where a run writes inside a project: coverage data, and JUnit reports by
# convention. It ignores itself, as .pytest_cache and .mypy_cache do, so it
# never shows in `git status`, is never committed, and is never a change
# --changed-since sees.
STATE_DIR = ".testudos"

# Default directory for coverage data storage
COVERAGE_DIR = f"{STATE_DIR}/coverage"

_STATE_DIR_GITIGNORE = "# Written by testudos: run output, not source.\n*\n"


def ensure_state_dir(working_dir: Path, *, parents: bool = False) -> Path:
    """Create ``working_dir``'s ``.testudos/``, ignoring itself, and return it.

    The ``.gitignore`` is written once and left alone after that. One that
    cannot be written is not worth failing a run over.

    ``working_dir`` has to exist unless ``parents`` says to create it: a
    package directory deleted during a run raises FileNotFoundError here
    rather than coming back as an empty directory.
    """
    state = working_dir / STATE_DIR
    state.mkdir(parents=parents, exist_ok=True)
    ignore = state / ".gitignore"
    if not ignore.exists():
        with contextlib.suppress(OSError):
            ignore.write_text(_STATE_DIR_GITIGNORE)
    return state


def ignore_state_dir_of(path: Path) -> None:
    """Make the ``.testudos/`` that ``path`` lies under ignore itself, if any.

    For output whose location is the user's choice -- ``--junit-xml``,
    ``--output`` -- and that is usually, but not always, inside it. The
    writer creates the directories on the way, so this may too. Best
    effort: a directory that cannot be created is the writer's to report,
    when it tries to write there.
    """
    for parent in path.absolute().parents:
        if parent.name == STATE_DIR:
            with contextlib.suppress(OSError):
                ensure_state_dir(parent.parent, parents=True)
            return


# Passed to every report command, to switch off the fail_under in the
# project's own coverage settings. Below that threshold coverage writes the
# report and exits 2 -- the code uv exits with when it cannot run coverage at
# all -- so the two could not be told apart. With it off, any non-zero exit is
# a failure. testudos judges a run by its own --coverage-fail-under, against
# the exact totals.
NO_FAIL_UNDER = "--fail-under=0"

# The coverage every run measures with, in each isolated environment, and
# combines and reports with on the host: one version on both sides, since data
# files carry a schema version that a different release may not read.
# TESTUDOS_COVERAGE_VERSION overrides it for the whole run.
DEFAULT_COVERAGE_VERSION = "7.17.0"
COVERAGE_VERSION_ENV = "TESTUDOS_COVERAGE_VERSION"

# What to tell someone whose machine cannot run coverage: uv runs it.
COVERAGE_MISSING_MESSAGE = (
    "uv not found, and coverage runs through it. Install from https://docs.astral.sh/uv/"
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
            write to stdout rather than to a file, so this is the report
            itself, and they have no ``report_paths`` entry. Capped as a
            suite's output is: past 1 MiB the middle rows give way to a
            marker saying how much was left out, and the header and the
            total stay
        error: Error message (if operation failed)
        data_file: Path to the coverage data file
        fail_under: The threshold a run's report was held to, if any
    """

    success: bool
    summary: CoverageSummary | None = None
    report_paths: dict[str, Path] = field(default_factory=dict)
    terminal_report: str | None = None
    error: str | None = None
    data_file: Path | None = None
    fail_under: float | None = None


def _hatch_packages(tool: Mapping[str, object]) -> list[str]:
    """Hatchling's declared packages, from the wheel target or the global table.

    ``[tool.hatch.build] packages`` applies to every target, so a project may
    set it there and nothing under ``targets.wheel``.
    """
    declared = toml_strings(toml_table(tool, "hatch", "build", "targets", "wheel").get("packages"))
    return declared + toml_strings(toml_table(tool, "hatch", "build").get("packages"))


def _setuptools_packages(tool: Mapping[str, object]) -> list[str]:
    """Setuptools' declared packages, find-directories and single modules."""
    setuptools = toml_table(tool, "setuptools")
    found = toml_strings(setuptools.get("packages"))
    if not found:
        found += toml_strings(toml_table(setuptools, "packages", "find").get("where"))
    # A py-modules entry is a module name: "mymod" is the file mymod.py.
    # coverage --source takes the importable name, so it is recorded as-is
    # and _source_exists() is what knows to look for the .py.
    return found + toml_strings(setuptools.get("py-modules"))


def _poetry_packages(tool: Mapping[str, object]) -> list[str]:
    """Poetry's ``packages = [{include = "mypkg", from = "lib"}]``."""
    found: list[str] = []
    packages = toml_table(tool, "poetry").get("packages")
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


def _flit_module(tool: Mapping[str, object]) -> list[str]:
    """Flit's ``[tool.flit.module] name``."""
    name = toml_table(tool, "flit", "module").get("name")
    return [name] if isinstance(name, str) and name else []


def _pdm_includes(tool: Mapping[str, object]) -> list[str]:
    """PDM's ``[tool.pdm.build] includes``, minus the glob patterns."""
    return [
        p for p in toml_strings(toml_table(tool, "pdm", "build").get("includes")) if "*" not in p
    ]


def _declared_packages(pyproject: Mapping[str, object]) -> list[str]:
    """Package paths a build backend has already been told about.

    A project that spells out where its code lives is the most reliable
    signal there is, so it is consulted before guessing from the layout.
    Every backend the ecosystem actually uses is read -- hatchling,
    setuptools, Poetry, flit and PDM -- since a project whose backend is
    skipped falls through to a ``src/`` its layout may not have.

    The project root is never a source. ``[tool.setuptools.packages.find]
    where = ["."]`` is the documented default, and ``--source=.`` measures
    ``tests/``, ``noxfile.py`` and anything else lying around, diluting the
    total until the threshold means nothing.
    """
    tool = toml_table(pyproject, "tool")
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


def _declared_module_file(project_path: Path, source: str) -> Path | None:
    """A setuptools py-module lives under package-dir, by default the project root."""
    setuptools = toml_table(read_toml(project_path / "pyproject.toml"), "tool", "setuptools")
    directory = toml_table(setuptools, "package-dir").get("", ".")
    if isinstance(directory, str) and source in toml_strings(setuptools.get("py-modules")):
        return project_path / directory / f"{source}.py"
    return None


def _source_exists(project_path: Path, source: str) -> bool:
    """Whether a ``--source`` entry names something that is actually there.

    A ``py-modules`` entry is an importable name rather than a path, so
    ``mymod`` is on disk as ``mymod.py``, and the bare path alone would
    never exist.
    """
    module = _declared_module_file(project_path, source) or project_path / f"{source}.py"
    return (project_path / source).exists() or module.is_file()


def missing_coverage_sources(project_path: Path, source: list[str] | None) -> list[str]:
    """The ``source`` entries that do not exist under ``project_path``."""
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
            # A PEP 420 namespace package has no __init__.py at its root, so a
            # child package counts as the signal too. Not any .py file: a
            # directory of loose scripts is not a package, and measuring it
            # would dilute the total.
            if (entry / "__init__.py").exists() or next(
                entry.glob("*/__init__.py"), None
            ) is not None:
                found.append(entry.name)
        elif entry.suffix == ".py" and entry.stem not in _NON_SOURCE_MODULES:
            # coverage --source takes directories or importable names, so a
            # single-module project contributes "mymod", not "mymod.py".
            found.append(entry.stem)
    return found


def holds_python(directory: Path) -> bool:
    """Whether there is any Python file in a directory, at any depth."""
    return next(directory.rglob("*.py"), None) is not None


def _project_name(project_path: Path) -> str:
    pyproject = read_toml(project_path / "pyproject.toml")
    name = toml_table(pyproject, "project").get("name")
    if not isinstance(name, str):
        name = toml_table(pyproject, "tool", "poetry").get("name")
    return name if isinstance(name, str) else ""


def own_package(project_path: Path, directory: Path) -> str | None:
    """The package or module in ``directory`` that the project's name says it builds.

    What a build backend looks for when it is told nothing: ``my_pkg/`` or
    ``my_pkg.py`` for ``my-pkg``, and ``ns/pkg/`` for ``ns.pkg``. A directory
    without an ``__init__.py`` is not one: it never hides the installed
    package, since Python takes a regular package over a namespace one.

    Returns:
        The coverage ``source`` entry for it, relative to ``directory``, or
        None when it is not there
    """
    name = _project_name(project_path)
    if not name:
        return None
    dotted = Path(*name.split("."))
    if (directory / dotted / "__init__.py").is_file():
        return dotted.as_posix()
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return None
    for entry in entries:
        if canonicalize_name(entry.stem) == canonicalize_name(name) and (
            entry.suffix == ".py" or (entry / "__init__.py").is_file()
        ):
            return entry.stem
    return None


def detect_coverage_source(project_path: Path) -> list[str]:
    """What the project's layout says the code under test is.

    What is measured when neither testudos nor the project's own coverage
    config chooses (:func:`_measuring`). Read rather than assumed, since a
    source that holds none of the project's code measures nothing at all --
    coverage collects no data and every report fails without naming the
    source:

    1. what the build backend has been told the packages are
    2. ``src/``, if there is Python in it, and the project's own package at
       the root (:func:`own_package`) when ``src/`` does not hold it: that
       ``src/`` may be a script beside a flat layout, or packages beside a
       launcher, and only measuring both misses neither
    3. the importable packages and modules at the project root
    4. a ``src/`` without Python, when there is nothing else

    Args:
        project_path: The package directory being tested

    Returns:
        Coverage ``source`` entries, each of which exists; empty when none of
        those turn anything up
    """
    pyproject = read_toml(project_path / "pyproject.toml")
    declared = [p for p in _declared_packages(pyproject) if _source_exists(project_path, p)]
    if declared:
        return declared

    src = project_path / "src"
    if src.is_dir() and holds_python(src):
        at_root = (
            None if own_package(project_path, src) else own_package(project_path, project_path)
        )
        return [at_root, "src"] if at_root else ["src"]

    try:
        modules = _top_level_modules(project_path)
    except OSError:
        modules = []
    return modules or (["src"] if src.is_dir() else [])


def coverage_version() -> str:
    """The coverage version this run measures, combines and reports with."""
    return os.environ.get(COVERAGE_VERSION_ENV, "").strip() or DEFAULT_COVERAGE_VERSION


def coverage_requirement() -> list[str]:
    """The ``uv run`` options that install this run's coverage.

    Every command that installs coverage -- each test environment, and the
    host's -- takes them. ``--exclude-newer-package coverage=false`` lifts,
    for coverage alone, any ``exclude-newer`` cutoff uv's configuration sets
    (``[tool.uv]``, ``UV_EXCLUDE_NEWER``, uv.toml): a cutoff older than the
    pin's upload leaves ``coverage==V`` nothing to resolve to. That changes
    nothing else: the requirement is an exact pin, and in a test environment
    it shadows whatever coverage the project's own dependencies resolve to.
    """
    return [
        "--exclude-newer-package",
        "coverage=false",
        "--with",
        f"coverage=={coverage_version()}",
    ]


def _host_uv_run(python: str | None) -> list[str]:
    """The ``uv run`` prefix of host-side coverage, up to the command.

    ``uv run --no-project`` rather than ``uv tool run``: uv's tool commands
    ignore a project's ``[tool.uv]`` and ``[[tool.uv.index]]``, so coverage
    would come from PyPI while the environments installed from the project's
    index. This form discovers configuration from the working directory, as
    the environment builds do, so coverage comes from where the environments'
    did -- a private index, where PyPI is out of reach.

    ``--python`` is ``python`` when given (see :func:`reporting_python`), and
    otherwise testudos' own interpreter, which coverage supports since
    testudos does. Left to uv, the interpreter would come from the project's
    ``.python-version``, its ``.venv`` or ``UV_PYTHON`` -- the project's
    choice, which can be a Python no coverage release supports. uv takes an
    explicit path under ``UV_PYTHON_PREFERENCE=only-managed`` too. An
    embedded interpreter can leave ``sys.executable`` empty, and then the
    choice is uv's.
    """
    interpreter = python or sys.executable
    return [
        "uv",
        "run",
        "--quiet",
        "--no-project",
        *(["--python", interpreter] if interpreter else []),
        *coverage_requirement(),
    ]


class CoverageCommand(NamedTuple):
    """The coverage to run, and the environment to run it in.

    ``env`` None is testudos' own. One run in a version's environment
    (``plan.host_coverage_command()``) can carry another: it imports the
    project's coverage plugins, which are project code.
    """

    argv: list[str]
    env: dict[str, str] | None = None


def coverage_command(python: str | None = None) -> list[str]:
    """The argv prefix that runs coverage on the host, through uv.

    testudos requires uv already, so coverage needs no install of its own --
    no extra, no copy on PATH -- and is always the version the environments
    wrote their data with. A console script, so a project with its own
    ``coverage/`` at the root, where combine and report run, cannot shadow it.

    Args:
        python: The interpreter to run it on, as ``--python`` takes it;
            testudos' own when None
    """
    return [*_host_uv_run(python), "coverage"]


def coverage_python() -> list[str]:
    """The argv prefix of testudos' Python with that coverage importable.

    ``-I`` keeps the working directory and the user's site off its path.
    """
    return [*_host_uv_run(None), "python", "-I"]


def reporting_python(versions: Iterable[str]) -> str | None:
    """The interpreter a run's reports are rendered on: the newest it measured.

    Rendering parses the measured source, so it needs a Python that reads the
    newest syntax the project uses, and testudos' own may be older: coverage
    on 3.11 cannot parse a ``type`` statement. The newest version that wrote
    data reads anything the project supports, and is installed, since its
    tests ran there under coverage. CPython over PyPy, whose language trails
    CPython's; a free-threaded build only when no other build of its cycle
    measured anything.

    Args:
        versions: The versions that wrote coverage data, as the run asked uv
            for them

    Returns:
        One of ``versions``, as written, or None when there are none
    """

    def preference(version: str) -> tuple[int, ...]:
        implementation, major, minor, final, pre, pre_num, freethreaded = version_sort_key(version)
        return (-implementation, major, minor, final, pre, pre_num, -freethreaded)

    return max(versions, key=preference, default=None)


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
    ensure_state_dir(working_dir)
    coverage_dir = working_dir / COVERAGE_DIR
    coverage_dir.mkdir(exist_ok=True)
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
    machine/pid/random suffix, so nothing is ever written to X itself. Both
    have to be found: the base name alone reports no data with the data
    sitting right there, and suffixed files nobody clears grow without bound.

    Each file is one version's (:func:`_data_file_owner`): ``3.12.14`` is a
    request of its own, so its data and fragments are not ``3.12``'s.

    Args:
        working_dir: Project working directory
        version: Python version (e.g., "3.11")

    Returns:
        The files that exist, base name first
    """
    base = get_coverage_data_path(working_dir, version)
    owned = [f for f in base.parent.glob(".coverage.*") if _data_file_owner(f) == version]
    return sorted(owned, key=lambda f: (f != base, f))


# The suffix coverage gives a parallel-mode fragment: host, pid, a random part
# and, in some versions, a hash. A host can be all digits, as a container's hex
# id can, so the suffix is read from the end: `.coverage.3.12.4071.pid9.XAbCdEfx`
# is 3.12's from host 4071, not 3.12.4071's.
_FRAGMENT_SUFFIX = re.compile(r"\.[^.]+\.(?:pid)?\d+\.[^.]+(?:\.H\w+h)?$")


def _data_file_owner(path: Path) -> str | None:
    """The version whose run wrote a data file, or None when none did.

    The whole name when that is a version request. Else, with a fragment's
    suffix off, the longest request the rest starts with: coverage before 7.14
    puts a host's dots in the name as they are.
    """
    name = coverage_data_version(path)
    if _is_version_request(name):
        return name
    name = _FRAGMENT_SUFFIX.sub("", name)
    while name and not _is_version_request(name):
        name = name.rpartition(".")[0]
    return name or None


def run_config_path(working_dir: Path) -> Path:
    """Where the config handed to ``coverage run --rcfile`` lives."""
    return working_dir / COVERAGE_DIR / "coveragerc"


# How long writing the rcfile may take: the first run downloads coverage.
RCFILE_TIMEOUT = 300.0

_RCFILE_HEADER = (
    "# Written by testudos for each coverage run: the project's coverage\n"
    "# configuration, plus subprocess measurement. Edit the project's own.\n"
)


# How the rcfile names its installed-package aliases, which reporting looks for.
INSTALLED_ALIAS = "testudos_installed_"

# The [run] settings that choose what coverage measures: source, source_pkgs and
# source_dirs, measured together, or include when none of them is set.
_SELECTION = ("source", "source_pkgs", "source_dirs", "include")


def installed_sources(working_dir: Path, sources: list[str]) -> tuple[list[str], list[str]]:
    """What to measure, and where it lives, when the installed package is tested.

    With ``--no-editable`` the code runs from site-packages, so a source given
    as a directory measures nothing: coverage is given the packages' import
    names instead, and their parent directories become the roots reports are
    mapped back to.

    Args:
        working_dir: The project
        sources: Coverage sources as testudos chose them -- package
            directories (``src/pkg``), a root holding packages (``src``),
            modules (``mod.py``), or import names

    Returns:
        The import names, and the source roots
    """
    names: list[str] = []
    roots: list[str] = []
    # A dotted project can select its package (ns/pkg) or the namespace
    # containing it (ns). Both are imported relative to the project root.
    dotted = Path(*_project_name(working_dir).split("."))
    namespace = len(dotted.parts) > 1 and (working_dir / dotted / "__init__.py").is_file()
    for source in sources:
        relative = Path(source)
        path = (working_dir / relative).resolve()
        if namespace and relative.parts and dotted.is_relative_to(relative):
            found, root = [".".join(relative.parts)], working_dir
        elif path.is_file() and path.suffix == ".py":
            found, root = [path.stem], path.parent
        elif path.is_dir() and (path / "__init__.py").exists():
            found, root = [path.name], path.parent
        elif path.is_dir():
            found = sorted(
                child.stem if child.is_file() else child.name
                for child in path.iterdir()
                if (child.is_dir() and (child / "__init__.py").exists())
                or (child.is_file() and child.suffix == ".py")
            )
            root = path
        elif (module := _declared_module_file(working_dir, source)) and module.is_file():
            found, root = [module.stem], module.resolve().parent
        else:
            # An import name may also name a launcher at the project root.
            # Prefer a matching src package or module over that launcher.
            src = working_dir / "src"
            found, root = [source], src if src.is_dir() else working_dir
            if (working_dir / f"{source}.py").is_file() and not (
                (src / source / "__init__.py").is_file() or (src / f"{source}.py").is_file()
            ):
                found, root = [path.name], path.parent
        names += [name for name in found if name not in names]
        if str(root) not in roots:
            roots.append(str(root))
    return names, roots


def installed_paths_rcfile(working_dir: Path) -> Path | None:
    """The run's rcfile, when it maps an installed package back to the source tree.

    Data measured from site-packages has to be combined through it before a
    report can find the files.
    """
    path = run_config_path(working_dir)
    try:
        return path if INSTALLED_ALIAS in path.read_text() else None
    except OSError:
        return None


# How the rcfile says the project's own configuration is not in it, whether
# the reader could not run or the project's config would not read:
# _rcfile.UNREAD_CONFIG writes the same line. The reason follows on that line,
# whitespace collapsed, since a line after the comment would be read as INI.
_UNREAD_CONFIG = "# The project's coverage config was not used: "


def run_config_problem(working_dir: Path) -> str | None:
    """Why the run's rcfile lacks the project's coverage configuration, if it does.

    The run then measured testudos' own source or the detected layout, with
    subprocess measurement: the project's ``plugins``, ``concurrency`` and
    the rest were not applied. The reason is in the file, as a comment;
    this is how the CLI finds it to say so.
    """
    try:
        text = run_config_path(working_dir).read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith(_UNREAD_CONFIG):
            return line[len(_UNREAD_CONFIG) :].strip() or "no reason given"
    return None


def run_config_plugins(working_dir: Path) -> list[str]:
    """The coverage plugins the run's rcfile names: the project's own ``[run] plugins``.

    coverage imports them for every command, combine and report included,
    and they are installed in the project's environments, not beside the
    host's coverage. So when there are any, the host's commands run in a
    version's environment (``plan.host_coverage_command()``).
    """
    return _ini_list(_run_config(working_dir).get("run", "plugins", fallback=""))


def run_config_fail_under(working_dir: Path) -> float | None:
    """The project's own ``[report] fail_under``, as the run's rcfile carries it.

    The threshold a run applies when testudos is given none of its own.
    coverage itself is always told ``--fail-under=0`` (:data:`NO_FAIL_UNDER`),
    so without this a project that gates on its coverage configuration would
    stop being gated. None when it sets none, or zero.
    """
    try:
        return _run_config(working_dir).getfloat("report", "fail_under", fallback=None) or None
    except ValueError:
        return None


def _run_config(working_dir: Path) -> configparser.RawConfigParser:
    """The run's rcfile, parsed; empty when there is none or it does not read."""
    parser = configparser.RawConfigParser()
    try:
        parser.read_string(run_config_path(working_dir).read_text())
    except (OSError, configparser.Error):
        return configparser.RawConfigParser()
    return parser


def _ini_list(value: str) -> list[str]:
    """A list setting's entries, as coverage reads them from an rcfile.

    Split on lines and commas, as coverage splits an INI list; ``$$`` is a
    literal ``$``.
    """
    return [
        entry.strip().replace("$$", "$")
        for line in value.splitlines()
        for entry in line.split(",")
        if entry.strip()
    ]


def _ini_entries(entries: Iterable[str]) -> str:
    """Entries as an rcfile list, one to a line, with ``$`` escaped."""
    return "".join(f"\n{entry.replace('$', '$$')}" for entry in entries)


def _layout_packages(working_dir: Path, layout: list[str]) -> list[tuple[str, Path]]:
    """The packages of ``layout`` (:func:`installed_sources`): import name, and its root."""
    packages = []
    for entry in layout:
        names, roots = installed_sources(working_dir, [entry])
        packages += [(name, Path(roots[0])) for name in names]
    return packages


def _installed_copies(
    working_dir: Path, chosen: dict[str, list[str]], layout: list[str]
) -> tuple[list[str], list[str]]:
    """What measures the installed copies of what the chosen tree paths name.

    With ``--no-editable`` the code runs from site-packages, so a directory or
    an ``include`` pattern in the source tree measures none of it. Each is
    matched against the packages of ``layout``:

    - a directory ``source`` or ``source_dirs`` names that holds a package
      (``.``, ``src``, ``src/pkg``) gives its import name, one inside a
      package (``src/pkg/sub``) its dotted name, and one beside them
      (``tests/``, run from the tree) nothing;
    - an ``include`` pattern inside a package (``src/pkg/*``) gives the same
      pattern under ``*/site-packages/``; one that names no package
      (``src/*``) nothing, since it would take in every installed
      distribution.

    Returns:
        Import names to measure, and ``include`` patterns to add
    """
    packages = _layout_packages(working_dir, layout)
    names: list[str] = []
    for entry in [*chosen.get("source", []), *chosen.get("source_dirs", [])]:
        directory = (working_dir / entry).resolve()
        if not directory.is_dir():
            continue
        for name, root in packages:
            location = root.joinpath(*name.split("."))
            if location == directory or directory in location.parents:
                names.append(name)
            elif location in directory.parents:
                names.append(".".join([name, *directory.relative_to(location).parts]))
    patterns: list[str] = []
    for pattern in chosen.get("include", []):
        path = working_dir.resolve() / pattern
        for name, root in packages:
            if path.is_relative_to(root.joinpath(*name.split("."))):
                patterns.append(f"*/site-packages/{path.relative_to(root).as_posix()}")
    return list(dict.fromkeys(names)), list(dict.fromkeys(patterns))


def _measuring(body: str, working_dir: Path, source: list[str] | None, installed: bool) -> str:
    """The rcfile ``body`` with what to measure settled.

    ``body`` is the project's coverage config as coverage's own reader read
    it (``_rcfile.py``): the same files, in the same order, as ``coverage
    run``, so whether the project chooses what to measure is coverage's
    answer, not a second reading of its files.

    1. ``source``, testudos' own (``--coverage-source``, ``coverage-source``
       in ``[tool.testudos]``), replaces the project's choice entirely --
       ``source``, ``source_pkgs``, ``source_dirs`` and ``include`` -- since
       coverage measures ``source_pkgs`` and ``source_dirs`` beside any
       ``source``, and ignores ``include`` once one is set.
    2. Else the project's choice stands, as coverage read it.
    3. Else the layout (:func:`detect_coverage_source`); with nothing there,
       coverage's own default, everything run outside the standard library
       and installed packages.

    With ``installed`` (``--no-editable``) the code runs from a temporary
    environment's site-packages, which is gone by the time reports are made:
    the installed copies of what the chosen tree paths name are measured too
    (:func:`_installed_copies`), and each root holding the layout's packages
    gets a ``[paths]`` alias mapping ``*/site-packages/`` back to it, applied
    when the data is combined.

    Raises:
        configparser.Error: ``body`` does not parse
    """
    # configparser drops comments, and the reason a config was not used is one.
    comments = takewhile(lambda line: line.startswith("#"), body.splitlines(keepends=True))
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read_string(body)
    if not parser.has_section("run"):
        parser.add_section("run")
    run = parser["run"]
    chosen = {option: _ini_list(run.get(option, "")) for option in _SELECTION}
    chosen = {option: entries for option, entries in chosen.items() if entries}

    replaced = bool(source) or not chosen
    layout = source or (detect_coverage_source(working_dir) if replaced or installed else [])
    if replaced:
        for option in _SELECTION:
            parser.remove_option("run", option)
        chosen = {"source": layout} if layout else {}
        if layout:
            run["source"] = _ini_entries(layout)

    if installed:
        names, patterns = _installed_copies(working_dir, chosen, layout)
        for option, added in (("source_pkgs", names), ("include", patterns)):
            entries = chosen.get(option, [])
            if any(entry not in entries for entry in added):
                run[option] = _ini_entries(dict.fromkeys([*entries, *added]))
        for index, root in enumerate(installed_sources(working_dir, layout)[1]):
            if not parser.has_section("paths"):
                parser.add_section("paths")
            alias = _ini_entries([root.rstrip("/") + "/", "*/site-packages/"])
            parser.set("paths", f"{INSTALLED_ALIAS}{index}", alias)

    buffer = io.StringIO()
    buffer.writelines(comments)
    parser.write(buffer)
    return buffer.getvalue()


def _rcfile_argv(working_dir: Path) -> list[str]:
    script = Path(__file__).with_name("_rcfile.py")
    return [*coverage_python(), str(script), str(working_dir)]


def _subprocess_measurement_alone(reason: str) -> str:
    """An rcfile without the project's config, saying why on its one comment line."""
    return (
        f"{_UNREAD_CONFIG}{' '.join(reason.split())}\n"
        "[run]\npatch =\n\tsubprocess\ndisable_warnings =\n\tno-data-collected\n"
    )


def _install_rcfile(
    working_dir: Path,
    body: str | None,
    reason: list[str],
    source: list[str] | None = None,
    installed: bool = False,
) -> Path:
    """Write the rcfile: the project's config as read, or subprocess measurement alone.

    Either way it says what to measure (:func:`_measuring`).
    """
    try:
        body = _measuring(
            body or _subprocess_measurement_alone(" ".join(reason)), working_dir, source, installed
        )
    except configparser.Error as e:
        problem = f"the reader's output did not parse: {str(e).splitlines()[0]}"
        body = _measuring(_subprocess_measurement_alone(problem), working_dir, source, installed)
    target = run_config_path(working_dir)
    ensure_coverage_dir(working_dir)
    # Replaced whole, so a version starting meanwhile never reads half a file.
    partial = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    partial.write_text(_RCFILE_HEADER + body)
    os.replace(partial, target)
    return target


async def write_run_config_async(
    working_dir: Path,
    source: list[str] | None = None,
    *,
    installed: bool = False,
    timeout: float = RCFILE_TIMEOUT,
    deadline: float | None = None,
) -> Path:
    """Write the project's coverage config, plus subprocess measurement.

    ``coverage run`` measures its own process only, so a suite whose tests run
    in workers -- pytest-xdist above all -- would record almost nothing.
    coverage's ``patch = ["subprocess"]`` measures them, but only as a
    config-file setting, and ``--rcfile`` replaces the project's config. The
    project's config is read with coverage's own reader, by
    ``testudos/_rcfile.py`` run under the run's coverage, and written back
    with ``patch`` extended. When that cannot run, the file holds subprocess
    measurement alone, and says why. Either way it says what to measure, so
    the command carries no ``--source`` (:func:`_measuring`).

    Awaited because a blocking subprocess in a coroutine serialises every
    package of a workspace behind it and freezes the live display. The script
    runs as a run's commands do (:func:`process._run_process_async`), so a
    timeout or a cancellation (Ctrl-C) stops it and what ``uv run`` started
    under it.

    Args:
        working_dir: Project working directory
        source: testudos' own coverage source, which replaces the project's
            choice; None leaves it to the project's config, then the layout
        installed: The run tests the installed package (``--no-editable``)
        timeout: How long reading the config may take: the first run
            downloads coverage. A run's deadline caps it
        deadline: The run's deadline (``time.monotonic()``), which bounds
            stopping the script too

    Returns:
        The file written
    """
    body: str | None = None
    reason: list[str] = []
    try:
        outcome = await _run_process_async(
            _rcfile_argv(working_dir), working_dir, timeout, deadline=deadline
        )
    except OSError as e:
        # What else the OS refused: a program it would not execute or a
        # directory it would not enter, where nothing started, or a pipe that
        # failed to read, where the script has been stopped.
        reason = [str(e)]
    else:
        failed = _no_answer(outcome, "Reading the project's coverage configuration", timeout)
        if failed is not None:
            reason = [failed]
        elif outcome.returncode == 0:
            body = outcome.stdout
        else:
            reason = (outcome.stderr or "").strip().splitlines()[-1:]
    return _install_rcfile(working_dir, body, reason, source, installed)


# How long one coverage command on the host -- combine, a report -- may take
# before it is stopped. Generous: combining a large suite's data takes
# seconds, and uv resolving coverage from a slow index takes longer still.
# A run's --deadline bounds the whole reporting phase on top of this.
#
# Every one of them runs through process._run_process_async(), as a version's
# setup and tests do: in its own process group, with what it prints captured
# in bounded buffers, so a timeout or a cancellation -- Ctrl-C, the run's
# deadline -- stops it and the interpreter `uv run` started under it, rather
# than leaving them writing to the coverage directory.
COVERAGE_COMMAND_TIMEOUT = 600.0


def _no_answer(outcome: _Outcome, what: str, timeout: float) -> str | None:
    """Why a coverage command gave no answer -- it never started, or ran out of time -- if so.

    A timeout carries the last line the command wrote to stderr: usually uv,
    saying what it was waiting for.
    """
    unstarted = outcome.unstarted(COVERAGE_MISSING_MESSAGE)
    if unstarted is not None or not outcome.timed_out:
        return unstarted
    stopped = f"{what} timed out after {timeout:g}s and was stopped"
    said = (outcome.stderr or "").strip().splitlines()[-1:]
    return f"{stopped}: {said[0]}" if said else stopped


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


# What `coverage combine` prints for an input it could not read. It says so
# and carries on, exiting 0, so this is the only signal that a version was
# dropped from the combined data. Releases word it differently: up to 7.13 a
# "Couldn't combine data file X" line per input; later ones a "Couldn't use
# data file 'X'" warning per input and an "N files errored" tally, which is all
# that is left when warnings are disabled.
_UNCOMBINABLE_PATTERN = re.compile(r"^.*Couldn't (?:combine|use) data file .+$", re.MULTILINE)
_ERRORED_TALLY_PATTERN = re.compile(r"\b(\d+) files? errored\b")


def _uncombinable(output: str) -> list[str]:
    """The inputs ``coverage combine`` reported it could not read.

    Args:
        output: Everything combine wrote, both streams

    Returns:
        One line per skipped input, empty when everything was combined
    """
    lines = list(
        dict.fromkeys(match.group(0).strip() for match in _UNCOMBINABLE_PATTERN.finditer(output))
    )
    if lines:
        return lines
    tally = _ERRORED_TALLY_PATTERN.search(output)
    if tally and int(tally.group(1)) > 0:
        return [f"coverage combine could not read {tally.group(1)} of its inputs"]
    return []


async def run_coverage_combine(
    working_dir: Path,
    data_files: list[Path],
    *,
    target: Path | None = None,
    keep: bool = True,
    rcfile: Path | None = None,
    command: CoverageCommand | None = None,
) -> CoverageResult:
    """Combine multiple coverage data files into one.

    This uses coverage combine to merge data from multiple Python versions.
    The per-version inputs are kept: ``coverage combine`` deletes what it
    reads unless told otherwise, which would make this callable only once and
    lose the per-version detail. ``testudos coverage clean`` is the only thing
    that removes coverage data.

    Args:
        working_dir: Project working directory
        data_files: List of coverage data files to combine
        target: Where to write the combined data (default: the workspace's
            ``.coverage.combined``). Folding one version's parallel-mode
            fragments back into its own file writes to that file instead.
        keep: Whether to leave the inputs in place. False when the inputs are
            fragments of the file being written, which would otherwise
            accumulate in the coverage directory run after run.
        rcfile: A config to combine with, for its ``[paths]`` remapping (see
            :func:`installed_paths_rcfile`); the project's own otherwise
        command: The coverage to run, when it has to be the project's
            environment's (see :func:`run_config_plugins`);
            :func:`coverage_command` otherwise

    Returns:
        CoverageResult with the combined data file path
    """
    if not data_files:
        return CoverageResult(
            success=False,
            error="No coverage data files to combine",
        )

    existing_files = [f for f in data_files if f.exists()]
    if not existing_files:
        return CoverageResult(
            success=False,
            error="No coverage data files found. Did tests run with coverage?",
        )

    ensure_coverage_dir(working_dir)
    combined_path = target if target is not None else get_combined_coverage_path(working_dir)
    # Folding a version's fragments back into its own data file: that file is
    # the version's data, and stays whatever happens.
    folding = combined_path in existing_files

    if combined_path.exists() and not folding:
        combined_path.unlink()

    command = command or CoverageCommand(coverage_command())
    failed: str | None = "coverage combine was stopped"
    try:
        outcome = await _run_process_async(
            [
                *command.argv,
                "combine",
                *(["--keep"] if keep else []),
                *([f"--rcfile={rcfile}"] if rcfile is not None else []),
                f"--data-file={combined_path}",
                *[str(f) for f in existing_files],
            ],
            working_dir,
            COVERAGE_COMMAND_TIMEOUT,
            env=command.env,
        )
        failed = _combine_failure(outcome)
    finally:
        # What a failed combine wrote lacks some of the data, and `testudos
        # coverage report` would read it as the whole.
        if failed is not None and not folding:
            combined_path.unlink(missing_ok=True)
    if failed is not None:
        return CoverageResult(success=False, error=failed)
    return CoverageResult(success=True, data_file=combined_path)


def _combine_failure(outcome: _Outcome) -> str | None:
    """Why ``coverage combine`` did not combine every input, or None if it did."""
    failed = _no_answer(outcome, "coverage combine", COVERAGE_COMMAND_TIMEOUT)
    if failed is not None:
        return failed

    # Both streams: combine reports a skipped input on stdout and warns about
    # it on stderr, and a failure with `disable_warnings` set has nothing on
    # stderr at all.
    output = "\n".join(part for part in (outcome.stdout, outcome.stderr) if part)
    if outcome.returncode != 0:
        return f"Failed to combine coverage: {output.strip() or 'Unknown error'}"

    # `coverage combine` exits 0 when only *some* inputs are unreadable: it
    # names them and moves on. Trusting the exit code would let a version
    # vanish from the combined report and --coverage-fail-under judge only
    # the versions that were left.
    skipped = _uncombinable(output)
    if skipped:
        return "Failed to combine coverage: " + "\n".join(skipped)
    return None


async def generate_coverage_report(
    working_dir: Path,
    data_file: Path,
    formats: list[str],
    fail_under: float | None = None,
    *,
    python: str | None = None,
    command: CoverageCommand | None = None,
) -> CoverageResult:
    """Generate coverage reports in specified formats.

    Args:
        working_dir: Project working directory
        data_file: Path to coverage data file
        formats: List of report formats (term, html, xml, json, lcov)
        fail_under: Minimum coverage percentage (optional)
        python: The interpreter to render on, which has to parse the measured
            source (see :func:`reporting_python`); testudos' own when None
        command: The coverage to run instead, when it has to be the project's
            environment's (see :func:`run_config_plugins`)

    Returns:
        CoverageResult with report paths and summary
    """
    # coverage runs in working_dir, and every path it is handed -- the data
    # file, each report's -o -- is one this process also opens: absolute, they
    # are the same file to both.
    working_dir, data_file = working_dir.absolute(), data_file.absolute()
    if not data_file.exists():
        return CoverageResult(
            success=False,
            error=f"Coverage data file not found: {data_file}",
        )

    command = command or CoverageCommand(coverage_command(python))
    report_paths: dict[str, Path] = {}

    terminal_reports: list[str] = []
    with _without_siblings(data_file) as alone:
        for fmt in formats:
            result = await _generate_single_report(working_dir, alone, fmt, command)
            if not result.success:
                return result
            if result.report_paths:
                report_paths.update(result.report_paths)
            if result.terminal_report:
                terminal_reports.append(result.terminal_report)

        terminal_report = "\n".join(terminal_reports) if terminal_reports else None

        # Always read the summary from the JSON report. The terminal report rounds
        # its percentage to a whole number -- 79.6% reads as 80% -- so the
        # fail-under verdict must not depend on which formats were requested. A
        # json report just written is that payload, so it is read, not run again.
        json_report = report_paths.get("json")
        summary = (
            _read_summary(json_report)
            if json_report is not None
            else await _get_coverage_summary(working_dir, alone, command)
        )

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


@contextlib.contextmanager
def _without_siblings(data_file: Path) -> Iterator[Path]:
    """``data_file``, under a name coverage's reports read on its own.

    From 7.15, every reporting command first combines ``<data file>.*`` into
    the data file and deletes them. Beside ``.coverage.3.12`` that is
    ``.coverage.3.12.14``, another version's data. So when there are such
    files, the reports are made from a copy in a directory of its own.
    """
    if next(data_file.parent.glob(f"{glob.escape(data_file.name)}.*"), None) is None:
        yield data_file
        return
    with tempfile.TemporaryDirectory(prefix="report-", dir=data_file.parent) as scratch:
        yield Path(shutil.copy(data_file, scratch))


async def _generate_single_report(
    working_dir: Path,
    data_file: Path,
    fmt: str,
    command: CoverageCommand,
) -> CoverageResult:
    """Generate a single coverage report.

    The fail-under threshold is checked by the caller against exact totals,
    not here against a rendered report. The project's own is switched off
    (:data:`NO_FAIL_UNDER`), so any non-zero exit is a failure.

    Args:
        working_dir: Project working directory
        data_file: Path to coverage data file
        fmt: Report format
        command: The coverage to run (see :func:`coverage_command`)

    Returns:
        CoverageResult with report path
    """
    coverage_dir = ensure_coverage_dir(working_dir)
    report_paths: dict[str, Path] = {}

    cmd = list(command.argv)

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

    cmd.extend([f"--data-file={data_file}", NO_FAIL_UNDER])

    outcome = await _run_process_async(cmd, working_dir, COVERAGE_COMMAND_TIMEOUT, env=command.env)
    failed = _no_answer(outcome, f"The {fmt} report", COVERAGE_COMMAND_TIMEOUT)
    if failed is not None:
        return CoverageResult(success=False, error=failed)

    if outcome.returncode != 0:
        error_msg = outcome.stderr or outcome.stdout or ""
        return CoverageResult(
            success=False,
            error=f"Failed to generate {fmt} report: {error_msg}",
        )

    # term/term-missing print to stdout and produce no file, so the captured
    # output is the whole report: its head and tail, should it run past the
    # capture limit, which keep the header and the total.
    return CoverageResult(
        success=True,
        report_paths=report_paths,
        terminal_report=outcome.stdout if fmt in ("term", "term-missing") else None,
    )


async def _get_coverage_summary(
    working_dir: Path, data_file: Path, command: CoverageCommand
) -> CoverageSummary | None:
    """Get coverage summary from a data file.

    The JSON report is written to a file and read back, not printed: it
    carries every file's lines, so a large project's runs past what a
    command's captured output keeps, and a cut payload does not parse. The
    file goes in the coverage directory, beside the reports, and is gone
    once it is read.

    Args:
        working_dir: Project working directory
        data_file: Path to coverage data file
        command: The coverage to run (see :func:`coverage_command`)

    Returns:
        CoverageSummary or None if failed
    """
    with tempfile.TemporaryDirectory(
        prefix="summary-", dir=ensure_coverage_dir(working_dir)
    ) as scratch:
        report = Path(scratch) / "coverage.json"
        outcome = await _run_process_async(
            [*command.argv, "json", f"--data-file={data_file}", "-o", str(report), NO_FAIL_UNDER],
            working_dir,
            COVERAGE_COMMAND_TIMEOUT,
            env=command.env,
        )
        # Not started, timed out or failed: -1 or coverage's own exit code.
        if outcome.returncode != 0:
            return None
        return _read_summary(report)


def _read_summary(json_report: Path) -> CoverageSummary | None:
    """The summary in a json report coverage has written, or None."""
    try:
        return _summary_from_json(json_report.read_text())
    except (OSError, UnicodeDecodeError):
        return None


def _summary_from_json(text: str) -> CoverageSummary | None:
    """The totals and missing lines in coverage's JSON payload, or None."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    totals = data.get("totals", {})

    # The per-file missing lines are already in this payload.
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


def clear_coverage_data(
    working_dir: Path, versions: Iterable[str], *, others: bool = False
) -> None:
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

    With ``others``, so does the data of every version this run does not
    test: when the run is the project's whole matrix, that is a version
    dropped from it since, where the directory is kept between runs, which
    ``testudos coverage combine`` would fold into this run's numbers. Not
    when the caller picked the versions, since runs made one version at a
    time are meant to be combined.

    Args:
        working_dir: Project working directory
        versions: The Python versions this run intends to measure
        others: Whether to delete other versions' data as well
    """
    left_behind = (
        [
            owner
            for f in (working_dir / COVERAGE_DIR).glob(".coverage.*")
            if (owner := _data_file_owner(f)) is not None
        ]
        if others
        else []
    )
    for version in {*versions, *left_behind}:
        # Fragments too: under the project's own parallel mode the run writes
        # suffixed files and never the base name, so deleting only the base
        # would leave the previous run's numbers behind.
        for path in coverage_data_files(working_dir, version):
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

    files = [
        f for f in coverage_dir.glob(".coverage.*") if _is_version_request(coverage_data_version(f))
    ]
    return sorted(files, key=lambda f: version_sort_key(coverage_data_version(f)))


def _is_version_request(name: str) -> bool:
    """Whether ``name``, a data file's after ``.coverage.``, is a version and nothing more.

    A run names each file after the version as it was asked for, so any
    request ``--python`` takes is one -- ``3.12``, ``3.12.3``, ``3.14rc1``,
    ``3.14t``, ``pypy3.10`` -- and the combined file is not, nor are the
    machine/pid/random suffixes coverage's parallel mode appends
    (``.coverage.3.11.vm.7140.XPXvIdVx``): the request must be the whole rest
    of the name.
    """
    try:
        PythonVersion.request(name)
    except InvalidPythonVersionError:
        return False
    return True
