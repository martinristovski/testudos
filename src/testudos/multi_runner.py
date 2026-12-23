"""Multi-package test runner for testudos.

This module provides the MultiPackageRunner class that orchestrates
test execution across multiple packages, supporting parallel execution
at both the package and Python version levels.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from testudos.config import TestudosConfig
from testudos.cpus import resolve_max_concurrency
from testudos.executor import TestResult, TestStatus, make_limiter
from testudos.plan import (
    RunOptions,
    UvWorkspaces,
    artifact_ids,
    filesystem_safe,
    resolve_flag,
    resolve_timeout,
)
from testudos.runner import TestRunner
from testudos.versions import (
    VersionResolutionError,
    VersionResolutions,
    VersionSource,
)
from testudos.workspace import (
    PackageResult,
    PackageSpec,
    WorkspaceConfig,
    WorkspaceResult,
)

# Type alias for the multi-package status callback
# Signature: (package_name, version, status, result)
PackageStatusCallback = Callable[[str, str, TestStatus, TestResult | None], None]


@dataclass
class PackageRunContext:
    """Context for a single package test run.

    Holds the package specification and its TestRunner. Versions are read
    from the runner on demand — asking a package for its configuration must
    not force a version resolution (and the network call behind it).

    A package that cannot be planned — its configuration will not load, or
    its ``requires-python`` leaves no testable version — carries ``error``
    and no runner. That is one package's failure, so it is recorded rather
    than raised: raising would take the whole workspace down with it.
    """

    package: PackageSpec
    runner: TestRunner | None = None
    error: str | None = None
    # The exception behind ``error``, for --debug to show the stack of.
    cause: BaseException | None = None
    _versions: list[str] | None = field(default=None, init=False, repr=False)

    @property
    def versions(self) -> list[str]:
        """The Python versions this package will be tested against.

        Resolution failures are recorded in ``error`` and reported as an
        empty list, so a display or a dry-run can render the rest of the
        workspace instead of aborting on the first bad package.
        """
        if self._versions is None:
            if self.runner is None:
                self._versions = []
            else:
                try:
                    self._versions = self.runner.versions
                except Exception as e:  # noqa: BLE001 - recorded, not swallowed
                    self.error = _describe(e)
                    self.cause = e
                    self._versions = []
        return self._versions

    @property
    def config(self) -> TestudosConfig:
        """This package's configuration, or defaults if it would not load."""
        return self.runner.config if self.runner is not None else TestudosConfig()


# How degraded each resolution is, worst last: the workspace reports the
# least trustworthy source any of its packages resolved through.
_SOURCE_TRUST = {
    VersionSource.ENV: -1,
    VersionSource.API: 0,
    VersionSource.CACHE: 1,
    VersionSource.STALE_CACHE: 2,
    VersionSource.FALLBACK: 3,
}


def _describe(error: BaseException) -> str:
    """A reason a reader can act on, even from an exception with no message.

    ``str(outcome)`` is ``""`` for an exception raised with no arguments --
    ``raise RuntimeError`` -- and an empty error is falsy everywhere it is
    read, so the table, the summary and the JSON would show no reason. The
    type name is the least a reader needs to start looking.

    Args:
        error: The exception that escaped a package's own handling

    Returns:
        The exception's message, or its type name when it has none
    """
    return str(error) or type(error).__name__


class MultiPackageRunner:
    """Orchestrates test execution across multiple packages.

    This class manages running tests for multiple packages, optionally
    in parallel. Each package gets its own TestRunner instance, preserving
    the isolation of the single-package behavior.

    Example:
        config = WorkspaceConfig.from_paths([Path("./pkg1"), Path("./pkg2")])
        runner = MultiPackageRunner(config)
        results = await runner.run_all_async(RunOptions(parallel=True))
    """

    def __init__(
        self,
        config: WorkspaceConfig,
        explicit_versions: list[str] | None = None,
        include_prerelease: bool | None = None,
        offline: bool | None = None,
        strict_versions: bool | None = None,
    ) -> None:
        """Initialize the multi-package runner.

        Args:
            config: The packages to test
            explicit_versions: Optional list of Python versions to test for all packages
            include_prerelease: Whether to include pre-release versions during
                auto-detection for all packages
            offline: Whether to skip the endoflife.date API call and use cached/bundled
                versions only for all packages
            strict_versions: Whether a matrix from the bundled fallback list is
                each package's error, or None to take each package's setting
        """
        self.config = config
        # Keep the readable suite label unless sanitizing it would overwrite
        # another package's report. Execution and fallback use the same name.
        self._junit_packages = {
            name: name if identifier == filesystem_safe(name) else identifier
            for (name,), identifier in artifact_ids(
                [(p.display_name,) for p in config.packages]
            ).items()
        }
        self._explicit_versions = explicit_versions
        self._include_prerelease = include_prerelease
        self._offline = offline
        self._strict_versions = strict_versions
        self._contexts: dict[str, PackageRunContext] = {}
        self._initialized = False
        # What the supported-version lists fetched for the whole workspace
        # had to fall back on, if anything.
        self._resolution_warnings: list[str] = []
        # Every member of a uv workspace plans against all of its members'
        # requires-python, worked out once for all of them.
        self._uv_workspaces = UvWorkspaces()
        # The supported-version list, once per offline setting, for every
        # runner that needs it.
        self._resolutions = VersionResolutions()

    def _ensure_initialized(self) -> None:
        """Lazily create a TestRunner for each package.

        Creating a runner loads that package's configuration but does not
        resolve its versions; that happens on first access.
        """
        if self._initialized:
            return

        # A package whose configuration will not load is that package's
        # failure. Recording it here keeps the rest of the workspace
        # runnable; the error surfaces as that package's result.
        configs: dict[str, TestudosConfig] = {}
        config_errors: dict[str, Exception] = {}
        for pkg in self.config.packages:
            try:
                configs[pkg.display_name] = TestudosConfig.from_pyproject(pkg.pyproject_path)
            except Exception as e:  # noqa: BLE001 - recorded, not swallowed
                config_errors[pkg.display_name] = e

        for pkg in self.config.packages:
            if pkg.display_name in config_errors:
                self._contexts[pkg.display_name] = PackageRunContext(
                    package=pkg,
                    error=_describe(config_errors[pkg.display_name]),
                    cause=config_errors[pkg.display_name],
                )
                continue
            try:
                runner = TestRunner(
                    project_path=pkg.path,
                    config=configs[pkg.display_name],
                    explicit_versions=self._explicit_versions,
                    include_prerelease=self._include_prerelease,
                    offline=self._offline,
                    strict_versions=self._strict_versions,
                    package_name=self.junit_package(pkg.display_name),
                    uv_workspaces=self._uv_workspaces,
                    resolutions=self._resolutions,
                )
            except Exception as e:  # noqa: BLE001 - recorded, not swallowed
                self._contexts[pkg.display_name] = PackageRunContext(
                    package=pkg, error=_describe(e), cause=e
                )
                continue
            self._contexts[pkg.display_name] = PackageRunContext(
                package=pkg,
                runner=runner,
            )

        # The supported list depends only on the offline flag, and with a
        # cold cache and an unreachable API each fetch pays the full retry
        # budget, so it is resolved once per effective offline setting
        # (self._resolutions) and handed to every runner that auto-detects,
        # up front: per-package resolution is then a fast specifier match,
        # and the run knows its version source before anything starts.
        #
        # The effective setting is the runner's own, so it is merged the way
        # the runner merges it, and --no-offline can refuse a configured
        # `offline = true`.
        #
        # A runner whose versions were named needs the list only to classify
        # pre-releases for `allow-failure`, and asks the same resolutions for
        # it if it plans with that (TestRunner._prerelease_cycles). Fetched
        # here, it would warn about a matrix nothing may use.
        for ctx in self._contexts.values():
            if ctx.runner is None or not ctx.runner.auto_detects_versions:
                continue
            try:
                resolution = self._resolutions.get(ctx.runner.offline)
            except VersionResolutionError:
                # A malformed TESTUDOS_PYTHON_VERSIONS. Left unset, each
                # runner meets the same error resolving its own versions and
                # records it as that package's failure, as it would any
                # other resolution error; no network is involved.
                continue
            if (
                resolution.warning is not None
                and resolution.warning not in self._resolution_warnings
            ):
                self._resolution_warnings.append(resolution.warning)
            ctx.runner.use_supported_versions(resolution.versions, resolution.source)

        self._initialized = True

    @property
    def packages(self) -> list[PackageSpec]:
        """Get the list of packages to test."""
        return self.config.packages

    @property
    def version_source(self) -> VersionSource | None:
        """Where this workspace's supported-version list came from.

        Workspace-wide rather than per package: the list is fetched once for
        the whole run. With packages on different ``offline`` settings there
        can be more than one, and the most degraded is reported -- the run
        is only as trustworthy as its worst resolution. None for a run given
        explicit versions. Asking resolves the list, as the packages' versions
        would, if nothing has yet.
        """
        self._ensure_initialized()
        sources = [
            ctx.runner.version_source
            for ctx in self._contexts.values()
            if ctx.runner is not None and ctx.runner.version_source is not None
        ]
        if not sources:
            return None
        return max(sources, key=_SOURCE_TRUST.__getitem__)

    @property
    def version_warnings(self) -> list[str]:
        """What to tell the user about the supported-version lists, each once.

        The lists handed to the packages that auto-detect, then what a
        package with named versions has to say about classifying them as
        pre-releases, which it asks for as it plans -- so ask again after
        planning. Empty when every list was a good answer.
        """
        self._ensure_initialized()
        own = [
            ctx.runner.version_warning
            for ctx in self._contexts.values()
            if ctx.runner is not None and ctx.runner.version_warning is not None
        ]
        return list(dict.fromkeys([*self._resolution_warnings, *own]))

    def get_package_versions(self, package_name: str) -> list[str]:
        """Get the Python versions that will be tested for a package.

        Args:
            package_name: Name of the package

        Returns:
            List of version strings

        Raises:
            KeyError: If package is not found
        """
        self._ensure_initialized()
        return self._contexts[package_name].versions

    def junit_package(self, package_name: str) -> str | None:
        """The name that qualifies a package's JUnit suites and report directory.

        Its unique report label when the workspace has more than one package,
        and None for a workspace of one, whose reports stay unqualified.

        Args:
            package_name: Name of the package
        """
        return self._junit_packages[package_name] if len(self.config.packages) > 1 else None

    def get_package_config(self, package_name: str) -> TestudosConfig:
        """Get the loaded configuration for a package.

        Each package keeps its own ``[tool.testudos]`` settings; callers that
        act on a package after the run (coverage reporting, for one) need
        that package's config rather than the workspace's or the first
        package's.

        Args:
            package_name: Name of the package

        Returns:
            The package's TestudosConfig

        Raises:
            KeyError: If package is not found
        """
        self._ensure_initialized()
        return self._contexts[package_name].config

    def get_package_runner(self, package_name: str) -> TestRunner | None:
        """The package's TestRunner, or None if its configuration did not load.

        Args:
            package_name: Name of the package

        Raises:
            KeyError: If package is not found
        """
        self._ensure_initialized()
        return self._contexts[package_name].runner

    def get_package_cause(self, package_name: str) -> BaseException | None:
        """The exception behind a package's error, if one was raised.

        Args:
            package_name: Name of the package

        Raises:
            KeyError: If package is not found
        """
        self._ensure_initialized()
        ctx = self._contexts[package_name]
        _ = ctx.versions
        return ctx.cause

    def get_package_error(self, package_name: str) -> str | None:
        """Why a package cannot be planned, or None if it can.

        Resolving versions is what discovers most planning failures, so this
        reads them first; the answer is memoised on the context.

        Args:
            package_name: Name of the package

        Returns:
            The error message, or None

        Raises:
            KeyError: If package is not found
        """
        self._ensure_initialized()
        ctx = self._contexts[package_name]
        _ = ctx.versions
        return ctx.error

    def get_all_versions(self) -> dict[str, list[str]]:
        """Get all Python versions for all packages.

        Returns:
            Dictionary mapping package name to list of versions
        """
        self._ensure_initialized()
        return {name: ctx.versions for name, ctx in self._contexts.items()}

    @property
    def offline(self) -> bool:
        """Whether any package in this workspace resolves versions offline.

        Offline can come from the request or from a package's own
        ``[tool.testudos]``, and the run announces it, so the packages are
        asked rather than the CLI's flag.
        """
        self._ensure_initialized()
        return any(ctx.runner is not None and ctx.runner.offline for ctx in self._contexts.values())

    def configured_timeouts(self) -> set[float | None]:
        """The per-version timeout each package gets from its own configuration.

        Resolved the way a plan resolves it, default included, with None for
        a package that disables it. The CLI's ``--timeout`` overrides these,
        but when it was not given they are what the run will actually use.
        """
        self._ensure_initialized()
        return {resolve_timeout(RunOptions(), ctx.config) for ctx in self._contexts.values()}

    def max_concurrency(self, options: RunOptions) -> int:
        """The ceiling on uv processes in flight at once for this workspace.

        A ceiling exists to protect one machine, so it is a property of the
        run and not of any package: a package's own ``max-concurrency`` says
        what that package should get when tested on its own, and cannot raise
        or lower a limit that its neighbours are sharing. Only the CLI option
        moves it, and the default is one process per CPU.

        Args:
            options: The run options the workspace will be run with

        Returns:
            The number of uv processes that may run at once
        """
        return resolve_max_concurrency(options.max_concurrency)

    def concurrent_demand(self, options: RunOptions) -> int:
        """How many suites this workspace would run at once with no ceiling.

        Each package overlaps its versions when it runs them in parallel and
        runs one at a time otherwise; packages all
        overlap with each other. The ceiling then caps this, and the result
        sizes pytest-xdist so the suites share the CPUs rather than each
        claiming all of them.

        Args:
            options: The run options the workspace will be run with
        """
        self._ensure_initialized()
        per_package = []
        for ctx in self._contexts.values():
            if ctx.runner is None or not ctx.versions:
                continue
            count = len(ctx.versions)
            parallel = resolve_flag(options.parallel, ctx.config.parallel)
            per_package.append(count if parallel else 1)
        return sum(per_package) or 1

    async def run_all_async(
        self,
        options: RunOptions,
        on_status_change: PackageStatusCallback | None = None,
    ) -> WorkspaceResult:
        """Run tests for all packages asynchronously.

        Args:
            options: Run options
            on_status_change: Optional callback for status updates.
                Called with (package_name, version, status, result).

        Returns:
            WorkspaceResult with results for all packages
        """
        self._ensure_initialized()

        # One limiter for the whole workspace: packages and their versions
        # multiply -- twenty packages of four versions would be eighty
        # environment builds at once -- so every package runs under this one,
        # and the ceiling holds whatever the workspace looks like.
        limit = self.max_concurrency(options)
        limiter = make_limiter(limit, slots=self.concurrent_demand(options))

        return await self._run_packages(options, on_status_change, limiter)

    async def _run_packages(
        self,
        options: RunOptions,
        on_status_change: PackageStatusCallback | None,
        limiter: asyncio.Semaphore,
    ) -> WorkspaceResult:
        """Run every package at once, within the run-wide ``limiter`` that
        bounds uv processes: the limiter is the only ceiling a run needs."""
        # All at once on one terminal, streamed output would interleave, so
        # every package captures whatever the options ask.
        options = replace(options, capture_output=True)
        names = list(self._contexts)
        tasks = [
            self._run_package(name, self._contexts[name], options, on_status_change, limiter)
            for name in names
        ]

        # return_exceptions keeps one package's failure from cancelling its
        # siblings and discarding every result already collected.
        # _run_package() already records its own failures, so this is a
        # backstop: anything that still escapes becomes that package's error
        # rather than the whole workspace's.
        gathered = await asyncio.gather(*tasks, return_exceptions=True)

        package_results: dict[str, PackageResult] = {}
        for name, outcome in zip(names, gathered, strict=True):
            if isinstance(outcome, BaseException):
                package_results[name] = PackageResult(
                    package=self._contexts[name].package, error=_describe(outcome), cause=outcome
                )
            else:
                package_results[name] = outcome

        return WorkspaceResult(package_results=package_results)

    async def _run_package(
        self,
        name: str,
        ctx: PackageRunContext,
        options: RunOptions,
        on_status_change: PackageStatusCallback | None,
        limiter: asyncio.Semaphore,
    ) -> PackageResult:
        """Run tests for a single package.

        Args:
            name: Package name
            ctx: Package run context with runner and versions
            options: Run options
            on_status_change: Optional callback
            limiter: The workspace-wide ceiling on uv processes

        Returns:
            The package's results, or why it did not run
        """

        # Create a package-scoped callback that prefixes with package name
        def package_callback(
            version: str,
            status: TestStatus,
            result: TestResult | None,
        ) -> None:
            if on_status_change:
                on_status_change(name, version, status, result)

        # A package that cannot run is one package's failure. Recording it
        # here, rather than letting it propagate out of the gather, is what
        # keeps its siblings running and their results reported.
        if ctx.error is None:
            # Reading this resolves the package's versions, recording rather
            # than raising a resolution failure.
            _ = ctx.versions
        if ctx.error is not None or ctx.runner is None:
            return PackageResult(package=ctx.package, error=ctx.error, cause=ctx.cause)

        try:
            results = await ctx.runner.run_async(
                options=options,
                on_status_change=package_callback,
                limiter=limiter,
            )
        except Exception as e:  # noqa: BLE001 - recorded as this package's failure
            return PackageResult(package=ctx.package, error=_describe(e), cause=e)

        return PackageResult(package=ctx.package, results=results)

    def run_all(
        self,
        options: RunOptions,
        on_status_change: PackageStatusCallback | None = None,
    ) -> WorkspaceResult:
        """Synchronous wrapper for run_all_async.

        Args:
            options: Run options
            on_status_change: Optional callback

        Returns:
            WorkspaceResult with results for all packages
        """
        return asyncio.run(self.run_all_async(options, on_status_change))
