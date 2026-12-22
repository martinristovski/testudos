"""Running a plan: each version's setup and tests, in turn or in parallel.

Every version goes through :func:`run_single_test_async`, whichever executor
schedules it, and every process it starts through
``process._run_process_async()``. The commands come from the plan
(``plan.build_test_command()``); this module decides when they run and what
their outcome means.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, StrEnum
from typing import NamedTuple, TypeAlias

from packaging.version import InvalidVersion, Version

from testudos import tools
from testudos.coverage import (
    RCFILE_TIMEOUT,
    clear_coverage_data,
    ensure_coverage_dir,
    ignore_state_dir_of,
    write_run_config_async,
)
from testudos.cpus import XDIST_WORKERS_ENV, xdist_workers
from testudos.plan import (
    PytestVersion,
    RunPlan,
    asks_for_pytest_cov,
    build_pytest_version_command,
    build_test_command,
    cov_switch_depends_on_pytest,
    imports_the_working_directory,
    junit_path,
    without_uv_credentials,
)
from testudos.process import (
    ELISION_PREFIX,
    _Outcome,
    _run_process_async,
)
from testudos.python_version import InvalidPythonVersionError, PythonVersion

# Called with (version, status, result); result is None until the run finishes.
StatusCallback: TypeAlias = Callable[[str, "TestStatus", "TestResult | None"], None]

# Return code recorded for a version that fail-fast prevented from running.
SKIPPED_RETURN_CODE = -2

# Return code recorded for a version an interrupt stopped before it finished.
INTERRUPTED_RETURN_CODE = -3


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

    One of these is shared by every package and version of a run, so the
    ceiling holds across all of them (see :func:`run_tests_parallel_async`).

    Args:
        limit: The ceiling
        slots: How many processes the run will really overlap, if known
    """
    return Limiter(limit, None if slots is None else max(1, min(limit, slots)))


def _child_environment(
    slots: int, *, offline: bool = False, safe_path: bool = False
) -> dict[str, str]:
    """The environment a test process runs in: this one, with xdist sized.

    A value the user set is theirs and left alone. ``offline`` -- the test
    phase after a setup, run ``uv run --offline`` -- also drops the variables
    uv reads index credentials from: uv needs none, and the suite is the
    pull request's code.

    ``safe_path`` sets ``PYTHONSAFEPATH``, which keeps the working directory
    off ``sys.path``: for a suite there to test the built wheel whose command
    would put it first (``plan.imports_the_working_directory()``), where a
    package at the project root is its source tree. Only then, because every
    process the suite starts inherits it: a ``python tools/script.py`` loses
    the script's own directory the same way.
    """
    env = without_uv_credentials(dict(os.environ)) if offline else dict(os.environ)
    env.setdefault(XDIST_WORKERS_ENV, str(xdist_workers(slots)))
    if safe_path:
        env.setdefault("PYTHONSAFEPATH", "1")
    return env


def plan_slots(plan: RunPlan) -> int:
    """How many of a plan's versions run at once when it runs on its own."""
    if not plan.parallel or not plan.versions:
        return 1
    return max(1, min(plan.max_concurrency, len(plan.versions)))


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


class Ending(StrEnum):
    """How a finished version ended: the first words of its :class:`Headline`.

    A ``StrEnum``, so each renders as the words themselves and a comparison
    with one is a name mypy checks, not a string a typo turns into a miss.

    ``NOT_STARTED`` is a version the run's deadline kept from starting; one
    fail-fast kept from starting is ``SKIPPED``.
    """

    PASSED = "passed"
    FAILED = "failed"
    SETUP_FAILED = "setup failed"
    NOT_STARTED = "not started"
    SKIPPED = "skipped"
    INTERRUPTED = "interrupted"


class Cause(StrEnum):
    """What stopped a failed version, when it was not its suite's exit code.

    The words in brackets after a :class:`Headline`'s ending. Only a failure
    has one (``FAILED`` or ``SETUP_FAILED``), and only a setup failure is
    ``UV_OUTDATED``.
    """

    # The version's own limit: the timeout of its tests, or of its setup.
    TIMED_OUT = "timed out"
    # The run's deadline passed while it ran.
    DEADLINE = "stopped at the deadline"
    # uv has no download for the Python asked for: upgrading uv fixes it.
    UV_OUTDATED = "uv too old for this Python"
    # The phase's command could not start: no uv, or no directory to run in.
    DID_NOT_START = "did not start"
    # Running the version raised: a directory that cannot be written, a pipe
    # that fails to read. What it raised is the result's ``error``.
    ERROR = "error"


class Headline(NamedTuple):
    """What became of a finished version, in a few words.

    The results table, the step summary, the line-per-event progress, the
    sequential progress and the live tables each case and colour it their own
    way, but all read it from :attr:`TestResult.headline`, so no two of them
    can tell the same result differently.

    Attributes:
        what: How it ended (:class:`Ending`)
        why: What qualifies it -- a failure's :class:`Cause`, ``deadline
            passed`` or ``fail-fast`` -- or None, where a place may add its own
            detail, such as an ordinary failure's exit code
        allowed: A failure the run allows (``allow-failure``)
    """

    what: Ending
    why: str | None = None
    allowed: bool = False

    @property
    def verdict(self) -> str:
        """``what``, and ``allowed`` after it when it is: "failed, allowed"."""
        return f"{self.what}, allowed" if self.allowed else self.what

    def details(self, *extra: str | None) -> str:
        """``why`` and ``extra``, those that are set, as one bracketed aside.

        Empty when there are none, else with a leading space: " (timed out,
        30.0s)".
        """
        given = [detail for detail in (self.why, *extra) if detail]
        return f" ({', '.join(given)})" if given else ""


_FAILURES = frozenset({Ending.FAILED, Ending.SETUP_FAILED})


@dataclass
class TestResult:
    """Result of running tests for a single Python version.

    How it ended is stored, ``ending`` and ``cause``, and set by whatever
    built it; ``success``, ``skipped``, ``setup_failed`` and the rest are read
    from those two. A cause on anything but a failure is refused.

    Attributes:
        version: The Python version that was tested
        ending: How the version ended (:class:`Ending`)
        return_code: The exit code from the test command, or from setup when
            that failed; -1 when neither gave one (timed out, did not start,
            raised), :data:`SKIPPED_RETURN_CODE` for a version kept from
            starting and :data:`INTERRUPTED_RETURN_CODE` for one interrupted
        output: Captured stdout from the test run (if captured)
        error: Captured stderr from the test run (if captured)
        duration: How long the test took in seconds (if measured)
        python: The exact interpreter the tests ran on, e.g. "3.12.11", as
            the setup phase reported it (None without one)
        setup_duration: How long the setup phase took, in seconds -- not part
            of ``duration``, which measures the tests
        cause: What stopped a failure, when it was not the suite's exit code
            (:class:`Cause`)
        junit_xml: Where this version's JUnit XML report was written, when
            one was asked for
        allowed_failure: True when the version would have failed the run but
            is allowed to fail (``allow-failure``): reported, and kept out of
            the verdict
        stray_processes: True when processes the suite started were still
            running after its tests finished, and testudos stopped them. The
            verdict is uv's exit code either way.
        pytest_version: Release identified when choosing whether to add --no-cov
        ran_online: True when the environment setup built could not be
            rebuilt from uv's cache offline -- no cache to keep, or a
            requirement uv cannot resolve offline -- so the tests ran online,
            with uv's credentials in their environment.
    """

    # Not a test class, whatever pytest makes of the name. See TestStatus.
    __test__ = False

    version: str
    ending: Ending
    return_code: int
    output: str | None = None
    error: str | None = None
    duration: float | None = None
    python: str | None = None
    setup_duration: float | None = None
    cause: Cause | None = None
    junit_xml: str | None = None
    allowed_failure: bool = False
    stray_processes: bool = False
    ran_online: bool = False
    pytest_version: PytestVersion | None = None

    def __post_init__(self) -> None:
        if self.cause is not None and self.ending not in _FAILURES:
            raise ValueError(f"A version that ended {self.ending!r} has no cause")
        if self.cause is Cause.UV_OUTDATED and self.ending is not Ending.SETUP_FAILED:
            raise ValueError("Only a setup failure is uv_outdated")

    @property
    def success(self) -> bool:
        """Whether the tests passed."""
        return self.ending is Ending.PASSED

    @property
    def skipped(self) -> bool:
        """Whether the version did not run to the end: fail-fast or the run's
        deadline kept it from starting, or an interrupt stopped it.

        Nothing was measured and no report written for it. One the deadline
        kept from starting fails the run (``failed``); the others are neither
        successes nor failures (``no_verdict``).
        """
        return self.ending in (Ending.NOT_STARTED, Ending.SKIPPED, Ending.INTERRUPTED)

    @property
    def interrupted(self) -> bool:
        """Whether Ctrl-C, SIGTERM or SIGHUP stopped the run before this version
        finished. Such a version is also ``skipped``: it reached no verdict, so
        counts treat it as one that did not run."""
        return self.ending is Ending.INTERRUPTED

    @property
    def setup_failed(self) -> bool:
        """Whether uv could not provide the interpreter or install the
        environment, so no test ran."""
        return self.ending is Ending.SETUP_FAILED

    @property
    def deadline_reached(self) -> bool:
        """Whether the run's deadline passed before this version finished.

        One it kept from starting is also ``skipped``; one it stopped, in setup
        or its tests, failed, as a timeout does. Either way it was not tested
        in the time the run had, so it fails the run unless it is allowed to
        fail.
        """
        return self.ending is Ending.NOT_STARTED or self.cause is Cause.DEADLINE

    @property
    def uv_outdated(self) -> bool:
        """Whether setup failed because the uv in use has no download for the
        Python asked for.

        uv embeds its list of downloads, so a cycle released after it is out
        of its reach. Upgrading uv fixes it, not the project, so a run whose
        only failures are these exits 3, not 1.
        """
        return self.cause is Cause.UV_OUTDATED

    @property
    def timed_out(self) -> bool:
        """Whether the version's own limit stopped it -- the timeout of its
        tests, or of its setup. The run's deadline is ``deadline_reached``."""
        return self.cause is Cause.TIMED_OUT

    @property
    def headline(self) -> Headline:
        """How this version reads wherever a finished version is shown."""
        if self.ending is Ending.SKIPPED:
            return Headline(self.ending, "fail-fast")
        if self.ending is Ending.NOT_STARTED:
            return Headline(self.ending, "deadline passed", self.allowed_failure)
        if self.ending in _FAILURES:
            why = None if self.cause is None else str(self.cause)
            return Headline(self.ending, why, self.allowed_failure)
        return Headline(self.ending)

    @property
    def no_verdict(self) -> bool:
        """Whether fail-fast kept this version from starting or an interrupt
        stopped it: neither a success nor a failure, it is counted as skipped.
        A version the deadline kept from starting is not one of these: it was
        due to run in the time the run had, and did not."""
        return self.ending in (Ending.SKIPPED, Ending.INTERRUPTED)

    @property
    def failed(self) -> bool:
        """Whether this version fails the run: it did not pass, it is not one
        with ``no_verdict``, and it was not allowed to fail. Every verdict and
        count reads this."""
        return not self.success and not self.no_verdict and not self.allowed_failure

    @property
    def output_truncated(self) -> bool:
        """Whether captured output was too large to keep in full.

        The marker in the text is the record, so this stays true of a result
        rebuilt from its fields -- and a consumer of the JSON payload is told
        that it is not seeing everything the suite printed.
        """
        return any(ELISION_PREFIX in text for text in (self.output, self.error) if text)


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
    """Whether uv runs: the answer the pre-flight check got, asked once per process.

    Returns:
        True if ``uv --version`` ran and succeeded
    """
    return tools.uv_version_output() is not None


# The oldest uv whose `uv run` takes every flag testudos passes without
# invalidating `--locked`: before 0.13.0, `--exclude-newer-package` (which
# every coverage run passes) made uv judge any uv.lock out of date. 0.13.0 is
# also the first uv that can download CPython 3.15.0. install-check.yml runs
# the smoke project at this version; a test keeps the two equal.
MIN_UV_VERSION = Version("0.13.0")


def uv_version_problem(missing: str = UV_MISSING_MESSAGE) -> tuple[str, bool] | None:
    """Why the uv on PATH will not do, if it will not.

    Below :data:`MIN_UV_VERSION`, uv mishandles ``--exclude-newer-package``,
    which every command installing coverage passes -- rejecting it, or
    calling any ``uv.lock`` out of date under ``--locked`` -- and cannot
    download CPython 3.15. Versions would fail their setup, and the host its
    coverage combine and report, as if the project were at fault rather
    than uv.

    Args:
        missing: What to say when uv does not run at all, in the caller's
            terms: the coverage commands name coverage

    Returns:
        None when uv is new enough; otherwise the message, and whether it is
        fatal. A version that cannot be read (a development build, a wrapper
        that prints something else) is not: it is worth a warning, not a
        refusal to run.
    """
    printed = tools.uv_version_output()
    if printed is None:
        return missing, True
    try:
        found: Version | None = Version(tools.parse_uv_version(printed) or "")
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


def _allowing(plan: RunPlan, version: str, result: TestResult) -> TestResult:
    """Mark a failure the plan allows, a version the deadline kept from starting included."""
    if result.failed and version in plan.allow_failure:
        result.allowed_failure = True
    return result


async def prepare_coverage_run_async(plan: RunPlan) -> None:
    """Make what a coverage run's command refers to exist, for this plan.

    The data directory, and the config ``--rcfile`` names, written whatever
    is there already: an earlier run's may have measured another source,
    tested the editable install, or read a coverage configuration since
    changed. For a version run on its own; the executors write the config
    once for all their versions (:func:`_prepare_coverage_async`).
    """
    ensure_coverage_dir(plan.working_dir)
    limit, _ = _capped(RCFILE_TIMEOUT, plan)
    await write_run_config_async(
        plan.working_dir,
        plan.coverage_source,
        installed=not plan.editable,
        timeout=limit or RCFILE_TIMEOUT,
        deadline=plan.deadline_at,
    )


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


DEADLINE_SKIP_MESSAGE = "Not started: the run's deadline passed before this version started"


def deadline_skipped(version: str) -> TestResult:
    """The result recorded for a version the run's deadline kept from starting.

    It fails the run, so the executors pass it through :func:`_allowing`.
    """
    return TestResult(
        version=version,
        ending=Ending.NOT_STARTED,
        return_code=SKIPPED_RETURN_CODE,
        error=DEADLINE_SKIP_MESSAGE,
    )


def run_single_test(
    plan: RunPlan, version: str, *, capture_output: bool = True, slots: int = 1
) -> TestResult:
    """Run tests for a single Python version, outside any event loop.

    :func:`run_single_test_async` under ``asyncio.run()``. Inside a running
    event loop, await that instead.
    """
    return asyncio.run(
        run_single_test_async(plan, version, slots=slots, capture_output=capture_output)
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
    unstarted = outcome.unstarted(UV_MISSING_MESSAGE)
    if unstarted is not None:
        return TestResult(
            version=version,
            ending=Ending.FAILED,
            return_code=-1,
            error=unstarted,
            duration=outcome.duration,
            python=python,
            setup_duration=setup_duration,
            cause=Cause.DID_NOT_START,
        )
    if outcome.timed_out:
        timed_out = (
            f"Stopped at the run's deadline after {format_seconds(round(timeout or 0))} seconds"
            if deadline
            else f"Test timed out after {format_seconds(timeout or 0)} seconds"
        )
        return TestResult(
            version=version,
            ending=Ending.FAILED,
            return_code=-1,
            output=outcome.stdout,
            error=f"{timed_out}\n{outcome.stderr}" if outcome.stderr else timed_out,
            duration=outcome.duration,
            python=python,
            setup_duration=setup_duration,
            cause=Cause.DEADLINE if deadline else Cause.TIMED_OUT,
        )
    return TestResult(
        version=version,
        ending=Ending.PASSED if outcome.returncode == 0 else Ending.FAILED,
        return_code=outcome.returncode,
        output=outcome.stdout,
        error=outcome.stderr,
        duration=outcome.duration,
        python=python,
        setup_duration=setup_duration,
        stray_processes=outcome.stray,
    )


# What uv prints when it found no interpreter for the request and was allowed
# to download one, but has no download for it. With downloads disabled,
# --offline or only-system interpreters it prints no such hint, and a newer uv
# would not help those. uv prints it as well for a Python older than its
# downloads (3.7) or one that does not exist (3.12.99), so the hint alone
# decides nothing: see _no_download_reason().
_NO_DOWNLOAD_HINT = "uv embeds available Python downloads and may require an update"

# The interpreters uv finds and the downloads it embeds, the newest release of
# each cycle; uv 0.13.0 has the JSON output. It honours the same settings and
# environment the setup ran under: no downloads are listed when they are off.
_PYTHON_LIST_COMMAND = ["uv", "python", "list", "--output-format", "json"]


class _Listed(NamedTuple):
    """One interpreter ``uv python list`` printed."""

    # The cycle, build and implementation, as a request names them.
    python: PythonVersion
    # The release, as uv printed it: "3.15.0".
    release: str
    installed: bool

    def __str__(self) -> str:
        """The release in testudos' notation: ``3.15.0``, ``3.15.0t``, ``pypy3.11.13``."""
        prefix = "pypy" if self.python.implementation == "pypy" else ""
        return f"{prefix}{self.release}{'t' if self.python.freethreaded else ''}"


def _listed_pythons(printed: str | None) -> list[_Listed]:
    """What ``uv python list --output-format json`` printed, as far as it can be read.

    Implementations a request cannot name (GraalPy) and builds other than the
    default and the free-threaded one (debug) are left out; so is anything
    that does not read, and output that is not the JSON expected is nothing.
    """
    try:
        entries = json.loads(printed or "")
    except ValueError:
        return []
    listed: list[_Listed] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or entry.get("variant") not in ("default", "freethreaded"):
            continue
        release = str(entry.get("version"))
        try:
            python = dataclasses.replace(
                PythonVersion.parse(release),
                freethreaded=entry["variant"] == "freethreaded",
                implementation=str(entry.get("implementation")),
            )
        except InvalidPythonVersionError:
            continue
        listed.append(_Listed(python, release, entry.get("path") is not None))
    return listed


async def _read_python_list(plan: RunPlan) -> list[_Listed] | None:
    """Run ``uv python list``: what it printed, or None when it failed.

    Output that is not the JSON expected reads as nothing listed, which a
    later read would print again; a command that failed or timed out may not.
    """
    limit, _ = _capped(tools.TOOL_CHECK_TIMEOUT, plan)
    outcome = await _run_process_async(
        _PYTHON_LIST_COMMAND, plan.working_dir, limit, deadline=plan.deadline_at
    )
    return _listed_pythons(outcome.stdout) if outcome.returncode == 0 else None


# The listing, read once per process, by the first setup failure that needs it.
_python_list: asyncio.Task[list[_Listed] | None] | None = None


def _read_again(listing: asyncio.Task[list[_Listed] | None]) -> bool:
    """Whether a read of the listing is no answer to keep.

    One an interrupt cancelled, one that raised or failed, and one in flight
    on an event loop that has since closed: a library caller's earlier
    ``asyncio.run()``.
    """
    if not listing.done():
        return listing.get_loop() is not asyncio.get_running_loop()
    return listing.cancelled() or listing.exception() is not None or listing.result() is None


async def _known_pythons(plan: RunPlan) -> list[_Listed]:
    """What ``uv python list`` says, read once per process and only when asked.

    Read in the directory of the version that first asks, so a project's own
    uv settings apply. Versions that ask while it is being read wait for the
    same read. Only a read that worked is kept: after one that failed or
    raised, the next version to ask reads again. Those waiting on it are told
    nothing is listed, so their setup failures stand as uv reported them.
    """
    global _python_list
    listing = _python_list
    if listing is None or _read_again(listing):
        listing = _python_list = asyncio.ensure_future(_read_python_list(plan))
    try:
        listed = listing.result() if listing.done() else await asyncio.shield(listing)
    except Exception:
        return []
    return listed or []


def _newest_download(version: str, listed: list[_Listed]) -> _Listed | None:
    """The newest download of ``version``'s kind, if ``version`` is past all of them.

    That is: this uv downloads that implementation and build, ``version`` is
    a later cycle or pre-release than every one of them, and no installed
    interpreter is of it. A patch release counts as its cycle: 3.12.99 is of
    a cycle this uv has, and whether that patch exists, or a later uv has it,
    cannot be told without the network, so it stays an ordinary failure.
    """
    try:
        requested = PythonVersion.parse(version)
    except InvalidPythonVersionError:
        return None
    kind = [
        listing
        for listing in listed
        if listing.python.implementation == requested.implementation
        and listing.python.freethreaded == requested.freethreaded
    ]
    downloads = [listing for listing in kind if not listing.installed]
    if not downloads or any(listing.installed and listing.python == requested for listing in kind):
        return None
    newest = max(downloads, key=lambda listing: listing.python)
    return newest if newest.python < requested else None


async def _no_download_reason(plan: RunPlan, version: str, setup: _Outcome) -> str | None:
    """Why setup failed, when it is that this uv is too old for the Python asked for.

    It is when uv said it has no download for the request (the hint), and
    its own list of Pythons agrees that the request is newer than any it can
    download: upgrading uv is then what fixes it. None otherwise, and for a
    hint uv rewords, which leaves an ordinary setup failure.
    """
    if setup.unstarted(UV_MISSING_MESSAGE) is not None or setup.timed_out or setup.returncode == 0:
        return None
    if _NO_DOWNLOAD_HINT not in " ".join((setup.stderr or "").split()):
        return None
    newest = _newest_download(version, await _known_pythons(plan))
    if newest is None:
        return None
    # Cached for the pre-flight check, but not for a library caller's first run.
    uv = await asyncio.to_thread(tools.uv_version)
    return (
        f"Setup failed: uv {uv or '(version unknown)'} has no download for Python {version}; "
        f"the newest it can download is {newest}. uv embeds the list of Pythons it can "
        "install, so one released after it needs a newer uv: upgrade uv (`uv self update`, "
        "or move the version you pin); no test ran"
    )


def _setup_failure(
    version: str,
    setup: _Outcome,
    timeout: float | None,
    *,
    deadline: bool = False,
    no_download: str | None = None,
) -> TestResult | None:
    """The result for a version whose setup failed, or None if it worked.

    A setup failure is uv failing to provide the interpreter or install the
    environment -- an unreachable index, a version uv cannot download, a
    dependency that will not resolve -- before any test ran. It is reported
    as that, not as a test failure, and with what uv printed. ``no_download``
    is :func:`_no_download_reason`'s: such a setup is marked ``uv_outdated``,
    with the upgrade it needs. What stopped it is the result's ``cause``, as
    for the tests (:func:`_test_result`).
    """
    cause: Cause | None = None
    unstarted = setup.unstarted(UV_MISSING_MESSAGE)
    if unstarted is not None:
        cause, reason = Cause.DID_NOT_START, unstarted
    elif setup.timed_out and deadline:
        cause = Cause.DEADLINE
        reason = f"Stopped at the run's deadline during setup of Python {version}; no test ran"
    elif setup.timed_out:
        cause = Cause.TIMED_OUT
        reason = (
            f"Setup timed out after {format_seconds(timeout or 0)} seconds, downloading "
            f"Python {version} or installing the environment; no test ran"
        )
    elif no_download is not None:
        cause, reason = Cause.UV_OUTDATED, no_download
    elif setup.returncode != 0:
        reason = (
            f"Setup failed: uv could not provide Python {version} or install the "
            "environment, so no test ran"
        )
    else:
        return None
    return TestResult(
        version=version,
        ending=Ending.SETUP_FAILED,
        return_code=setup.returncode,
        output=setup.stdout,
        error=f"{reason}\n{setup.stderr}" if setup.stderr else reason,
        setup_duration=setup.duration,
        cause=cause,
    )


# How long asking a version's environment for its pytest may take. After a
# setup it comes from uv's cache; without one uv may resolve it again.
PYTEST_VERSION_TIMEOUT = 300.0


async def installed_pytest(
    plan: RunPlan, version: str, online: bool, *, before_tests: bool = False
) -> PytestVersion | None:
    """Ask the target environment which pytest reads the project's options."""
    argv, env = build_pytest_version_command(plan, version, online=online)
    timeout: float | None = PYTEST_VERSION_TIMEOUT
    deadline = None
    if before_tests:
        timeout, _ = _capped(plan.setup_timeout or PYTEST_VERSION_TIMEOUT, plan)
        deadline = plan.deadline_at
    try:
        outcome = await _run_process_async(
            argv, plan.working_dir, timeout, env=env, deadline=deadline
        )
    except OSError:
        return None
    release = re.match(r"([0-9]+)\.([0-9]+)", outcome.stdout or "")
    if outcome.timed_out or outcome.returncode != 0 or release is None:
        return None
    return int(release[1]), int(release[2])


def _probed_python(stdout: str | None) -> str | None:
    """The interpreter version the setup probe printed, if it printed one."""
    lines = [line.strip() for line in (stdout or "").splitlines() if line.strip()]
    if lines and re.fullmatch(r"\d+\.\d+\.\d+\S*", lines[-1]):
        return lines[-1]
    return None


async def run_single_test_async(
    plan: RunPlan,
    version: str,
    *,
    slots: int = 1,
    capture_output: bool = True,
    run_config_written: bool = False,
) -> TestResult:
    """Run tests for a single Python version: setup, then the tests.

    The version starts whatever the time: the executors decide whether the
    run's deadline keeps it from starting, before they announce it. Past the
    deadline, each phase is stopped as it starts.

    Args:
        plan: The execution plan
        version: Python version to test (e.g., "3.11")
        slots: How many suites run at the same time as this one, counting
            it, which sizes pytest-xdist (:func:`xdist_workers`)
        capture_output: Keep the tests' output in the result. Off streams it to
            the terminal instead, which only a caller running one version at
            a time can do -- concurrent runs would interleave. Setup is
            always captured: what uv printed is the failure's explanation.
        run_config_written: The coverage config the command names has been
            written for this run already, as the executors write it once
            for all their versions. Otherwise a coverage plan writes it here
            (:func:`prepare_coverage_run_async`).

    Returns:
        TestResult with the outcome
    """
    # What goes in the directory is prepared only while it exists: making
    # .testudos/ there would recreate a package deleted during the run, which
    # the first command below then reports as missing.
    present = plan.working_dir.is_dir()
    if plan.coverage and present and not run_config_written:
        await prepare_coverage_run_async(plan)
    if plan.junit_dir is not None and present:
        # Gone before the version runs, so a report that exists afterwards is
        # this run's: a version whose suite never wrote one gets testudos'
        # own. The executors have removed it already (_clear_stale_junit);
        # this is for a version run on its own.
        report = junit_path(plan.working_dir, plan.junit_dir, version, plan.package)
        ignore_state_dir_of(report)
        report.unlink(missing_ok=True)

    python: str | None = None
    setup_duration: float | None = None
    offline = False
    if plan.setup:
        limit, by_deadline = _capped(plan.setup_timeout, plan)
        setup = await _run_process_async(
            plan.setup_command_for(version), plan.working_dir, limit, deadline=plan.deadline_at
        )
        failed = _setup_failure(
            version,
            setup,
            limit,
            deadline=by_deadline,
            no_download=await _no_download_reason(plan, version, setup),
        )
        if failed is not None:
            return _allowing(plan, version, failed)
        limit, _ = _capped(plan.setup_timeout, plan)
        check = await _run_process_async(
            plan.offline_check_command_for(version),
            plan.working_dir,
            limit,
            env=without_uv_credentials(dict(os.environ)),
            deadline=plan.deadline_at,
        )
        offline = check.returncode == 0
        python = _probed_python(setup.stdout)
        setup_duration = setup.duration + check.duration

    pytest_version = None
    if cov_switch_depends_on_pytest(plan):
        pytest_version = await installed_pytest(plan, version, not offline, before_tests=True)
        # An inactive file cannot tell us the plugin is installed. If the
        # probe fails, leave pytest's arguments alone and report conservatively.
        command = build_test_command(
            plan,
            version,
            offline=offline,
            disable_pytest_cov=pytest_version is not None
            and asks_for_pytest_cov(plan, pytest_version),
        )
    else:
        command = plan.command_for(version) if offline else plan.online_command_for(version)
    limit, by_deadline = _capped(plan.timeout, plan)
    outcome = await _run_process_async(
        command,
        plan.working_dir,
        limit,
        capture=capture_output,
        env=_child_environment(
            slots,
            offline=offline,
            safe_path=not plan.editable and imports_the_working_directory(plan),
        ),
        deadline=plan.deadline_at,
    )
    result = _test_result(
        version, outcome, limit, python=python, setup_duration=setup_duration, deadline=by_deadline
    )
    result.ran_online = plan.setup and not offline
    result.pytest_version = pytest_version
    return _allowing(plan, version, result)


def _clear_stale_junit(plan: RunPlan) -> None:
    """Delete earlier runs' JUnit reports before any version starts.

    After a run, a report that exists is taken to be this run's: the
    reporting step writes testudos' own only for a version that has none.
    So every planned version's report goes now, including the reports of
    versions that will never start -- fail-fast, the deadline or an interrupt
    keeping them from it -- where the directory is kept between runs.

    A version since dropped from the matrix goes too when the run is the
    project's whole matrix (``RunPlan.whole_matrix``), or a report viewer
    would read its old report as this run's. A caller that picked its
    versions may be collecting them a run at a time, so its other versions'
    reports stay.
    """
    if plan.junit_dir is None:
        return
    for version in plan.versions:
        junit_path(plan.working_dir, plan.junit_dir, version, plan.package).unlink(missing_ok=True)
    if not plan.whole_matrix:
        return
    directory = junit_path(plan.working_dir, plan.junit_dir, "0", plan.package).parent
    for report in directory.glob("*.xml"):
        try:
            PythonVersion.request(report.stem)
        except InvalidPythonVersionError:
            continue
        if report.stem not in plan.versions:
            report.unlink(missing_ok=True)


async def _prepare_coverage_async(plan: RunPlan) -> None:
    """Make the coverage directory this run's, before any version runs.

    Data left by an earlier run is deleted here rather than left to be
    overwritten: only the versions that execute overwrite theirs, so a
    skipped or timed-out version would otherwise contribute stale numbers to
    this run's report. After this, a data file exists only if this run wrote
    it. Awaited: several packages share one event loop, and a blocking
    subprocess would serialise them.
    """
    if not plan.coverage:
        return
    ensure_coverage_dir(plan.working_dir)
    clear_coverage_data(plan.working_dir, plan.versions, others=plan.whole_matrix)
    # Once per run, so it reflects the project's coverage settings as they
    # are now, and concurrent versions do not each rewrite it.
    limit, _ = _capped(RCFILE_TIMEOUT, plan)
    await write_run_config_async(
        plan.working_dir,
        plan.coverage_source,
        installed=not plan.editable,
        timeout=limit or RCFILE_TIMEOUT,
        deadline=plan.deadline_at,
    )


async def _run_version(
    plan: RunPlan, version: str, *, slots: int, capture_output: bool = True
) -> TestResult:
    """One version, for an executor: :func:`run_single_test_async`, or why it raised.

    What raises there -- preparing a directory that cannot be written, a pipe
    that fails to read -- is that version's failure, not its siblings': the
    versions that finished keep their results, and fail-fast treats it as any
    other failure. An interrupt is not an ``Exception``, and still stops the
    run.
    """
    try:
        return await run_single_test_async(
            plan, version, slots=slots, capture_output=capture_output, run_config_written=True
        )
    except Exception as e:
        return _allowing(
            plan,
            version,
            TestResult(
                version=version,
                ending=Ending.FAILED,
                return_code=-1,
                error=str(e) or type(e).__name__,
                cause=Cause.ERROR,
            ),
        )


def executed_versions(results: dict[str, TestResult]) -> list[str]:
    """The versions a run actually executed, in the order they were planned.

    Fail-fast records the versions it skipped rather than dropping them, so
    the results dict is not the same thing as the list of versions that ran.
    Coverage reporting needs the latter: a skipped version measured nothing,
    and nor did one whose uv was too old to set it up (``uv_outdated``),
    which uv refused before it looked at the project.
    """
    return [
        version
        for version, result in results.items()
        if not result.skipped and not result.uv_outdated
    ]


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
    """Map a finished result to its terminal status.

    A version the deadline kept from starting is FAILED, as one it stopped
    is: only a version with no verdict is SKIPPED.
    """
    if result.no_verdict:
        return TestStatus.SKIPPED
    return TestStatus.PASSED if result.success else TestStatus.FAILED


def run_tests_sequential(
    plan: RunPlan,
    on_status_change: StatusCallback | None = None,
    *,
    capture_output: bool = True,
) -> dict[str, TestResult]:
    """Run tests one Python version at a time, outside any event loop.

    :func:`run_tests_sequential_async` under ``asyncio.run()``. Inside a
    running event loop, await that instead.

    Returns:
        Dictionary mapping version to TestResult. Versions skipped by
        fail-fast are recorded with :attr:`TestStatus.SKIPPED`, not omitted.
    """
    return asyncio.run(
        run_tests_sequential_async(plan, on_status_change, capture_output=capture_output)
    )


async def run_tests_sequential_async(
    plan: RunPlan,
    on_status_change: StatusCallback | None = None,
    limiter: asyncio.Semaphore | None = None,
    *,
    capture_output: bool = True,
) -> dict[str, TestResult]:
    """Run tests one version at a time without blocking the event loop.

    Awaits each subprocess, so concurrent callers (the multi-package runner
    runs one coroutine per package) keep making progress. Output is captured
    unless ``capture_output`` is off, which only a caller running nothing
    else at the same time can ask for: the tests then stream to the terminal.

    This path takes the run's limiter too: one version at a time is only one
    process *per package*, and a workspace running its packages in parallel
    is running one of these per package.

    Args:
        plan: The execution plan
        on_status_change: Optional callback for progress updates
        limiter: The run's ceiling on concurrent uv processes, shared with
            every other package. One is created from the plan if omitted.
        capture_output: Keep each version's output in its result rather
            than streaming it

    Returns:
        Dictionary mapping version to TestResult. Versions skipped by
        fail-fast are recorded with :attr:`TestStatus.SKIPPED`, not omitted.
    """
    results: dict[str, TestResult] = {}
    limiter = limiter or make_limiter(plan.max_concurrency)
    # One at a time within this package, but a workspace overlaps packages.
    slots = getattr(limiter, "slots", None) or 1
    _clear_stale_junit(plan)
    await _prepare_coverage_async(plan)

    for index, version in enumerate(plan.versions):
        async with limiter:
            # Checked once a slot is free, before the version is announced:
            # the deadline can pass while another package holds the slot.
            if _past_deadline(plan):
                _record_skipped(
                    plan, plan.versions[index:], results, on_status_change, deadline=True
                )
                break
            _notify(on_status_change, version, TestStatus.RUNNING)
            result = await _run_version(plan, version, slots=slots, capture_output=capture_output)
        results[version] = result

        _notify(on_status_change, version, _completion_status(result), result)

        # Once the deadline has passed it is why the rest do not start, even
        # after a failure: the next turn of the loop records them. A uv too old
        # for one version says nothing about the project, so it does not stop
        # the versions after it from saying something.
        if plan.fail_fast and result.failed and not result.uv_outdated and not _past_deadline(plan):
            _record_skipped(plan, plan.versions[index + 1 :], results, on_status_change)
            break

    return results


async def run_tests_parallel_async(
    plan: RunPlan,
    on_status_change: StatusCallback | None = None,
    limiter: asyncio.Semaphore | None = None,
) -> dict[str, TestResult]:
    """Run tests in parallel across Python versions.

    Every version waits on the run's ``limiter``, which caps uv processes
    across the whole run: packages and versions multiply, so twenty packages
    of four versions would otherwise be eighty environment builds at once.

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
    if not plan.versions:
        return {}

    _clear_stale_junit(plan)
    await _prepare_coverage_async(plan)

    for version in plan.versions:
        _notify(on_status_change, version, TestStatus.PENDING)

    limiter = limiter or make_limiter(plan.max_concurrency)
    slots = getattr(limiter, "slots", None) or plan_slots(plan)

    async def run_one(version: str) -> tuple[str, TestResult]:
        async with limiter:
            # Checked once a slot is free, before the version is announced:
            # the deadline can pass while the version waits for one.
            if _past_deadline(plan):
                result = _allowing(plan, version, deadline_skipped(version))
            else:
                _notify(on_status_change, version, TestStatus.RUNNING)
                result = await _run_version(plan, version, slots=slots)

            _notify(on_status_change, version, _completion_status(result), result)

            return version, result

    return dict(await asyncio.gather(*(run_one(v) for v in plan.versions)))


def interrupted_result(version: str) -> TestResult:
    """The result recorded for a version an interrupt stopped before it finished."""
    return TestResult(
        version=version,
        ending=Ending.INTERRUPTED,
        return_code=INTERRUPTED_RETURN_CODE,
        error="Interrupted before this version finished",
    )


def _record_skipped(
    plan: RunPlan,
    versions: list[str],
    results: dict[str, TestResult],
    on_status_change: StatusCallback | None,
    *,
    deadline: bool = False,
) -> None:
    """Record versions that fail-fast, or the run's deadline, kept from running.

    Skipped versions stay in the results so reports and JSON output can say
    "3 requested, 1 failed, 2 skipped" instead of quietly losing them.
    """
    for version in versions:
        result = (
            _allowing(plan, version, deadline_skipped(version))
            if deadline
            else TestResult(
                version=version,
                ending=Ending.SKIPPED,
                return_code=SKIPPED_RETURN_CODE,
                error="Skipped: an earlier Python version failed and fail-fast is enabled",
            )
        )
        results[version] = result
        _notify(on_status_change, version, _completion_status(result), result)
