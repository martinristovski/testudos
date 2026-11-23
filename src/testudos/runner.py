"""Test runner orchestration for testudos.

This module provides a high-level TestRunner class that orchestrates
test execution across multiple Python versions, abstracting the details
of version resolution, execution strategy, and result collection.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from testudos.config import UNTESTED_FLOOR_POLICIES, TestudosConfig
from testudos.executor import (
    StatusCallback,
    TestResult,
    run_tests_parallel_async,
    run_tests_sequential,
    run_tests_sequential_async,
)
from testudos.plan import (
    RunOptions,
    RunPlan,
    UvWorkspaces,
    project_requires_python,
    resolve_flag,
)
from testudos.versions import (
    PYTHON_VERSIONS_ENV,
    UNTESTED_FLOOR_ENV,
    SupportedVersion,
    VersionDataUnavailableError,
    VersionResolution,
    VersionResolutionError,
    VersionResolutions,
    VersionSource,
    describe_cycles,
    parse_requires_python,
    resolve_test_versions,
    untested_admitted,
)


def _classifying_warning(resolution: VersionResolution, offline: bool) -> str | None:
    """What a degraded list means when it only classifies named versions.

    The matrix is the user's own, so the fallback's "the matrix is a guess"
    would misdescribe it. What suffers is ``allow-failure = ["prerelease"]``:
    the bundled list marks no cycle a pre-release. A stale cache's warning
    says only where the list came from, which is as true here.
    """
    if resolution.source is not VersionSource.FALLBACK:
        return resolution.warning
    cause = (
        "Offline mode: no cached version data"
        if offline
        else "No usable version data from endoflife.date or the cache"
    )
    return (
        f"{cause}, so no named version counts as a pre-release: "
        'allow-failure "prerelease" lets none of them fail'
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

    # Not a test class, whatever pytest makes of the name.
    __test__ = False

    def __init__(
        self,
        project_path: Path,
        config: TestudosConfig | None = None,
        explicit_versions: list[str] | None = None,
        include_prerelease: bool | None = None,
        offline: bool | None = None,
        supported_versions: list[SupportedVersion] | None = None,
        version_source: VersionSource | None = None,
        strict_versions: bool | None = None,
        package_name: str | None = None,
        *,
        uv_workspaces: UvWorkspaces | None = None,
        resolutions: VersionResolutions | None = None,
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
            strict_versions: Whether a matrix from the bundled fallback list
                is an error rather than a warning, or None to take whatever
                the configuration says.
            package_name: The package's name when it is one of several in a
                workspace, which qualifies its JUnit suites (``RunPlan.package``)
            uv_workspaces: The uv workspaces this runner's plans share with
                other packages' (``RunPlan.from_options``)
            resolutions: Where this runner asks for the supported-version
                list it was not handed, shared with the other packages of a
                workspace so the list is fetched once for all of them
        """
        self.project_path = project_path
        self.pyproject_path = project_path / "pyproject.toml"
        self._explicit_versions = explicit_versions
        self._include_prerelease = include_prerelease
        self._offline = offline
        self._supported_versions = supported_versions
        self._version_source: VersionSource | None = version_source
        self._strict_versions = strict_versions
        self.package_name = package_name
        self._uv_workspaces = uv_workspaces
        self._resolutions = resolutions or VersionResolutions()

        # Load configuration if not provided
        if config is None:
            self._config = TestudosConfig.from_pyproject(self.pyproject_path)
        else:
            self._config = config

        self._resolved_versions: list[str] | None = None
        self._untested: list[str] = []
        self._workspace_excluded: list[str] = []
        self._workspace_requires_python: str | None = None
        self._version_warning: str | None = None

    @property
    def config(self) -> TestudosConfig:
        """Get the loaded configuration."""
        return self._config

    @property
    def offline(self) -> bool:
        """Whether this run avoids the endoflife.date API.

        The caller's request wins where it was given; the project's
        ``offline`` setting decides when it was not, so the CLI can refuse a
        configured ``true``. Callers that need to report or reuse the
        effective setting (``testudos versions`` fetches supported versions
        itself) read it here rather than recomputing it.
        """
        return resolve_flag(self._offline, self._config.offline)

    @property
    def include_prerelease(self) -> bool:
        """Whether pre-release cycles are included during auto-detection.

        Resolved the same way as ``offline``: the request if it was given,
        the configuration otherwise.
        """
        return resolve_flag(self._include_prerelease, self._config.include_prerelease)

    @property
    def strict_versions(self) -> bool:
        """Whether a matrix guessed from the bundled list stops the run."""
        return resolve_flag(self._strict_versions, self._config.strict_versions)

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
    def _named_versions(self) -> list[str] | None:
        """The versions the caller or ``python-versions`` named, if any.

        The one place that rule lives. The request wins over the
        configuration, and an empty list names nothing.
        """
        return self._explicit_versions or self._config.python_versions or None

    @property
    def auto_detects_versions(self) -> bool:
        """Whether the versions come from the supported-version list.

        False when they were named -- passed in, or pinned with
        ``python-versions`` -- in which case the list is read only to tell
        which of them are pre-releases, for ``allow-failure``. A workspace
        asks this to decide which packages to hand the list to, and
        ``version_source`` to decide whether there is a source to report.
        """
        return self._named_versions is None

    @property
    def version_source(self) -> VersionSource | None:
        """Where this run's supported-version list came from.

        None until ``versions`` has been resolved, and for a run given
        explicit versions -- there is no chain to report on when the user
        named the versions, even if a caller handed this runner a fetched
        list anyway.
        """
        if not self.auto_detects_versions:
            return None
        return self._version_source

    @property
    def version_warning(self) -> str | None:
        """What to tell the user about a supported-version list this runner asked for.

        The bundled list, or a stale cache after the API failed
        (:attr:`VersionResolution.warning`), said for what the list was used
        for: the matrix, or with named versions which of them are
        pre-releases. Only a list it asked for: one handed to it
        (:meth:`use_supported_versions`) is the caller's to report. None when
        there is nothing to say.
        """
        return self._version_warning

    @property
    def versions(self) -> list[str]:
        """Get the resolved Python versions to test.

        Raises:
            VersionResolutionError: If version resolution fails
        """
        if self._resolved_versions is None:
            if self.auto_detects_versions and self._supported_versions is None:
                # Fetched here rather than inside resolve_test_versions() so
                # that the step of the fallback chain that answered is known
                # to the run, and can reach the --format json payload.
                resolution: VersionResolution = self._resolutions.get(self.offline)
                self._supported_versions = resolution.versions
                self._version_source = resolution.source
                self._version_warning = resolution.warning
            if self.strict_versions and self.version_source is VersionSource.FALLBACK:
                # Ephemeral CI runners have no cache, so a blocked or failed
                # endoflife.date call lands here, and the run would otherwise
                # pass on a guessed matrix with only a warning in the log.
                raise VersionDataUnavailableError(
                    "No version data from endoflife.date or the cache, and strict-versions "
                    "is set, so the bundled fallback list was not used. Check network "
                    f"access to endoflife.date, set {PYTHON_VERSIONS_ENV}, or pin "
                    "python-versions."
                )

            def resolve(workspace: str | None) -> list[str]:
                return resolve_test_versions(
                    pyproject_path=self.pyproject_path,
                    explicit_versions=self._named_versions,
                    include_prerelease=self.include_prerelease,
                    variants=self._config.include_variants,
                    offline=self.offline,
                    supported=self._supported_versions,
                    workspace_requires_python=workspace,
                )

            if self.auto_detects_versions:
                # uv holds a workspace member's interpreter to every member's
                # requires-python, so a cycle a sibling's floor rules out is
                # one whose setup uv refuses: not planned, and reported.
                self._workspace_requires_python = project_requires_python(
                    self.project_path, uv_workspaces=self._uv_workspaces
                )
                resolved = resolve(self._workspace_requires_python)
                self._workspace_excluded = [v for v in resolve(None) if v not in resolved]
                self._untested = untested_admitted(
                    parse_requires_python(self.pyproject_path), self._supported_versions or []
                )
                if self.untested_admitted and self.untested_floor == "error":
                    raise VersionResolutionError(self._untested_message())
            else:
                resolved = resolve(None)
            self._resolved_versions = resolved
        return self._resolved_versions

    @property
    def untested_floor(self) -> str:
        """What an untested ``requires-python`` floor does: warn, ignore or error.

        The project's ``untested-floor``, else ``TESTUDOS_UNTESTED_FLOOR`` --
        an organisation's default, which a project can still override -- else
        ``warn``.

        Raises:
            VersionResolutionError: If the environment variable names no policy
        """
        policy = self._config.untested_floor or os.environ.get(UNTESTED_FLOOR_ENV, "").strip()
        if policy and policy not in UNTESTED_FLOOR_POLICIES:
            raise VersionResolutionError(
                f"Invalid {UNTESTED_FLOOR_ENV}: '{policy}'. Valid values are: "
                f"{', '.join(UNTESTED_FLOOR_POLICIES)}"
            )
        return policy or "warn"

    @property
    def untested_admitted(self) -> list[str]:
        """The cycles ``requires-python`` admits that auto-detection will not test.

        Past end of life and older than every supported cycle, or ruled out
        by another member of its uv workspace, and so never run, while the
        package tells installers it works there. Empty for named
        versions, which were chosen deliberately, and before ``versions`` is
        resolved.
        """
        return [*self._untested, *self._workspace_excluded]

    @property
    def untested_floor_warning(self) -> str | None:
        """The warning to show for an untested floor, when the policy is ``warn``."""
        if not self.untested_admitted or self.untested_floor != "warn":
            return None
        return self._untested_message()

    def _untested_message(self) -> str:
        specifier = parse_requires_python(self.pyproject_path)
        messages = []
        if self._untested:
            messages.append(
                f"requires-python '{specifier}' admits {describe_cycles(self._untested)}, past "
                "end of life, which auto-detection does not test. Raise the floor, or name them "
                "in python-versions to test them"
            )
        if self._workspace_excluded:
            messages.append(
                f"requires-python '{specifier}' admits "
                f"{describe_cycles(self._workspace_excluded)}, which its uv workspace's "
                f"requires-python ('{self._workspace_requires_python}') does not: uv holds "
                "every member to all of them, so they are not tested. Raise this floor to the "
                "workspace's, or lower the member's that sets it"
            )
        return f'{". ".join(messages)}; untested-floor = "ignore" silences this'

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
            package=self.package_name,
            prerelease_cycles=self._prerelease_cycles(options),
            uv_workspaces=self._uv_workspaces,
            whole_matrix=not self._explicit_versions,
        )

    def _prerelease_cycles(self, options: RunOptions) -> frozenset[str]:
        """The cycles with no stable release, for ``allow-failure prerelease``.

        Auto-detection already has the supported list. Named versions do not
        need it to resolve -- ``--python 3.16`` is what a fanned-out CI job
        runs -- but whether 3.16 is unreleased is in it, so it is fetched
        (cache first) when ``prerelease`` is asked for. Without it, a
        named cycle counts as released.
        """
        supported = self._supported_versions
        wanted = [*self._config.allow_failure, *(options.allow_failure or [])]
        if supported is None and "prerelease" in wanted:
            try:
                resolution = self._resolutions.get(self.offline)
            except VersionResolutionError:
                return frozenset()
            supported = resolution.versions
            self._version_warning = _classifying_warning(resolution, self.offline)
        return frozenset(v.cycle for v in supported or [] if v.prerelease)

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
        # Only a sequential run can honour it: concurrent versions would
        # interleave on the terminal, so the parallel path always captures.
        return run_tests_sequential(plan, on_status_change, capture_output=options.capture_output)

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


__all__ = [
    "TestRunner",
]
