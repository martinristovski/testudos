"""Tests for CLI interface."""

import json
import re
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from testudos import ui
from testudos.cli import app
from testudos.config import TestudosConfig
from testudos.coverage import CoverageResult, CoverageSummary
from testudos.executor import TestResult, TestStatus
from testudos.output import SCHEMA_VERSION
from testudos.plan import RunPlan
from testudos.runner import TestRunner
from testudos.versions import (
    FetchError,
    SupportedVersion,
    VersionResolution,
    VersionResolutionError,
    VersionSource,
)
from testudos.workspace import ChangeImpact


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from text."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


runner = CliRunner()


@pytest.fixture
def temp_project(tmp_path):
    """Create a temporary project directory with pyproject.toml."""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """[project]
name = "test-package"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
test-command = "pytest"
"""
    )
    # Real code to measure: a coverage run with no source to point at is an
    # error, so a project fixture used by --coverage tests needs one.
    package = tmp_path / "src" / "test_package"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    return tmp_path


@pytest.fixture
def mock_runner():
    """Create a mock TestRunner."""
    mock = MagicMock(spec=TestRunner)
    mock.versions = ["3.11", "3.12"]
    mock.config = TestudosConfig()

    # Build the plan the way the real runner does rather than returning a
    # fixed one. cli.py reads the plan to decide what to display, so a mock
    # plan that ignored the options could disagree with from_options and hide
    # exactly the merge bugs these tests exist to catch.
    def _plan(options):
        return RunPlan.from_options(
            versions=mock.versions,
            working_dir=Path("."),
            config=mock.config,
            options=options,
        )

    mock.plan.side_effect = _plan
    # A property on the spec would otherwise hand back a MagicMock, which the
    # JSON payload cannot serialise.
    mock.version_source = None
    mock.untested_floor_warning = None
    mock.untested_admitted = []
    return mock


class TestRunCommand:
    """Tests for the run command."""

    def test_run_sequential_success(self, temp_project, mock_runner):
        """Test successful sequential test run."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
            "3.12": TestResult(version="3.12", success=True, return_code=0, duration=1.0),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

            assert result.exit_code == 0
            assert "3.11" in result.stdout
            assert "3.12" in result.stdout

    def test_run_sequential_failure(self, temp_project, mock_runner):
        """Test sequential run with test failure."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
            "3.12": TestResult(version="3.12", success=False, return_code=1, duration=1.0),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

            assert result.exit_code == 1
            assert "3.11" in result.stdout
            assert "3.12" in result.stdout

    def test_run_sequential_shows_progress(self, temp_project, mock_runner):
        """Test that sequential mode prints per-version progress via the status callback."""
        results = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
            "3.12": TestResult(version="3.12", success=False, return_code=1, duration=2.0),
        }

        def fake_run(options, on_status_change=None):
            from testudos.executor import TestStatus

            for version, result in results.items():
                if on_status_change:
                    on_status_change(version, TestStatus.RUNNING, None)
                    status = TestStatus.PASSED if result.success else TestStatus.FAILED
                    on_status_change(version, status, result)
            return results

        mock_runner.run.side_effect = fake_run

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

        output = strip_ansi(result.stdout)
        assert "Testing Python 3.11..." in output
        assert "Testing Python 3.12..." in output
        assert "Passed" in output
        assert "Failed" in output
        assert "1/2 completed" in output
        assert "2/2 completed" in output

    def test_a_fail_fast_skip_is_not_announced_as_a_failure(self, temp_project, mock_runner):
        """Regression: a skipped result is not a success, so it printed "Failed"."""
        from testudos.executor import TestStatus

        failed = TestResult(version="3.11", success=False, return_code=1, duration=1.0)
        skipped = TestResult(
            version="3.12", success=False, return_code=-2, skipped=True, error="Skipped"
        )

        def fake_run(options, on_status_change=None):
            on_status_change("3.11", TestStatus.RUNNING, None)
            on_status_change("3.11", TestStatus.FAILED, failed)
            on_status_change("3.12", TestStatus.SKIPPED, skipped)
            return {"3.11": failed, "3.12": skipped}

        mock_runner.run.side_effect = fake_run

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

        output = strip_ansi(result.stdout)
        assert output.count("✗ Failed") == 1
        assert "- Skipped  (2/2 completed)" in output

    def test_run_sequential_quiet_hides_header(self, temp_project, mock_runner):
        """Test that --quiet suppresses the "Testing Python X..." header lines."""
        results = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }

        def fake_run(options, on_status_change=None):
            from testudos.executor import TestStatus

            if on_status_change:
                on_status_change("3.11", TestStatus.RUNNING, None)
                on_status_change("3.11", TestStatus.PASSED, results["3.11"])
            return results

        mock_runner.run.side_effect = fake_run
        mock_runner.versions = ["3.11"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--quiet"])

        output = strip_ansi(result.stdout)
        assert "Testing Python 3.11..." not in output
        assert "Passed" in output

    def test_run_parallel_success(self, temp_project, mock_runner):
        """Test successful parallel test run."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch("testudos.multi_cli._run_parallel_with_display") as mock_run,
        ):
            mock_run.return_value = {
                "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
                "3.12": TestResult(version="3.12", success=True, return_code=0, duration=1.0),
            }

            result = runner.invoke(app, ["run", str(temp_project), "--parallel"])

            assert result.exit_code == 0
            mock_run.assert_called_once()

    def test_run_parallel_with_jobs(self, temp_project, mock_runner):
        """Test parallel run with custom job count."""
        mock_runner.config.max_jobs = None

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch("testudos.multi_cli._run_parallel_with_display") as mock_run,
        ):
            mock_run.return_value = {
                "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
                "3.12": TestResult(version="3.12", success=True, return_code=0, duration=1.0),
            }

            result = runner.invoke(app, ["run", str(temp_project), "-P", "-j", "2"])

            assert result.exit_code == 0

    def test_run_verbose(self, temp_project, mock_runner):
        """Test verbose output."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        mock_runner.versions = ["3.11"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--verbose"])

            assert result.exit_code == 0
            # Verbose should show test command
            assert "Test command:" in result.stdout or "pytest" in result.stdout

    def test_run_verbose_shows_failed_output(self, temp_project, mock_runner):
        """Test verbose mode shows output for failed tests in parallel mode."""
        mock_runner.versions = ["3.11"]
        mock_runner.config.parallel = False

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch("testudos.multi_cli._run_parallel_with_display") as mock_run,
        ):
            mock_run.return_value = {
                "3.11": TestResult(
                    version="3.11",
                    success=False,
                    return_code=1,
                    duration=1.0,
                    output="test output",
                    error="test error",
                ),
            }

            result = runner.invoke(app, ["run", str(temp_project), "-P", "-v"])

            assert result.exit_code == 1
            # Should show failed output in verbose mode
            assert "Failed test output:" in result.stdout

    def test_failed_output_is_printed_as_text_not_markup(self, temp_project, mock_runner):
        """Regression: captured output went through Rich markup.

        pytest's parametrize ids are bracketed, so `[param1]` vanished as an
        unknown style tag and `[/tmp/x]` raised a MarkupError after the run.
        """
        mock_runner.versions = ["3.11"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch("testudos.multi_cli._run_parallel_with_display") as mock_run,
        ):
            mock_run.return_value = {
                "3.11": TestResult(
                    version="3.11",
                    success=False,
                    return_code=1,
                    output="FAILED test_a[param1] - assert",
                    error="FAILED test_b[/tmp/x] - assert",
                ),
            }

            result = runner.invoke(app, ["run", str(temp_project), "-P"])

        assert result.exit_code == 1
        assert result.exception is None or isinstance(result.exception, SystemExit)
        output = strip_ansi(result.stdout)
        assert "test_a[param1]" in output
        assert "test_b[/tmp/x]" in output

    def test_dry_run_shows_a_bracketed_extra(self, temp_project):
        """Regression: `--with 'pkg[extra]'` was printed as `--with 'pkg'`."""
        result = runner.invoke(
            app,
            [
                "run",
                str(temp_project),
                "--dry-run",
                "--python",
                "3.12",
                "--with",
                "pytest-foo[bar]",
            ],
        )

        assert result.exit_code == 0
        assert "--with 'pytest-foo[bar]'" in strip_ansi(result.stdout)

    def test_an_unknown_coverage_report_format_fails_before_anything_runs(
        self, temp_project, mock_runner
    ):
        """Regression: it was only read once reporting began, after the suite."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(
                app, ["run", str(temp_project), "--coverage", "--coverage-report", "htlm"]
            )

        assert result.exit_code == 4
        assert "Invalid --coverage-report format: htlm" in strip_ansi(result.stderr)
        mock_runner.run.assert_not_called()

    def test_an_unknown_coverage_report_format_is_a_json_error_too(self, temp_project):
        result = runner.invoke(
            app, ["run", str(temp_project), "--format", "json", "--coverage-report", "htlm"]
        )

        assert result.exit_code == 4
        payload = json.loads(result.stdout)
        assert payload["success"] is False
        assert "htlm" in payload["error"]

    def test_dry_run_table_shows_bracketed_test_args(self, temp_project):
        """A table cell is markup too: `[param1]` vanished from Test args."""
        pyproject = temp_project / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text() + 'test-args = ["tests/test_x.py::test_a[param1]"]\n'
        )

        result = runner.invoke(app, ["run", str(temp_project), "--dry-run", "--python", "3.12"])

        assert result.exit_code == 0
        assert strip_ansi(result.stdout).count("test_a[param1]") == 2  # table and command

    def test_run_specific_python_version(self, temp_project):
        """Test running with specific Python version."""
        mock_runner = MagicMock(spec=TestRunner)
        mock_runner.untested_floor_warning = None
        mock_runner.versions = ["3.12"]
        mock_runner.config = TestudosConfig()
        mock_runner.plan.return_value = RunPlan(
            versions=["3.12"],
            test_command="pytest",
            test_args=[],
            working_dir=Path("."),
            parallel=False,
            max_jobs=None,
        )
        mock_runner.run.return_value = {
            "3.12": TestResult(version="3.12", success=True, return_code=0, duration=1.0),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner) as mock_class,
        ):
            result = runner.invoke(app, ["run", str(temp_project), "-p", "3.12"])

            assert result.exit_code == 0
            # Check that explicit versions were passed to TestRunner
            call_kwargs = mock_class.call_args.kwargs
            assert call_kwargs.get("explicit_versions") == ["3.12"]

    def test_run_offline_flag(self, temp_project, mock_runner):
        """Test that --offline is passed through to TestRunner."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner) as mock_class,
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--offline"])

            assert result.exit_code == 0
            assert "Offline mode" in strip_ansi(result.stdout)
            call_kwargs = mock_class.call_args.kwargs
            assert call_kwargs.get("offline") is True

    def test_run_offline_env_var(self, temp_project, mock_runner):
        """Test that TESTUDOS_OFFLINE env var enables offline mode."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner) as mock_class,
            patch.dict("os.environ", {"TESTUDOS_OFFLINE": "1"}),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

            assert result.exit_code == 0
            call_kwargs = mock_class.call_args.kwargs
            assert call_kwargs.get("offline") is True

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            # Enabling
            ("1", True),
            ("true", True),
            ("TRUE", True),
            ("yes", True),
            ("on", True),
            # Disabling. "no" and "off" used to ENABLE offline mode: anything
            # outside a three-item deny-list counted as yes, so a user
            # overriding an inherited TESTUDOS_OFFLINE got the opposite of
            # what they asked for, silently.
            ("no", False),
            ("NO", False),
            ("off", False),
            ("false", False),
            ("False", False),
            ("0", False),
            ("", False),
            ("  no  ", False),
        ],
    )
    def test_offline_env_var_values(self, temp_project, mock_runner, value, expected):
        """TESTUDOS_OFFLINE means what it says, in either direction."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner) as mock_class,
            patch.dict("os.environ", {"TESTUDOS_OFFLINE": value}),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

        assert result.exit_code == 0
        assert mock_class.call_args.kwargs.get("offline") is expected

    def test_offline_flag_wins_over_a_disabling_env_var(self, temp_project, mock_runner):
        """--offline is an explicit request; the environment cannot veto it."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner) as mock_class,
            patch.dict("os.environ", {"TESTUDOS_OFFLINE": "no"}),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--offline"])

        assert result.exit_code == 0
        assert mock_class.call_args.kwargs.get("offline") is True

    def test_run_multiple_python_versions(self, temp_project):
        """Test running with multiple specific Python versions."""
        mock_runner = MagicMock(spec=TestRunner)
        mock_runner.untested_floor_warning = None
        mock_runner.versions = ["3.11", "3.12"]
        mock_runner.config = TestudosConfig()
        mock_runner.plan.return_value = RunPlan(
            versions=["3.11", "3.12"],
            test_command="pytest",
            test_args=[],
            working_dir=Path("."),
            parallel=False,
            max_jobs=None,
        )
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
            "3.12": TestResult(version="3.12", success=True, return_code=0, duration=1.0),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "-p", "3.11", "-p", "3.12"])

            assert result.exit_code == 0

    def test_run_uv_not_available(self, temp_project):
        """Test error when uv is not available."""
        with patch("testudos.cli.check_uv_available", return_value=False):
            result = runner.invoke(app, ["run", str(temp_project)])

            assert result.exit_code == 3
            assert "uv not found" in result.stderr

    def test_run_warns_without_process_groups(self, temp_project):
        """Off Linux and macOS, a timeout cannot take the test process down (#226)."""
        with (
            patch("testudos.cli.HAVE_PROCESS_GROUPS", False),
            patch("testudos.cli.check_uv_available", return_value=False),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

        assert "testudos supports Linux and macOS" in strip_ansi(result.stderr)

    def test_run_does_not_warn_with_process_groups(self, temp_project):
        with patch("testudos.cli.check_uv_available", return_value=False):
            result = runner.invoke(app, ["run", str(temp_project)])

        assert "supports Linux and macOS" not in strip_ansi(result.stderr)

    def test_run_version_resolution_error(self, temp_project):
        """Test error during version resolution."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch(
                "testudos.multi_runner.TestRunner",
                side_effect=VersionResolutionError("No compatible versions"),
            ),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

            assert result.exit_code == 4
            assert "No compatible versions" in result.stderr

    def test_run_no_versions_to_test(self, temp_project):
        """Test error when no versions to test."""
        mock_runner = MagicMock(spec=TestRunner)
        mock_runner.untested_floor_warning = None
        mock_runner.versions = []
        mock_runner.config = TestudosConfig()

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

            assert result.exit_code == 4
            assert "No Python versions to test" in result.stderr

    def test_run_fail_fast(self, temp_project, mock_runner):
        """Test fail-fast flag."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        mock_runner.versions = ["3.11"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--fail-fast"])

            assert result.exit_code == 0

    def test_run_no_fail_fast(self, temp_project, mock_runner):
        """Test no-fail-fast flag."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        mock_runner.versions = ["3.11"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--no-fail-fast"])

            assert result.exit_code == 0

    def test_run_json_format_success(self, temp_project, mock_runner):
        """Test --format json outputs valid JSON with results on success."""
        import json

        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.5),
            "3.12": TestResult(version="3.12", success=True, return_code=0, duration=2.0),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--format", "json"])

        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["success"] is True
        assert payload["versions_tested"] == ["3.11", "3.12"]
        assert payload["results"]["3.11"]["success"] is True
        assert payload["results"]["3.11"]["duration"] == 1.5
        assert payload["summary"]["passed"] == 2
        assert payload["summary"]["failed"] == 0
        assert payload["summary"]["total"] == 2
        assert isinstance(payload["summary"]["duration"], float)

    def test_run_json_format_failure_includes_output(self, temp_project, mock_runner):
        """Test --format json includes captured output/error and exits non-zero on failure."""
        import json

        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
            "3.13": TestResult(
                version="3.13",
                success=False,
                return_code=1,
                duration=1.8,
                output="some output",
                error="some error",
            ),
        }
        mock_runner.versions = ["3.11", "3.13"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--format", "json"])

        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["success"] is False
        assert payload["results"]["3.13"]["output"] == "some output"
        assert payload["results"]["3.13"]["error"] == "some error"
        assert payload["summary"]["failed"] == 1

    def test_run_json_format_no_rich_output(self, temp_project, mock_runner):
        """Test --format json suppresses Rich text so stdout is pure JSON."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        mock_runner.versions = ["3.11"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--format", "json"])

        assert "Testing Python versions" not in result.stdout
        assert "Summary:" not in result.stdout

    def test_run_json_format_writes_to_output_file(self, temp_project, mock_runner, tmp_path):
        """Test --format json --output writes JSON to a file instead of stdout."""
        import json

        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        mock_runner.versions = ["3.11"]
        output_file = tmp_path / "results.json"

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(
                app,
                ["run", str(temp_project), "--format", "json", "--output", str(output_file)],
            )

        assert result.exit_code == 0
        assert output_file.exists()
        payload = json.loads(output_file.read_text())
        assert payload["success"] is True
        # With the document in a file, the terminal -- the CI log -- still
        # gets the human-readable run (#207).
        assert "Test Results" in strip_ansi(result.stdout)
        assert "Summary: 1/1 passed" in strip_ansi(result.stdout)

    def test_output_file_run_shows_failed_output(self, temp_project, mock_runner, tmp_path):
        """A sequential run captures for the JSON, so failures are shown after it."""
        mock_runner.run.return_value = {
            "3.11": TestResult(
                version="3.11", success=False, return_code=1, output="assert 1 == 2"
            ),
        }
        mock_runner.versions = ["3.11"]
        output_file = tmp_path / "results.json"

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(
                app,
                ["run", str(temp_project), "--format", "json", "--output", str(output_file)],
            )

        assert result.exit_code == 1
        assert "assert 1 == 2" in strip_ansi(result.stdout)
        assert json.loads(output_file.read_text())["success"] is False

    def test_json_to_stdout_prints_only_the_document(self, temp_project, mock_runner):
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        mock_runner.versions = ["3.11"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--format", "json"])

        assert json.loads(result.stdout)["success"] is True

    def test_run_invalid_format(self, temp_project, mock_runner):
        """Test an invalid --format value is rejected."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--format", "yaml"])

        assert result.exit_code == 4
        assert "Invalid --format" in result.stderr

    def test_run_output_without_json_format_rejected(self, temp_project, mock_runner):
        """Test --output without --format json is rejected."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--output", "results.json"])

        assert result.exit_code == 4
        assert "--output is only supported with --format json" in result.stderr

    def test_run_json_format_supports_multi_package(self, tmp_path):
        """--format json covers multi-package runs (#58): one entry per package."""
        import json

        from testudos.workspace import PackageResult, PackageSpec, WorkspaceResult

        packages = []
        for name in ("pkg-a", "pkg-b"):
            pkg = tmp_path / name
            pkg.mkdir()
            (pkg / "pyproject.toml").write_text(
                f"""[project]
name = "{name}"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
"""
            )
            packages.append(pkg)

        workspace_result = WorkspaceResult(
            package_results={
                pkg.name: PackageResult(
                    package=PackageSpec(path=pkg),
                    results={
                        "3.11": TestResult(
                            version="3.11", success=True, return_code=0, duration=1.0
                        )
                    },
                )
                for pkg in packages
            }
        )

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch(
                "testudos.multi_runner.MultiPackageRunner.run_all",
                return_value=workspace_result,
            ),
        ):
            result = runner.invoke(
                app,
                ["run", str(packages[0]), "--package", str(packages[1]), "--format", "json"],
            )

        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["success"] is True
        assert set(payload["packages"]) == {"pkg-a", "pkg-b"}
        assert payload["packages"]["pkg-a"]["versions_tested"] == ["3.11"]
        assert payload["packages"]["pkg-a"]["results"]["3.11"]["success"] is True
        assert payload["summary"]["total_packages"] == 2
        assert payload["summary"]["passed_packages"] == 2

    def test_run_json_format_supports_coverage(self, temp_project, mock_runner):
        """--format json covers coverage data too (#58): a coverage block, no rejection."""
        import json

        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        mock_runner.versions = ["3.11"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch(
                "testudos.coverage_cli.handle_coverage_reporting_async",
                return_value=CoverageResult(
                    success=True,
                    summary=CoverageSummary(
                        covered_lines=80, total_lines=100, percent_covered=80.0
                    ),
                ),
            ) as mock_report,
        ):
            result = runner.invoke(
                app, ["run", str(temp_project), "--format", "json", "--coverage"]
            )

        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["coverage"]["passed"] is True
        assert payload["coverage"]["percent_covered"] == 80.0
        mock_report.assert_called_once()
        assert mock_report.call_args.kwargs["quiet"] is True

    def test_run_json_format_dry_run(self, temp_project, mock_runner):
        """Test --format json --dry-run outputs a JSON plan instead of a Rich table."""
        import json

        with patch("testudos.multi_runner.TestRunner", return_value=mock_runner):
            result = runner.invoke(app, ["run", str(temp_project), "--dry-run", "--format", "json"])

        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["dry_run"] is True
        assert payload["versions"] == ["3.11", "3.12"]
        assert "Dry run mode" not in result.stdout

    def test_run_dry_run(self, temp_project, mock_runner):
        """Test dry-run mode."""
        with patch("testudos.multi_runner.TestRunner", return_value=mock_runner):
            result = runner.invoke(app, ["run", str(temp_project), "--dry-run"])

            assert result.exit_code == 0
            assert "Dry run mode" in result.stdout
            assert "Test Plan" in result.stdout
            assert "Commands that would be executed" in result.stdout


class TestJobsWithoutParallel:
    """--jobs is read only on the parallel path, so alone it does nothing.

    Its help text promised "maximum number of parallel jobs" without saying
    it needs parallel mode, and a sequential run accepted it in silence.
    """

    def _dry_run(self, project, *args):
        result = runner.invoke(app, ["run", str(project), "--offline", "--dry-run", *args])
        assert result.exit_code == 0, result.stdout
        # Both streams: the plan goes to stdout, warnings to stderr.
        return strip_ansi(result.stdout + result.stderr).replace("\n", " ")

    def test_jobs_alone_warns(self, temp_project):
        assert "--jobs has no effect" in self._dry_run(temp_project, "--jobs", "4")

    def test_jobs_with_parallel_does_not_warn(self, temp_project):
        assert "--jobs has no effect" not in self._dry_run(
            temp_project, "--jobs", "4", "--parallel"
        )

    def test_no_jobs_does_not_warn(self, temp_project):
        assert "--jobs has no effect" not in self._dry_run(temp_project)

    def test_configured_parallelism_counts(self, tmp_path):
        """The plan decides, not the flag: config can turn parallelism on."""
        (tmp_path / "pyproject.toml").write_text(
            """[project]
name = "probe"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
parallel = true
"""
        )

        assert "--jobs has no effect" not in self._dry_run(tmp_path, "--jobs", "4")

    def test_no_parallel_over_configured_parallelism_warns(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            """[project]
name = "probe"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
parallel = true
"""
        )

        assert "--jobs has no effect" in self._dry_run(tmp_path, "--jobs", "4", "--no-parallel")

    def test_json_mode_stays_pure_json(self, temp_project):
        result = runner.invoke(
            app,
            [
                "run",
                str(temp_project),
                "--offline",
                "--dry-run",
                "--jobs",
                "4",
                "--format",
                "json",
            ],
        )

        assert result.exit_code == 0
        assert json.loads(result.stdout)["dry_run"] is True


class TestDryRunCommandsAreCopyable:
    """`--dry-run` exists to show the command that will actually run.

    Regression: commands went through the Rich console, which hard-wraps at
    the console width -- 80 whenever stdout is not a terminal. Redirected to
    a file or read from a CI log, a moderately long project path came back
    split mid-token, so the command shown would not run.
    """

    @staticmethod
    def _project(tmp_path, name="probe"):
        deep = tmp_path / ("d" * 60) / ("e" * 60) / "pkg"
        deep.mkdir(parents=True)
        (deep / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
            '\n[tool.testudos]\npython-versions = ["3.11"]\n'
        )
        return deep

    @staticmethod
    def _command_lines(output):
        return [line.strip() for line in output.splitlines() if line.strip().startswith("$ ")]

    def test_a_single_package_command_is_one_line(self, tmp_path):
        project = self._project(tmp_path)

        result = runner.invoke(app, ["run", str(project), "--offline", "--dry-run"])

        assert result.exit_code == 0, result.stdout
        commands = self._command_lines(strip_ansi(result.stdout))
        assert commands
        for command in commands:
            assert str(project) in command

    def test_a_workspace_command_is_one_line(self, tmp_path):
        first = self._project(tmp_path / "one", name="one")
        second = self._project(tmp_path / "two", name="two")

        result = runner.invoke(
            app,
            ["run", str(first), "--package", str(second), "--offline", "--dry-run"],
        )

        assert result.exit_code == 0, result.stdout + result.stderr
        commands = self._command_lines(strip_ansi(result.stdout))
        assert len(commands) == 2
        assert any(str(first) in command for command in commands)
        assert any(str(second) in command for command in commands)


class TestInvalidRequiresPythonIsReported:
    """Both commands report it rather than raising through Typer."""

    @staticmethod
    def _project(tmp_path, requires_python):
        (tmp_path / "pyproject.toml").write_text(
            f'[project]\nname = "probe"\nversion = "0.1.0"\nrequires-python = {requires_python}\n'
        )
        return tmp_path

    def test_run_reports_it(self, tmp_path):
        project = self._project(tmp_path, '"^3.11"')

        result = runner.invoke(app, ["run", str(project), "--offline", "--dry-run"])

        assert result.exit_code == 4
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "Poetry" in strip_ansi(result.stderr)

    def test_versions_reports_it(self, tmp_path):
        project = self._project(tmp_path, '"3.11"')

        result = runner.invoke(app, ["versions", str(project), "--offline"])

        assert result.exit_code == 4
        assert "needs an operator" in strip_ansi(result.stderr).replace("\n", "")

    def test_a_non_string_reports_it(self, tmp_path):
        project = self._project(tmp_path, "3.11")

        result = runner.invoke(app, ["run", str(project), "--offline", "--dry-run"])

        assert result.exit_code == 4
        assert "must be a string" in strip_ansi(result.stderr).replace("\n", "")


class TestErrorsStayOffStdout:
    """`--format json` promises one parseable document on stdout.

    Regression: there was no stderr console at all, so every error path
    emitted wrapped, styled prose where a parser expected a document --
    `testudos run --format json | jq .` failed on every failure.
    """

    def test_a_resolution_failure_leaves_json_on_stdout(self, temp_project, mock_runner):
        mock_runner.versions = []
        type(mock_runner).versions = property(
            lambda self: (_ for _ in ()).throw(VersionResolutionError("no versions for you"))
        )

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--format", "json"])

        assert result.exit_code == 4
        payload = json.loads(result.stdout)
        assert payload["success"] is False
        assert "no versions for you" in payload["error"]
        assert "no versions for you" in strip_ansi(result.stderr)

    def test_text_mode_writes_nothing_to_stdout(self, temp_project, mock_runner):
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(
                app, ["run", str(temp_project), "--output", "plan.json", "--format", "text"]
            )

        assert result.exit_code == 4
        assert result.stdout == ""
        assert "--output is only supported" in strip_ansi(result.stderr)

    def test_the_error_document_can_go_to_a_file(self, temp_project, mock_runner, tmp_path):
        output = tmp_path / "result.json"
        type(mock_runner).versions = property(
            lambda self: (_ for _ in ()).throw(VersionResolutionError("nope"))
        )

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(
                app,
                ["run", str(temp_project), "--format", "json", "--output", str(output)],
            )

        assert result.exit_code == 4
        assert json.loads(output.read_text())["error"] == "nope"


class TestOutputPathFailures:
    """The run has already finished; a traceback here loses its results."""

    def test_a_missing_directory_is_created(self, temp_project, mock_runner, tmp_path):
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        output = tmp_path / "reports" / "results.json"

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(
                app, ["run", str(temp_project), "--format", "json", "--output", str(output)]
            )

        assert result.exit_code == 0
        assert output.exists()

    def test_an_unwritable_output_is_reported_not_raised(self, temp_project, mock_runner, tmp_path):
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        output = tmp_path / "results.json"
        output.mkdir()

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(
                app, ["run", str(temp_project), "--format", "json", "--output", str(output)]
            )

        assert result.exit_code == 3
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "Cannot write --output" in strip_ansi(result.stderr)

    def test_a_dry_run_output_failure_is_reported_too(self, temp_project, mock_runner, tmp_path):
        output = tmp_path / "plan.json"
        output.mkdir()

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(
                app,
                [
                    "run",
                    str(temp_project),
                    "--dry-run",
                    "--format",
                    "json",
                    "--output",
                    str(output),
                ],
            )

        assert result.exit_code == 3
        assert "Cannot write --output" in strip_ansi(result.stderr)


class TestColorFlagReachesAllOutput:
    """--color / --no-color must reach everything the CLI prints.

    Regression: cli.py did ``from testudos.ui import console``, binding the
    console object that existed at import time. ``configure_console()``
    rebinds the module global, so the flag reached only what ui.py printed;
    the dry-run table, the failed-test output and the live progress display
    kept the console they were given at import.
    """

    def test_cli_output_goes_through_the_module_console(
        self, temp_project, mock_runner, monkeypatch
    ):
        """cli.py resolves ui.console at print time, not at import time."""
        buffer = StringIO()

        with (
            # The app callback rebinds ui.console on every invocation; hold
            # it still so the capture console is the one that is in place.
            patch("testudos.cli.configure_console"),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            monkeypatch.setattr(ui, "console", Console(file=buffer, width=200))
            result = runner.invoke(app, ["run", str(temp_project), "--dry-run"])

        assert result.exit_code == 0
        assert "Dry run mode" in buffer.getvalue()

    def test_color_flags_apply_to_the_dry_run_table(self, temp_project, mock_runner):
        """The table cli.py prints itself honours both flags."""
        with patch("testudos.multi_runner.TestRunner", return_value=mock_runner):
            colored = runner.invoke(app, ["--color", "run", str(temp_project), "--dry-run"])
            plain = runner.invoke(app, ["--no-color", "run", str(temp_project), "--dry-run"])

        assert colored.exit_code == 0
        assert plain.exit_code == 0
        assert "Dry run mode" in strip_ansi(colored.stdout)
        assert "\x1b[" in colored.stdout
        assert "\x1b[" not in plain.stdout


class TestTimeoutResolution:
    """The CLI and the config are merged in exactly one place.

    Regression: the merge ran twice — once in ``cli.py``, which resolved
    ``--no-timeout`` to None correctly, and again in
    ``RunPlan.from_options``, which read that None as "unset" and put
    ``config.timeout`` back. A project with a configured timeout therefore
    ignored ``--no-timeout`` entirely.
    """

    @staticmethod
    def _project(tmp_path, timeout_line):
        (tmp_path / "pyproject.toml").write_text(
            f"""[project]
name = "timed"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
{timeout_line}
"""
        )
        return tmp_path

    def _timeout_row(self, tmp_path, *args):
        project = self._project(tmp_path, "timeout = 300")
        result = runner.invoke(app, ["run", str(project), "--offline", "--dry-run", *args])
        assert result.exit_code == 0, result.stdout
        line = next(line for line in strip_ansi(result.stdout).splitlines() if "Timeout" in line)
        return line

    def test_no_timeout_beats_a_configured_timeout(self, tmp_path):
        assert "disabled" in self._timeout_row(tmp_path, "--no-timeout")

    def test_config_applies_when_nothing_is_asked_for(self, tmp_path):
        assert "300" in self._timeout_row(tmp_path)

    def test_an_explicit_timeout_beats_the_config(self, tmp_path):
        assert "5" in self._timeout_row(tmp_path, "--timeout", "5")

    def test_options_carry_intent_rather_than_a_merged_value(self, temp_project, mock_runner):
        """cli.py must not pre-merge; the plan builder is the one merge point."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            runner.invoke(app, ["run", str(temp_project), "--no-timeout", "--dry-run"])

        options = mock_runner.plan.call_args.args[0]
        assert options.no_timeout is True
        assert options.timeout is None


class TestOfflineAndPrereleaseCanBeRefused:
    """A configured `true` has to be refusable from the CLI.

    They go through the tri-state `resolve_flag()`, like `parallel` and
    `coverage`, so a project with `offline = true` in `[tool.testudos]` can
    still be run with `--no-offline`.
    """

    @staticmethod
    def _project(tmp_path, section):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "probe"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
            f"\n[tool.testudos]\n{section}\n"
        )
        return tmp_path

    def test_no_offline_overrides_a_configured_offline(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TESTUDOS_OFFLINE", raising=False)
        project = self._project(tmp_path, "offline = true")

        assert TestRunner(project_path=project, offline=False).offline is False

    def test_a_configured_offline_still_applies_when_nothing_is_asked(self, tmp_path):
        project = self._project(tmp_path, "offline = true")

        assert TestRunner(project_path=project).offline is True

    def test_no_include_prerelease_overrides_the_config(self, tmp_path):
        project = self._project(tmp_path, "include-prerelease = true")
        refused = TestRunner(project_path=project, include_prerelease=False)

        assert refused.include_prerelease is False
        assert TestRunner(project_path=project).include_prerelease is True

    def test_the_cli_offers_both_directions(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TESTUDOS_OFFLINE", raising=False)
        project = self._project(tmp_path, 'python-versions = ["3.11"]\noffline = true')

        result = runner.invoke(app, ["versions", str(project), "--no-offline"])

        assert result.exit_code == 0
        assert "Offline mode" not in strip_ansi(result.stdout)

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(None, None), ("", False), ("0", False), ("no", False), ("1", True), ("yes", True)],
    )
    def test_the_environment_variable_has_three_answers(self, monkeypatch, value, expected):
        """Unset means "said nothing", so the config still decides."""
        from testudos.cli import _offline_from_env

        if value is None:
            monkeypatch.delenv("TESTUDOS_OFFLINE", raising=False)
        else:
            monkeypatch.setenv("TESTUDOS_OFFLINE", value)

        assert _offline_from_env() is expected

    def test_an_explicit_falsey_environment_value_refuses(self, tmp_path, monkeypatch):
        """`TESTUDOS_OFFLINE=0` is a refusal, like `--no-offline`."""
        monkeypatch.setenv("TESTUDOS_OFFLINE", "0")
        project = self._project(tmp_path, 'python-versions = ["3.11"]\noffline = true')

        result = runner.invoke(app, ["versions", str(project)])

        assert result.exit_code == 0
        assert "Offline mode" not in strip_ansi(result.stdout)


class TestDebugFlag:
    """`--debug` is the difference between a diagnosable CI failure and not.

    Regression: twelve broad handlers reduced an internal failure to one line
    and re-raised as `typer.Exit(1) from None`, which suppresses the chain
    entirely, and there was no flag or environment variable that asked for
    the stack back.
    """

    def teardown_method(self):
        ui.set_debug(False)

    @staticmethod
    def _project(tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "probe"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
        )
        return tmp_path

    def test_a_failure_shows_no_traceback_by_default(self, tmp_path):
        project = self._project(tmp_path)

        with patch("testudos.multi_runner.TestRunner", side_effect=RuntimeError("boom")):
            result = runner.invoke(app, ["run", str(project), "--offline", "--dry-run"])

        assert result.exit_code == 3
        assert "Traceback" not in result.stderr

    def test_debug_shows_the_traceback(self, tmp_path):
        project = self._project(tmp_path)

        with patch("testudos.multi_runner.TestRunner", side_effect=RuntimeError("boom")):
            result = runner.invoke(app, ["--debug", "run", str(project), "--offline", "--dry-run"])

        assert result.exit_code == 3
        assert "Traceback" in result.stderr
        assert "RuntimeError: boom" in result.stderr

    def test_the_environment_variable_turns_it_on(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_TRACEBACK", "1")
        project = self._project(tmp_path)

        with patch("testudos.multi_runner.TestRunner", side_effect=RuntimeError("boom")):
            result = runner.invoke(app, ["run", str(project), "--offline", "--dry-run"])

        assert "Traceback" in result.stderr

    def test_no_debug_wins_over_the_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_TRACEBACK", "1")
        project = self._project(tmp_path)

        with patch("testudos.multi_runner.TestRunner", side_effect=RuntimeError("boom")):
            result = runner.invoke(
                app, ["--no-debug", "run", str(project), "--offline", "--dry-run"]
            )

        assert "Traceback" not in result.stderr

    def test_a_skipped_package_name_is_explained(self, tmp_path, capsys):
        """One of the two handlers that swallowed silently."""
        from testudos.workspace import PackageSpec

        (tmp_path / "pyproject.toml").write_text("{not toml")
        ui.set_debug(True)

        spec = PackageSpec(path=tmp_path)

        assert spec.display_name == tmp_path.name
        assert "Could not read a package name" in capsys.readouterr().err

    def test_nothing_is_said_when_debug_is_off(self, tmp_path, capsys):
        from testudos.workspace import PackageSpec

        (tmp_path / "pyproject.toml").write_text("{not toml")
        ui.set_debug(False)

        PackageSpec(path=tmp_path)

        assert capsys.readouterr().err == ""


class TestOfflineIsAnnouncedWhereverItComesFrom:
    """The announcement and the behaviour have to agree.

    Regression: `run` computed offline from the flag and the environment
    before the runner existed, so a project with `offline = true` in
    `[tool.testudos]` was resolved offline in silence -- while `versions`,
    which reads `runner.offline`, said so.
    """

    @staticmethod
    def _project(tmp_path, extra=""):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "probe"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
            f'\n[tool.testudos]\npython-versions = ["3.11"]\n{extra}\n'
        )
        return tmp_path

    def test_run_announces_a_configured_offline(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TESTUDOS_OFFLINE", raising=False)
        project = self._project(tmp_path, "offline = true")

        result = runner.invoke(app, ["run", str(project), "--dry-run"])

        assert result.exit_code == 0, result.stdout
        assert "Offline mode" in strip_ansi(result.stdout)

    def test_run_still_announces_the_flag(self, tmp_path):
        project = self._project(tmp_path)

        result = runner.invoke(app, ["run", str(project), "--offline", "--dry-run"])

        assert "Offline mode" in strip_ansi(result.stdout)

    def test_nothing_is_said_when_the_run_is_online(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TESTUDOS_OFFLINE", raising=False)
        project = self._project(tmp_path)

        result = runner.invoke(app, ["run", str(project), "--dry-run"])

        assert "Offline mode" not in strip_ansi(result.stdout)


class TestConfigEnabledFlagsCanBeTurnedOff:
    """A configured true has to be refusable from the CLI.

    The decision log's rule -- an absence and a refusal are different pieces
    of intent -- applies to these as it does to ``--timeout``: once
    ``[tool.testudos]`` says true, an invocation can still say false.
    """

    @staticmethod
    def _project(tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            """[project]
name = "probe"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
parallel = true
coverage = true
"""
        )
        package = tmp_path / "probe"
        package.mkdir(exist_ok=True)
        (package / "__init__.py").touch()
        return tmp_path

    def _dry_run(self, tmp_path, *args):
        result = runner.invoke(
            app, ["run", str(self._project(tmp_path)), "--offline", "--dry-run", *args]
        )
        assert result.exit_code == 0, result.stdout
        return strip_ansi(result.stdout).replace("\n", " ")

    def test_config_still_applies_when_nothing_is_asked_for(self, tmp_path):
        out = self._dry_run(tmp_path)
        assert "parallel" in out
        assert "enabled" in out

    def test_no_parallel_turns_off_a_configured_parallel(self, tmp_path):
        assert "sequential" in self._dry_run(tmp_path, "--no-parallel")

    def test_no_coverage_turns_off_a_configured_coverage(self, tmp_path):
        assert "disabled" in self._dry_run(tmp_path, "--no-coverage")

    def test_options_carry_intent_rather_than_a_merged_value(self, temp_project, mock_runner):
        """cli.py must not pre-merge; the plan builder is the one merge point."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            runner.invoke(app, ["run", str(temp_project), "--dry-run"])

        options = mock_runner.plan.call_args.args[0]
        assert options.parallel is None
        # Coverage is the exception: the CLI has to know whether coverage is
        # on before the plan exists (to check the tool is installed and that
        # the source it is given exists), so resolve_coverage_settings() is its
        # merge point and RunOptions carries the answer it produced.
        assert options.coverage is False

    def test_refusal_reaches_the_options_as_false(self, temp_project, mock_runner):
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            runner.invoke(
                app,
                [
                    "run",
                    str(temp_project),
                    "--no-parallel",
                    "--no-coverage",
                    "--dry-run",
                ],
            )

        options = mock_runner.plan.call_args.args[0]
        assert options.parallel is False
        assert options.coverage is False

    def test_a_configured_coverage_reaches_the_options_when_not_refused(
        self, temp_project, mock_runner
    ):
        mock_runner.config.coverage = True
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            runner.invoke(app, ["run", str(temp_project), "--dry-run"])

        assert mock_runner.plan.call_args.args[0].coverage is True


class TestParallelismFromConfigReachesTheDisplay:
    """The display follows the plan, not the raw ``--parallel`` flag.

    Regression: cli.py used to build ``RunOptions`` with
    ``parallel or config.parallel``, so ``options.parallel`` already carried
    the merged answer. Moving that merge into ``RunPlan.from_options`` left
    the display branches reading the un-merged flag, so a project that turned
    parallelism on through ``[tool.testudos]`` alone ran in parallel while the
    CLI printed the sequential header, used the sequential display and — worst
    — skipped the failed-output block. The parallel executor always captures,
    so a failing run printed no test output at all.
    """

    @pytest.fixture
    def parallel_config_runner(self, mock_runner):
        mock_runner.versions = ["3.11"]
        mock_runner.config.parallel = True
        return mock_runner

    def test_config_parallelism_takes_the_parallel_display(
        self, temp_project, parallel_config_runner
    ):
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=parallel_config_runner),
            patch("testudos.multi_cli._run_parallel_with_display") as mock_parallel,
            patch("testudos.multi_cli._run_sequential_with_display") as mock_sequential,
        ):
            mock_parallel.return_value = {
                "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
            }

            result = runner.invoke(app, ["run", str(temp_project)])

        assert result.exit_code == 0
        assert mock_parallel.called
        assert not mock_sequential.called
        assert "(parallel)" in strip_ansi(result.stdout)

    def test_config_parallelism_still_shows_failed_output(
        self, temp_project, parallel_config_runner
    ):
        """Without this the output of a failing run is captured and dropped."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=parallel_config_runner),
            patch("testudos.multi_cli._run_parallel_with_display") as mock_parallel,
        ):
            mock_parallel.return_value = {
                "3.11": TestResult(
                    version="3.11",
                    success=False,
                    return_code=1,
                    duration=1.0,
                    output="assert 1 == 2",
                    error="boom",
                ),
            }

            result = runner.invoke(app, ["run", str(temp_project)])

        assert result.exit_code == 1
        output = strip_ansi(result.stdout)
        assert "Failed test output:" in output
        assert "assert 1 == 2" in output

    def test_config_max_jobs_reaches_the_verbose_line(self, temp_project, parallel_config_runner):
        parallel_config_runner.config.max_jobs = 3

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=parallel_config_runner),
            patch("testudos.multi_cli._run_parallel_with_display") as mock_parallel,
        ):
            mock_parallel.return_value = {
                "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
            }

            result = runner.invoke(app, ["run", str(temp_project), "--verbose"])

        assert "Max parallel jobs:" in strip_ansi(result.stdout)
        assert "3" in strip_ansi(result.stdout)


class TestCoverageReportedAfterFailures:
    """Coverage is reported whatever the test verdict was.

    Regression: reporting was gated on every version passing, so
    ``--coverage-fail-under`` never ran on a build that had any other
    failure — a coverage regression could hide behind an unrelated test
    failure — and nothing in the output said coverage had been skipped.
    """

    def test_coverage_reported_when_a_version_fails(self, temp_project, mock_runner):
        """A failing version does not suppress the report or the gate."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
            "3.12": TestResult(version="3.12", success=False, return_code=1, duration=1.0),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch(
                "testudos.coverage_cli.handle_coverage_reporting_async",
                return_value=CoverageResult(success=True),
            ) as mock_report,
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--coverage"])

        assert result.exit_code == 1  # the test failure still fails the build
        mock_report.assert_called_once()

    def test_failed_coverage_gate_fails_an_otherwise_failing_build(self, temp_project, mock_runner):
        """The coverage verdict is reached even when tests already failed."""
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=False, return_code=1, duration=1.0),
        }
        mock_runner.versions = ["3.11"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch(
                "testudos.coverage_cli.handle_coverage_reporting_async",
                return_value=CoverageResult(success=False, error="coverage below threshold"),
            ) as mock_report,
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--coverage"])

        assert result.exit_code == 1
        mock_report.assert_called_once()

    def test_the_report_covers_only_the_versions_that_ran(self, temp_project, mock_runner):
        """A fail-fast skipped version measured nothing, so it is not reported on.

        Regression: the requested versions were passed, and a skipped
        version's data file from a previous run then satisfied the gate.
        """
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=False, return_code=1, duration=1.0),
            "3.12": TestResult(
                version="3.12", success=False, return_code=-2, skipped=True, duration=0.0
            ),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch(
                "testudos.coverage_cli.handle_coverage_reporting_async",
                return_value=CoverageResult(success=True),
            ) as mock_report,
        ):
            runner.invoke(app, ["run", str(temp_project), "--coverage"])

        assert mock_report.call_args.args[1] == ["3.11"]

    async def test_report_names_the_versions_it_covers(self, tmp_path):
        """Versions that produced no data are named rather than glossed over."""
        from testudos.coverage import ensure_coverage_dir, get_coverage_data_path
        from testudos.coverage_cli import Output, handle_coverage_reporting_async

        ensure_coverage_dir(tmp_path)
        get_coverage_data_path(tmp_path, "3.11").touch()

        with patch(
            "testudos.coverage_cli.generate_coverage_report", new_callable=AsyncMock
        ) as mock_gen:
            mock_gen.return_value = CoverageResult(success=True)
            with patch("testudos.coverage_cli.print_warning") as mock_warning:
                output = Output()
                result = await handle_coverage_reporting_async(
                    tmp_path, ["3.11", "3.12"], ["term"], None, combine=True, output=output
                )
                output.go_live()

        assert result.success
        message = mock_warning.call_args.args[0]
        assert "No coverage data for 3.12" in message
        assert "covers 3.11 only" in message


class TestMultiPackageCoverageSettings:
    """Each package's own coverage configuration is honoured in a workspace.

    Regression: multi-package mode hardcoded ``["term"]``, no threshold and
    ``combine=True``, so a package that asked for HTML reports and a 90%
    gate got neither once it was tested alongside another package.
    """

    @staticmethod
    def _make_package(root, name, testudos_section):
        pkg = root / name
        pkg.mkdir()
        (pkg / "pyproject.toml").write_text(
            f"""[project]
name = "{name}"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
{testudos_section}
"""
        )
        module = pkg / name.replace("-", "_")
        module.mkdir()
        (module / "__init__.py").touch()
        return pkg

    @staticmethod
    def _workspace_result(packages):
        from testudos.workspace import PackageResult, PackageSpec, WorkspaceResult

        return WorkspaceResult(
            package_results={
                pkg.name: PackageResult(
                    package=PackageSpec(path=pkg),
                    results={"3.11": TestResult(version="3.11", success=True, return_code=0)},
                )
                for pkg in packages
            }
        )

    def test_per_package_report_settings_are_used(self, tmp_path):
        """Report formats, threshold and combine come from each package."""
        pkg_a = self._make_package(
            tmp_path,
            "pkg-a",
            'coverage-report = ["html", "xml"]\ncoverage-fail-under = 90\ncoverage-combine = false',
        )
        pkg_b = self._make_package(tmp_path, "pkg-b", 'coverage-report = ["json"]')

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch(
                "testudos.multi_cli._run_multi_package_with_display",
                return_value=self._workspace_result([pkg_a, pkg_b]),
            ),
            patch(
                "testudos.coverage_cli.handle_coverage_reporting_async",
                return_value=CoverageResult(success=True),
            ) as mock_report,
        ):
            result = runner.invoke(
                app,
                ["run", str(pkg_a), "--package", str(pkg_b), "--coverage"],
            )

        assert result.exit_code == 0
        calls = {call.args[0].name: call.args for call in mock_report.call_args_list}
        assert calls["pkg-a"][2] == ["html", "xml"]
        assert calls["pkg-a"][3] == 90
        assert calls["pkg-a"][4] is False
        assert calls["pkg-b"][2] == ["json"]
        assert calls["pkg-b"][3] is None
        assert calls["pkg-b"][4] is True

    def test_a_packages_skipped_versions_are_not_reported_on(self, tmp_path):
        """Each package reports on the versions it ran, not the ones it planned."""
        from testudos.workspace import PackageResult, PackageSpec, WorkspaceResult

        pkg_a = self._make_package(tmp_path, "pkg-a", 'coverage-report = ["term"]')
        pkg_b = self._make_package(tmp_path, "pkg-b", "")
        workspace_result = WorkspaceResult(
            package_results={
                "pkg-a": PackageResult(
                    package=PackageSpec(path=pkg_a),
                    results={
                        "3.11": TestResult(version="3.11", success=False, return_code=1),
                        "3.12": TestResult(
                            version="3.12", success=False, return_code=-2, skipped=True
                        ),
                    },
                )
            }
        )

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch(
                "testudos.multi_cli._run_multi_package_with_display",
                return_value=workspace_result,
            ),
            patch(
                "testudos.coverage_cli.handle_coverage_reporting_async",
                return_value=CoverageResult(success=True),
            ) as mock_report,
        ):
            runner.invoke(app, ["run", str(pkg_a), "--package", str(pkg_b), "--coverage"])

        assert mock_report.call_args.args[1] == ["3.11"]

    def test_cli_options_override_package_config(self, tmp_path):
        """--coverage-report and --coverage-fail-under win over config."""
        pkg_a = self._make_package(
            tmp_path, "pkg-a", 'coverage-report = ["html"]\ncoverage-fail-under = 90'
        )
        pkg_b = self._make_package(tmp_path, "pkg-b", 'coverage-report = ["json"]')

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch(
                "testudos.multi_cli._run_multi_package_with_display",
                return_value=self._workspace_result([pkg_a, pkg_b]),
            ),
            patch(
                "testudos.coverage_cli.handle_coverage_reporting_async",
                return_value=CoverageResult(success=True),
            ) as mock_report,
        ):
            result = runner.invoke(
                app,
                [
                    "run",
                    str(pkg_a),
                    "--package",
                    str(pkg_b),
                    "--coverage",
                    "--coverage-report",
                    "lcov",
                    "--coverage-fail-under",
                    "50",
                ],
            )

        assert result.exit_code == 0
        for call in mock_report.call_args_list:
            assert call.args[2] == ["lcov"]
            assert call.args[3] == 50

    def test_package_config_alone_enables_coverage_reporting(self, tmp_path):
        """A package with coverage = true is reported without --coverage."""
        pkg_a = self._make_package(tmp_path, "pkg-a", 'coverage = true\ncoverage-report = ["xml"]')
        pkg_b = self._make_package(tmp_path, "pkg-b", "")

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch(
                "testudos.multi_cli._run_multi_package_with_display",
                return_value=self._workspace_result([pkg_a, pkg_b]),
            ),
            patch(
                "testudos.coverage_cli.handle_coverage_reporting_async",
                return_value=CoverageResult(success=True),
            ) as mock_report,
        ):
            result = runner.invoke(app, ["run", str(pkg_a), "--package", str(pkg_b)])

        assert result.exit_code == 0
        reported = [call.args[0].name for call in mock_report.call_args_list]
        assert reported == ["pkg-a"]


class TestVersionsCommand:
    """Tests for the versions command."""

    def test_versions_display(self, temp_project):
        """Test versions command displays version table."""
        with (
            patch(
                "testudos.cli.get_supported_versions_with_source",
                return_value=VersionResolution(
                    [
                        SupportedVersion("3.11"),
                        SupportedVersion("3.12"),
                        SupportedVersion("3.13"),
                    ],
                    VersionSource.API,
                ),
            ),
            patch("testudos.runner.resolve_test_versions", return_value=["3.11", "3.12"]),
        ):
            result = runner.invoke(app, ["versions", str(temp_project)])

            assert result.exit_code == 0
            assert "3.11" in result.stdout
            assert "3.12" in result.stdout
            assert "3.13" in result.stdout
            assert "Will test:" in result.stdout

    def test_versions_offline_flag(self, temp_project):
        """Test that --offline is forwarded to version resolution functions."""
        with (
            patch(
                "testudos.cli.get_supported_versions_with_source",
                return_value=VersionResolution(
                    [SupportedVersion("3.11"), SupportedVersion("3.12")], VersionSource.API
                ),
            ) as mock_get_supported,
            patch(
                "testudos.runner.resolve_test_versions", return_value=["3.11", "3.12"]
            ) as mock_resolve,
        ):
            result = runner.invoke(app, ["versions", str(temp_project), "--offline"])

            assert result.exit_code == 0
            assert "Offline mode" in strip_ansi(result.stdout)
            assert mock_get_supported.call_args.kwargs.get("offline") is True
            assert mock_resolve.call_args.kwargs.get("offline") is True

    def test_versions_error(self, temp_project):
        """Test versions command with resolution error."""
        with (
            patch(
                "testudos.cli.get_supported_versions_with_source",
                return_value=VersionResolution(
                    [SupportedVersion("3.11"), SupportedVersion("3.12")], VersionSource.API
                ),
            ),
            patch(
                "testudos.runner.resolve_test_versions",
                side_effect=VersionResolutionError("Error resolving versions"),
            ),
        ):
            result = runner.invoke(app, ["versions", str(temp_project)])

            assert result.exit_code == 4
            assert "Error resolving versions" in result.stderr

    def test_versions_api_error(self, temp_project):
        """Test versions command when API fetch fails."""
        with patch(
            "testudos.cli.get_supported_versions_with_source",
            side_effect=FetchError("API error"),
        ):
            result = runner.invoke(app, ["versions", str(temp_project)])

            assert result.exit_code == 3
            assert "Error fetching" in result.stderr or "API error" in result.stderr

    def test_versions_honours_configured_python_versions(self, tmp_path):
        """A pinned matrix in [tool.testudos] is what `versions` reports."""
        (tmp_path / "pyproject.toml").write_text(
            """[project]
name = "probe"
version = "0.1.0"
requires-python = ">=3.10"

[tool.testudos]
python-versions = ["3.11"]
"""
        )
        with patch(
            "testudos.cli.get_supported_versions_with_source",
            return_value=VersionResolution(
                [
                    SupportedVersion("3.11"),
                    SupportedVersion("3.12"),
                    SupportedVersion("3.13"),
                ],
                VersionSource.API,
            ),
        ):
            result = runner.invoke(app, ["versions", str(tmp_path)])

        assert result.exit_code == 0
        assert "Will test: 3.11" in strip_ansi(result.stdout)

    def test_versions_honours_configured_offline(self, tmp_path):
        """`offline = true` in config keeps the command off the network."""
        (tmp_path / "pyproject.toml").write_text(
            """[project]
name = "probe"
version = "0.1.0"
requires-python = ">=3.10"

[tool.testudos]
offline = true
"""
        )
        with (
            patch(
                "testudos.cli.get_supported_versions_with_source",
                return_value=VersionResolution(
                    [SupportedVersion("3.11"), SupportedVersion("3.12")], VersionSource.API
                ),
            ) as mock_get_supported,
            patch(
                "testudos.runner.resolve_test_versions", return_value=["3.11", "3.12"]
            ) as mock_resolve,
        ):
            result = runner.invoke(app, ["versions", str(tmp_path)])

        assert result.exit_code == 0
        assert "Offline mode" in strip_ansi(result.stdout)
        assert mock_get_supported.call_args.kwargs.get("offline") is True
        assert mock_resolve.call_args.kwargs.get("offline") is True

    def test_versions_honours_configured_include_prerelease(self, tmp_path):
        """`include-prerelease = true` in config reaches version resolution."""
        (tmp_path / "pyproject.toml").write_text(
            """[project]
name = "probe"
version = "0.1.0"
requires-python = ">=3.10"

[tool.testudos]
include-prerelease = true
"""
        )
        with (
            patch(
                "testudos.cli.get_supported_versions_with_source",
                return_value=VersionResolution([SupportedVersion("3.11")], VersionSource.API),
            ),
            patch("testudos.runner.resolve_test_versions", return_value=["3.11"]) as mock_resolve,
        ):
            result = runner.invoke(app, ["versions", str(tmp_path)])

        assert result.exit_code == 0
        assert mock_resolve.call_args.kwargs.get("include_prerelease") is True

    def test_versions_fetches_supported_versions_once(self, temp_project):
        """The supported list is fetched once and reused for resolution."""
        supported = [SupportedVersion("3.11"), SupportedVersion("3.12")]
        with (
            patch(
                "testudos.cli.get_supported_versions_with_source",
                return_value=VersionResolution(supported, VersionSource.API),
            ) as mock_get_supported,
            patch(
                "testudos.runner.resolve_test_versions", return_value=["3.11", "3.12"]
            ) as mock_resolve,
        ):
            result = runner.invoke(app, ["versions", str(temp_project)])

        assert result.exit_code == 0
        assert mock_get_supported.call_count == 1
        assert mock_resolve.call_args.kwargs.get("supported") == supported

    def test_versions_reports_config_errors(self, tmp_path):
        """An unloadable config is reported, not raised as a traceback."""
        (tmp_path / "pyproject.toml").write_text(
            """[project]
name = "probe"
version = "0.1.0"

[tool.testudos]
max-jobs = "many"
"""
        )
        result = runner.invoke(app, ["versions", str(tmp_path)])

        assert result.exit_code == 4
        assert "Loading config" in strip_ansi(result.stderr)


class TestParallelProgressDisplay:
    """Tests for ParallelProgressDisplay class."""

    def test_progress_display_initialization(self):
        """Test progress display initialization."""
        from testudos.executor import TestStatus
        from testudos.ui import ParallelProgressDisplay

        display = ParallelProgressDisplay(["3.11", "3.12"])

        assert len(display.versions) == 2
        assert display.statuses["3.11"] == TestStatus.PENDING
        assert display.statuses["3.12"] == TestStatus.PENDING

    def test_progress_display_update(self):
        """Test updating progress display."""
        from testudos.executor import TestStatus
        from testudos.ui import ParallelProgressDisplay

        display = ParallelProgressDisplay(["3.11"])
        result = TestResult(version="3.11", success=True, return_code=0, duration=1.0)

        display.update("3.11", TestStatus.RUNNING, None)
        assert display.statuses["3.11"] == TestStatus.RUNNING

        display.update("3.11", TestStatus.PASSED, result)
        assert display.statuses["3.11"] == TestStatus.PASSED
        assert display.results["3.11"] == result

    def test_progress_display_render(self):
        """Test rendering progress display."""
        from testudos.executor import TestStatus
        from testudos.ui import ParallelProgressDisplay

        display = ParallelProgressDisplay(["3.11", "3.12"])
        display.update("3.11", TestStatus.RUNNING, None)

        table = display.render()

        assert table is not None
        assert table.title == "Test Progress"

    def test_progress_display_thread_safety(self):
        """Test thread-safe updates to progress display."""
        import threading

        from testudos.executor import TestStatus
        from testudos.ui import ParallelProgressDisplay

        display = ParallelProgressDisplay(["3.11", "3.12"])

        def update_status(version, status):
            display.update(version, status, None)

        threads = [
            threading.Thread(target=update_status, args=("3.11", TestStatus.RUNNING)),
            threading.Thread(target=update_status, args=("3.12", TestStatus.RUNNING)),
        ]

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert display.statuses["3.11"] == TestStatus.RUNNING
        assert display.statuses["3.12"] == TestStatus.RUNNING


class TestDisplayResults:
    """Tests for display_results function."""

    def test_display_results_all_passed(self, capsys):
        """Test displaying results when all tests pass."""
        from testudos.ui import display_results

        results = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.5),
            "3.12": TestResult(version="3.12", success=True, return_code=0, duration=2.0),
        }

        display_results(results)
        captured = capsys.readouterr()

        assert "3.11" in captured.out
        assert "3.12" in captured.out
        assert "PASSED" in captured.out
        assert "2/2 passed" in captured.out

    def test_display_results_with_failures(self, capsys):
        """Test displaying results with failures."""
        from testudos.ui import display_results

        results = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
            "3.12": TestResult(version="3.12", success=False, return_code=1, duration=1.0),
        }

        display_results(results)
        captured = capsys.readouterr()

        assert "PASSED" in captured.out
        assert "FAILED" in captured.out
        assert "1/2 passed" in captured.out

    def test_display_results_sorted_by_version(self, capsys):
        """Test that results are displayed sorted by version."""
        from testudos.ui import display_results

        results = {
            "3.13": TestResult(version="3.13", success=True, return_code=0, duration=1.0),
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
            "3.12": TestResult(version="3.12", success=True, return_code=0, duration=1.0),
        }

        display_results(results)
        captured = capsys.readouterr()

        # Results should appear in order
        pos_11 = captured.out.find("3.11")
        pos_12 = captured.out.find("3.12")
        pos_13 = captured.out.find("3.13")

        assert pos_11 < pos_12 < pos_13


class TestAppCallback:
    """Tests for main app callback."""

    def test_help_message(self):
        """Test that help message is displayed correctly."""
        result = runner.invoke(app, ["--help"])

        assert result.exit_code == 0
        assert "Testudos" in result.stdout
        assert "test harness" in result.stdout.lower()

    def test_run_help(self):
        """Test help for run command."""
        result = runner.invoke(app, ["run", "--help"])
        stdout = strip_ansi(result.stdout)

        assert result.exit_code == 0
        assert "run" in stdout.lower()
        assert "--parallel" in stdout
        assert "--verbose" in stdout
        assert "--dry-run" in stdout

    def test_versions_help(self):
        """Test help for versions command."""
        result = runner.invoke(app, ["versions", "--help"])

        assert result.exit_code == 0
        assert "versions" in result.stdout.lower()


class TestErrorMessagesAreNotMarkup:
    """Error text comes from exceptions, paths and coverage, not from testudos.

    Regression: print_error() rendered its message as Rich markup, so
    `[tool.testudos] must be a table` printed as `must be a table`, and the
    `[link]...[/link]` in the uv-not-found message reached the JSON error
    document as literal text.
    """

    def test_a_bracketed_config_error_is_shown_whole(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "x"\nrequires-python = ">=3.11"\n[tool]\ntestudos = "x"\n'
        )

        result = runner.invoke(app, ["run", str(tmp_path), "--dry-run"])

        assert result.exit_code == 4
        assert "[tool.testudos] must be a table" in strip_ansi(result.stderr)

    def test_the_json_error_document_carries_no_markup(self, temp_project):
        with patch("testudos.cli.check_uv_available", return_value=False):
            result = runner.invoke(app, ["run", str(temp_project), "--format", "json"])

        assert result.exit_code == 3
        payload = json.loads(result.stdout)
        assert payload["error"] == "uv not found. Install from https://docs.astral.sh/uv/"


class TestVersionsTableSeparatesCompatibleFromTested:
    """ "Compatible" is what requires-python admits; "Will Test" is the matrix.

    Regression: the Compatible column was read off the test list, so with
    `python-versions` pinned every other cycle -- all of them satisfying
    requires-python -- was marked incompatible.
    """

    @staticmethod
    def _row(output: str, version: str) -> str:
        return next(line for line in output.splitlines() if f"│ {version} " in line)

    def _versions(self, tmp_path, requires: str, pinned: str) -> str:
        (tmp_path / "pyproject.toml").write_text(
            f'[project]\nname = "x"\nrequires-python = "{requires}"\n\n'
            f"[tool.testudos]\npython-versions = {pinned}\n"
        )
        result = runner.invoke(app, ["versions", str(tmp_path)])
        assert result.exit_code == 0
        return strip_ansi(result.stdout)

    def test_an_unpinned_compatible_cycle_is_compatible(self, tmp_path):
        output = self._versions(tmp_path, ">=3.11", '["3.12"]')

        assert self._row(output, "3.11").count("✓") == 1  # compatible, not tested
        assert self._row(output, "3.12").count("✓") == 2  # compatible and tested

    def test_a_pinned_cycle_requires_python_excludes_is_not_compatible(self, tmp_path):
        output = self._versions(tmp_path, ">=3.12", '["3.11"]')

        row = self._row(output, "3.11")
        assert "✗" in row
        assert row.count("✓") == 1  # tested anyway, because it was pinned


class TestDependencyFlagsReachThePlan:
    """--group, --extra, --locked and --frozen (#209-#211)."""

    @staticmethod
    def _project(tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "probe"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
            '\n[tool.testudos]\npython-versions = ["3.11"]\n'
            'test-dependencies = ["pytest-asyncio>=1", "pytest-mock==3.14.0"]\n'
        )
        return tmp_path

    def test_flags_appear_in_the_dry_run_command(self, tmp_path):
        project = self._project(tmp_path)

        result = runner.invoke(
            app,
            [
                "run",
                str(project),
                "--dry-run",
                "--format",
                "json",
                "--group",
                "test",
                "--extra",
                "fast",
                "--locked",
            ],
        )

        assert result.exit_code == 0, result.stderr
        payload = json.loads(result.stdout)
        command = payload["commands"][0]
        assert "--locked --group test --extra fast" in command
        assert payload["unpinned_dependencies"] == ["pytest", "pytest-asyncio>=1"]

    def test_text_dry_run_names_unpinned_dependencies(self, tmp_path):
        project = self._project(tmp_path)

        result = runner.invoke(app, ["run", str(project), "--dry-run"])

        assert "Unpinned --with" in strip_ansi(result.stdout)
        assert "pytest-asyncio>=1" in strip_ansi(result.stdout)

    def test_locked_and_frozen_together_fail_before_running(self, tmp_path):
        project = self._project(tmp_path)

        result = runner.invoke(app, ["run", str(project), "--dry-run", "--locked", "--frozen"])

        assert result.exit_code == 4
        assert "cannot be combined" in strip_ansi(result.stderr)


class TestVersionsMachineFormats:
    """`testudos versions --format json|plain` feeds CI matrices (#215)."""

    @staticmethod
    def _project(tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.12"\n'
        )
        return tmp_path

    def test_json(self, tmp_path):
        result = runner.invoke(app, ["versions", str(self._project(tmp_path)), "--format", "json"])

        assert result.exit_code == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["schema"] == SCHEMA_VERSION
        assert payload["version_source"] in ("api", "cache")
        assert payload["versions"] and "3.11" not in payload["versions"]
        by_cycle = {entry["cycle"]: entry for entry in payload["supported"]}
        assert by_cycle["3.12"]["tested"] is True
        assert by_cycle["3.11"]["admitted"] is False
        assert by_cycle["3.11"]["tested"] is False

    def test_plain(self, tmp_path):
        result = runner.invoke(app, ["versions", str(self._project(tmp_path)), "--format", "plain"])

        assert result.exit_code == 0, result.stderr
        assert result.stdout.strip().split()[0] == "3.12"
        assert "\n" not in result.stdout.strip()

    def test_an_error_is_a_json_document(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_PYTHON_VERSIONS", "nonsense")

        result = runner.invoke(app, ["versions", str(self._project(tmp_path)), "--format", "json"])

        assert result.exit_code == 4
        assert json.loads(result.stdout)["success"] is False

    def test_an_unknown_format_is_refused(self, tmp_path):
        result = runner.invoke(app, ["versions", str(self._project(tmp_path)), "--format", "xml"])

        assert result.exit_code == 4

    def test_strict_versions_from_the_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_STRICT_VERSIONS", "1")
        monkeypatch.setattr(
            "testudos.versions._get_json", MagicMock(side_effect=FetchError("blocked"))
        )
        monkeypatch.setattr("testudos.versions.time.sleep", lambda _s: None)

        result = runner.invoke(app, ["versions", str(self._project(tmp_path))])

        assert result.exit_code == 3
        assert "strict-versions" in strip_ansi(result.stderr)


class TestOptionsFromTheEnvironment:
    """Shared CI templates configure runs through `env:` (#221)."""

    @staticmethod
    def _plan(tmp_path, *args):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.11"\n'
        )
        result = runner.invoke(
            app, ["run", str(tmp_path), "-p", "3.12", "--dry-run", "--format", "json", *args]
        )
        assert result.exit_code == 0, result.stderr
        return json.loads(result.stdout)

    def test_environment_values_reach_the_plan(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_TIMEOUT", "45")
        monkeypatch.setenv("TESTUDOS_PARALLEL", "true")
        monkeypatch.setenv("TESTUDOS_GROUP", "test lint")
        monkeypatch.setenv("TESTUDOS_LOCKED", "1")

        plan = self._plan(tmp_path)

        assert plan["timeout"] == 45
        assert plan["parallel"] is True
        assert "--locked --group test --group lint" in plan["commands"][0]

    def test_a_flag_wins_over_the_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_TIMEOUT", "45")
        monkeypatch.setenv("TESTUDOS_PARALLEL", "true")

        plan = self._plan(tmp_path, "--timeout", "10", "--no-parallel")

        assert plan["timeout"] == 10
        assert plan["parallel"] is False

    def test_the_help_names_the_variables(self):
        result = runner.invoke(app, ["run", "--help"], env={"COLUMNS": "200"})

        assert "TESTUDOS_TIMEOUT" in strip_ansi(result.stdout)


class TestRemovedUvSettings:
    """The options that only passed through to uv are gone, and fail loudly.

    Ignored, a removed index setting would send installs to PyPI, and a
    removed exclude-newer would drop the cutoff, without a word.
    """

    @staticmethod
    def _project(tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.11"\n'
        )
        return tmp_path

    @pytest.mark.parametrize(
        ("variable", "replacement"),
        [
            ("TESTUDOS_DEFAULT_INDEX", "UV_DEFAULT_INDEX"),
            ("TESTUDOS_INDEX", "UV_INDEX"),
            ("TESTUDOS_EXCLUDE_NEWER", "UV_EXCLUDE_NEWER"),
            ("TESTUDOS_PYTHON_PREFERENCE", "UV_PYTHON_PREFERENCE"),
        ],
    )
    def test_a_removed_variable_is_a_usage_error(
        self, tmp_path, monkeypatch, variable, replacement
    ):
        monkeypatch.setenv(variable, "https://pypi.internal.example/simple")

        result = runner.invoke(app, ["run", str(self._project(tmp_path)), "--dry-run"])

        assert result.exit_code == 4
        message = " ".join(strip_ansi(result.stderr).split())
        assert f"{variable} was removed" in message
        assert replacement in message

    def test_json_mode_gets_an_error_document(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_DEFAULT_INDEX", "https://pypi.internal.example/simple")

        result = runner.invoke(
            app, ["run", str(self._project(tmp_path)), "--dry-run", "--format", "json"]
        )

        assert result.exit_code == 4
        payload = json.loads(result.stdout)
        assert payload["success"] is False
        assert "UV_DEFAULT_INDEX" in payload["error"]

    def test_an_empty_variable_is_unset(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_DEFAULT_INDEX", "")

        result = runner.invoke(app, ["run", str(self._project(tmp_path)), "--dry-run"])

        assert result.exit_code == 0, result.stderr

    @pytest.mark.parametrize(
        "flag",
        [
            "--default-index=https://pypi.internal.example/simple",
            "--index=https://pypi.internal.example/simple",
            "--find-links=wheels",
            "--no-index",
            "--use-index",
            "--index-strategy=first-index",
            "--exclude-newer=2026-10-01",
            "--python-preference=only-managed",
        ],
    )
    def test_a_removed_flag_is_an_unknown_option(self, tmp_path, monkeypatch, capsys, flag):
        """Exit 4, from the console script: click's own code for it is 2, "interrupted"."""
        from testudos import cli_common
        from testudos.cli import entrypoint

        monkeypatch.setattr(cli_common, "_json_target", (False, None))
        monkeypatch.setattr(
            sys, "argv", ["testudos", "run", str(self._project(tmp_path)), "--dry-run", flag]
        )
        with pytest.raises(SystemExit) as exited:
            entrypoint()

        assert exited.value.code == 4
        assert "No such option" in strip_ansi(capsys.readouterr().err)

    def test_a_removed_key_is_a_usage_error(self, tmp_path):
        project = self._project(tmp_path)
        with open(project / "pyproject.toml", "a") as f:
            f.write('[tool.testudos]\nexclude-newer = "2026-10-01"\n')

        result = runner.invoke(app, ["run", str(project), "--dry-run"])

        assert result.exit_code == 4
        message = " ".join(strip_ansi(result.stderr).split())
        assert "'exclude-newer' was removed" in message
        assert "UV_EXCLUDE_NEWER" in message


class TestExitCodes:
    """Each way a run can end has its own code (#220)."""

    @staticmethod
    def _entry(*args):
        import subprocess
        import sys

        return subprocess.run(
            [sys.executable, "-c", "from testudos.cli import entrypoint; entrypoint()", *args],
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_a_usage_error_is_four_from_the_console_script(self):
        assert self._entry("run", "--no-such-option").returncode == 4

    def test_help_is_zero(self):
        assert self._entry("--help").returncode == 0

    def test_an_invalid_value_is_four(self, tmp_path):
        assert self._entry("run", str(tmp_path), "--format", "xml").returncode == 4

    def test_an_interrupt_is_two(self, temp_project, mock_runner):
        mock_runner.run.side_effect = KeyboardInterrupt

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "-p", "3.11"])

        assert result.exit_code == 2

    def test_a_setup_failure_alone_is_one(self, temp_project, mock_runner):
        """A setup failure is almost always the project's own doing (#247)."""
        mock_runner.run.return_value = {
            "3.11": TestResult("3.11", success=True, return_code=0),
            "3.12": TestResult("3.12", success=False, return_code=2, setup_failed=True),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

        assert result.exit_code == 1

    @pytest.mark.parametrize(
        ("other", "code"),
        [
            (TestResult("3.11", success=True, return_code=0), 3),
            (TestResult("3.11", success=False, return_code=1), 1),
            (TestResult("3.11", success=False, return_code=2, setup_failed=True), 1),
        ],
        ids=["alone", "with-a-test-failure", "with-another-setup-failure"],
    )
    def test_a_uv_too_old_for_a_version_is_three_alone(
        self, temp_project, mock_runner, other, code
    ):
        """The uv needs upgrading, not the project; a real failure is still the answer."""
        outdated = TestResult(
            "3.16", success=False, return_code=2, setup_failed=True, uv_outdated=True
        )
        mock_runner.run.return_value = {"3.11": other, "3.16": outdated}

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

        assert result.exit_code == code
        assert "uv too old for this Python" in strip_ansi(result.stdout)

    @pytest.mark.parametrize(
        ("results", "reported"),
        [({}, None), ({"3.11": TestResult("3.11", success=True, return_code=0)}, ["3.11"])],
        ids=["alone", "beside-a-pass"],
    )
    def test_a_uv_too_old_for_a_version_owes_no_coverage(
        self, temp_project, mock_runner, results, reported
    ):
        """It ran nothing, so a run with --coverage whose only version it is
        has no data and still exits 3 rather than failing on the coverage."""
        outdated = TestResult(
            "3.16", success=False, return_code=2, setup_failed=True, uv_outdated=True
        )
        mock_runner.run.return_value = {**results, "3.16": outdated}

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch(
                "testudos.coverage_cli.handle_coverage_reporting_async",
                AsyncMock(return_value=CoverageResult(success=True)),
            ) as mock_report,
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--coverage"])

        assert result.exit_code == 3
        if reported is None:
            mock_report.assert_not_called()
        else:
            assert mock_report.call_args.args[1] == reported

    def test_versions_the_deadline_kept_from_starting_are_one(self, temp_project, mock_runner):
        """Not every version was tested in the run's time, and a retry overruns too."""
        from testudos.executor import deadline_skipped

        mock_runner.run.return_value = {
            "3.11": TestResult("3.11", success=True, return_code=0),
            "3.12": deadline_skipped("3.12"),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--deadline", "50m"])

        assert result.exit_code == 1
        assert "NOT STARTED (deadline passed)" in strip_ansi(result.stdout)

    def test_an_allowed_version_the_deadline_kept_from_starting_is_zero(
        self, temp_project, mock_runner
    ):
        """allow-failure: reported, and never fails the run -- whatever ended it."""
        from testudos.executor import deadline_skipped

        not_started = deadline_skipped("3.12")
        not_started.allowed_failure = True
        mock_runner.run.return_value = {
            "3.11": TestResult("3.11", success=True, return_code=0),
            "3.12": not_started,
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(
                app, ["run", str(temp_project), "--deadline", "50m", "--allow-failure", "3.12"]
            )

        assert result.exit_code == 0
        assert "NOT STARTED, ALLOWED (deadline passed)" in strip_ansi(result.stdout)

    def test_a_fail_fast_skip_keeps_the_failures_code(self, temp_project, mock_runner):
        mock_runner.run.return_value = {
            "3.11": TestResult("3.11", success=False, return_code=1),
            "3.12": TestResult("3.12", success=False, return_code=-2, skipped=True),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--fail-fast"])

        assert result.exit_code == 1

    def test_an_interrupt_after_a_deadline_skip_is_two(self, temp_project, mock_runner):
        from testudos.executor import deadline_skipped

        def skip_one_then_interrupt(_options, on_status_change=None):
            if on_status_change is not None:
                on_status_change("3.11", TestStatus.FAILED, deadline_skipped("3.11"))
            raise KeyboardInterrupt

        mock_runner.run.side_effect = skip_one_then_interrupt

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--deadline", "50m"])

        assert result.exit_code == 2

    def test_a_test_failure_wins_over_a_setup_failure(self, temp_project, mock_runner):
        mock_runner.run.return_value = {
            "3.11": TestResult("3.11", success=False, return_code=1),
            "3.12": TestResult("3.12", success=False, return_code=2, setup_failed=True),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

        assert result.exit_code == 1

    def test_the_classification(self):
        from testudos.cli_common import exit_code_for
        from testudos.config import ConfigValidationError
        from testudos.versions import VersionDataUnavailableError, VersionResolutionError

        assert exit_code_for(ConfigValidationError("x")) == 4
        assert exit_code_for(VersionResolutionError("x")) == 4
        assert exit_code_for(VersionDataUnavailableError("x")) == 3
        assert exit_code_for(RuntimeError("x")) == 3
        assert exit_code_for(None) == 3


class TestCrashes:
    """An exception nothing handled is testudos failing to run (#249)."""

    @staticmethod
    def _entry(monkeypatch, *args):
        from testudos import cli_common
        from testudos.cli import entrypoint

        monkeypatch.setattr(cli_common, "_json_target", (False, None))
        monkeypatch.setattr(sys, "argv", ["testudos", *args])
        with pytest.raises(SystemExit) as exited:
            entrypoint()
        return exited.value.code

    def test_a_crash_is_three_not_one(self, monkeypatch, capsys, temp_project, mock_runner):
        mock_runner.run.side_effect = RuntimeError("boom")

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            code = self._entry(monkeypatch, "run", str(temp_project), "-p", "3.11")

        assert code == 3
        assert "testudos crashed: RuntimeError: boom" in strip_ansi(capsys.readouterr().err)

    def test_a_crash_under_json_still_writes_the_document(
        self, monkeypatch, capsys, temp_project, mock_runner
    ):
        mock_runner.run.side_effect = RuntimeError("boom")

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            code = self._entry(
                monkeypatch, "run", str(temp_project), "-p", "3.11", "--format", "json"
            )

        assert code == 3
        payload = json.loads(capsys.readouterr().out)
        assert payload["success"] is False
        assert "RuntimeError: boom" in payload["error"]

    def test_a_crash_with_output_writes_the_document_there(
        self, monkeypatch, tmp_path, temp_project, mock_runner
    ):
        mock_runner.run.side_effect = RuntimeError("boom")
        output = tmp_path / "results.json"

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            code = self._entry(
                monkeypatch,
                *("run", str(temp_project), "-p", "3.11", "--format", "json", "-o", str(output)),
            )

        assert code == 3
        assert json.loads(output.read_text())["success"] is False

    def test_the_usage_error_class_is_the_one_typer_raises(self):
        """typer 0.26+ vendors click; catching `click.UsageError` caught nothing."""
        import typer

        from testudos.cli import _ClickException, _UsageError

        assert issubclass(typer.BadParameter, _UsageError)
        assert issubclass(_UsageError, _ClickException)

    def test_testudos_does_not_import_click(self):
        """click is not a dependency: typer 0.26+ does not install it."""
        import ast

        source = Path(__file__).resolve().parent.parent / "src" / "testudos"
        for module in source.glob("*.py"):
            for node in ast.walk(ast.parse(module.read_text())):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                else:
                    continue
                assert not any(n == "click" or n.startswith("click.") for n in names), module


class TestChangedSince:
    """Nothing affected is a successful run with nothing to do (#225)."""

    def test_nothing_affected_exits_zero(self, temp_project):
        with patch("testudos.cli.change_impact", return_value=ChangeImpact([], [temp_project])):
            result = runner.invoke(app, ["run", str(temp_project), "--changed-since", "main"])

        assert result.exit_code == 0
        assert "Nothing affected by changes since main" in strip_ansi(result.stdout)

    def test_nothing_affected_is_a_json_document(self, temp_project):
        with patch("testudos.cli.change_impact", return_value=ChangeImpact([], [temp_project])):
            result = runner.invoke(
                app, ["run", str(temp_project), "--changed-since", "main", "--format", "json"]
            )

        payload = json.loads(result.stdout)
        assert payload["success"] is True
        assert payload["not_affected"] == [str(temp_project)]
        # The shape of any other run of one named package, with nothing in it (#407).
        assert payload["results"] == {} and payload["versions_tested"] == []
        assert payload["affected_by"] == {} and "packages" not in payload
        assert payload["schema"] == SCHEMA_VERSION and "generated_by" in payload

    def test_nothing_affected_in_a_workspace_is_a_workspace_document(self, temp_project):
        with patch("testudos.cli.change_impact", return_value=ChangeImpact([], [temp_project])):
            result = runner.invoke(
                app,
                ["run", str(temp_project), "--discover", "--changed-since", "main"]
                + ["--format", "json"],
            )

        payload = json.loads(result.stdout)
        assert payload["success"] is True
        assert payload["packages"] == {} and payload["summary"]["total_packages"] == 0
        assert "results" not in payload


class TestChangedSinceReasons:
    """The JSON says why each package was kept (#258)."""

    def test_affected_by_is_in_the_document(self, temp_project, mock_runner):
        mock_runner.run.return_value = {"3.11": TestResult("3.11", success=True, return_code=0)}
        impact = ChangeImpact([temp_project], [], {temp_project.resolve(): "src/a.py changed"})

        with (
            patch("testudos.cli.change_impact", return_value=impact),
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(
                app,
                [
                    "run",
                    str(temp_project),
                    "-p",
                    "3.11",
                    "--changed-since",
                    "main",
                    "--format",
                    "json",
                ],
            )

        payload = json.loads(result.stdout)
        assert payload["affected_by"] == {str(temp_project.resolve()): "src/a.py changed"}

    def test_a_ref_that_cannot_be_compared_warns_and_plans_everything(self, temp_project):
        """A new branch's null `before` tests everything rather than exiting 4 (#297)."""
        impact = ChangeImpact(
            [temp_project],
            [],
            {temp_project.resolve(): "cannot compare against 0000"},
            fallback="Cannot compare against 0000, so every package is tested",
        )

        with patch("testudos.cli.change_impact", return_value=impact):
            result = runner.invoke(
                app,
                [
                    *("run", str(temp_project), "-p", "3.12", "--changed-since", "0000"),
                    *("--matrix", "package-version"),
                ],
            )

        assert result.exit_code == 0
        assert "Cannot compare against 0000" in strip_ansi(result.stderr)
        assert json.loads(result.stdout)["include"][0]["python"] == "3.12"


class TestAnInterruptedRunReportsWhatFinished:
    """An interrupt keeps the versions that finished, and says so (#248)."""

    @staticmethod
    def _finish_one_then_interrupt(_options, on_status_change=None):
        result = TestResult("3.11", success=True, return_code=0, duration=1.0)
        if on_status_change is not None:
            on_status_change("3.11", TestStatus.PASSED, result)
        raise KeyboardInterrupt

    def test_the_json_document_accounts_for_every_version(self, temp_project, mock_runner):
        mock_runner.run.side_effect = self._finish_one_then_interrupt

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--format", "json"])

        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["interrupted"] is True
        assert payload["results"]["3.11"]["success"] is True
        assert payload["results"]["3.12"]["interrupted"] is True

    def test_sigterm_is_held_off_before_reporting_starts(self, temp_project, mock_runner):
        """A cancelled CI job's SIGTERM follows its SIGINT within seconds. It is
        ignored from the moment the interrupt is caught, not only once
        reporting has begun."""
        import signal

        from testudos import multi_cli

        mock_runner.run.side_effect = self._finish_one_then_interrupt
        seen = []
        real_report = multi_cli._report

        def report(report, held):
            seen.append(signal.getsignal(signal.SIGTERM))
            real_report(report, held)

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch("testudos.multi_cli._report", side_effect=report),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--format", "json"])

        assert result.exit_code == 2
        assert seen == [signal.SIG_IGN]

    def test_the_table_shows_it(self, temp_project, mock_runner):
        mock_runner.run.side_effect = self._finish_one_then_interrupt

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

        assert result.exit_code == 2
        out = strip_ansi(result.stdout)
        assert "PASSED" in out and "INTERRUPTED" in out

    def test_every_version_gets_a_junit_report(self, temp_project, mock_runner):
        mock_runner.run.side_effect = self._finish_one_then_interrupt

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(
                app, ["run", str(temp_project), "--junit-xml", ".testudos/junit"]
            )

        assert result.exit_code == 2
        report = (temp_project / ".testudos" / "junit" / "3.12.xml").read_text()
        assert "<skipped" in report and "Interrupted" in report

    def test_a_workspace_reports_what_finished(self, tmp_path):
        paths = []
        for name in ("alpha", "beta"):
            pkg = tmp_path / name
            pkg.mkdir()
            (pkg / "pyproject.toml").write_text(
                f'[project]\nname = "{name}"\nversion = "0"\nrequires-python = ">=3.11"\n'
            )
            paths.append(pkg)

        async def run_async(options=None, on_status_change=None, limiter=None):
            if on_status_change is not None:
                on_status_change(
                    "3.11", TestStatus.PASSED, TestResult("3.11", success=True, return_code=0)
                )
            raise KeyboardInterrupt

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.runner.TestRunner.run_async", side_effect=run_async),
        ):
            result = runner.invoke(
                app,
                [
                    *("run", "--package", str(paths[0]), "--package", str(paths[1])),
                    *("-p", "3.11", "-p", "3.12", "--format", "json"),
                ],
            )

        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["interrupted"] is True
        alpha = payload["packages"]["alpha"]["results"]
        assert alpha["3.11"]["success"] is True
        assert alpha["3.12"]["interrupted"] is True
        assert all(r["interrupted"] for r in payload["packages"]["beta"]["results"].values())


class TestRunMatrix:
    """`run --matrix` plans with every selection option a run has (#293, #294)."""

    @pytest.fixture
    def workspace(self, tmp_path, monkeypatch):
        for name in ("alpha", "beta", "legacy"):
            pkg = tmp_path / name
            pkg.mkdir()
            (pkg / "pyproject.toml").write_text(
                f'[project]\nname = "{name}"\nversion = "0"\nrequires-python = ">=3.11"\n'
            )
        monkeypatch.chdir(tmp_path)
        return tmp_path

    def _matrix(self, *args):
        with (
            patch("testudos.cli.check_uv_available") as uv,
            patch("testudos.cli.run_workspace") as run_workspace,
        ):
            result = runner.invoke(app, ["run", "--discover", *args])
        assert not run_workspace.called and not uv.called, "a matrix runs nothing"
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)["include"]

    def test_selection_options_shape_the_matrix(self, workspace):
        entries = self._matrix("-p", "3.12", "--exclude", "legacy", "--matrix", "package")

        assert [e["package"] for e in entries] == ["alpha", "beta"]

    def test_allow_failure_marks_entries(self, workspace):
        entries = self._matrix(
            "-p", "3.12", "-p", "3.13", "--allow-failure", "3.13", "--matrix", "package-version"
        )

        assert {e["id"]: e["allow-failure"] for e in entries if e["package"] == "alpha"} == {
            "alpha-3.12": False,
            "alpha-3.13": True,
        }

    def test_a_package_entry_may_fail_only_if_all_its_versions_may(self, workspace):
        entries = self._matrix(
            "-p", "3.12", "-p", "3.13", "--allow-failure", "3.13", "--matrix", "package"
        )
        assert {e["allow-failure"] for e in entries} == {False}

        entries = self._matrix("-p", "3.13", "--allow-failure", "3.13", "--matrix", "package")
        assert {e["allow-failure"] for e in entries} == {True}

    def test_execution_options_and_test_arguments_are_accepted(self, workspace):
        entries = self._matrix(
            "-p",
            "3.12",
            "--matrix",
            "package-version",
            "--coverage",
            "--timeout",
            "60",
            "--no-fail-fast",
            "--format",
            "json",
            "--test-arg=-m",
            "--test-arg=not slow",
        )
        assert len(entries) == 3

    def test_nothing_affected_is_an_empty_matrix(self, workspace):
        impact = ChangeImpact([], [workspace / "alpha"])
        with patch("testudos.cli.change_impact", return_value=impact):
            entries = self._matrix("--changed-since", "main", "--matrix", "package")
        assert entries == []

    def test_an_unknown_granularity_is_a_usage_error(self, workspace):
        result = runner.invoke(app, ["run", "--matrix", "nope"])
        assert result.exit_code == 4
        assert json.loads(result.stdout)["success"] is False

    def test_one_entry_per_package_and_version(self, workspace):
        entries = self._matrix(
            "-p", "3.12", "-p", "3.13", "-x", "legacy", "--matrix", "package-version"
        )

        assert entries == [
            {"package": p, "path": p, "python": v, "id": f"{p}-{v}", "allow-failure": False}
            for p in ("alpha", "beta")
            for v in ("3.12", "3.13")
        ]

    def test_one_entry_per_package(self, workspace):
        entries = self._matrix("-p", "3.12", "-p", "3.13", "-x", "legacy", "--matrix", "package")

        assert [(e["package"], e["python"], e["versions"]) for e in entries] == [
            ("alpha", "all", "3.12 3.13"),
            ("beta", "all", "3.12 3.13"),
        ]

    def test_too_many_jobs_falls_back_to_packages(self, workspace, monkeypatch):
        monkeypatch.setattr("testudos.cli.GITHUB_MATRIX_LIMIT", 3)

        result = runner.invoke(
            app, ["run", "--discover", "-p", "3.12", "-p", "3.13", "--matrix", "package-version"]
        )

        assert [e["python"] for e in json.loads(result.stdout)["include"]] == ["all"] * 3
        assert "GitHub's limit" in strip_ansi(result.stderr)

    def test_a_package_that_cannot_be_planned_fails(self, workspace):
        (workspace / "beta" / "pyproject.toml").write_text(
            '[project]\nname = "beta"\nrequires-python = ">=3.11"\n'
            "[tool.testudos]\ntimeout = true\n"
        )

        result = runner.invoke(app, ["run", "--discover", "-p", "3.12", "--matrix", "package"])

        assert result.exit_code == 4
        assert json.loads(result.stdout)["success"] is False

    def test_configured_allowed_failures_are_marked(self, workspace):
        (workspace / "beta" / "pyproject.toml").write_text(
            '[project]\nname = "beta"\nversion = "0"\nrequires-python = ">=3.11"\n'
            '[tool.testudos]\nallow-failure = ["3.13"]\n'
        )

        entries = self._matrix("-p", "3.12", "-p", "3.13", "--matrix", "package-version")

        assert [e["id"] for e in entries if e["allow-failure"]] == ["beta-3.13"]

    def test_the_dry_run_says_what_may_fail(self, workspace):
        """What `plan --format json` reported beside the matrix: the dry run has it."""
        (workspace / "beta" / "pyproject.toml").write_text(
            '[project]\nname = "beta"\nversion = "0"\nrequires-python = ">=3.11"\n'
            '[tool.testudos]\nallow-failure = ["3.13"]\n'
        )

        result = runner.invoke(
            app,
            ["run", "--discover", "-p", "3.12", "-p", "3.13", "--dry-run", "--format", "json"],
        )

        packages = json.loads(result.stdout)["packages"]
        assert packages["alpha"]["allow_failure"] == []
        assert packages["beta"]["allow_failure"] == ["3.13"]
        assert packages["beta"]["versions"] == ["3.12", "3.13"]


class TestExtraTestArguments:
    """Test arguments from the command line, added to the configured ones (#265)."""

    @staticmethod
    def _dry_run(monkeypatch, capsys, *args):
        from testudos import cli_common
        from testudos.cli import entrypoint

        monkeypatch.setattr(cli_common, "_json_target", (False, None))
        monkeypatch.setattr(sys, "argv", ["testudos", *args])
        with pytest.raises(SystemExit) as exited:
            entrypoint()
        assert exited.value.code == 0
        return json.loads(capsys.readouterr().out)

    def test_everything_after_a_double_dash(self, monkeypatch, capsys, temp_project):
        payload = self._dry_run(
            monkeypatch,
            capsys,
            *("run", str(temp_project), "-p", "3.12", "--dry-run", "--format", "json"),
            *("--", "-m", "not slow", "-x"),
        )

        assert payload["test_args"] == ["-m", "not slow", "-x"]
        assert payload["commands"][0].endswith("pytest -m 'not slow' -x")

    def test_they_follow_the_configured_ones(self, monkeypatch, capsys, temp_project):
        pyproject = temp_project / "pyproject.toml"
        pyproject.write_text(pyproject.read_text() + 'test-args = ["-v"]\n')

        payload = self._dry_run(
            monkeypatch,
            capsys,
            *("run", str(temp_project), "-p", "3.12", "--dry-run", "--format", "json"),
            *("--test-arg", "-x"),
        )

        assert payload["test_args"] == ["-v", "-x"]

    def test_the_environment_is_split_as_a_shell_would(self, monkeypatch, capsys, temp_project):
        monkeypatch.setenv("TESTUDOS_TEST_ARGS", '-k "a or b"')

        payload = self._dry_run(
            monkeypatch,
            capsys,
            *("run", str(temp_project), "-p", "3.12", "--dry-run", "--format", "json"),
        )

        assert payload["test_args"] == ["-k", "a or b"]

    def test_the_command_line_wins_over_the_environment(self, monkeypatch, capsys, temp_project):
        monkeypatch.setenv("TESTUDOS_TEST_ARGS", "-k env")

        payload = self._dry_run(
            monkeypatch,
            capsys,
            *("run", str(temp_project), "-p", "3.12", "--dry-run", "--format", "json"),
            *("--", "-x"),
        )

        assert payload["test_args"] == ["-x"]

    def test_a_double_dash_elsewhere_is_a_usage_error(self, monkeypatch):
        from testudos.cli import entrypoint

        monkeypatch.setattr(sys, "argv", ["testudos", "versions", "--", "-x"])
        with pytest.raises(SystemExit) as exited:
            entrypoint()

        assert exited.value.code == 4


class TestAllowedFailuresInTheRun:
    """An allowed failure is reported and does not fail the run (#266)."""

    def test_the_exit_code_ignores_it_and_the_json_says_so(self, temp_project, mock_runner):
        mock_runner.run.return_value = {
            "3.13": TestResult("3.13", success=True, return_code=0),
            "3.15": TestResult("3.15", success=False, return_code=1, allowed_failure=True),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--format", "json"])

        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["success"] is True
        assert payload["results"]["3.15"]["allowed_failure"] is True
        assert payload["summary"]["allowed_failures"] == 1
        assert payload["summary"]["failed"] == 0

    def test_the_table_shows_it(self, temp_project, mock_runner):
        mock_runner.run.return_value = {
            "3.15": TestResult("3.15", success=False, return_code=1, allowed_failure=True),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project)])

        assert result.exit_code == 0
        out = strip_ansi(result.stdout)
        assert "FAILED, ALLOWED" in out and "failed but allowed to" in out

    def test_github_gets_a_warning_not_an_error(self, temp_project, mock_runner):
        mock_runner.run.return_value = {
            "3.15": TestResult("3.15", success=False, return_code=1, allowed_failure=True),
        }

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--ci-format", "github"])

        assert "::warning title=Python 3.15 failed (allowed)" in result.stdout
        assert "::error" not in result.stdout


class TestUvVersionAndUnpinnedRequirements:
    """An old uv exits 3; unpinned requirements are named in real runs (#307, #308)."""

    def _run(self, temp_project, mock_runner, *args, uv_problem=None):
        mock_runner.run.return_value = {"3.11": TestResult("3.11", success=True, return_code=0)}
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.cli.uv_version_problem", return_value=uv_problem),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            return runner.invoke(app, ["run", str(temp_project), "-p", "3.11", *args])

    def test_an_old_uv_could_not_run(self, temp_project, mock_runner):
        result = self._run(
            temp_project, mock_runner, "--format", "json", uv_problem=("uv 0.4.0 is too old", True)
        )

        assert result.exit_code == 3
        assert json.loads(result.stdout)["error"] == "uv 0.4.0 is too old"
        mock_runner.run.assert_not_called()

    def test_an_unreadable_version_warns_and_runs(self, temp_project, mock_runner):
        result = self._run(temp_project, mock_runner, uv_problem=("Could not tell", False))

        assert result.exit_code == 0
        assert "Could not tell" in strip_ansi(result.stderr)

    def test_a_dry_run_does_not_ask_uv(self, temp_project, mock_runner):
        with patch("testudos.cli.uv_version_problem") as asked:
            self._run(temp_project, mock_runner, "--dry-run")
        asked.assert_not_called()

    def test_a_real_run_names_unpinned_requirements(self, temp_project, mock_runner):
        mock_runner.config = TestudosConfig(test_dependencies=["pytest-mock"])

        result = self._run(temp_project, mock_runner, "--format", "json")

        assert result.exit_code == 0, result.output
        assert "pytest-mock" in strip_ansi(result.stderr)
        assert "resolved outside the lockfile" in strip_ansi(result.stderr)
        assert "pytest-mock" in json.loads(result.stdout)["unpinned_dependencies"]

    def test_require_pinned_refuses_the_run(self, temp_project, mock_runner):
        mock_runner.config = TestudosConfig(test_dependencies=["pytest-mock"])

        result = self._run(temp_project, mock_runner, "--require-pinned")

        assert result.exit_code == 4
        assert "require-pinned" in strip_ansi(result.stderr)
        mock_runner.run.assert_not_called()

    def test_require_pinned_from_the_environment(self, temp_project, mock_runner, monkeypatch):
        monkeypatch.setenv("TESTUDOS_REQUIRE_PINNED", "1")
        mock_runner.config = TestudosConfig(test_dependencies=["pytest-mock"])

        assert self._run(temp_project, mock_runner).exit_code == 4


class TestResolutionFromTheCommandLine:
    """--resolution and --no-sources reach the plan, from flags or the environment (#303, #305)."""

    def test_the_dry_run_says_what_it_resolves(self, temp_project, monkeypatch):
        monkeypatch.setenv("TESTUDOS_RESOLUTION", "lowest-direct")

        result = runner.invoke(
            app,
            [
                "run",
                str(temp_project),
                "-p",
                "3.12",
                "--no-sources",
                "--dry-run",
                "--format",
                "json",
            ],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert (payload["resolution"], payload["no_sources"]) == ("lowest-direct", True)
        assert "--resolution lowest-direct" in payload["commands"][0]
        assert "lowest-direct installs the oldest release of pytest" in strip_ansi(result.stderr)

    def test_an_unknown_resolution_is_a_usage_error(self, temp_project):
        result = runner.invoke(
            app, ["run", str(temp_project), "-p", "3.12", "--resolution", "newest", "--dry-run"]
        )
        assert result.exit_code == 4


class TestVersionOption:
    def test_it_prints_testudos_and_uv(self):
        from importlib.metadata import version

        result = runner.invoke(app, ["--version"])

        assert result.exit_code == 0, result.output
        assert result.stdout.splitlines() == [f"testudos {version('testudos')}", "uv 0.13.4"]


class TestReportingAfterTheRun:
    """Coverage reporting is part of the run: interruptible, and under its deadline."""

    def test_an_interrupt_during_coverage_still_reports_the_run(
        self, temp_project, mock_runner, tmp_path
    ):
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        mock_runner.versions = ["3.11"]
        junit = tmp_path / "junit"

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch(
                "testudos.coverage_cli.handle_coverage_reporting_async",
                side_effect=KeyboardInterrupt,
            ),
        ):
            result = runner.invoke(
                app,
                [
                    "run",
                    str(temp_project),
                    "--coverage",
                    "--format",
                    "json",
                    "--junit-xml",
                    str(junit),
                ],
            )

        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["interrupted"] is True
        assert payload["results"]["3.11"]["success"] is True, "the finished version is kept"
        assert list(junit.rglob("*.xml")), "the JUnit reports are still written"

    def test_coverage_reporting_gets_the_runs_deadline(self, temp_project, mock_runner):
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        mock_runner.versions = ["3.11"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch("testudos.multi_cli.report_coverage") as mock_report,
        ):
            runner.invoke(app, ["run", str(temp_project), "--coverage", "--deadline", "50m"])

        assert mock_report.call_args.kwargs["deadline_at"] is not None


class TestTestsThatRanOnline:
    """A version whose environment the cache could not rebuild is named, and recorded."""

    def test_it_is_warned_about_and_in_the_json(self, temp_project, mock_runner):
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, ran_online=True),
            "3.12": TestResult(version="3.12", success=True, return_code=0),
        }
        mock_runner.versions = ["3.11", "3.12"]

        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
        ):
            result = runner.invoke(app, ["run", str(temp_project), "--format", "json"])

        assert result.exit_code == 0, "running online is not a failure"
        warning = " ".join(strip_ansi(result.stderr).split())
        assert "Python 3.11: the environment could not be rebuilt offline" in warning
        assert "3.12" not in warning
        results = json.loads(result.stdout)["results"]
        assert results["3.11"]["ran_online"] is True
        assert "ran_online" not in results["3.12"]


class TestAnInterruptAnywhereInReporting:
    """The first interrupt ends the reporting step it arrives in; the rest still run."""

    def _invoke(self, temp_project, mock_runner, tmp_path):
        mock_runner.versions = ["3.11"]
        junit = tmp_path / "junit"
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
            patch("testudos.multi_cli.write_fallback_report", side_effect=KeyboardInterrupt),
        ):
            return runner.invoke(
                app,
                ["run", str(temp_project), "--format", "json", "--junit-xml", str(junit)],
            )

    def test_during_the_junit_reports_the_json_is_still_written(
        self, temp_project, mock_runner, tmp_path
    ):
        mock_runner.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }

        result = self._invoke(temp_project, mock_runner, tmp_path)

        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["interrupted"] is True
        assert payload["results"]["3.11"]["success"] is True

    def test_after_an_earlier_interrupt_a_second_one_stops_at_once(
        self, temp_project, mock_runner, tmp_path
    ):
        mock_runner.run.side_effect = KeyboardInterrupt

        result = self._invoke(temp_project, mock_runner, tmp_path)

        # click's standalone mode turns the KeyboardInterrupt into Abort; the
        # console script maps that to 2. Either way nothing more was written.
        assert result.exit_code != 0
        assert "interrupted" not in result.stdout
