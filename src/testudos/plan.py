"""What a run will do: options merged with configuration into a plan.

``RunOptions`` is what the user asked for; ``RunPlan.from_options()`` merges
it with ``[tool.testudos]`` into the plan the executor runs. Every ``uv run``
argv comes from :func:`build_test_command` and :func:`build_setup_command`,
here, so a dry run shows exactly what would execute.

Security note:
    Commands are always executed as an argv list with shell=False, so shell
    metacharacters are inert bytes: there is no shell for them to reach. The
    validation below is not a second boundary -- it catches values that would
    otherwise produce a confusing `uv` failure. See docs/ARCHITECTURE.md.
"""

from __future__ import annotations

import re
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name

from testudos.config import (
    PYTHON_PREFERENCES,
    RESOLUTIONS,
    TestudosConfig,
    find_workspace_root,
    is_valid_dependency_name,
)
from testudos.coverage import (
    coverage_version,
    detect_coverage_source,
    get_coverage_data_path,
    installed_sources,
    run_config_path,
)
from testudos.cpus import default_max_concurrency, resolve_max_concurrency
from testudos.python_version import InvalidPythonVersionError, PythonVersion


class CommandValidationError(ValueError):
    """Raised when command validation fails."""

    pass


# Interpreters that are always present in an isolated environment, and that
# run a module or a script rather than being one.
PYTHON_COMMANDS = frozenset({"python", "python3"})


def _names_a_file(program: str) -> bool:
    """Whether a test command's program is a path rather than a command name.

    The rule ``execvp`` itself applies: a name containing a slash is run as
    the file it names, not looked up on ``PATH``. Such a program is part of
    the project, not a package, so there is nothing to install for it: given
    ``--with ./run-tests``, uv tries to read the script as a wheel or sdist.
    A backslash counts too, for a Windows path.
    """
    return "/" in program or "\\" in program


# Values that become part of a `uv` flag rather than being passed through to
# the test command: index URLs and --find-links paths. A malformed one produces
# a confusing uv failure, so they are still checked. Test arguments are not —
# see validate_test_command for why.
DANGEROUS_ARG_PATTERN = re.compile(r"[`$]|\$\(|;\s*[a-zA-Z]|&&|\|\|")

# The userinfo of a URL: `https://user:token@host`, `git+https://token@host`.
# A slash before the `@` means it is in the path (`repo.git@main`), not here.
_URL_USERINFO = re.compile(r"(?P<scheme>\b[A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")


def redact_credentials(text: str) -> str:
    """Replace the credentials in every URL in ``text`` with ``****``.

    For whatever renders a command, a URL or an error about one: dry-run
    output, the JSON payload, validation messages. The argv that runs is
    never redacted. The whole userinfo goes, username included, since a
    token is as often the username (``https://<token>@host``) as the
    password.

    Args:
        text: A command line, URL or message

    Returns:
        The text with every ``scheme://userinfo@`` written ``scheme://****@``
    """
    return _URL_USERINFO.sub(r"\g<scheme>****@", text)


# The variables uv reads an index's or a publish's credentials from, and
# nothing else from. A test phase run --offline needs none of them, and the
# suite is code from the pull request, so they are kept out of its reach.
# Credentials written into a URL are not among them: uv keys its cache on the
# whole URL, so an offline run with them removed would find nothing cached.
_UV_CREDENTIAL_VARIABLE = re.compile(
    r"^UV_(?:INDEX_[A-Z0-9_]+_(?:USERNAME|PASSWORD)|PUBLISH_(?:USERNAME|PASSWORD|TOKEN))$"
)


def without_uv_credentials(env: dict[str, str]) -> dict[str, str]:
    """``env`` without the variables uv reads credentials from.

    For a test phase after setup, which runs ``uv run --offline`` from the
    cache setup filled: uv needs no credential, and the suite must not be able
    to read one. ``UV_INDEX_<NAME>_USERNAME`` / ``_PASSWORD`` and
    ``UV_PUBLISH_*`` go; everything else stays.
    """
    return {name: value for name, value in env.items() if not _UV_CREDENTIAL_VARIABLE.match(name)}


def validate_version(version: str) -> str:
    """Validate a Python version request.

    Args:
        version: A request like "3.12", "3.12.3" or "3.14.0rc1"

    Returns:
        The request as written: a patch release asked for is the one run

    Raises:
        CommandValidationError: If the version is invalid
    """
    try:
        return PythonVersion.request(version)
    except InvalidPythonVersionError as e:
        raise CommandValidationError(f"Invalid Python version '{version}': {e}") from e


# A request that names a cycle and nothing more: "3.12", not "3.12.3", "3.13t"
# or "pypy3.10".
_CYCLE_REQUEST = re.compile(r"(\d+)\.(\d+)")

# More patch releases than any cycle has had, to ask requires-python about.
_PATCH_RELEASES = 40


def python_request(version: str, requires_python: str | None) -> str:
    """What ``--python`` asks uv for when testing ``version``.

    The cycle itself, unless ``requires-python`` excludes some of its
    releases: ``uv run --python=3.12`` takes any installed 3.12 -- Ubuntu
    24.04's own is 3.12.3 -- and then refuses it when the project says
    ``>=3.12.4``, failing the version's setup. Asked for
    ``>=3.12.4,==3.12.*`` instead, uv picks a release the project admits, and
    downloads one when none is installed. A patch release, a build variant or
    another implementation is asked for as written.

    Args:
        version: The validated request, e.g. "3.12"
        requires_python: The project's ``requires-python``, if it has one

    Returns:
        The value for ``--python``
    """
    match = _CYCLE_REQUEST.fullmatch(version)
    if not requires_python or match is None:
        return version
    try:
        specifier = SpecifierSet(requires_python)
    except InvalidSpecifier:
        return version
    major, minor = match.groups()
    releases = (f"{major}.{minor}.{patch}" for patch in range(_PATCH_RELEASES))
    if all(specifier.contains(release) for release in releases):
        return version
    return f"{specifier},=={major}.{minor}.*"


def _toml(path: Path) -> dict[str, object]:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _requires_python(pyproject: dict[str, object]) -> str | None:
    project = pyproject.get("project")
    value = project.get("requires-python") if isinstance(project, dict) else None
    if not isinstance(value, str):
        return None
    try:
        SpecifierSet(value)
    except InvalidSpecifier:
        return None
    return value


def _uv_workspace(pyproject: dict[str, object]) -> dict[str, object] | None:
    tool = pyproject.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    workspace = uv.get("workspace") if isinstance(uv, dict) else None
    return workspace if isinstance(workspace, dict) else None


def _glob_dirs(root: Path, patterns: object) -> set[Path]:
    """The directories under ``root`` a workspace's member or exclude globs name."""
    found: set[Path] = set()
    for pattern in patterns if isinstance(patterns, list) else []:
        if isinstance(pattern, str):
            found |= {d.resolve() for d in root.glob(pattern) if d.is_dir()}
    return found


def _uv_workspace_members(working_dir: Path) -> list[Path] | None:
    """The uv workspace a project belongs to, as its members' directories.

    The nearest directory at or above the project whose pyproject.toml has
    ``[tool.uv.workspace]``, when the project is that root or one of its
    members. None for a project in no uv workspace.
    """
    working_dir = working_dir.resolve()
    for root in (working_dir, *working_dir.parents):
        workspace = _uv_workspace(_toml(root / "pyproject.toml"))
        if workspace is None:
            continue
        members = {
            d
            for d in _glob_dirs(root, workspace.get("members"))
            if (d / "pyproject.toml").is_file()
        }
        members = (members - _glob_dirs(root, workspace.get("exclude"))) | {root}
        return sorted(members) if working_dir in members else None
    return None


def project_requires_python(working_dir: Path) -> str | None:
    """The ``requires-python`` uv holds the project's interpreter to, or None.

    The project's own -- and in a uv workspace, every member's, since uv
    checks a member's interpreter against the whole workspace's: a sibling's
    ``>=3.12.4`` refuses a 3.12.3 for a member that says ``>=3.11``. Joined
    with commas, which intersects them. A missing or malformed one is left
    out: version resolution reports it, and a plan built for named versions
    does not need it.

    Never raises.
    """
    members = _uv_workspace_members(working_dir) or [working_dir]
    found = [_requires_python(_toml(member / "pyproject.toml")) for member in members]
    specifiers = list(dict.fromkeys(spec for spec in found if spec))
    return ",".join(specifiers) or None


def validate_test_command(command: str) -> list[str]:
    """Split a configured test command into the argv words it stands for.

    ``"pytest"`` becomes ``["pytest"]`` and ``"python -m unittest discover"``
    becomes ``["python", "-m", "unittest", "discover"]``, so a command that
    needs arguments to name itself does not have to be split by hand across
    ``test-command`` and ``test-args``.

    What is *not* checked here is as deliberate as what is. Commands run as
    an argv list with ``shell=False``, so shell metacharacters are inert
    bytes: there is no shell for them to reach. The one input that does
    misbehave is a command starting with ``-``, which ``uv run`` takes for
    one of its own flags and answers with a usage error, so that is rejected
    with an explanation instead.

    Args:
        command: Command line like "pytest" or "python -m unittest discover"

    Returns:
        The command split into argv words

    Raises:
        CommandValidationError: If the command is empty, unparseable, or
            would be swallowed by uv as a flag
    """
    if not command or not command.strip():
        raise CommandValidationError("Test command cannot be empty")

    try:
        parts = shlex.split(command)
    except ValueError as e:
        raise CommandValidationError(f"Test command '{command}' could not be parsed: {e}") from e

    if not parts:
        raise CommandValidationError("Test command cannot be empty")

    if parts[0].startswith("-"):
        raise CommandValidationError(
            f"Test command '{command}' starts with '-', which `uv run` reads as one of "
            "its own options rather than as the command to run. Name the program first, "
            'for example test-command = "python -m pytest".'
        )

    return parts


# A requirement that uv would read as one of its own options rather than as a
# package to install. The same trap validate_test_command() guards against.
_OPTION_LIKE = "-"


def _looks_like_a_path_or_url(value: str) -> bool:
    """Whether a value uv would accept is a path or URL rather than a name.

    ``uv run --with`` takes a local wheel, a directory or a URL as readily as
    it takes a requirement, and none of those parse as PEP 508. Windows paths
    (``C:\\wheels\\pkg.whl``) count too.
    """
    return (
        "/" in value
        or "\\" in value
        or value.startswith((".", "~"))
        or bool(re.match(r"^[A-Za-z]:", value))
    )


def validate_test_dependency(requirement: str) -> str:
    """Validate an extra dependency to install into the isolated environment.

    Parsed as PEP 508, so direct references with fragments
    (``pkg @ git+https://host/r.git@main#subdirectory=libs/pkg``, a wheel
    pinned by ``#sha256=``) and paths, Windows ones included, are accepted.
    This is not a security boundary -- the value is one argv element and never
    reaches a shell. What is caught is a value uv would misread: a leading
    ``-``, or something that is not a requirement at all, which is almost
    always a missing comma.

    Args:
        requirement: A PEP 508 requirement, e.g. "pytest-asyncio>=1.3", or a
            path or URL uv can install from

    Returns:
        The validated requirement, stripped

    Raises:
        CommandValidationError: If the requirement is empty or malformed
    """
    value = requirement.strip()

    if not value:
        raise CommandValidationError("Test dependency cannot be empty")

    if value.startswith(_OPTION_LIKE):
        raise CommandValidationError(
            f"Test dependency '{value}' starts with '-', which `uv run` reads as one of "
            "its own options rather than as a package to install."
        )

    try:
        Requirement(value)
    except InvalidRequirement as e:
        if not _looks_like_a_path_or_url(value):
            raise CommandValidationError(
                f"Test dependency '{redact_credentials(value)}' is not a valid requirement: "
                f"{redact_credentials(str(e))}. "
                "Expected something like 'pytest-asyncio', 'pytest-cov>=7', "
                "'pkg @ git+https://host/repo.git@main#subdirectory=libs/pkg', "
                "or a path to a wheel."
            ) from e

    return value


def locked_names(working_dir: Path) -> frozenset[str]:
    """The packages ``uv.lock`` pins for a project, by canonical name.

    The project's own lockfile, else its uv workspace's, which is where uv
    keeps it for a member. Empty without one, or when it will not read.
    """
    candidates = [working_dir / "uv.lock"]
    root = find_workspace_root(working_dir)
    if root is not None:
        candidates.append(root / "uv.lock")
    for lock in candidates:
        names = _lock_names(lock)
        if names is not None:
            return names
    return frozenset()


# Each lockfile's names, with the (mtime, size) they were read at. Every member
# of a uv workspace shares the root's lock, a plan asks for it more than once,
# and parsing takes time in proportion to the lock's size, so a large workspace
# would otherwise parse one large file once per package per question.
_LOCK_NAMES: dict[Path, tuple[tuple[int, int], frozenset[str]]] = {}


def _lock_names(lock: Path) -> frozenset[str] | None:
    """The canonical package names in one lockfile, or None if it will not read.

    Read once per version of the file: a changed modification time or size
    reads it again.
    """
    try:
        stat = lock.stat()
    except OSError:
        return None
    signature = (stat.st_mtime_ns, stat.st_size)
    cached = _LOCK_NAMES.get(lock)
    if cached is not None and cached[0] == signature:
        return cached[1]
    try:
        with open(lock, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    packages = data.get("package")
    names = frozenset(
        canonicalize_name(entry["name"])
        for entry in (packages if isinstance(packages, list) else [])
        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
    )
    _LOCK_NAMES[lock] = (signature, names)
    return names


# Operators that give a requirement a floor.
_LOWER_BOUNDS = frozenset({">=", ">", "==", "===", "~="})


def _bounded_name(requirement: str) -> str | None:
    """The package a requirement names, if it gives that package a lower bound."""
    try:
        parsed = Requirement(requirement)
    except InvalidRequirement:
        return None
    if parsed.url or any(spec.operator in _LOWER_BOUNDS for spec in parsed.specifier):
        return canonicalize_name(parsed.name)
    return None


def _requirement_name(requirement: str) -> str | None:
    try:
        return canonicalize_name(Requirement(requirement).name)
    except InvalidRequirement:
        return None


def _is_unpinned(requirement: str) -> bool:
    """Whether a requirement leaves its version open.

    Pinned means ``==`` (or ``===``) or a direct reference -- a URL, a path,
    a wheel; anything else, ``>=`` included, resolves to the newest match.
    """
    if _looks_like_a_path_or_url(requirement):
        return False
    try:
        parsed = Requirement(requirement)
    except InvalidRequirement:
        return False
    if parsed.url:
        return False
    return not any(spec.operator in ("==", "===") for spec in parsed.specifier)


def validate_test_dependencies(requirements: list[str]) -> list[str]:
    """Validate a list of extra dependencies.

    Args:
        requirements: List of PEP 508 requirement strings

    Returns:
        The validated list, each entry stripped

    Raises:
        CommandValidationError: If any requirement is invalid
    """
    return [validate_test_dependency(r) for r in requirements]


def validate_dependency_name(name: str, kind: str) -> str:
    """Validate a dependency group or extra name.

    Args:
        name: The group or extra name, e.g. "test"
        kind: "group" or "extra", for the message

    Returns:
        The name

    Raises:
        CommandValidationError: If it is not a valid name
    """
    if not is_valid_dependency_name(name):
        raise CommandValidationError(
            f"Invalid dependency {kind} name: '{name}'. Expected a name like 'test'."
        )
    return name


def validate_exclude_newer(value: str) -> str:
    """Validate an ``--exclude-newer`` value.

    uv accepts a date or a timestamp, and parses it itself; what is caught
    here is a value it would read as one of its own options.

    Raises:
        CommandValidationError: If the value is empty or starts with ``-``
    """
    value = value.strip()
    if not value or value.startswith("-"):
        raise CommandValidationError(
            f"Invalid --exclude-newer value: '{value}'. Expected a date like 2026-10-01."
        )
    return value


def validate_index_url(url: str) -> str:
    """Validate a package index URL.

    Args:
        url: URL string to validate

    Returns:
        The validated URL

    Raises:
        CommandValidationError: If the URL is invalid
    """
    if not url.startswith(("http://", "https://")):
        raise CommandValidationError(
            f"Index URL must start with http:// or https://, got: {redact_credentials(url)}"
        )
    if DANGEROUS_ARG_PATTERN.search(url):
        raise CommandValidationError(
            f"Index URL contains potentially dangerous characters: {redact_credentials(url)}"
        )
    return url


def validate_find_links(path: str) -> str:
    """Validate a find-links path or URL.

    Args:
        path: Path or URL string to validate

    Returns:
        The validated path/URL

    Raises:
        CommandValidationError: If the path contains dangerous patterns
    """
    if DANGEROUS_ARG_PATTERN.search(path):
        raise CommandValidationError(
            f"Find-links path contains potentially dangerous characters: {redact_credentials(path)}"
        )
    return path


def validate_index_strategy(strategy: str) -> str:
    """Validate an index strategy.

    Args:
        strategy: Strategy string to validate

    Returns:
        The validated strategy

    Raises:
        CommandValidationError: If the strategy is not valid
    """
    valid_strategies = {"first-index", "unsafe-first-match", "unsafe-best-match"}
    if strategy not in valid_strategies:
        raise CommandValidationError(
            f"Invalid index-strategy: '{strategy}'. "
            f"Valid strategies are: {', '.join(sorted(valid_strategies))}"
        )
    return strategy


@dataclass
class RunOptions:
    """Options for a test run.

    Attributes:
        parallel: Whether to run tests in parallel, or None to take whatever
            the configuration says. As with ``timeout``, an absence and a
            refusal are different pieces of intent: None means "the user said
            nothing" and defers to config, False means "--no-parallel" and
            overrides it.
        max_jobs: Maximum number of parallel jobs (None = number of versions)
        max_concurrency: Ceiling on uv processes in flight at once across the
            whole run, packages included (None = one per CPU)
        fail_fast: Stop on first failure (sequential mode only)
        verbose: Show verbose output
        dry_run: Only show what would be executed, don't run tests
        timeout: Timeout in seconds per Python version, or None to take
            whatever the configuration says
        no_timeout: Run without any timeout, overriding a configured one.
            This is why ``timeout=None`` cannot mean "disabled": the merge
            has to tell "the user asked for no timeout" apart from "the user
            said nothing", and only the second may fall back to config.
        coverage: Whether to collect coverage data, or None to take whatever
            the configuration says
        coverage_source: Source directories for coverage measurement
        test_dependencies: Extra packages to install in each isolated
            environment, added to any configured in pyproject.toml
        test_args: Arguments for the test command, added after any configured
            as ``test-args``
        groups: Dependency groups to install in each isolated environment,
            added to any configured as ``test-groups``
        extras: Extras to install in each isolated environment, added to any
            configured as ``test-extras``
        locked: Fail when uv.lock is out of date, or None to take whatever
            the configuration says
        frozen: Use uv.lock without checking it, or None to take whatever the
            configuration says
        exclude_newer: Ignore packages released after this date
        python_preference: Which interpreters uv may use (``only-managed``,
            ``managed``, ``system``, ``only-system``)
        default_index: URL of the default package index (replaces PyPI)
        index: List of additional package index URLs
        find_links: List of local/remote directories for packages
        no_index: Whether to disable registry indexes, or None to take
            whatever the configuration says
        index_strategy: Strategy for resolving across multiple indexes
        capture_output: Capture stdout/stderr instead of streaming to the
            terminal (sequential mode only; parallel mode always captures)
        setup: Whether to run the setup phase before each version's tests,
            or None to take whatever the configuration says
        setup_timeout: Timeout in seconds for each version's setup phase
        junit_xml: Directory for a JUnit XML report per version
        allow_failure: Versions allowed to fail, added to any configured as
            ``allow-failure``: version requests, ``prerelease`` or
            ``freethreaded``
        deadline: Seconds the whole run may take, from when it starts
        deadline_at: When the run's deadline falls, on the ``time.monotonic()``
            clock: set from ``deadline`` as the run starts, so every package
            in a workspace shares it
        require_pinned: Refuse a plan with unpinned ``--with`` requirements,
            or None to take whatever the configuration says
        resolution: Which dependency versions to test -- ``locked``,
            ``highest`` or ``lowest-direct`` -- or None for the configuration's
        no_sources: Ignore ``[tool.uv.sources]``, or None for the
            configuration's
        editable: Install the project editable, or None for the
            configuration's; False tests the built wheel
    """

    parallel: bool | None = None
    max_jobs: int | None = None
    max_concurrency: int | None = None
    fail_fast: bool = True
    verbose: bool = False
    dry_run: bool = False
    timeout: float | None = None
    no_timeout: bool = False
    coverage: bool | None = None
    coverage_source: list[str] | None = None
    test_dependencies: list[str] | None = None
    test_args: list[str] | None = None
    groups: list[str] | None = None
    extras: list[str] | None = None
    locked: bool | None = None
    frozen: bool | None = None
    exclude_newer: str | None = None
    python_preference: str | None = None
    default_index: str | None = None
    index: list[str] | None = None
    find_links: list[str] | None = None
    no_index: bool | None = None
    index_strategy: str | None = None
    capture_output: bool = False
    setup: bool | None = None
    setup_timeout: float | None = None
    junit_xml: str | None = None
    allow_failure: list[str] | None = None
    deadline: float | None = None
    deadline_at: float | None = None
    require_pinned: bool | None = None
    resolution: str | None = None
    no_sources: bool | None = None
    editable: bool | None = None


def _copy_list(values: list[str] | None) -> list[str] | None:
    """Copy a list into the plan, treating empty as absent.

    The plan must not alias a list the configuration still owns, and an
    empty list means "nothing configured" everywhere these are read.
    """
    return list(values) if values else None


def _junit_dir(value: str | None) -> Path | None:
    return Path(value).expanduser() if value else None


def _filesystem_safe(name: str) -> str:
    """A package name as one path component: ``shared (libs/a)`` -> ``shared-libs-a``."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "package"


def junit_path(
    working_dir: Path, junit_dir: Path, version: str, package: str | None = None
) -> Path:
    """Where one version's JUnit XML report goes.

    A relative directory is inside each package, the way coverage data is, so
    a workspace's packages never overwrite each other. An absolute one is
    shared, so each package gets a subdirectory: named after the package in a
    workspace, where display names are unique and directory names need not be
    (``libs/core`` and ``services/core``), and after its directory otherwise.
    """
    if junit_dir.is_absolute():
        subdirectory = _filesystem_safe(package) if package else working_dir.name
        return junit_dir / subdirectory / f"{version}.xml"
    return working_dir / junit_dir / f"{version}.xml"


def junit_suite_name(version: str, package: str | None = None) -> str:
    """The JUnit suite a version's results are reported under.

    Qualified with the package in a workspace: every package has a
    ``python-3.12``, and a report viewer that reads all the files merges
    suites that share a name.
    """
    return f"{package}/python-{version}" if package else f"python-{version}"


def runs_pytest(command_parts: list[str]) -> bool:
    """Whether a test command is pytest, which writes JUnit XML itself."""
    program, *rest = command_parts
    return program == "pytest" or (program in PYTHON_COMMANDS and rest[:2] == ["-m", "pytest"])


def _merged(configured: list[str], requested: list[str] | None) -> list[str]:
    """Configured names plus requested ones, each once, in that order."""
    return list(dict.fromkeys([*configured, *(requested or [])]))


def resolve_flag(requested: bool | None, configured: bool) -> bool:
    """Decide a boolean setting from the request and the configuration.

    Public because ``TestRunner`` resolves ``offline`` and
    ``include_prerelease`` the same way, and one merge rule beats two.

    ``None`` means the user said nothing, so the configuration decides;
    ``True`` and ``False`` are both explicit and both win, so a configured
    ``true`` can be refused from the command line.
    """
    return configured if requested is None else requested


# How long one version's setup may take: downloading an interpreter and
# installing an environment on a cold cache, which no test timeout should be
# sized for.
DEFAULT_SETUP_TIMEOUT = 900.0

# The per-version timeout when nothing says otherwise. Long enough that a real
# suite is not cut short, short enough that a hung one stops well inside a CI
# job's limit -- GitHub's default is six hours, all of it billed -- rather than
# at it.
DEFAULT_TIMEOUT = 1800.0


def resolve_timeout(options: RunOptions, config: TestudosConfig) -> float | None:
    """Decide the per-version timeout from the options and the config.

    ``--no-timeout`` has to win over a configured timeout, and it arrives as
    the absence of a value, so it needs its own flag to be distinguishable
    from a user who simply did not ask for one. This is the only place the
    merge happens, since only here are both pieces of intent still visible.
    """
    if options.no_timeout:
        return None
    if options.timeout is not None:
        return options.timeout
    if config.timeout is None:
        return DEFAULT_TIMEOUT
    # `timeout = 0` is how a configuration says "no timeout": TOML has no null.
    return config.timeout or None


@dataclass
class RunPlan:
    """A fully resolved test run: everything the executor needs.

    A plan is what :class:`RunOptions` becomes once it has been merged with
    the project's configuration. The executor takes a plan and nothing else,
    so there is exactly one description of a run rather than one per layer.
    It also drives dry-run output, since the commands it holds are the ones
    that would actually be executed.

    Attributes:
        versions: Python versions that will be tested
        test_command: The test command to run
        test_args: Additional arguments for the test command
        test_dependencies: Extra packages to install in each isolated
            environment, for test suites that need more than the project's
            own dependencies (pytest plugins, for instance), resolved outside
            the lockfile
        groups: Dependency groups (``[dependency-groups]``) to install, from
            the project's lockfile when it has one
        extras: Optional-dependency extras to install
        locked: Fail when uv.lock is out of date
        frozen: Use uv.lock without checking it
        exclude_newer: Ignore packages released after this date
        python_preference: Which interpreters uv may use for ``--python``
        working_dir: Working directory for test execution
        parallel: Whether tests will run in parallel
        max_jobs: Maximum parallel jobs (None = one per version)
        max_concurrency: Ceiling on uv processes in flight at once. Unlike
            ``max_jobs`` this is a property of the run rather than of this
            package: in a workspace one limiter is shared by every package,
            so the guarantee holds however many packages there are.
        timeout: Timeout in seconds per Python version (None = no timeout)
        fail_fast: Stop after the first failing version (sequential modes only)
        coverage: Whether coverage collection is enabled
        coverage_source: Source directories for coverage
        default_index: URL of the default package index (replaces PyPI)
        index: List of additional package index URLs
        find_links: List of local/remote directories for packages
        no_index: Whether to disable registry indexes
        index_strategy: Strategy for resolving across multiple indexes
        setup: Whether each version first runs the setup phase: the same
            ``uv run`` with a probe instead of the suite, which installs the
            interpreter and environment and reports the exact interpreter.
            Off for a plan built directly; on by default from options.
        setup_timeout: Timeout in seconds for one version's setup phase
        junit_dir: Where each version's JUnit XML report goes, when asked
            for (see :func:`junit_path`)
        package: The package's name when it is one of several in a workspace,
            which qualifies its JUnit suites and report directory; None for a
            run of one package
        allow_failure: The versions whose failure is reported but does not
            fail the run
        deadline_at: When the whole run must stop, on the ``time.monotonic()``
            clock: no version starts after it, and one running is stopped
        resolution: Which dependency versions are tested: ``locked`` (what
            uv.lock pins, or a fresh resolution without one), or ``highest`` /
            ``lowest-direct``, resolved anew outside the lockfile
        no_sources: Whether ``[tool.uv.sources]`` is ignored, so the package
            is tested against its published metadata rather than its
            siblings' working trees
        editable: Whether the project is installed editable (imported from
            the source tree) or as a built wheel, so packaging mistakes --
            a module the wheel leaves out, missing data files -- fail the run
        requires_python: The project's ``requires-python``, which narrows
            what ``--python`` asks uv for (see :func:`python_request`)
        command_args: The argv list that will be executed, per version
        commands: Shell-quoted rendering of ``command_args``, for display
        setup_commands: Shell-quoted setup commands, per version, when
            ``setup`` is on
    """

    versions: list[str] = field(default_factory=list)
    test_command: str = "pytest"
    test_args: list[str] = field(default_factory=list)
    test_dependencies: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    extras: list[str] = field(default_factory=list)
    locked: bool = False
    frozen: bool = False
    exclude_newer: str | None = None
    python_preference: str | None = None
    working_dir: Path = Path(".")
    parallel: bool = False
    max_jobs: int | None = None
    max_concurrency: int = field(default_factory=default_max_concurrency)
    timeout: float | None = None
    fail_fast: bool = True
    coverage: bool = False
    coverage_source: list[str] | None = None
    default_index: str | None = None
    index: list[str] | None = None
    find_links: list[str] | None = None
    no_index: bool = False
    index_strategy: str | None = None
    setup: bool = False
    setup_timeout: float | None = None
    junit_dir: Path | None = None
    package: str | None = None
    allow_failure: list[str] = field(default_factory=list)
    deadline_at: float | None = None
    resolution: str = "locked"
    no_sources: bool = False
    editable: bool = True
    requires_python: str | None = None
    command_args: list[list[str]] = field(init=False, default_factory=list)
    commands: list[str] = field(init=False, default_factory=list)
    setup_commands: list[str] = field(init=False, default_factory=list)

    def __post_init__(self) -> None:
        """Build the commands that will be executed.

        These come from the same builder the executor uses, so a dry-run
        previews the real command rather than a re-implementation of it, and
        an invalid command or argument is rejected here instead of only once
        tests start.
        """
        # uv resolves --directory relative to the process's cwd, and the
        # executor also runs the subprocess with cwd=working_dir. A relative
        # path would therefore be applied twice ("pkg" -> "pkg/pkg"), so pin
        # it to an absolute path once, here.
        self.working_dir = self.working_dir.resolve()
        self.command_args = [build_test_command(self, version) for version in self.versions]
        # Renderings, for display and the JSON payload: an index URL with
        # credentials in it is redacted here, and only here; the argv is not.
        self.commands = [redact_credentials(shlex.join(args)) for args in self.command_args]
        if self.setup:
            self.setup_commands = [
                redact_credentials(shlex.join(build_setup_command(self, version)))
                for version in self.versions
            ]

    @property
    def host_uv_options(self) -> list[str]:
        """The index and ``exclude-newer`` options of every uv command this run makes."""
        return uv_index_options(
            exclude_newer=self.exclude_newer,
            no_index=self.no_index,
            default_index=self.default_index,
            index=self.index,
            find_links=self.find_links,
            index_strategy=self.index_strategy,
        )

    def setup_command_for(self, version: str) -> list[str]:
        """Return the setup argv for one Python version."""
        return build_setup_command(self, version)

    def offline_check_command_for(self, version: str) -> list[str]:
        """The setup probe run ``--offline``: can the tests' environment be
        rebuilt from what setup cached, without the network?"""
        return build_setup_command(self, version, offline=True)

    def online_command_for(self, version: str) -> list[str]:
        """The test argv without ``--offline``, for a version whose
        environment could not be rebuilt from the cache."""
        return build_test_command(self, version, offline=False)

    @property
    def unpinned_dependencies(self) -> list[str]:
        """The ``--with`` requirements resolved fresh, to the newest release.

        uv installs these into each environment outside the lockfile, so
        without a version they take whatever the index offers on the day: a
        run can change with no change to the project, and a freshly published
        release reaches every pipeline at once. The test command itself is
        included when it is installed this way. A package ``uv.lock`` pins is
        left out: the environment already has it at its locked version, so
        uv adds nothing for it.
        """
        requirements = list(self.test_dependencies)
        program = validate_test_command(self.test_command)[0]
        if program not in PYTHON_COMMANDS and not _names_a_file(program):
            requirements.insert(0, program)
        # The lock pins only what a locked resolution installs from it.
        fresh = self.resolution != "locked" or self.no_sources
        locked = frozenset() if fresh else locked_names(self.working_dir)
        return [
            redact_credentials(r)
            for r in requirements
            if _is_unpinned(r) and _requirement_name(r) not in locked
        ]

    @property
    def unbounded_requirements(self) -> list[str]:
        """``--with`` requirements ``lowest-direct`` would install at their first release.

        Every direct requirement goes to its lowest version, ``--with`` ones
        included -- the test command among them -- so an unbounded ``pytest``
        becomes pytest's first release, which no modern suite runs on. Not
        counted when the project's own requirements bound the same package:
        its dependencies, the ``dev`` group and the selected groups and extras,
        all installed alongside.

        Empty unless ``resolution`` is ``lowest-direct``.
        """
        if self.resolution != "lowest-direct":
            return []
        requirements = list(self.test_dependencies)
        program = validate_test_command(self.test_command)[0]
        if program not in PYTHON_COMMANDS and not _names_a_file(program):
            requirements.insert(0, program)
        bounded = {
            name for r in requirements + self._project_requirements() if (name := _bounded_name(r))
        }
        return [
            r
            for r in requirements
            if (name := _requirement_name(r)) is not None
            and not _looks_like_a_path_or_url(r)
            and name not in bounded
        ]

    def _project_requirements(self) -> list[str]:
        """What the environment installs from the project: dependencies, groups, extras."""
        try:
            with open(self.working_dir / "pyproject.toml", "rb") as f:
                data = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError):
            return []

        def table(parent: object, key: str) -> dict[str, object]:
            value = parent.get(key) if isinstance(parent, dict) else None
            return value if isinstance(value, dict) else {}

        def strings(value: object) -> list[str]:
            return [r for r in value if isinstance(r, str)] if isinstance(value, list) else []

        project = table(data, "project")
        groups = table(data, "dependency-groups")
        extras = table(project, "optional-dependencies")
        found = strings(project.get("dependencies"))
        for name in ["dev", *self.groups]:
            found += strings(groups.get(name))
        for name in self.extras:
            found += strings(extras.get(name))
        return found

    def command_for(self, version: str) -> list[str]:
        """Return the argv to execute for one Python version.

        Falls back to building it on demand for a version that was not part
        of the plan when it was created.
        """
        try:
            return self.command_args[self.versions.index(version)]
        except ValueError:
            return build_test_command(self, version)

    @classmethod
    def from_options(
        cls,
        versions: list[str],
        working_dir: Path,
        config: TestudosConfig,
        options: RunOptions,
        package: str | None = None,
        prerelease_cycles: frozenset[str] = frozenset(),
    ) -> RunPlan:
        """Resolve CLI options against project configuration into a plan.

        CLI options win where they were given; the config supplies the rest.

        Every list is copied on the way in, so the plan never shares mutable
        state with the ``TestudosConfig`` it came from -- a workspace holds
        that config for the whole run and reads it again for coverage.
        """
        resolution = options.resolution or config.resolution or "locked"
        no_sources = resolve_flag(options.no_sources, config.no_sources)
        locked = resolve_flag(options.locked, config.locked)
        frozen = resolve_flag(options.frozen, config.frozen)
        if resolution != "locked" or no_sources:
            # A fresh resolution is the point: --locked would fail on it and
            # --frozen would quietly install the lock instead. A configured
            # setting gives way; one asked for alongside it is a mistake.
            asked = [
                flag
                for flag, on in (("--locked", options.locked), ("--frozen", options.frozen))
                if on
            ]
            if asked:
                fresh = f"--resolution {resolution}" if resolution != "locked" else "--no-sources"
                raise CommandValidationError(
                    f"{fresh} resolves outside uv.lock, so it cannot be combined with "
                    f"{' or '.join(asked)}"
                )
            locked = frozen = False
        plan = cls(
            versions=list(versions),
            test_command=config.test_command,
            test_args=list(config.test_args) + list(options.test_args or []),
            test_dependencies=(
                list(config.test_dependencies) + list(options.test_dependencies or [])
            ),
            groups=_merged(config.test_groups, options.groups),
            extras=_merged(config.test_extras, options.extras),
            locked=locked,
            frozen=frozen,
            resolution=resolution,
            no_sources=no_sources,
            editable=resolve_flag(options.editable, config.editable),
            exclude_newer=options.exclude_newer or config.exclude_newer,
            python_preference=options.python_preference or config.python_preference,
            working_dir=working_dir,
            parallel=resolve_flag(options.parallel, config.parallel),
            max_jobs=options.max_jobs if options.max_jobs is not None else config.max_jobs,
            max_concurrency=resolve_max_concurrency(
                options.max_concurrency, config.max_concurrency
            ),
            timeout=resolve_timeout(options, config),
            fail_fast=options.fail_fast,
            coverage=resolve_flag(options.coverage, config.coverage),
            coverage_source=_copy_list(options.coverage_source or config.coverage_source),
            default_index=options.default_index or config.default_index,
            index=_copy_list(options.index or config.index),
            find_links=_copy_list(options.find_links or config.find_links),
            no_index=resolve_flag(options.no_index, config.no_index),
            index_strategy=options.index_strategy or config.index_strategy,
            setup=resolve_flag(options.setup, config.setup),
            setup_timeout=options.setup_timeout or config.setup_timeout or DEFAULT_SETUP_TIMEOUT,
            junit_dir=_junit_dir(options.junit_xml or config.junit_xml),
            package=package,
            allow_failure=allowed_failures(
                versions,
                _merged(config.allow_failure, options.allow_failure),
                prerelease_cycles,
            ),
            deadline_at=options.deadline_at,
            requires_python=project_requires_python(working_dir),
        )
        if resolve_flag(options.require_pinned, config.require_pinned):
            unpinned = plan.unpinned_dependencies
            if unpinned:
                raise CommandValidationError(
                    f"require-pinned is set, and {', '.join(unpinned)} would be resolved "
                    "outside the lockfile, to the newest release on every run. Add them to a "
                    "locked dependency group or extra (test-groups / test-extras), or pin "
                    "them with =="
                )
        return plan


# Words allow-failure takes besides version requests.
ALLOW_FAILURE_KEYWORDS = ("prerelease", "freethreaded")


def validate_allow_failure(entry: str) -> str:
    """Validate an ``allow-failure`` entry: a keyword or a version request.

    Raises:
        CommandValidationError: If it is neither
    """
    if entry in ALLOW_FAILURE_KEYWORDS:
        return entry
    try:
        return PythonVersion.request(entry)
    except InvalidPythonVersionError as e:
        raise CommandValidationError(
            f"Invalid allow-failure entry '{entry}': expected a version or one of "
            f"{', '.join(ALLOW_FAILURE_KEYWORDS)} ({e})"
        ) from e


def allowed_failures(
    versions: list[str], entries: list[str], prerelease_cycles: frozenset[str] = frozenset()
) -> list[str]:
    """The versions a run may let fail.

    A version entry matches its cycle and build (``3.15`` matches ``3.15``
    and ``3.15.0b1``, not ``3.15t``); ``prerelease`` matches pre-release
    requests and the cycles auto-detection found unreleased
    (``prerelease_cycles``); ``freethreaded`` matches every ``t`` build.

    Raises:
        CommandValidationError: If an entry is neither a keyword nor a version
    """
    wanted = [validate_allow_failure(entry) for entry in entries]
    allowed = []
    for version in versions:
        try:
            parsed = PythonVersion.parse(version)
        except InvalidPythonVersionError:
            continue
        for entry in wanted:
            if entry == "prerelease":
                # By cycle, so an unreleased cycle's free-threaded build and an
                # explicit `--python 3.16` both match it.
                match = parsed.is_prerelease or (
                    parsed.implementation == "cpython"
                    and f"{parsed.major}.{parsed.minor}" in prerelease_cycles
                )
            elif entry == "freethreaded":
                match = parsed.freethreaded
            else:
                named = PythonVersion.parse(entry)
                match = (named.major, named.minor, named.freethreaded, named.implementation) == (
                    parsed.major,
                    parsed.minor,
                    parsed.freethreaded,
                    parsed.implementation,
                )
            if match:
                allowed.append(version)
                break
    return allowed


def uv_index_options(
    *,
    exclude_newer: str | None = None,
    no_index: bool = False,
    default_index: str | None = None,
    index: list[str] | None = None,
    find_links: list[str] | None = None,
    index_strategy: str | None = None,
) -> list[str]:
    """The uv options that say where packages come from, and how new they may be.

    Every uv command a run makes takes these -- each test environment, and
    the coverage testudos runs on the host to read the project's
    configuration, combine and report -- so a private index or an
    ``exclude-newer`` reaches all of them, not only the environments.

    Raises:
        CommandValidationError: If any value fails validation
    """
    options: list[str] = []
    if exclude_newer:
        options.extend(["--exclude-newer", validate_exclude_newer(exclude_newer)])
    if no_index:
        options.append("--no-index")
    if default_index:
        options.extend(["--default-index", validate_index_url(default_index)])
    for url in index or []:
        options.extend(["--index", validate_index_url(url)])
    for location in find_links or []:
        options.extend(["--find-links", validate_find_links(location)])
    if index_strategy:
        options.extend(["--index-strategy", validate_index_strategy(index_strategy)])
    return options


def config_uv_options(config: TestudosConfig) -> list[str]:
    """:func:`uv_index_options` from a package's configuration alone.

    For the ``coverage`` subcommands, which have no run to take them from.
    """
    return uv_index_options(
        exclude_newer=config.exclude_newer,
        no_index=bool(config.no_index),
        default_index=config.default_index,
        index=config.index,
        find_links=config.find_links,
        index_strategy=config.index_strategy,
    )


def _environment_command(
    plan: RunPlan, version: str, *, offline: bool = False
) -> tuple[list[str], list[str]]:
    """The ``uv run`` that builds one version's environment, up to the command.

    Everything that decides what the environment holds -- the interpreter,
    the lockfile, groups, extras, indexes, ``--with`` packages -- and where it
    runs. :func:`build_test_command` appends the test command to it, and
    :func:`build_setup_command` a probe, so the setup phase builds exactly the
    environment the tests then run in.

    Inputs are validated before the command is built, to catch values that
    would otherwise produce a confusing uv failure. That is not a security
    boundary: the argv runs with ``shell=False``, so there is no shell for a
    metacharacter to reach (see the module docstring).

    ``offline`` adds ``--offline``: the test phase after setup builds its
    environment from what setup put in uv's cache and reaches no index.

    Returns:
        The argv so far, and the test command split into its words

    Raises:
        CommandValidationError: If any input fails validation
    """
    # Validate all inputs. Test arguments are passed through untouched: they
    # sit after the command name, where uv stops parsing its own flags, and
    # nothing here reaches a shell.
    validated_version = validate_version(version)
    command_parts = validate_test_command(plan.test_command)
    program = command_parts[0]

    cmd = [
        "uv",
        "run",
        "--isolated",
        *(["--offline"] if offline else []),
        f"--python={python_request(validated_version, plan.requires_python)}",
    ]

    # Which interpreter satisfies --python. By default uv takes a system
    # Python of the right minor version if one is installed, so the patch
    # release tested -- 3.12.3 or 3.12.11 -- depends on the runner image.
    if plan.python_preference:
        if plan.python_preference not in PYTHON_PREFERENCES:
            raise CommandValidationError(
                f"Invalid python-preference: '{plan.python_preference}'. "
                f"Valid values are: {', '.join(sorted(PYTHON_PREFERENCES))}"
            )
        cmd.extend(["--python-preference", plan.python_preference])

    # The lockfile and what to install from it. Groups and extras come from
    # uv.lock, pinned; --with packages below do not.
    if plan.locked and plan.frozen:
        raise CommandValidationError(
            "--locked and --frozen cannot be combined: --locked checks uv.lock is up to "
            "date, --frozen uses it without checking"
        )
    if plan.resolution not in RESOLUTIONS:
        raise CommandValidationError(
            f"Invalid resolution: '{plan.resolution}'. Valid values are: {', '.join(RESOLUTIONS)}"
        )
    fresh = plan.resolution != "locked" or plan.no_sources
    if fresh and (plan.locked or plan.frozen):
        raise CommandValidationError(
            "A resolution other than the lock's, or --no-sources, cannot be combined with "
            "--locked or --frozen"
        )
    if plan.locked:
        cmd.append("--locked")
    if plan.frozen:
        cmd.append("--frozen")
    # Outside uv.lock: --upgrade so the lock's versions are not preferred,
    # and the strategy. uv does not write the lock under --isolated.
    if plan.resolution != "locked":
        cmd.extend(["--upgrade", "--resolution", plan.resolution])
    if plan.no_sources:
        cmd.append("--no-sources")
    if not plan.editable:
        cmd.append("--no-editable")
    for group in plan.groups:
        cmd.extend(["--group", validate_dependency_name(group, "group")])
    for extra in plan.extras:
        cmd.extend(["--extra", validate_dependency_name(extra, "extra")])
    # Where packages come from, and how new they may be.
    cmd.extend(plan.host_uv_options)

    # Ensure the test command is installed in the isolated environment.
    # Without --with, uv may use a globally installed tool (e.g., pytest from uv tool)
    # which runs in a separate environment and cannot access the project's dependencies.
    # Only the program is a package to install; the words after it are its
    # arguments. An interpreter is always present, and a script in the
    # project is already there, so neither is installed.
    if program not in PYTHON_COMMANDS and not _names_a_file(program):
        cmd.extend(["--with", program])

    if plan.coverage:
        # The same coverage the host combines and reports with: data files
        # carry a schema version that another release may not read.
        cmd.extend(["--with", f"coverage=={coverage_version()}"])

    # `uv run --isolated` installs the project, its runtime dependencies and
    # its `dev` group. Anything else the suite needs and the project does not
    # declare -- a pytest plugin, say -- is named here, outside the lockfile.
    for requirement in validate_test_dependencies(plan.test_dependencies):
        cmd.extend(["--with", requirement])

    if plan.working_dir:
        cmd.extend(["--directory", str(plan.working_dir)])

    return cmd, command_parts


# What the setup phase runs in the environment: it reports the exact
# interpreter uv picked, which no other step can see.
SETUP_PROBE = "import platform; print(platform.python_version())"


def build_setup_command(plan: RunPlan, version: str, *, offline: bool = False) -> list[str]:
    """Build the setup command for one Python version of a plan.

    The same ``uv run`` as the test command, so it downloads the interpreter
    and installs the same environment into uv's cache, with a probe in place
    of the suite. The test run that follows then builds its environment from
    a warm cache, and its timeout measures the tests.

    ``offline`` builds the check that follows setup: the same probe run
    ``--offline``, which succeeds only if the test phase can rebuild the
    environment from the cache -- not so with no cache to keep
    (``UV_NO_CACHE``), or a requirement uv cannot resolve offline.

    Args:
        plan: The execution plan
        version: Python version to build the command for
        offline: Build the offline check rather than the setup itself

    Returns:
        List of command arguments
    """
    cmd, _ = _environment_command(plan, version, offline=offline)
    return [*cmd, "python", "-c", SETUP_PROBE]


def build_test_command(plan: RunPlan, version: str, *, offline: bool | None = None) -> list[str]:
    """Build the uv run command for one Python version of a plan.

    This is the only place a test command is constructed. Both the executor
    and the dry-run preview go through it, so what is printed is always what
    would be run.

    Args:
        plan: The execution plan supplying the command, args and uv options
        version: Python version to build the command for (e.g., "3.11")
        offline: Whether to run ``--offline``; by default, when the plan has a
            setup phase to fill uv's cache first

    Returns:
        List of command arguments

    Raises:
        CommandValidationError: If any input fails validation
    """
    # After a setup phase the environment is in uv's cache, so the tests run
    # without the network: nothing resolves differently between the two, and
    # the suite runs without the index credentials setup needed (see
    # without_uv_credentials).
    cmd, command_parts = _environment_command(
        plan, version, offline=plan.setup if offline is None else offline
    )

    if plan.coverage:
        # Run tests through coverage
        coverage_data_file = get_coverage_data_path(plan.working_dir or Path("."), version)
        # The default is resolved in resolve_coverage_settings(), which
        # detects the project's layout and warns when the result does not
        # exist. This stays only as a backstop for a plan built directly.
        source_dirs = plan.coverage_source or detect_coverage_source(plan.working_dir or Path("."))
        if not plan.editable:
            # The code runs from site-packages: measured by import name, and
            # mapped back to these directories when combined (_installed_roots).
            source_dirs = installed_sources(plan.working_dir, source_dirs)[0]

        cmd.extend(["coverage", "run"])
        # The project's config plus `patch = ["subprocess"]`, written before
        # the run, so tests run in subprocesses -- pytest-xdist workers -- are
        # measured too.
        cmd.append(f"--rcfile={run_config_path(plan.working_dir or Path('.'))}")
        cmd.extend(
            [
                f"--data-file={coverage_data_file}",
                f"--source={','.join(source_dirs)}",
                "--branch",
            ]
        )
        cmd.extend(_coverage_target(command_parts))
    else:
        cmd.extend(command_parts)

    cmd.extend(plan.test_args)

    # After the user's own arguments, so this report path wins over one they
    # pass themselves. A suite that is not pytest gets a report written by
    # testudos instead, after the run (testudos.junit).
    if plan.junit_dir is not None and runs_pytest(command_parts):
        report = junit_path(plan.working_dir, plan.junit_dir, version, plan.package)
        cmd.extend(
            [
                f"--junitxml={report}",
                "-o",
                f"junit_suite_name={junit_suite_name(version, plan.package)}",
            ]
        )

    return cmd


def _coverage_target(command_parts: list[str]) -> list[str]:
    """Render a test command as the thing ``coverage run`` should execute.

    ``coverage run`` takes a script, or ``-m`` and a module — it is the
    interpreter, so it cannot be handed one. The three shapes a test command
    comes in each map to one of those:

    * ``python -m unittest discover`` -> ``-m unittest discover``. Passing
      this through unchanged would ask coverage to run a module named
      ``python``.
    * ``python script.py`` -> ``script.py``.
    * ``./run-tests`` -> ``./run-tests``: a program named by path is a script,
      and coverage runs it as one. ``-m ./run-tests`` names no module.
    * ``pytest -x`` -> ``-m pytest -x``, since a console script is reached as
      a module under coverage.

    Args:
        command_parts: The test command, already split into argv words

    Returns:
        The argv words to append after ``coverage run``'s own options
    """
    program, *rest = command_parts

    if program in PYTHON_COMMANDS:
        # Drop the interpreter; coverage is the interpreter now.
        return rest

    if _names_a_file(program):
        return command_parts

    return ["-m", *command_parts]


_DURATION = re.compile(r"^(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?:(?P<s>\d+)s?)?$")


def parse_duration(text: str) -> float:
    """``90``, ``90s``, ``50m``, ``1h30m`` -> seconds.

    Raises:
        ValueError: If it is not a duration, or is zero
    """
    match = _DURATION.match(text.strip())
    if not text.strip() or match is None:
        raise ValueError(f"'{text}' is not a duration like 90, 90s, 50m or 1h30m")
    seconds = int(match["h"] or 0) * 3600 + int(match["m"] or 0) * 60 + int(match["s"] or 0)
    if seconds <= 0:
        raise ValueError(f"A deadline must be longer than zero, got '{text}'")
    return float(seconds)
