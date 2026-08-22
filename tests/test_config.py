"""Tests for configuration loading."""

import pytest

from testudos.config import ConfigValidationError, TestudosConfig


@pytest.fixture
def temp_pyproject(tmp_path):
    """Create a temporary pyproject.toml for testing."""

    def _create(config_content: str = ""):
        pyproject = tmp_path / "pyproject.toml"
        content = "[project]\nname = 'test'\n"
        if config_content:
            content += "\n[tool.testudos]\n" + config_content
        pyproject.write_text(content)
        return pyproject

    return _create


class TestTestudosConfig:
    """Tests for TestudosConfig."""

    def test_default_config(self):
        """Test default configuration values."""
        config = TestudosConfig()

        assert config.python_versions is None
        assert config.test_command == "pytest"
        assert config.test_args == []
        assert config.parallel is False
        assert config.max_jobs is None

    def test_load_from_nonexistent_file(self):
        """Test loading from nonexistent file returns defaults."""
        config = TestudosConfig.from_pyproject("nonexistent.toml")

        assert config.python_versions is None
        assert config.test_command == "pytest"

    def test_load_from_file_without_tool_section(self, temp_pyproject):
        """Test loading from file without [tool.testudos] section."""
        pyproject = temp_pyproject()
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.python_versions is None
        assert config.test_command == "pytest"

    def test_load_python_versions(self, temp_pyproject):
        """Test loading python-versions from config."""
        pyproject = temp_pyproject('python-versions = ["3.11", "3.12"]')
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.python_versions == ["3.11", "3.12"]

    def test_default_include_prerelease(self):
        """Test that include_prerelease defaults to False."""
        config = TestudosConfig()

        assert config.include_prerelease is False

    def test_load_include_prerelease(self, temp_pyproject):
        """Test loading include-prerelease from config."""
        pyproject = temp_pyproject("include-prerelease = true")
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.include_prerelease is True

    def test_load_python_versions_with_prerelease(self, temp_pyproject):
        """Test loading python-versions containing a pre-release version."""
        pyproject = temp_pyproject('python-versions = ["3.13", "3.14rc1"]')
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.python_versions == ["3.13", "3.14rc1"]

    def test_default_offline(self):
        """Test that offline defaults to False."""
        config = TestudosConfig()

        assert config.offline is False

    def test_load_offline(self, temp_pyproject):
        """Test loading offline from config."""
        pyproject = temp_pyproject("offline = true")
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.offline is True

    def test_load_test_command(self, temp_pyproject):
        """Test loading test-command from config."""
        pyproject = temp_pyproject('test-command = "python -m unittest"')
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.test_command == "python -m unittest"

    def test_load_test_args(self, temp_pyproject):
        """Test loading test-args from config."""
        pyproject = temp_pyproject('test-args = ["-v", "--tb=short"]')
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.test_args == ["-v", "--tb=short"]

    def test_load_parallel(self, temp_pyproject):
        """Test loading parallel flag from config."""
        pyproject = temp_pyproject("parallel = true")
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.parallel is True

    def test_load_max_jobs(self, temp_pyproject):
        """Test loading max-jobs from config."""
        pyproject = temp_pyproject("max-jobs = 4")
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.max_jobs == 4

    def test_load_max_concurrency(self, temp_pyproject):
        """Test loading max-concurrency from config."""
        pyproject = temp_pyproject("max-concurrency = 6")
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.max_concurrency == 6

    def test_max_concurrency_must_be_at_least_one(self, temp_pyproject):
        """A ceiling of zero would stall the run rather than bound it."""
        pyproject = temp_pyproject("max-concurrency = 0")

        with pytest.raises(ConfigValidationError, match="must be at least 1"):
            TestudosConfig.from_pyproject(pyproject)

    def test_load_full_config(self, temp_pyproject):
        """Test loading complete configuration."""
        config_content = """
python-versions = ["3.11", "3.12", "3.13"]
test-command = "pytest"
test-args = ["-v", "--cov=mypackage"]
parallel = true
max-jobs = 3
"""
        pyproject = temp_pyproject(config_content)
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.python_versions == ["3.11", "3.12", "3.13"]
        assert config.test_command == "pytest"
        assert config.test_args == ["-v", "--cov=mypackage"]
        assert config.parallel is True
        assert config.max_jobs == 3
