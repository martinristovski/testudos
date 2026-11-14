"""Tests for scripts/check_changelog.py: what each kind of pull request must say."""

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_changelog.py"
sys.path.insert(0, str(SCRIPT.parent))

_spec = importlib.util.spec_from_file_location("check_changelog", SCRIPT)
assert _spec is not None and _spec.loader is not None
check = importlib.util.module_from_spec(_spec)
sys.modules["check_changelog"] = check
_spec.loader.exec_module(check)

MAIN = "# Changelog\n\n## [Unreleased]\n\n## [0.71.1] - 2026-11-08\n\n- Old.\n"
WITH_ENTRY = MAIN.replace("## [Unreleased]\n", "## [Unreleased]\n\n### Fixed\n- A fix.\n")
RELEASED = MAIN.replace(
    "## [Unreleased]\n", "## [Unreleased]\n\n## [0.72.0] - 2026-11-20\n\n### Fixed\n- A fix.\n"
)


def problems(version, changelog, *, base_version="0.71.1", base_changelog=MAIN):
    """The check, against main as the branch left it."""
    return check.problems(
        version=version,
        base_version=base_version,
        changelog=changelog,
        base_changelog=base_changelog,
    )


class TestAnOrdinaryChange:
    def test_with_an_entry(self):
        assert problems("0.71.1", WITH_ENTRY) == []

    def test_without_one(self):
        (problem,) = problems("0.71.1", MAIN)
        assert "Unreleased" in problem

    def test_adding_to_entries_already_waiting(self):
        more = WITH_ENTRY.replace("- A fix.\n", "- A fix.\n- Another.\n")
        assert problems("0.71.1", more, base_changelog=WITH_ENTRY) == []

    def test_entries_already_waiting_are_not_its_own(self):
        assert problems("0.71.1", WITH_ENTRY, base_changelog=WITH_ENTRY) != []

    def test_removing_another_changes_entry_is_not_adding_one(self):
        replaced = WITH_ENTRY.replace("- A fix.", "- Mine.")
        (problem,) = problems("0.71.1", replaced, base_changelog=WITH_ENTRY)
        assert "removes entries" in problem and "A fix." in problem


class TestARelease:
    def test_with_its_notes_filed(self):
        assert problems("0.72.0", RELEASED, base_changelog=WITH_ENTRY) == []

    def test_with_entries_left_in_unreleased(self):
        changelog = RELEASED.replace(
            "## [Unreleased]\n", "## [Unreleased]\n\n### Fixed\n- Forgotten.\n"
        )
        (problem,) = problems("0.72.0", changelog, base_changelog=WITH_ENTRY)
        assert "still has entries" in problem

    def test_without_a_section_for_its_version(self):
        (problem,) = problems("0.72.0", MAIN, base_changelog=WITH_ENTRY)
        assert "## [0.72.0]" in problem

    def test_a_heading_of_another_level_does_not_count(self):
        changelog = RELEASED.replace("## [0.72.0]", "### [0.72.0]")
        (problem,) = problems("0.72.0", changelog, base_changelog=WITH_ENTRY)
        assert "## [0.72.0]" in problem

    def test_an_empty_release_section(self):
        changelog = RELEASED.replace("### Fixed\n- A fix.\n", "")
        (problem,) = problems("0.72.0", changelog, base_changelog=WITH_ENTRY)
        assert "needs its notes" in problem

    def test_entries_waiting_on_main_must_be_filed(self):
        changelog = RELEASED.replace("- A fix.", "- Something else.")
        (problem,) = problems("0.72.0", changelog, base_changelog=WITH_ENTRY)
        assert "not under" in problem and "A fix." in problem


class TestMain:
    @pytest.fixture
    def branch(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.71.1"\n')
        (tmp_path / "CHANGELOG.md").write_text(WITH_ENTRY)
        monkeypatch.chdir(tmp_path)

    def test_it_compares_with_where_the_branch_left_main(self, branch, monkeypatch):
        """main has since released 0.72.0; the branch is judged by its own base."""
        files = {
            "base:pyproject.toml": '[project]\nversion = "0.71.1"\n',
            "base:CHANGELOG.md": MAIN,
            "origin/main:pyproject.toml": '[project]\nversion = "0.72.0"\n',
            "origin/main:CHANGELOG.md": RELEASED,
        }

        def git(*args):
            if args[0] == "merge-base":
                return "base\n"
            if args[0] == "diff":
                return "src/testudos/cli.py\n"
            return files.get(args[1]) if args[0] == "show" else None

        monkeypatch.setattr(check, "_git", git)
        assert check.main() == 0

    def test_without_origin_main_it_fails_rather_than_passes(self, branch, monkeypatch, capsys):
        monkeypatch.setattr(check, "_git", lambda *args: None)
        assert check.main() == 1
        assert "fetch" in capsys.readouterr().out


def test_a_version_that_goes_backwards():
    (problem,) = problems("0.71.0", WITH_ENTRY)
    assert "backwards" in problem


def test_a_changelog_without_unreleased():
    (problem,) = problems("0.71.1", MAIN.replace("## [Unreleased]\n\n", ""))
    assert "Unreleased" in problem


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (["uv.lock"], True),
        ([".gitignore", "CLAUDE.md"], True),
        (["scripts/check_changelog.py", "tests/test_check_changelog.py", "justfile"], True),
        (["docs/ARCHITECTURE.md"], True),
        (["uv.lock", "src/testudos/cli.py"], False),
        (["tests/test_cli.py", "src/testudos/cli.py"], False),
        (["src/testudos/cli.py"], False),
        (["pyproject.toml"], False),
        (["README.md"], False),
        (["docs/STABILITY.md"], False),
        ([".github/workflows/release.yml"], False),
        (["testsuite.py"], False),
        (["src/testudos/CLAUDE.md"], False),
        ([], False),
        (None, False),
    ],
    ids=[
        "lock",
        "working-copy",
        "maintainer-tooling",
        "design-reference",
        "lock-and-code",
        "tests-and-code",
        "code",
        "metadata",
        "readme",
        "stability-record",
        "ci",
        "prefix-of-a-directory-name",
        "exempt-name-in-another-directory",
        "nothing",
        "unknown",
    ],
)
def test_only_files_outside_the_release_release_nothing(changed, expected):
    assert check.releases_nothing(changed) is expected
