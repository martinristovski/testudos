"""Tests for configuration loading."""

import warnings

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


class TestBooleansAreNotIntegers:
    """bool subclasses int, so every numeric setting used to accept one.

    The range checks did not catch it either -- True < 1 is False -- so
    `max-jobs = true` validated and became 1, and `timeout = true` became a
    one-second timeout that fails a real suite for reasons that look nothing
    like a config typo.
    """

    @pytest.mark.parametrize(
        "setting",
        ["max-jobs", "max-concurrency", "timeout", "coverage-fail-under"],
    )
    @pytest.mark.parametrize("literal", ["true", "false"])
    def test_a_boolean_is_rejected_for_a_numeric_setting(self, temp_pyproject, setting, literal):
        pyproject = temp_pyproject(f"{setting} = {literal}\n")

        with pytest.raises(ConfigValidationError, match="got bool"):
            TestudosConfig.from_pyproject(pyproject)

    def test_the_error_names_the_types_it_wanted(self, temp_pyproject):
        pyproject = temp_pyproject("timeout = true\n")

        with pytest.raises(ConfigValidationError, match="expected int or float or null"):
            TestudosConfig.from_pyproject(pyproject)

    @pytest.mark.parametrize(
        "setting",
        ["parallel", "coverage", "offline", "include-prerelease", "no-index"],
    )
    def test_a_boolean_setting_still_takes_a_boolean(self, temp_pyproject, setting):
        pyproject = temp_pyproject(f"{setting} = true\n")

        assert TestudosConfig.from_pyproject(pyproject) is not None

    def test_numbers_still_work(self, temp_pyproject):
        pyproject = temp_pyproject("max-jobs = 4\ntimeout = 30.5\n")

        config = TestudosConfig.from_pyproject(pyproject)

        assert config.max_jobs == 4
        assert config.timeout == 30.5


class TestTheSectionMustBeATable:
    """`testudos = "x"` under [tool] is valid TOML, and was an AttributeError."""

    @pytest.mark.parametrize("value", ['"pytest"', '["pytest"]', "1"])
    def test_a_non_table_section_is_named(self, tmp_path, value):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(f"[project]\nname = 'test'\n\n[tool]\ntestudos = {value}\n")

        with pytest.raises(ConfigValidationError, match=r"\[tool.testudos\] must be a table"):
            TestudosConfig.from_pyproject(pyproject)

    def test_a_non_table_tool_is_no_configuration(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("tool = 1\n[project]\nname = 'test'\n")

        assert TestudosConfig.from_pyproject(pyproject) == TestudosConfig()


class TestUnknownKeysAreRecorded:
    """An unknown key is a warning the CLI prints, naming the file.

    Regression: it went through `warnings.warn`, which named runner.py
    rather than the pyproject.toml with the typo, printed once however many
    packages shared it, and was silenced by PYTHONWARNINGS=ignore.
    """

    def test_the_warning_names_the_file_and_the_key(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[project]\nname = 'x'\n\n[tool.testudos]\nparralel = true\n")

        config = TestudosConfig.from_pyproject(pyproject)

        assert config.warnings == [f"{pyproject}: Unknown configuration key: 'parralel'"]

    def test_no_python_warning_is_emitted(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[project]\nname = 'x'\n\n[tool.testudos]\nparralel = true\n")

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            TestudosConfig.from_pyproject(pyproject)

    def test_warnings_do_not_affect_equality(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[project]\nname = 'x'\n\n[tool.testudos]\nparralel = true\n")

        assert TestudosConfig.from_pyproject(pyproject) == TestudosConfig()


class TestDependencySelectionKeys:
    """test-groups, test-extras, locked, frozen, exclude-newer (#209-#211)."""

    def _load(self, tmp_path, body: str) -> TestudosConfig:
        path = tmp_path / "pyproject.toml"
        path.write_text(f"[tool.testudos]\n{body}\n")
        return TestudosConfig.from_pyproject(path)

    def test_loaded(self, tmp_path):
        config = self._load(
            tmp_path,
            'test-groups = ["test", "lint"]\ntest-extras = ["fast"]\nlocked = true\n'
            'exclude-newer = "2026-10-01"',
        )

        assert config.test_groups == ["test", "lint"]
        assert config.test_extras == ["fast"]
        assert config.locked is True
        assert config.frozen is False
        assert config.exclude_newer == "2026-10-01"
        assert config.warnings == []

    @pytest.mark.parametrize("key", ["test-groups", "test-extras"])
    @pytest.mark.parametrize("value", ['["-x"]', '["has space"]', "[1]", '"test"'])
    def test_bad_names_are_rejected(self, tmp_path, key, value):
        with pytest.raises(ConfigValidationError, match=key):
            self._load(tmp_path, f"{key} = {value}")

    def test_locked_and_frozen_conflict(self, tmp_path):
        with pytest.raises(ConfigValidationError, match="cannot both be true"):
            self._load(tmp_path, "locked = true\nfrozen = true")


class TestVersionPolicyKeys:
    def test_loaded(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text(
            '[tool.testudos]\nstrict-versions = true\npython-preference = "only-managed"\n'
        )

        config = TestudosConfig.from_pyproject(path)

        assert config.strict_versions is True
        assert config.python_preference == "only-managed"

    def test_bad_preference(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text('[tool.testudos]\npython-preference = "newest"\n')

        with pytest.raises(ConfigValidationError, match="python-preference"):
            TestudosConfig.from_pyproject(path)


class TestTimeoutZeroDisables:
    def test_zero_is_accepted(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text("[tool.testudos]\ntimeout = 0\n")

        assert TestudosConfig.from_pyproject(path).timeout == 0

    def test_negative_is_rejected(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text("[tool.testudos]\ntimeout = -1\n")

        with pytest.raises(ConfigValidationError, match="timeout"):
            TestudosConfig.from_pyproject(path)


class TestChangedSinceRules:
    """[tool.testudos.changed-since] is a known table with a checked shape (#258)."""

    def test_a_valid_table_loads_without_warnings(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text('[tool.testudos.changed-since]\nignore = ["*.md"]\nglobal = ["uv.lock"]\n')

        assert TestudosConfig.from_pyproject(path).warnings == []

    def test_an_unknown_rule_is_an_error(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text('[tool.testudos.changed-since]\nexclude = ["*.md"]\n')

        with pytest.raises(ConfigValidationError, match="Unknown key.*exclude"):
            TestudosConfig.from_pyproject(path)

    def test_a_rule_must_be_a_list_of_strings(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text("[tool.testudos.changed-since]\nglobal = [1]\n")

        with pytest.raises(ConfigValidationError, match="list of path globs"):
            TestudosConfig.from_pyproject(path)
