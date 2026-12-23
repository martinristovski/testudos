"""What a run will do: options merged with configuration into a plan.

``RunOptions`` is what the user asked for; ``RunPlan.from_options()`` merges
it with ``[tool.testudos]`` into the plan the executor runs. Every ``uv run``
argv comes from :func:`build_test_command` and :func:`build_setup_command`,
here, so dry runs and execution share the same builder.

Security note:
    Commands are always executed as an argv list with shell=False, so shell
    metacharacters are inert bytes: there is no shell for them to reach. The
    validation below is not a second boundary -- it catches values that would
    otherwise produce a confusing `uv` failure. See docs/ARCHITECTURE.md.
"""

from __future__ import annotations

import configparser
import functools
import os
import re
import shlex
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from packaging.markers import InvalidMarker, Marker, default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from testudos.config import (
    ALLOW_FAILURE_KEYWORDS,
    RESOLUTIONS,
    TestudosConfig,
    file_signature,
    find_workspace_root,
    is_valid_dependency_name,
    read_toml,
    toml_strings,
    toml_table,
)
from testudos.coverage import (
    CoverageCommand,
    coverage_requirement,
    detect_coverage_source,
    get_coverage_data_path,
    run_config_path,
)
from testudos.cpus import default_max_concurrency, resolve_max_concurrency
from testudos.python_version import PATCH_RELEASES, InvalidPythonVersionError, PythonVersion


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


# The userinfo of a URL: `https://user:token@host`, `git+https://token@host`.
# A slash before the `@` means it is in the path (`repo.git@main`), not here.
# It runs to the last `@` before the host, as a URL parser reads it, so a
# token with a raw `@` in it goes whole.
_URL_USERINFO = re.compile(r"(?P<scheme>\b[A-Za-z][A-Za-z0-9+.-]*://)[^/?#\s]+@")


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


# The variables uv reads a credential from, and nothing else from: an
# index's, a publish's, GitHub's (for Python downloads) and pyx's. A test
# phase run --offline needs none of them, and the suite is code from the
# pull request, so they are kept out of its reach.
_UV_CREDENTIAL_VARIABLE = re.compile(
    r"^(?:UV_(?:INDEX_[A-Z0-9_]+_(?:USERNAME|PASSWORD)|PUBLISH_(?:USERNAME|PASSWORD|TOKEN)"
    r"|GITHUB_TOKEN|API_KEY|AUTH_TOKEN)|PYX_(?:API_KEY|AUTH_TOKEN))$"
)

# The variables uv reads index URLs from. The offline phase keeps them, since
# uv looks up what setup cached by index URL, but without their userinfo: uv
# keys that cache on the URL without it. Not UV_FIND_LINKS, whose pages uv
# caches under the URL as written, credentials included.
_UV_INDEX_URL_VARIABLES = frozenset(
    {"UV_DEFAULT_INDEX", "UV_INDEX", "UV_INDEX_URL", "UV_EXTRA_INDEX_URL"}
)

# The other URLs uv is given, which an organisation's mirror or registry can
# put a credential in: where interpreters are downloaded from, and where a
# publish goes. The offline phase downloads and publishes nothing.
_UV_OTHER_URL_VARIABLE = re.compile(
    r"^UV_(?:[A-Z0-9]+_INSTALL_MIRROR|ASTRAL_MIRROR_URL|PUBLISH_URL|PUBLISH_CHECK_URL)$"
)


def without_uv_credentials(env: dict[str, str]) -> dict[str, str]:
    """``env`` without the credentials uv reads.

    For a test phase after setup, which runs ``uv run --offline`` from the
    cache setup filled: uv needs no credential, and the suite must not be able
    to read one. ``UV_INDEX_<NAME>_USERNAME`` / ``_PASSWORD`` and
    ``UV_PUBLISH_*``, ``UV_GITHUB_TOKEN`` and uv's and pyx's API tokens go,
    and the URLs in ``UV_DEFAULT_INDEX``, ``UV_INDEX``, ``UV_INDEX_URL``,
    ``UV_EXTRA_INDEX_URL``, the ``UV_*_INSTALL_MIRROR`` variables and
    ``UV_PUBLISH_URL`` lose their userinfo; everything else stays, the
    variables of other tools (pip's, Poetry's, twine's) included, which uv
    does not read.
    """

    def has_url(name: str) -> bool:
        return name in _UV_INDEX_URL_VARIABLES or bool(_UV_OTHER_URL_VARIABLE.match(name))

    return {
        name: _URL_USERINFO.sub(r"\g<scheme>", value) if has_url(name) else value
        for name, value in env.items()
        if not _UV_CREDENTIAL_VARIABLE.match(name)
    }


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
    return _python_request(version, requires_python)


# Cached: every plan asks once per version for each command it renders, and
# every member of a uv workspace asks with the same requires-python. Behind a
# plain function, which keeps its argument types at the call sites.
@functools.cache
def _python_request(version: str, requires_python: str | None) -> str:
    match = _CYCLE_REQUEST.fullmatch(version)
    if not requires_python or match is None:
        return version
    try:
        specifier = SpecifierSet(requires_python)
    except InvalidSpecifier:
        return version
    major, minor = match.groups()
    releases = (f"{major}.{minor}.{patch}" for patch in range(PATCH_RELEASES))
    if all(specifier.contains(release) for release in releases):
        return version
    return f"{specifier},=={major}.{minor}.*"


def _requires_python(pyproject: Mapping[str, object]) -> str | None:
    value = toml_table(pyproject, "project").get("requires-python")
    if not isinstance(value, str):
        return None
    try:
        SpecifierSet(value)
    except InvalidSpecifier:
        return None
    return value


def _uv_workspace(pyproject: Mapping[str, object]) -> Mapping[str, object] | None:
    # None, not {}: an empty [tool.uv.workspace] still declares a workspace.
    workspace = toml_table(pyproject, "tool", "uv").get("workspace")
    return workspace if isinstance(workspace, Mapping) else None


def _glob_dirs(root: Path, patterns: object) -> set[Path]:
    """The directories under ``root`` a workspace's member or exclude globs name."""
    return {
        d.resolve() for pattern in toml_strings(patterns) for d in root.glob(pattern) if d.is_dir()
    }


def _described(directories: list[Path]) -> tuple[str | None, list[str]]:
    """What some projects' pyproject.toml files say of them, each read once.

    Their ``requires-python``, joined with commas, which intersects them (a
    missing or malformed one is left out), and their ``[project]`` names.
    """
    specifiers: dict[str, None] = {}
    names = set()
    for directory in directories:
        pyproject = read_toml(directory / "pyproject.toml")
        specifier = _requires_python(pyproject)
        if specifier:
            specifiers[specifier] = None
        name = toml_table(pyproject, "project").get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return ",".join(specifiers) or None, sorted(names)


class UvWorkspaces:
    """The uv workspaces a set of plans belongs to, each worked out once.

    Every member's plan joins the whole workspace's ``requires-python``, and
    working that out globs the members and reads each one's pyproject.toml,
    so planning N members one at a time would read N * N files. A
    ``MultiPackageRunner`` shares one of these between its packages' plans,
    for as long as it holds their configuration.
    """

    def __init__(self) -> None:
        # Each uv workspace's root, with its members' directories (the root's
        # included), the requires-python they join to and their names.
        self._found: dict[Path, tuple[frozenset[Path], str | None, list[str]]] = {}

    def describe(self, working_dir: Path) -> tuple[str | None, list[str]]:
        """The requires-python uv holds a project to, and the packages it builds from source.

        The project's own and, in a uv workspace, every member's: the
        specifiers joined (see :func:`project_requires_python`), and the
        ``[project]`` names.

        The project's uv workspace is the nearest directory at or above it
        whose pyproject.toml has ``[tool.uv.workspace]``, when the project is
        that root or one of its members.
        """
        working_dir = working_dir.resolve()
        for root in (working_dir, *working_dir.parents):
            workspace = _uv_workspace(read_toml(root / "pyproject.toml"))
            if workspace is None:
                continue
            if root not in self._found:
                members = {
                    d
                    for d in _glob_dirs(root, workspace.get("members"))
                    if (d / "pyproject.toml").is_file()
                }
                members = (members - _glob_dirs(root, workspace.get("exclude"))) | {root}
                self._found[root] = (frozenset(members), *_described(sorted(members)))
            members_of_root, joined, names = self._found[root]
            if working_dir in members_of_root:
                return joined, names
            break
        return _described([working_dir])

    def requires_python(self, working_dir: Path) -> str | None:
        """See :func:`project_requires_python`."""
        return self.describe(working_dir)[0]


def project_requires_python(
    working_dir: Path, *, uv_workspaces: UvWorkspaces | None = None
) -> str | None:
    """The ``requires-python`` uv holds the project's interpreter to, or None.

    The project's own -- and in a uv workspace, every member's, since uv
    checks a member's interpreter against the whole workspace's: a sibling's
    ``>=3.12.4`` refuses a 3.12.3 for a member that says ``>=3.11``. Joined
    with commas, which intersects them. A missing or malformed one is left
    out: version resolution reports it, and a plan built for named versions
    does not need it.

    Never raises.

    Args:
        working_dir: The project's directory
        uv_workspaces: Workspaces already worked out, to share with other
            plans; without them, the project's workspace is read afresh
    """
    if uv_workspaces is None:
        uv_workspaces = UvWorkspaces()
    return uv_workspaces.requires_python(working_dir)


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
        raise CommandValidationError(
            f"Test command '{redact_credentials(command)}' could not be parsed: {e}"
        ) from e

    if not parts:
        raise CommandValidationError("Test command cannot be empty")

    if parts[0].startswith("-"):
        raise CommandValidationError(
            f"Test command '{redact_credentials(command)}' starts with '-', which `uv run` "
            "reads as one of its own options rather than as the command to run. Name the "
            'program first, for example test-command = "python -m pytest".'
        )

    return parts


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

    # uv would read it as one of its own options, the same trap
    # validate_test_command() guards against.
    if value.startswith("-"):
        raise CommandValidationError(
            f"Test dependency '{redact_credentials(value)}' starts with '-', which `uv run` "
            "reads as one of its own options rather than as a package to install."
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


class LockedPackage(NamedTuple):
    """One entry for a package in a lockfile.

    ``version`` is None for one uv cannot state, a local project's dynamic
    one. ``markers`` are the environments the entry is for, any one of them,
    when the lock forks and holds the package more than once; empty for all.
    """

    version: Version | None
    markers: tuple[Marker, ...] = ()


# What a lockfile pins: each package's entries, by canonical name.
LockedVersions = Mapping[str, frozenset[LockedPackage]]


def locked_versions(working_dir: Path) -> LockedVersions:
    """The packages ``uv.lock`` pins for a project, and the versions it pins them to.

    The project's own lockfile, else its uv workspace's, which is where uv
    keeps it for a member. Empty without one, or when it will not read.
    """
    candidates = [working_dir / "uv.lock"]
    root = find_workspace_root(working_dir)
    if root is not None:
        candidates.append(root / "uv.lock")
    for lock in candidates:
        versions = _lock_versions(lock)
        if versions is not None:
            return versions
    return {}


# Each lockfile's versions, with the file_signature() they were read at. Every
# member of a uv workspace shares the root's lock, a plan asks for it more than
# once, and parsing takes time in proportion to the lock's size, so a large
# workspace would otherwise parse one large file once per package per question.
_LOCK_VERSIONS: dict[Path, tuple[tuple[int, int, int], LockedVersions]] = {}


def _lock_versions(lock: Path) -> LockedVersions | None:
    """What one lockfile pins, or None if it will not read.

    Read once per version of the file (:func:`~testudos.config.file_signature`).
    """
    try:
        signature = file_signature(lock)
    except OSError:
        return None
    cached = _LOCK_VERSIONS.get(lock)
    if cached is not None and cached[0] == signature:
        return cached[1]
    try:
        with open(lock, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    packages = data.get("package")
    found: dict[str, set[LockedPackage]] = {}
    for entry in packages if isinstance(packages, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            found.setdefault(canonicalize_name(entry["name"]), set()).add(
                LockedPackage(
                    _locked_version(entry.get("version")),
                    _resolution_markers(entry.get("resolution-markers")),
                )
            )
    versions = {name: frozenset(pinned) for name, pinned in found.items()}
    _LOCK_VERSIONS[lock] = (signature, versions)
    return versions


def _locked_version(value: object) -> Version | None:
    try:
        return Version(value) if isinstance(value, str) else None
    except InvalidVersion:
        return None


def _resolution_markers(value: object) -> tuple[Marker, ...]:
    """The environments a lock entry is for; every one when any cannot be read."""
    try:
        return tuple(Marker(marker) for marker in toml_strings(value))
    except InvalidMarker:
        return ()


# What a marker is evaluated against: PEP 508's variables, for one interpreter.
MarkerEnvironment = Mapping[str, str]

# The variables whose value a cycle leaves open: `3.12` can be any 3.12.x.
_PATCH_VARIABLES = ("python_full_version", "implementation_version")


def _marker_environments(
    version: str, requires_python: str | None, every_patch: bool
) -> list[MarkerEnvironment]:
    """The environments a request for ``version`` can run in, for evaluating markers.

    One, unless the request is a cycle and ``every_patch`` asks for each of
    its releases that ``requires_python`` admits, uv being free to pick any.
    The platform is this one, where uv runs them.
    """
    parsed = PythonVersion.parse(version)
    release = re.search(r"[0-9]+\.[0-9]+\.([0-9]+)", version)
    if release is not None:
        fulls = [parsed.with_patch(int(release[1]))]
    elif every_patch and not parsed.is_prerelease:
        fulls = [parsed.with_patch(patch) for patch in range(PATCH_RELEASES)]
        admitted = SpecifierSet(requires_python or "")
        fulls = [full for full in fulls if admitted.contains(full)] or fulls
    else:
        fulls = [parsed.with_patch()]
    pypy = parsed.implementation == "pypy"
    host = {name: str(value) for name, value in default_environment().items()}
    # PyPy has its own release number. Neither the requested language
    # version nor the interpreter running testudos tells us which one uv
    # will select. Leave it unknown until the target exists.
    host.pop("implementation_version", None)
    return [
        {
            **host,
            "python_version": f"{parsed.major}.{parsed.minor}",
            "python_full_version": full,
            **({} if pypy else {"implementation_version": full}),
            "implementation_name": parsed.implementation,
            "platform_python_implementation": "PyPy" if pypy else "CPython",
        }
        for full in fulls
    ]


def _marker(requirement: str) -> Marker | None:
    try:
        return Requirement(requirement).marker
    except InvalidRequirement:
        return None


def _applies(marker: Marker | None, environment: MarkerEnvironment) -> bool | None:
    """None when a PyPy implementation release is needed before uv selects it."""
    if marker is None:
        return True
    if "implementation_version" not in environment and "implementation_version" in str(marker):
        # Marker.evaluate fills missing variables from the host interpreter.
        return None
    return marker.evaluate(dict(environment))


def _entries_for(
    entries: frozenset[LockedPackage], environment: MarkerEnvironment
) -> frozenset[LockedPackage]:
    """The lock's entries for a package that one environment can install.

    All of them when none says it is for this one, or a marker names an
    extra, which is how uv writes the forks of ``[tool.uv] conflicts``.
    """
    applying = frozenset(
        entry
        for entry in entries
        if not entry.markers
        or any("extra" in str(m) or _applies(m, environment) is not False for m in entry.markers)
    )
    return applying or entries


def _lock_decides(requirement: str, locked: LockedVersions, environment: MarkerEnvironment) -> bool:
    """Whether the lockfile's version of a package is the one a requirement gets.

    uv prefers the locked version for a ``--with`` requirement that admits
    it, and resolves one that does not afresh: ``pytest>=9`` beside a locked
    8.3.5 takes the newest release. Where more than one locked version could
    be the environment's (:func:`_entries_for`), all must be admitted.
    """
    try:
        parsed = Requirement(requirement)
    except InvalidRequirement:
        return False
    entries = locked.get(canonicalize_name(parsed.name))
    if entries is None:
        return False
    return not parsed.specifier or all(
        entry.version is not None and parsed.specifier.contains(entry.version, prereleases=True)
        for entry in _entries_for(entries, environment)
    )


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

    Pinned means ``==`` (or ``===``) one version, or a direct reference -- a
    URL, a path, a wheel; anything else, ``>=`` and ``==8.*`` included,
    resolves to the newest match.
    """
    if _looks_like_a_path_or_url(requirement):
        return False
    try:
        parsed = Requirement(requirement)
    except InvalidRequirement:
        return False
    if parsed.url:
        return False
    return not any(
        spec.operator == "===" or (spec.operator == "==" and not spec.version.endswith(".*"))
        for spec in parsed.specifier
    )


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


@dataclass
class RunOptions:
    """Options for a test run.

    Attributes:
        parallel: Whether to run tests in parallel, or None to take whatever
            the configuration says. As with ``timeout``, an absence and a
            refusal are different pieces of intent: None means "the user said
            nothing" and defers to config, False means "--no-parallel" and
            overrides it.
        max_concurrency: Ceiling on uv processes in flight at once across the
            whole run, packages included (None = one per CPU)
        fail_fast: Stop on first failure (sequential mode only)
        verbose: Show verbose output
        dry_run: Only show what would be executed, don't run tests
        timeout: Timeout in seconds per Python version; 0 for none, which
            refuses a configured timeout, or None to take whatever the
            configuration says. An absence and a refusal are different
            intent, and only the merge may collapse them
        coverage: Whether to collect coverage data, or None to take whatever
            the configuration says
        coverage_source: What coverage measures (``--coverage-source``),
            replacing the project's own coverage config's choice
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
        capture_output: Keep each version's output in its result. Off streams
            it to the terminal instead, which only a sequential run of one
            package can do: parallel versions and a workspace always capture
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
    max_concurrency: int | None = None
    fail_fast: bool = True
    verbose: bool = False
    dry_run: bool = False
    timeout: float | None = None
    coverage: bool | None = None
    coverage_source: list[str] | None = None
    test_dependencies: list[str] | None = None
    test_args: list[str] | None = None
    groups: list[str] | None = None
    extras: list[str] | None = None
    locked: bool | None = None
    frozen: bool | None = None
    capture_output: bool = True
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


def filesystem_safe(name: str) -> str:
    """A package name as one path component: ``shared (libs/a)`` -> ``shared-libs-a``."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "package"


def artifact_ids(keys: Sequence[tuple[str, ...]]) -> dict[tuple[str, ...], str]:
    """Unique matrix IDs or report directories, independent of selection order.

    Reserve every original spelling first so suffixes never displace an
    unrelated package. Compare after sanitizing, including on filesystems
    that ignore case.
    """
    names = {key: filesystem_safe("-".join(key)) for key in keys}
    reserved = {name.casefold() for name in names.values()}
    next_suffix: dict[str, int] = {}
    for key in sorted(names):
        name = names[key]
        folded = name.casefold()
        if folded not in next_suffix:
            next_suffix[folded] = 2
            continue
        number = next_suffix[folded]
        while f"{folded}-{number}" in reserved:
            number += 1
        names[key] = f"{name}-{number}"
        next_suffix[folded] = number + 1
    return names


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
        subdirectory = filesystem_safe(package) if package else working_dir.name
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


def imports_the_source_tree(plan: RunPlan) -> bool:
    """Whether the suite's interpreter puts the project's source tree first on ``sys.path``.

    Python puts the working directory there for ``-m`` and ``-c``, and a
    script's own directory for a script, whether it is given to ``python`` or
    run by path. ``coverage run`` does the same, and a console script becomes
    a module under it. So ``python check.py`` beside a root-level package
    imports the package from the checkout, while ``python tools/check.py``
    does not, and nor does a console script run directly (``pytest``).
    """
    command_parts = validate_test_command(plan.test_command)
    program = command_parts[0]
    if plan.coverage:
        words = _coverage_target(command_parts)
    elif program in PYTHON_COMMANDS:
        words = command_parts[1:]
    elif _names_a_file(program) and _is_python_script(plan.working_dir / program):
        words = command_parts
    else:
        return False
    return _runs_from_the_source_tree(plan.working_dir, [*words, *plan.test_args])


def _is_python_script(path: Path) -> bool:
    """Whether a program named by path runs as Python: ``uv run`` hands a ``.py``
    file to the interpreter, and anything else goes by its ``#!`` line."""
    if path.suffix == ".py":
        return True
    try:
        with open(path, "rb") as f:
            first = f.readline(256)
    except OSError:
        return False
    return first.startswith(b"#!") and b"python" in first


def _runs_from_the_source_tree(working_dir: Path, words: list[str]) -> bool:
    """:func:`imports_the_source_tree`, for the words after the interpreter."""
    remaining = iter(words)
    for word in remaining:
        if not word.startswith("-"):
            script = working_dir / word
            # A directory is itself put on the path, PYTHONSAFEPATH or not.
            return not script.is_dir() and script.resolve().parent in _source_roots(working_dir)
        # A cluster of flags, up to one that takes the rest as its value.
        for position, flag in enumerate(word[1:], start=2):
            if flag in "mc":
                return True
            if flag in "PI":
                # Already asked for a safe path.
                return False
            if flag in "WX":
                if position == len(word):
                    next(remaining, None)
                break
    return False


def _source_roots(working_dir: Path) -> set[Path]:
    """The directories that make the project's source importable when on ``sys.path``.

    Where the layout's packages are (``coverage.detect_coverage_source()``):
    ``src/`` in a src layout, whose root a script can sit in and still import
    its neighbours, and the project root in a flat one. A directory that is
    not a package could hold packages or be a namespace, so it counts as well
    as its parent. The root, when the layout says nothing.

    That names one place to measure, and takes any ``src/`` for a src layout.
    So a ``src/`` with no Python in it, an extension module's sources, is not
    counted here, and the root is whenever the project's own package is there.
    """
    working_dir = working_dir.resolve()
    src = working_dir / "src"
    roots: set[Path] = set()
    for source in detect_coverage_source(working_dir):
        path = (working_dir / source).resolve()
        if path == src and next(src.rglob("*.py"), None) is None:
            continue
        if path.is_dir() and not (path / "__init__.py").exists():
            roots.add(path)
        if path != src:
            roots.add(path.parent)
    if _holds_the_projects_package(working_dir):
        roots.add(working_dir)
    return roots or {working_dir}


def _holds_the_projects_package(directory: Path) -> bool:
    """Whether a project directory has the package or module its name says it builds.

    What a build backend looks for when it is told nothing: ``my_pkg/`` or
    ``my_pkg.py`` for ``my-pkg``, and ``ns/pkg/`` for ``ns.pkg``. A directory
    without an ``__init__.py`` is not one: it never hides the installed
    package, since Python takes a regular package over a namespace one.
    """
    pyproject = read_toml(directory / "pyproject.toml")
    name = toml_table(pyproject, "project").get("name")
    if not isinstance(name, str):
        name = toml_table(pyproject, "tool", "poetry").get("name")
    if not isinstance(name, str) or not name:
        return False
    if (directory / Path(*name.split(".")) / "__init__.py").is_file():
        return True
    try:
        entries = [
            e for e in directory.iterdir() if canonicalize_name(e.stem) == canonicalize_name(name)
        ]
    except OSError:
        return False
    return any(e.suffix == ".py" or (e / "__init__.py").is_file() for e in entries)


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

    0 is how either says "no timeout" -- TOML has no null, and ``--timeout 0``
    has to win over a configured one, so it cannot be the absence of a value.
    This is the only place the merge happens, since only here are both
    pieces of intent still visible.
    """
    if options.timeout is not None:
        return options.timeout or None
    if config.timeout is None:
        return DEFAULT_TIMEOUT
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
        working_dir: Working directory for test execution
        parallel: Whether tests will run in parallel
        max_concurrency: Ceiling on uv processes in flight at once: a
            property of the run rather than of this package. In a workspace
            one limiter is shared by every package, so the guarantee holds
            however many packages there are.
        timeout: Timeout in seconds per Python version (None = no timeout)
        fail_fast: Stop after the first failing version (sequential modes only)
        coverage: Whether coverage collection is enabled
        coverage_source: testudos' own coverage source, which replaces the
            project's choice; None leaves it to the project's coverage config,
            then the layout (``coverage._measuring()``)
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
        whole_matrix: Whether ``versions`` is every version the project is
            tested on -- auto-detected, or its own ``python-versions`` --
            rather than ones a caller picked (``--python``: one leg of a
            fan-out, or runs made one at a time and combined). Only then is
            a file left by another version an earlier run's leftover
        local_packages: The project's name and its uv workspace members',
            which uv builds from source: rebuilt when ``editable`` is off,
            since uv keeps a local project's wheel until its pyproject.toml
            changes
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
    working_dir: Path = Path(".")
    parallel: bool = False
    max_concurrency: int = field(default_factory=default_max_concurrency)
    timeout: float | None = None
    fail_fast: bool = True
    coverage: bool = False
    coverage_source: list[str] | None = None
    setup: bool = False
    setup_timeout: float | None = None
    junit_dir: Path | None = None
    package: str | None = None
    allow_failure: list[str] = field(default_factory=list)
    deadline_at: float | None = None
    resolution: str = "locked"
    no_sources: bool = False
    editable: bool = True
    local_packages: list[str] = field(default_factory=list)
    whole_matrix: bool = False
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
        # Renderings, for display and the JSON payload: a URL with credentials
        # in it is redacted here, and only here; the argv is not.
        self.commands = [redact_credentials(shlex.join(args)) for args in self.command_args]
        if self.setup:
            self.setup_commands = [
                redact_credentials(shlex.join(build_setup_command(self, version)))
                for version in self.versions
            ]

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
    def arguments(self) -> list[str]:
        """The arguments the test command runs with (:func:`command_arguments`)."""
        return command_arguments(self.test_command, self.test_args)

    @property
    def unpinned_dependencies(self) -> list[str]:
        """The ``--with`` requirements resolved fresh, to the newest release.

        uv installs these into each environment outside the lockfile, so
        without a version they take whatever the index offers on the day: a
        run can change with no change to the project, and a freshly published
        release reaches every pipeline at once. The test command itself is
        included when it is installed this way. One that admits the version
        ``uv.lock`` pins is left out, since that is the version uv takes
        (:func:`_lock_decides`). So is one another requirement here pins:
        ``pytest==8.4.2`` in ``test-dependencies`` decides the bare ``pytest``
        the test command adds.

        Each is judged in the environments of the plan's versions: uv skips a
        requirement whose marker is false there, so it neither resolves
        anything nor pins another.
        """
        requirements = self._with_requirements()
        # The lock pins only what a locked resolution installs from it.
        fresh = self.resolution != "locked" or self.no_sources
        locked = {} if fresh else locked_versions(self.working_dir)
        markers = {r: _marker(r) for r in requirements}
        names = {_requirement_name(r) for r in requirements}
        read = [
            *markers.values(),
            *(m for name in names if name for e in locked.get(name, ()) for m in e.markers),
        ]
        every_patch = any(variable in str(m) for m in read for variable in _PATCH_VARIABLES)
        unpinned: set[str] = set()
        for environment in self._marker_environments(every_patch):
            # A possible requirement needs a definite pin. An unknown
            # marker cannot dismiss a range or guarantee an exact version.
            applies = {r: _applies(m, environment) for r, m in markers.items()}
            pinned = {
                _requirement_name(r)
                for r, active in applies.items()
                if active and not _is_unpinned(r)
            }
            unpinned.update(
                r
                for r, active in applies.items()
                if active is not False
                and _is_unpinned(r)
                and _requirement_name(r) not in pinned
                and not _lock_decides(r, locked, environment)
            )
        return [redact_credentials(r) for r in requirements if r in unpinned]

    def _marker_environments(self, every_patch: bool) -> list[MarkerEnvironment]:
        """:func:`_marker_environments` of every version, or of this Python with none."""
        versions = self.versions or [f"{sys.version_info.major}.{sys.version_info.minor}"]
        return [
            environment
            for version in versions
            for environment in _marker_environments(version, self.requires_python, every_patch)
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
        requirements = self._with_requirements()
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

    def _with_requirements(self) -> list[str]:
        """What the commands pass to ``--with``: the test command, when it is a
        package, then ``test_dependencies`` (see :func:`_environment_command`)."""
        program = validate_test_command(self.test_command)[0]
        installed = program not in PYTHON_COMMANDS and not _names_a_file(program)
        return [*([program] if installed else []), *self.test_dependencies]

    def _project_requirements(self) -> list[str]:
        """What the environment installs from the project: dependencies, groups, extras."""
        data = read_toml(self.working_dir / "pyproject.toml")
        project = toml_table(data, "project")
        groups = toml_table(data, "dependency-groups")
        extras = toml_table(project, "optional-dependencies")
        found = toml_strings(project.get("dependencies"))
        for name in ["dev", *self.groups]:
            found += toml_strings(groups.get(name))
        for name in self.extras:
            found += toml_strings(extras.get(name))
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
        *,
        uv_workspaces: UvWorkspaces | None = None,
        whole_matrix: bool = False,
    ) -> RunPlan:
        """Resolve CLI options against project configuration into a plan.

        CLI options win where they were given; the config supplies the rest.
        ``uv_workspaces`` shares the uv workspaces' ``requires-python`` between
        the plans of one run (:func:`project_requires_python`).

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
        # What uv holds the interpreter to, and the packages it builds from
        # source: the project's and, in a uv workspace, every member's.
        requires_python, local_packages = (uv_workspaces or UvWorkspaces()).describe(working_dir)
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
            working_dir=working_dir,
            parallel=resolve_flag(options.parallel, config.parallel),
            max_concurrency=resolve_max_concurrency(
                options.max_concurrency, config.max_concurrency
            ),
            timeout=resolve_timeout(options, config),
            fail_fast=options.fail_fast,
            coverage=resolve_flag(options.coverage, config.coverage),
            coverage_source=_copy_list(options.coverage_source or config.coverage_source),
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
            requires_python=requires_python,
            local_packages=local_packages,
            whole_matrix=whole_matrix,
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


def _environment_command(
    plan: RunPlan, version: str, *, offline: bool = False
) -> tuple[list[str], list[str]]:
    """The ``uv run`` that builds one version's environment, up to the command.

    Everything testudos decides about what the environment holds -- the
    interpreter, the lockfile, groups, extras, ``--with`` packages -- and
    where it runs. Where packages come from, how new they may be and which
    interpreter satisfies ``--python`` are uv's own configuration, which it
    reads from the environment and the project.

    :func:`build_test_command` appends the test command to it, and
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
        # uv keeps the wheel it built for a local project until pyproject.toml
        # or setup.py changes, so a change to the sources alone would be
        # tested as the previous build. Rebuilt wherever uv may build --
        # setup, or the tests when there is none -- and reused offline.
        if not offline:
            for name in plan.local_packages:
                cmd.extend(["--refresh-package", name])
    for group in plan.groups:
        cmd.extend(["--group", validate_dependency_name(group, "group")])
    for extra in plan.extras:
        cmd.extend(["--extra", validate_dependency_name(extra, "extra")])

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
        cmd.extend(coverage_requirement())

    # `uv run --isolated` installs the project, its runtime dependencies and
    # its `dev` group. Anything else the suite needs and the project does not
    # declare -- a pytest plugin, say -- is named here, outside the lockfile.
    for requirement in validate_test_dependencies(plan.test_dependencies):
        cmd.extend(["--with", requirement])

    cmd.extend(["--directory", str(plan.working_dir)])

    return cmd, command_parts


def _after_the_tests(
    plan: RunPlan, version: str, online: bool
) -> tuple[list[str], dict[str, str] | None]:
    """The ``uv run`` that builds a version's environment again once its tests ran.

    The environment is the test command's, built the same way: from uv's
    cache after a setup. ``online`` is for a version whose tests had to run
    online (setup's offline check failed, ``TestResult.ran_online``): the
    cache cannot build its environment, so this does not try to.

    Returns:
        The argv up to the command, and the environment variables to run it
        with, None for testudos' own. Offline, uv needs no credential, so
        project code run this way gets none, as the test phase gets none;
        online, uv may need them to build the environment.

    Raises:
        CommandValidationError: As :func:`build_test_command` does
    """
    offline = plan.setup and not online
    argv, _ = _environment_command(plan, version, offline=offline)
    return argv, without_uv_credentials(dict(os.environ)) if offline else None


def host_coverage_command(plan: RunPlan, version: str, *, online: bool = False) -> CoverageCommand:
    """coverage on the host, run inside one version's environment.

    For a project whose coverage configuration names plugins
    (``coverage.run_config_plugins()``): coverage imports them to combine and
    to report, and they are installed where the tests ran, not beside the
    host's own coverage (``coverage.coverage_command()``). That environment
    (:func:`_after_the_tests`) holds the pinned coverage, since the plan
    measures with it.

    Raises:
        CommandValidationError: As :func:`build_test_command` does
    """
    argv, env = _after_the_tests(plan, version, online)
    return CoverageCommand([*argv, "coverage"], env)


# Prints the pytest an environment holds; fails in one without it.
PYTEST_VERSION_PROBE = "from importlib.metadata import version; print(version('pytest'))"


def build_pytest_version_command(
    plan: RunPlan, version: str, *, online: bool = False
) -> tuple[list[str], dict[str, str] | None]:
    """The command that prints which pytest a version's tests ran on, and its environment.

    Asked of the environment (:func:`_after_the_tests`) since nothing else
    knows: versions can lock different releases, and ``--with`` resolves one.
    ``-I`` keeps the project's own modules out of the answer.

    Raises:
        CommandValidationError: As :func:`build_test_command` does
    """
    argv, env = _after_the_tests(plan, version, online)
    return [*argv, "python", "-I", "-c", PYTEST_VERSION_PROBE], env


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


def build_test_command(
    plan: RunPlan,
    version: str,
    *,
    offline: bool | None = None,
    disable_pytest_cov: bool | None = None,
) -> list[str]:
    """Build the uv run command for one Python version of a plan.

    This is the only place a test command is constructed. Both the executor
    and the dry-run preview go through it. The executor can refine the
    pytest-cov switch once the target environment exists.

    Args:
        plan: The execution plan supplying the command, args and uv options
        version: Python version to build the command for (e.g., "3.11")
        offline: Whether to run ``--offline``; by default, when the plan has a
            setup phase to fill uv's cache first
        disable_pytest_cov: Whether to add --no-cov once the target pytest is known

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
        coverage_data_file = get_coverage_data_path(plan.working_dir, version)
        cmd.extend(["coverage", "run"])
        # The project's config plus `patch = ["subprocess"]`, written before
        # the run, so tests run in subprocesses -- pytest-xdist workers -- are
        # measured too. It says what to measure as well -- the plan's
        # coverage_source, else the project's own choice, else the layout --
        # since only coverage's reader, run when the file is written, knows
        # whether the project's config chooses (coverage._measuring).
        cmd.append(f"--rcfile={run_config_path(plan.working_dir)}")
        # No --branch: whether branches are measured is the project's
        # [run] branch, which the rcfile carries, so the percentage is the
        # one its own `coverage run` reports.
        cmd.append(f"--data-file={coverage_data_file}")
        cmd.extend(_coverage_target(command_parts))
    else:
        cmd.extend(command_parts)

    cmd.extend(plan.test_args)

    # pytest-cov, asked for by the project's own options, starts a coverage of
    # its own inside this one and takes over: the data file the run reports
    # from then records nothing, and a passing suite reads as 0%. Asking for
    # it means it is installed, so its switch is there to turn it off.
    if plan.coverage and runs_pytest(command_parts):
        if disable_pytest_cov is None:
            # A dry run previews the possible switch before the environment exists.
            disable_pytest_cov = any(asks_for_pytest_cov(plan, r) for r in PYTEST_READINGS)
        if disable_pytest_cov:
            cmd.append("--no-cov")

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


def _is_cov_option(word: str) -> bool:
    return word == "--cov" or word.startswith(("--cov=", "--cov-"))


# A pytest release, (major, minor).
PytestVersion = tuple[int, int]

# The releases that changed which configuration pytest reads, and so one for
# each way of reading it: 9.0 added pytest.toml, .pytest.toml and
# [tool.pytest]; 9.2 the [pytest] table in any other TOML file given to -c.
PYTEST_READINGS: tuple[PytestVersion, ...] = ((8, 0), (9, 0), (9, 2))

_PYTEST_TOML = ("pytest.toml", ".pytest.toml")
_SHARED_WITH_OTHER_TOOLS = ("pyproject.toml", "tox.ini", "setup.cfg")

# pytest's `-c`, alone or after other short options that take no value
# (`-vc FILE`), with the file attached (`-cFILE`, `-c=FILE`) or not.
_SHORT_CONFIG_OPTION = re.compile(r"-[hlqsvxV]*c(?P<file>.*)", re.DOTALL)


def _selected_config(working_dir: Path, words: Sequence[str]) -> Path | None:
    """The configuration file ``-c`` / ``--config-file`` names, the last one given.

    pytest refuses a file that is missing or a directory, so what looks like
    one names no configuration: it is another program's ``-c``, such as
    ``python -c CODE``.
    """
    selected: str | None = None
    for word, following in zip(words, [*words[1:], ""], strict=False):
        if word == "--":
            break
        short = _SHORT_CONFIG_OPTION.fullmatch(word)
        if word == "--config-file" or (short is not None and not short["file"]):
            selected = following
        elif word.startswith("--config-file="):
            selected = word.partition("=")[2]
        elif short is not None:
            selected = short["file"].removeprefix("=")
    if not selected:
        return None
    path = working_dir / selected
    try:
        return path if path.exists() and not path.is_dir() else None
    except OSError:  # code, too long for a file name
        return None


def _toml_addopts(path: Path, pytest: PytestVersion) -> object | None:
    """The ``addopts`` in a TOML file as ``pytest`` reads it, or None if it holds no settings."""
    document = read_toml(path)
    native = pytest >= (9, 0)
    if native and path.name in _PYTEST_TOML:
        # pytest's whatever it holds, like pytest.ini.
        return toml_table(document, "pytest").get("addopts", "")
    tool = toml_table(document, "tool", "pytest")
    if "ini_options" in tool:
        return toml_table(tool, "ini_options").get("addopts", "")
    if native and tool:
        return tool.get("addopts", "")
    if pytest >= (9, 2) and path.name != "pyproject.toml" and "pytest" in document:
        return toml_table(document, "pytest").get("addopts", "")
    return None


def _ini_addopts(path: Path, pytest: PytestVersion) -> object | None:
    """:func:`_toml_addopts` for a ``.ini`` or ``.cfg`` file."""
    parser = configparser.RawConfigParser()
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error, UnicodeDecodeError):
        return None
    section = "tool:pytest" if path.suffix == ".cfg" else "pytest"
    # pytest.ini is pytest's whatever it holds; the files it shares with other
    # tools only when they have a section for it.
    always = path.name == "pytest.ini" or (path.name == ".pytest.ini" and pytest >= (9, 0))
    if not parser.has_section(section) and not always:
        return None
    return parser.get(section, "addopts", fallback="")


def _addopts_of(path: Path, pytest: PytestVersion) -> list[str] | None:
    """The ``addopts`` one file sets, as ``pytest`` reads it, or None if it holds no settings."""
    addopts: object | None = None
    if path.suffix == ".toml":
        addopts = _toml_addopts(path, pytest)
    elif path.suffix in (".ini", ".cfg"):
        addopts = _ini_addopts(path, pytest)
    if addopts is None:
        return None
    if isinstance(addopts, list):
        return toml_strings(addopts)
    try:
        return shlex.split(addopts) if isinstance(addopts, str) else []
    except ValueError:
        return []


def _pytest_addopts(
    working_dir: Path, command_line: Sequence[str], pytest: PytestVersion
) -> list[str]:
    """The ``addopts`` of the configuration file ``pytest`` reads for a project.

    The file its command line selects (:func:`_selected_config`), and no
    other. Else pytest runs in the project's directory and takes the first
    directory, from there upward, that holds pytest settings, and there the
    first of its own candidates, in its order, that does: a monorepo's are
    often the repository root's, shared by every package. A file pytest does
    not read says nothing about what is installed.
    """
    working_dir = working_dir.resolve()
    selected = _selected_config(working_dir, command_line)
    if selected is not None:
        return _addopts_of(selected, pytest) or []
    names = (
        *(_PYTEST_TOML if pytest >= (9, 0) else ()),
        "pytest.ini",
        ".pytest.ini",
        *_SHARED_WITH_OTHER_TOOLS,
    )
    for directory in (working_dir, *working_dir.parents):
        for name in names:
            path = directory / name
            addopts = _addopts_of(path, pytest) if path.is_file() else None
            if addopts is not None:
                return addopts
    return []


def _pytest_options(
    working_dir: Path, arguments: Sequence[str], pytest: PytestVersion
) -> list[str]:
    """Every option a project's pytest runs with, in the order it reads them: a later one wins.

    The ``addopts`` of its configuration (:func:`_pytest_addopts`),
    ``PYTEST_ADDOPTS``, then its command's arguments
    (:func:`command_arguments`).
    """
    try:
        from_environment = shlex.split(os.environ.get("PYTEST_ADDOPTS", ""))
    except ValueError:
        from_environment = []
    command_line = [*from_environment, *arguments]
    return [*_pytest_addopts(working_dir, command_line, pytest), *command_line]


def command_arguments(test_command: str, test_args: Sequence[str]) -> list[str]:
    """The arguments a suite's command runs with: its own, then the test arguments.

    ``pytest --cov-fail-under=90`` in ``test-command`` sets an option as much
    as the same words in ``test-args`` do. What reads a run's pytest options
    takes these, so none is missed for where it was written.

    Raises:
        CommandValidationError: If the command is invalid
    """
    return [*validate_test_command(test_command)[1:], *test_args]


def asks_for_pytest_cov(plan: RunPlan, pytest: PytestVersion) -> bool:
    """Whether the target's own pytest options turn on pytest-cov."""
    return any(
        _is_cov_option(word) for word in _pytest_options(plan.working_dir, plan.arguments, pytest)
    )


def cov_switch_depends_on_pytest(plan: RunPlan) -> bool:
    """Only probe before a run if pytest releases disagree about enabling pytest-cov."""
    return (
        plan.coverage
        and runs_pytest(validate_test_command(plan.test_command))
        and len({asks_for_pytest_cov(plan, release) for release in PYTEST_READINGS}) > 1
    )


def pytest_cov_fail_under(
    working_dir: Path, arguments: Sequence[str] = (), pytest: PytestVersion | None = None
) -> float | None:
    """The ``--cov-fail-under`` a suite's pytest options (:func:`_pytest_options`) set, if any.

    ``--no-cov`` (see :func:`build_test_command`) switches pytest-cov off,
    its threshold with it, so the run applies the number itself when it is
    given none of its own: a project gated there stays gated. None when it
    sets none, or zero.

    Args:
        working_dir: The project's directory
        arguments: Its command's arguments (:func:`command_arguments`)
        pytest: The pytest that runs them. None when that is not known: the
            highest threshold any release would enforce, so that not knowing
            never passes what the project's own pytest would fail
    """
    if pytest is None:
        thresholds = _thresholds_by_reading(working_dir, arguments)
        return max(thresholds, key=lambda threshold: threshold or 0.0)
    words = _pytest_options(working_dir, arguments, pytest)
    value: str | None = None
    for word, following in zip(words, [*words[1:], ""], strict=False):
        if word == "--cov-fail-under":
            value = following
        elif word.startswith("--cov-fail-under="):
            value = word.partition("=")[2]
    try:
        return float(value) or None if value is not None else None
    except ValueError:
        return None


def _thresholds_by_reading(working_dir: Path, arguments: Sequence[str]) -> set[float | None]:
    return {pytest_cov_fail_under(working_dir, arguments, pytest) for pytest in PYTEST_READINGS}


def fail_under_depends_on_pytest(working_dir: Path, arguments: Sequence[str] = ()) -> bool:
    """Whether :func:`pytest_cov_fail_under` differs from one pytest release to another.

    A project with a ``pytest.toml`` beside a ``pytest.ini`` is gated by the
    first on pytest 9 and by the second on pytest 8.
    """
    return len(_thresholds_by_reading(working_dir, arguments)) > 1


def _coverage_target(command_parts: list[str]) -> list[str]:
    """Render a test command as the thing ``coverage run`` should execute.

    ``coverage run`` takes a script, or ``-m`` and a module — it is the
    interpreter, so it cannot be handed one. Each shape a test command comes
    in maps to one of those:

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


# A number alone is seconds; beside a unit, every number has its own. `1h30`
# is refused rather than read: an hour and a half is what it looks like, and
# guessing seconds would fail a run 29.5 minutes early.
_DURATION = re.compile(
    r"(?P<bare>[0-9]+)|(?:(?P<h>[0-9]+)h)?(?:(?P<m>[0-9]+)m)?(?:(?P<s>[0-9]+)s)?"
)
# A unit, then a number without one: `1h30`, `5m30`.
_UNITLESS_TAIL = re.compile(r"(?:[0-9]+[hms])+(?P<tail>[0-9]+)")


def parse_duration(text: str) -> float:
    """``90``, ``90s``, ``50m``, ``1h30m`` -> seconds.

    ASCII digits only, and a number after a unit takes its own: ``1h30``
    could be read as either an hour and a half or 1h 30s, so it is refused.

    Raises:
        ValueError: If it is not a duration, is zero, or is too long to count
    """
    stripped = text.strip()
    match = _DURATION.fullmatch(stripped) if stripped else None
    if match is None:
        tail = _UNITLESS_TAIL.fullmatch(stripped)
        if tail is not None:
            raise ValueError(f"'{text}': {tail['tail']} needs a unit (h, m or s), as in 1h30m")
        raise ValueError(f"'{text}' is not a duration like 90, 90s, 50m or 1h30m")
    try:
        seconds = float(
            int(match["bare"] or match["s"] or 0)
            + int(match["h"] or 0) * 3600
            + int(match["m"] or 0) * 60
        )
    except (ValueError, OverflowError):
        # More digits than int() reads, or more seconds than a float holds.
        raise ValueError(f"'{text}' is too long to be a deadline") from None
    if seconds <= 0:
        raise ValueError(f"A deadline must be longer than zero, got '{text}'")
    return seconds
