"""Tests for configurable coverage source directories.

This module tests the coverage-source configuration feature including:
- Config validation and loading from pyproject.toml
- Command building with custom coverage source directories
- RunOptions/RunPlan propagation
- Config fallback in TestRunner.plan()
- CLI flag wiring
"""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from testudos.cli import app
from testudos.config import ConfigValidationError, TestudosConfig, validate_config
from testudos.executor import TestResult, _build_test_command
from testudos.runner import RunOptions, RunPlan, TestRunner

cli_runner = CliRunner()


class TestConfigValidation:
    """Tests for config validation of coverage-source."""

    def test_validate_config_coverage_source_valid(self):
        """Test validation of a valid coverage-source list."""
        config = {"coverage-source": ["mypackage", "src/other"]}
        warnings = validate_config(config)
        assert warnings == []

    def test_validate_config_coverage_source_not_strings(self):
        """Test validation of coverage-source with non-strings."""
        config = {"coverage-source": [123, "src"]}
        with pytest.raises(ConfigValidationError) as exc_info:
            validate_config(config)
        assert "coverage-source" in str(exc_info.value)
        assert "list of strings" in str(exc_info.value)

    def test_validate_config_coverage_source_not_list(self):
        """Test validation rejects a non-list value."""
        config = {"coverage-source": "src"}
        with pytest.raises(ConfigValidationError) as exc_info:
            validate_config(config)
        assert "coverage-source" in str(exc_info.value)


class TestConfigLoading:
    """Tests for loading coverage-source config from TestudosConfig."""

    def test_config_defaults(self):
        """Test that coverage_source defaults to an empty list."""
        config = TestudosConfig()
        assert config.coverage_source == []

    def test_config_from_pyproject(self, tmp_path):
        """Test loading coverage-source config from pyproject.toml."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("""
[tool.testudos]
coverage = true
coverage-source = ["mypackage", "src/other"]
""")

        config = TestudosConfig.from_pyproject(pyproject)
        assert config.coverage_source == ["mypackage", "src/other"]

    def test_config_from_pyproject_no_coverage_source(self, tmp_path):
        """Test that coverage_source defaults to [] when not specified."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("""
[tool.testudos]
coverage = true
""")

        config = TestudosConfig.from_pyproject(pyproject)
        assert config.coverage_source == []


class TestBuildTestCommand:
    """Tests for command building with custom coverage source directories."""

    def test_build_command_default_source(self):
        """Test that coverage defaults to 'src' when not specified."""
        cmd = _build_test_command(
            version="3.11",
            test_command="pytest",
            test_args=[],
            coverage=True,
        )
        assert "--source=src" in cmd

    def test_build_command_custom_source(self):
        """Test that a custom coverage source directory is used."""
        cmd = _build_test_command(
            version="3.11",
            test_command="pytest",
            test_args=[],
            coverage=True,
            coverage_source=["mypackage"],
        )
        assert "--source=mypackage" in cmd

    def test_build_command_multiple_sources(self):
        """Test that multiple coverage source directories are joined."""
        cmd = _build_test_command(
            version="3.11",
            test_command="pytest",
            test_args=[],
            coverage=True,
            coverage_source=["pkg1", "pkg2"],
        )
        assert "--source=pkg1,pkg2" in cmd


class TestRunPlanWithCoverageSource:
    """Tests for RunPlan with coverage_source."""

    def test_run_plan_includes_coverage_source_in_commands(self, tmp_path):
        """Test that RunPlan._build_command includes custom coverage source."""
        plan = RunPlan(
            versions=["3.11"],
            test_command="pytest",
            test_args=[],
            working_dir=tmp_path,
            parallel=False,
            max_jobs=None,
            coverage=True,
            coverage_source=["mypackage", "src/other"],
        )
        cmd_str = plan.commands[0]
        assert "--source=mypackage,src/other" in cmd_str

    def test_run_plan_default_coverage_source(self, tmp_path):
        """Test that RunPlan falls back to 'src' when coverage_source is unset."""
        plan = RunPlan(
            versions=["3.11"],
            test_command="pytest",
            test_args=[],
            working_dir=tmp_path,
            parallel=False,
            max_jobs=None,
            coverage=True,
        )
        cmd_str = plan.commands[0]
        assert "--source=src" in cmd_str


class TestRunOptionsWithCoverageSource:
    """Tests for RunOptions with coverage_source."""

    def test_run_options_default(self):
        """Test that RunOptions.coverage_source defaults to None."""
        options = RunOptions()
        assert options.coverage_source is None

    def test_run_options_with_coverage_source(self):
        """Test RunOptions with coverage_source set."""
        options = RunOptions(coverage_source=["mypackage"])
        assert options.coverage_source == ["mypackage"]


class TestRunnerPlanCoverageSourceFallback:
    """Tests for TestRunner.plan() falling back to config coverage_source."""

    def test_plan_uses_config_when_options_unset(self, tmp_path):
        """Test that config coverage-source is used when RunOptions doesn't set it."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("""
[tool.testudos]
coverage = true
coverage-source = ["mypackage"]
python-versions = ["3.11"]
""")
        runner = TestRunner(project_path=tmp_path)
        plan = runner.plan(RunOptions())
        assert plan.coverage_source == ["mypackage"]

    def test_plan_options_override_config(self, tmp_path):
        """Test that RunOptions.coverage_source overrides config."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("""
[tool.testudos]
coverage = true
coverage-source = ["mypackage"]
python-versions = ["3.11"]
""")
        runner = TestRunner(project_path=tmp_path)
        plan = runner.plan(RunOptions(coverage_source=["override"]))
        assert plan.coverage_source == ["override"]

    def test_plan_no_config_no_options(self, tmp_path):
        """Test that coverage_source is None when neither options nor config set it."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("""
[tool.testudos]
coverage = true
python-versions = ["3.11"]
""")
        runner = TestRunner(project_path=tmp_path)
        plan = runner.plan(RunOptions())
        assert plan.coverage_source is None


class TestCLICoverageSourceFlag:
    """Tests for the --coverage-source CLI flag."""

    @pytest.fixture
    def temp_project(self, tmp_path):
        """Create a temporary project directory with pyproject.toml and a src dir."""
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
        (tmp_path / "src").mkdir()
        (tmp_path / "mypackage").mkdir()
        return tmp_path

    @pytest.fixture
    def mock_runner(self):
        """Create a mock TestRunner."""
        mock = MagicMock(spec=TestRunner)
        mock.versions = ["3.11"]
        mock.config = TestudosConfig()
        mock.plan.return_value = RunPlan(
            versions=["3.11"],
            test_command="pytest",
            test_args=[],
            working_dir=Path("."),
            parallel=False,
            max_jobs=None,
        )
        mock.run.return_value = {
            "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.0),
        }
        return mock

    def test_coverage_source_passed_to_run_options(self, temp_project, mock_runner):
        """Test that --coverage-source is forwarded to RunOptions via plan()."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.cli.check_coverage_available", return_value=True),
            patch("testudos.cli.TestRunner", return_value=mock_runner),
        ):
            result = cli_runner.invoke(
                app,
                [
                    "run",
                    str(temp_project),
                    "--coverage",
                    "--coverage-source",
                    "mypackage",
                    "--dry-run",
                ],
            )

        assert result.exit_code == 0
        options = mock_runner.plan.call_args[0][0]
        assert options.coverage_source == ["mypackage"]

    def test_coverage_source_multiple_values(self, temp_project, mock_runner):
        """Test that --coverage-source can be repeated for multiple directories."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.cli.check_coverage_available", return_value=True),
            patch("testudos.cli.TestRunner", return_value=mock_runner),
        ):
            result = cli_runner.invoke(
                app,
                [
                    "run",
                    str(temp_project),
                    "--coverage",
                    "--coverage-source",
                    "src",
                    "--coverage-source",
                    "mypackage",
                    "--dry-run",
                ],
            )

        assert result.exit_code == 0
        options = mock_runner.plan.call_args[0][0]
        assert options.coverage_source == ["src", "mypackage"]

    def test_warns_on_missing_coverage_source_dir(self, temp_project, mock_runner):
        """Test that a warning is printed for a nonexistent coverage source directory."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.cli.check_coverage_available", return_value=True),
            patch("testudos.cli.TestRunner", return_value=mock_runner),
        ):
            result = cli_runner.invoke(
                app,
                [
                    "run",
                    str(temp_project),
                    "--coverage",
                    "--coverage-source",
                    "does-not-exist",
                    "--dry-run",
                ],
            )

        assert result.exit_code == 0
        assert "does-not-exist" in result.stdout

    def test_no_warning_when_coverage_source_exists(self, temp_project, mock_runner):
        """Test that no warning is printed when the coverage source directory exists."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.cli.check_coverage_available", return_value=True),
            patch("testudos.cli.TestRunner", return_value=mock_runner),
        ):
            result = cli_runner.invoke(
                app,
                [
                    "run",
                    str(temp_project),
                    "--coverage",
                    "--coverage-source",
                    "mypackage",
                    "--dry-run",
                ],
            )

        assert result.exit_code == 0
        assert "Warning" not in result.stdout
