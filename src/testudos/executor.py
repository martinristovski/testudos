"""Test execution for testudos.

This module handles running tests across multiple Python versions
using uv's isolated environment feature.

Security Note:
    Commands are always executed as an argv list with shell=False, so shell
    metacharacters are inert bytes: there is no shell for them to reach. The
    validation below is not a second boundary -- it catches values that would
    otherwise produce a confusing `uv` failure. See docs/ARCHITECTURE.md.

Process lifecycle:
    Test processes lead their own process group and are signalled as a group,
    because `uv run` forks the interpreter that actually runs the tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shlex
import signal
import subprocess
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TypeAlias

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from testudos.config import (
    PYTHON_PREFERENCES,
    RESOLUTIONS,
    TestudosConfig,
    find_workspace_root,
    is_valid_dependency_name,
)
from testudos.coverage import (
    RCFILE_TIMEOUT,
    clear_coverage_data,
    coverage_version,
    detect_coverage_source,
    ensure_coverage_dir,
    get_coverage_data_path,
    installed_sources,
    run_config_path,
    write_run_config,
    write_run_config_async,
)
from testudos.python_version import InvalidPythonVersionError, PythonVersion
from testudos.tools import (
    START_NEW_SESSION,
    TERMINATE_GRACE_PERIOD,
    deferring_interrupts,
    first_signal,
    group_of,
    signal_group,
    tool_available,
    tool_version,
)
from testudos.tools import (
    terminate_process_group as _terminate_process_group,
)

# Called with (version, status, result); result is None until the run finishes.
StatusCallback: TypeAlias = Callable[[str, "TestStatus", "TestResult | None"], None]

# Return code recorded for a version that fail-fast prevented from running.
SKIPPED_RETURN_CODE = -2

# Return code recorded for a version an interrupt stopped before it finished.
INTERRUPTED_RETURN_CODE = -3

# Ceiling used when nothing else says how many uv processes a run may have in
# flight, and the machine will not say how many CPUs it has.
FALLBACK_MAX_CONCURRENCY = 4


def _cgroup_cpu_quota() -> int | None:
    """CPUs a cgroup v2 (or v1) quota allows this process, if one is set.

    A CPU limit imposed by a container runtime or a Kubernetes pod spec does
    not narrow the affinity mask, so neither ``os.process_cpu_count()`` nor
    ``sched_getaffinity`` can see it: on a pod limited to 2 CPUs of a 64-core
    node they both still say 64. The quota is readable, so it is read.

    Returns:
        The whole number of CPUs the quota allows (at least 1), or None when
        there is no quota, it is unlimited, or the files are unreadable.
    """
    # cgroup v2: "<quota> <period>", quota "max" when unlimited.
    try:
        quota_s, period_s = Path("/sys/fs/cgroup/cpu.max").read_text().split()[:2]
    except (OSError, ValueError, IndexError):
        pass
    else:
        if quota_s == "max":
            return None
        try:
            quota_v2, period_v2 = int(quota_s), int(period_s)
        except ValueError:
            return None
        if quota_v2 <= 0 or period_v2 <= 0:
            return None
        return max(1, int(quota_v2 / period_v2))

    # cgroup v1: the same pair, in two files; a negative quota is unlimited.
    try:
        quota = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read_text())
        period = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read_text())
    except (OSError, ValueError):
        return None
    if quota <= 0 or period <= 0:
        return None
    return max(1, int(quota / period))


def _usable_cpus() -> int | None:
    """How many CPUs this process may actually use.

    ``os.cpu_count()`` reports the host's logical CPUs and is blind to both
    affinity masks and cgroup quotas, so in a container pinned to 2 CPUs of a
    64-core node it says 64 -- and the ceiling that exists to prevent
    oversubscription is then sized from the wrong machine. Each source below
    sees something the ones after it cannot.
    """
    counts: list[int] = []

    # Affinity, from the most informed source this interpreter has. Each may
    # come back empty -- process_cpu_count() is 3.13+ and may return None,
    # sched_getaffinity is Linux-only -- so they are tried in order rather
    # than assumed.
    affinity: int | None = None
    process_cpu_count = getattr(os, "process_cpu_count", None)
    if process_cpu_count is not None:
        affinity = process_cpu_count()
    if affinity is None and hasattr(os, "sched_getaffinity"):
        affinity = len(os.sched_getaffinity(0))
    if affinity is None:
        affinity = os.cpu_count()
    if affinity:
        counts.append(affinity)

    # A cgroup CPU limit does not narrow the affinity mask, so nothing above
    # can see it; equally, a quota knows nothing about pinning. Whichever is
    # tighter is the one this process actually has.
    quota = _cgroup_cpu_quota()
    if quota is not None:
        counts.append(quota)

    return min(counts) if counts else None


def default_max_concurrency() -> int:
    """How many concurrent ``uv`` processes a run gets by default.

    One per usable CPU. Each process resolves and builds an isolated
    environment, which is CPU- and IO-heavy enough that oversubscribing shows
    up as timeouts rather than as throughput -- so "usable" has to mean what
    this process may really use, not what the host happens to have.
    """
    return _usable_cpus() or FALLBACK_MAX_CONCURRENCY


def resolve_max_concurrency(*values: int | None) -> int:
    """Pick the first ceiling that was actually specified.

    Callers pass their sources in precedence order (CLI option, then
    configuration); the default applies when none of them said anything.
    Both the plan builder and the multi-package runner resolve through here,
    so what a dry-run prints is the ceiling that will be enforced.

    The result is at least 1, whatever a library caller passes:
    ``Semaphore(0)`` would admit nobody and hang the run, and a negative
    value would raise mid-run rather than at plan time.
    """
    for value in values:
        if value is not None:
            return max(1, value)
    return default_max_concurrency()


class Limiter(asyncio.Semaphore):
    """The run's ceiling on concurrent ``uv`` processes.

    Attributes:
        slots: How many processes the run will really have in flight at once,
            when the caller knows: the ceiling, or less when the run has
            fewer versions to overlap. It sizes pytest-xdist (see
            :func:`xdist_workers`); None leaves each executor to work it out
            from its own plan.
    """

    def __init__(self, limit: int, slots: int | None = None) -> None:
        super().__init__(limit)
        self.slots = slots


def make_limiter(limit: int, slots: int | None = None) -> Limiter:
    """Create the semaphore that bounds concurrent ``uv`` processes.

    One of these is shared by every level of a run — see
    :func:`run_tests_parallel_async` for why the per-level semaphores are
    not enough on their own.

    Args:
        limit: The ceiling
        slots: How many processes the run will really overlap, if known
    """
    return Limiter(limit, None if slots is None else max(1, min(limit, slots)))


# The variable pytest-xdist reads for `-n auto` and `-n logical`.
XDIST_WORKERS_ENV = "PYTEST_XDIST_AUTO_NUM_WORKERS"


def xdist_workers(slots: int) -> int:
    """How many pytest-xdist workers each of ``slots`` concurrent suites gets.

    `-n auto` sizes the pool to every CPU, and testudos runs several suites at
    once, so four versions on four CPUs ran sixteen busy workers: slower, and
    timing-sensitive tests flake. The CPUs are shared out instead.
    """
    return max(1, (_usable_cpus() or FALLBACK_MAX_CONCURRENCY) // max(1, slots))


def _child_environment(slots: int) -> dict[str, str]:
    """The environment a test process runs in: this one, with xdist sized.

    A value the user set is theirs and left alone.
    """
    env = dict(os.environ)
    env.setdefault(XDIST_WORKERS_ENV, str(xdist_workers(slots)))
    return env


def plan_slots(plan: RunPlan) -> int:
    """How many of a plan's versions run at once when it runs on its own."""
    if not plan.parallel or not plan.versions:
        return 1
    return max(
        1, min(plan.max_concurrency, plan.max_jobs or len(plan.versions), len(plan.versions))
    )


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
        try:
            with open(lock, "rb") as f:
                data = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        packages = data.get("package")
        names = set()
        for entry in packages if isinstance(packages, list) else []:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                names.add(canonicalize_name(entry["name"]))
        return frozenset(names)
    return frozenset()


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


class TestStatus(Enum):
    """Status of a test run."""

    # Named Test*, so pytest would try to collect it from every test module
    # that imports it.
    __test__ = False

    PENDING = "pending"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class TestResult:
    """Result of running tests for a single Python version.

    Attributes:
        version: The Python version that was tested
        success: Whether the tests passed
        return_code: The exit code from the test command
        output: Captured stdout from the test run (if captured)
        error: Captured stderr from the test run (if captured)
        duration: How long the test took in seconds (if measured)
        skipped: True when fail-fast stopped the run before this version
            was reached. Skipped versions are not successes, but they are
            not failures either, and reports distinguish the two.
        python: The exact interpreter the tests ran on, e.g. "3.12.11", as
            the setup phase reported it (None without one)
        setup_duration: How long the setup phase took, in seconds -- not part
            of ``duration``, which measures the tests
        setup_failed: True when uv could not provide the interpreter or
            install the environment, so no test ran
        junit_xml: Where this version's JUnit XML report was written, when
            one was asked for
        interrupted: True when Ctrl-C, SIGTERM or SIGHUP stopped the run
            before this version finished. Such a version is also ``skipped``:
            it reached no verdict, so counts treat it as one that did not run.
        allowed_failure: True when the version failed but was allowed to
            (``allow-failure``): reported, and kept out of the verdict
    """

    # Not a test class, whatever pytest makes of the name. See TestStatus.
    __test__ = False

    version: str
    success: bool
    return_code: int
    output: str | None = None
    error: str | None = None
    duration: float | None = None
    skipped: bool = False
    python: str | None = None
    setup_duration: float | None = None
    setup_failed: bool = False
    junit_xml: str | None = None
    interrupted: bool = False
    allowed_failure: bool = False

    @property
    def failed(self) -> bool:
        """Whether this version fails the run: it did not pass, was not
        skipped, and was not allowed to fail. Every verdict reads this."""
        return not self.success and not self.skipped and not self.allowed_failure

    @property
    def output_truncated(self) -> bool:
        """Whether captured output was too large to keep in full.

        The marker in the text is the record, so this stays true of a result
        rebuilt from its fields -- and a consumer of the JSON payload is told
        that it is not seeing everything the suite printed.
        """
        return any(ELISION_PREFIX in text for text in (self.output, self.error) if text)


async def _terminate_pending_creation(
    creation: asyncio.Future[asyncio.subprocess.Process],
) -> None:
    """Kill a child whose creation outlived the cancellation that stopped us.

    Reached only when a cancellation lands between the fork and asyncio
    handing back the transport. The child is already running, so letting the
    creation finish is the only way to get a handle to kill it.

    Bounded like every other wait on this path: if the creation cannot be
    collected in time, returning beats hanging the cancellation forever.
    """
    with contextlib.suppress(Exception):
        proc = await asyncio.wait_for(asyncio.shield(creation), timeout=TERMINATE_GRACE_PERIOD)
        await _terminate_process_group_async(proc, interrupted=True)


async def _terminate_process_group_async(
    proc: asyncio.subprocess.Process, *, interrupted: bool = False
) -> None:
    """Async counterpart of :func:`_terminate_process_group`.

    Every wait here is bounded: a grandchild that survives holding the pipes
    can otherwise block ``await proc.wait()`` forever.
    """
    pgid = group_of(proc.pid)
    if pgid is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    else:
        signal_group(pgid, first_signal(interrupted))

    try:
        # CancelledError is suppressed too: this runs while the task is being
        # cancelled, and a second cancellation must not skip the SIGKILL.
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(proc.wait(), timeout=TERMINATE_GRACE_PERIOD)
    finally:
        if pgid is not None:
            signal_group(pgid, signal.SIGKILL)


def format_seconds(seconds: float) -> str:
    """A duration in seconds as a person would write it: 300, not 300.0.

    ``--timeout`` arrives as a float and ``timeout = 300`` as an int; both
    should read the same.

    Args:
        seconds: The duration

    Returns:
        The number without a redundant ``.0``
    """
    return str(int(seconds)) if float(seconds).is_integer() else str(seconds)


# What to tell someone whose machine has no uv: the pre-flight check and the
# result of a run that found it missing say the same thing. Plain text, not
# markup: it also goes into the --format json error document.
UV_MISSING_MESSAGE = "uv not found. Install from https://docs.astral.sh/uv/"


def check_uv_available() -> bool:
    """Check if uv is available on the system.

    Returns:
        True if uv is available, False otherwise
    """
    return tool_available("uv")


# The oldest uv whose `uv run` takes every flag testudos passes: `--group`
# arrived in 0.4.27, the newest of them.
MIN_UV_VERSION = Version("0.4.27")

_UV_VERSION = re.compile(r"\buv (\S+)")


def uv_version_problem() -> tuple[str, bool] | None:
    """Why the uv on PATH will not do, if it will not.

    An older uv rejects flags testudos passes, so every version would fail
    its setup with a usage error -- reported as the project's failure rather
    than as the upgrade it needs.

    Returns:
        None when uv is new enough; otherwise the message, and whether it is
        fatal. A version that cannot be read (a development build, a wrapper
        that prints something else) is not: it is worth a warning, not a
        refusal to run.
    """
    printed = tool_version("uv")
    if printed is None:
        return UV_MISSING_MESSAGE, True
    match = _UV_VERSION.search(printed)
    try:
        found = Version(match.group(1)) if match else None
    except InvalidVersion:
        found = None
    if found is None:
        return (
            f"Could not tell uv's version from {printed.strip()!r}; "
            f"testudos needs {MIN_UV_VERSION} or later",
            False,
        )
    if found < MIN_UV_VERSION:
        return (
            f"uv {found} is too old: testudos needs {MIN_UV_VERSION} or later. "
            "Upgrade it (`uv self update`, or https://docs.astral.sh/uv/)",
            True,
        )
    return None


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

    def setup_command_for(self, version: str) -> list[str]:
        """Return the setup argv for one Python version."""
        return build_setup_command(self, version)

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


def _allowing(plan: RunPlan, version: str, result: TestResult) -> TestResult:
    """Mark a failure the plan allows."""
    if not result.success and not result.skipped and version in plan.allow_failure:
        result.allowed_failure = True
    return result


def _environment_command(plan: RunPlan, version: str) -> tuple[list[str], list[str]]:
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
        f"--python={validated_version}",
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
    if plan.exclude_newer:
        cmd.extend(["--exclude-newer", validate_exclude_newer(plan.exclude_newer)])

    # Add package index options
    if plan.no_index:
        cmd.append("--no-index")
    if plan.default_index:
        cmd.extend(["--default-index", validate_index_url(plan.default_index)])
    for idx_url in plan.index or []:
        cmd.extend(["--index", validate_index_url(idx_url)])
    for fl_path in plan.find_links or []:
        cmd.extend(["--find-links", validate_find_links(fl_path)])
    if plan.index_strategy:
        cmd.extend(["--index-strategy", validate_index_strategy(plan.index_strategy)])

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


def build_setup_command(plan: RunPlan, version: str) -> list[str]:
    """Build the setup command for one Python version of a plan.

    The same ``uv run`` as the test command, so it downloads the interpreter
    and installs the same environment into uv's cache, with a probe in place
    of the suite. The test run that follows then builds its environment from
    a warm cache, and its timeout measures the tests.

    Args:
        plan: The execution plan
        version: Python version to build the command for

    Returns:
        List of command arguments
    """
    cmd, _ = _environment_command(plan, version)
    return [*cmd, "python", "-c", SETUP_PROBE]


def build_test_command(plan: RunPlan, version: str) -> list[str]:
    """Build the uv run command for one Python version of a plan.

    This is the only place a test command is constructed. Both the executor
    and the dry-run preview go through it, so what is printed is always what
    would be run.

    Args:
        plan: The execution plan supplying the command, args and uv options
        version: Python version to build the command for (e.g., "3.11")

    Returns:
        List of command arguments

    Raises:
        CommandValidationError: If any input fails validation
    """
    cmd, command_parts = _environment_command(plan, version)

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


def _installed_roots(plan: RunPlan) -> list[str] | None:
    """The source roots reports map back to, when the installed package is tested."""
    if plan.editable:
        return None
    sources = plan.coverage_source or detect_coverage_source(plan.working_dir)
    return installed_sources(plan.working_dir, sources)[1]


def prepare_coverage_run(plan: RunPlan) -> None:
    """Make what a coverage run's command refers to exist.

    The data directory, and the config ``--rcfile`` names. The executors
    write the config once per run (:func:`_prepare_coverage`); this writes it
    only when it is missing, for a version run on its own.
    """
    ensure_coverage_dir(plan.working_dir)
    if not run_config_path(plan.working_dir).exists():
        limit, _ = _capped(RCFILE_TIMEOUT, plan)
        write_run_config(plan.working_dir, _installed_roots(plan), timeout=limit or RCFILE_TIMEOUT)


async def prepare_coverage_run_async(plan: RunPlan) -> None:
    """:func:`prepare_coverage_run`, without blocking the event loop."""
    ensure_coverage_dir(plan.working_dir)
    if not run_config_path(plan.working_dir).exists():
        limit, _ = _capped(RCFILE_TIMEOUT, plan)
        await write_run_config_async(
            plan.working_dir, _installed_roots(plan), timeout=limit or RCFILE_TIMEOUT
        )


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


def _capped(timeout: float | None, plan: RunPlan) -> tuple[float | None, bool]:
    """A phase's timeout, cut to the time left before the run's deadline.

    Returns:
        The limit to run under, and whether it is the deadline that set it
    """
    if plan.deadline_at is None:
        return timeout, False
    remaining = max(plan.deadline_at - time.monotonic(), 0.001)
    if timeout is None or remaining < timeout:
        return remaining, True
    return timeout, False


def _past_deadline(plan: RunPlan) -> bool:
    return plan.deadline_at is not None and time.monotonic() >= plan.deadline_at


DEADLINE_SKIP_MESSAGE = "Skipped: the run's deadline passed before this version started"


def deadline_skipped(version: str) -> TestResult:
    """The result recorded for a version the run's deadline kept from starting."""
    return TestResult(
        version=version,
        success=False,
        return_code=SKIPPED_RETURN_CODE,
        skipped=True,
        error=DEADLINE_SKIP_MESSAGE,
    )


def run_single_test(
    plan: RunPlan, version: str, *, capture_output: bool = False, slots: int = 1
) -> TestResult:
    """Run tests for a single Python version.

    Args:
        plan: The execution plan
        version: Python version to test (e.g., "3.11")
        capture_output: Capture stdout/stderr rather than streaming it to
            the terminal. Only this path has the choice -- the async paths
            always capture, since concurrent runs would interleave -- so it is
            an argument here rather than a field of the plan.
        slots: How many suites run at the same time as this one, counting
            it, which sizes pytest-xdist (:func:`xdist_workers`)

    Returns:
        TestResult with the outcome
    """
    if _past_deadline(plan):
        return deadline_skipped(version)
    if plan.coverage:
        prepare_coverage_run(plan)
    if plan.junit_dir is not None:
        # Gone before the run, so a report that exists afterwards is this
        # run's: a version whose suite never wrote one gets testudos' own.
        junit_path(plan.working_dir, plan.junit_dir, version, plan.package).unlink(missing_ok=True)

    python: str | None = None
    setup_duration: float | None = None
    if plan.setup:
        limit, by_deadline = _capped(plan.setup_timeout, plan)
        setup = _run_process(plan.setup_command_for(version), plan.working_dir, limit, capture=True)
        failed = _setup_failure(version, setup, limit, deadline=by_deadline)
        if failed is not None:
            return _allowing(plan, version, failed)
        python, setup_duration = _probed_python(setup.stdout), setup.duration

    limit, by_deadline = _capped(plan.timeout, plan)
    outcome = _run_process(
        plan.command_for(version),
        plan.working_dir,
        limit,
        capture=capture_output,
        env=_child_environment(slots),
    )
    return _allowing(
        plan,
        version,
        _test_result(
            version,
            outcome,
            limit,
            python=python,
            setup_duration=setup_duration,
            deadline=by_deadline,
        ),
    )


@dataclass
class _Outcome:
    """How one subprocess -- a setup or a test run -- ended."""

    returncode: int
    stdout: str | None
    stderr: str | None
    duration: float
    timed_out: bool = False
    # The program itself was not found: no uv on PATH.
    missing: bool = False


def _run_process(
    cmd: list[str],
    cwd: Path,
    timeout: float | None,
    *,
    capture: bool,
    env: dict[str, str] | None = None,
) -> _Outcome:
    """Run one command to completion, or until its timeout.

    The setup and the test run of a version both go through here, so they
    stop the same way: as a process group, with whatever was printed kept.
    """
    # monotonic, not wall clock: an NTP step during a long run would turn a
    # duration negative or inflate it. Nothing reads these as timestamps.
    start_time = time.monotonic()
    pipe = subprocess.PIPE if capture else None

    # Popen rather than subprocess.run: run() kills only the direct child on
    # timeout, which leaves the test process orphaned and still writing to the
    # project (and, on Windows, still holding the pipes run() then waits on).
    #
    # Bytes rather than text=True: text mode decodes with errors="strict",
    # and one undecodable byte -- a check mark in a plugin's summary under
    # LC_ALL=C -- would raise out of communicate() and end the whole run.
    # _decoded() replaces such bytes, as the async path does, and keeps
    # pytest's \r progress rewrites intact, so captured text is the same
    # with or without --parallel.
    #
    # The spawn is inside the try, and holds an interrupt back until `proc` is
    # bound: Popen() forks before it returns, and a KeyboardInterrupt raised in
    # that window would leave a child leading its own session with no handle
    # to stop it by.
    proc: subprocess.Popen[bytes] | None = None
    try:
        with deferring_interrupts():
            proc = subprocess.Popen(
                cmd,
                stdout=pipe,
                stderr=pipe,
                cwd=cwd,
                env=env,
                start_new_session=START_NEW_SESSION,
            )
        out_bytes, err_bytes = proc.communicate(timeout=timeout)
    except FileNotFoundError:
        return _Outcome(-1, None, None, time.monotonic() - start_time, missing=True)
    except subprocess.TimeoutExpired:
        assert proc is not None  # only communicate() times out
        # Measured before termination: the grace period is time spent stopping
        # the run, not running it, and reporting 310s against a 300s timeout
        # reads as a contradiction in the results table.
        duration = time.monotonic() - start_time
        _terminate_process_group(proc)
        # With the tree gone the pipes are usually closed, so this drains
        # whatever the suite managed to print before it was stopped -- usually
        # the only clue to where it hung.
        #
        # "Usually": a suite that left a process outside the group -- a
        # double-forking daemon, a fixture using start_new_session -- still
        # holds the inherited write ends, so this drain can time out in turn.
        # TimeoutExpired carries every byte read before it gave up, so the
        # output is read off the exception.
        try:
            out_bytes, err_bytes = proc.communicate(timeout=TERMINATE_GRACE_PERIOD)
        except subprocess.TimeoutExpired as drain_timeout:
            out_bytes = drain_timeout.output or b""
            err_bytes = drain_timeout.stderr or b""
        return _Outcome(-1, _decoded(out_bytes), _decoded(err_bytes), duration, timed_out=True)
    except KeyboardInterrupt:
        # The child leads its own session, so Ctrl-C at the terminal does not
        # reach it. Forward the interrupt to the tree, so the suite shuts
        # itself down as it would on Ctrl-C.
        if proc is not None:
            _terminate_process_group(proc, interrupted=True)
        raise

    return _Outcome(
        proc.returncode,
        _decoded(out_bytes),
        _decoded(err_bytes),
        time.monotonic() - start_time,
    )


def _test_result(
    version: str,
    outcome: _Outcome,
    timeout: float | None,
    *,
    python: str | None = None,
    setup_duration: float | None = None,
    deadline: bool = False,
) -> TestResult:
    """The result of a version's test run.

    ``deadline`` says the limit it ran under was the time left before the
    run's deadline rather than its own timeout.
    """
    if outcome.missing:
        return TestResult(
            version=version,
            success=False,
            return_code=-1,
            error=UV_MISSING_MESSAGE,
            duration=outcome.duration,
            python=python,
            setup_duration=setup_duration,
        )
    if outcome.timed_out:
        timed_out = (
            f"Stopped at the run's deadline after {format_seconds(round(timeout or 0))} seconds"
            if deadline
            else f"Test timed out after {format_seconds(timeout or 0)} seconds"
        )
        return TestResult(
            version=version,
            success=False,
            return_code=-1,
            output=outcome.stdout,
            error=f"{timed_out}\n{outcome.stderr}" if outcome.stderr else timed_out,
            duration=outcome.duration,
            python=python,
            setup_duration=setup_duration,
        )
    return TestResult(
        version=version,
        success=outcome.returncode == 0,
        return_code=outcome.returncode,
        output=outcome.stdout,
        error=outcome.stderr,
        duration=outcome.duration,
        python=python,
        setup_duration=setup_duration,
    )


def _setup_failure(
    version: str, setup: _Outcome, timeout: float | None, *, deadline: bool = False
) -> TestResult | None:
    """The result for a version whose setup failed, or None if it worked.

    A setup failure is uv failing to provide the interpreter or install the
    environment -- an unreachable index, a version uv cannot download, a
    dependency that will not resolve -- before any test ran. It is reported
    as that, not as a test failure, and with what uv printed.
    """
    if setup.missing:
        reason = UV_MISSING_MESSAGE
    elif setup.timed_out and deadline:
        reason = f"Stopped at the run's deadline during setup of Python {version}; no test ran"
    elif setup.timed_out:
        reason = (
            f"Setup timed out after {format_seconds(timeout or 0)} seconds, downloading "
            f"Python {version} or installing the environment; no test ran"
        )
    elif setup.returncode != 0:
        reason = (
            f"Setup failed: uv could not provide Python {version} or install the "
            "environment, so no test ran"
        )
    else:
        return None
    return TestResult(
        version=version,
        success=False,
        return_code=setup.returncode,
        output=setup.stdout,
        error=f"{reason}\n{setup.stderr}" if setup.stderr else reason,
        setup_duration=setup.duration,
        setup_failed=True,
    )


def _probed_python(stdout: str | None) -> str | None:
    """The interpreter version the setup probe printed, if it printed one."""
    lines = [line.strip() for line in (stdout or "").splitlines() if line.strip()]
    if lines and re.fullmatch(r"\d+\.\d+\.\d+\S*", lines[-1]):
        return lines[-1]
    return None


# How much of a pipe to take per read. Large enough that a chatty suite does
# not turn into thousands of wakeups, small enough that a partial read still
# lands promptly in the buffer a timeout will report from.
_READ_CHUNK = 65536


# How much of one captured stream is kept. Results are held for the whole run
# and serialised into the JSON payload, and concurrency multiplies them -- a
# workspace of twenty packages on four versions holds eighty -- so capture is
# bounded. A head and a tail is what a reader wants anyway: the first failure,
# and how it ended.
CAPTURE_HEAD_BYTES = 512 * 1024
CAPTURE_TAIL_BYTES = 512 * 1024

# Written in place of what was dropped, so the text says so rather than
# silently lying about what the suite printed. The prefix is stable: it is
# how a result reports that it was truncated.
ELISION_PREFIX = "\n... [testudos elided "


def _elision(dropped: int) -> str:
    """The marker that stands in for the bytes that were dropped."""
    return f"{ELISION_PREFIX}{dropped} bytes] ...\n"


class CappedBuffer:
    """A bytes accumulator that keeps a head and a tail, and counts the rest.

    Unbounded capture is a plausible OOM: a runaway loop printing to stdout,
    or a test dumping a large fixture on failure, is retained in full for the
    whole run. This keeps the two ends that carry the diagnosis and drops the
    middle, so the memory a run can hold is bounded by the number of streams
    rather than by what the suite decided to print.
    """

    def __init__(
        self, head_limit: int = CAPTURE_HEAD_BYTES, tail_limit: int = CAPTURE_TAIL_BYTES
    ) -> None:
        self._head = bytearray()
        self._tail = bytearray()
        self._head_limit = head_limit
        self._tail_limit = tail_limit
        self.dropped = 0

    def extend(self, chunk: bytes) -> None:
        """Take another chunk, keeping the ends and counting what falls out."""
        room = self._head_limit - len(self._head)
        if room > 0:
            self._head.extend(chunk[:room])
            chunk = chunk[room:]
        if not chunk:
            return

        self._tail.extend(chunk)
        overflow = len(self._tail) - self._tail_limit
        if overflow > 0:
            del self._tail[:overflow]
            self.dropped += overflow

    def __len__(self) -> int:
        return len(self._head) + len(self._tail)

    @property
    def truncated(self) -> bool:
        """Whether anything was dropped."""
        return self.dropped > 0

    def text(self) -> str | None:
        """The captured text, or None if nothing was written to the stream.

        ``errors="replace"`` because a timeout can cut the stream
        mid-character, and because a suite's output is not guaranteed to be
        UTF-8 at all.
        """
        if not len(self):
            return None
        head = self._head.decode(errors="replace")
        tail = self._tail.decode(errors="replace")
        if not self.truncated:
            return head + tail
        return head + _elision(self.dropped) + tail


async def _drain(stream: asyncio.StreamReader | None, buf: CappedBuffer) -> None:
    """Read one pipe to EOF, accumulating into a buffer the caller owns."""
    if stream is None:
        return
    while chunk := await stream.read(_READ_CHUNK):
        buf.extend(chunk)


async def _communicate_into(
    proc: asyncio.subprocess.Process, out: CappedBuffer, err: CappedBuffer
) -> None:
    """``proc.communicate()``, but the bytes survive cancellation.

    ``communicate()`` accumulates each pipe into a list local to the call, so
    cancelling it -- which is exactly what a timeout does -- throws away
    everything read so far, and the bytes are gone from the StreamReader too:
    a second ``communicate()`` on the killed process returns nothing. Reading
    into buffers owned by the caller is what makes the output printed before a
    timeout still reportable, matching the sequential path.
    """
    await asyncio.gather(_drain(proc.stdout, out), _drain(proc.stderr, err))
    await proc.wait()


def _decoded(buf: bytes | bytearray | None) -> str | None:
    """Text for a captured pipe, or None if nothing was written to it.

    Capped the same way the async path caps as it reads: ``communicate()``
    has already buffered the whole stream by the time this is called, but
    what the result *retains* -- and serialises into the JSON payload -- is
    bounded either way.

    ``errors="replace"`` because a timeout can cut the stream mid-character,
    and because a suite's output is not guaranteed to be UTF-8 at all -- under
    ``LC_ALL=C`` any non-ASCII byte pytest prints would otherwise raise. A
    diagnostic with a replacement character in it is worth more than a run
    that dies with UnicodeDecodeError and loses the versions that passed.

    Both executor paths decode through here, so the captured text does not
    depend on which one ran.
    """
    if not buf:
        return None
    capped = CappedBuffer()
    capped.extend(bytes(buf))
    return capped.text()


async def run_single_test_async(plan: RunPlan, version: str, *, slots: int = 1) -> TestResult:
    """Run tests for a single Python version asynchronously.

    Uses asyncio.create_subprocess_exec() for non-blocking subprocess execution.
    Output is always captured, since concurrent runs would otherwise interleave.

    Args:
        plan: The execution plan
        version: Python version to test (e.g., "3.11")

    Returns:
        TestResult with the outcome
    """
    if _past_deadline(plan):
        return deadline_skipped(version)
    if plan.coverage:
        await prepare_coverage_run_async(plan)
    if plan.junit_dir is not None:
        # Gone before the run, so a report that exists afterwards is this
        # run's: a version whose suite never wrote one gets testudos' own.
        junit_path(plan.working_dir, plan.junit_dir, version, plan.package).unlink(missing_ok=True)

    python: str | None = None
    setup_duration: float | None = None
    if plan.setup:
        limit, by_deadline = _capped(plan.setup_timeout, plan)
        setup = await _run_process_async(plan.setup_command_for(version), plan.working_dir, limit)
        failed = _setup_failure(version, setup, limit, deadline=by_deadline)
        if failed is not None:
            return _allowing(plan, version, failed)
        python, setup_duration = _probed_python(setup.stdout), setup.duration

    limit, by_deadline = _capped(plan.timeout, plan)
    outcome = await _run_process_async(
        plan.command_for(version), plan.working_dir, limit, env=_child_environment(slots)
    )
    return _allowing(
        plan,
        version,
        _test_result(
            version,
            outcome,
            limit,
            python=python,
            setup_duration=setup_duration,
            deadline=by_deadline,
        ),
    )


async def _run_process_async(
    cmd: list[str], cwd: Path, timeout: float | None, *, env: dict[str, str] | None = None
) -> _Outcome:
    """:func:`_run_process`, awaited, with output always captured."""
    # monotonic, not wall clock: see _run_process.
    start_time = time.monotonic()
    stdout_buf, stderr_buf = CappedBuffer(), CappedBuffer()
    try:
        # Kept as a future rather than awaited directly: asyncio forks the
        # child well before it hands the transport back, so a cancellation in
        # that window would leave `proc` unbound and the child unkillable.
        # Shielding keeps the creation alive so the cancellation path can
        # still find what it made.
        creation = asyncio.ensure_future(
            asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
                start_new_session=START_NEW_SESSION,
            )
        )
        try:
            proc = await asyncio.shield(creation)
        except asyncio.CancelledError:
            await _terminate_pending_creation(creation)
            raise
        try:
            await asyncio.wait_for(_communicate_into(proc, stdout_buf, stderr_buf), timeout=timeout)
        except TimeoutError:
            # Take down the whole tree, not just `uv`: a surviving grandchild
            # holds the pipes open, and waiting on the transport would then
            # never return.
            duration = time.monotonic() - start_time
            await _terminate_process_group_async(proc)
            # The buffers are ours, so cancelling the read above did not take
            # what the suite had already printed with it: a cancelled
            # ``read(n)`` leaves the reader's buffer intact. Now that the tree
            # is gone the pipes are at EOF, so this picks up the last chunk it
            # managed to write, and returns at once rather than blocking.
            # Bounded anyway, like every wait on this path. It is usually the
            # only clue to where the suite hung.
            # CancelledError is not suppressed: the tree is already dead, so a
            # Ctrl-C landing here should end the run rather than be swallowed
            # into a timeout result.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(
                        _drain(proc.stdout, stdout_buf), _drain(proc.stderr, stderr_buf)
                    ),
                    timeout=TERMINATE_GRACE_PERIOD,
                )
            return _Outcome(-1, stdout_buf.text(), stderr_buf.text(), duration, timed_out=True)
        except asyncio.CancelledError:
            # Ctrl-C, or a sibling package failing the gather. The child leads
            # its own session, so nothing else will stop it.
            await _terminate_process_group_async(proc, interrupted=True)
            raise
    except FileNotFoundError:
        return _Outcome(-1, None, None, time.monotonic() - start_time, missing=True)

    return _Outcome(
        proc.returncode or 0,
        stdout_buf.text(),
        stderr_buf.text(),
        time.monotonic() - start_time,
    )


def _prepare_coverage(plan: RunPlan) -> None:
    """Make the coverage directory this run's, before any version runs.

    Data left by an earlier run is deleted here rather than left to be
    overwritten: only the versions that execute overwrite theirs, so a
    skipped or timed-out version would otherwise contribute stale numbers to
    this run's report. After this, a data file exists only if this run wrote
    it.
    """
    if not plan.coverage:
        return
    working_dir = plan.working_dir or Path(".")
    ensure_coverage_dir(working_dir)
    clear_coverage_data(working_dir, plan.versions)
    # Once per run, so it reflects the project's coverage settings as they
    # are now, and concurrent versions do not each rewrite it.
    limit, _ = _capped(RCFILE_TIMEOUT, plan)
    write_run_config(working_dir, _installed_roots(plan), timeout=limit or RCFILE_TIMEOUT)


async def _prepare_coverage_async(plan: RunPlan) -> None:
    """:func:`_prepare_coverage`, awaited: the async executors run several
    packages on one event loop, and a blocking subprocess would serialise them."""
    if not plan.coverage:
        return
    ensure_coverage_dir(plan.working_dir)
    clear_coverage_data(plan.working_dir, plan.versions)
    limit, _ = _capped(RCFILE_TIMEOUT, plan)
    await write_run_config_async(
        plan.working_dir, _installed_roots(plan), timeout=limit or RCFILE_TIMEOUT
    )


def executed_versions(results: dict[str, TestResult]) -> list[str]:
    """The versions a run actually executed, in the order they were planned.

    Fail-fast records the versions it skipped rather than dropping them, so
    the results dict is not the same thing as the list of versions that ran.
    Coverage reporting needs the latter: a skipped version measured nothing.
    """
    return [version for version, result in results.items() if not result.skipped]


def _notify(
    on_status_change: StatusCallback | None,
    version: str,
    status: TestStatus,
    result: TestResult | None = None,
) -> None:
    """Invoke a status callback if one was supplied."""
    if on_status_change is not None:
        on_status_change(version, status, result)


def _completion_status(result: TestResult) -> TestStatus:
    """Map a finished result to its terminal status."""
    if result.skipped:
        return TestStatus.SKIPPED
    return TestStatus.PASSED if result.success else TestStatus.FAILED


def run_tests_sequential(
    plan: RunPlan,
    on_status_change: StatusCallback | None = None,
    *,
    capture_output: bool = False,
) -> dict[str, TestResult]:
    """Run tests one Python version at a time.

    Unlike the async variants, this streams test output straight to the
    terminal unless the caller asks for it to be captured. The async paths
    have no such choice -- concurrent runs would interleave -- so they always
    capture, and the decision belongs to this path rather than to the plan.

    Args:
        plan: The execution plan
        on_status_change: Optional callback for progress updates.
            Called with (version, status, result) where result is None for
            RUNNING status and TestResult for PASSED/FAILED.
        capture_output: Capture stdout/stderr rather than streaming it

    Returns:
        Dictionary mapping version to TestResult. Versions skipped by
        fail-fast are recorded with :attr:`TestStatus.SKIPPED`, not omitted.
    """
    results: dict[str, TestResult] = {}
    _prepare_coverage(plan)

    for index, version in enumerate(plan.versions):
        _notify(on_status_change, version, TestStatus.RUNNING)

        result = run_single_test(plan, version, capture_output=capture_output)
        results[version] = result

        _notify(on_status_change, version, _completion_status(result), result)

        if _past_deadline(plan):
            _record_skipped(
                plan.versions[index + 1 :], results, on_status_change, DEADLINE_SKIP_MESSAGE
            )
            break
        if plan.fail_fast and result.failed:
            _record_skipped(plan.versions[index + 1 :], results, on_status_change)
            break

    return results


async def run_tests_sequential_async(
    plan: RunPlan,
    on_status_change: StatusCallback | None = None,
    limiter: asyncio.Semaphore | None = None,
) -> dict[str, TestResult]:
    """Run tests one version at a time without blocking the event loop.

    Behaves like :func:`run_tests_sequential`, but awaits each subprocess so
    that concurrent callers (notably the multi-package runner, which runs one
    coroutine per package) keep making progress. Output is always captured,
    since a shared event loop rules out streaming to the terminal.

    This path takes the run's limiter too: one version at a time is only one
    process *per package*, and a workspace running its packages in parallel
    is running one of these per package.

    Args:
        plan: The execution plan
        on_status_change: Optional callback for progress updates
        limiter: The run's ceiling on concurrent uv processes, shared with
            every other package. One is created from the plan if omitted.

    Returns:
        Dictionary mapping version to TestResult
    """
    results: dict[str, TestResult] = {}
    limiter = limiter or make_limiter(plan.max_concurrency)
    # One at a time within this package, but a workspace overlaps packages.
    slots = getattr(limiter, "slots", None) or 1
    await _prepare_coverage_async(plan)

    for index, version in enumerate(plan.versions):
        async with limiter:
            _notify(on_status_change, version, TestStatus.RUNNING)
            result = await run_single_test_async(plan, version, slots=slots)
        results[version] = result

        _notify(on_status_change, version, _completion_status(result), result)

        if _past_deadline(plan):
            _record_skipped(
                plan.versions[index + 1 :], results, on_status_change, DEADLINE_SKIP_MESSAGE
            )
            break
        if plan.fail_fast and result.failed:
            _record_skipped(plan.versions[index + 1 :], results, on_status_change)
            break

    return results


async def run_tests_parallel_async(
    plan: RunPlan,
    on_status_change: StatusCallback | None = None,
    limiter: asyncio.Semaphore | None = None,
) -> dict[str, TestResult]:
    """Run tests in parallel across Python versions using asyncio.

    Uses asyncio for concurrent subprocess execution with lower overhead
    than threading. Progress can be tracked via the callback.

    Two semaphores are held, in this order for every version everywhere:
    ``max_jobs``, which caps versions within this package, and the run's
    ``limiter``, which caps uv processes across the whole run. The per-level
    cap alone does not bound a workspace: package-level and version-level
    concurrency multiply, so twenty packages of four versions would be eighty
    environment builds at once.

    Fail-fast does not apply here: every version is already in flight by the
    time the first failure is known.

    Args:
        plan: The execution plan
        on_status_change: Optional callback for status updates.
            Called with (version, status, result) where result is None for
            PENDING/RUNNING status and TestResult for PASSED/FAILED.
        limiter: The run's ceiling on concurrent uv processes, shared with
            every other package. One is created from the plan if omitted.

    Returns:
        Dictionary mapping version to TestResult
    """
    results: dict[str, TestResult] = {}

    if not plan.versions:
        return results

    await _prepare_coverage_async(plan)

    # Initialize all versions as pending
    for version in plan.versions:
        _notify(on_status_change, version, TestStatus.PENDING)

    # Semaphore to limit concurrency within this package
    semaphore = asyncio.Semaphore(plan.max_jobs or len(plan.versions))
    limiter = limiter or make_limiter(plan.max_concurrency)
    slots = getattr(limiter, "slots", None) or plan_slots(plan)

    async def run_with_semaphore(version: str) -> tuple[str, TestResult]:
        async with semaphore, limiter:
            _notify(on_status_change, version, TestStatus.RUNNING)

            try:
                result = await run_single_test_async(plan, version, slots=slots)
            except Exception as e:
                # Handle unexpected errors
                result = TestResult(
                    version=version,
                    success=False,
                    return_code=-1,
                    error=str(e),
                )

            _notify(on_status_change, version, _completion_status(result), result)

            return version, result

    # Run all tests concurrently
    tasks = [run_with_semaphore(v) for v in plan.versions]
    task_results = await asyncio.gather(*tasks)

    # Convert to dictionary
    for version, result in task_results:
        results[version] = result

    return results


def interrupted_result(version: str) -> TestResult:
    """The result recorded for a version an interrupt stopped before it finished."""
    return TestResult(
        version=version,
        success=False,
        return_code=INTERRUPTED_RETURN_CODE,
        skipped=True,
        interrupted=True,
        error="Interrupted before this version finished",
    )


def _record_skipped(
    versions: list[str],
    results: dict[str, TestResult],
    on_status_change: StatusCallback | None,
    reason: str = "Skipped: an earlier Python version failed and fail-fast is enabled",
) -> None:
    """Record versions that fail-fast prevented from running.

    Skipped versions stay in the results so reports and JSON output can say
    "3 requested, 1 failed, 2 skipped" instead of quietly losing them.
    """
    for version in versions:
        result = TestResult(
            version=version,
            success=False,
            return_code=SKIPPED_RETURN_CODE,
            skipped=True,
            error=reason,
        )
        results[version] = result
        _notify(on_status_change, version, TestStatus.SKIPPED, result)
