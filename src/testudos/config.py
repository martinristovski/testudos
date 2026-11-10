"""Configuration loading for testudos.

This module handles loading and validating configuration from pyproject.toml.
Configuration can be specified in [tool.testudos] section.
"""

import copy
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from testudos.python_version import InvalidPythonVersionError, PythonVersion


class ConfigValidationError(ValueError):
    """Raised when configuration validation fails."""

    pass


# Schema definition for [tool.testudos] section
# Each key maps to (expected_type, is_required, description)
CONFIG_SCHEMA: dict[str, tuple[type | tuple[type, ...], bool, str]] = {
    "python-versions": ((list, type(None)), False, "list of version strings like ['3.11', '3.12']"),
    "allow-failure": (
        list,
        False,
        "versions whose failure does not fail the run: versions, 'prerelease' or 'freethreaded'",
    ),
    "include-variants": (
        list,
        False,
        "builds to add to each auto-detected cycle that has one: ['freethreaded']",
    ),
    "include-prerelease": (
        bool,
        False,
        "whether to include pre-release Python versions (alpha/beta/rc) during auto-detection",
    ),
    "offline": (
        bool,
        False,
        "whether to skip the endoflife.date API call and use cached/bundled versions only",
    ),
    "strict-versions": (
        bool,
        False,
        "fail instead of testing the bundled fallback list when no version data is available",
    ),
    "test-command": (str, False, "test command line (e.g., 'pytest' or 'python -m unittest')"),
    "test-args": (list, False, "list of test arguments"),
    "test-dependencies": (
        list,
        False,
        "extra packages to install in each isolated environment (e.g. pytest plugins)",
    ),
    "test-groups": (
        list,
        False,
        "dependency groups ([dependency-groups]) to install in each isolated environment",
    ),
    "test-extras": (
        list,
        False,
        "optional-dependency extras to install in each isolated environment",
    ),
    "locked": (bool, False, "fail when uv.lock is out of date (uv run --locked)"),
    "frozen": (bool, False, "use uv.lock as it is, without checking it (uv run --frozen)"),
    "resolution": (
        (str, type(None)),
        False,
        "which dependency versions to test: locked (uv.lock), highest or lowest-direct",
    ),
    "editable": (
        bool,
        False,
        "install the project editable (the default) rather than as a built wheel",
    ),
    "no-sources": (
        bool,
        False,
        "ignore [tool.uv.sources] and resolve against published metadata (uv --no-sources)",
    ),
    "untested-floor": (
        (str, type(None)),
        False,
        "what to do when requires-python admits versions too old to be tested: "
        "warn, ignore or error",
    ),
    "require-pinned": (
        bool,
        False,
        "refuse to run when a test dependency is resolved outside the lockfile, unpinned",
    ),
    "setup": (
        bool,
        False,
        "whether to install each version's interpreter and environment before its tests",
    ),
    "setup-timeout": (
        (int, float, type(None)),
        False,
        "timeout in seconds for each version's setup (default 900)",
    ),
    "workspace": (
        dict,
        False,
        "a table: 'members' and 'exclude' globs naming the workspace's packages",
    ),
    "changed-since": (
        dict,
        False,
        "a table of --changed-since rules: 'ignore' and 'global', lists of path globs",
    ),
    "junit-xml": (
        (str, type(None)),
        False,
        "directory for a JUnit XML report per Python version (relative to the package)",
    ),
    "parallel": (bool, False, "whether to run tests in parallel"),
    "max-jobs": ((int, type(None)), False, "maximum number of parallel jobs"),
    "max-concurrency": (
        (int, type(None)),
        False,
        "ceiling on uv processes in flight at once across the whole run",
    ),
    # Coverage options
    "coverage": (bool, False, "whether to collect coverage data"),
    "coverage-combine": (bool, False, "whether to combine coverage from all versions"),
    "coverage-report": (list, False, "list of report formats to generate (e.g., ['html', 'xml'])"),
    "coverage-fail-under": (
        (int, float, type(None)),
        False,
        "minimum coverage percentage required",
    ),
    "coverage-source": (list, False, "list of source directories for coverage measurement"),
    "timeout": (
        (int, float, type(None)),
        False,
        "timeout in seconds per Python version test run (0 disables it; default 1800)",
    ),
}

# Which dependency versions a run tests: what uv.lock pins, or a fresh
# resolution at the newest or the lowest versions the project declares.
RESOLUTIONS = ("locked", "highest", "lowest-direct")

# What include-variants may name: builds auto-detection can add to a cycle.
VARIANTS = ("freethreaded",)

# Known valid keys
VALID_KEYS = set(CONFIG_SCHEMA.keys())

# What coverage-report and --coverage-report accept. One set for both, so the
# flag cannot accept a format the configuration rejects.
COVERAGE_REPORT_FORMATS = frozenset({"term", "term-missing", "html", "xml", "json", "lcov"})

# Settings that would only pass a value through to uv, each with uv's own
# spelling: every uv command testudos starts reads uv's configuration from the
# environment, pyproject.toml and uv.toml for itself. One of these keys, or its
# TESTUDOS_* variable, stops the run rather than being ignored: ignored, it
# would send installs to PyPI, or drop a cutoff, without a word.
REMOVED_UV_SETTINGS: dict[str, str] = {
    "default-index": "UV_DEFAULT_INDEX, or a [[tool.uv.index]] with default = true",
    "index": "UV_INDEX (name=url for a named index), or [[tool.uv.index]]",
    "find-links": "UV_FIND_LINKS, or find-links in [tool.uv]",
    "no-index": "no-index = true in [tool.uv] or uv.toml",
    "index-strategy": "UV_INDEX_STRATEGY, or index-strategy in [tool.uv]",
    "exclude-newer": "UV_EXCLUDE_NEWER, or exclude-newer in [tool.uv]",
    "python-preference": "UV_PYTHON_PREFERENCE, or python-preference in [tool.uv]",
}


# Where a key moved into [tool.uv] takes effect. uv reads one file for a
# project: a uv workspace's root, whose members' own [tool.uv] it ignores, and
# otherwise the nearest one going up -- so outside a uv workspace, a member
# with a [tool.uv] table of its own ignores the root's. A variable has no such
# catch.
_WHERE_UV_READS = (
    "uv reads [tool.uv] from a uv workspace's root, else from the first pyproject.toml "
    "with a [tool.uv] table, or uv.toml, up from the package: a member with its own does "
    "not see the root's. UV_* variables reach every package"
)


def _removed(name: str, key: str) -> str:
    return (
        f"{name} was removed: uv reads its own configuration for every command "
        f"testudos runs. Use {REMOVED_UV_SETTINGS[key]}"
    )


# The removed settings that had a ``TESTUDOS_*`` variable; the others were
# options and keys only.
_REMOVED_WITH_VARIABLE = ("default-index", "index", "exclude-newer", "python-preference")


def removed_variables(environ: Mapping[str, str]) -> list[str]:
    """A message for each removed ``TESTUDOS_*`` variable set in ``environ``.

    Empty counts as unset, as it does for every option's variable.
    """
    names = {f"TESTUDOS_{key.upper().replace('-', '_')}": key for key in _REMOVED_WITH_VARIABLE}
    return [_removed(name, key) for name, key in names.items() if environ.get(name, "").strip()]


def _type_names(expected_type: type | tuple[type, ...]) -> str:
    """Render a schema entry's types the way a person would read them."""
    types = expected_type if isinstance(expected_type, tuple) else (expected_type,)
    return " or ".join("null" if t is type(None) else t.__name__ for t in types)


def _testudos_table(data: Mapping[str, Any], path: Path) -> dict[str, Any]:
    """The ``[tool.testudos]`` table of a parsed pyproject.toml.

    Checked for shape: ``testudos = "x"`` under ``[tool]`` is valid TOML,
    and deserves a better error than an AttributeError.
    """
    tool = data.get("tool", {})
    table = tool.get("testudos", {}) if isinstance(tool, dict) else {}
    if not isinstance(table, dict):
        raise ConfigValidationError(
            f"{path}: [tool.testudos] must be a table, got {type(table).__name__}"
        )
    return table


def _has_type(value: object, expected: type | tuple[type, ...]) -> bool:
    """``isinstance`` against a schema entry, without narrowing ``value``.

    The schema is data, so a type checker can narrow ``value`` no further than
    ``object`` -- and every check after the type check needs the config's
    ``Any``. A function returning a plain bool leaves it as it was.
    """
    return isinstance(value, expected)


def validate_config(config: dict[str, Any]) -> list[str]:
    """Validate a testudos configuration dictionary.

    Args:
        config: The [tool.testudos] section from pyproject.toml

    Returns:
        List of warning messages for unknown keys (validation still passes)

    Raises:
        ConfigValidationError: If a configuration value has the wrong type, or
            a key from ``REMOVED_UV_SETTINGS`` is set
    """
    warnings: list[str] = []

    removed = [_removed(f"Configuration '{k}'", k) for k in REMOVED_UV_SETTINGS if k in config]
    if removed:
        raise ConfigValidationError(f"{'; '.join(removed)}. {_WHERE_UV_READS}")

    # Check for unknown keys
    for key in config:
        if key not in VALID_KEYS:
            warnings.append(f"Unknown configuration key: '{key}'")

    # Validate known keys
    for key, (expected_type, is_required, description) in CONFIG_SCHEMA.items():
        if key not in config:
            if is_required:
                raise ConfigValidationError(f"Missing required configuration: '{key}'")
            continue

        value = config[key]

        # Handle None values
        if value is None:
            if isinstance(expected_type, tuple) and type(None) in expected_type:
                continue
            raise ConfigValidationError(
                f"Configuration '{key}' cannot be null. Expected {description}"
            )

        # bool is a subclass of int, so isinstance(True, int) is True and a
        # TOML boolean would pass for a number. The range checks below do not
        # catch it either (True < 1 is False): `timeout = true` would be a
        # one-second timeout that fails a real suite for reasons that look
        # nothing like a config typo.
        expected_types = expected_type if isinstance(expected_type, tuple) else (expected_type,)
        if isinstance(value, bool) and bool not in expected_types:
            raise ConfigValidationError(
                f"Configuration '{key}' has wrong type: expected "
                f"{_type_names(expected_type)}, got bool. Expected {description}"
            )

        # Type check
        if not _has_type(value, expected_type):
            raise ConfigValidationError(
                f"Configuration '{key}' has wrong type: expected "
                f"{_type_names(expected_type)}, got {type(value).__name__}. "
                f"Expected {description}"
            )

        # Additional validation for specific fields
        if key == "python-versions" and value is not None:
            if not all(isinstance(v, str) for v in value):
                raise ConfigValidationError(
                    f"Configuration 'python-versions' must be a list of strings, got {value}"
                )
            # Validate version format
            for v in value:
                if not _is_valid_version_string(v):
                    raise ConfigValidationError(
                        f"Invalid Python version in 'python-versions': '{v}'. "
                        f"Expected format like '3.11' or '3.12'"
                    )

        if key == "test-args" and value is not None:
            if not all(isinstance(v, str) for v in value):
                raise ConfigValidationError(
                    f"Configuration 'test-args' must be a list of strings, got {value}"
                )

        if key == "test-dependencies" and value is not None:
            if not all(isinstance(v, str) for v in value):
                raise ConfigValidationError(
                    f"Configuration 'test-dependencies' must be a list of strings, got {value}"
                )

        if key in ("test-groups", "test-extras") and value is not None:
            if not all(isinstance(v, str) for v in value):
                raise ConfigValidationError(
                    f"Configuration '{key}' must be a list of strings, got {value}"
                )
            for name in value:
                if not is_valid_dependency_name(name):
                    raise ConfigValidationError(
                        f"Invalid name in '{key}': '{name}'. Expected a group or extra "
                        "name like 'test'"
                    )

        if key == "max-jobs" and value is not None:
            if value < 1:
                raise ConfigValidationError(
                    f"Configuration 'max-jobs' must be at least 1, got {value}"
                )

        if key == "max-concurrency" and value is not None:
            if value < 1:
                raise ConfigValidationError(
                    f"Configuration 'max-concurrency' must be at least 1, got {value}"
                )

        if key == "coverage-report" and value is not None:
            if not all(isinstance(v, str) for v in value):
                raise ConfigValidationError(
                    f"Configuration 'coverage-report' must be a list of strings, got {value}"
                )
            for fmt in value:
                if fmt not in COVERAGE_REPORT_FORMATS:
                    raise ConfigValidationError(
                        f"Invalid coverage report format: '{fmt}'. "
                        f"Valid formats are: {', '.join(sorted(COVERAGE_REPORT_FORMATS))}"
                    )

        if key == "coverage-fail-under" and value is not None:
            if value < 0 or value > 100:
                raise ConfigValidationError(
                    f"Configuration 'coverage-fail-under' must be between 0 and 100, got {value}"
                )

        if key == "coverage-source" and value is not None:
            if not all(isinstance(v, str) for v in value):
                raise ConfigValidationError(
                    f"Configuration 'coverage-source' must be a list of strings, got {value}"
                )

        if key == "timeout" and value is not None:
            if value < 0:
                raise ConfigValidationError(
                    f"Configuration 'timeout' must be a positive number, or 0 to disable "
                    f"it, got {value}"
                )

        if key == "setup-timeout" and value is not None:
            if value <= 0:
                raise ConfigValidationError(
                    f"Configuration 'setup-timeout' must be a positive number, got {value}"
                )

        if key == "resolution" and value is not None:
            if value not in RESOLUTIONS:
                raise ConfigValidationError(
                    f"Invalid resolution: '{value}'. Valid values are: {', '.join(RESOLUTIONS)}"
                )

        if key == "untested-floor" and value is not None:
            if value not in ("warn", "ignore", "error"):
                raise ConfigValidationError(
                    f"Invalid untested-floor: '{value}'. Valid values are: warn, ignore, error"
                )

        if key == "changed-since":
            change_rules(value)

        if key == "workspace":
            workspace_table(value)

        if key == "allow-failure" and not all(
            isinstance(v, str)
            and (v in ("prerelease", "freethreaded") or _is_valid_version_string(v))
            for v in value
        ):
            raise ConfigValidationError(
                "Configuration 'allow-failure' must list versions, 'prerelease' or "
                f"'freethreaded', got {value!r}"
            )

        if key == "include-variants":
            unknown = [v for v in value if v not in VARIANTS]
            if unknown or not all(isinstance(v, str) for v in value):
                raise ConfigValidationError(
                    f"Configuration 'include-variants' must list variants from "
                    f"{', '.join(VARIANTS)}, got {value!r}"
                )

    if config.get("locked") and config.get("frozen"):
        raise ConfigValidationError(
            "Configuration 'locked' and 'frozen' cannot both be true: 'locked' checks "
            "uv.lock is up to date, 'frozen' uses it without checking"
        )

    return warnings


# What [tool.testudos.changed-since] may hold: path globs, relative to the
# repository root, for changes that affect no package and changes that affect
# every package.
CHANGE_RULE_KEYS = ("ignore", "global")


def change_rules(table: object) -> dict[str, list[str]]:
    """Validate ``[tool.testudos.changed-since]`` and return its rules.

    Args:
        table: The table as TOML parsed it

    Returns:
        ``{"ignore": [...], "global": [...]}``, each empty when not given

    Raises:
        ConfigValidationError: If the table or a rule has the wrong shape
    """
    if not isinstance(table, dict):
        raise ConfigValidationError(
            f"[tool.testudos.changed-since] must be a table, got {type(table).__name__}"
        )
    unknown = sorted(set(table) - set(CHANGE_RULE_KEYS))
    if unknown:
        raise ConfigValidationError(
            f"Unknown key in [tool.testudos.changed-since]: {', '.join(unknown)}. "
            f"Valid keys are: {', '.join(CHANGE_RULE_KEYS)}"
        )
    rules: dict[str, list[str]] = {}
    for key in CHANGE_RULE_KEYS:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise ConfigValidationError(
                f"[tool.testudos.changed-since] {key} must be a list of path globs, got {value!r}"
            )
        rules[key] = list(value)
    return rules


WORKSPACE_KEYS = ("members", "exclude")


def workspace_table(table: object) -> dict[str, list[str]]:
    """Validate ``[tool.testudos.workspace]`` and return its globs.

    Raises:
        ConfigValidationError: If the table or a list has the wrong shape
    """
    if not isinstance(table, dict):
        raise ConfigValidationError(
            f"[tool.testudos.workspace] must be a table, got {type(table).__name__}"
        )
    unknown = sorted(set(table) - set(WORKSPACE_KEYS))
    if unknown:
        raise ConfigValidationError(
            f"Unknown key in [tool.testudos.workspace]: {', '.join(unknown)}. "
            f"Valid keys are: {', '.join(WORKSPACE_KEYS)}"
        )
    out: dict[str, list[str]] = {}
    for key in WORKSPACE_KEYS:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise ConfigValidationError(
                f"[tool.testudos.workspace] {key} must be a list of path globs, got {value!r}"
            )
        out[key] = list(value)
    return out


# Tables of a workspace root's [tool.testudos] that describe the workspace
# rather than a package, so its members do not inherit them.
_NOT_INHERITED = frozenset({"workspace", "changed-since"})


def file_signature(path: Path) -> tuple[int, int, int]:
    """What tells one version of a file from the next: its inode, mtime and size.

    The inode is what changes when an editor saves by replacing the file
    within one timestamp tick, at the same size.

    Raises:
        OSError: The file cannot be stat'ed
    """
    stat = path.stat()
    return (stat.st_ino, stat.st_mtime_ns, stat.st_size)


# Each TOML file load_toml() has parsed, with the file_signature() it was
# parsed at. Every package in a workspace looks up the root's pyproject.toml,
# and planning any member of a uv workspace reads every member's, so a run
# would otherwise parse the same few files once per package.
_TOML: dict[Path, tuple[tuple[int, int, int], Mapping[str, Any]]] = {}


def load_toml(path: Path) -> Mapping[str, Any]:
    """A TOML file's contents, parsed once per version of the file.

    Only a successful parse is kept: a file that could not be read is read again next
    time, since a chmod or the end of an I/O error changes nothing
    :func:`file_signature` sees. The table is shared by every caller, so it
    must not be modified; copy what you keep.

    Raises:
        OSError: The file cannot be read
        ValueError: It is not UTF-8 TOML (``tomllib.TOMLDecodeError``,
            ``UnicodeDecodeError``)
    """
    signature = file_signature(path)
    cached = _TOML.get(path)
    if cached is not None and cached[0] == signature:
        return cached[1]
    with open(path, "rb") as f:
        data = tomllib.load(f)
    _TOML[path] = (signature, data)
    return data


def read_toml(path: Path) -> Mapping[str, Any]:
    """:func:`load_toml`, or ``{}`` when the file is missing, unreadable or malformed."""
    try:
        return load_toml(path)
    except (OSError, ValueError):
        return {}


def declares_workspace(pyproject: Mapping[str, Any]) -> bool:
    """Whether a pyproject.toml declares a workspace: uv's, or testudos' own."""
    tool = pyproject.get("tool")
    if not isinstance(tool, dict):
        return False
    uv = tool.get("uv")
    testudos = tool.get("testudos")
    return (isinstance(uv, dict) and isinstance(uv.get("workspace"), dict)) or (
        isinstance(testudos, dict) and isinstance(testudos.get("workspace"), dict)
    )


def find_workspace_root(package_dir: Path) -> Path | None:
    """The nearest directory above a package whose pyproject.toml declares a workspace.

    A package inherits that root's ``[tool.testudos]``. Requiring the
    declaration keeps an unrelated pyproject.toml further up -- a home
    directory, an enclosing checkout -- from reaching into the package.
    """
    for directory in package_dir.resolve().parents:
        candidate = directory / "pyproject.toml"
        if declares_workspace(read_toml(candidate)):
            return directory
    return None


# PEP 735 group names and PEP 685 extra names share PEP 508's name rule.
_DEPENDENCY_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")


def is_valid_dependency_name(name: str) -> bool:
    """Whether ``name`` is a valid dependency group or extra name."""
    return bool(_DEPENDENCY_NAME.match(name))


def _is_valid_version_string(version: str) -> bool:
    """Check if a version string is valid.

    Args:
        version: Version string like "3.11", "3.12", or a pre-release like "3.14rc1"

    Returns:
        True if valid, False otherwise
    """
    try:
        PythonVersion.request(version)
        return True
    except InvalidPythonVersionError:
        return False


@dataclass
class TestudosConfig:
    """Configuration for testudos test execution.

    This configuration can be specified in pyproject.toml under [tool.testudos]:

    [tool.testudos]
    python-versions = ["3.11", "3.12", "3.13"]  # Optional: override auto-detection
    include-prerelease = false                   # Include alpha/beta/rc versions (default: false)
    offline = false                               # Skip API call, use cached/bundled versions only
    strict-versions = false                      # Fail rather than test the bundled fallback list
    test-command = "pytest"                      # Test command line (default: pytest)
    test-args = ["-v", "--tb=short"]            # Additional arguments for test command
    test-dependencies = ["pytest-asyncio"]      # Extra packages for the isolated environments
    test-groups = ["test"]                       # [dependency-groups] to install (uv --group)
    test-extras = ["test"]                       # Extras to install (uv --extra)
    locked = false                               # Fail if uv.lock is stale (uv --locked)
    frozen = false                               # Use uv.lock unchecked (uv --frozen)
    require-pinned = false                       # Refuse unpinned --with requirements
    untested-floor = "warn"                      # requires-python admitting EOL versions
    resolution = "locked"                        # or highest / lowest-direct, outside uv.lock
    no-sources = false                           # ignore [tool.uv.sources] (uv --no-sources)
    editable = true                              # false: test the built wheel (uv --no-editable)
    parallel = false                             # Run tests in parallel (default: false)
    max-jobs = 4                                 # Max parallel jobs (default: number of versions)
    max-concurrency = 8                          # Ceiling on uv processes at once (default: CPUs)
    timeout = 300                                # Timeout per version in seconds (default: 1800;
                                                 # 0 disables it)
    coverage = false                             # Enable coverage collection (default: false)
    coverage-combine = true                      # Combine coverage from all versions
    coverage-report = ["term"]                   # Report formats to generate
    coverage-fail-under = 0                      # Minimum coverage percentage (0 = disabled)
    coverage-source = ["src"]                     # Source directories for coverage measurement

    Where packages come from, how new they may be and which interpreters
    satisfy ``--python`` are uv's own settings (``[tool.uv]``, ``uv.toml``,
    ``UV_*``), which every uv command testudos starts reads for itself.
    """

    # Not a test class, whatever pytest makes of the name.
    __test__ = False

    python_versions: list[str] | None = None
    include_prerelease: bool = False
    include_variants: list[str] = field(default_factory=list)
    allow_failure: list[str] = field(default_factory=list)
    offline: bool = False
    strict_versions: bool = False
    test_command: str = "pytest"
    test_args: list[str] = field(default_factory=list)
    test_dependencies: list[str] = field(default_factory=list)
    test_groups: list[str] = field(default_factory=list)
    test_extras: list[str] = field(default_factory=list)
    locked: bool = False
    frozen: bool = False
    require_pinned: bool = False
    untested_floor: str | None = None
    resolution: str | None = None
    no_sources: bool = False
    editable: bool = True
    setup: bool = True
    setup_timeout: float | None = None
    junit_xml: str | None = None
    parallel: bool = False
    max_jobs: int | None = None
    max_concurrency: int | None = None
    timeout: float | None = None
    # Coverage options
    coverage: bool = False
    coverage_combine: bool = True
    coverage_report: list[str] = field(default_factory=lambda: ["term"])
    coverage_fail_under: float | None = None
    coverage_source: list[str] = field(default_factory=list)
    # What loading noticed but did not fail on (an unknown key), each naming
    # the file it is about. Printed by the CLI through print_warning() rather
    # than `warnings.warn`, which would say neither which file nor which
    # package, appear once however many packages shared a typo, and vanish
    # under PYTHONWARNINGS=ignore.
    warnings: list[str] = field(default_factory=list, compare=False)
    # Where inherited settings came from, and which: the workspace root's
    # [tool.testudos] keys this package does not set itself.
    inherited_from: Path | None = field(default=None, compare=False)
    inherited_keys: list[str] = field(default_factory=list, compare=False)

    @classmethod
    def from_pyproject(
        cls,
        path: Path | str = "pyproject.toml",
        validate: bool = True,
    ) -> "TestudosConfig":
        """Load configuration from pyproject.toml.

        Args:
            path: Path to pyproject.toml file (default: "pyproject.toml")
            validate: Whether to validate the configuration (default: True)

        Returns:
            TestudosConfig instance with loaded configuration

        Raises:
            ConfigValidationError: If validation is enabled and config is invalid

        Note:
            If pyproject.toml doesn't exist or doesn't have [tool.testudos],
            returns a config with default values. Unknown keys do not fail
            the load; they are recorded in ``warnings``, and this method does
            not report them; a library caller that wants to know about a typo
            reads ``warnings``, the way the CLI does before printing them.
        """
        path = Path(path)
        tool_config: dict[str, Any] = {}
        if path.exists():
            tool_config = _testudos_table(load_toml(path), path)

        # Validate configuration if enabled
        config_warnings: list[str] = []
        if validate and tool_config:
            config_warnings = [f"{path}: {w}" for w in validate_config(tool_config)]

        # A workspace root's settings are its members' defaults; a key the
        # member sets replaces the root's outright, lists included. The
        # root's own warnings are reported when it is loaded as itself.
        inherited_from: Path | None = None
        inherited_keys: list[str] = []
        root = find_workspace_root(path.parent)
        if root is not None:
            root_path = root / "pyproject.toml"
            root_config = {
                k: v
                for k, v in _testudos_table(read_toml(root_path), root_path).items()
                if k not in _NOT_INHERITED
            }
            if validate and root_config:
                try:
                    validate_config(root_config)
                except ConfigValidationError as e:
                    raise ConfigValidationError(f"{root_path}: {e}") from e
            inherited_keys = sorted(k for k in root_config if k not in tool_config)
            if inherited_keys:
                inherited_from = root_path
                tool_config = {**root_config, **tool_config}
        if not path.exists() and not tool_config:
            return cls()
        # The tables are load_toml()'s, shared by every package that reads the
        # same file, and the config's lists are its own to change.
        tool_config = copy.deepcopy(tool_config)

        # Convert kebab-case keys to snake_case for Python
        return cls(
            python_versions=tool_config.get("python-versions"),
            include_prerelease=tool_config.get("include-prerelease", False),
            include_variants=tool_config.get("include-variants", []),
            allow_failure=tool_config.get("allow-failure", []),
            offline=tool_config.get("offline", False),
            strict_versions=tool_config.get("strict-versions", False),
            test_command=tool_config.get("test-command", "pytest"),
            test_args=tool_config.get("test-args", []),
            test_dependencies=tool_config.get("test-dependencies", []),
            test_groups=tool_config.get("test-groups", []),
            test_extras=tool_config.get("test-extras", []),
            locked=tool_config.get("locked", False),
            frozen=tool_config.get("frozen", False),
            require_pinned=tool_config.get("require-pinned", False),
            untested_floor=tool_config.get("untested-floor"),
            resolution=tool_config.get("resolution"),
            no_sources=tool_config.get("no-sources", False),
            editable=tool_config.get("editable", True),
            setup=tool_config.get("setup", True),
            setup_timeout=tool_config.get("setup-timeout"),
            junit_xml=tool_config.get("junit-xml"),
            parallel=tool_config.get("parallel", False),
            max_jobs=tool_config.get("max-jobs"),
            max_concurrency=tool_config.get("max-concurrency"),
            timeout=tool_config.get("timeout"),
            # Coverage options
            coverage=tool_config.get("coverage", False),
            coverage_combine=tool_config.get("coverage-combine", True),
            coverage_report=tool_config.get("coverage-report", ["term"]),
            coverage_fail_under=tool_config.get("coverage-fail-under"),
            coverage_source=tool_config.get("coverage-source", []),
            warnings=config_warnings,
            inherited_from=inherited_from,
            inherited_keys=inherited_keys,
        )
