"""Tests for configuration loading."""

import os
import tomllib
from types import MappingProxyType
from unittest.mock import patch

import pytest

from testudos.config import (
    ConfigValidationError,
    TestudosConfig,
    find_workspace_root,
    load_toml,
    read_toml,
    removed_variables,
    toml_strings,
    toml_table,
)


class TestTomlWalkers:
    """The one way every reader of a pyproject.toml walks it."""

    DATA = {"tool": {"uv": {"workspace": {"members": ["a"]}}, "poetry": "not a table"}}

    def test_the_table_at_the_keys(self):
        assert toml_table(self.DATA, "tool", "uv", "workspace") == {"members": ["a"]}

    @pytest.mark.parametrize(
        "keys",
        [("project",), ("tool", "missing", "deeper"), ("tool", "poetry"), ("tool", "poetry", "x")],
        ids=["missing", "missing-midway", "not-a-table", "through-a-non-table"],
    )
    def test_anything_else_is_an_empty_table(self, keys):
        assert toml_table(self.DATA, *keys) == {}

    def test_no_keys_is_the_value_itself_if_it_is_a_table(self):
        assert toml_table(self.DATA) is self.DATA
        assert toml_table(["not", "a", "table"]) == {}

    def test_a_read_only_view_is_walked_like_the_table(self):
        """What a caller wraps load_toml's shared table in to keep it unmodified."""
        view = MappingProxyType(self.DATA)

        assert toml_table(view, "tool", "uv", "workspace") == {"members": ["a"]}
        assert toml_table(view) is view

    def test_nesting_too_deep_to_parse_reads_as_an_empty_file(self, tmp_path):
        """tomllib reports it as a RecursionError rather than a decode error."""
        path = tmp_path / "pyproject.toml"
        path.write_text("a = " + "[" * 5000 + "]" * 5000 + "\n")

        assert read_toml(path) == {}

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(["a", {"include-group": "g"}, 3, "b"], ["a", "b"]), ("a", []), (None, [])],
    )
    def test_strings_keeps_the_strings_of_an_array(self, value, expected):
        assert toml_strings(value) == expected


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

    @pytest.mark.parametrize(
        ("setting", "instead"),
        [("max-jobs = 4", "max-concurrency"), ("coverage-combine = false", "always combined")],
    )
    def test_a_removed_key_says_what_replaced_it(self, temp_pyproject, setting, instead):
        """Ignored, a setting that stopped applying is a run that changed unannounced (#413)."""
        with pytest.raises(ConfigValidationError, match="was removed") as exc_info:
            TestudosConfig.from_pyproject(temp_pyproject(setting))

        assert instead in str(exc_info.value)

    @pytest.mark.parametrize(
        ("name", "instead"),
        [
            ("TESTUDOS_JOBS", "TESTUDOS_MAX_CONCURRENCY"),
            ("TESTUDOS_NO_TIMEOUT", "TESTUDOS_TIMEOUT=0"),
        ],
    )
    def test_a_removed_variable_says_what_replaced_it(self, name, instead):
        (message,) = removed_variables({name: "1"})

        assert message.startswith(f"{name} was removed") and instead in message
        assert removed_variables({name: ""}) == []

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
"""
        pyproject = temp_pyproject(config_content)
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.python_versions == ["3.11", "3.12", "3.13"]
        assert config.test_command == "pytest"
        assert config.test_args == ["-v", "--cov=mypackage"]
        assert config.parallel is True


class TestBooleansAreNotIntegers:
    """bool subclasses int, so every numeric setting used to accept one.

    The range checks did not catch it either -- True < 1 is False -- so
    `max-concurrency = true` validated and became 1, and `timeout = true` became a
    one-second timeout that fails a real suite for reasons that look nothing
    like a config typo.
    """

    @pytest.mark.parametrize(
        "setting",
        ["max-concurrency", "timeout", "coverage-fail-under"],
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
        ["parallel", "coverage", "offline", "include-prerelease", "no-sources"],
    )
    def test_a_boolean_setting_still_takes_a_boolean(self, temp_pyproject, setting):
        pyproject = temp_pyproject(f"{setting} = true\n")

        assert TestudosConfig.from_pyproject(pyproject) is not None

    def test_numbers_still_work(self, temp_pyproject):
        pyproject = temp_pyproject("max-concurrency = 4\ntimeout = 30.5\n")

        config = TestudosConfig.from_pyproject(pyproject)

        assert config.max_concurrency == 4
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


class TestUnknownKeysAreRefused:
    """An unknown key stops the load: ignored, a mistyped gate is a gate left off (#369)."""

    @staticmethod
    def _error(tmp_path, body: str) -> str:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(f"[project]\nname = 'x'\n\n[tool.testudos]\n{body}\n")
        with pytest.raises(ConfigValidationError) as exc_info:
            TestudosConfig.from_pyproject(pyproject)
        return str(exc_info.value)

    def test_an_underscore_for_a_hyphen_names_the_key_meant(self, tmp_path):
        error = self._error(tmp_path, "strict_versions = true")

        assert error == (
            "Unknown configuration key: 'strict_versions' (did you mean 'strict-versions'?)"
        )

    def test_a_misspelling_names_the_nearest_key(self, tmp_path):
        assert "'parralel' (did you mean 'parallel'?)" in self._error(tmp_path, "parralel = true")

    def test_a_key_like_nothing_gets_no_suggestion(self, tmp_path):
        assert self._error(tmp_path, "zzz = 1") == "Unknown configuration key: 'zzz'"

    def test_every_unknown_key_is_named_at_once(self, tmp_path):
        error = self._error(tmp_path, "strict_versions = true\nrequire_pinned = true")

        assert "'strict_versions'" in error and "'require_pinned'" in error

    def test_a_workspace_root_that_is_not_a_package_is_checked_too(self, tmp_path):
        """Members inherit the root's settings, so its typo is each member's error."""
        (tmp_path / "pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["a"]\n\n[tool.testudos]\nstrict_versions = true\n'
        )
        member = tmp_path / "a" / "pyproject.toml"
        member.parent.mkdir()
        member.write_text("[project]\nname = 'a'\n")

        with pytest.raises(ConfigValidationError) as exc_info:
            TestudosConfig.from_pyproject(member)

        assert str(exc_info.value).startswith(f"{tmp_path / 'pyproject.toml'}: Unknown")

    def test_validation_can_be_skipped(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[tool.testudos]\nparralel = true\n")

        assert TestudosConfig.from_pyproject(pyproject, validate=False) == TestudosConfig()


class TestDependencySelectionKeys:
    """test-groups, test-extras, locked, frozen (#209-#211)."""

    def _load(self, tmp_path, body: str) -> TestudosConfig:
        path = tmp_path / "pyproject.toml"
        path.write_text(f"[tool.testudos]\n{body}\n")
        return TestudosConfig.from_pyproject(path)

    def test_loaded(self, tmp_path):
        config = self._load(
            tmp_path,
            'test-groups = ["test", "lint"]\ntest-extras = ["fast"]\nlocked = true',
        )

        assert config.test_groups == ["test", "lint"]
        assert config.test_extras == ["fast"]
        assert config.locked is True
        assert config.frozen is False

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
        path.write_text("[tool.testudos]\nstrict-versions = true\n")

        config = TestudosConfig.from_pyproject(path)

        assert config.strict_versions is True


class TestRemovedUvSettings:
    """A key that only passed through to uv is an error naming uv's own spelling.

    Ignored, it would send installs to PyPI or drop a cutoff without a word.
    """

    @pytest.mark.parametrize(
        ("line", "replacement"),
        [
            ('default-index = "https://pypi.internal.example/simple"', "UV_DEFAULT_INDEX"),
            ('index = ["https://pypi.internal.example/simple"]', "UV_INDEX"),
            ('find-links = ["wheels"]', "UV_FIND_LINKS"),
            ("no-index = true", "no-index = true in [tool.uv]"),
            ('index-strategy = "first-index"', "UV_INDEX_STRATEGY"),
            ('exclude-newer = "2026-10-01"', "UV_EXCLUDE_NEWER"),
            ('python-preference = "only-managed"', "UV_PYTHON_PREFERENCE"),
        ],
    )
    def test_each_names_its_replacement(self, temp_pyproject, line, replacement):
        key = line.split(" = ")[0]

        with pytest.raises(ConfigValidationError) as e:
            TestudosConfig.from_pyproject(temp_pyproject(f"{line}\n"))

        assert f"'{key}' was removed" in str(e.value)
        assert replacement in str(e.value)

    def test_every_one_is_named(self, temp_pyproject):
        pyproject = temp_pyproject('exclude-newer = "2026-10-01"\nno-index = false\n')

        with pytest.raises(ConfigValidationError, match="'no-index'.*'exclude-newer'"):
            TestudosConfig.from_pyproject(pyproject)

    def test_one_inherited_from_the_workspace_root(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["member"]\n'
            '[tool.testudos]\ndefault-index = "https://pypi.internal.example/simple"\n'
        )
        (tmp_path / "member").mkdir()
        member = tmp_path / "member" / "pyproject.toml"
        member.write_text("[project]\nname = 'member'\n")

        with pytest.raises(ConfigValidationError) as e:
            TestudosConfig.from_pyproject(member)

        assert str(tmp_path / "pyproject.toml") in str(e.value)
        assert "UV_DEFAULT_INDEX" in str(e.value)

    def test_it_says_where_uv_reads_tool_uv(self, tmp_path):
        """Outside a uv workspace, a member with a [tool.uv] of its own ignores the root's.

        So "put it in [tool.uv]" alone would send that member's installs to PyPI.
        """
        (tmp_path / "pyproject.toml").write_text(
            '[tool.testudos.workspace]\nmembers = ["member"]\n'
            '[tool.testudos]\nindex = ["https://pypi.internal.example/simple"]\n'
        )
        (tmp_path / "member").mkdir()
        member = tmp_path / "member" / "pyproject.toml"
        member.write_text("[project]\nname = 'member'\n[tool.uv]\npackage = true\n")

        with pytest.raises(ConfigValidationError) as e:
            TestudosConfig.from_pyproject(member)

        assert "a member with its own does not see the root's" in str(e.value)
        assert "UV_* variables reach every package" in str(e.value)

    def test_the_variables(self):
        from testudos.config import removed_variables

        messages = removed_variables(
            {"TESTUDOS_EXCLUDE_NEWER": "2026-10-01", "TESTUDOS_INDEX": " ", "UV_INDEX": "x"}
        )

        assert len(messages) == 1
        assert messages[0].startswith("TESTUDOS_EXCLUDE_NEWER was removed")
        assert "UV_EXCLUDE_NEWER" in messages[0]

    def test_only_variables_that_existed(self):
        """find-links, no-index and index-strategy were never variables."""
        from testudos.config import removed_variables

        assert not removed_variables(
            {"TESTUDOS_FIND_LINKS": "x", "TESTUDOS_NO_INDEX": "1", "TESTUDOS_INDEX_STRATEGY": "x"}
        )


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

    def test_a_valid_table_loads(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text('[tool.testudos.changed-since]\nignore = ["*.md"]\nglobal = ["uv.lock"]\n')

        assert TestudosConfig.from_pyproject(path) == TestudosConfig()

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


class TestATomlFileIsParsedOncePerVersion:
    """read_toml(): a workspace's packages share files, so each is parsed once,
    and again whenever it changes."""

    def test_it_is_parsed_once(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text('[project]\nname = "a"\n')

        with patch("testudos.config.tomllib.load", wraps=tomllib.load) as load:
            first = read_toml(path)
            second = read_toml(path)

        assert first == {"project": {"name": "a"}}
        assert second is first
        assert load.call_count == 1

    def test_an_edited_file_is_read_again(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text('[project]\nname = "a"\n')
        assert read_toml(path) == {"project": {"name": "a"}}

        path.write_text('[project]\nname = "b"\n')
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

        assert read_toml(path) == {"project": {"name": "b"}}

    def test_a_replaced_file_is_read_again_at_the_same_size_and_time(self, tmp_path):
        """An editor that saves by renaming a new file over the old one leaves
        a new inode, which is all that changes when the save lands within one
        timestamp tick."""
        path = tmp_path / "pyproject.toml"
        path.write_text('[project]\nname = "a"\n')
        assert read_toml(path) == {"project": {"name": "a"}}
        before = path.stat()

        replacement = tmp_path / "pyproject.toml.new"
        replacement.write_text('[project]\nname = "b"\n')
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(replacement, path)

        assert read_toml(path) == {"project": {"name": "b"}}

    def test_a_missing_or_malformed_file_is_empty(self, tmp_path):
        broken = tmp_path / "broken.toml"
        broken.write_text("not = [toml")

        assert read_toml(tmp_path / "missing.toml") == {}
        assert read_toml(broken) == {}

    def test_load_toml_raises_what_read_toml_hides(self, tmp_path):
        broken = tmp_path / "pyproject.toml"
        broken.write_text("not = [toml")

        with pytest.raises(tomllib.TOMLDecodeError):
            load_toml(broken)
        with pytest.raises(tomllib.TOMLDecodeError):
            TestudosConfig.from_pyproject(broken)
        with pytest.raises(FileNotFoundError):
            load_toml(tmp_path / "missing.toml")

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
    def test_a_file_that_could_not_be_read_is_read_once_it_can_be(self, tmp_path):
        """A chmod changes nothing the cache is keyed on, so a failed read is
        not kept."""
        root = tmp_path / "pyproject.toml"
        root.write_text('[tool.uv.workspace]\nmembers = ["libs/*"]\n')
        member = tmp_path / "libs" / "a"
        member.mkdir(parents=True)

        root.chmod(0)
        try:
            assert read_toml(root) == {}
            assert find_workspace_root(member) is None
        finally:
            root.chmod(0o644)

        assert read_toml(root) == {"tool": {"uv": {"workspace": {"members": ["libs/*"]}}}}
        assert find_workspace_root(member) == tmp_path.resolve()

    def test_a_config_s_lists_are_its_own(self, tmp_path):
        """The parsed table is shared by every reader of the file."""
        path = tmp_path / "pyproject.toml"
        path.write_text('[tool.testudos]\ntest-args = ["-v"]\n')

        TestudosConfig.from_pyproject(path).test_args.append("-x")

        assert TestudosConfig.from_pyproject(path).test_args == ["-v"]
        assert read_toml(path) == {"tool": {"testudos": {"test-args": ["-v"]}}}
