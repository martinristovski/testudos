"""Tests for multi_runner module."""

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from testudos.config import TestudosConfig
from testudos.executor import Ending, TestResult, TestStatus
from testudos.multi_runner import MultiPackageRunner, _describe
from testudos.plan import RunOptions
from testudos.versions import SupportedVersion, VersionResolution, VersionSource
from testudos.workspace import PackageResult, WorkspaceConfig


@pytest.fixture
def sample_packages(tmp_path: Path) -> list[Path]:
    """Create sample package directories with pyproject.toml files."""
    packages = []
    for name in ["pkg1", "pkg2", "pkg3"]:
        pkg_dir = tmp_path / name
        pkg_dir.mkdir()
        pyproject = pkg_dir / "pyproject.toml"
        pyproject.write_text(f"""
[project]
name = "{name}"
version = "1.0.0"
requires-python = ">=3.11"
""")
        packages.append(pkg_dir)
    return packages


@pytest.fixture
def workspace_config(sample_packages: list[Path]) -> WorkspaceConfig:
    """Create a workspace config from sample packages."""
    return WorkspaceConfig.from_paths(sample_packages[:2])  # Use 2 packages


class TestMultiPackageRunner:
    """Tests for MultiPackageRunner class."""

    def test_init(self, workspace_config: WorkspaceConfig) -> None:
        """Test MultiPackageRunner initialization."""
        runner = MultiPackageRunner(config=workspace_config)
        assert runner.config == workspace_config
        assert runner._initialized is False

    def test_packages_property(self, workspace_config: WorkspaceConfig) -> None:
        """Test packages property returns config packages."""
        runner = MultiPackageRunner(config=workspace_config)
        assert runner.packages == workspace_config.packages

    def test_get_all_versions(self, workspace_config: WorkspaceConfig) -> None:
        """Test get_all_versions returns versions for all packages."""
        runner = MultiPackageRunner(config=workspace_config)

        with patch("testudos.runner.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11", "3.12"]
            versions = runner.get_all_versions()

        assert len(versions) == 2
        for pkg_versions in versions.values():
            assert pkg_versions == ["3.11", "3.12"]

    def test_get_package_versions(self, workspace_config: WorkspaceConfig) -> None:
        """Test get_package_versions for a specific package."""
        runner = MultiPackageRunner(config=workspace_config)
        pkg_name = workspace_config.packages[0].display_name

        with patch("testudos.runner.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11", "3.12"]
            versions = runner.get_package_versions(pkg_name)

        assert versions == ["3.11", "3.12"]

    def test_get_package_versions_unknown_package(self, workspace_config: WorkspaceConfig) -> None:
        """Test get_package_versions raises for unknown package."""
        runner = MultiPackageRunner(config=workspace_config)

        with patch("testudos.runner.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11"]
            # Initialize first
            runner._ensure_initialized()

        with pytest.raises(KeyError):
            runner.get_package_versions("nonexistent-package")

    def test_ensure_initialized_fetches_supported_versions_once(
        self, sample_packages: list[Path]
    ) -> None:
        """get_supported_versions() must be fetched once for the workspace.

        It depends only on the offline flag, not on any package's
        requires-python, so a workspace of several packages should fetch it
        once and share the result with every runner instead of resolving it
        once per package (blocking I/O repeated serially before any test
        can start).
        """
        config = WorkspaceConfig.from_paths(sample_packages)  # 3 packages
        runner = MultiPackageRunner(config=config)

        supported = [SupportedVersion(cycle="3.11"), SupportedVersion(cycle="3.12")]
        with patch(
            "testudos.versions.get_supported_versions_with_source",
            return_value=VersionResolution(supported, VersionSource.API),
        ) as mock_get_supported:
            runner._ensure_initialized()

        mock_get_supported.assert_called_once_with(offline=False)
        assert len(runner._contexts) == 3
        for ctx in runner._contexts.values():
            assert ctx.runner._supported_versions == supported
            assert ctx.runner.version_source is VersionSource.API
        assert runner.version_source is VersionSource.API

    def test_the_warnings_are_there_when_asked_first(self, sample_packages: list[Path]) -> None:
        """Asking for them resolves the workspace, as asking for its versions does."""
        runner = MultiPackageRunner(config=WorkspaceConfig.from_paths(sample_packages))
        fallback = VersionResolution(
            [SupportedVersion(cycle="3.12")], VersionSource.FALLBACK, "a guess"
        )

        with patch("testudos.versions.get_supported_versions_with_source", return_value=fallback):
            assert runner.version_warnings == ["a guess"]

    def test_the_source_is_there_when_asked_first(self, sample_packages: list[Path]) -> None:
        """It read None on a fresh runner and the real source after any other getter (#467)."""
        runner = MultiPackageRunner(config=WorkspaceConfig.from_paths(sample_packages))
        fallback = VersionResolution([SupportedVersion(cycle="3.12")], VersionSource.FALLBACK)

        with patch("testudos.versions.get_supported_versions_with_source", return_value=fallback):
            assert runner.version_source is VersionSource.FALLBACK

    def test_named_versions_have_no_source_whenever_asked(
        self, sample_packages: list[Path]
    ) -> None:
        runner = MultiPackageRunner(
            config=WorkspaceConfig.from_paths(sample_packages), explicit_versions=["3.12"]
        )

        with patch("testudos.versions.get_supported_versions_with_source") as fetch:
            assert runner.version_source is None
        fetch.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_all_async_parallel(self, workspace_config: WorkspaceConfig) -> None:
        """Test run_all_async runs packages in parallel."""
        runner = MultiPackageRunner(config=workspace_config)
        options = RunOptions(parallel=True)

        # Mock the TestRunner.run_async
        with patch("testudos.runner.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11"]

            with patch.object(runner, "_run_package", new_callable=AsyncMock) as mock_run:
                mock_run.return_value = MagicMock(success=True, results={})

                await runner.run_all_async(options)

        assert mock_run.call_count == 2  # Two packages

    @pytest.mark.asyncio
    async def test_run_all_async_with_callback(self, workspace_config: WorkspaceConfig) -> None:
        """Test run_all_async calls status callback."""
        runner = MultiPackageRunner(config=workspace_config)
        options = RunOptions(parallel=True)

        callbacks_received: list[tuple] = []

        def callback(
            pkg_name: str,
            version: str,
            status: TestStatus,
            result: TestResult | None,
        ) -> None:
            callbacks_received.append((pkg_name, version, status))

        with patch("testudos.runner.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11"]

            # Mock run_async to actually call the callback
            async def mock_run_async(options, on_status_change, limiter=None):
                if on_status_change:
                    on_status_change("3.11", TestStatus.RUNNING, None)
                    on_status_change(
                        "3.11",
                        TestStatus.PASSED,
                        TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                    )
                return {"3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)}

            with patch("testudos.runner.TestRunner.run_async", side_effect=mock_run_async):
                await runner.run_all_async(options, on_status_change=callback)

        # Should have received callbacks for both packages
        assert len(callbacks_received) >= 2

    def test_run_all_sync(self, workspace_config: WorkspaceConfig) -> None:
        """Test run_all synchronous wrapper."""
        runner = MultiPackageRunner(config=workspace_config)
        options = RunOptions(parallel=True)

        with patch("testudos.runner.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11"]

            with patch.object(runner, "_run_package", new_callable=AsyncMock) as mock_run:
                mock_run.return_value = MagicMock(success=True, results={})

                result = runner.run_all(options)

        assert result is not None

    def test_explicit_versions_passed_to_runners(self, workspace_config: WorkspaceConfig) -> None:
        """Test that explicit_versions is passed to TestRunners."""
        explicit = ["3.11", "3.12"]
        runner = MultiPackageRunner(config=workspace_config, explicit_versions=explicit)

        with patch("testudos.runner.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = explicit
            runner._ensure_initialized()

        # Verify runners were created with explicit versions
        for ctx in runner._contexts.values():
            assert ctx.runner._explicit_versions == explicit


class TestOnePackageDoesNotAbortTheWorkspace:
    """A package that cannot be planned is that package's failure.

    The parallel gather used to run without ``return_exceptions``, so the
    first package to fail resolution cancelled its siblings and discarded
    every result already collected -- one package's configuration mistake
    took out the whole monorepo's CI signal.
    """

    @pytest.fixture
    def mixed_workspace(self, tmp_path: Path) -> WorkspaceConfig:
        """A good package, one with no testable version, one unloadable."""
        good = tmp_path / "good"
        good.mkdir()
        (good / "pyproject.toml").write_text(
            '[project]\nname = "goodpkg"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
        )
        bad = tmp_path / "bad"
        bad.mkdir()
        (bad / "pyproject.toml").write_text(
            '[project]\nname = "badpkg"\nversion = "0.1.0"\nrequires-python = ">=99.0"\n'
        )
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "pyproject.toml").write_text(
            '[project]\nname = "brokenpkg"\nversion = "0.1.0"\n'
            '\n[tool.testudos]\nmax-concurrency = "many"\n'
        )
        return WorkspaceConfig.from_paths([good, bad, broken])

    def _passing_run(self) -> AsyncMock:
        return AsyncMock(
            return_value={
                "3.11": TestResult(
                    version="3.11", ending=Ending.PASSED, return_code=0, duration=1.0
                )
            }
        )

    @pytest.mark.asyncio
    async def test_good_package_still_runs_and_reports(
        self, mixed_workspace: WorkspaceConfig
    ) -> None:
        runner = MultiPackageRunner(config=mixed_workspace)

        with patch("testudos.runner.TestRunner.run_async", self._passing_run()):
            result = await runner.run_all_async(RunOptions())

        assert set(result.package_results) == {"goodpkg", "badpkg", "brokenpkg"}
        assert result.package_results["goodpkg"].success is True
        assert result.package_results["goodpkg"].results["3.11"].success is True

    @pytest.mark.asyncio
    async def test_unplannable_packages_are_recorded_not_raised(
        self, mixed_workspace: WorkspaceConfig
    ) -> None:
        runner = MultiPackageRunner(config=mixed_workspace)

        with patch("testudos.runner.TestRunner.run_async", self._passing_run()):
            result = await runner.run_all_async(RunOptions())

        bad = result.package_results["badpkg"]
        assert bad.errored is True
        assert bad.success is False
        assert "requires-python" in bad.error

        broken = result.package_results["brokenpkg"]
        assert broken.errored is True
        assert "max-concurrency" in broken.error

    @pytest.mark.asyncio
    async def test_workspace_summary_counts_unplanned_packages(
        self, mixed_workspace: WorkspaceConfig
    ) -> None:
        runner = MultiPackageRunner(config=mixed_workspace)

        with patch("testudos.runner.TestRunner.run_async", self._passing_run()):
            result = await runner.run_all_async(RunOptions())

        summary = result.get_summary()
        assert summary["total_packages"] == 3
        assert summary["passed_packages"] == 1
        assert summary["failed_packages"] == 2
        assert summary["errored_packages"] == 2
        assert result.all_passed is False

    @pytest.mark.asyncio
    async def test_a_failure_escaping_the_run_is_confined_to_its_package(
        self, workspace_config: WorkspaceConfig
    ) -> None:
        """The gather's return_exceptions backstop, exercised directly."""
        runner = MultiPackageRunner(config=workspace_config)
        names = [pkg.display_name for pkg in workspace_config.packages]

        async def explode_for_one(name, ctx, *args, **kwargs):
            if name == names[0]:
                raise RuntimeError("kaboom")
            return PackageResult(package=ctx.package, results={})

        with (
            patch("testudos.runner.resolve_test_versions", return_value=["3.11"]),
            patch.object(runner, "_run_package", side_effect=explode_for_one),
        ):
            result = await runner.run_all_async(RunOptions())

        assert set(result.package_results) == set(names)
        assert result.package_results[names[0]].error == "kaboom"
        assert result.package_results[names[1]].errored is False

    def test_planning_error_is_reported_before_any_run(
        self, mixed_workspace: WorkspaceConfig
    ) -> None:
        """Dry-run and display paths need the error without running anything."""
        runner = MultiPackageRunner(config=mixed_workspace)

        assert runner.get_package_error("goodpkg") is None
        assert "requires-python" in runner.get_package_error("badpkg")
        assert "max-concurrency" in runner.get_package_error("brokenpkg")

    def test_unplannable_package_has_no_versions(self, mixed_workspace: WorkspaceConfig) -> None:
        """Callers that only want versions get an empty list, not an exception."""
        runner = MultiPackageRunner(config=mixed_workspace)

        assert runner.get_all_versions() == {
            "goodpkg": ["3.11", "3.12", "3.13", "3.14"],
            "badpkg": [],
            "brokenpkg": [],
        }

    def test_unloadable_config_falls_back_to_defaults(
        self, mixed_workspace: WorkspaceConfig
    ) -> None:
        """Coverage settings are resolved per package before the run starts."""
        runner = MultiPackageRunner(config=mixed_workspace)

        assert runner.get_package_config("brokenpkg") == TestudosConfig()


class TestWorkspaceConcurrencyCeiling:
    """A workspace bounds uv processes, not packages times versions.

    Regression: the package-level and version-level semaphores each defaulted
    to "all of them" and nothing bounded their product, so `--discover
    --parallel` on a twenty-package monorepo across four Python versions
    asked for eighty simultaneous environment builds — enough to cause
    timeouts and OOM kills that look like flaky tests.
    """

    @staticmethod
    async def _peak_for(config: WorkspaceConfig, options: RunOptions, versions: list[str]) -> int:
        """Run a workspace against fake subprocesses, returning peak concurrency."""
        in_flight = 0
        peak = 0

        async def fake_run(_plan: object, version: str, **_kwargs: object) -> TestResult:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        runner = MultiPackageRunner(config=config, explicit_versions=versions)
        with patch("testudos.executor.run_single_test_async", fake_run):
            await runner.run_all_async(options)
        return peak

    async def test_ceiling_holds_across_both_levels(self, sample_packages: list[Path]) -> None:
        """Three packages of three versions, ceiling two: never more than two."""
        config = WorkspaceConfig.from_paths(sample_packages)
        options = RunOptions(parallel=True, max_concurrency=2)

        peak = await self._peak_for(config, options, ["3.11", "3.12", "3.13"])

        assert peak == 2

    async def test_ceiling_holds_with_sequential_versions(
        self, sample_packages: list[Path]
    ) -> None:
        """Parallel packages with sequential versions is still one per package."""
        config = WorkspaceConfig.from_paths(sample_packages)
        options = RunOptions(parallel=False, max_concurrency=2)

        peak = await self._peak_for(config, options, ["3.11", "3.12"])

        assert peak == 2

    async def test_without_a_ceiling_the_product_is_unbounded(
        self, sample_packages: list[Path]
    ) -> None:
        """The default is a real number, not "everything".

        Nine version-jobs are available across three packages; with the
        default pinned to two, at most two ever run.
        """
        config = WorkspaceConfig.from_paths(sample_packages)
        options = RunOptions(parallel=True)

        with patch("testudos.cpus._usable_cpus", return_value=2):
            peak = await self._peak_for(config, options, ["3.11", "3.12", "3.13"])

        assert peak == 2

    async def test_every_version_of_every_package_still_runs(
        self, sample_packages: list[Path]
    ) -> None:
        """Bounding concurrency must not drop work."""
        config = WorkspaceConfig.from_paths(sample_packages)
        options = RunOptions(parallel=True, max_concurrency=1)

        async def fake_run(_plan: object, version: str, **_kwargs: object) -> TestResult:
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        runner = MultiPackageRunner(config=config, explicit_versions=["3.11", "3.12"])
        with patch("testudos.executor.run_single_test_async", fake_run):
            result = await runner.run_all_async(options)

        assert len(result.package_results) == 3
        for pkg_result in result.package_results.values():
            assert sorted(pkg_result.results) == ["3.11", "3.12"]

    def test_package_config_cannot_move_the_workspace_ceiling(
        self, sample_packages: list[Path]
    ) -> None:
        """A ceiling protects one machine, so no single package sets it.

        `max-concurrency` in a package's own pyproject.toml says what that
        package gets when tested on its own; in a workspace the packages are
        sharing the machine, so only the CLI option moves the limit.
        """
        (sample_packages[0] / "pyproject.toml").write_text("""
[project]
name = "pkg1"
version = "1.0.0"
requires-python = ">=3.11"

[tool.testudos]
max-concurrency = 64
""")
        config = WorkspaceConfig.from_paths(sample_packages)
        runner = MultiPackageRunner(config=config)

        with patch("testudos.cpus._usable_cpus", return_value=3):
            assert runner.max_concurrency(RunOptions()) == 3
        assert runner.max_concurrency(RunOptions(max_concurrency=5)) == 5


class TestPackageLevelConcurrency:
    """Packages must actually run concurrently, whatever the version-level mode.

    Regression: TestRunner.run_async() used to fall through to the blocking
    run_tests_sequential(), which stalled the event loop and silently
    serialised every package.
    """

    @staticmethod
    async def _elapsed_for(
        workspace_config: WorkspaceConfig,
        *,
        versions_parallel: bool,
    ) -> float:
        delay = 0.3

        async def fake_async(version: str, *args: object, **kwargs: object) -> TestResult:
            await asyncio.sleep(delay)
            return TestResult(version=version, ending=Ending.PASSED, return_code=0, duration=delay)

        runner = MultiPackageRunner(config=workspace_config, explicit_versions=["3.11"])
        options = RunOptions(parallel=versions_parallel)

        with patch("testudos.executor.run_single_test_async", fake_async):
            start = time.monotonic()
            await runner.run_all_async(options)
            return time.monotonic() - start

    async def test_packages_run_concurrently_with_parallel_versions(
        self, workspace_config: WorkspaceConfig
    ) -> None:
        elapsed = await self._elapsed_for(workspace_config, versions_parallel=True)
        # Two packages x 0.3s each: concurrent is ~0.3s, serialised would be ~0.6s.
        assert elapsed < 0.5

    async def test_packages_run_concurrently_with_sequential_versions(
        self, workspace_config: WorkspaceConfig
    ) -> None:
        elapsed = await self._elapsed_for(workspace_config, versions_parallel=False)
        assert elapsed < 0.5


class TestAWorkspaceAlwaysCaptures:
    """Its packages run at once on one terminal: streamed, they would interleave (#436)."""

    async def test_even_when_the_options_ask_to_stream(
        self, workspace_config: WorkspaceConfig
    ) -> None:
        seen: list[bool] = []

        async def record(
            plan: object, version: str, *, slots: int, capture_output: bool, **_kwargs: object
        ) -> TestResult:
            seen.append(capture_output)
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        runner = MultiPackageRunner(config=workspace_config, explicit_versions=["3.11"])
        with patch("testudos.executor.run_single_test_async", record):
            await runner.run_all_async(RunOptions(parallel=False, capture_output=False))

        assert seen == [True, True]


class TestAnErrorAlwaysHasAReason:
    """A package rendered NOT PLANNED has to say why.

    Regression: the gather backstop stored `str(outcome)`, which is `""` for
    an exception raised with no message. The package was counted as errored
    and rendered NOT PLANNED, and then `if pkg_result.error:` was falsy
    everywhere it is read -- so no reason appeared in the table, the summary
    or the JSON.
    """

    def test_an_exception_with_no_message_names_its_type(self) -> None:
        assert _describe(RuntimeError()) == "RuntimeError"

    def test_a_message_is_preferred(self) -> None:
        assert _describe(RuntimeError("the reason")) == "the reason"

    async def test_the_gather_backstop_records_a_reason(
        self, workspace_config: WorkspaceConfig
    ) -> None:
        runner = MultiPackageRunner(config=workspace_config, explicit_versions=["3.11"])

        async def blow_up(*_args, **_kwargs):
            raise RuntimeError

        with patch.object(MultiPackageRunner, "_run_package", blow_up):
            result = await runner.run_all_async(RunOptions())

        assert result.package_results
        for pkg_result in result.package_results.values():
            assert pkg_result.errored
            assert pkg_result.error == "RuntimeError"


class TestOfflineIsMergedLikeTheRunnerMergesIt:
    """Regression: the workspace merged offline with `or`.

    A package configuring `offline = true` therefore could not be turned
    online: --no-offline (or TESTUDOS_OFFLINE=0) fetched the supported list
    offline anyway, while the package's runner reported itself online.
    """

    @staticmethod
    def _offline_package(tmp_path: Path) -> WorkspaceConfig:
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "pyproject.toml").write_text(
            '[project]\nname = "pkg"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
            "\n[tool.testudos]\noffline = true\n"
        )
        return WorkspaceConfig.from_paths([pkg])

    def _initialize(self, runner: MultiPackageRunner) -> MagicMock:
        resolution = VersionResolution([SupportedVersion("3.12")], VersionSource.API)
        with patch(
            "testudos.versions.get_supported_versions_with_source",
            return_value=resolution,
        ) as mock_get_supported:
            runner._ensure_initialized()
        return mock_get_supported

    def test_no_offline_overrides_a_configured_offline(self, tmp_path: Path) -> None:
        runner = MultiPackageRunner(config=self._offline_package(tmp_path), offline=False)

        mock_get_supported = self._initialize(runner)

        mock_get_supported.assert_called_once_with(offline=False)
        assert runner.offline is False
        ctx = next(iter(runner._contexts.values()))
        assert ctx.runner is not None
        assert ctx.runner._supported_versions == [SupportedVersion("3.12")]

    def test_a_configured_offline_applies_when_nothing_was_asked(self, tmp_path: Path) -> None:
        runner = MultiPackageRunner(config=self._offline_package(tmp_path))

        mock_get_supported = self._initialize(runner)

        mock_get_supported.assert_called_once_with(offline=True)
        assert runner.offline is True


class TestAMessagelessFailureIsStillDescribed:
    """`raise RuntimeError` has an empty str(); the type name stands in."""

    @pytest.mark.asyncio
    async def test_a_run_that_raises_without_a_message(self, workspace_config) -> None:
        runner = MultiPackageRunner(config=workspace_config, explicit_versions=["3.11"])

        with patch("testudos.runner.TestRunner.run_async", side_effect=RuntimeError()):
            result = await runner.run_all_async(RunOptions())

        for pkg_result in result.package_results.values():
            assert pkg_result.error == "RuntimeError"


class TestWorkspaceVersionPolicy:
    """The organisation's list and strict mode reach every package (#213, #214)."""

    def test_the_environment_list_is_the_workspace_source(self, workspace_config, monkeypatch):
        monkeypatch.setenv("TESTUDOS_PYTHON_VERSIONS", "3.12")

        runner = MultiPackageRunner(config=workspace_config)

        for pkg in workspace_config.packages:
            assert runner.get_package_versions(pkg.display_name) == ["3.12"]
        assert runner.version_source is VersionSource.ENV

    def test_a_bad_environment_list_is_each_package_error(self, workspace_config, monkeypatch):
        monkeypatch.setenv("TESTUDOS_PYTHON_VERSIONS", "three")

        runner = MultiPackageRunner(config=workspace_config)

        for pkg in workspace_config.packages:
            assert runner.get_package_versions(pkg.display_name) == []
            assert "TESTUDOS_PYTHON_VERSIONS" in (runner.get_package_error(pkg.display_name) or "")

    def test_strict_fallback_is_each_package_error(self, workspace_config):
        fallback = VersionResolution([SupportedVersion("3.12")], VersionSource.FALLBACK)

        with patch("testudos.versions.get_supported_versions_with_source", return_value=fallback):
            runner = MultiPackageRunner(config=workspace_config, strict_versions=True)
            for pkg in workspace_config.packages:
                assert runner.get_package_versions(pkg.display_name) == []
                assert "strict-versions" in (runner.get_package_error(pkg.display_name) or "")


class TestTheSupportedListIsFetchedOncePerWorkspace:
    """Named versions ask for it too, to classify pre-releases (#451).

    The bundled list is never cached, so each fetch with the API unreachable
    pays the whole retry budget.
    """

    NAMED = '[tool.testudos]\npython-versions = ["3.15"]\nallow-failure = ["prerelease"]\n'

    def test_every_package_shares_one_fetch(self, tmp_path: Path) -> None:
        paths = []
        for name, extra in (("named1", self.NAMED), ("named2", self.NAMED), ("detected", "")):
            (tmp_path / name).mkdir()
            (tmp_path / name / "pyproject.toml").write_text(
                f'[project]\nname = "{name}"\nrequires-python = ">=3.11"\n{extra}'
            )
            paths.append(tmp_path / name)
        config = WorkspaceConfig.from_paths(paths)
        fallback = VersionResolution(
            [SupportedVersion(cycle="3.15")], VersionSource.FALLBACK, "a guess"
        )

        with patch(
            "testudos.versions.get_supported_versions_with_source", return_value=fallback
        ) as fetch:
            runner = MultiPackageRunner(config=config)
            for pkg in config.packages:
                package_runner = runner.get_package_runner(pkg.display_name)
                assert package_runner is not None
                package_runner.plan(RunOptions())

        assert fetch.call_count == 1


class TestPlanningAWorkspaceReadsEachFileABoundedNumberOfTimes:
    """Every member inherits the root's settings and joins every member's
    requires-python, so reading the workspace for each member would parse
    N * N files to plan N packages, or stat them."""

    @staticmethod
    def _most_reads_of_one_file(root: Path, count: int) -> tuple[int, int]:
        """The most times planning every package parses one file, and the
        most times the plans read one member's through read_toml(): each plan
        reads the root's, looking for the workspace."""
        import tomllib
        from collections import Counter

        from testudos.config import read_toml

        root.mkdir()
        root.joinpath("pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["packages/*"]\n[tool.testudos]\ntest-args = ["-v"]\n'
        )
        members = []
        for i in range(count):
            member = root / "packages" / f"p{i}"
            member.mkdir(parents=True)
            member.joinpath("pyproject.toml").write_text(
                f'[project]\nname = "p{i}"\nrequires-python = ">=3.11"\n'
            )
            members.append(member)

        with (
            patch("tomllib.load", wraps=tomllib.load) as load,
            patch("testudos.plan.read_toml", wraps=read_toml) as read,
        ):
            runner = MultiPackageRunner(
                config=WorkspaceConfig.from_paths(members), explicit_versions=["3.12"]
            )
            for _ in range(2):  # the CLI's planning pass, then the run's
                for pkg in runner.packages:
                    package_runner = runner.get_package_runner(pkg.display_name)
                    assert package_runner is not None
                    package_runner.plan(RunOptions())

        parses = Counter(c.args[0].name for c in load.call_args_list)
        reads = Counter(c.args[0] for c in read.call_args_list)
        return max(parses.values()), max(reads[m.resolve() / "pyproject.toml"] for m in members)

    def test_it_does_not_grow_with_the_workspace(self, tmp_path: Path) -> None:
        small = self._most_reads_of_one_file(tmp_path / "small", 3)
        large = self._most_reads_of_one_file(tmp_path / "large", 12)

        assert large == small


class TestARunnerThatCannotBeBuiltIsThatPackagesError:
    """Construction failures are recorded like config failures (#216).

    A single-package run goes through MultiPackageRunner too, and it reports
    the recorded error -- and, under --debug, the exception behind it.
    """

    def test_recorded_with_its_cause(self, workspace_config):
        boom = RuntimeError("boom")
        with patch("testudos.multi_runner.TestRunner", side_effect=boom):
            runner = MultiPackageRunner(config=workspace_config)
            name = workspace_config.packages[0].display_name

            assert runner.get_package_runner(name) is None
            assert runner.get_package_error(name) == "boom"
            assert runner.get_package_cause(name) is boom
