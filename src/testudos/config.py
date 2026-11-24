"""Configuration loading for testudos.

This module handles loading and validating configuration from pyproject.toml.
Configuration can be specified in [tool.testudos] section.
"""

import copy
import dataclasses
import difflib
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


# The keys [tool.testudos] takes: each one's type (null where it may be
# null), and what it is, for an error message about it.
CONFIG_SCHEMA: dict[str, tuple[type | tuple[type, ...], str]] = {
    "python-versions": ((list, type(None)), "list of version strings like ['3.11', '3.12']"),
    "allow-failure": (
        list,
        "versions whose failure does not fail the run: versions, 'prerelease' or 'freethreaded'",
    ),
    "include-variants": (
        list,
        "builds to add to each auto-detected cycle that has one: ['freethreaded']",
    ),
    "include-prerelease": (
        bool,
        "whether to include pre-release Python versions (alpha/beta/rc) during auto-detection",
    ),
    "offline": (
        bool,
        "whether to skip the endoflife.date API call and use cached/bundled versions only",
    ),
    "strict-versions": (
        bool,
        "fail instead of testing the bundled fallback list when no version data is available",
    ),
    "test-command": (str, "test command line (e.g., 'pytest' or 'python -m unittest')"),
    "test-args": (list, "list of test arguments"),
    "test-dependencies": (
        list,
        "extra packages to install in each isolated environment (e.g. pytest plugins)",
    ),
    "test-groups": (
        list,
        "dependency groups ([dependency-groups]) to install in each isolated environment",
    ),
    "test-extras": (
        list,
        "optional-dependency extras to install in each isolated environment",
    ),
    "locked": (bool, "fail when uv.lock is out of date (uv run --locked)"),
    "frozen": (bool, "use uv.lock as it is, without checking it (uv run --frozen)"),
    "resolution": (
        (str, type(None)),
        "which dependency versions to test: locked (uv.lock), highest or lowest-direct",
    ),
    "editable": (
        bool,
        "install the project editable (the default) rather than as a built wheel",
    ),
    "no-sources": (
        bool,
        "ignore [tool.uv.sources] and resolve against published metadata (uv --no-sources)",
    ),
    "untested-floor": (
        (str, type(None)),
        "what to do when requires-python admits versions too old to be tested: "
        "warn, ignore or error",
    ),
    "require-pinned": (
        bool,
        "refuse to run when a test dependency is resolved outside the lockfile, unpinned",
    ),
    "setup": (
        bool,
        "whether to install each version's interpreter and environment before its tests",
    ),
    "setup-timeout": (
        (int, float, type(None)),
        "timeout in seconds for each version's setup (default 900)",
    ),
    "workspace": (
        dict,
        "a table: 'members' and 'exclude' globs naming the workspace's packages",
    ),
    "changed-since": (
        dict,
        "a table of --changed-since rules: 'ignore' and 'global', lists of path globs",
    ),
    "junit-xml": (
        (str, type(None)),
        "directory for a JUnit XML report per Python version (relative to the package)",
    ),
    "parallel": (bool, "whether to run tests in parallel"),
    "max-concurrency": (
        (int, type(None)),
        "ceiling on uv processes in flight at once across the whole run",
    ),
    # Coverage options
    "coverage": (bool, "whether to collect coverage data"),
    "coverage-report": (list, "list of report formats to generate (e.g., ['html', 'xml'])"),
    "coverage-fail-under": (
        (int, float, type(None)),
        "minimum coverage percentage required",
    ),
    "coverage-source": (list, "list of source directories for coverage measurement"),
    "timeout": (
        (int, float, type(None)),
        "timeout in seconds per Python version test run (0 disables it; default 1800)",
    ),
}

# Which dependency versions a run tests: what uv.lock pins, or a fresh
# resolution at the newest or the lowest versions the project declares.
RESOLUTIONS = ("locked", "highest", "lowest-direct")

# What include-variants may name: builds auto-detection can add to a cycle.
VARIANTS = ("freethreaded",)

# Words allow-failure takes besides version requests.
ALLOW_FAILURE_KEYWORDS = ("prerelease", "freethreaded")

# What untested-floor (and TESTUDOS_UNTESTED_FLOOR) may say.
UNTESTED_FLOOR_POLICIES = ("warn", "ignore", "error")

# The keys whose value is a list of strings.
_STRING_LISTS = frozenset(
    {
        "python-versions",
        "test-args",
        "test-dependencies",
        "test-groups",
        "test-extras",
        "coverage-report",
        "coverage-source",
    }
)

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


# Settings that went with nothing of uv's to point at: what each key, and
# each variable, is said with now. Refused like the ones above, since a
# setting that silently stopped applying is a run that changed unannounced.
REMOVED_KEYS: dict[str, str] = {
    "max-jobs": "max-concurrency is the one ceiling on what runs at once",
    "coverage-combine": "coverage from several versions is always combined; drop the key",
}
REMOVED_VARIABLES: dict[str, str] = {
    "TESTUDOS_JOBS": "TESTUDOS_MAX_CONCURRENCY is the one ceiling on what runs at once",
    "TESTUDOS_NO_TIMEOUT": "TESTUDOS_TIMEOUT=0 is how to run without a timeout",
}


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
    return [
        *(_removed(name, key) for name, key in names.items() if environ.get(name, "").strip()),
        *(
            f"{name} was removed: {instead}"
            for name, instead in REMOVED_VARIABLES.items()
            if environ.get(name, "").strip()
        ),
    ]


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


def _unknown(key: str) -> str:
    """The message for a key [tool.testudos] does not have, naming the nearest that it does."""
    near = difflib.get_close_matches(key.replace("_", "-"), sorted(VALID_KEYS), n=1)
    hint = f" (did you mean '{near[0]}'?)" if near else ""
    return f"Unknown configuration key: '{key}'{hint}"


def validate_config(config: dict[str, Any]) -> None:
    """Validate a testudos configuration dictionary.

    An unknown key is an error, not a warning: the keys a typo is likeliest
    in (``strict_versions``, ``coverage-fail_under``) are the ones that exist
    to fail a run, and ignored, the run passes without the check.

    Args:
        config: The [tool.testudos] section from pyproject.toml

    Raises:
        ConfigValidationError: If a key is unknown, a value has the wrong
            type, or a key from ``REMOVED_UV_SETTINGS`` is set
    """

    removed = [_removed(f"Configuration '{k}'", k) for k in REMOVED_UV_SETTINGS if k in config]
    if removed:
        raise ConfigValidationError(f"{'; '.join(removed)}. {_WHERE_UV_READS}")

    gone = [
        f"Configuration '{k}' was removed: {REMOVED_KEYS[k]}" for k in REMOVED_KEYS if k in config
    ]
    if gone:
        raise ConfigValidationError("; ".join(gone))

    unknown = [_unknown(key) for key in config if key not in VALID_KEYS]
    if unknown:
        raise ConfigValidationError("; ".join(unknown))

    for key, (expected_type, description) in CONFIG_SCHEMA.items():
        if key not in config:
            continue
        value = config[key]
        expected_types = expected_type if isinstance(expected_type, tuple) else (expected_type,)

        if value is None:
            if type(None) in expected_types:
                continue
            raise ConfigValidationError(
                f"Configuration '{key}' cannot be null. Expected {description}"
            )

        # bool is a subclass of int, so isinstance(True, int) is True and a
        # TOML boolean would pass for a number. The range checks below do not
        # catch it either (True < 1 is False): `timeout = true` would be a
        # one-second timeout that fails a real suite for reasons that look
        # nothing like a config typo.
        got = type(value).__name__
        if (isinstance(value, bool) and bool not in expected_types) or not _has_type(
            value, expected_type
        ):
            raise ConfigValidationError(
                f"Configuration '{key}' has wrong type: expected "
                f"{_type_names(expected_type)}, got {got}. Expected {description}"
            )

        if key in _STRING_LISTS and not all(isinstance(v, str) for v in value):
            raise ConfigValidationError(
                f"Configuration '{key}' must be a list of strings, got {value}"
            )

        if key == "python-versions":
            for v in value:
                if not _is_valid_version_string(v):
                    raise ConfigValidationError(
                        f"Invalid Python version in 'python-versions': '{v}'. "
                        f"Expected format like '3.11' or '3.12'"
                    )
        elif key in ("test-groups", "test-extras"):
            for name in value:
                if not is_valid_dependency_name(name):
                    raise ConfigValidationError(
                        f"Invalid name in '{key}': '{name}'. Expected a group or extra "
                        "name like 'test'"
                    )
        elif key == "max-concurrency" and value < 1:
            raise ConfigValidationError(
                f"Configuration 'max-concurrency' must be at least 1, got {value}"
            )
        elif key == "coverage-report":
            for fmt in value:
                if fmt not in COVERAGE_REPORT_FORMATS:
                    raise ConfigValidationError(
                        f"Invalid coverage report format: '{fmt}'. "
                        f"Valid formats are: {', '.join(sorted(COVERAGE_REPORT_FORMATS))}"
                    )
        elif key == "coverage-fail-under" and not 0 <= value <= 100:
            raise ConfigValidationError(
                f"Configuration 'coverage-fail-under' must be between 0 and 100, got {value}"
            )
        elif key == "timeout" and value < 0:
            raise ConfigValidationError(
                f"Configuration 'timeout' must be a positive number, or 0 to disable "
                f"it, got {value}"
            )
        elif key == "setup-timeout" and value <= 0:
            raise ConfigValidationError(
                f"Configuration 'setup-timeout' must be a positive number, got {value}"
            )
        elif key == "resolution" and value not in RESOLUTIONS:
            raise ConfigValidationError(
                f"Invalid resolution: '{value}'. Valid values are: {', '.join(RESOLUTIONS)}"
            )
        elif key == "untested-floor" and value not in UNTESTED_FLOOR_POLICIES:
            raise ConfigValidationError(
                f"Invalid untested-floor: '{value}'. Valid values are: "
                f"{', '.join(UNTESTED_FLOOR_POLICIES)}"
            )
        elif key == "changed-since":
            change_rules(value)
        elif key == "workspace":
            workspace_table(value)
        elif key == "allow-failure" and not all(
            isinstance(v, str) and (v in ALLOW_FAILURE_KEYWORDS or _is_valid_version_string(v))
            for v in value
        ):
            raise ConfigValidationError(
                "Configuration 'allow-failure' must list versions, 'prerelease' or "
                f"'freethreaded', got {value!r}"
            )
        elif key == "include-variants" and not all(
            isinstance(v, str) and v in VARIANTS for v in value
        ):
            raise ConfigValidationError(
                f"Configuration 'include-variants' must list variants from "
                f"{', '.join(VARIANTS)}, got {value!r}"
            )

    if config.get("locked") and config.get("frozen"):
        raise ConfigValidationError(
            "Configuration 'locked' and 'frozen' cannot both be true: 'locked' checks "
            "uv.lock is up to date, 'frozen' uses it without checking"
        )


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


def workspace_table(table: object, name: str = "[tool.testudos.workspace]") -> dict[str, list[str]]:
    """Validate a workspace definition and return its globs.

    Args:
        table: The table, as read
        name: What the errors call it: testudos' own, or ``[tool.uv.workspace]``

    Raises:
        ConfigValidationError: If the table or a list has the wrong shape
    """
    if not isinstance(table, Mapping):
        raise ConfigValidationError(f"{name} must be a table, got {type(table).__name__}")
    unknown = sorted(set(table) - set(WORKSPACE_KEYS))
    if unknown:
        raise ConfigValidationError(
            f"Unknown key in {name}: {', '.join(unknown)}. "
            f"Valid keys are: {', '.join(WORKSPACE_KEYS)}"
        )
    out: dict[str, list[str]] = {}
    for key in WORKSPACE_KEYS:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise ConfigValidationError(f"{name} {key} must be a list of path globs, got {value!r}")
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
    """:func:`load_toml`, or ``{}`` when the file is missing, unreadable or malformed.

    Malformed includes nesting deeper than tomllib's recursion reaches, which
    it reports as a ``RecursionError`` rather than a decode error.
    """
    try:
        return load_toml(path)
    except (OSError, ValueError, RecursionError):
        return {}


def toml_table(data: object, *keys: str) -> Mapping[str, object]:
    """The TOML table at ``keys`` under ``data``, or ``{}`` the moment one is missing.

    How every reader of a pyproject.toml walks it: a key that is absent, or
    holds something other than a table, reads as an empty table, so a file
    of the wrong shape says nothing rather than raising. Read-only, since
    what it returns is usually :func:`load_toml`'s shared table.
    """
    current = data
    for key in keys:
        if not isinstance(current, Mapping):
            return {}
        current = current.get(key)
    return current if isinstance(current, Mapping) else {}


def toml_strings(value: object) -> list[str]:
    """The strings in a TOML array, or nothing when ``value`` is not one."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str)]


def declares_workspace(pyproject: Mapping[str, Any]) -> bool:
    """Whether a pyproject.toml declares a workspace: uv's, or testudos' own."""
    return any(
        isinstance(toml_table(pyproject, "tool", tool).get("workspace"), Mapping)
        for tool in ("uv", "testudos")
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
    """A package's ``[tool.testudos]``, with the workspace root's beneath it.

    One field per key (``CONFIG_SCHEMA``), in snake_case; the README's
    Configuration section documents each. The tables that describe a
    workspace (``workspace``, ``changed-since``) are read where they apply,
    not kept here.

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
    max_concurrency: int | None = None
    timeout: float | None = None
    # Coverage options
    coverage: bool = False
    coverage_report: list[str] = field(default_factory=lambda: ["term"])
    coverage_fail_under: float | None = None
    coverage_source: list[str] = field(default_factory=list)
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
            returns a config with default values.
        """
        path = Path(path)
        tool_config: dict[str, Any] = {}
        if path.exists():
            tool_config = _testudos_table(load_toml(path), path)

        # Validate configuration if enabled
        if validate and tool_config:
            validate_config(tool_config)

        # A workspace root's settings are its members' defaults; a key the
        # member sets replaces the root's outright, lists included.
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

        # Each key is the field of the same name in snake_case; the tables that
        # describe a workspace have none, and anything unset keeps its default.
        fields = {f.name for f in dataclasses.fields(cls)} - {"inherited_from", "inherited_keys"}
        settings = {key.replace("-", "_"): value for key, value in tool_config.items()}
        return cls(
            **{name: value for name, value in settings.items() if name in fields},
            inherited_from=inherited_from,
            inherited_keys=inherited_keys,
        )
