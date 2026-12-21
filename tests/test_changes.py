"""Tests for changes: what a change since a git ref reaches (--changed-since)."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from testudos.changes import ChangeDetectionError, change_impact


def changed_packages(paths: list[Path], ref: str) -> tuple[list[Path], list[Path]]:
    """The packages a change since ``ref`` affects, and the rest, without the reasons."""
    impact = change_impact(paths, ref)
    return impact.affected, impact.not_affected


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

    def test_a_uv_source_given_as_a_list_is_followed(self, tmp_path):
        """Several sources for one package, each with a marker: the local one counts.

        Named apart from its key, so only the path can tie them together.
        """
        root = self._repo(
            tmp_path,
            {
                "libs/shared": '[project]\nname = "shared-impl"\nversion = "0"\n',
                "apps/web": (
                    '[project]\nname = "web"\nversion = "0"\ndependencies = ["common"]\n'
                    "[tool.uv.sources]\n"
                    "common = [\n"
                    '  { path = "../../libs/shared", marker = "sys_platform == \'linux\'" },\n'
                    '  { index = "internal", marker = "sys_platform != \'linux\'" },\n'
                    "]\n"
                ),
                "apps/api": '[project]\nname = "api"\nversion = "0"\n',
            },
        )
        affected, _ = self._affected(
            root, ["libs/shared", "apps/web", "apps/api"], "libs/shared/x.py"
        )
        assert affected == {"libs/shared", "apps/web"}

    def test_a_dynamic_entry_that_is_not_a_string_is_ignored(self, tmp_path):
        """Invalid metadata but valid TOML, in a package that is not even being tested."""
        root = self._repo(
            tmp_path,
            {
                "libs/core": '[project]\nname = "core"\nversion = "0"\n',
                "apps/odd": '[project]\nname = "odd"\nversion = "0"\ndynamic = [{ a = 1 }]\n',
            },
        )
        affected, _ = self._affected(root, ["libs/core"], "libs/core/x.py")
        assert affected == {"libs/core"}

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


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
class TestFileNamesAreReadAsTheyAre:
    """git quotes a name that is not plain ASCII unless told otherwise (#490)."""

    NAMES = ["café.py", "tab\there.py", 'quo"te.py', "two\nlines.py", " spaced .py"]

    @staticmethod
    def _git(root, *args):
        identity = ("-c", "user.email=t@t", "-c", "user.name=t")
        subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True)

    @pytest.fixture(params=[None, "true", "false"], ids=["default", "quoted", "unquoted"])
    def repo(self, tmp_path, request):
        """Two independent packages, under each setting of core.quotePath."""
        root = tmp_path / "ré po"
        for name in ("a", "café"):
            (root / name).mkdir(parents=True)
            (root / name / "pyproject.toml").write_text(
                f'[project]\nname = "p{len(name)}"\nversion = "0"\n'
            )
        self._git(tmp_path, "init", "-q", "-b", "main", str(root))
        if request.param is not None:
            self._git(root, "config", "core.quotePath", request.param)
        (root / ".gitignore").write_text("*.log\n")
        self._git(root, "add", "-A")
        self._git(root, "commit", "-qm", "init")
        return root

    @pytest.mark.parametrize("tracked", [True, False])
    @pytest.mark.parametrize("name", NAMES)
    def test_a_change_reaches_its_package_alone(self, repo, name, tracked):
        packages = [repo / "a", repo / "café"]
        if tracked:
            (packages[1] / name).write_text("before")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-qm", "add")
        (packages[1] / name).write_text("after")

        impact = change_impact(packages, "HEAD")

        assert impact.affected == [packages[1]]
        assert impact.not_affected == [packages[0]]

    def test_an_ignored_file_is_not_a_change(self, repo):
        for name in ("été.log", "two\nlines.log"):
            (repo / "café" / name).write_text("x")

        assert change_impact([repo / "a", repo / "café"], "HEAD").affected == []

    def test_the_rules_match_the_real_name(self, repo):
        (repo / "pyproject.toml").write_text(
            '[tool.testudos.changed-since]\nignore = ["café/notes/**"]\n'
        )
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "rules")
        (repo / "café" / "notes").mkdir()
        (repo / "café" / "notes" / "two\nlines.md").write_text("x")

        assert change_impact([repo / "a", repo / "café"], "HEAD").affected == []

    def test_a_reason_is_one_printable_line(self, repo):
        """A pull request's file name cannot write a workflow command to the log."""
        (repo / "a" / "x\n::error::é.py").write_text("x")

        (reason,) = change_impact([repo / "a", repo / "café"], "HEAD").reasons.values()

        assert reason == "a/x\\n::error::é.py changed"

    @pytest.mark.skipif(sys.platform == "darwin", reason="file names are UTF-8 on macOS")
    def test_a_name_that_does_not_decode_still_counts(self, repo):
        with open(os.fsencode(repo / "a") + b"/caf\xe9.py", "w") as f:
            f.write("x")

        impact = change_impact([repo / "a", repo / "café"], "HEAD")

        assert impact.affected == [repo / "a"]
        assert impact.reasons[repo / "a"] == "a/caf\\udce9.py changed"
