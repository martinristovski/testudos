"""Tests for the GitHub Actions integration (#223)."""

from importlib.metadata import version
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from testudos import github, ui
from testudos.cli import app
from testudos.coverage import CoverageResult, CoverageSummary
from testudos.executor import Cause, Ending, TestResult, deadline_skipped
from testudos.multi_cli import _show_failed_output
from testudos.plan import RunOptions, RunPlan
from testudos.workspace import PackageResult, PackageSpec, WorkspaceResult

runner = CliRunner()


@pytest.fixture(autouse=True)
def github_off():
    """Leave the process-wide switch as every other test expects it."""
    yield
    github.configure("none")


class TestSwitch:
    def test_auto_follows_the_runner(self, monkeypatch):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        github.configure("auto")
        assert github.enabled()

        monkeypatch.delenv("GITHUB_ACTIONS")
        github.configure("auto")
        assert not github.enabled()

    def test_explicit_values_win(self, monkeypatch):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        github.configure("none")
        assert not github.enabled()

        monkeypatch.delenv("GITHUB_ACTIONS")
        github.configure("github")
        assert github.enabled()


class TestWorkflowCommands:
    def test_messages_and_properties_are_escaped(self, capsys):
        github.configure("github")

        github.annotate("error", "a: b, c", "50%\nnext")

        assert capsys.readouterr().out == "::error title=a%3A b%2C c::50%25%0Anext\n"

    def test_groups(self, capsys):
        github.configure("github")

        github.start_group("Python 3.12")
        github.end_group()

        assert capsys.readouterr().out == "::group::Python 3.12\n::endgroup::\n"

    def test_nothing_when_off(self, capsys):
        github.configure("none")

        github.start_group("x")
        github.annotate("error", "t", "m")
        github.annotate_results({"3.12": TestResult("3.12", ending=Ending.FAILED, return_code=1)})

        assert capsys.readouterr().out == ""


class TestResultAnnotations:
    def test_failures_setup_failures_and_timeouts(self, capsys):
        github.configure("github")

        github.annotate_results(
            {
                "3.11": TestResult("3.11", ending=Ending.PASSED, return_code=0),
                "3.12": TestResult("3.12", ending=Ending.FAILED, return_code=1, duration=4.2),
                "3.13": TestResult(
                    "3.13",
                    ending=Ending.SETUP_FAILED,
                    return_code=2,
                    error="Setup failed: uv could not provide Python 3.13\nmore",
                ),
                "3.14": TestResult(
                    "3.14",
                    ending=Ending.FAILED,
                    cause=Cause.TIMED_OUT,
                    return_code=-1,
                    error="Test timed out after 60 seconds",
                ),
                "3.15": TestResult("3.15", ending=Ending.SKIPPED, return_code=-2),
            },
            package="pkg-a",
        )

        lines = capsys.readouterr().out.splitlines()
        assert lines == [
            "::error title=pkg-a Python 3.12 failed::exit code 1 after 4.2s",
            "::error title=pkg-a Python 3.13%3A setup failed::"
            "Setup failed: uv could not provide Python 3.13",
            "::error title=pkg-a Python 3.14 failed::Test timed out after 60 seconds",
        ]

    def test_versions_the_deadline_kept_from_starting_are_one_error(self, capsys):
        """They fail the run, so the checks page says why -- once for the whole run."""
        github.configure("github")
        fail_fast = TestResult("3.14", ending=Ending.SKIPPED, return_code=-2)

        github.annotate_results(
            {"3.12": deadline_skipped("3.12"), "3.13": deadline_skipped("3.13"), "3.14": fail_fast},
            package="pkg-a",
        )
        github.annotate_not_started(
            {
                "pkg-a": {
                    "3.11": TestResult("3.11", ending=Ending.PASSED, return_code=0),
                    "3.12": deadline_skipped("3.12"),
                    "3.13": deadline_skipped("3.13"),
                    "3.14": fail_fast,
                },
                "pkg-b": {"3.13": deadline_skipped("3.13")},
            }
        )

        lines = capsys.readouterr().out.splitlines()
        assert lines == [
            "::error title=Not started%3A the run's deadline passed::pkg-a Python 3.12, 3.13; "
            "pkg-b Python 3.13. Raise --deadline (and the job's time limit with it), or split "
            "the run across jobs.",
        ]
        assert github._current().errors_emitted == 1

    def test_a_uv_too_old_for_a_version_says_so(self, capsys):
        github.configure("github")

        github.annotate_results(
            {
                "3.16": TestResult(
                    "3.16",
                    ending=Ending.SETUP_FAILED,
                    cause=Cause.UV_OUTDATED,
                    return_code=2,
                    error="Setup failed: uv 0.13.4 has no download for Python 3.16\nmore",
                )
            }
        )

        assert capsys.readouterr().out == (
            "::error title=Python 3.16%3A uv too old::"
            "Setup failed: uv 0.13.4 has no download for Python 3.16\n"
        )

    def test_one_version_not_started(self, capsys):
        github.configure("github")

        github.annotate_not_started({None: {"3.13": deadline_skipped("3.13")}})

        out = capsys.readouterr().out
        assert out.startswith(
            "::error title=Not started%3A the run's deadline passed::Python 3.13."
        )

    def test_an_allowed_version_not_started_is_a_warning(self, capsys):
        """Allowed to fail, it is reported but spends none of the error limit."""
        github.configure("github")
        allowed = deadline_skipped("3.15")
        allowed.allowed_failure = True

        github.annotate_not_started({None: {"3.14": deadline_skipped("3.14"), "3.15": allowed}})

        lines = capsys.readouterr().out.splitlines()
        assert [line.split("::")[1] for line in lines] == [
            "error title=Not started%3A the run's deadline passed",
            "warning title=Not started%3A the run's deadline passed (allowed)",
        ]
        assert lines[0].split("::")[2].startswith("Python 3.14.")
        assert lines[1].split("::")[2].startswith("Python 3.15.")
        assert github._current().errors_emitted == 1

    def test_a_stop_at_the_deadline_says_so(self, capsys):
        github.configure("github")
        stopped = TestResult(
            "3.12",
            ending=Ending.FAILED,
            cause=Cause.DEADLINE,
            return_code=-1,
            duration=50.0,
            error="Stopped at the run's deadline after 50 seconds\nstderr",
        )

        github.annotate_results({"3.12": stopped})

        assert capsys.readouterr().out == (
            "::error title=Python 3.12 failed::Stopped at the run's deadline after 50 seconds\n"
        )

    @pytest.mark.parametrize(
        ("cause", "error"),
        [
            (Cause.DID_NOT_START, "The directory to run in does not exist: /gone"),
            (Cause.ERROR, "[Errno 13] Permission denied: '.testudos'"),
        ],
    )
    def test_tests_that_did_not_run_say_why_rather_than_exit_minus_one(self, capsys, cause, error):
        github.configure("github")
        result = TestResult("3.12", ending=Ending.FAILED, cause=cause, return_code=-1, error=error)

        github.annotate_results({"3.12": result})

        assert capsys.readouterr().out == f"::error title=Python 3.12 failed::{error}\n"

    def test_the_failing_tests_get_what_the_deadline_left(self, capsys):
        github.configure("github")
        failed = [
            github.FailedTest(None, "tests.t", f"test_{i}", "boom", failed_on=["3.12"])
            for i in range(12)
        ]

        github.annotate_results(
            {
                "3.12": TestResult("3.12", ending=Ending.FAILED, return_code=1),
                "3.13": deadline_skipped("3.13"),
            },
            explained={"3.12"},
        )
        # However many packages the deadline kept versions of from starting.
        github.annotate_not_started(
            {f"pkg-{i}": {"3.13": deadline_skipped("3.13")} for i in range(12)}
        )
        github.annotate_failed_tests(failed)

        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == github.ERROR_ANNOTATION_LIMIT
        assert "Not started" in lines[0]
        assert "pkg-0 Python 3.13; pkg-1 Python 3.13;" in lines[0]
        assert "4 more failing tests" in lines[-1]

    def test_coverage(self, capsys):
        github.configure("github")

        github.annotate_coverage(CoverageResult(success=False, error="72.0% is below 80%"))

        assert capsys.readouterr().out == "::error title=Coverage::72.0%25 is below 80%25\n"


class TestStepSummary:
    def test_written_when_the_runner_provides_a_file(self, tmp_path, monkeypatch):
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        github.configure("github")

        github.write_summary(
            {
                "pkg-a": {
                    "3.12": TestResult(
                        "3.12", ending=Ending.PASSED, return_code=0, duration=1.5, python="3.12.11"
                    )
                },
                "pkg-b": {"3.12": TestResult("3.12", ending=Ending.FAILED, return_code=1)},
            },
            single=False,
            coverage={
                "pkg-a": CoverageResult(
                    success=True,
                    summary=CoverageSummary(covered_lines=9, total_lines=10, percent_covered=90.0),
                )
            },
            errors={"pkg-c": "Configuration 'timeout' has wrong type"},
            version_source="api",
            wall_clock_time=3.0,
        )

        text = summary.read_text()
        assert "**1/2 passed** in 3.0s · matrix from `api`" in text
        assert "| pkg-a | 3.12 (3.12.11) | ✅ passed | 1.5s |" in text
        assert "| pkg-b | 3.12 | ❌ failed (exit 1) | – |" in text
        assert "| pkg-c | – | ❌ not run: Configuration 'timeout' has wrong type | – |" in text
        assert "| pkg-a | 90.0% (9/10 lines) | ✅ |" in text
        assert f"· testudos {version('testudos')}, uv 0.13.4" in text

    def test_a_deadline_skip_is_told_from_a_fail_fast_one(self, tmp_path, monkeypatch):
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        github.configure("github")

        github.write_summary(
            {
                "pkg-a": {
                    "3.12": TestResult("3.12", ending=Ending.FAILED, return_code=1),
                    "3.13": TestResult("3.13", ending=Ending.SKIPPED, return_code=-2),
                },
                "pkg-b": {"3.13": deadline_skipped("3.13")},
            },
            single=False,
            coverage={},
            errors={},
            version_source=None,
            wall_clock_time=3.0,
        )

        text = summary.read_text()
        assert "| pkg-a | 3.13 | ⏭️ skipped (fail-fast) | – |" in text
        assert "| pkg-b | 3.13 | ❌ not started (deadline passed) | – |" in text

    def test_the_deadline_in_the_status_column(self, tmp_path, monkeypatch):
        """A stop at the deadline says so rather than "exit -1", and a version
        allowed to fail says it was allowed."""
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        github.configure("github")
        allowed = deadline_skipped("3.15")
        allowed.allowed_failure = True

        github.write_summary(
            {
                "pkg-a": {
                    "3.13": TestResult(
                        "3.13", ending=Ending.FAILED, cause=Cause.DEADLINE, return_code=-1
                    ),
                    "3.14": TestResult(
                        "3.14",
                        ending=Ending.FAILED,
                        cause=Cause.DEADLINE,
                        return_code=-1,
                        allowed_failure=True,
                    ),
                    "3.15": allowed,
                }
            },
            single=True,
            coverage={},
            errors={},
            version_source=None,
            wall_clock_time=3.0,
        )

        text = summary.read_text()
        assert "| 3.13 | ❌ failed (stopped at the deadline) | – |" in text
        assert "| 3.14 | ⚠️ failed, allowed (stopped at the deadline) | – |" in text
        assert "| 3.15 | ⚠️ not started, allowed (deadline passed) | – |" in text

    def test_a_uv_too_old_is_told_from_a_setup_failure(self, tmp_path, monkeypatch):
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        github.configure("github")

        github.write_summary(
            {
                "pkg-a": {
                    "3.13": TestResult("3.13", ending=Ending.SETUP_FAILED, return_code=2),
                    "3.16": TestResult(
                        "3.16",
                        ending=Ending.SETUP_FAILED,
                        cause=Cause.UV_OUTDATED,
                        return_code=2,
                        error="Setup failed: uv 0.13.4 has no download for Python 3.16\nmore",
                    ),
                }
            },
            single=False,
            coverage={},
            errors={},
            version_source=None,
            wall_clock_time=3.0,
        )

        text = summary.read_text()
        assert "| pkg-a | 3.13 | ❌ setup failed | – |" in text
        assert "| pkg-a | 3.16 | ❌ setup failed (uv too old for this Python) | – |" in text

    def test_no_file_no_summary(self, tmp_path, monkeypatch):
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        github.configure("github")

        github.write_summary(
            {}, single=True, coverage={}, errors={}, version_source=None, wall_clock_time=0
        )


class TestTheRunWritesThem:
    def test_a_failing_run_on_github_actions(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.11"\n'
        )
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

        def fake_run(self, options=None, on_status_change=None):
            return {"3.12": TestResult("3.12", ending=Ending.FAILED, return_code=1, duration=2.0)}

        with (
            patch("testudos.runner.TestRunner.run", fake_run),
        ):
            result = runner.invoke(app, ["run", str(tmp_path), "-p", "3.12"])

        assert result.exit_code == 1
        assert "::error title=Python 3.12 failed::exit code 1 after 2.0s" in result.stdout
        assert "| 3.12 | ❌ failed (exit 1) | 2.0s |" in summary.read_text()

    @pytest.mark.parametrize("allowed", [False, True])
    def test_a_version_the_deadline_kept_from_starting(self, tmp_path, monkeypatch, allowed):
        """Named on the checks page: an error that fails the run, or a warning
        for a version allowed to fail, which leaves the run passing."""
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.11"\n'
        )
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        not_started = deadline_skipped("3.13")
        not_started.allowed_failure = allowed

        def fake_run(self, options=None, on_status_change=None):
            return {
                "3.12": TestResult("3.12", ending=Ending.PASSED, return_code=0),
                "3.13": not_started,
            }

        with (
            patch("testudos.runner.TestRunner.run", fake_run),
        ):
            result = runner.invoke(
                app, ["run", str(tmp_path), "-p", "3.12", "-p", "3.13", "--deadline", "50m"]
            )

        level = "warning" if allowed else "error"
        assert result.exit_code == (0 if allowed else 1)
        assert f"::{level} title=Not started%3A the run's deadline passed" in result.stdout
        assert ("::error" in result.stdout) is not allowed

    def test_an_unknown_ci_format_is_a_usage_error(self, tmp_path):
        result = runner.invoke(app, ["run", str(tmp_path), "--ci-format", "gitlab"])

        assert result.exit_code == 4


def test_module_is_stdlib_and_core_only():
    """No HTTP, no token: GitHub reads plain text."""
    source = Path(github.__file__).read_text()
    assert "import httpx" not in source and "urllib" not in source


class TestJsonStaysJsonOnGitHub:
    """--format json on a runner: commands go to stderr, stdout is the document."""

    def test_annotations_do_not_corrupt_the_document(self, tmp_path, monkeypatch):
        import json

        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.11"\n'
        )
        monkeypatch.setenv("GITHUB_ACTIONS", "true")

        def fake_run(self, options=None, on_status_change=None):
            return {"3.12": TestResult("3.12", ending=Ending.FAILED, return_code=1, duration=2.0)}

        with (
            patch("testudos.runner.TestRunner.run", fake_run),
        ):
            result = runner.invoke(app, ["run", str(tmp_path), "-p", "3.12", "--format", "json"])

        assert json.loads(result.stdout)["success"] is False
        assert "::error title=Python 3.12 failed::" in result.stderr


def _report(path: Path, cases: list[tuple[str, str, str | None]]) -> str:
    """A JUnit report shaped like pytest's: (classname, name, failing frame or None)."""
    body = []
    for classname, name, frame in cases:
        if frame is None:
            body.append(f'<testcase classname="{classname}" name="{name}" time="0.1"/>')
        else:
            body.append(
                f'<testcase classname="{classname}" name="{name}" time="0.1">'
                f'<failure message="AssertionError: nope&#10;assert 1 == 2">'
                f"    def {name}(self):\n&gt;       helper(1)\n\n{frame}: \n"
                "_ _ _ _\n\n    def helper(v):\n&gt;       assert v == 2\n"
                "E       AssertionError: nope\n\ntests/helpers.py:4: AssertionError"
                "</failure></testcase>"
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests">'
        f'<testsuite name="python-x">{"".join(body)}</testsuite></testsuites>'
    )
    return str(path)


class TestFailedTests:
    """Failures are annotated test by test, merged across versions (#263)."""

    def _results(self, tmp_path):
        a = _report(
            tmp_path / "pkg" / "3.12.xml",
            [
                ("tests.test_x.TestThing", "test_both", "tests/test_x.py:8"),
                ("tests.test_x", "test_one", "tests/test_x.py:20"),
            ],
        )
        b = _report(
            tmp_path / "pkg" / "3.13.xml",
            [
                ("tests.test_x.TestThing", "test_both", "tests/test_x.py:8"),
                ("tests.test_x", "test_one", None),
            ],
        )
        return {
            "3.12": TestResult("3.12", ending=Ending.FAILED, return_code=1, junit_xml=a),
            "3.13": TestResult("3.13", ending=Ending.FAILED, return_code=1, junit_xml=b),
        }

    def test_they_are_merged_across_versions(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
        failed = github.failed_tests(
            {"pkg": (tmp_path / "pkg", self._results(tmp_path))}, single=True
        )

        assert [(t.name, t.failed_on, t.passed_on) for t in failed] == [
            ("test_both", ["3.12", "3.13"], []),
            ("test_one", ["3.12"], ["3.13"]),
        ]

    def test_the_location_is_the_tests_own_frame_relative_to_the_repo(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
        failed = github.failed_tests(
            {"pkg": (tmp_path / "pkg", self._results(tmp_path))}, single=True
        )

        assert (failed[0].file, failed[0].line) == ("pkg/tests/test_x.py", 8)
        assert failed[0].message == "AssertionError: nope"

    def test_a_testudos_report_stands_for_no_test(self, tmp_path):
        report = tmp_path / "3.12.xml"
        report.write_text(
            '<testsuites><testsuite name="python-3.12">'
            '<testcase classname="python-3.12" name="setup"><failure message="x"/></testcase>'
            "</testsuite></testsuites>"
        )
        results = {
            "3.12": TestResult("3.12", ending=Ending.FAILED, return_code=1, junit_xml=str(report))
        }

        assert github.failed_tests({"p": (tmp_path, results)}, single=True) == []

    def test_an_annotation_lands_on_the_line(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
        github.configure("github")
        failed = github.failed_tests(
            {"pkg": (tmp_path / "pkg", self._results(tmp_path))}, single=True
        )

        github.annotate_failed_tests(failed)

        first = capsys.readouterr().out.splitlines()[0]
        assert first == (
            "::error title=tests.test_x.TestThing%3A%3Atest_both -- fails on 3.12%2C 3.13,"
            "file=pkg/tests/test_x.py,line=8::AssertionError: nope"
        )

    def test_the_limit_is_respected_and_the_rest_counted(self, capsys):
        github.configure("github")
        github.annotate("error", "Python 3.11 failed", "exit code 1")  # one already spent
        failed = [
            github.FailedTest(None, "tests.t", f"test_{i}", "boom", failed_on=["3.12"])
            for i in range(12)
        ]

        github.annotate_failed_tests(failed)

        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == github.ERROR_ANNOTATION_LIMIT
        assert "4 more failing tests" in lines[-1]

    def test_an_explained_version_gets_no_annotation_of_its_own(self, capsys):
        github.configure("github")
        results = {
            "3.12": TestResult("3.12", ending=Ending.FAILED, return_code=1),
            "3.13": TestResult("3.13", ending=Ending.SETUP_FAILED, return_code=1),
        }

        github.annotate_results(results, explained={"3.12"})

        out = capsys.readouterr().out
        assert "3.12" not in out and "Python 3.13%3A setup failed" in out

    def test_the_summary_has_a_grid(self, tmp_path, monkeypatch):
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        github.configure("github")
        results = self._results(tmp_path)
        failed = github.failed_tests({"pkg": (tmp_path / "pkg", results)}, single=True)

        github.write_summary(
            {"pkg": results},
            single=True,
            coverage={},
            errors={},
            version_source=None,
            wall_clock_time=1.0,
            failed=failed,
        )

        text = summary.read_text()
        assert "### Failing tests" in text
        assert "| `tests.test_x::test_one` | ❌ | ✅ |" in text


class TestReplayedOutputIsReadVerbatim:
    """Test output cannot issue workflow commands (#264)."""

    def test_a_block_is_fenced_by_a_random_token(self, capsys):
        github.configure("github")

        with github.verbatim():
            print("::error::pwned")
            print("::endgroup::")

        lines = capsys.readouterr().out.splitlines()
        assert lines[0].startswith("::stop-commands::")
        token = lines[0].removeprefix("::stop-commands::")
        assert len(token) == 32
        assert lines[-1] == f"::{token}::"

    def test_tokens_differ(self):
        github.configure("github")
        first, second = github.start_verbatim(), github.start_verbatim()
        assert first != second

    def test_nothing_is_written_when_off(self, capsys):
        github.configure("none")

        with github.verbatim():
            pass

        assert capsys.readouterr().out == ""

    def test_an_interrupted_block_is_ended(self, capsys):
        github.configure("github")
        token = github.start_verbatim()

        github.end_open_verbatim()
        github.end_open_verbatim()  # once only

        assert capsys.readouterr().out.splitlines()[1:] == [f"::{token}::"]

    def test_an_interrupted_group_is_ended_after_its_block(self, capsys):
        """Left open, the group folds the report; inside the block its end is text (#464)."""
        github.configure("github")
        github.start_group("Python 3.12")
        token = github.start_verbatim()

        github.end_open_blocks()
        github.end_open_blocks()  # once only

        assert capsys.readouterr().out.splitlines()[2:] == [f"::{token}::", "::endgroup::"]

    def test_a_group_already_ended_is_not_ended_again(self, capsys):
        github.configure("github")
        github.start_group("Python 3.12")
        github.end_group()

        github.end_open_blocks()

        assert capsys.readouterr().out == "::group::Python 3.12\n::endgroup::\n"

    def test_failed_output_is_replayed_inside_the_fence(self):
        """The CLI's failed-output section wraps what the suite printed."""
        github.configure("github")
        result = TestResult("3.12", ending=Ending.FAILED, return_code=1, output="::error::pwned\n")
        workspace = WorkspaceResult(
            package_results={
                "p": PackageResult(package=PackageSpec(path=Path.cwd()), results={"3.12": result})
            }
        )
        plan = RunPlan(versions=["3.12"], working_dir=Path.cwd(), parallel=True)

        buffer = StringIO()
        with (
            patch.object(ui, "console", Console(file=buffer, force_terminal=False)),
            patch("sys.stdout", buffer),
        ):
            _show_failed_output(workspace, plan, RunOptions())

        out = buffer.getvalue().splitlines()
        start = next(i for i, line in enumerate(out) if line.startswith("::stop-commands::"))
        token = out[start].removeprefix("::stop-commands::")
        assert start < out.index("::error::pwned") < out.index(f"::{token}::")


class TestTheSummaryFitsGitHubsLimit:
    """GitHub drops a step summary over 1 MiB entirely (#313)."""

    @staticmethod
    def _write(summary, failed):
        from testudos.executor import TestResult

        github.configure("github")
        github.write_summary(
            {
                "pkg": {
                    "3.12": TestResult("3.12", ending=Ending.FAILED, return_code=1, duration=1.0)
                }
            },
            single=True,
            coverage={},
            errors={},
            version_source=None,
            wall_clock_time=1.0,
            failed=failed,
        )
        return summary.read_text()

    @staticmethod
    def _failures(count):
        return [
            github.FailedTest(
                None, "tests.test_" + "x" * 150, f"test_{i}", "boom", failed_on=["3.12"]
            )
            for i in range(count)
        ]

    def test_thousands_of_failures_are_cut_to_fit(self, tmp_path, monkeypatch):
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

        text = self._write(summary, self._failures(20_000))

        size = len(text.encode())
        assert size <= github.SUMMARY_LIMIT - github.SUMMARY_MARGIN
        assert "| Python | Status | Duration |" in text, "the results table is kept"
        assert "### Failing tests" in text and "test_0`" in text, "the first failures are kept"
        assert "more failing tests: see the JUnit reports" in text

    def test_what_earlier_steps_wrote_counts(self, tmp_path, monkeypatch):
        summary = tmp_path / "summary.md"
        summary.write_text("x" * (github.SUMMARY_LIMIT - github.SUMMARY_MARGIN - 4000))
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

        self._write(summary, self._failures(200))

        assert summary.stat().st_size <= github.SUMMARY_LIMIT - github.SUMMARY_MARGIN

    def test_a_small_summary_is_untouched(self, tmp_path, monkeypatch):
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

        text = self._write(summary, self._failures(30))

        assert "more failing tests" not in text and "was cut" not in text
        assert "<details><summary>5 more</summary>" in text


class TestStateIsPerCommand:
    """Two commands in one process do not share GitHub output state (#310)."""

    def test_a_configure_in_another_context_does_not_leak(self):
        import contextvars

        github.configure("none")

        def other() -> bool:
            github.configure("github")
            github.annotate("error", "t", "m")
            return github.enabled()

        assert contextvars.copy_context().run(other) is True
        assert github.enabled() is False

    def test_configure_starts_the_annotation_count_afresh(self, capsys):
        github.configure("github")
        for i in range(github.ERROR_ANNOTATION_LIMIT):
            github.annotate("error", "t", f"m{i}")
        github.configure("github")
        github.annotate("error", "t", "fresh")

        assert "fresh" in capsys.readouterr().out
