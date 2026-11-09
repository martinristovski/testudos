"""Tests for configurable coverage source directories.

This module tests the coverage-source configuration feature including:
- Config validation and loading from pyproject.toml
- Command building with custom coverage source directories
- RunOptions/RunPlan propagation
- Config fallback in TestRunner.plan()
- CLI flag wiring
"""

import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from testudos.cli import app
from testudos.config import ConfigValidationError, TestudosConfig, validate_config
from testudos.coverage import detect_coverage_source, missing_coverage_sources
from testudos.coverage_cli import resolve_coverage_settings
from testudos.executor import TestResult, build_test_command
from testudos.runner import RunOptions, RunPlan, TestRunner

cli_runner = CliRunner()


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from text."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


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


class TestDetectCoverageSource:
    """What gets measured when no coverage source is configured.

    ``["src"]`` used to be assumed unconditionally, downstream of the only
    check against the filesystem. On a flat-layout project that measured a
    directory that did not exist: coverage collected nothing, every report
    format then failed, and nothing in the output mentioned ``src``.
    """

    @staticmethod
    def _project(tmp_path, pyproject="", **tree):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "probe"\nversion = "0.1.0"\n' + pyproject
        )
        for name, is_package in tree.items():
            if is_package:
                (tmp_path / name).mkdir()
                (tmp_path / name / "__init__.py").touch()
            else:
                (tmp_path / f"{name}.py").touch()
        return tmp_path

    def test_src_layout_is_still_src(self, tmp_path):
        (tmp_path / "src").mkdir()
        assert detect_coverage_source(self._project(tmp_path)) == ["src"]

    def test_flat_package_is_measured_by_name(self, tmp_path):
        assert detect_coverage_source(self._project(tmp_path, mypkg=True)) == ["mypkg"]

    def test_single_module_is_named_without_its_extension(self, tmp_path):
        """coverage --source takes directories or importable names."""
        assert detect_coverage_source(self._project(tmp_path, mymod=False)) == ["mymod"]

    def test_tests_and_docs_are_not_sources(self, tmp_path):
        project = self._project(tmp_path, mypkg=True, tests=True, docs=True, conftest=False)
        assert detect_coverage_source(project) == ["mypkg"]

    def test_a_declared_hatch_package_wins(self, tmp_path):
        project = self._project(
            tmp_path,
            '\n[tool.hatch.build.targets.wheel]\npackages = ["src/probe"]\n',
            other=True,
        )
        (project / "src" / "probe").mkdir(parents=True)
        assert detect_coverage_source(project) == ["src/probe"]

    def test_a_declared_package_that_does_not_exist_is_ignored(self, tmp_path):
        project = self._project(
            tmp_path,
            '\n[tool.hatch.build.targets.wheel]\npackages = ["src/gone"]\n',
            mypkg=True,
        )
        assert detect_coverage_source(project) == ["mypkg"]

    def test_setuptools_where_is_read(self, tmp_path):
        project = self._project(tmp_path, '\n[tool.setuptools.packages.find]\nwhere = ["lib"]\n')
        (project / "lib").mkdir()
        assert detect_coverage_source(project) == ["lib"]

    def test_nothing_detectable_falls_back_to_src(self, tmp_path):
        """The caller then warns, because that src does not exist."""
        assert detect_coverage_source(self._project(tmp_path)) == ["src"]

    def test_a_malformed_pyproject_does_not_raise(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("{not toml")
        (tmp_path / "mypkg").mkdir()
        (tmp_path / "mypkg" / "__init__.py").touch()
        assert detect_coverage_source(tmp_path) == ["mypkg"]


class TestDetectionReadsEveryBackend:
    """Poetry, flit, PDM and hatch's global table declare packages too.

    Regression: only hatchling's wheel target and setuptools were read, so
    those layouts fell through to a ``src/`` that does not exist in them --
    coverage measured nothing, the run still exited 0, and every report
    failed with "No data to report".
    """

    @staticmethod
    def _project(tmp_path, pyproject, *dirs, files=()):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "probe"\nversion = "0.1.0"\n' + pyproject
        )
        for name in dirs:
            path = tmp_path / name
            path.mkdir(parents=True)
            (path / "__init__.py").touch()
        for name in files:
            (tmp_path / name).touch()
        return tmp_path

    def test_poetry_include_and_from_become_a_path(self, tmp_path):
        project = self._project(
            tmp_path,
            '\n[tool.poetry]\npackages = [{include = "mypkg", from = "lib"}]\n',
            "lib/mypkg",
        )
        assert detect_coverage_source(project) == ["lib/mypkg"]

    def test_poetry_include_without_from(self, tmp_path):
        project = self._project(
            tmp_path, '\n[tool.poetry]\npackages = [{include = "mypkg"}]\n', "mypkg"
        )
        assert detect_coverage_source(project) == ["mypkg"]

    def test_poetry_glob_includes_are_left_to_the_layout_scan(self, tmp_path):
        project = self._project(
            tmp_path, '\n[tool.poetry]\npackages = [{include = "my*"}]\n', "mypkg"
        )
        assert detect_coverage_source(project) == ["mypkg"]

    def test_flit_module_name_is_read(self, tmp_path):
        project = self._project(
            tmp_path, '\n[tool.flit.module]\nname = "mypkg"\n', "mypkg", "vendor"
        )
        assert detect_coverage_source(project) == ["mypkg"]

    def test_pdm_includes_are_read(self, tmp_path):
        project = self._project(
            tmp_path, '\n[tool.pdm.build]\nincludes = ["mypkg", "extra/*.py"]\n', "mypkg"
        )
        assert detect_coverage_source(project) == ["mypkg"]

    def test_hatchs_global_build_table_is_read(self, tmp_path):
        """`[tool.hatch.build] packages` applies to every target."""
        project = self._project(
            tmp_path, '\n[tool.hatch.build]\npackages = ["pkgdir"]\n', "pkgdir", "vendor"
        )
        assert detect_coverage_source(project) == ["pkgdir"]

    def test_the_project_root_is_never_a_source(self, tmp_path):
        """`where = ["."]` is setuptools' documented default.

        `--source=.` measures tests/, noxfile.py and anything else lying
        around, diluting the total until the threshold means nothing.
        """
        project = self._project(
            tmp_path,
            '\n[tool.setuptools.packages.find]\nwhere = ["."]\n',
            "mypkg",
            "tests",
        )
        assert detect_coverage_source(project) == ["mypkg"]

    def test_a_py_modules_entry_survives_the_existence_check(self, tmp_path):
        """`py-modules = ["mymod"]` is on disk as mymod.py."""
        project = self._project(
            tmp_path, '\n[tool.setuptools]\npy-modules = ["mymod"]\n', files=("mymod.py",)
        )
        assert detect_coverage_source(project) == ["mymod"]

    def test_a_namespace_package_is_found(self, tmp_path):
        """PEP 420: no __init__.py at the namespace root."""
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "probe"\nversion = "0.1.0"\n')
        (tmp_path / "myns" / "sub").mkdir(parents=True)
        (tmp_path / "myns" / "sub" / "__init__.py").touch()

        assert detect_coverage_source(tmp_path) == ["myns"]

    def test_declarations_are_deduplicated_in_order(self, tmp_path):
        project = self._project(
            tmp_path,
            '\n[tool.hatch.build]\npackages = ["mypkg"]\n\n[tool.flit.module]\nname = "mypkg"\n',
            "mypkg",
        )
        assert detect_coverage_source(project) == ["mypkg"]


class TestResolvedSourceIsTheWarnedSource:
    """One value is both checked against the filesystem and measured."""

    @staticmethod
    def _flat_project(tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            """[project]
name = "flatpkg"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
coverage = true
"""
        )
        (tmp_path / "flatpkg").mkdir()
        (tmp_path / "flatpkg" / "__init__.py").touch()
        return tmp_path

    def test_settings_carry_the_resolved_default(self, tmp_path):
        project = self._flat_project(tmp_path)
        settings = resolve_coverage_settings(
            TestudosConfig(), None, None, None, None, project_path=project
        )
        assert settings.source == ["flatpkg"]

    def test_a_flat_project_measures_itself_not_src(self, tmp_path):
        project = self._flat_project(tmp_path)
        result = cli_runner.invoke(app, ["run", str(project), "--offline", "--dry-run"])

        assert result.exit_code == 0, result.stdout
        assert "--source=flatpkg" in strip_ansi(result.stdout).replace("\n", "")

    def test_a_missing_source_stops_the_run_however_it_was_chosen(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            """[project]
name = "empty"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
coverage = true
"""
        )
        result = cli_runner.invoke(app, ["run", str(tmp_path), "--offline", "--dry-run"])

        assert result.exit_code == 4
        output = strip_ansi(result.stderr).replace("\n", " ")
        assert "Coverage source not found" in output
        assert "coverage-source" in output


def _coverage_reads(project: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What coverage's own reader takes the project's config to measure."""
    from coverage.config import read_coverage_config

    monkeypatch.chdir(project)
    config = read_coverage_config(True, lambda _msg: None)
    return list(dict.fromkeys([*(config.source or []), *config.source_pkgs, *config.source_dirs]))


_SOURCE_YES = '[tool.coverage.run]\nsource = ["yes"]\n'

# (files, what the config says to measure), each checked against coverage's reader.
_CONFIG_CASES = {
    "pyproject.toml": ({"pyproject.toml": _SOURCE_YES}, ["yes"]),
    "pyproject.toml, all three settings": (
        {
            "pyproject.toml": "[tool.coverage.run]\n"
            'source = ["a"]\nsource_pkgs = ["b", "c.d"]\nsource_dirs = ["lib"]\n'
        },
        ["a", "b", "c.d", "lib"],
    ),
    ".coveragerc [run]": ({".coveragerc": "[run]\nsource = mypkg\n"}, ["mypkg"]),
    ".coveragerc [coverage:run], a multi-line list": (
        {".coveragerc": "[coverage:run]\nsource =\n    a,\n    b, c\n"},
        ["a", "b", "c"],
    ),
    ".coveragerc: [coverage:run] shadows [run]": (
        {".coveragerc": "[coverage:run]\nbranch = true\n[run]\nsource = shadowed\n"},
        [],
    ),
    ".coveragerc.toml [run]": ({".coveragerc.toml": '[run]\nsource = ["mypkg"]\n'}, ["mypkg"]),
    ".coveragerc.toml [tool.coverage.run]": (
        {".coveragerc.toml": '[tool.coverage.run]\nsource_pkgs = ["mypkg"]\n'},
        ["mypkg"],
    ),
    "setup.cfg": ({"setup.cfg": "[coverage:run]\nsource = mypkg\n"}, ["mypkg"]),
    "tox.ini": ({"tox.ini": "[coverage:run]\nsource_pkgs = mypkg\n"}, ["mypkg"]),
    "setup.cfg's bare [run] is not coverage's": (
        {"setup.cfg": "[run]\nsource = no\n", "pyproject.toml": _SOURCE_YES},
        ["yes"],
    ),
    "an empty .coveragerc is still the config": (
        {".coveragerc": "", "pyproject.toml": _SOURCE_YES},
        [],
    ),
    ".coveragerc before .coveragerc.toml": (
        {".coveragerc": "[run]\nsource = rc\n", ".coveragerc.toml": '[run]\nsource = ["toml"]\n'},
        ["rc"],
    ),
    "setup.cfg with any coverage setting is the config": (
        {"setup.cfg": "[coverage:report]\nfail_under = 80\n", "pyproject.toml": _SOURCE_YES},
        [],
    ),
    "setup.cfg with [coverage:paths] is the config": (
        {
            "setup.cfg": "[coverage:paths]\nsource =\n    src/\n    */site-packages/\n",
            "pyproject.toml": _SOURCE_YES,
        },
        [],
    ),
    "setup.cfg without coverage settings is passed over": (
        {
            "setup.cfg": "[metadata]\nname = probe\n",
            "tox.ini": "[coverage:run]\nsource = fromtox\n",
            "pyproject.toml": _SOURCE_YES,
        },
        ["fromtox"],
    ),
    "setup.cfg before tox.ini": (
        {
            "setup.cfg": "[coverage:run]\nsource = cfg\n",
            "tox.ini": "[coverage:run]\nsource = tox\n",
        },
        ["cfg"],
    ),
    "pyproject.toml without coverage": ({"pyproject.toml": '[project]\nname = "x"\n'}, []),
    "variables, TOML": (
        {"pyproject.toml": '[tool.coverage.run]\nsource = ["$TESTUDOS_TEST_PKG", "a$$b"]\n'},
        ["fromenv", "a$b"],
    ),
    "variables, INI": (
        {".coveragerc": "[run]\nsource = ${TESTUDOS_TEST_UNSET-fallback}, $TESTUDOS_TEST_UNSET\n"},
        ["fallback"],
    ),
}


class TestTheProjectsCoverageConfig:
    """What the project's own coverage config says to measure is what is measured.

    The file is the one coverage would read, so the files measured, the
    percentage, and a ``fail_under`` calibrated in the project's own CI all
    carry over.
    """

    @staticmethod
    def _project(tmp_path, files):
        for name, text in files.items():
            (tmp_path / name).write_text(text)
        return tmp_path

    @pytest.mark.parametrize(("files", "expected"), _CONFIG_CASES.values(), ids=_CONFIG_CASES)
    def test_the_file_and_values_are_the_ones_coverage_reads(
        self, tmp_path, monkeypatch, files, expected
    ):
        from testudos.coverage import _project_coverage_source

        monkeypatch.setenv("TESTUDOS_TEST_PKG", "fromenv")
        monkeypatch.delenv("TESTUDOS_TEST_UNSET", raising=False)
        project = self._project(tmp_path, files)

        assert _project_coverage_source(project) == expected
        assert _coverage_reads(project, monkeypatch) == expected, "coverage disagrees"

    def test_coverage_rcfile_names_the_file(self, tmp_path, monkeypatch):
        from testudos.coverage import _project_coverage_source

        project = self._project(
            tmp_path, {"ci.cfg": "[run]\nsource = fromci\n", ".coveragerc": "[run]\nsource = no\n"}
        )
        monkeypatch.setenv("COVERAGE_RCFILE", "ci.cfg")

        assert _project_coverage_source(project) == ["fromci"]
        assert _coverage_reads(project, monkeypatch) == ["fromci"]

    @pytest.mark.parametrize(
        "files",
        [
            {".coveragerc": "[run\nbroken", "pyproject.toml": _SOURCE_YES},
            {"setup.cfg": "[coverage:run]\nsource = a\nsource = b\n"},
            {"pyproject.toml": "[tool.coverage.run\n"},
        ],
        ids=["unparsable .coveragerc", "duplicate option", "unparsable pyproject.toml"],
    )
    def test_a_config_that_does_not_parse_leaves_it_to_the_layout(self, tmp_path, files):
        """coverage stops at such a file too, rather than reading the next."""
        project = self._project(tmp_path, files)
        (project / "mypkg").mkdir()
        (project / "mypkg" / "__init__.py").touch()

        assert detect_coverage_source(project) == ["mypkg"]

    def test_the_projects_config_wins_over_the_layout(self, tmp_path):
        project = self._project(
            tmp_path,
            {
                "pyproject.toml": '[tool.hatch.build]\npackages = ["src/probe"]\n'
                '[tool.coverage.run]\nsource_pkgs = ["probe"]\n'
            },
        )
        (project / "src" / "probe").mkdir(parents=True)

        assert detect_coverage_source(project) == ["probe"]

    def test_testudos_own_settings_win_over_the_projects(self, tmp_path):
        project = self._project(
            tmp_path, {"pyproject.toml": '[tool.coverage.run]\nsource = ["mypkg"]\n'}
        )

        def resolved(config, cli=None):
            return resolve_coverage_settings(config, None, None, None, cli, project).source

        assert resolved(TestudosConfig()) == ["mypkg"]
        assert resolved(TestudosConfig(coverage_source=["other"])) == ["other"]
        assert resolved(TestudosConfig(coverage_source=["other"]), cli=["cli"]) == ["cli"]


class TestAProjectConfiguredSourceRuns:
    """A project's own source is shown, measured and checked like any other."""

    @staticmethod
    def _project(tmp_path, coverage_run):
        (tmp_path / "pyproject.toml").write_text(
            f"""[project]
name = "mypkg"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
coverage = true

[tool.coverage.run]
{coverage_run}
"""
        )
        (tmp_path / "src" / "mypkg").mkdir(parents=True)
        (tmp_path / "src" / "mypkg" / "__init__.py").touch()
        return tmp_path

    @staticmethod
    def _dry_run(project, *args):
        result = cli_runner.invoke(app, ["run", str(project), "--offline", "--dry-run", *args])
        return result, strip_ansi(result.stdout + result.stderr).replace("\n", "")

    def test_an_import_name_in_a_src_layout(self, tmp_path):
        """`mypkg` is no directory at the root: coverage imports it."""
        project = self._project(tmp_path, 'source = ["mypkg"]')

        result, output = self._dry_run(project)

        assert result.exit_code == 0, output
        assert "--source=mypkg " in output
        assert missing_coverage_sources(project, ["mypkg"]) == []

    def test_source_pkgs_are_measured_and_never_looked_for(self, tmp_path):
        """A package from another distribution has no path in the project."""
        project = self._project(tmp_path, 'source_pkgs = ["mypkg", "mypkg_plugins.core"]')

        result, output = self._dry_run(project)

        assert result.exit_code == 0, output
        assert "--source=mypkg,mypkg_plugins.core " in output

    def test_a_configured_path_that_does_not_exist_still_stops_the_run(self, tmp_path):
        project = self._project(tmp_path, 'source = ["lib/gone"]\nsource_dirs = ["missing"]')

        result, output = self._dry_run(project)

        assert result.exit_code == 4
        assert "Coverage source not found: lib/gone, missing" in output

    def test_a_name_the_project_does_not_configure_is_still_checked(self, tmp_path):
        project = self._project(tmp_path, 'source_pkgs = ["mypkg"]')

        result, output = self._dry_run(project, "--coverage-source", "typo")

        assert result.exit_code == 4
        assert "Coverage source not found: typo" in output

    @pytest.mark.parametrize("configured", ['source = ["src/mypkg"]', 'source = ["mypkg"]'])
    def test_no_editable_measures_it_by_import_name(self, tmp_path, configured):
        """The installed package runs from site-packages, mapped back to src/."""
        from testudos.executor import _installed_roots

        project = self._project(tmp_path, configured)
        plan = RunPlan(working_dir=project, versions=["3.11"], coverage=True, editable=False)

        assert "--source=mypkg" in plan.command_args[0]
        assert _installed_roots(plan) == [str(project / "src")]
        result, output = self._dry_run(project, "--no-editable")
        assert result.exit_code == 0, output
        assert "--source=mypkg " in output


class TestBuildTestCommand:
    """Tests for command building with custom coverage source directories."""

    def test_coverage_is_pinned_to_the_runs_version(self, tmp_path, monkeypatch):
        """The env that writes the data gets the version that will read it (#254)."""
        monkeypatch.delenv("TESTUDOS_COVERAGE_VERSION", raising=False)
        from testudos.coverage import DEFAULT_COVERAGE_VERSION

        cmd = build_test_command(
            RunPlan(test_command="pytest", coverage=True, working_dir=tmp_path), "3.11"
        )

        assert f"coverage=={DEFAULT_COVERAGE_VERSION}" in cmd

    def test_the_version_can_be_chosen(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_COVERAGE_VERSION", "7.10.2")

        cmd = build_test_command(
            RunPlan(test_command="pytest", coverage=True, working_dir=tmp_path), "3.11"
        )

        assert "coverage==7.10.2" in cmd
        assert any(a.startswith("--rcfile=") for a in cmd)

    def test_build_command_default_source(self, tmp_path):
        """With no source configured, the project's layout decides."""
        (tmp_path / "src").mkdir()
        cmd = build_test_command(
            RunPlan(test_command="pytest", test_args=[], coverage=True, working_dir=tmp_path),
            "3.11",
        )
        assert "--source=src" in cmd

    def test_build_command_default_source_on_a_flat_layout(self, tmp_path):
        """A flat project measures its own module, not a src/ it lacks."""
        (tmp_path / "mypkg").mkdir()
        (tmp_path / "mypkg" / "__init__.py").touch()
        cmd = build_test_command(
            RunPlan(test_command="pytest", test_args=[], coverage=True, working_dir=tmp_path),
            "3.11",
        )
        assert "--source=mypkg" in cmd

    def test_build_command_custom_source(self):
        """Test that a custom coverage source directory is used."""
        cmd = build_test_command(
            RunPlan(
                test_command="pytest", test_args=[], coverage=True, coverage_source=["mypackage"]
            ),
            "3.11",
        )
        assert "--source=mypackage" in cmd

    def test_build_command_multiple_sources(self):
        """Test that multiple coverage source directories are joined."""
        cmd = build_test_command(
            RunPlan(
                test_command="pytest", test_args=[], coverage=True, coverage_source=["pkg1", "pkg2"]
            ),
            "3.11",
        )
        assert "--source=pkg1,pkg2" in cmd


class TestThePlanOwnsItsLists:
    """A plan must not share mutable state with the config it came from.

    In a workspace that config is held for the whole run and re-read
    afterwards for coverage settings, so one `plan.test_args.append(...)`
    would quietly rewrite the package's configuration for every later reader.
    """

    @staticmethod
    def _config():
        return TestudosConfig(
            test_args=["-v"],
            test_dependencies=["pytest-mock"],
            coverage_source=["src"],
        )

    @pytest.mark.parametrize(
        ("field", "config_attr"),
        [
            ("test_args", "test_args"),
            ("test_dependencies", "test_dependencies"),
            ("coverage_source", "coverage_source"),
        ],
    )
    def test_mutating_the_plan_leaves_the_config_alone(self, field, config_attr):
        config = self._config()
        before = list(getattr(config, config_attr))
        plan = RunPlan.from_options(["3.12"], Path("."), config, RunOptions())

        getattr(plan, field).append("mutated")

        assert getattr(config, config_attr) == before

    def test_the_callers_version_list_is_not_aliased_either(self):
        versions = ["3.12"]
        plan = RunPlan.from_options(versions, Path("."), self._config(), RunOptions())

        plan.versions.append("3.13")

        assert versions == ["3.12"]

    def test_the_values_still_reach_the_plan(self):
        """Copying must not lose anything."""
        plan = RunPlan.from_options(["3.12"], Path("."), self._config(), RunOptions())

        assert plan.test_args == ["-v"]
        assert plan.test_dependencies == ["pytest-mock"]
        assert plan.coverage_source == ["src"]

    def test_an_empty_config_list_still_reads_as_absent(self):
        plan = RunPlan.from_options(["3.12"], Path("."), TestudosConfig(), RunOptions())

        assert plan.coverage_source is None

    def test_a_cli_list_is_copied_too(self):
        options = RunOptions(coverage_source=["cli"])
        plan = RunPlan.from_options(["3.12"], Path("."), TestudosConfig(), options)

        assert plan.coverage_source is not None
        plan.coverage_source.append("mutated")

        assert options.coverage_source == ["cli"]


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
        mock.untested_floor_warning = None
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
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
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
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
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

    def test_a_missing_coverage_source_dir_stops_the_run(self, temp_project, mock_runner):
        """Nothing would be measured, so the run does not start."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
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

        assert result.exit_code == 4
        assert "does-not-exist" in result.stderr

    def test_no_warning_when_coverage_source_exists(self, temp_project, mock_runner):
        """Test that no warning is printed when the coverage source directory exists."""
        with (
            patch("testudos.cli.check_uv_available", return_value=True),
            patch("testudos.multi_runner.TestRunner", return_value=mock_runner),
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
