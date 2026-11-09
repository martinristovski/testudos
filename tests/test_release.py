"""Tests for scripts/release.py: cutting a release from ``## [Unreleased]``."""

import sys
from datetime import date
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import release  # noqa: E402

CHANGELOG = """# Changelog

Intro.

## [Unreleased]

### Fixed
- A fix.

## [0.71.1] - 2026-11-08

### Changed
- Old.
"""


class TestTheRealFilesAreShapedAsTheScriptExpects:
    """What `just release` edits, rehearsed against this checkout."""

    def test_the_version_can_be_set_in_pyproject_and_the_lock(self):
        pyproject = release.PYPROJECT.read_text()
        version = release.project_version(pyproject)

        edited = release.replace_project_version(pyproject, version, "99.0.0")
        assert release.project_version(edited) == "99.0.0"
        lock = release.replace_lock_version(release.UV_LOCK.read_text(), version, "99.0.0")
        assert 'name = "testudos"\nversion = "99.0.0"' in lock

    def test_the_changelog_has_an_unreleased_section(self):
        release.unreleased(release.CHANGELOG.read_text())


class TestUnreleased:
    def test_what_it_holds(self):
        assert release.unreleased(CHANGELOG) == "### Fixed\n- A fix."

    def test_empty(self):
        assert release.unreleased(CHANGELOG.replace("### Fixed\n- A fix.\n\n", "")) == ""

    def test_missing(self):
        with pytest.raises(ValueError, match="Unreleased"):
            release.unreleased(CHANGELOG.replace("## [Unreleased]\n", ""))

    def test_a_heading_with_more_on_its_line(self):
        assert release.unreleased(
            CHANGELOG.replace("## [Unreleased]", "## [Unreleased] - TBD")
        ) == ("### Fixed\n- A fix.")

    def test_release_notes(self):
        assert release.release_notes(CHANGELOG, "0.71.1") == "### Changed\n- Old."
        assert release.release_notes(CHANGELOG, "9.9.9") is None

    def test_last_in_the_file(self):
        assert release.unreleased("# Changelog\n\n## [Unreleased]\n\n- Only.\n") == "- Only."


class TestAddUnreleased:
    def test_to_an_existing_subsection(self):
        changelog = release.add_unreleased(CHANGELOG, "Fixed", "- Another.")
        assert release.unreleased(changelog) == "### Fixed\n- Another.\n- A fix."

    def test_a_new_subsection(self):
        changelog = release.add_unreleased(CHANGELOG, "Changed", "- New.")
        assert release.unreleased(changelog) == "### Fixed\n- A fix.\n\n### Changed\n- New."
        assert "## [0.71.1] - 2026-11-08" in changelog

    def test_a_heading_mentioned_inside_a_line_is_not_the_heading(self):
        tricky = CHANGELOG.replace(
            "### Fixed\n- A fix.\n",
            "#### Changed internals\n- About ### Changed.\n\n### Changed\n- Old.\n",
        )
        changelog = release.add_unreleased(tricky, "Changed", "- New.")
        assert "### Changed\n- New.\n- Old." in changelog
        assert "#### Changed internals\n- About ### Changed." in changelog

    def test_to_an_empty_section(self):
        empty = CHANGELOG.replace("### Fixed\n- A fix.\n\n", "")
        changelog = release.add_unreleased(empty, "Changed", "- New.")
        assert release.unreleased(changelog) == "### Changed\n- New."
        assert "### Changed\n- New.\n\n## [0.71.1]" in changelog


class TestCutRelease:
    def test_the_entries_move_under_the_version(self):
        changelog = release.cut_release(CHANGELOG, "0.72.0", date(2026, 11, 20))

        assert release.unreleased(changelog) == ""
        assert (
            "## [Unreleased]\n\n## [0.72.0] - 2026-11-20\n\n### Fixed\n- A fix.\n\n"
            "## [0.71.1] - 2026-11-08" in changelog
        )

    def test_nothing_to_release_is_refused(self):
        empty = CHANGELOG.replace("### Fixed\n- A fix.\n\n", "")
        with pytest.raises(ValueError, match="nothing to release"):
            release.cut_release(empty, "0.72.0", date(2026, 11, 20))


class TestMain:
    @pytest.fixture
    def checkout(self, tmp_path, monkeypatch):
        files = {
            "PYPROJECT": ("pyproject.toml", '[project]\nname = "testudos"\nversion = "0.71.1"\n'),
            "UV_LOCK": ("uv.lock", 'name = "testudos"\nversion = "0.71.1"\n'),
            "CHANGELOG": ("CHANGELOG.md", CHANGELOG),
        }
        for attr, (name, text) in files.items():
            (tmp_path / name).write_text(text)
            monkeypatch.setattr(release, attr, tmp_path / name)
        return tmp_path

    def test_a_release(self, checkout):
        assert release.main(["0.72.0"]) == 0

        assert 'version = "0.72.0"' in (checkout / "pyproject.toml").read_text()
        assert 'version = "0.72.0"' in (checkout / "uv.lock").read_text()
        assert "## [0.72.0] - " in (checkout / "CHANGELOG.md").read_text()

    @pytest.mark.parametrize("version", ["0.71.1", "0.71.0", "0.72", "v0.72.0"])
    def test_a_version_that_is_not_after_the_current_one_changes_nothing(self, checkout, version):
        before = (checkout / "pyproject.toml").read_text()

        assert release.main([version]) != 0
        assert (checkout / "pyproject.toml").read_text() == before

    def test_an_empty_unreleased_changes_nothing(self, checkout):
        (checkout / "CHANGELOG.md").write_text(CHANGELOG.replace("### Fixed\n- A fix.\n\n", ""))

        assert release.main(["0.72.0"]) == 1
        assert 'version = "0.71.1"' in (checkout / "pyproject.toml").read_text()
