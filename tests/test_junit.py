"""Tests for JUnit XML reports (#224)."""

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from testudos.executor import TestResult, junit_path, run_single_test, runs_pytest
from testudos.junit import write_fallback_report
from testudos.runner import RunPlan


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
                "3.12", success=False, return_code=1, output="FAILED t", error="boom", duration=2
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

        write_fallback_report(
            report, TestResult("3.13", success=False, return_code=-2, skipped=True)
        )

        suite = _suite(report)
        assert suite.get("skipped") == "1" and suite.get("failures") == "0"
        assert suite.find("testcase/skipped") is not None

    def test_a_setup_failure_is_named(self, tmp_path):
        report = tmp_path / "3.9.xml"

        write_fallback_report(
            report,
            TestResult("3.9", success=False, return_code=2, setup_failed=True, error="no 3.9"),
        )

        assert _suite(report).find("testcase").get("name") == "setup"

    def test_a_pass(self, tmp_path):
        report = tmp_path / "3.11.xml"

        write_fallback_report(report, TestResult("3.11", success=True, return_code=0))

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
