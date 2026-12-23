"""Tests for the --format json payload builders.

#58: --format json used to be rejected outright for multi-package runs and
for --coverage. These tests cover the payload shapes those combinations now
produce, in addition to the CLI-level tests in test_cli.py.
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from testudos.coverage import CoverageResult, CoverageSummary
from testudos.executor import Cause, Ending, TestResult
from testudos.output import (
    SCHEMA_VERSION,
    OutputWriteError,
    build_dry_run_json,
    build_run_result_json,
    build_workspace_dry_run_json,
    build_workspace_result_json,
    write_json_output,
)
from testudos.plan import RunPlan
from testudos.versions import VersionSource
from testudos.workspace import PackageResult, PackageSpec, WorkspaceResult


class TestBuildRunResultJsonCoverage:
    """Coverage folded into the single-package payload."""

    def test_no_coverage_omits_the_key(self):
        results = {"3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)}
        payload = build_run_result_json(results)
        assert "coverage" not in payload

    def test_passing_coverage_is_included(self):
        results = {"3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)}
        coverage = CoverageResult(
            success=True,
            fail_under=70,
            summary=CoverageSummary(covered_lines=80, total_lines=100, percent_covered=80.0),
        )
        payload = build_run_result_json(results, coverage=coverage)

        assert payload["coverage"] == {
            "passed": True,
            "percent_covered": 80.0,
            "covered_lines": 80,
            "total_lines": 100,
            "fail_under": 70,
        }

    def test_failed_coverage_with_no_summary_still_reports_why(self):
        """A coverage failure with no summary (no data, a combine error) must
        still surface in the payload -- the whole point of #58's coverage
        support is that a consumer can tell "coverage passed" from
        "coverage was never attempted" instead of the key just being absent.
        """
        results = {"3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)}
        coverage = CoverageResult(success=False, error="No coverage data files found")
        payload = build_run_result_json(results, coverage=coverage)

        assert payload["coverage"] == {
            "passed": False,
            "error": "No coverage data files found",
        }

    def test_failed_coverage_fails_overall_success_even_if_tests_passed(self):
        results = {"3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)}
        coverage = CoverageResult(success=False, error="Coverage 60.0% is below threshold 80%")
        payload = build_run_result_json(results, coverage=coverage)

        assert payload["success"] is False

    def test_reports_paths_are_stringified(self):
        results = {"3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)}
        coverage = CoverageResult(
            success=True, report_paths={"html": Path("/tmp/htmlcov/index.html")}
        )
        payload = build_run_result_json(results, coverage=coverage)

        assert payload["coverage"]["reports"] == {"html": "/tmp/htmlcov/index.html"}


class TestCoverageMissingLinesInJson:
    """Per-file missing lines are in the payload the summary already reads."""

    def test_missing_lines_are_included(self):
        payload = build_run_result_json(
            {"3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)},
            coverage=CoverageResult(
                success=True,
                summary=CoverageSummary(
                    covered_lines=3,
                    total_lines=4,
                    percent_covered=75.0,
                    missing_lines={"m.py": [3]},
                ),
            ),
        )

        assert payload["coverage"]["missing_lines"] == {"m.py": [3]}

    def test_the_key_is_absent_when_everything_is_covered(self):
        payload = build_run_result_json(
            {"3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)},
            coverage=CoverageResult(
                success=True,
                summary=CoverageSummary(covered_lines=4, total_lines=4, percent_covered=100.0),
            ),
        )

        assert "missing_lines" not in payload["coverage"]


class TestTheDeadlineInThePayload:
    """A consumer tells what the deadline cut short from a fail-fast skip."""

    def test_a_version_it_cut_short_says_so(self):
        from testudos.executor import deadline_skipped

        payload = build_run_result_json(
            {
                "3.11": TestResult(
                    version="3.11", ending=Ending.FAILED, cause=Cause.DEADLINE, return_code=-1
                ),
                "3.12": deadline_skipped("3.12"),
                "3.13": TestResult(version="3.13", ending=Ending.SKIPPED, return_code=-2),
            }
        )

        results = payload["results"]
        assert results["3.11"]["deadline_reached"] is True
        assert "skipped" not in results["3.11"]
        assert results["3.12"]["deadline_reached"] is True
        assert results["3.12"]["skipped"] is True
        assert "deadline_reached" not in results["3.13"]

    def test_the_summary_counts_a_version_not_started_as_failed(self):
        """Where the exit code puts it, each version counted once: failed, or
        allowed to fail, never skipped as well."""
        from testudos.executor import deadline_skipped

        allowed = deadline_skipped("3.15")
        allowed.allowed_failure = True
        results = {
            "3.12": TestResult(version="3.12", ending=Ending.PASSED, return_code=0),
            "3.13": deadline_skipped("3.13"),
            "3.14": TestResult(version="3.14", ending=Ending.SKIPPED, return_code=-2),
            "3.15": allowed,
        }

        payload = build_run_result_json(results)
        assert payload["summary"] | {"duration": 0} == {
            "passed": 1,
            "failed": 1,
            "skipped": 1,
            "allowed_failures": 1,
            "total": 4,
            "duration": 0,
        }
        assert payload["success"] is False
        assert payload["results"]["3.15"]["allowed_failure"] is True

        workspace = build_workspace_result_json(
            WorkspaceResult(
                package_results={
                    "a": PackageResult(package=PackageSpec(path=Path("a")), results=results)
                }
            )
        )
        summary = workspace["summary"]
        assert (
            summary["passed_versions"],
            summary["failed_versions"],
            summary["skipped_versions"],
            summary["allowed_failures"],
        ) == (1, 1, 1, 1)


class TestAnOutdatedUvInThePayload:
    def test_a_version_uv_cannot_download_says_so(self):
        payload = build_run_result_json(
            {
                "3.13": TestResult("3.13", ending=Ending.SETUP_FAILED, return_code=2),
                "3.16": TestResult(
                    "3.16", ending=Ending.SETUP_FAILED, cause=Cause.UV_OUTDATED, return_code=2
                ),
            }
        )

        results = payload["results"]
        assert results["3.16"]["uv_outdated"] is True
        assert results["3.16"]["setup_failed"] is True
        assert "uv_outdated" not in results["3.13"]


class TestEveryPayloadCarriesTheSchema:
    """One machine-readable shape means every shape is version-checkable.

    The dry-run payloads omitted the `schema` key that both run payloads
    carry, so a consumer reading all of them had to special-case the one
    missing the key it was told to rely on.
    """

    def test_the_dry_run_payload_carries_it(self):
        payload = build_dry_run_json(RunPlan(versions=["3.11"], test_command="pytest"))

        assert payload["schema"] == SCHEMA_VERSION

    def test_the_run_payload_carries_it(self):
        payload = build_run_result_json(
            {"3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)}
        )

        assert payload["schema"] == SCHEMA_VERSION

    def test_the_workspace_payload_carries_it(self):
        payload = build_workspace_result_json(WorkspaceResult(package_results={}))

        assert payload["schema"] == SCHEMA_VERSION

    def test_the_workspace_dry_run_payload_carries_it(self):
        payload = build_workspace_dry_run_json({}, max_concurrency=2)

        assert payload["schema"] == SCHEMA_VERSION


class TestBuildWorkspaceDryRunJson:
    def test_each_package_has_its_plan_or_why_it_has_none(self, tmp_path):
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, max_concurrency=8)

        payload = build_workspace_dry_run_json(
            {"api": (plan, None), "broken": (None, "configuration did not load")},
            max_concurrency=3,
            version_source=VersionSource.CACHE,
        )

        packages = payload["packages"]
        assert packages["broken"] == {"dry_run": True, "error": "configuration did not load"}
        assert packages["api"]["versions"] == ["3.12"]
        # The shared ceiling, once, rather than what each package would get alone.
        assert "max_concurrency" not in packages["api"]
        assert payload["max_concurrency"] == 3
        assert payload["version_source"] == "cache"

    def test_no_version_source_without_a_resolution(self):
        assert "version_source" not in build_workspace_dry_run_json({}, max_concurrency=1)


class TestBuildWorkspaceResultJson:
    """The multi-package payload (#58): unavailable before this issue."""

    def _workspace(self, *, pkg_a_success=True, pkg_b_success=True):
        return WorkspaceResult(
            package_results={
                "pkg-a": PackageResult(
                    package=PackageSpec(path=Path(__file__)),
                    results={
                        "3.11": TestResult(
                            version="3.11",
                            ending=Ending.PASSED if pkg_a_success else Ending.FAILED,
                            return_code=0,
                            duration=1.0,
                        )
                    },
                ),
                "pkg-b": PackageResult(
                    package=PackageSpec(path=Path(__file__)),
                    results={
                        "3.11": TestResult(
                            version="3.11",
                            ending=Ending.PASSED if pkg_b_success else Ending.FAILED,
                            return_code=1,
                            duration=2.0,
                        )
                    },
                ),
            }
        )

    def test_shape_matches_the_issue_schema(self):
        workspace_result = self._workspace(pkg_b_success=False)
        payload = build_workspace_result_json(workspace_result, wall_clock_time=3.5)

        assert payload["success"] is False
        assert set(payload["packages"]) == {"pkg-a", "pkg-b"}
        assert payload["packages"]["pkg-a"] == {
            "success": True,
            "versions_tested": ["3.11"],
            "results": {"3.11": {"success": True, "return_code": 0, "duration": 1.0}},
            "unpinned_dependencies": [],
        }
        assert payload["summary"] == {
            "total_packages": 2,
            "passed_packages": 1,
            "failed_packages": 1,
            "errored_packages": 0,
            "total_versions": 2,
            "passed_versions": 1,
            "failed_versions": 1,
            "skipped_versions": 0,
            "allowed_failures": 0,
            "duration": 3.5,
        }

    def test_all_passing_is_overall_success(self):
        payload = build_workspace_result_json(self._workspace())
        assert payload["success"] is True

    def test_per_package_coverage_is_attached_to_its_package_only(self):
        workspace_result = self._workspace()
        workspace_result.package_results["pkg-a"].coverage = CoverageResult(
            success=True,
            fail_under=80,
            summary=CoverageSummary(covered_lines=9, total_lines=10, percent_covered=90.0),
        )
        payload = build_workspace_result_json(workspace_result)

        assert payload["packages"]["pkg-a"]["coverage"]["percent_covered"] == 90.0
        assert payload["packages"]["pkg-a"]["coverage"]["fail_under"] == 80
        assert "coverage" not in payload["packages"]["pkg-b"]

    def test_a_failed_package_coverage_fails_overall_success(self):
        workspace_result = self._workspace()  # both packages pass their tests
        workspace_result.package_results["pkg-a"].coverage = CoverageResult(
            success=False, error="below threshold"
        )
        payload = build_workspace_result_json(workspace_result)
        assert not workspace_result.all_passed
        assert not payload["packages"]["pkg-a"]["success"]
        assert payload["summary"]["passed_packages"] == 1
        assert payload["summary"]["failed_packages"] == 1

        assert payload["success"] is False


class TestWriteJsonOutput:
    """--output is CI-facing, and lands after the run has already finished.

    A traceback about the output path therefore loses a completed run's
    results, and naming a directory that does not exist yet is the ordinary
    first use of the flag.
    """

    def test_a_missing_parent_directory_is_created(self, tmp_path):
        output = tmp_path / "reports" / "nested" / "results.json"

        write_json_output({"ok": True}, output)

        assert json.loads(output.read_text()) == {"ok": True}

    def test_an_existing_file_is_overwritten(self, tmp_path):
        output = tmp_path / "results.json"
        output.write_text("stale")

        write_json_output({"ok": True}, output)

        assert json.loads(output.read_text()) == {"ok": True}

    def test_a_directory_at_the_output_path_is_reported(self, tmp_path):
        output = tmp_path / "results.json"
        output.mkdir()

        with pytest.raises(OutputWriteError, match="Cannot write --output"):
            write_json_output({"ok": True}, output)

    def test_an_unwritable_directory_is_reported(self, tmp_path):
        with patch.object(Path, "write_text", side_effect=PermissionError("denied")):
            with pytest.raises(OutputWriteError, match="denied"):
                write_json_output({"ok": True}, tmp_path / "results.json")

    def test_no_output_path_prints_to_stdout(self, capsys):
        write_json_output({"ok": True}, None)

        assert json.loads(capsys.readouterr().out) == {"ok": True}


class TestVersionSourceInThePayload:
    """A machine consumer can tell a resolved matrix from a guessed one.

    Regression: a network failure left nothing in the JSON to say the
    matrix came from the bundled fallback list rather than endoflife.date.
    """

    @staticmethod
    def _results():
        return {
            "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0, duration=1.0)
        }

    def test_run_payload_carries_it(self):
        payload = build_run_result_json(self._results(), version_source=VersionSource.FALLBACK)

        assert payload["version_source"] == "fallback"

    def test_omitted_when_versions_were_explicit(self):
        """No chain was consulted, so there is nothing to report."""
        assert "version_source" not in build_run_result_json(self._results())

    def test_dry_run_payload_carries_it(self):
        plan = RunPlan(versions=["3.11"], test_command="pytest", test_args=[])

        payload = build_dry_run_json(plan, version_source=VersionSource.STALE_CACHE)

        assert payload["version_source"] == "stale-cache"

    def test_workspace_payload_carries_it(self):
        workspace = WorkspaceResult(
            package_results={
                "pkg": PackageResult(
                    package=PackageSpec(path=Path("pkg")),
                    results=self._results(),
                )
            }
        )

        payload = build_workspace_result_json(workspace, version_source=VersionSource.CACHE)

        assert payload["version_source"] == "cache"


class TestDocumentsSayWhatProducedThem:
    """testudos' and uv's versions, so results across many repositories compare."""

    def _expected(self):
        from importlib.metadata import version

        return {"testudos": version("testudos"), "uv": "0.13.4"}

    def test_every_document(self, tmp_path):
        from testudos.executor import TestResult
        from testudos.output import (
            build_dry_run_json,
            build_error_json,
            build_run_result_json,
            build_workspace_result_json,
        )
        from testudos.plan import RunPlan
        from testudos.workspace import WorkspaceResult

        result = TestResult(version="3.12", ending=Ending.PASSED, return_code=0)
        documents = [
            build_run_result_json({"3.12": result}),
            build_workspace_result_json(WorkspaceResult()),
            build_error_json("broken"),
            build_dry_run_json(RunPlan(versions=["3.12"], working_dir=tmp_path)),
        ]

        for document in documents:
            assert document["generated_by"] == self._expected()
