"""Tests for workspace module."""

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from testudos.config import ConfigValidationError, TestudosConfig
from testudos.executor import TestResult
from testudos.workspace import (
    ChangeDetectionError,
    PackageResult,
    PackageSpec,
    WorkspaceConfig,
    WorkspaceResult,
    change_impact,
    glob_regex,
)


def changed_packages(paths: list[Path], ref: str) -> tuple[list[Path], list[Path]]:
    """The packages a change since ``ref`` affects, and the rest, without the reasons."""
    impact = change_impact(paths, ref)
    return impact.affected, impact.not_affected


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
                "3.11": TestResult(version="3.11", success=True, return_code=0),
                "3.12": TestResult(version="3.12", success=True, return_code=0),
            },
        )
        assert result.success is True

    def test_success_some_failed(self, tmp_path: Path) -> None:
        """Test success property when some tests fail."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                "3.11": TestResult(version="3.11", success=True, return_code=0),
                "3.12": TestResult(version="3.12", success=False, return_code=1),
            },
        )
        assert result.success is False

    def test_success_empty_results(self, tmp_path: Path) -> None:
        """Test success property with no results."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(package=pkg, results={})
        assert result.success is False

    def test_total_duration(self, tmp_path: Path) -> None:
        """Test total_duration property."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                "3.11": TestResult(version="3.11", success=True, return_code=0, duration=1.5),
                "3.12": TestResult(version="3.12", success=True, return_code=0, duration=2.5),
            },
        )
        assert result.total_duration == 4.0

    def test_passed_count(self, tmp_path: Path) -> None:
        """Test passed_count property."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                "3.11": TestResult(version="3.11", success=True, return_code=0),
                "3.12": TestResult(version="3.12", success=False, return_code=1),
                "3.13": TestResult(version="3.13", success=True, return_code=0),
            },
        )
        assert result.passed_count == 2

    def test_failed_count(self, tmp_path: Path) -> None:
        """Test failed_count property."""
        pkg = PackageSpec(path=tmp_path, name="pkg")
        result = PackageResult(
            package=pkg,
            results={
                "3.11": TestResult(version="3.11", success=True, return_code=0),
                "3.12": TestResult(version="3.12", success=False, return_code=1),
                "3.13": TestResult(version="3.13", success=False, return_code=1),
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
                    version="3.11",
                    success=False,
                    return_code=1,
                    output="Test failed!",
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
                v: TestResult(version=v, success=False, return_code=1, output=f"out-{v}")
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
                    results={"3.11": TestResult(version="3.11", success=True, return_code=0)},
                ),
                "pkg2": PackageResult(
                    package=pkg2,
                    results={"3.11": TestResult(version="3.11", success=True, return_code=0)},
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
                    results={"3.11": TestResult(version="3.11", success=True, return_code=0)},
                ),
                "pkg2": PackageResult(
                    package=pkg2,
                    results={"3.11": TestResult(version="3.11", success=False, return_code=1)},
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
                    results={"3.11": TestResult(version="3.11", success=True, return_code=0)},
                ),
                "pkg2": PackageResult(
                    package=pkg2,
                    results={"3.11": TestResult(version="3.11", success=False, return_code=1)},
                ),
                "pkg3": PackageResult(
                    package=pkg3,
                    results={"3.11": TestResult(version="3.11", success=True, return_code=0)},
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
                        "3.11": TestResult(version="3.11", success=True, return_code=0),
                        "3.12": TestResult(version="3.12", success=True, return_code=0),
                    },
                ),
                "pkg2": PackageResult(
                    package=pkg2,
                    results={
                        "3.11": TestResult(version="3.11", success=False, return_code=1),
                        "3.12": TestResult(version="3.12", success=True, return_code=0),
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

    def test_an_unreadable_root_is_not_a_package(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text("{not toml")
        self._package(tmp_path / "libs" / "a", "a")

        config = WorkspaceConfig.auto_discover(tmp_path)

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


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
class TestChangedPackages:
    """--changed-since tests what a change reaches, and nothing else (#225)."""

    @staticmethod
    def _git(root, *args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    @pytest.fixture
    def mono(self, tmp_path):
        root = tmp_path / "mono"
        packages = {
            "core": ("libs/core", ""),
            "web": ("apps/web", 'dependencies = ["core>=0.1"]'),
            "api": ("apps/api", ""),
            "edge": ("apps/edge", 'dependencies = ["web"]'),
        }
        for name, (rel, deps) in packages.items():
            pkg = root / rel
            pkg.mkdir(parents=True)
            (pkg / "pyproject.toml").write_text(
                f'[project]\nname = "{name}"\nversion = "0.1"\n{deps}\n'
            )
        (root / "README.md").write_text("x")
        self._git(root.parent, "init", "-q", "-b", "main", str(root))
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        self._git(root, "checkout", "-qb", "feature")
        return root, {name: root / rel for name, (rel, _) in packages.items()}

    def test_nothing_changed(self, mono):
        _, pkgs = mono
        affected, rest = changed_packages(list(pkgs.values()), "main")
        assert affected == [] and len(rest) == 4

    def test_dependents_follow_transitively(self, mono):
        _, pkgs = mono
        (pkgs["core"] / "new.py").write_text("y")  # untracked counts

        affected, rest = changed_packages(list(pkgs.values()), "main")

        assert {p.name for p in affected} == {"core", "web", "edge"}
        assert [p.name for p in rest] == ["api"]

    def test_a_dependent_is_reached_through_a_package_left_out_of_the_run(self, mono):
        """core <- web <- edge with web not tested: a core change still tests edge (#368)."""
        _, pkgs = mono
        (pkgs["core"] / "new.py").write_text("y")

        impact = change_impact([pkgs["core"], pkgs["edge"], pkgs["api"]], "main")

        assert {p.name for p in impact.affected} == {"core", "edge"}
        assert impact.reasons[pkgs["edge"].resolve()] == "depends on web"
        assert [p.name for p in impact.not_affected] == ["api"]

    def test_a_name_declared_twice_is_followed_to_both(self, mono):
        """An example named after a real package must not hide the real one (#411)."""
        root, pkgs = mono
        example = root / "examples" / "web"
        example.mkdir(parents=True)
        (example / "pyproject.toml").write_text('[project]\nname = "web"\nversion = "0"\n')
        self._git(root, "add", "-A")
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
        self._git(root, "branch", "-f", "main")
        (pkgs["core"] / "new.py").write_text("y")

        affected, _ = changed_packages([pkgs["core"], pkgs["edge"], pkgs["api"]], "main")

        assert {p.name for p in affected} == {"core", "edge"}

    def test_a_change_in_a_package_left_out_still_tests_everything(self, mono):
        _, pkgs = mono
        (pkgs["web"] / "new.py").write_text("y")

        affected, rest = changed_packages([pkgs["core"], pkgs["api"]], "main")

        assert {p.name for p in affected} == {"core", "api"} and rest == []

    def test_a_local_path_in_test_dependencies_is_a_dependency(self, mono):
        _, pkgs = mono
        with (pkgs["api"] / "pyproject.toml").open("a") as f:
            f.write('[tool.testudos]\ntest-dependencies = ["../../libs/core", "pytest"]\n')
        self._git(pkgs["api"], "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "x")
        self._git(pkgs["api"], "branch", "-f", "main")
        (pkgs["core"] / "new.py").write_text("y")

        affected, _ = changed_packages([pkgs["core"], pkgs["api"]], "main")

        assert {p.name for p in affected} == {"core", "api"}

    def test_test_dependencies_are_inherited_from_the_workspace_root(self, mono):
        root, pkgs = mono
        (root / "pyproject.toml").write_text(
            '[tool.testudos]\ntest-dependencies = ["core"]\n'
            '[tool.testudos.workspace]\nmembers = ["libs/*", "apps/*"]\n'
        )
        self._git(root, "add", "-A")
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
        self._git(root, "branch", "-f", "main")
        (pkgs["core"] / "new.py").write_text("y")

        affected, _ = changed_packages([pkgs["core"], pkgs["api"]], "main")

        assert {p.name for p in affected} == {"core", "api"}

    def test_a_requirement_the_run_adds_is_every_tested_packages_dependency(self, mono):
        _, pkgs = mono
        (pkgs["core"] / "new.py").write_text("y")

        impact = change_impact([pkgs["core"], pkgs["api"]], "main", ["core"])

        assert {p.name for p in impact.affected} == {"core", "api"}

    def test_testudos_own_output_is_not_a_change(self, mono):
        """A run's .testudos/ -- even one older releases left unignored -- tests nothing."""
        root, pkgs = mono
        for where in (root, pkgs["core"]):
            (where / ".testudos" / "junit").mkdir(parents=True)
            (where / ".testudos" / "junit" / "3.12.xml").write_text("<testsuites/>")

        affected, rest = changed_packages(list(pkgs.values()), "main")

        assert affected == [] and len(rest) == 4

    def test_a_leaf_change_is_only_the_leaf(self, mono):
        root, pkgs = mono
        (pkgs["api"] / "pyproject.toml").write_text('[project]\nname = "api"\nversion = "0.2"\n')
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "bump")

        affected, _ = changed_packages(list(pkgs.values()), "main")

        assert [p.name for p in affected] == ["api"]

    def test_a_change_outside_every_package_tests_all(self, mono):
        root, pkgs = mono
        (root / "README.md").write_text("changed")

        affected, rest = changed_packages(list(pkgs.values()), "main")

        assert len(affected) == 4 and rest == []

    def test_a_file_moved_between_packages_affects_both(self, mono):
        """The package a file left has lost it, so it is tested too (#296)."""
        root, pkgs = mono
        (pkgs["api"] / "util.py").write_text("x = 1\n")
        self._git(root, "add", "-A")
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "add")
        self._git(root, "checkout", "-q", "main")
        self._git(root, "merge", "-q", "--ff-only", "feature")
        self._git(root, "checkout", "-qb", "move")
        self._git(root, "mv", "apps/api/util.py", "libs/core/util.py")
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "move")

        affected, _ = changed_packages(list(pkgs.values()), "main")

        assert {"api", "core"} <= {p.name for p in affected}

    def test_a_rename_within_a_package_is_only_that_package(self, mono):
        root, pkgs = mono
        (pkgs["api"] / "old.py").write_text("x = 1\n")
        self._git(root, "add", "-A")
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "add")
        self._git(root, "checkout", "-q", "main")
        self._git(root, "merge", "-q", "--ff-only", "feature")
        self._git(root, "checkout", "-qb", "rename")
        self._git(root, "mv", "apps/api/old.py", "apps/api/new.py")
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "rename")

        affected, _ = changed_packages(list(pkgs.values()), "main")

        assert [p.name for p in affected] == ["api"]

    @pytest.mark.parametrize(
        "ref", ["no-such-ref", "0" * 40, "1234567890abcdef1234567890abcdef12345678"]
    )
    def test_a_ref_that_cannot_be_compared_tests_everything(self, mono, ref):
        """A new branch's null `before`, a force-pushed-away commit, a typo (#297)."""
        _, pkgs = mono

        impact = change_impact(list(pkgs.values()), ref)

        assert len(impact.affected) == 4 and impact.not_affected == []
        assert impact.fallback is not None and ref in impact.fallback
        assert set(impact.reasons.values()) == {f"cannot compare against {ref}"}

    def test_a_ref_that_compares_has_no_fallback(self, mono):
        _, pkgs = mono
        assert change_impact(list(pkgs.values()), "main").fallback is None

    def test_outside_a_repository_is_an_error(self, tmp_path):
        with pytest.raises(ChangeDetectionError):
            changed_packages([tmp_path], "main")


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
class TestDependenciesBeyondPep621:
    """Poetry tables and dynamic dependencies are followed, or assumed (#298)."""

    @staticmethod
    def _repo(tmp_path, packages, files=()):
        """A repository of packages (rel path -> pyproject text) on a feature branch."""
        root = tmp_path / "mono"
        for rel, pyproject in packages.items():
            (root / rel).mkdir(parents=True)
            (root / rel / "pyproject.toml").write_text(pyproject)
        for rel, text in files:
            (root / rel).write_text(text)
        git = ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", "init"], check=True)
        subprocess.run([*git, "checkout", "-qb", "feature"], check=True)
        return root

    @staticmethod
    def _affected(root, rels, changed):
        (root / changed).write_text("changed")
        impact = change_impact([root / rel for rel in rels], "main")
        return {p.relative_to(root).as_posix() for p in impact.affected}, impact

    def test_a_poetry_path_dependency_is_followed(self, tmp_path):
        root = self._repo(
            tmp_path,
            {
                "libs/shared": '[tool.poetry]\nname = "shared"\nversion = "0"\n',
                "apps/web": (
                    '[tool.poetry]\nname = "web"\nversion = "0"\n'
                    "[tool.poetry.dependencies]\n"
                    'python = "^3.11"\n'
                    'common = { path = "../../libs/shared", develop = true }\n'
                ),
                "apps/api": '[tool.poetry]\nname = "api"\nversion = "0"\n',
            },
        )
        affected, _ = self._affected(
            root, ["libs/shared", "apps/web", "apps/api"], "libs/shared/x.py"
        )
        assert affected == {"libs/shared", "apps/web"}

    def test_a_poetry_group_dependency_is_followed_by_name(self, tmp_path):
        root = self._repo(
            tmp_path,
            {
                "libs/shared": '[tool.poetry]\nname = "Shared_Lib"\nversion = "0"\n',
                "apps/web": (
                    '[tool.poetry]\nname = "web"\nversion = "0"\n'
                    '[tool.poetry.group.test.dependencies]\nshared-lib = "*"\n'
                ),
            },
        )
        affected, impact = self._affected(root, ["libs/shared", "apps/web"], "libs/shared/x.py")
        assert affected == {"libs/shared", "apps/web"}
        assert impact.reasons[(root / "apps/web").resolve()] == "depends on Shared_Lib"

    def test_setuptools_requirement_files_are_read(self, tmp_path):
        root = self._repo(
            tmp_path,
            {
                "libs/core": '[project]\nname = "core"\nversion = "0"\n',
                "libs/util": '[project]\nname = "util"\nversion = "0"\n',
                "apps/web": (
                    '[project]\nname = "web"\nversion = "0"\ndynamic = ["dependencies"]\n'
                    "[tool.setuptools.dynamic]\n"
                    'dependencies = { file = ["requirements.txt"] }\n'
                ),
                "apps/api": '[project]\nname = "api"\nversion = "0"\n',
            },
            files=[
                ("apps/web/requirements.txt", "-r base.txt\n-e ../../libs/util  # local\n"),
                ("apps/web/base.txt", "--index-url https://example.invalid\ncore>=1\n"),
            ],
        )
        rels = ["libs/core", "libs/util", "apps/web", "apps/api"]
        assert self._affected(root, rels, "libs/core/x.py")[0] == {"libs/core", "apps/web"}
        (root / "libs/core/x.py").unlink()
        assert self._affected(root, rels, "libs/util/x.py")[0] == {"libs/util", "apps/web"}

    def test_unreadable_dynamic_dependencies_are_assumed_to_be_everything(self, tmp_path):
        root = self._repo(
            tmp_path,
            {
                "libs/core": '[project]\nname = "core"\nversion = "0"\n',
                "apps/legacy": (
                    '[project]\nname = "legacy"\nversion = "0"\ndynamic = ["dependencies"]\n'
                ),
                "apps/edge": '[project]\nname = "edge"\nversion = "0"\ndependencies = ["legacy"]\n',
                "apps/api": '[project]\nname = "api"\nversion = "0"\n',
            },
        )
        rels = ["libs/core", "apps/legacy", "apps/edge", "apps/api"]

        affected, impact = self._affected(root, rels, "libs/core/x.py")

        assert affected == {"libs/core", "apps/legacy", "apps/edge"}
        assert "dynamic" in impact.reasons[(root / "apps/legacy").resolve()]
        assert impact.reasons[(root / "apps/edge").resolve()] == "depends on legacy"

    def test_a_missing_requirements_file_is_unknown_not_empty(self, tmp_path):
        root = self._repo(
            tmp_path,
            {
                "libs/core": '[project]\nname = "core"\nversion = "0"\n',
                "apps/web": (
                    '[project]\nname = "web"\nversion = "0"\ndynamic = ["dependencies"]\n'
                    "[tool.setuptools.dynamic]\n"
                    'dependencies = { file = "missing.txt" }\n'
                ),
            },
        )
        affected, _ = self._affected(root, ["libs/core", "apps/web"], "libs/core/x.py")
        assert affected == {"libs/core", "apps/web"}

    def test_nothing_affected_assumes_nothing(self, tmp_path):
        """An unknown package is affected by others' changes, not by none."""
        root = self._repo(
            tmp_path,
            {
                "libs/core": '[project]\nname = "core"\nversion = "0"\n',
                "apps/legacy": (
                    '[project]\nname = "legacy"\nversion = "0"\ndynamic = ["dependencies"]\n'
                ),
            },
        )
        impact = change_impact([root / "libs/core", root / "apps/legacy"], "main")
        assert impact.affected == []


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
class TestChangesUnderAPackageThatContainsOthers:
    """A package that contains others owns what none of them does (#246).

    With a distributable root, every file was inside some package, so a change
    to the root's uv.lock or to CI was attributed to the root alone and its
    members went untested.
    """

    @staticmethod
    def _git(root, *args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    @pytest.fixture
    def repo(self, tmp_path):
        root = tmp_path / "repo"
        for rel, name in [(".", "root"), ("libs/a", "a"), ("libs/b", "b"), ("tools", "tools")]:
            (root / rel).mkdir(parents=True, exist_ok=True)
            (root / rel / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
        (root / "libs" / "conftest.py").write_text("")
        (root / "uv.lock").write_text("x")
        self._git(tmp_path, "init", "-q", "-b", "main", str(root))
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        self._git(root, "checkout", "-qb", "feature")
        return root, [root, root / "libs" / "a", root / "libs" / "b", root / "tools"]

    def test_a_root_lockfile_change_tests_every_member(self, repo):
        root, packages = repo
        (root / "uv.lock").write_text("y")

        affected, rest = changed_packages(packages, "main")

        assert affected == packages and rest == []

    def test_a_ci_change_tests_every_member(self, repo):
        root, packages = repo
        (root / ".github").mkdir()
        (root / ".github" / "ci.yml").write_text("on: push")

        affected, _ = changed_packages(packages, "main")

        assert affected == packages

    def test_a_member_change_is_still_only_that_member(self, repo):
        root, packages = repo
        (root / "libs" / "a" / "mod.py").write_text("")

        affected, _ = changed_packages(packages, "main")

        assert affected == [root / "libs" / "a"]

    def test_the_reasons_say_why(self, repo):
        root, packages = repo
        (root / "uv.lock").write_text("y")

        impact = change_impact(packages, "main")

        assert impact.reasons[root.resolve()] == "uv.lock changed"
        assert impact.reasons[(root / "tools").resolve()] == (
            "uv.lock changed in ., which contains it"
        )

    def test_ignored_files_affect_nothing(self, repo):
        root, packages = repo
        (root / "pyproject.toml").write_text(
            '[project]\nname = "root"\n'
            '[tool.testudos.changed-since]\nignore = ["*.md", "docs/**"]\n'
        )
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "rules")
        self._git(root, "branch", "-f", "main")
        (root / "README.md").write_text("typo")
        (root / "docs").mkdir()
        (root / "docs" / "guide.txt").write_text("x")
        (root / "libs" / "a" / "NOTES.md").write_text("x")

        affected, rest = changed_packages(packages, "main")

        assert affected == [] and rest == packages

    def test_a_global_rule_widens_to_everything(self, tmp_path):
        root = tmp_path / "repo"
        for rel, name in [("libs/a", "a"), ("libs/b", "b")]:
            (root / rel).mkdir(parents=True)
            (root / rel / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
        (root / "pyproject.toml").write_text(
            '[tool.testudos.changed-since]\nglobal = ["libs/a/shared/**"]\n'
        )
        self._git(tmp_path, "init", "-q", "-b", "main", str(root))
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
        self._git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        (root / "libs" / "a" / "shared").mkdir()
        (root / "libs" / "a" / "shared" / "fixtures.py").write_text("")
        packages = [root / "libs" / "a", root / "libs" / "b"]

        impact = change_impact(packages, "main")

        assert impact.affected == packages
        assert "global" in impact.reasons[(root / "libs" / "b").resolve()]

    def test_a_malformed_rule_is_an_error(self, repo):
        root, packages = repo
        (root / "pyproject.toml").write_text(
            '[project]\nname = "root"\n[tool.testudos.changed-since]\nignore = "*.md"\n'
        )

        with pytest.raises(ChangeDetectionError, match="list of path globs"):
            changed_packages(packages, "main")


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
