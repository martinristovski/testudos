"""Tests for multi_runner module."""

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from testudos.executor import TestResult, TestStatus
from testudos.multi_runner import MultiPackageRunner
from testudos.runner import RunOptions
from testudos.versions import SupportedVersion
from testudos.workspace import WorkspaceConfig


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
            "testudos.multi_runner.get_supported_versions", return_value=supported
        ) as mock_get_supported:
            runner._ensure_initialized()

        mock_get_supported.assert_called_once_with(offline=False)
        assert len(runner._contexts) == 3
        for ctx in runner._contexts.values():
            assert ctx.runner._supported_versions == supported

    @pytest.mark.asyncio
    async def test_run_all_async_parallel(self, workspace_config: WorkspaceConfig) -> None:
        """Test run_all_async runs packages in parallel."""
        runner = MultiPackageRunner(config=workspace_config)
        options = RunOptions(parallel=True)

        # Mock the TestRunner.run_async
        with patch("testudos.runner.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11"]

            with patch.object(runner, "_run_package", new_callable=AsyncMock) as mock_run:
                mock_run.return_value = (
                    "pkg",
                    MagicMock(success=True, results={}),
                )

                await runner.run_all_async(options)

        assert mock_run.call_count == 2  # Two packages

    @pytest.mark.asyncio
    async def test_run_all_async_sequential(self, workspace_config: WorkspaceConfig) -> None:
        """Test run_all_async runs packages sequentially when configured."""
        workspace_config.parallel_packages = False
        runner = MultiPackageRunner(config=workspace_config)
        options = RunOptions(parallel=False)

        with patch("testudos.runner.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11"]

            with patch.object(runner, "_run_package", new_callable=AsyncMock) as mock_run:
                mock_run.return_value = (
                    "pkg",
                    MagicMock(success=True, results={}),
                )

                await runner.run_all_async(options)

        assert mock_run.call_count == 2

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
                        TestResult(version="3.11", success=True, return_code=0),
                    )
                return {"3.11": TestResult(version="3.11", success=True, return_code=0)}

            with patch("testudos.runner.TestRunner.run_async", side_effect=mock_run_async):
                await runner.run_all_async(options, on_status_change=callback)

        # Should have received callbacks for both packages
        assert len(callbacks_received) >= 2

    @pytest.mark.asyncio
    async def test_run_all_async_respects_max_workers(self, sample_packages: list[Path]) -> None:
        """Test run_all_async respects max_package_workers."""
        # Use all 3 packages with max 1 worker
        config = WorkspaceConfig.from_paths(sample_packages, max_workers=1)
        runner = MultiPackageRunner(config=config)
        options = RunOptions(parallel=True)

        execution_order: list[str] = []
        running_count = 0
        max_concurrent = 0

        async def mock_run_package(name, ctx, opts, cb, limiter):
            nonlocal running_count, max_concurrent
            running_count += 1
            max_concurrent = max(max_concurrent, running_count)
            execution_order.append(f"start:{name}")
            await asyncio.sleep(0.01)  # Simulate some work
            execution_order.append(f"end:{name}")
            running_count -= 1
            return (name, MagicMock(success=True, results={}))

        with patch("testudos.runner.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11"]

            with patch.object(runner, "_run_package", side_effect=mock_run_package):
                await runner.run_all_async(options)

        # With max_workers=1, max concurrent should be 1
        assert max_concurrent == 1

    def test_run_all_sync(self, workspace_config: WorkspaceConfig) -> None:
        """Test run_all synchronous wrapper."""
        runner = MultiPackageRunner(config=workspace_config)
        options = RunOptions(parallel=True)

        with patch("testudos.runner.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11"]

            with patch.object(runner, "_run_package", new_callable=AsyncMock) as mock_run:
                mock_run.return_value = (
                    "pkg",
                    MagicMock(success=True, results={}),
                )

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

        async def fake_run(_plan: object, version: str) -> TestResult:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            return TestResult(version=version, success=True, return_code=0)

        runner = MultiPackageRunner(config=config, explicit_versions=versions)
        with patch("testudos.executor.run_single_test_async", fake_run):
            await runner.run_all_async(options)
        return peak

    async def test_ceiling_holds_across_both_levels(self, sample_packages: list[Path]) -> None:
        """Three packages of three versions, ceiling two: never more than two."""
        config = WorkspaceConfig.from_paths(sample_packages, parallel=True)
        options = RunOptions(parallel=True, max_concurrency=2)

        peak = await self._peak_for(config, options, ["3.11", "3.12", "3.13"])

        assert peak == 2

    async def test_ceiling_holds_with_sequential_versions(
        self, sample_packages: list[Path]
    ) -> None:
        """Parallel packages with sequential versions is still one per package."""
        config = WorkspaceConfig.from_paths(sample_packages, parallel=True)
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
        config = WorkspaceConfig.from_paths(sample_packages, parallel=True)
        options = RunOptions(parallel=True)

        with patch("testudos.executor.os.cpu_count", return_value=2):
            peak = await self._peak_for(config, options, ["3.11", "3.12", "3.13"])

        assert peak == 2

    async def test_every_version_of_every_package_still_runs(
        self, sample_packages: list[Path]
    ) -> None:
        """Bounding concurrency must not drop work."""
        config = WorkspaceConfig.from_paths(sample_packages, parallel=True)
        options = RunOptions(parallel=True, max_concurrency=1)

        async def fake_run(_plan: object, version: str) -> TestResult:
            return TestResult(version=version, success=True, return_code=0)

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

        with patch("testudos.executor.os.cpu_count", return_value=3):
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
            return TestResult(version=version, success=True, return_code=0, duration=delay)

        def fake_sync(version: str, *args: object, **kwargs: object) -> TestResult:
            # A blocking call, exactly like the real subprocess.run() path.
            time.sleep(delay)
            return TestResult(version=version, success=True, return_code=0, duration=delay)

        runner = MultiPackageRunner(config=workspace_config, explicit_versions=["3.11"])
        options = RunOptions(parallel=versions_parallel)

        with (
            patch("testudos.executor.run_single_test_async", fake_async),
            patch("testudos.executor.run_single_test", fake_sync),
        ):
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

    async def test_sequential_packages_do_not_overlap(self, sample_packages: list[Path]) -> None:
        """--no-parallel-packages must still serialise them."""
        config = WorkspaceConfig.from_paths(sample_packages[:2], parallel=False)
        elapsed = await self._elapsed_for(config, versions_parallel=False)
        assert elapsed >= 0.55
