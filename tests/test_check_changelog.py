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


def problems(version, changelog, *, main_version="0.71.1", main_changelog=MAIN):
    return check.problems(
        version=version,
        main_version=main_version,
        changelog=changelog,
        main_changelog=main_changelog,
    )


class TestAnOrdinaryChange:
    def test_with_an_entry(self):
        assert problems("0.71.1", WITH_ENTRY) == []

    def test_without_one(self):
        (problem,) = problems("0.71.1", MAIN)
        assert "Unreleased" in problem

    def test_adding_to_entries_already_waiting(self):
        more = WITH_ENTRY.replace("- A fix.\n", "- A fix.\n- Another.\n")
        assert problems("0.71.1", more, main_changelog=WITH_ENTRY) == []

    def test_entries_already_waiting_are_not_its_own(self):
        assert problems("0.71.1", WITH_ENTRY, main_changelog=WITH_ENTRY) != []


class TestARelease:
    def test_with_its_notes_filed(self):
        assert problems("0.72.0", RELEASED, main_changelog=WITH_ENTRY) == []

    def test_with_entries_left_in_unreleased(self):
        changelog = RELEASED.replace(
            "## [Unreleased]\n", "## [Unreleased]\n\n### Fixed\n- Forgotten.\n"
        )
        (problem,) = problems("0.72.0", changelog, main_changelog=WITH_ENTRY)
        assert "still has entries" in problem

    def test_without_a_section_for_its_version(self):
        (problem,) = problems("0.72.0", MAIN, main_changelog=WITH_ENTRY)
        assert "## [0.72.0]" in problem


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
        (["uv.lock", "src/testudos/cli.py"], False),
        (["src/testudos/cli.py"], False),
        ([], False),
        (None, False),
    ],
    ids=["lock-only", "lock-and-code", "code", "nothing", "unknown"],
)
def test_only_a_lock_change_releases_nothing(changed, expected):
    assert check.releases_nothing(changed) is expected
