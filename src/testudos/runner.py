"""Test runner orchestration for testudos.

This module provides a high-level TestRunner class that orchestrates
test execution across multiple Python versions, abstracting the details
of version resolution, execution strategy, and result collection.
"""

from __future__ import annotations

import asyncio
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from testudos.config import TestudosConfig
from testudos.executor import (
    StatusCallback,
    TestResult,
    build_test_command,
    default_max_concurrency,
    resolve_max_concurrency,
    run_tests_parallel_async,
    run_tests_sequential,
    run_tests_sequential_async,
)
from testudos.versions import (
    SupportedVersion,
    VersionResolution,
    VersionSource,
    get_supported_versions_with_source,
    resolve_test_versions,
)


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
        default_index: URL of the default package index (replaces PyPI)
        index: List of additional package index URLs
        find_links: List of local/remote directories for packages
        no_index: Whether to disable registry indexes, or None to take
            whatever the configuration says
        index_strategy: Strategy for resolving across multiple indexes
        capture_output: Capture stdout/stderr instead of streaming to the
            terminal (sequential mode only; parallel mode always captures)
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
    default_index: str | None = None
    index: list[str] | None = None
    find_links: list[str] | None = None
    no_index: bool | None = None
    index_strategy: str | None = None
    capture_output: bool = False


def _copy_list(values: list[str] | None) -> list[str] | None:
    """Copy a list into the plan, treating empty as absent.

    The plan must not alias a list the configuration still owns, and an
    empty list means "nothing configured" everywhere these are read.
    """
    return list(values) if values else None


def _resolve_flag(requested: bool | None, configured: bool) -> bool:
    """Decide a boolean setting from the request and the configuration.

    ``None`` means the user said nothing, so the configuration decides;
    ``True`` and ``False`` are both explicit and both win. Merging with
    ``or`` instead made a configured ``true`` unturnoffable: there was no
    value the CLI could pass that meant "no".
    """
    return configured if requested is None else requested


def _resolve_timeout(options: RunOptions, config: TestudosConfig) -> float | None:
    """Decide the per-version timeout from the options and the config.

    ``--no-timeout`` has to win over a configured timeout, and it arrives as
    the absence of a value, so it needs its own flag to be distinguishable
    from a user who simply did not ask for one.

    Regression: this merge used to run twice — once in ``cli.py``, which
    resolved ``--no-timeout`` to None correctly, and again here, which read
    that None as "unset" and substituted ``config.timeout``. A project with
    ``timeout = 300`` configured therefore ignored ``--no-timeout``
    completely.
    """
    if options.no_timeout:
        return None
    if options.timeout is not None:
        return options.timeout
    return config.timeout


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
            own runtime dependencies (pytest plugins, for instance)
        working_dir: Working directory for test execution
        parallel: Whether tests will run in parallel
        max_jobs: Maximum parallel jobs (None = one per version)
        max_concurrency: Ceiling on uv processes in flight at once. Unlike
            ``max_jobs`` this is a property of the run rather than of this
            package: in a workspace one limiter is shared by every package,
            so the guarantee holds however many packages there are.
        timeout: Timeout in seconds per Python version (None = no timeout)
        fail_fast: Stop after the first failing version (sequential modes only)
        capture_output: Capture stdout/stderr rather than streaming it
            (sequential mode only; the async paths always capture)
        coverage: Whether coverage collection is enabled
        coverage_source: Source directories for coverage
        default_index: URL of the default package index (replaces PyPI)
        index: List of additional package index URLs
        find_links: List of local/remote directories for packages
        no_index: Whether to disable registry indexes
        index_strategy: Strategy for resolving across multiple indexes
        command_args: The argv list that will be executed, per version
        commands: Shell-quoted rendering of ``command_args``, for display
    """

    versions: list[str] = field(default_factory=list)
    test_command: str = "pytest"
    test_args: list[str] = field(default_factory=list)
    test_dependencies: list[str] = field(default_factory=list)
    working_dir: Path = Path(".")
    parallel: bool = False
    max_jobs: int | None = None
    max_concurrency: int = field(default_factory=default_max_concurrency)
    timeout: float | None = None
    fail_fast: bool = True
    capture_output: bool = False
    coverage: bool = False
    coverage_source: list[str] | None = None
    default_index: str | None = None
    index: list[str] | None = None
    find_links: list[str] | None = None
    no_index: bool = False
    index_strategy: str | None = None
    command_args: list[list[str]] = field(init=False, default_factory=list)
    commands: list[str] = field(init=False, default_factory=list)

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
        self.commands = [shlex.join(args) for args in self.command_args]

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
    ) -> RunPlan:
        """Resolve CLI options against project configuration into a plan.

        CLI options win where they were given; the config supplies the rest.

        Every list is copied on the way in. Storing the config's own list
        object would leave the plan and the ``TestudosConfig`` it came from
        sharing mutable state -- and in a workspace that config is held for
        the whole run and re-read afterwards for coverage settings, so one
        ``plan.test_args.append(...)`` would quietly rewrite the package's
        configuration for every later reader. ``test_dependencies`` already
        copied; the rest now match it.
        """
        return cls(
            versions=list(versions),
            test_command=config.test_command,
            test_args=list(config.test_args),
            test_dependencies=(
                list(config.test_dependencies) + list(options.test_dependencies or [])
            ),
            working_dir=working_dir,
            parallel=_resolve_flag(options.parallel, config.parallel),
            max_jobs=options.max_jobs if options.max_jobs is not None else config.max_jobs,
            max_concurrency=resolve_max_concurrency(
                options.max_concurrency, config.max_concurrency
            ),
            timeout=_resolve_timeout(options, config),
            fail_fast=options.fail_fast,
            capture_output=options.capture_output,
            coverage=_resolve_flag(options.coverage, config.coverage),
            coverage_source=_copy_list(options.coverage_source or config.coverage_source),
            default_index=options.default_index or config.default_index,
            index=_copy_list(options.index or config.index),
            find_links=_copy_list(options.find_links or config.find_links),
            no_index=_resolve_flag(options.no_index, config.no_index),
            index_strategy=options.index_strategy or config.index_strategy,
        )


class TestRunner:
    """Orchestrates test execution across multiple Python versions.

    This class provides a high-level interface for running tests,
    handling version resolution, configuration loading, and execution
    strategy selection.

    Example:
        runner = TestRunner(project_path=Path("."))
        results = runner.run(RunOptions(parallel=True))
    """

    def __init__(
        self,
        project_path: Path,
        config: TestudosConfig | None = None,
        explicit_versions: list[str] | None = None,
        include_prerelease: bool | None = None,
        offline: bool | None = None,
        supported_versions: list[SupportedVersion] | None = None,
        version_source: VersionSource | None = None,
    ) -> None:
        """Initialize the test runner.

        Args:
            project_path: Path to the project directory
            config: Optional pre-loaded configuration (loads from pyproject.toml if None)
            explicit_versions: Optional list of specific versions to test
            include_prerelease: Whether to include pre-release versions during
                auto-detection, or None to take whatever the configuration
                says. False is a refusal and overrides a configured true.
            offline: Whether to skip the endoflife.date API call and use
                cached/bundled versions only, or None to take whatever the
                configuration says. False is a refusal and overrides a
                configured true.
            supported_versions: Pre-fetched supported versions to resolve
                against instead of calling the endoflife.date API/cache. A
                caller resolving several packages (the multi-package runner)
                fetches this once and passes it to every ``TestRunner`` that
                shares the same effective ``offline`` setting.
            version_source: Which step of the fallback chain produced
                ``supported_versions``, so a runner that did not fetch them
                can still report a degraded matrix.
        """
        self.project_path = project_path
        self.pyproject_path = project_path / "pyproject.toml"
        self._explicit_versions = explicit_versions
        self._include_prerelease = include_prerelease
        self._offline = offline
        self._supported_versions = supported_versions
        self._version_source: VersionSource | None = version_source

        # Load configuration if not provided
        if config is None:
            self._config = TestudosConfig.from_pyproject(self.pyproject_path)
        else:
            self._config = config

        self._resolved_versions: list[str] | None = None

    @property
    def config(self) -> TestudosConfig:
        """Get the loaded configuration."""
        return self._config

    @property
    def offline(self) -> bool:
        """Whether this run avoids the endoflife.date API.

        The caller's request wins where it was given; the project's
        ``offline`` setting decides when it was not. They merged with ``or``
        once, which made a configured ``true`` unturnoffable -- there was no
        value the CLI could pass that meant no. Callers that need to report
        or reuse the effective setting (``testudos versions`` fetches
        supported versions itself) read it here rather than recomputing it.
        """
        return _resolve_flag(self._offline, self._config.offline)

    @property
    def include_prerelease(self) -> bool:
        """Whether pre-release cycles are included during auto-detection.

        Resolved the same way as ``offline``: the request if it was given,
        the configuration otherwise.
        """
        return _resolve_flag(self._include_prerelease, self._config.include_prerelease)

    def use_supported_versions(
        self, supported: list[SupportedVersion], source: VersionSource | None = None
    ) -> None:
        """Resolve against an already-fetched supported-version list.

        Only useful before ``versions`` is first read; afterwards the
        resolution is already cached and this has no effect.

        Args:
            supported: The cycles to resolve against
            source: Which step of the fallback chain produced them, so this
                runner can still report a degraded matrix it did not fetch
                itself
        """
        self._supported_versions = supported
        self._version_source = source

    @property
    def version_source(self) -> VersionSource | None:
        """Where this run's supported-version list came from.

        None until ``versions`` has been resolved, and for a run given
        explicit versions -- there is no chain to report on when the user
        named the versions.
        """
        return self._version_source

    @property
    def versions(self) -> list[str]:
        """Get the resolved Python versions to test.

        Raises:
            VersionResolutionError: If version resolution fails
        """
        if self._resolved_versions is None:
            explicit = self._explicit_versions or self._config.python_versions
            if not explicit and self._supported_versions is None:
                # Fetched here rather than inside resolve_test_versions() so
                # that the step of the fallback chain that answered is known
                # to the run, and can reach the --format json payload.
                resolution: VersionResolution = get_supported_versions_with_source(
                    offline=self.offline
                )
                self._supported_versions = resolution.versions
                self._version_source = resolution.source
            self._resolved_versions = resolve_test_versions(
                pyproject_path=self.pyproject_path,
                explicit_versions=explicit,
                include_prerelease=self.include_prerelease,
                offline=self.offline,
                supported=self._supported_versions,
            )
        return self._resolved_versions

    def plan(self, options: RunOptions | None = None) -> RunPlan:
        """Create a plan for the test run.

        Args:
            options: Run options (uses defaults if None)

        Returns:
            RunPlan describing what will be executed
        """
        options = options or RunOptions()
        return RunPlan.from_options(
            versions=self.versions,
            working_dir=self.project_path,
            config=self._config,
            options=options,
        )

    def run(
        self,
        options: RunOptions | None = None,
        on_status_change: StatusCallback | None = None,
    ) -> dict[str, TestResult]:
        """Run tests across all resolved Python versions.

        Args:
            options: Run options (uses defaults if None)
            on_status_change: Optional callback for status updates

        Returns:
            Dictionary mapping version string to TestResult
        """
        options = options or RunOptions()
        plan = self.plan(options)

        if options.dry_run:
            # In dry-run mode, return empty results
            return {}

        if plan.parallel:
            return asyncio.run(run_tests_parallel_async(plan, on_status_change))
        return run_tests_sequential(plan, on_status_change)

    async def run_async(
        self,
        options: RunOptions | None = None,
        on_status_change: StatusCallback | None = None,
        limiter: asyncio.Semaphore | None = None,
    ) -> dict[str, TestResult]:
        """Run tests asynchronously across all resolved Python versions.

        Args:
            options: Run options (uses defaults if None)
            on_status_change: Optional callback for status updates
            limiter: A ceiling on concurrent uv processes to run under. A
                caller running several TestRunners at once passes one limiter
                to all of them, so the ceiling covers the whole run rather
                than each package separately. One is created from the plan
                when omitted.

        Returns:
            Dictionary mapping version string to TestResult
        """
        options = options or RunOptions()
        plan = self.plan(options)

        if options.dry_run:
            return {}

        if plan.parallel:
            return await run_tests_parallel_async(plan, on_status_change, limiter)
        # Sequential *within* this runner, but still awaited: a caller may be
        # running several TestRunners concurrently (the multi-package runner
        # does exactly that), and a blocking subprocess.run() here would
        # serialise them and stall the live display.
        return await run_tests_sequential_async(plan, on_status_change, limiter)
