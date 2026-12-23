"""Tests for what coverage measures.

This module tests:
- coverage-source validation and loading from pyproject.toml
- Layout detection
- The choice the run's rcfile makes: testudos' own source, the project's
  coverage config as coverage read it, or the layout; and --no-editable
- The existence check on testudos' own source
- RunOptions/RunPlan propagation and CLI flag wiring
"""

import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from testudos.cli import app
from testudos.config import ConfigValidationError, TestudosConfig, validate_config
from testudos.coverage import INSTALLED_ALIAS, detect_coverage_source
from testudos.coverage_cli import SOURCE_FROM_CLI, SOURCE_FROM_CONFIG, resolve_coverage_settings
from testudos.executor import Ending, TestResult
from testudos.plan import RunOptions, RunPlan, build_setup_command, build_test_command
from testudos.runner import TestRunner

cli_runner = CliRunner()


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from text."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


class TestConfigValidation:
    """Tests for config validation of coverage-source."""

    def test_validate_config_coverage_source_valid(self):
        """Test validation of a valid coverage-source list."""
        config = {"coverage-source": ["mypackage", "src/other"]}
        validate_config(config)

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

    @pytest.mark.parametrize(
        ("name", "files", "expected"),
        [
            # A src/ of something else hides nothing.
            ("example", ["example/__init__.py", "src/foo.c"], ["example"]),
            ("my-example", ["my_example/__init__.py", "src/lib.rs"], ["my_example"]),
            ("example", ["example.py", "src/assets/logo.txt"], ["example"]),
            ("other-name", ["example/__init__.py", "src/foo.c"], ["example"]),
            # Python under src/ as well: the project's own package is at the root.
            ("example", ["example/__init__.py", "src/generate.py"], ["example", "src"]),
            ("my-example", ["my_example.py", "src/tools/gen.py"], ["my_example", "src"]),
            ("ns.example", ["ns/example/__init__.py", "src/generate.py"], ["ns/example", "src"]),
            # Genuine src layouts, whatever else is at the root.
            ("example", ["src/example/__init__.py", "helper.py", "tools/__init__.py"], ["src"]),
            ("example", ["src/example/__init__.py", "example.py"], ["src"]),
            ("other-name", ["src/example/__init__.py", "helper.py"], ["src"]),
            ("ns.example", ["src/ns/example/__init__.py"], ["src"]),
        ],
    )
    def test_a_package_beside_a_src_directory(self, tmp_path, name, files, expected):
        """`src/` is the source for the Python in it, not for existing (#517)."""
        (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "0"\n')
        for file in [*files, "tests/test_it.py"]:
            (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / file).touch()

        assert detect_coverage_source(tmp_path) == expected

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

    def test_nothing_detectable_is_nothing(self, tmp_path):
        """Never a path that is not there: coverage would measure nothing."""
        assert detect_coverage_source(self._project(tmp_path)) == []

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

    def test_a_declared_module_exists_under_its_build_root(self, tmp_path):
        (tmp_path / "lib").mkdir()
        project = self._project(
            tmp_path,
            '\n[tool.setuptools]\npy-modules = ["mymod"]\npackage-dir = {"" = "lib"}\n',
            files=("lib/mymod.py",),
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


class TestOnlyTestudosOwnSourceIsChecked:
    """The source testudos is given is checked; the project's own choice is coverage's."""

    @staticmethod
    def _project(tmp_path, tool_testudos="", coverage_run=""):
        (tmp_path / "pyproject.toml").write_text(
            f"""[project]
name = "mypkg"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
coverage = true
{tool_testudos}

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

    def test_settings_carry_testudos_own_source_and_where_it_was_set(self):
        def resolved(config, cli=None):
            settings = resolve_coverage_settings(config, None, None, None, cli)
            return settings.source, settings.source_option

        assert resolved(TestudosConfig()) == (None, None)
        assert resolved(TestudosConfig(coverage_source=["a"])) == (["a"], SOURCE_FROM_CONFIG)
        assert resolved(TestudosConfig(coverage_source=["a"]), cli=["b"]) == (
            ["b"],
            SOURCE_FROM_CLI,
        )

    @pytest.mark.parametrize(
        "coverage_run",
        [
            'source = ["src/mypkg", "src/renamed_long_ago"]',
            'source_dirs = ["lib/gone"]',
            'source_pkgs = ["mypkg", "mypkg_plugins.core"]',
        ],
    )
    def test_the_projects_entries_never_stop_the_run(self, tmp_path, coverage_run):
        """coverage warns about an entry it cannot find, and measures the rest."""
        result, output = self._dry_run(self._project(tmp_path, coverage_run=coverage_run))

        assert result.exit_code == 0, output
        assert "Coverage source not found" not in output

    def test_a_project_with_nothing_detectable_still_runs(self, tmp_path):
        """Its coverage config may choose, which only coverage's reader can tell."""
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "empty"\nrequires-python = ">=3.11"\nversion = "0.1.0"\n'
            '[tool.testudos]\npython-versions = ["3.11"]\ncoverage = true\n'
        )

        result, output = self._dry_run(tmp_path)

        assert result.exit_code == 0, output

    def test_the_command_carries_no_source(self, tmp_path):
        """The rcfile says what to measure, so dry run and execution cannot differ on it."""
        result, output = self._dry_run(self._project(tmp_path), "--coverage-source", "src")

        assert result.exit_code == 0, output
        assert "--rcfile=" in output
        assert "--source" not in output

    def test_a_missing_cli_source_is_named_as_the_flags(self, tmp_path):
        result, output = self._dry_run(
            self._project(tmp_path, coverage_run='source_pkgs = ["mypkg"]'),
            "--coverage-source",
            "typo",
        )

        assert result.exit_code == 4
        assert "Coverage source not found: typo (set by --coverage-source)" in output

    def test_a_missing_configured_source_is_named_as_the_configs(self, tmp_path):
        result, output = self._dry_run(
            self._project(tmp_path, tool_testudos='coverage-source = ["gone"]')
        )

        assert result.exit_code == 4
        assert (
            "Coverage source not found: gone (set by coverage-source in [tool.testudos])" in output
        )


def _write_rcfile(project: Path, source=None, *, installed=False):
    """The run's rcfile for ``project``, read back the way coverage run reads it.

    The reader runs under the dev environment's coverage (conftest's
    ``local_coverage``): coverage's own config reader, as in a real run.
    """
    import asyncio

    from coverage.config import CoverageConfig

    from testudos.coverage import write_run_config_async

    path = asyncio.run(write_run_config_async(project, source, installed=installed))
    config = CoverageConfig()
    assert config.from_file(str(path), lambda _msg: None, our_file=True)
    return config, path.read_text()


def _selection(config) -> dict[str, list[str]]:
    """What the config chooses to measure, by setting."""
    chosen = {
        "source": config.source or [],
        "source_pkgs": config.source_pkgs,
        "source_dirs": config.source_dirs,
        "include": config.run_include,
    }
    return {option: entries for option, entries in chosen.items() if entries}


class TestWhatIsMeasured:
    """testudos' own source, else the project's choice as coverage read it, else the layout."""

    @staticmethod
    def _project(tmp_path, files, *packages):
        for name, text in files.items():
            (tmp_path / name).write_text(text)
        for package in packages:
            (tmp_path / package).mkdir(parents=True, exist_ok=True)
            (tmp_path / package / "__init__.py").touch()
        return tmp_path

    @pytest.mark.parametrize(
        ("coverage_run", "expected"),
        [
            ('source = ["mypkg"]', {"source": ["mypkg"]}),
            # coverage tells a package from a directory itself: a namespace
            # package with a portion here is still a package.
            ('source_pkgs = ["mypkg", "ns.part"]', {"source_pkgs": ["mypkg", "ns.part"]}),
            ('source_dirs = ["src"]', {"source_dirs": ["src"]}),
            # A project that selects files by pattern gets no source, which
            # would make coverage ignore its include.
            ('include = ["src/*"]', {"include": ["src/*"]}),
        ],
        ids=["source", "source_pkgs", "source_dirs", "include"],
    )
    def test_the_projects_choice_stands_as_coverage_read_it(self, tmp_path, coverage_run, expected):
        project = self._project(
            tmp_path, {"pyproject.toml": f"[tool.coverage.run]\n{coverage_run}\n"}, "src/mypkg"
        )

        config, _ = _write_rcfile(project)

        assert _selection(config) == expected

    def test_testudos_own_source_replaces_the_whole_choice(self, tmp_path):
        """coverage measures source_pkgs and source_dirs beside any source given."""
        project = self._project(
            tmp_path,
            {
                "pyproject.toml": "[tool.coverage.run]\n"
                'source = ["a"]\nsource_pkgs = ["b"]\nsource_dirs = ["src"]\n'
                'include = ["x/*"]\nomit = ["*/generated/*"]\n'
            },
            "src/mypkg",
        )

        config, _ = _write_rcfile(project, ["src/mypkg"])

        assert _selection(config) == {"source": ["src/mypkg"]}
        assert config.run_omit == ["*/generated/*"], "the rest of the config stays"

    @pytest.mark.parametrize(
        ("files", "packages", "expected"),
        [
            ({"pyproject.toml": '[project]\nname = "p"\n'}, ["src/mypkg"], ["src"]),
            ({"pyproject.toml": '[project]\nname = "p"\n'}, ["mypkg", "tests"], ["mypkg"]),
            # An empty source chooses nothing.
            ({"pyproject.toml": "[tool.coverage.run]\nsource = []\n"}, ["mypkg"], ["mypkg"]),
        ],
        ids=["src layout", "flat layout", "empty source"],
    )
    def test_without_a_choice_the_layout_is_measured(self, tmp_path, files, packages, expected):
        config, _ = _write_rcfile(self._project(tmp_path, files, *packages))

        assert _selection(config) == {"source": expected}

    def test_with_nothing_detected_coverage_measures_by_its_own_default(self, tmp_path):
        config, _ = _write_rcfile(self._project(tmp_path, {"pyproject.toml": "[project]\n"}))

        assert _selection(config) == {}

    @pytest.mark.parametrize(
        ("files", "expected"),
        [
            # Unknown options do not make a file coverage's config.
            (
                {
                    "setup.cfg": "[coverage:run]\nnot_an_option = 1\n",
                    "pyproject.toml": '[tool.coverage.run]\nsource = ["yes"]\n',
                },
                ["yes"],
            ),
            ({".coveragerc.toml": '[run]\nsource = ["fromtoml"]\n'}, ["fromtoml"]),
            ({".coveragerc": "[run]\nsource = a, $TESTUDOS_TEST_PKG\n"}, ["a", "fromenv"]),
        ],
        ids=["unknown option", ".coveragerc.toml", "variables"],
    )
    def test_coverage_reads_the_projects_config(self, tmp_path, monkeypatch, files, expected):
        monkeypatch.setenv("TESTUDOS_TEST_PKG", "fromenv")

        config, _ = _write_rcfile(self._project(tmp_path, files, "mypkg"))

        assert _selection(config) == {"source": expected}

    def test_coverage_rcfile_names_the_file(self, tmp_path, monkeypatch):
        project = self._project(
            tmp_path, {"ci.cfg": "[run]\nsource = fromci\n", ".coveragerc": "[run]\nsource = no\n"}
        )
        monkeypatch.setenv("COVERAGE_RCFILE", str(project / "ci.cfg"))

        config, _ = _write_rcfile(project)

        assert _selection(config) == {"source": ["fromci"]}

    @pytest.mark.parametrize(
        "files",
        [
            {"pyproject.toml": '[tool.coverage.run]\nsource = "a,b"\n'},
            {".coveragerc": "[run]\nsource = ${TESTUDOS_TEST_UNSET?}\n"},
        ],
        ids=["a string where a list goes", "a required variable unset"],
    )
    def test_a_config_coverage_rejects_is_named_and_the_layout_measured(
        self, tmp_path, monkeypatch, files
    ):
        monkeypatch.delenv("TESTUDOS_TEST_UNSET", raising=False)

        config, text = _write_rcfile(self._project(tmp_path, files, "mypkg"))

        assert "was not used" in text
        assert _selection(config) == {"source": ["mypkg"]}

    async def test_a_reader_that_cannot_run_still_measures_the_layout(self, tmp_path):
        from testudos import coverage

        project = self._project(tmp_path, {"pyproject.toml": "[project]\n"}, "src/mypkg")
        with patch.object(coverage, "coverage_python", return_value=["/nonexistent/uv"]):
            path = await coverage.write_run_config_async(project, installed=True)

        text = path.read_text()
        assert "source = \n\tsrc\n" in text
        assert "source_pkgs = \n\tmypkg\n" in text
        assert f"{project}/src/" in text, "mapped back from site-packages"


class TestTheInstalledPackageIsMeasured:
    """--no-editable runs the code from site-packages, gone before reports are made (#304)."""

    @staticmethod
    def _project(tmp_path, coverage_run="", pyproject=""):
        (tmp_path / "pyproject.toml").write_text(
            f'[project]\nname = "mypkg"\n{pyproject}\n[tool.coverage.run]\n{coverage_run}\n'
        )
        for package in ("src/mypkg", "src/mypkg/sub", "tests"):
            (tmp_path / package).mkdir(parents=True)
            (tmp_path / package / "__init__.py").touch()
        (tmp_path / "conftest.py").touch()
        return tmp_path

    @staticmethod
    def _aliases(config) -> list[list[str]]:
        return [
            locations
            for alias, locations in config.paths.items()
            if alias.startswith(INSTALLED_ALIAS)
        ]

    def test_a_src_layout_is_measured_by_import_name_and_mapped_back(self, tmp_path):
        project = self._project(tmp_path)

        config, _ = _write_rcfile(project, installed=True)

        assert config.source_pkgs == ["mypkg"]
        assert self._aliases(config) == [[f"{project}/src/", "*/site-packages/"]]

    @pytest.mark.parametrize(
        ("package", "selection"),
        [
            ("mypkg/__init__.py", {"source": ["mypkg"], "source_pkgs": ["mypkg"]}),
            ("mypkg.py", {"source": ["mypkg"]}),
        ],
    )
    def test_a_flat_layout_beside_an_unrelated_src_is_mapped_back_to_the_root(
        self, tmp_path, package, selection
    ):
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "mypkg"\n')
        for file in (package, "src/lib.rs"):
            (tmp_path / file).parent.mkdir(exist_ok=True)
            (tmp_path / file).touch()

        config, _ = _write_rcfile(tmp_path, installed=True)

        assert _selection(config) == selection
        assert self._aliases(config) == [[f"{tmp_path}/", "*/site-packages/"]]

    @pytest.mark.parametrize("layout", ["src/mypkg/__init__.py", "src/mypkg.py"])
    @pytest.mark.parametrize("explicit", [True, False], ids=["coverage-source", "flit"])
    def test_a_root_launcher_does_not_redirect_an_installed_import(
        self, tmp_path, layout, explicit
    ):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "mypkg"\n'
            + ("" if explicit else '[tool.flit.module]\nname = "mypkg"\n')
        )
        (tmp_path / layout).parent.mkdir(parents=True)
        (tmp_path / layout).touch()
        (tmp_path / "mypkg.py").touch()

        config, _ = _write_rcfile(tmp_path, ["mypkg"] if explicit else None, installed=True)

        assert config.source == ["mypkg"]
        assert self._aliases(config) == [[f"{tmp_path}/src/", "*/site-packages/"]]

    @pytest.mark.parametrize("directory", ["src", "lib", ".", None])
    def test_a_declared_module_root_wins_over_a_same_named_file(self, tmp_path, directory):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "probe"\n[tool.setuptools]\npy-modules = ["probe"]\n'
            + (f'package-dir = {{"" = "{directory}"}}\n' if directory else "")
        )
        root = tmp_path / (directory or ".")
        for parent in (tmp_path, tmp_path / "src", root):
            parent.mkdir(exist_ok=True)
            (parent / "probe.py").touch()

        config, _ = _write_rcfile(tmp_path, installed=True)

        assert config.source == ["probe"]
        assert self._aliases(config) == [[f"{root}/", "*/site-packages/"]]

    @pytest.mark.parametrize("other", ["generate.py", "main.c"])
    def test_a_dotted_package_keeps_its_namespace_and_import_root(self, tmp_path, other):
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "ns.example"\n')
        (tmp_path / "ns/example").mkdir(parents=True)
        (tmp_path / "ns/example/__init__.py").touch()
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / other).touch()

        config, _ = _write_rcfile(tmp_path, installed=True)

        if other == "generate.py":
            assert config.source_pkgs == ["ns.example", "generate"]
            assert self._aliases(config) == [
                [f"{tmp_path}/", "*/site-packages/"],
                [f"{tmp_path}/src/", "*/site-packages/"],
            ]
        else:
            assert config.source_pkgs == ["ns"]
            assert self._aliases(config) == [[f"{tmp_path}/", "*/site-packages/"]]

    @pytest.mark.parametrize(
        ("coverage_run", "names"),
        [
            ('source_pkgs = ["mypkg"]', ["mypkg"]),
            ('source = ["src"]', ["mypkg"]),
            ('source = ["src/mypkg"]', ["mypkg"]),
            ('source = ["src/mypkg/sub"]', ["mypkg.sub"]),
            # The installed package, not the plumbing beside it.
            ('source = ["."]', ["mypkg"]),
            ('source = ["tests"]', []),
        ],
    )
    def test_the_projects_directories_measure_the_packages_they_hold(
        self, tmp_path, coverage_run, names
    ):
        project = self._project(tmp_path, coverage_run)

        config, _ = _write_rcfile(project, installed=True)

        assert config.source_pkgs == names
        assert self._aliases(config) == [[f"{project}/src/", "*/site-packages/"]]

    @pytest.mark.parametrize(
        ("include", "expected"),
        [
            ("src/mypkg/sub/*", ["src/mypkg/sub/*", "*/site-packages/mypkg/sub/*"]),
            # Under site-packages this would take in every installed distribution.
            ("src/*", ["src/*"]),
        ],
    )
    def test_an_include_pattern_takes_in_the_installed_copy(self, tmp_path, include, expected):
        project = self._project(tmp_path, f'include = ["{include}"]')

        config, _ = _write_rcfile(project, installed=True)

        assert _selection(config) == {"include": expected}, "and no source, which ignores it"

    def test_a_declared_package_dir_is_where_names_map_back_to(self, tmp_path):
        """Not src/ or the root: the directory the build backend names."""
        (tmp_path / "pyproject.toml").write_text(
            '[tool.setuptools.packages.find]\nwhere = ["lib"]\n'
            '[tool.coverage.run]\nsource_pkgs = ["mypkg"]\n'
        )
        (tmp_path / "lib" / "mypkg").mkdir(parents=True)
        (tmp_path / "lib" / "mypkg" / "__init__.py").touch()

        config, _ = _write_rcfile(tmp_path, installed=True)

        assert self._aliases(config) == [[f"{tmp_path}/lib/", "*/site-packages/"]]

    def test_testudos_own_source_is_measured_by_import_name(self, tmp_path):
        project = self._project(tmp_path, 'source_pkgs = ["other"]')

        config, _ = _write_rcfile(project, ["src/mypkg"], installed=True)

        assert _selection(config) == {"source": ["src/mypkg"], "source_pkgs": ["mypkg"]}

    def test_an_editable_run_maps_nothing(self, tmp_path):
        config, _ = _write_rcfile(self._project(tmp_path))

        assert config.source_pkgs == []
        assert self._aliases(config) == []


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

    def test_coverage_alone_is_exempt_from_exclude_newer(self, tmp_path):
        """A configured cutoff before the pin's upload would fail every setup."""
        plan = RunPlan(test_command="pytest", coverage=True, working_dir=tmp_path)
        without = RunPlan(test_command="pytest", working_dir=tmp_path)

        cmd = build_test_command(plan, "3.11")
        assert cmd[cmd.index("--exclude-newer-package") + 1] == "coverage=false"
        assert "--exclude-newer-package" in build_setup_command(plan, "3.11")
        assert "--exclude-newer-package" not in build_test_command(without, "3.11")

    def test_the_version_can_be_chosen(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TESTUDOS_COVERAGE_VERSION", "7.10.2")

        cmd = build_test_command(
            RunPlan(test_command="pytest", coverage=True, working_dir=tmp_path), "3.11"
        )

        assert "coverage==7.10.2" in cmd
        assert any(a.startswith("--rcfile=") for a in cmd)

    @pytest.mark.parametrize("source", [None, ["mypackage"], ["pkg1", "pkg2"]])
    def test_what_to_measure_is_left_to_the_rcfile(self, tmp_path, source):
        """Only the rcfile's writer knows whether the project's config chooses."""
        (tmp_path / "src").mkdir()
        cmd = build_test_command(
            RunPlan(
                test_command="pytest", coverage=True, coverage_source=source, working_dir=tmp_path
            ),
            "3.11",
        )

        assert not any(arg.startswith("--source") for arg in cmd)
        assert any(arg.startswith("--rcfile=") for arg in cmd)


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
        mock.version_warning = None
        mock.versions = ["3.11"]
        mock.config = TestudosConfig()
        mock.plan.return_value = RunPlan(
            versions=["3.11"],
            test_command="pytest",
            test_args=[],
            working_dir=Path("."),
            parallel=False,
        )
        mock.run.return_value = {
            "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0, duration=1.0),
        }
        return mock

    def test_coverage_source_passed_to_run_options(self, temp_project, mock_runner):
        """Test that --coverage-source is forwarded to RunOptions via plan()."""
        with (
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
