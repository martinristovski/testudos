"""A requires-python floor below every supported cycle is reported (#306)."""

import json
from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet
from typer.testing import CliRunner

from testudos.cli import app
from testudos.config import ConfigValidationError, TestudosConfig
from testudos.runner import TestRunner
from testudos.versions import (
    SupportedVersion,
    VersionResolutionError,
    VersionSource,
    describe_cycles,
    untested_admitted,
)

SUPPORTED = [SupportedVersion(f"3.{m}", latest=f"3.{m}.1") for m in (11, 12, 13, 14)]


class TestUntestedAdmitted:
    @pytest.mark.parametrize(
        ("requires", "expected"),
        [
            (">=3.9", ["3.9", "3.10"]),
            (">=3.10.4", ["3.10"]),
            (">=3.11", []),
            ("~=3.12", []),
            (">=3.8,<3.10", ["3.8", "3.9"]),
            (">=3", [f"3.{m}" for m in range(11)]),
        ],
    )
    def test_the_cycles_admitted_below_every_supported_one(self, requires, expected):
        assert untested_admitted(SpecifierSet(requires), SUPPORTED) == expected

    def test_variants_and_pypy_do_not_set_the_floor(self):
        supported = [SupportedVersion("pypy3.10"), SupportedVersion("3.13t"), *SUPPORTED[1:]]
        assert untested_admitted(SpecifierSet(">=3.11"), supported) == ["3.11"]

    def test_no_specifier_and_no_supported_cycles_say_nothing(self):
        assert untested_admitted(SpecifierSet(""), SUPPORTED) == []
        assert untested_admitted(SpecifierSet(">=3.9"), []) == []

    def test_a_long_run_is_described_as_a_range(self):
        assert describe_cycles(["3.9", "3.10"]) == "3.9, 3.10"
        assert describe_cycles([f"3.{m}" for m in range(11)]) == "3.0 to 3.10"


def _project(tmp_path: Path, requires: str = ">=3.9", tool: str = "") -> Path:
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "x"\nversion = "0"\nrequires-python = "{requires}"\n{tool}'
    )
    return tmp_path


def _runner(path: Path, **kwargs: object) -> TestRunner:
    return TestRunner(
        path, supported_versions=SUPPORTED, version_source=VersionSource.API, **kwargs
    )


class TestThePolicy:
    def test_the_default_warns(self, tmp_path):
        runner = _runner(_project(tmp_path))

        assert runner.versions == ["3.11", "3.12", "3.13", "3.14"]
        assert runner.untested_admitted == ["3.9", "3.10"]
        warning = runner.untested_floor_warning
        assert warning is not None
        assert ">=3.9" in warning and "3.9, 3.10" in warning and "python-versions" in warning

    def test_ignore_silences_it(self, tmp_path):
        runner = _runner(_project(tmp_path, tool='[tool.testudos]\nuntested-floor = "ignore"\n'))
        _ = runner.versions
        assert runner.untested_floor_warning is None

    def test_error_stops_the_run(self, tmp_path):
        runner = _runner(_project(tmp_path, tool='[tool.testudos]\nuntested-floor = "error"\n'))
        with pytest.raises(VersionResolutionError, match="3.9, 3.10"):
            _ = runner.versions

    def test_an_organisation_sets_it_and_a_project_overrides_it(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_UNTESTED_FLOOR", "error")
        with pytest.raises(VersionResolutionError):
            _ = _runner(_project(tmp_path)).versions

        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "x"\nversion = "0"\nrequires-python = ">=3.9"\n'
            '[tool.testudos]\nuntested-floor = "warn"\n'
        )
        assert _runner(tmp_path).versions

    def test_an_invalid_environment_value_is_an_error(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_UNTESTED_FLOOR", "loud")
        with pytest.raises(VersionResolutionError, match="TESTUDOS_UNTESTED_FLOOR"):
            _ = _runner(_project(tmp_path)).versions

    def test_named_versions_are_a_deliberate_choice(self, tmp_path):
        runner = _runner(_project(tmp_path), explicit_versions=["3.12"])
        _ = runner.versions
        assert runner.untested_admitted == [] and runner.untested_floor_warning is None

    def test_an_invalid_configuration_value_is_refused(self, tmp_path):
        with pytest.raises(ConfigValidationError, match="untested-floor"):
            TestudosConfig.from_pyproject(
                _project(tmp_path, tool='[tool.testudos]\nuntested-floor = "loud"\n')
                / "pyproject.toml"
            )


class TestTheCommandLine:
    """Against the suite's canned endoflife.date data, whatever its oldest cycle."""

    runner = CliRunner()

    def test_versions_warns_and_lists_them_in_json(self, tmp_path):
        result = self.runner.invoke(
            app, ["versions", str(_project(tmp_path, ">=3.5")), "--format", "json"]
        )

        assert result.exit_code == 0, result.output
        untested = json.loads(result.stdout)["untested_admitted"]
        assert untested[:2] == ["3.5", "3.6"]
        assert "admits 3.5 to" in result.stderr and "past end of life" in result.stderr

    def test_a_run_warns(self, tmp_path):
        result = self.runner.invoke(app, ["run", str(_project(tmp_path, ">=3.5")), "--dry-run"])

        assert result.exit_code == 0, result.output
        assert "admits 3.5 to" in result.stderr

    def test_a_floor_that_is_tested_says_nothing(self, tmp_path):
        result = self.runner.invoke(app, ["run", str(_project(tmp_path, ">=3.13")), "--dry-run"])
        assert "admits" not in result.stderr

    def test_the_error_policy_is_a_usage_error(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_UNTESTED_FLOOR", "error")
        result = self.runner.invoke(app, ["run", str(_project(tmp_path, ">=3.5")), "--dry-run"])
        assert result.exit_code == 4


class TestAUvWorkspaceWithMixedFloors:
    """uv holds a member to every member's requires-python (#375).

    A cycle the member admits and a sibling's floor rules out failed its
    setup on every run, with uv's "no interpreter found" for an error.
    """

    @staticmethod
    def _workspace(tmp_path: Path, core: str = ">=3.12", app: str = ">=3.13") -> Path:
        (tmp_path / "pyproject.toml").write_text('[tool.uv.workspace]\nmembers = ["packages/*"]\n')
        for name, requires in (("core", core), ("app", app)):
            member = tmp_path / "packages" / name
            member.mkdir(parents=True)
            (member / "pyproject.toml").write_text(
                f'[project]\nname = "{name}"\nversion = "0"\nrequires-python = "{requires}"\n'
            )
        return tmp_path / "packages" / "core"

    def test_a_cycle_a_sibling_rules_out_is_not_planned_and_is_reported(self, tmp_path):
        runner = _runner(self._workspace(tmp_path))

        assert runner.versions == ["3.13", "3.14"]
        assert runner.untested_admitted == ["3.12"]
        warning = runner.untested_floor_warning
        assert warning is not None
        assert "admits 3.12, which its uv workspace's requires-python" in warning
        assert ">=3.13" in warning

    def test_the_member_that_sets_the_floor_has_nothing_to_report(self, tmp_path):
        core = self._workspace(tmp_path)
        runner = _runner(core.parent / "app")

        assert runner.versions == ["3.13", "3.14"]
        assert runner.untested_floor_warning is None

    def test_error_makes_it_fatal(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_UNTESTED_FLOOR", "error")

        with pytest.raises(VersionResolutionError, match="uv workspace"):
            _ = _runner(self._workspace(tmp_path)).versions

    def test_named_versions_are_used_as_given(self, tmp_path):
        runner = _runner(self._workspace(tmp_path), explicit_versions=["3.12"])

        assert runner.versions == ["3.12"]
        assert runner.untested_admitted == []

    def test_a_workspace_that_leaves_no_version_says_so(self, tmp_path):
        runner = _runner(self._workspace(tmp_path, core=">=3.11,<3.13", app=">=3.13"))

        with pytest.raises(VersionResolutionError, match="its uv workspace's"):
            _ = runner.versions

    def test_both_kinds_of_untested_cycle_are_one_warning(self, tmp_path):
        runner = _runner(self._workspace(tmp_path, core=">=3.9"))

        assert runner.versions == ["3.13", "3.14"]
        assert runner.untested_admitted == ["3.9", "3.10", "3.11", "3.12"]
        warning = runner.untested_floor_warning
        assert warning is not None
        assert "past end of life" in warning and "uv workspace" in warning
