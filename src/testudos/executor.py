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
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TypeAlias

from packaging.version import InvalidVersion, Version

from testudos import tools
from testudos.coverage import (
    RCFILE_TIMEOUT,
    clear_coverage_data,
    detect_coverage_source,
    ensure_coverage_dir,
    ignore_state_dir_of,
    installed_sources,
    run_config_path,
    write_run_config,
    write_run_config_async,
)

# `X as X` re-exports: the public names this module defined before plan,
# process and cpus were split out of it, so imports of them from here keep
# working. Private names are not re-exported -- import (and patch) them in the
# module that defines and uses them.
from testudos.cpus import (
    FALLBACK_MAX_CONCURRENCY as FALLBACK_MAX_CONCURRENCY,
)
from testudos.cpus import (
    XDIST_WORKERS_ENV as XDIST_WORKERS_ENV,
)
from testudos.cpus import (
    default_max_concurrency as default_max_concurrency,
)
from testudos.cpus import (
    resolve_max_concurrency as resolve_max_concurrency,
)
from testudos.cpus import (
    xdist_workers as xdist_workers,
)
from testudos.plan import (
    ALLOW_FAILURE_KEYWORDS as ALLOW_FAILURE_KEYWORDS,
)
from testudos.plan import (
    DANGEROUS_ARG_PATTERN as DANGEROUS_ARG_PATTERN,
)
from testudos.plan import (
    DEFAULT_SETUP_TIMEOUT as DEFAULT_SETUP_TIMEOUT,
)
from testudos.plan import (
    DEFAULT_TIMEOUT as DEFAULT_TIMEOUT,
)
from testudos.plan import (
    PYTHON_COMMANDS as PYTHON_COMMANDS,
)
from testudos.plan import (
    SETUP_PROBE as SETUP_PROBE,
)
from testudos.plan import (
    CommandValidationError as CommandValidationError,
)
from testudos.plan import (
    RunOptions as RunOptions,
)
from testudos.plan import (
    RunPlan as RunPlan,
)
from testudos.plan import (
    allowed_failures as allowed_failures,
)
from testudos.plan import (
    build_setup_command as build_setup_command,
)
from testudos.plan import (
    build_test_command as build_test_command,
)
from testudos.plan import (
    junit_path as junit_path,
)
from testudos.plan import (
    junit_suite_name as junit_suite_name,
)
from testudos.plan import (
    locked_names as locked_names,
)
from testudos.plan import (
    parse_duration as parse_duration,
)
from testudos.plan import (
    redact_credentials as redact_credentials,
)
from testudos.plan import (
    resolve_flag as resolve_flag,
)
from testudos.plan import (
    resolve_timeout as resolve_timeout,
)
from testudos.plan import (
    runs_pytest as runs_pytest,
)
from testudos.plan import (
    validate_allow_failure as validate_allow_failure,
)
from testudos.plan import (
    validate_dependency_name as validate_dependency_name,
)
from testudos.plan import (
    validate_exclude_newer as validate_exclude_newer,
)
from testudos.plan import (
    validate_find_links as validate_find_links,
)
from testudos.plan import (
    validate_index_strategy as validate_index_strategy,
)
from testudos.plan import (
    validate_index_url as validate_index_url,
)
from testudos.plan import (
    validate_test_command as validate_test_command,
)
from testudos.plan import (
    validate_test_dependencies as validate_test_dependencies,
)
from testudos.plan import (
    validate_test_dependency as validate_test_dependency,
)
from testudos.plan import (
    validate_version as validate_version,
)
from testudos.plan import without_uv_credentials
from testudos.process import (
    CAPTURE_HEAD_BYTES as CAPTURE_HEAD_BYTES,
)
from testudos.process import (
    CAPTURE_TAIL_BYTES as CAPTURE_TAIL_BYTES,
)
from testudos.process import (
    ELISION_PREFIX as ELISION_PREFIX,
)
from testudos.process import (
    CappedBuffer as CappedBuffer,
)
from testudos.process import (
    _Outcome as _Outcome,
)
from testudos.process import (
    _run_process as _run_process,
)
from testudos.process import (
    _run_process_async as _run_process_async,
)
from testudos.tools import tool_available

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

    One of these is shared by every level of a run — see
    :func:`run_tests_parallel_async` for why the per-level semaphores are
    not enough on their own.

    Args:
        limit: The ceiling
        slots: How many processes the run will really overlap, if known
    """
    return Limiter(limit, None if slots is None else max(1, min(limit, slots)))


def _child_environment(slots: int, *, offline: bool = False) -> dict[str, str]:
    """The environment a test process runs in: this one, with xdist sized.

    A value the user set is theirs and left alone. ``offline`` -- the test
    phase after a setup, run ``uv run --offline`` -- also drops the variables
    uv reads index credentials from: uv needs none, and the suite is the
    pull request's code.
    """
    env = without_uv_credentials(dict(os.environ)) if offline else dict(os.environ)
    env.setdefault(XDIST_WORKERS_ENV, str(xdist_workers(slots)))
    return env


def plan_slots(plan: RunPlan) -> int:
    """How many of a plan's versions run at once when it runs on its own."""
    if not plan.parallel or not plan.versions:
        return 1
    return max(
        1, min(plan.max_concurrency, plan.max_jobs or len(plan.versions), len(plan.versions))
    )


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
        stray_processes: True when processes the suite started were still
            running after its tests finished, and testudos stopped them. The
            verdict is uv's exit code either way.
        ran_online: True when the environment setup built could not be
            rebuilt from uv's cache offline -- no cache to keep, or a
            requirement uv cannot resolve offline -- so the tests ran online,
            with uv's credentials in their environment.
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
    stray_processes: bool = False
    ran_online: bool = False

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
    printed = tools.uv_version_output()
    if printed is None:
        return UV_MISSING_MESSAGE, True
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
    """Mark a failure the plan allows."""
    if not result.success and not result.skipped and version in plan.allow_failure:
        result.allowed_failure = True
    return result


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
        write_run_config(
            plan.working_dir,
            _installed_roots(plan),
            timeout=limit or RCFILE_TIMEOUT,
            uv_options=plan.host_uv_options,
        )


async def prepare_coverage_run_async(plan: RunPlan) -> None:
    """:func:`prepare_coverage_run`, without blocking the event loop."""
    ensure_coverage_dir(plan.working_dir)
    if not run_config_path(plan.working_dir).exists():
        limit, _ = _capped(RCFILE_TIMEOUT, plan)
        await write_run_config_async(
            plan.working_dir,
            _installed_roots(plan),
            timeout=limit or RCFILE_TIMEOUT,
            uv_options=plan.host_uv_options,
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
        report = junit_path(plan.working_dir, plan.junit_dir, version, plan.package)
        ignore_state_dir_of(report)
        report.unlink(missing_ok=True)

    python: str | None = None
    setup_duration: float | None = None
    # Whether the tests run --offline: after a setup, unless the offline
    # check that follows it shows the cache cannot rebuild the environment.
    offline = False
    if plan.setup:
        limit, by_deadline = _capped(plan.setup_timeout, plan)
        setup = _run_process(
            plan.setup_command_for(version),
            plan.working_dir,
            limit,
            capture=True,
            deadline=plan.deadline_at,
        )
        failed = _setup_failure(version, setup, limit, deadline=by_deadline)
        if failed is not None:
            return _allowing(plan, version, failed)
        limit, _ = _capped(plan.setup_timeout, plan)
        check = _run_process(
            plan.offline_check_command_for(version),
            plan.working_dir,
            limit,
            capture=True,
            env=without_uv_credentials(dict(os.environ)),
            deadline=plan.deadline_at,
        )
        offline = check.returncode == 0
        python = _probed_python(setup.stdout)
        setup_duration = setup.duration + check.duration

    limit, by_deadline = _capped(plan.timeout, plan)
    outcome = _run_process(
        plan.command_for(version) if offline else plan.online_command_for(version),
        plan.working_dir,
        limit,
        capture=capture_output,
        env=_child_environment(slots, offline=offline),
        deadline=plan.deadline_at,
    )
    result = _test_result(
        version, outcome, limit, python=python, setup_duration=setup_duration, deadline=by_deadline
    )
    result.ran_online = plan.setup and not offline
    return _allowing(plan, version, result)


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
        stray_processes=outcome.stray,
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
        failed = _setup_failure(version, setup, limit, deadline=by_deadline)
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

    limit, by_deadline = _capped(plan.timeout, plan)
    outcome = await _run_process_async(
        plan.command_for(version) if offline else plan.online_command_for(version),
        plan.working_dir,
        limit,
        env=_child_environment(slots, offline=offline),
        deadline=plan.deadline_at,
    )
    result = _test_result(
        version, outcome, limit, python=python, setup_duration=setup_duration, deadline=by_deadline
    )
    result.ran_online = plan.setup and not offline
    return _allowing(plan, version, result)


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
    write_run_config(
        working_dir,
        _installed_roots(plan),
        timeout=limit or RCFILE_TIMEOUT,
        uv_options=plan.host_uv_options,
    )


async def _prepare_coverage_async(plan: RunPlan) -> None:
    """:func:`_prepare_coverage`, awaited: the async executors run several
    packages on one event loop, and a blocking subprocess would serialise them."""
    if not plan.coverage:
        return
    ensure_coverage_dir(plan.working_dir)
    clear_coverage_data(plan.working_dir, plan.versions)
    limit, _ = _capped(RCFILE_TIMEOUT, plan)
    await write_run_config_async(
        plan.working_dir,
        _installed_roots(plan),
        timeout=limit or RCFILE_TIMEOUT,
        uv_options=plan.host_uv_options,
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
