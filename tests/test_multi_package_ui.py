"""Tests for multi-package UI components."""

import re
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

from testudos.executor import Ending, TestResult, TestStatus, interrupted_result
from testudos.ui import MultiPackageProgressDisplay, display_multi_package_results
from testudos.workspace import PackageResult, PackageSpec, WorkspaceResult


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from text."""
    ansi_escape = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
    return ansi_escape.sub("", text)


@pytest.fixture
def sample_packages(tmp_path: Path) -> list[PackageSpec]:
    """Create sample PackageSpec objects."""
    return [
        PackageSpec(path=tmp_path / "pkg1", name="pkg1"),
        PackageSpec(path=tmp_path / "pkg2", name="pkg2"),
        PackageSpec(path=tmp_path / "pkg3", name="pkg3"),
    ]


class TestMultiPackageProgressDisplay:
    """Tests for MultiPackageProgressDisplay class."""

    def test_init(self, sample_packages: list[PackageSpec]) -> None:
        """Test initialization."""
        display = MultiPackageProgressDisplay(sample_packages)
        assert display.packages == sample_packages
        assert display.show_versions is False
        assert len(display.statuses) == 3

    def test_init_with_show_versions(self, sample_packages: list[PackageSpec]) -> None:
        """Test initialization with show_versions=True."""
        display = MultiPackageProgressDisplay(sample_packages, show_versions=True)
        assert display.show_versions is True

    def test_register_versions(self, sample_packages: list[PackageSpec]) -> None:
        """Test registering versions for a package."""
        display = MultiPackageProgressDisplay(sample_packages)
        display.register_versions("pkg1", ["3.11", "3.12", "3.13"])

        assert len(display.statuses["pkg1"]) == 3
        assert all(s == TestStatus.PENDING for s in display.statuses["pkg1"].values())

    def test_update(self, sample_packages: list[PackageSpec]) -> None:
        """Test updating status for a package/version."""
        display = MultiPackageProgressDisplay(sample_packages)
        display.register_versions("pkg1", ["3.11"])

        # Update to running
        display.update("pkg1", "3.11", TestStatus.RUNNING, None)
        assert display.statuses["pkg1"]["3.11"] == TestStatus.RUNNING

        # Update to passed
        result = TestResult(version="3.11", ending=Ending.PASSED, return_code=0, duration=1.5)
        display.update("pkg1", "3.11", TestStatus.PASSED, result)
        assert display.statuses["pkg1"]["3.11"] == TestStatus.PASSED
        assert display.results["pkg1"]["3.11"] == result

    def test_update_creates_package_if_missing(self, sample_packages: list[PackageSpec]) -> None:
        """Test that update creates package entry if missing."""
        display = MultiPackageProgressDisplay(sample_packages)

        # Update for a package that wasn't registered
        display.update("new-pkg", "3.11", TestStatus.RUNNING, None)
        assert "new-pkg" in display.statuses
        assert display.statuses["new-pkg"]["3.11"] == TestStatus.RUNNING

    def test_render_collapsed(self, sample_packages: list[PackageSpec]) -> None:
        """Test rendering collapsed view."""
        display = MultiPackageProgressDisplay(sample_packages, show_versions=False)
        display.register_versions("pkg1", ["3.11", "3.12"])
        display.register_versions("pkg2", ["3.11", "3.12"])

        # Set some statuses
        display.update(
            "pkg1",
            "3.11",
            TestStatus.PASSED,
            TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
        )
        display.update(
            "pkg1",
            "3.12",
            TestStatus.PASSED,
            TestResult(version="3.12", ending=Ending.PASSED, return_code=0),
        )
        display.update("pkg2", "3.11", TestStatus.RUNNING, None)

        table = display.render()
        assert table.title == "Multi-Package Test Progress"
        assert len(table.columns) == 3

    def test_render_expanded(self, sample_packages: list[PackageSpec]) -> None:
        """Test rendering expanded view."""
        display = MultiPackageProgressDisplay(sample_packages, show_versions=True)
        display.register_versions("pkg1", ["3.11", "3.12"])
        display.register_versions("pkg2", ["3.11"])

        table = display.render()
        assert table.title == "Multi-Package Test Progress"
        assert len(table.columns) == 3  # Package, Version, Status

    def test_render_all_pending(self, sample_packages: list[PackageSpec]) -> None:
        """Test rendering when all packages are pending."""
        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.11", "3.12"])

        table = display.render()
        # Should show "Pending" status
        console = Console(file=StringIO(), force_terminal=True)
        console.print(table)
        output = console.file.getvalue()
        assert "Pending" in output

    def test_render_with_failures(self, sample_packages: list[PackageSpec]) -> None:
        """Test rendering shows failure count."""
        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.11", "3.12"])

        display.update(
            "pkg1",
            "3.11",
            TestStatus.FAILED,
            TestResult(version="3.11", ending=Ending.FAILED, return_code=1),
        )
        display.update(
            "pkg1",
            "3.12",
            TestStatus.PASSED,
            TestResult(version="3.12", ending=Ending.PASSED, return_code=0),
        )

        table = display.render()
        console = Console(file=StringIO(), force_terminal=True)
        console.print(table)
        output = console.file.getvalue()
        assert "1 failed" in output

    def _rendered(self, display: MultiPackageProgressDisplay) -> str:
        console = Console(file=StringIO(), force_terminal=True, width=120)
        console.print(display.render())
        return strip_ansi(console.file.getvalue())

    def test_a_fail_fasted_package_reads_as_finished(
        self, sample_packages: list[PackageSpec]
    ) -> None:
        """SKIPPED is terminal: 1/3 for a package that has stopped is a lie."""
        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.11", "3.12", "3.13"])

        display.update(
            "pkg1",
            "3.11",
            TestStatus.FAILED,
            TestResult(version="3.11", ending=Ending.FAILED, return_code=1),
        )
        for version in ("3.12", "3.13"):
            display.update(
                "pkg1",
                version,
                TestStatus.SKIPPED,
                TestResult(version=version, ending=Ending.SKIPPED, return_code=-2),
            )

        output = self._rendered(display)
        assert "3/3" in output
        assert "1 failed" in output
        assert "2 skipped" in output

    def test_skips_are_counted_while_others_still_run(
        self, sample_packages: list[PackageSpec]
    ) -> None:
        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.11", "3.12", "3.13"])

        display.update(
            "pkg1",
            "3.11",
            TestStatus.PASSED,
            TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
        )
        display.update(
            "pkg1",
            "3.12",
            TestStatus.SKIPPED,
            TestResult(version="3.12", ending=Ending.SKIPPED, return_code=-2),
        )
        display.update("pkg1", "3.13", TestStatus.RUNNING, None)

        assert "2/3" in self._rendered(display)

    @staticmethod
    def _allowed(version: str) -> TestResult:
        return TestResult(
            version=version, ending=Ending.FAILED, return_code=1, allowed_failure=True
        )

    def test_an_allowed_failure_is_not_a_failure(self, sample_packages: list[PackageSpec]) -> None:
        """The executors send FAILED for it; the result says the run allows it (#463)."""
        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.14", "3.15"])
        display.update(
            "pkg1",
            "3.14",
            TestStatus.PASSED,
            TestResult("3.14", ending=Ending.PASSED, return_code=0),
        )
        display.update("pkg1", "3.15", TestStatus.FAILED, self._allowed("3.15"))

        output = self._rendered(display)
        assert "2/2" in output
        assert "1 passed, 1 allowed to fail" in output
        assert "failed" not in output.replace("allowed to fail", "")

    def test_an_allowed_failure_beside_a_real_one_is_counted_apart(
        self, sample_packages: list[PackageSpec]
    ) -> None:
        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.14", "3.15"])
        display.update(
            "pkg1",
            "3.14",
            TestStatus.FAILED,
            TestResult("3.14", ending=Ending.FAILED, return_code=1),
        )
        display.update("pkg1", "3.15", TestStatus.FAILED, self._allowed("3.15"))

        assert "1 failed, 1 allowed to fail" in self._rendered(display)

    def test_a_package_whose_only_failure_is_allowed(
        self, sample_packages: list[PackageSpec]
    ) -> None:
        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.15"])
        display.update("pkg1", "3.15", TestStatus.FAILED, self._allowed("3.15"))

        output = self._rendered(display)
        assert "✗ 1 allowed to fail" in output and "passed" not in output

    def test_an_allowed_failure_does_not_hide_what_is_still_running(
        self, sample_packages: list[PackageSpec]
    ) -> None:
        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.14", "3.15"])
        display.update("pkg1", "3.15", TestStatus.FAILED, self._allowed("3.15"))
        display.update("pkg1", "3.14", TestStatus.RUNNING, None)

        output = self._rendered(display)
        assert "1/2" in output and "Running (1)" in output

    def test_a_wholly_skipped_package_says_so(self, sample_packages: list[PackageSpec]) -> None:
        """ "All 0 passed" would be a strange way to report it."""
        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.11", "3.12"])

        for version in ("3.11", "3.12"):
            display.update(
                "pkg1",
                version,
                TestStatus.SKIPPED,
                TestResult(version=version, ending=Ending.SKIPPED, return_code=-2),
            )

        output = self._rendered(display)
        assert "2/2" in output
        assert "2 skipped" in output
        assert "All 0 passed" not in output

    def test_passing_with_a_skip_still_reads_as_passing(
        self, sample_packages: list[PackageSpec]
    ) -> None:
        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.11", "3.12"])

        display.update(
            "pkg1",
            "3.11",
            TestStatus.PASSED,
            TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
        )
        display.update(
            "pkg1",
            "3.12",
            TestStatus.SKIPPED,
            TestResult(version="3.12", ending=Ending.SKIPPED, return_code=-2),
        )

        output = self._rendered(display)
        assert "2/2" in output
        assert "1 skipped" in output

    def test_a_version_the_deadline_kept_from_starting_is_not_all_passed(
        self, sample_packages: list[PackageSpec], tmp_path: Path
    ) -> None:
        """It fails the run, so the package's row says it failed, as the
        executor reports it."""
        import time
        from unittest.mock import patch

        from testudos.executor import run_tests_sequential
        from testudos.plan import RunPlan

        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.11", "3.12"])
        plan = RunPlan(
            versions=["3.11", "3.12"], working_dir=tmp_path, deadline_at=time.monotonic() + 3600
        )

        async def first_runs_past_it(_plan, version, **_kwargs):
            plan.deadline_at = time.monotonic() - 1
            return TestResult(version=version, ending=Ending.PASSED, return_code=0)

        with patch("testudos.executor.run_single_test_async", side_effect=first_runs_past_it):
            run_tests_sequential(plan, lambda v, status, r: display.update("pkg1", v, status, r))

        output = self._rendered(display)
        assert "2/2" in output
        assert "1 failed" in output
        assert "passed" not in output

    @staticmethod
    def _rendered(display: MultiPackageProgressDisplay) -> str:
        console = Console(file=StringIO(), force_terminal=True, width=120)
        console.print(display.render())
        return strip_ansi(console.file.getvalue())

    @pytest.mark.parametrize("show_versions", [False, True], ids=["collapsed", "expanded"])
    def test_a_package_that_cannot_be_planned_says_so(
        self, sample_packages: list[PackageSpec], show_versions: bool
    ) -> None:
        """It runs no version, so it is not still initializing: the final
        frame said so for the whole run, and the expanded view left it out."""
        display = MultiPackageProgressDisplay(sample_packages[:2], show_versions=show_versions)
        display.register_versions("pkg1", ["3.12"])
        display.register_not_planned("pkg2")
        display.update(
            "pkg1",
            "3.12",
            TestStatus.PASSED,
            TestResult(version="3.12", ending=Ending.PASSED, return_code=0),
        )

        output = self._rendered(display)

        assert "Initializing" not in output
        row = next(line for line in output.splitlines() if "pkg2" in line)
        assert "Not planned" in row

    def test_a_package_not_registered_yet_is_initializing(
        self, sample_packages: list[PackageSpec]
    ) -> None:
        display = MultiPackageProgressDisplay(sample_packages[:1])

        assert "Initializing" in self._rendered(display)

    def test_render_running_shows_count(self, sample_packages: list[PackageSpec]) -> None:
        """Test rendering shows running count."""
        display = MultiPackageProgressDisplay(sample_packages[:1])
        display.register_versions("pkg1", ["3.11", "3.12", "3.13"])

        display.update("pkg1", "3.11", TestStatus.RUNNING, None)
        display.update("pkg1", "3.12", TestStatus.RUNNING, None)

        table = display.render()
        console = Console(file=StringIO(), force_terminal=True)
        console.print(table)
        output = console.file.getvalue()
        assert "Running (2)" in output

    def test_thread_safety(self, sample_packages: list[PackageSpec]) -> None:
        """Test that updates and renders are thread-safe."""
        import threading

        display = MultiPackageProgressDisplay(sample_packages)
        display.register_versions("pkg1", ["3.11", "3.12", "3.13"])

        errors: list[Exception] = []

        def update_loop():
            try:
                for _ in range(100):
                    display.update("pkg1", "3.11", TestStatus.RUNNING, None)
                    display.update(
                        "pkg1",
                        "3.11",
                        TestStatus.PASSED,
                        TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                    )
            except Exception as e:
                errors.append(e)

        def render_loop():
            try:
                for _ in range(100):
                    display.render()
            except Exception as e:
                errors.append(e)

        threads = [
            threading.Thread(target=update_loop),
            threading.Thread(target=render_loop),
            threading.Thread(target=update_loop),
        ]

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0


class TestDisplayMultiPackageResults:
    """Tests for display_multi_package_results function."""

    def test_display_all_passed(self, tmp_path: Path) -> None:
        """Test displaying results when all pass."""
        pkg1 = PackageSpec(path=tmp_path / "pkg1", name="pkg1")
        pkg2 = PackageSpec(path=tmp_path / "pkg2", name="pkg2")

        result = WorkspaceResult(
            package_results={
                "pkg1": PackageResult(
                    package=pkg1,
                    results={
                        "3.11": TestResult(
                            version="3.11", ending=Ending.PASSED, return_code=0, duration=1.0
                        ),
                        "3.12": TestResult(
                            version="3.12", ending=Ending.PASSED, return_code=0, duration=1.5
                        ),
                    },
                ),
                "pkg2": PackageResult(
                    package=pkg2,
                    results={
                        "3.11": TestResult(
                            version="3.11", ending=Ending.PASSED, return_code=0, duration=2.0
                        ),
                    },
                ),
            }
        )

        # Capture output by replacing the console
        output_file = StringIO()
        test_console = Console(file=output_file, force_terminal=True)

        import testudos.ui

        original_console = testudos.ui.console
        testudos.ui.console = test_console
        try:
            display_multi_package_results(result)
        finally:
            testudos.ui.console = original_console

        output = strip_ansi(output_file.getvalue())
        assert "pkg1" in output
        assert "pkg2" in output
        assert "PASSED" in output
        assert "2/2 packages passed" in output

    def test_display_with_failures(self, tmp_path: Path) -> None:
        """Test displaying results with failures."""
        pkg1 = PackageSpec(path=tmp_path / "pkg1", name="pkg1")
        pkg2 = PackageSpec(path=tmp_path / "pkg2", name="pkg2")

        result = WorkspaceResult(
            package_results={
                "pkg1": PackageResult(
                    package=pkg1,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                    },
                ),
                "pkg2": PackageResult(
                    package=pkg2,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.FAILED, return_code=1),
                    },
                ),
            }
        )

        output_file = StringIO()
        test_console = Console(file=output_file, force_terminal=True)

        import testudos.ui

        original_console = testudos.ui.console
        testudos.ui.console = test_console
        try:
            display_multi_package_results(result)
        finally:
            testudos.ui.console = original_console

        output = strip_ansi(output_file.getvalue())
        assert "FAILED" in output
        assert "1/2 packages passed" in output


class TestAnInterruptedPackage:
    """A package an interrupt stopped is not one that failed."""

    @staticmethod
    def _render(results: dict[str, TestResult], tmp_path: Path) -> str:
        pkg = PackageSpec(path=tmp_path / "pkg", name="pkg")
        workspace = WorkspaceResult(
            package_results={"pkg": PackageResult(package=pkg, results=results)}
        )
        output_file = StringIO()

        import testudos.ui

        original_console = testudos.ui.console
        testudos.ui.console = Console(file=output_file, force_terminal=True, width=200)
        try:
            display_multi_package_results(workspace)
        finally:
            testudos.ui.console = original_console
        return strip_ansi(output_file.getvalue())

    @staticmethod
    def _row(output: str) -> str:
        return next(line for line in output.splitlines() if "pkg" in line and "│" in line)

    def test_it_reads_interrupted(self, tmp_path: Path) -> None:
        output = self._render(
            {
                "3.12": TestResult(version="3.12", ending=Ending.PASSED, return_code=0),
                "3.13": interrupted_result("3.13"),
            },
            tmp_path,
        )

        row = self._row(output)
        assert "INTERRUPTED" in row
        assert "FAILED" not in row

    def test_a_failure_before_the_interrupt_still_reads_failed(self, tmp_path: Path) -> None:
        output = self._render(
            {
                "3.12": TestResult(version="3.12", ending=Ending.FAILED, return_code=1),
                "3.13": interrupted_result("3.13"),
            },
            tmp_path,
        )

        row = self._row(output)
        assert "FAILED" in row
        assert "INTERRUPTED" not in row


class TestSkippedVersionsReachTheWorkspaceOutput:
    """A package row has to add up.

    Regression: `get_summary()` computed `skipped_versions` and no text
    renderer read it, so a package that fail-fast stopped on its first
    version rendered "4 versions, 0 passed, 1 failed" with nothing saying
    where the other three went -- the exact sentence the decision log calls
    a lie, and the live display had already shown "1 failed, 3 skipped".
    """

    @staticmethod
    def _fail_fast_result(tmp_path: Path) -> WorkspaceResult:
        pkg = PackageSpec(path=tmp_path / "failpkg", name="failpkg")
        results = {
            "3.11": TestResult(version="3.11", ending=Ending.FAILED, return_code=1, duration=1.0),
        }
        for version in ("3.12", "3.13", "3.14"):
            results[version] = TestResult(version=version, ending=Ending.SKIPPED, return_code=-2)
        return WorkspaceResult(
            package_results={"failpkg": PackageResult(package=pkg, results=results)}
        )

    @staticmethod
    def _render(result: WorkspaceResult, **kwargs) -> str:
        output_file = StringIO()
        test_console = Console(file=output_file, force_terminal=True, width=200)

        import testudos.ui

        original_console = testudos.ui.console
        testudos.ui.console = test_console
        try:
            display_multi_package_results(result, **kwargs)
        finally:
            testudos.ui.console = original_console
        return strip_ansi(output_file.getvalue())

    def test_the_table_has_a_skipped_column(self, tmp_path: Path) -> None:
        output = self._render(self._fail_fast_result(tmp_path))

        assert "Skipped" in output

    def test_the_summary_names_the_skipped_versions(self, tmp_path: Path) -> None:
        output = self._render(self._fail_fast_result(tmp_path))

        assert "0/4 version tests passed, 3 skipped" in output

    def test_a_version_the_deadline_kept_from_starting_is_a_failure(self, tmp_path: Path) -> None:
        """Counted where the exit code puts it: failed, not skipped."""
        from testudos.executor import deadline_skipped

        pkg = PackageSpec(path=tmp_path / "pkg", name="pkg")
        result = WorkspaceResult(
            package_results={
                "pkg": PackageResult(
                    package=pkg,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                        "3.12": deadline_skipped("3.12"),
                    },
                )
            }
        )

        output = self._render(result)
        row = next(line for line in output.splitlines() if line.startswith("│ pkg"))
        assert [cell.strip() for cell in row.split("│")[2:6]] == ["2", "1", "1", "0"]
        assert "FAILED" in row
        assert "skipped" not in output

    def test_nothing_skipped_says_nothing(self, tmp_path: Path) -> None:
        pkg = PackageSpec(path=tmp_path / "pkg", name="pkg")
        result = WorkspaceResult(
            package_results={
                "pkg": PackageResult(
                    package=pkg,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)
                    },
                )
            }
        )

        assert "skipped" not in self._render(result)

    def test_the_summary_reports_elapsed_time_not_the_sum(self, tmp_path: Path) -> None:
        """Packages run concurrently, so the sum is not elapsed time."""
        pkg = PackageSpec(path=tmp_path / "pkg", name="pkg")
        result = WorkspaceResult(
            package_results={
                "pkg": PackageResult(
                    package=pkg,
                    results={
                        "3.11": TestResult(
                            version="3.11", ending=Ending.PASSED, return_code=0, duration=2.5
                        ),
                        "3.12": TestResult(
                            version="3.12", ending=Ending.PASSED, return_code=0, duration=2.5
                        ),
                    },
                )
            }
        )

        assert "in 5.0s" in self._render(result)
        assert "in 1.7s" in self._render(result, wall_clock_time=1.7)
