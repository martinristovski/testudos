"""Tests for workspace module."""

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from testudos.config import ConfigValidationError, TestudosConfig
from testudos.executor import Ending, TestResult, interrupted_result
from testudos.workspace import (
    PackageResult,
    PackageSpec,
    WorkspaceConfig,
    WorkspaceResult,
    glob_regex,
)


class TestPackageSpec:
    """Tests for PackageSpec dataclass."""

    def test_init_with_name(self, tmp_path: Path) -> None:
        """Test initialization with explicit name."""
        pkg = PackageSpec(path=tmp_path, name="my-package")
        assert pkg.path == tmp_path
        assert pkg.name == "my-package"
        assert pkg.display_name == "my-package"

    def test_init_derives_name_from_path(self, tmp_path: Path) -> None:
        """Test that name is derived from path if not provided."""
        pkg = PackageSpec(path=tmp_path)
        assert pkg.name == tmp_path.name

    def test_init_derives_name_from_pyproject(self, tmp_path: Path) -> None:
        """Test that name is derived from pyproject.toml if available."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("""
[project]
name = "cool-project"
version = "1.0.0"
""")
        pkg = PackageSpec(path=tmp_path)
        assert pkg.name == "cool-project"

    def test_init_derives_name_from_poetry_pyproject(self, tmp_path: Path) -> None:
        """Test that name is derived from Poetry pyproject.toml."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("""
[tool.poetry]
name = "poetry-project"
version = "1.0.0"
""")
        pkg = PackageSpec(path=tmp_path)
        assert pkg.name == "poetry-project"

    def test_a_pyproject_too_deep_to_parse_falls_back_to_the_directory(
        self, tmp_path: Path
    ) -> None:
        """Loading its configuration is what reports the file; naming it does not."""
        (tmp_path / "pyproject.toml").write_text("a = " + "[" * 5000 + "]" * 5000 + "\n")

        assert PackageSpec(path=tmp_path).name == tmp_path.name

    def test_path_is_resolved(self, tmp_path: Path) -> None:
        """Test that path is resolved to absolute."""
        relative = Path(".")
        pkg = PackageSpec(path=relative)
        assert pkg.path.is_absolute()

    def test_pyproject_path(self, tmp_path: Path) -> None:
        """Test pyproject_path property."""
        pkg = PackageSpec(path=tmp_path)
        assert pkg.pyproject_path == tmp_path / "pyproject.toml"

    def test_has_pyproject_true(self, tmp_path: Path) -> None:
        """Test has_pyproject returns True when file exists."""
        (tmp_path / "pyproject.toml").touch()
        pkg = PackageSpec(path=tmp_path)
        assert pkg.has_pyproject() is True

    def test_has_pyproject_false(self, tmp_path: Path) -> None:
        """Test has_pyproject returns False when file doesn't exist."""
        pkg = PackageSpec(path=tmp_path)
        assert pkg.has_pyproject() is False


class TestPackageResult:
    """Tests for PackageResult dataclass."""

    def test_success_all_passed(self, tmp_path: Path) -> None:
        """Test success property when all tests pass."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                "3.12": TestResult(version="3.12", ending=Ending.PASSED, return_code=0),
            },
        )
        assert result.success is True

    def test_success_some_failed(self, tmp_path: Path) -> None:
        """Test success property when some tests fail."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                "3.12": TestResult(version="3.12", ending=Ending.FAILED, return_code=1),
            },
        )
        assert result.success is False

    def test_success_empty_results(self, tmp_path: Path) -> None:
        """Test success property with no results."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(package=pkg, results={})
        assert result.success is False

    def test_interrupted(self, tmp_path: Path) -> None:
        """An interrupt left one of its versions unfinished; it neither passed nor failed."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                "3.12": interrupted_result("3.12"),
            },
        )
        assert result.interrupted is True
        assert result.success is False
        assert result.failed_count == 0

    def test_not_interrupted(self, tmp_path: Path) -> None:
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={"3.11": TestResult(version="3.11", ending=Ending.FAILED, return_code=1)},
        )
        assert result.interrupted is False

    def test_total_duration(self, tmp_path: Path) -> None:
        """Test total_duration property."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                "3.11": TestResult(
                    version="3.11", ending=Ending.PASSED, return_code=0, duration=1.5
                ),
                "3.12": TestResult(
                    version="3.12", ending=Ending.PASSED, return_code=0, duration=2.5
                ),
            },
        )
        assert result.total_duration == 4.0

    def test_passed_count(self, tmp_path: Path) -> None:
        """Test passed_count property."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                "3.12": TestResult(version="3.12", ending=Ending.FAILED, return_code=1),
                "3.13": TestResult(version="3.13", ending=Ending.PASSED, return_code=0),
            },
        )
        assert result.passed_count == 2

    def test_failed_count(self, tmp_path: Path) -> None:
        """Test failed_count property."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                "3.12": TestResult(version="3.12", ending=Ending.FAILED, return_code=1),
                "3.13": TestResult(version="3.13", ending=Ending.FAILED, return_code=1),
            },
        )
        assert result.failed_count == 2

    def test_get_failed_output(self, tmp_path: Path) -> None:
        """Test get_failed_output method."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                "3.11": TestResult(
                    version="3.11", ending=Ending.FAILED, return_code=1, output="Test failed!"
                ),
            },
        )
        output = result.get_failed_output()
        assert "pkg" in output
        assert "3.11" in output
        assert "Test failed!" in output

    def test_get_failed_output_is_in_version_order(self, tmp_path: Path) -> None:
        """Regression: a plain sort on the keys put "3.10" before "3.9"."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                v: TestResult(version=v, ending=Ending.FAILED, return_code=1, output=f"out-{v}")
                for v in ("3.10", "3.9", "3.14rc1", "3.11")
            },
        )

        output = result.get_failed_output()

        positions = [output.index(f"out-{v}") for v in ("3.9", "3.10", "3.11", "3.14rc1")]
        assert positions == sorted(positions)


class TestWorkspaceResult:
    """Tests for WorkspaceResult dataclass."""

    def test_all_passed_true(self, tmp_path: Path) -> None:
        """Test all_passed when all packages pass."""
        pkg1 = PackageSpec(path=tmp_path / "pkg1", name="pkg1")
        pkg2 = PackageSpec(path=tmp_path / "pkg2", name="pkg2")

        result = WorkspaceResult(
            package_results={
                "pkg1": PackageResult(
                    package=pkg1,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)
                    },
                ),
                "pkg2": PackageResult(
                    package=pkg2,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)
                    },
                ),
            }
        )
        assert result.all_passed is True

    def test_all_passed_false(self, tmp_path: Path) -> None:
        """Test all_passed when some packages fail."""
        pkg1 = PackageSpec(path=tmp_path / "pkg1", name="pkg1")
        pkg2 = PackageSpec(path=tmp_path / "pkg2", name="pkg2")

        result = WorkspaceResult(
            package_results={
                "pkg1": PackageResult(
                    package=pkg1,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)
                    },
                ),
                "pkg2": PackageResult(
                    package=pkg2,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.FAILED, return_code=1)
                    },
                ),
            }
        )
        assert result.all_passed is False

    def test_package_counts(self, tmp_path: Path) -> None:
        """Test package count properties."""
        pkg1 = PackageSpec(path=tmp_path / "pkg1", name="pkg1")
        pkg2 = PackageSpec(path=tmp_path / "pkg2", name="pkg2")
        pkg3 = PackageSpec(path=tmp_path / "pkg3", name="pkg3")

        result = WorkspaceResult(
            package_results={
                "pkg1": PackageResult(
                    package=pkg1,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)
                    },
                ),
                "pkg2": PackageResult(
                    package=pkg2,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.FAILED, return_code=1)
                    },
                ),
                "pkg3": PackageResult(
                    package=pkg3,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)
                    },
                ),
            }
        )
        assert result.total_packages == 3
        assert result.passed_packages == 2
        assert result.failed_packages == 1

    def test_get_summary(self, tmp_path: Path) -> None:
        """Test get_summary method."""
        pkg1 = PackageSpec(path=tmp_path / "pkg1", name="pkg1")
        pkg2 = PackageSpec(path=tmp_path / "pkg2", name="pkg2")

        result = WorkspaceResult(
            package_results={
                "pkg1": PackageResult(
                    package=pkg1,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0),
                        "3.12": TestResult(version="3.12", ending=Ending.PASSED, return_code=0),
                    },
                ),
                "pkg2": PackageResult(
                    package=pkg2,
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.FAILED, return_code=1),
                        "3.12": TestResult(version="3.12", ending=Ending.PASSED, return_code=0),
                    },
                ),
            }
        )
        summary = result.get_summary()
        assert summary["total_packages"] == 2
        assert summary["passed_packages"] == 1
        assert summary["failed_packages"] == 1
        assert summary["total_versions"] == 4
        assert summary["passed_versions"] == 3
        assert summary["failed_versions"] == 1


class TestWorkspaceConfig:
    """Tests for WorkspaceConfig dataclass."""

    def test_from_paths(self, tmp_path: Path) -> None:
        """Test from_paths class method."""
        pkg1 = tmp_path / "pkg1"
        pkg2 = tmp_path / "pkg2"
        pkg1.mkdir()
        pkg2.mkdir()

        config = WorkspaceConfig.from_paths([pkg1, pkg2])
        assert len(config.packages) == 2

    def test_from_paths_nonexistent(self, tmp_path: Path) -> None:
        """Test from_paths with nonexistent path raises error."""
        with pytest.raises(ValueError, match="does not exist"):
            WorkspaceConfig.from_paths([tmp_path / "nonexistent"])

    def test_from_paths_not_directory(self, tmp_path: Path) -> None:
        """Test from_paths with file raises error."""
        file_path = tmp_path / "file.txt"
        file_path.touch()

        with pytest.raises(ValueError, match="not a directory"):
            WorkspaceConfig.from_paths([file_path])

    def test_auto_discover(self, tmp_path: Path) -> None:
        """Test auto_discover finds packages with pyproject.toml."""
        # Create packages
        pkg1 = tmp_path / "pkg1"
        pkg2 = tmp_path / "pkg2"
        pkg1.mkdir()
        pkg2.mkdir()
        (pkg1 / "pyproject.toml").write_text('[project]\nname = "pkg1"\n')
        (pkg2 / "pyproject.toml").write_text('[build-system]\nrequires = ["setuptools"]\n')
        (pkg2 / "setup.py").write_text("from setuptools import setup\nsetup(name='pkg2')\n")

        config = WorkspaceConfig.auto_discover(tmp_path)
        assert len(config.packages) == 2

    def test_a_workspace_root_with_only_a_build_system_is_not_a_package(self, tmp_path: Path):
        """It declares no project; pytest there would collect every member's tests (#411)."""
        (tmp_path / "pyproject.toml").write_text(
            '[build-system]\nrequires = ["hatchling"]\n[tool.uv.workspace]\nmembers = ["libs/*"]\n'
        )
        _package(tmp_path / "libs" / "a", "a")

        names = [p.display_name for p in WorkspaceConfig.auto_discover(tmp_path).packages]

        assert names == ["a"]

    def test_the_root_can_be_excluded(self, tmp_path: Path) -> None:
        """A root that is a project only to hold the workspace has no suite of its own."""
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "ws"\n[tool.uv]\npackage = false\n'
            '[tool.uv.workspace]\nmembers = ["libs/*"]\n'
        )
        _package(tmp_path / "libs" / "a", "a")

        def discovered(**kwargs):
            found = WorkspaceConfig.auto_discover(tmp_path, **kwargs)
            return [p.display_name for p in found.packages]

        assert discovered() == ["ws", "a"]
        assert discovered(exclude_patterns=["."]) == ["a"]

    def test_a_pyproject_holding_only_tool_settings_is_not_a_package(self, tmp_path: Path) -> None:
        """`docs/pyproject.toml` with `[tool.ruff]` has no suite to run (#378)."""
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
        (tmp_path / "lib").mkdir()
        (tmp_path / "lib" / "pyproject.toml").write_text('[project]\nname = "lib"\n')

        config = WorkspaceConfig.auto_discover(tmp_path)

        assert [p.path.name for p in config.packages] == ["lib"]
        assert config.outside == []

    def test_auto_discover_excludes_hidden(self, tmp_path: Path) -> None:
        """Test auto_discover excludes hidden directories."""
        hidden = tmp_path / ".hidden"
        hidden.mkdir()
        (hidden / "pyproject.toml").touch()

        config = WorkspaceConfig.auto_discover(tmp_path)
        assert len(config.packages) == 0

    def test_auto_discover_excludes_venv(self, tmp_path: Path) -> None:
        """Test auto_discover excludes venv directories."""
        venv = tmp_path / "venv"
        venv.mkdir()
        (venv / "pyproject.toml").touch()

        config = WorkspaceConfig.auto_discover(tmp_path)
        assert len(config.packages) == 0

    def test_validate_empty_packages(self) -> None:
        """Test validate catches empty packages."""
        config = WorkspaceConfig(packages=[])
        errors = config.validate()
        assert any("No packages specified" in e for e in errors)

    def test_validate_missing_path(self, tmp_path: Path) -> None:
        """Test validate catches missing paths."""
        pkg = PackageSpec(path=tmp_path / "nonexistent", name="pkg")
        config = WorkspaceConfig(packages=[pkg])
        errors = config.validate()
        assert any("does not exist" in e for e in errors)

    def test_validate_missing_pyproject(self, tmp_path: Path) -> None:
        """Test validate catches missing pyproject.toml."""
        pkg_dir = tmp_path / "pkg"
        pkg_dir.mkdir()
        pkg = PackageSpec(path=pkg_dir, name="pkg")
        config = WorkspaceConfig(packages=[pkg])
        errors = config.validate()
        assert any("no pyproject.toml" in e for e in errors)

    def test_duplicate_names_are_disambiguated_not_rejected(self, tmp_path: Path) -> None:
        """Two packages sharing a name are both tested, told apart by path."""
        pkg1 = tmp_path / "pkg1"
        pkg2 = tmp_path / "pkg2"
        pkg1.mkdir()
        pkg2.mkdir()
        (pkg1 / "pyproject.toml").touch()
        (pkg2 / "pyproject.toml").touch()

        config = WorkspaceConfig(
            packages=[
                PackageSpec(path=pkg1, name="same-name"),
                PackageSpec(path=pkg2, name="same-name"),
            ]
        )

        assert config.validate() == []
        assert sorted(pkg.display_name for pkg in config.packages) == [
            "same-name (pkg1)",
            "same-name (pkg2)",
        ]


class TestDiscoveryIncludesTheRoot:
    """The root is a package when it says it is.

    Regression: the root's own pyproject.toml was skipped unconditionally,
    so `--discover` failed with "No packages found" on a single-package
    repository -- testudos does this to its own -- and, in a monorepo whose
    root is also distributable, left that package untested behind a count
    that looked plausible.
    """

    @staticmethod
    def _package(path: Path, name: str) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        (path / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
        )
        return path

    def test_a_single_package_repository_is_discovered(self, tmp_path: Path) -> None:
        self._package(tmp_path, "solo")

        config = WorkspaceConfig.auto_discover(tmp_path)

        assert [pkg.display_name for pkg in config.packages] == ["solo"]

    def test_a_monorepo_root_package_is_included(self, tmp_path: Path) -> None:
        self._package(tmp_path, "mono")
        self._package(tmp_path / "libs" / "a", "a")
        self._package(tmp_path / "libs" / "b", "b")

        config = WorkspaceConfig.auto_discover(tmp_path)

        assert sorted(pkg.display_name for pkg in config.packages) == ["a", "b", "mono"]

    def test_a_poetry_root_counts_too(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text(
            '[tool.poetry]\nname = "poetrypkg"\nversion = "0.1.0"\n'
        )

        config = WorkspaceConfig.auto_discover(tmp_path)

        assert [pkg.display_name for pkg in config.packages] == ["poetrypkg"]

    def test_a_settings_only_root_is_still_skipped(self, tmp_path: Path) -> None:
        """A root holding only tool configuration is not a package."""
        (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
        self._package(tmp_path / "libs" / "a", "a")

        config = WorkspaceConfig.auto_discover(tmp_path)

        assert [pkg.display_name for pkg in config.packages] == ["a"]

    def test_a_broken_root_fails_discovery_unless_excluded(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text("{not toml")
        self._package(tmp_path / "libs" / "a", "a")

        with pytest.raises(ConfigValidationError, match="pyproject.toml"):
            WorkspaceConfig.auto_discover(tmp_path)

        config = WorkspaceConfig.auto_discover(tmp_path, exclude_patterns=["."])

        assert [pkg.display_name for pkg in config.packages] == ["a"]


class TestDuplicatePackageNames:
    """A name collision is a display problem, not a reason to test nothing.

    Regression: two discovered packages declaring the same `[project].name`
    aborted the whole workspace -- "Duplicate package name: shared", exit 1,
    nothing tested -- for packages `--discover` found on the user's behalf.
    The guard was load-bearing, though: the runner's contexts, the workspace
    results and the per-package coverage settings are all keyed by display
    name, so the names have to stay unique.
    """

    @staticmethod
    def _package(path: Path, name: str) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        (path / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
        )
        return path

    def test_discovery_keeps_both_packages(self, tmp_path: Path) -> None:
        self._package(tmp_path / "libs" / "a", "shared")
        self._package(tmp_path / "libs" / "b", "shared")

        config = WorkspaceConfig.auto_discover(tmp_path)

        assert config.validate() == []
        assert sorted(pkg.display_name for pkg in config.packages) == [
            "shared (a)",
            "shared (b)",
        ]

    def test_the_path_shown_is_what_differs(self, tmp_path: Path) -> None:
        self._package(tmp_path / "one" / "deep" / "a", "shared")
        self._package(tmp_path / "two" / "deep" / "b", "shared")

        config = WorkspaceConfig.auto_discover(tmp_path)

        assert sorted(pkg.display_name for pkg in config.packages) == [
            "shared (one/deep/a)",
            "shared (two/deep/b)",
        ]

    def test_an_uncontested_name_is_left_alone(self, tmp_path: Path) -> None:
        self._package(tmp_path / "libs" / "a", "alpha")
        self._package(tmp_path / "libs" / "b", "beta")

        config = WorkspaceConfig.auto_discover(tmp_path)

        assert sorted(pkg.display_name for pkg in config.packages) == ["alpha", "beta"]

    def test_three_of_a_kind(self, tmp_path: Path) -> None:
        for where in ("a", "b", "c"):
            self._package(tmp_path / "libs" / where, "shared")

        config = WorkspaceConfig.auto_discover(tmp_path)

        assert len({pkg.display_name for pkg in config.packages}) == 3

    def test_explicit_paths_are_disambiguated_too(self, tmp_path: Path) -> None:
        first = self._package(tmp_path / "libs" / "a", "shared")
        second = self._package(tmp_path / "libs" / "b", "shared")

        config = WorkspaceConfig.from_paths([first, second])

        assert config.validate() == []
        assert len({pkg.display_name for pkg in config.packages}) == 2


class TestDiscoveryDoesNotDescendIntoExcludedTrees:
    """Pruning, not filtering after the fact.

    Regression: `root.rglob("pyproject.toml")` walked every `.git`, `.venv`
    and `node_modules` in full and dropped the results afterwards. On a
    monorepo with a few populated virtualenvs that was the slowest part of
    `--discover`, and it bought nothing: the same packages were found either
    way.
    """

    @staticmethod
    def _package(path: Path, name: str) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        (path / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
        )
        return path

    def _layout(self, root: Path) -> None:
        self._package(root / "libs" / "a", "a")
        # A populated virtualenv: excluded, and deep.
        self._package(root / ".venv" / "lib" / "site-packages" / "dep", "dep")
        (root / ".git" / "objects" / "ab").mkdir(parents=True)
        (root / "node_modules" / "pkg").mkdir(parents=True)

    def test_an_excluded_tree_is_never_walked(self, tmp_path: Path) -> None:
        self._layout(tmp_path)
        walked: list[str] = []
        real_walk = os.walk

        def recording_walk(top, *args, **kwargs):
            for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
                walked.append(dirpath)
                yield dirpath, dirnames, filenames

        with patch("testudos.workspace.os.walk", recording_walk):
            WorkspaceConfig.auto_discover(tmp_path)

        assert walked, "nothing was walked at all"
        for excluded in (".venv", ".git", "node_modules"):
            assert not any(excluded in Path(d).parts for d in walked), (
                f"descended into {excluded}: {walked}"
            )

    def test_the_same_packages_are_still_found(self, tmp_path: Path) -> None:
        """Pruning must not change the answer, only how it is reached."""
        self._layout(tmp_path)

        config = WorkspaceConfig.auto_discover(tmp_path)

        assert [pkg.display_name for pkg in config.packages] == ["a"]


class TestADirectoryNamedTwiceIsOnePackage:
    """Regression: `run . --package .` aborted on "Duplicate package name"."""

    def test_from_paths_deduplicates(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "pkg"\n')

        config = WorkspaceConfig.from_paths([tmp_path, tmp_path / ".", tmp_path])

        assert [pkg.path for pkg in config.packages] == [tmp_path.resolve()]
        assert config.validate() == []


class TestGlobs:
    """gitignore's conventions, which are what maintainers already write."""

    @pytest.mark.parametrize(
        ("pattern", "path", "matches"),
        [
            ("*.md", "README.md", True),
            ("*.md", "docs/deep/x.md", True),
            ("*.md", "README.mdx", False),
            ("docs/**", "docs/a/b.txt", True),
            ("docs/**", "src/docs/a.txt", False),
            ("docs/", "docs/a.txt", True),
            ("/uv.lock", "uv.lock", True),
            ("/uv.lock", "libs/a/uv.lock", False),
            ("uv.lock", "libs/a/uv.lock", True),
            (".github/**/*.yml", ".github/workflows/ci.yml", True),
            ("**/conftest.py", "conftest.py", True),
            ("**/conftest.py", "a/b/conftest.py", True),
            ("src/*.py", "src/a/b.py", False),
            ("file?.txt", "file1.txt", True),
            ("file?.txt", "file/.txt", False),
        ],
    )
    def test_matching(self, pattern, path, matches):
        assert bool(glob_regex(pattern).fullmatch(path)) is matches


def _package(directory: Path, name: str, extra: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n{extra}')
    return directory


class TestDiscoveryFollowsTheWorkspace:
    """--discover takes the workspace's own word for what its packages are (#257)."""

    def test_uv_workspace_members_and_excludes(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["packages/*"]\nexclude = ["packages/legacy"]\n'
        )
        _package(tmp_path / "packages" / "a", "a")
        _package(tmp_path / "packages" / "legacy", "legacy")
        _package(tmp_path / "tests" / "fixtures" / "sample", "sample")

        names = [p.display_name for p in WorkspaceConfig.auto_discover(tmp_path).packages]

        assert names == ["a"]

    def test_exclude_is_a_glob_from_the_root_as_uv_reads_it(self, tmp_path):
        """`exclude = ["seeds"]` is the root's seeds; uv keeps packages/seeds a member (#378)."""
        (tmp_path / "pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["packages/*"]\nexclude = ["seeds", "packages/old*"]\n'
        )
        _package(tmp_path / "packages" / "seeds", "seeds")
        _package(tmp_path / "packages" / "older", "older")
        _package(tmp_path / "packages" / "a", "a")

        names = [p.display_name for p in WorkspaceConfig.auto_discover(tmp_path).packages]

        assert names == ["a", "seeds"]

    def test_a_malformed_uv_definition_is_called_uvs(self, tmp_path):
        """The error names the table the user wrote, not testudos' own."""
        (tmp_path / "pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["packages/*"]\nexclude = "old"\n'
        )

        with pytest.raises(ConfigValidationError, match=r"^\[tool\.uv\.workspace\] exclude"):
            WorkspaceConfig.auto_discover(tmp_path)

    def test_the_command_lines_exclude_still_matches_at_any_depth(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text('[tool.uv.workspace]\nmembers = ["packages/*"]\n')
        _package(tmp_path / "packages" / "seeds", "seeds")
        _package(tmp_path / "packages" / "a", "a")

        found = WorkspaceConfig.auto_discover(tmp_path, exclude_patterns=["seeds"])

        assert [p.display_name for p in found.packages] == ["a"]

    def test_projects_the_definition_does_not_mention_are_reported(self, tmp_path):
        """A project outside `members` went untested with nothing saying so (#378)."""
        (tmp_path / "pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["packages/*"]\nexclude = ["packages/legacy"]\n'
        )
        _package(tmp_path / "packages" / "a", "a")
        _package(tmp_path / "packages" / "legacy", "legacy")
        _package(tmp_path / "tools" / "standalone", "standalone")
        _package(tmp_path / "tests" / "fixtures" / "sample", "sample")
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "pyproject.toml").write_text("[tool.ruff]\n")
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

        found = WorkspaceConfig.auto_discover(tmp_path, exclude_patterns=["tests/fixtures/**"])

        assert [p.display_name for p in found.packages] == ["a"]
        # Not the excluded member, the fixture --exclude names, or the settings file.
        assert found.outside == [tmp_path / "tools" / "standalone"]

    def test_testudos_workspace_for_a_non_uv_monorepo(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[tool.testudos.workspace]\nmembers = ["libs/*", "apps/*"]\n'
        )
        _package(tmp_path / "libs" / "core", "core")
        _package(tmp_path / "apps" / "web", "web")
        _package(tmp_path / "examples" / "demo", "demo")

        names = [p.display_name for p in WorkspaceConfig.auto_discover(tmp_path).packages]

        assert names == ["web", "core"]

    def test_exclude_patterns_apply_without_a_workspace(self, tmp_path):
        _package(tmp_path / "libs" / "core", "core")
        _package(tmp_path / "templates" / "starter", "starter")

        config = WorkspaceConfig.auto_discover(tmp_path, exclude_patterns=["templates/**"])

        assert [p.display_name for p in config.packages] == ["core"]

    @pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
    @pytest.mark.parametrize("quote_path", [None, "false"])
    @pytest.mark.parametrize("tracked", [True, False])
    def test_a_directory_name_git_would_quote_is_a_package(self, tmp_path, quote_path, tracked):
        """`caf\\303\\251` in git's default listing was no file, so no package (#490)."""
        for name in ("a", "café", "two\nlines", "ignoré"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "pyproject.toml").write_text(
                f'[project]\nname = "p{len(name)}"\nversion = "0"\n'
            )
        (tmp_path / ".gitignore").write_text("ignoré/\n")
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        if quote_path is not None:
            subprocess.run(
                ["git", "-C", str(tmp_path), "config", "core.quotePath", quote_path], check=True
            )
        if tracked:
            subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)

        found = [p.path.name for p in WorkspaceConfig.auto_discover(tmp_path).packages]

        assert found == ["a", "café", "two\nlines"]

    @pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
    def test_git_ignored_directories_are_not_packages(self, tmp_path):
        _package(tmp_path / "libs" / "core", "core")
        _package(tmp_path / "build" / "generated", "generated")
        (tmp_path / ".gitignore").write_text("build/\n")
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

        names = [p.display_name for p in WorkspaceConfig.auto_discover(tmp_path).packages]

        assert names == ["core"]


class TestMembersInheritTheRootsSettings:
    """A workspace root's [tool.testudos] is its members' defaults (#257)."""

    def _workspace(self, tmp_path, member_extra=""):
        (tmp_path / "pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["libs/*"]\n'
            '[tool.testudos]\ntest-args = ["-v"]\ntimeout = 600\nlocked = true\n'
            '[tool.testudos.changed-since]\nignore = ["*.md"]\n'
        )
        return _package(tmp_path / "libs" / "a", "a", member_extra)

    def test_a_member_inherits_what_it_does_not_set(self, tmp_path):
        member = self._workspace(tmp_path)

        config = TestudosConfig.from_pyproject(member / "pyproject.toml")

        assert config.test_args == ["-v"]
        assert config.timeout == 600
        assert config.locked is True
        assert config.inherited_from == tmp_path / "pyproject.toml"
        assert config.inherited_keys == ["locked", "test-args", "timeout"]

    def test_a_members_own_key_replaces_the_roots_lists_included(self, tmp_path):
        member = self._workspace(tmp_path, '[tool.testudos]\ntest-args = ["-x"]\n')

        config = TestudosConfig.from_pyproject(member / "pyproject.toml")

        assert config.test_args == ["-x"]
        assert "test-args" not in config.inherited_keys

    def test_what_a_member_inherits_is_its_own(self, tmp_path):
        """The root is parsed once for every member, so its values are copied."""
        member = self._workspace(tmp_path)
        sibling = _package(tmp_path / "libs" / "b", "b")

        TestudosConfig.from_pyproject(member / "pyproject.toml").test_args.append("-x")

        assert TestudosConfig.from_pyproject(sibling / "pyproject.toml").test_args == ["-v"]

    def test_nothing_is_inherited_without_a_workspace(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("[tool.testudos]\ntimeout = 600\n")
        member = _package(tmp_path / "libs" / "a", "a")

        config = TestudosConfig.from_pyproject(member / "pyproject.toml")

        assert config.timeout is None
        assert config.inherited_from is None

    def test_a_broken_root_names_the_root(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["libs/*"]\n[tool.testudos]\ntimeout = "soon"\n'
        )
        member = _package(tmp_path / "libs" / "a", "a")

        with pytest.raises(ConfigValidationError, match=str(tmp_path / "pyproject.toml")):
            TestudosConfig.from_pyproject(member / "pyproject.toml")
