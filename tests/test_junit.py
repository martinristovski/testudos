"""Tests for JUnit XML reports (#224)."""

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from testudos.executor import Ending, TestResult, deadline_skipped, run_single_test
from testudos.junit import write_fallback_report
from testudos.plan import RunPlan, junit_path, runs_pytest


def _suite(path: Path) -> ET.Element:
    root = ET.parse(path).getroot()
    assert root.tag == "testsuites"
    (suite,) = root
    return suite


class TestFallbackReport:
    def test_a_failure_carries_what_was_printed(self, tmp_path):
        report = tmp_path / "deep" / "3.12.xml"

        write_fallback_report(
            report,
            TestResult(
                "3.12",
                ending=Ending.FAILED,
                return_code=1,
                output="FAILED t",
                error="boom",
                duration=2,
            ),
        )

        suite = _suite(report)
        assert suite.get("name") == "python-3.12"
        assert suite.get("failures") == "1"
        failure = suite.find("testcase/failure")
        assert failure is not None
        assert failure.get("message") == "boom"
        assert "FAILED t" in (failure.text or "")

    def test_a_skip(self, tmp_path):
        report = tmp_path / "3.13.xml"

        write_fallback_report(report, TestResult("3.13", ending=Ending.SKIPPED, return_code=-2))

        suite = _suite(report)
        assert suite.get("skipped") == "1" and suite.get("failures") == "0"
        assert suite.find("testcase/skipped") is not None

    def test_a_version_the_deadline_kept_from_starting_is_a_failure(self, tmp_path):
        """It fails the run, so a report reader must not show nothing failed."""
        report = tmp_path / "3.13.xml"

        write_fallback_report(report, deadline_skipped("3.13"))

        suite = _suite(report)
        assert suite.get("failures") == "1" and suite.get("skipped") == "0"
        assert suite.find("testcase/skipped") is None
        failure = suite.find("testcase/failure")
        assert failure is not None
        assert "deadline passed before this version started" in (failure.get("message") or "")

    def test_an_allowed_version_the_deadline_kept_from_starting_is_a_skip(self, tmp_path):
        """Allowed to fail, it fails nothing: a skip, as fail-fast's are."""
        report = tmp_path / "3.15.xml"
        allowed = deadline_skipped("3.15")
        allowed.allowed_failure = True

        write_fallback_report(report, allowed)

        suite = _suite(report)
        assert suite.get("skipped") == "1" and suite.get("failures") == "0"
        assert suite.find("testcase/failure") is None

    def test_a_setup_failure_is_named(self, tmp_path):
        report = tmp_path / "3.9.xml"

        write_fallback_report(
            report,
            TestResult("3.9", ending=Ending.SETUP_FAILED, return_code=2, error="no 3.9"),
        )

        assert _suite(report).find("testcase").get("name") == "setup"

    def test_a_pass(self, tmp_path):
        report = tmp_path / "3.11.xml"

        write_fallback_report(report, TestResult("3.11", ending=Ending.PASSED, return_code=0))

        suite = _suite(report)
        assert suite.get("failures") == "0" and suite.find("testcase/failure") is None


class TestPytestWritesItsOwn:
    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            (["pytest"], True),
            (["python", "-m", "pytest", "-x"], True),
            (["python", "-m", "unittest"], False),
            (["./run-tests"], False),
        ],
    )
    def test_detection(self, command, expected):
        assert runs_pytest(command) is expected

    def test_the_command_asks_for_a_report_after_the_users_args(self, tmp_path):
        plan = RunPlan(
            versions=["3.12"],
            working_dir=tmp_path,
            test_args=["-x"],
            junit_dir=Path(".testudos/junit"),
        )

        args = plan.command_args[0]
        report = tmp_path.resolve() / ".testudos/junit/3.12.xml"
        assert args[-4:] == ["-x", f"--junitxml={report}", "-o", "junit_suite_name=python-3.12"]

    def test_unittest_is_not_asked(self, tmp_path):
        plan = RunPlan(
            versions=["3.12"],
            working_dir=tmp_path,
            test_command="python -m unittest",
            junit_dir=Path("reports"),
        )

        assert not any(arg.startswith("--junitxml") for arg in plan.command_args[0])

    def test_paths(self, tmp_path):
        assert junit_path(tmp_path, Path("r"), "3.12") == tmp_path / "r" / "3.12.xml"
        assert junit_path(tmp_path / "pkg", Path("/out"), "3.12") == Path("/out/pkg/3.12.xml")

    def test_a_stale_report_is_removed_before_the_run(self, tmp_path, monkeypatch):
        """Otherwise a version whose suite never wrote one keeps last run's."""
        stale = tmp_path / "r" / "3.12.xml"
        stale.parent.mkdir()
        stale.write_text("<old/>")
        bindir = tmp_path / "bin"
        bindir.mkdir()
        (bindir / "uv").write_text("#!/bin/sh\nexit 1\n")
        (bindir / "uv").chmod(0o755)
        monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")

        run_single_test(
            RunPlan(versions=["3.12"], working_dir=tmp_path, junit_dir=Path("r")),
            "3.12",
            capture_output=True,
        )

        assert not stale.exists()


class TestWorkspacePackagesDoNotCollide:
    """Two packages never share a report or a suite name (#253)."""

    def test_an_absolute_directory_is_keyed_on_the_package_name(self, tmp_path):
        from testudos.plan import junit_path

        shared = tmp_path / "reports"
        core_a = junit_path(tmp_path / "libs" / "core", shared, "3.12", "core")
        core_b = junit_path(tmp_path / "services" / "core", shared, "3.12", "core (services)")

        assert core_a != core_b
        assert core_b == shared / "core-services" / "3.12.xml"

    def test_one_package_keeps_its_directory_name(self, tmp_path):
        from testudos.plan import junit_path

        assert junit_path(tmp_path / "pkg", tmp_path / "r", "3.12") == tmp_path / "r" / "pkg" / (
            "3.12.xml"
        )

    def test_a_relative_directory_is_inside_the_package(self, tmp_path):
        from testudos.plan import junit_path

        report = junit_path(tmp_path / "pkg", Path(".testudos/junit"), "3.12", "pkg")

        assert report == tmp_path / "pkg" / ".testudos" / "junit" / "3.12.xml"

    def test_pytest_is_told_the_qualified_suite_name(self, tmp_path):
        from testudos.plan import RunPlan

        plan = RunPlan(
            versions=["3.12"], working_dir=tmp_path, junit_dir=Path(".j"), package="core"
        )

        assert "junit_suite_name=core/python-3.12" in plan.command_args[0]

    def test_the_fallback_report_is_qualified_too(self, tmp_path):
        report = tmp_path / "3.12.xml"
        write_fallback_report(
            report, TestResult("3.12", ending=Ending.FAILED, return_code=1, error="boom"), "core"
        )

        suite = ET.parse(report).getroot().find("testsuite")
        assert suite is not None and suite.get("name") == "core/python-3.12"

    def test_sanitized_directories_are_unique_in_either_order(self, tmp_path):
        from testudos.multi_runner import MultiPackageRunner
        from testudos.workspace import WorkspaceConfig

        paths = [tmp_path / "a/b", tmp_path / "a-b", tmp_path / "other"]
        for path, name in zip(paths, ("same", "same", "same-a-b-2"), strict=True):
            path.mkdir(parents=True)
            (path / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')

        def destinations(order):
            workspace = WorkspaceConfig.from_paths(order)
            runner = MultiPackageRunner(workspace)
            return {
                p.path: junit_path(
                    p.path, tmp_path / "reports", "3.12", runner.junit_package(p.display_name)
                )
                for p in workspace.packages
            }

        reports = destinations(paths)
        assert reports == destinations(paths[::-1])
        assert len(set(reports.values())) == 3
        assert reports[paths[2]] == tmp_path / "reports/same-a-b-2/3.12.xml"

    def test_a_workspace_qualifies_and_a_single_package_does_not(self, tmp_path):
        from testudos.multi_runner import MultiPackageRunner
        from testudos.workspace import WorkspaceConfig

        for name in ("a", "b"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')

        two = MultiPackageRunner(WorkspaceConfig.from_paths([tmp_path / "a", tmp_path / "b"]))
        one = MultiPackageRunner(WorkspaceConfig.from_paths([tmp_path / "a"]))

        assert two.junit_package("a") == "a"
        assert two.get_package_runner("a").package_name == "a"
        assert one.junit_package("a") is None
