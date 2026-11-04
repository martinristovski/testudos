"""Tests for scripts/update_fallback_versions.py.

The script runs once a year, so whatever it assumes about the files it edits
is checked here on every CI run instead: a reshaped line breaks this suite in
the PR that reshaped it, not the workflow eleven months later.
"""

import importlib.util
import sys
from datetime import date
from pathlib import Path

import pytest

from testudos.versions import FALLBACK_VERSIONS, SupportedVersion, VersionResolution, VersionSource

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "update_fallback_versions.py"

_spec = importlib.util.spec_from_file_location("update_fallback_versions", SCRIPT)
assert _spec is not None and _spec.loader is not None
update = importlib.util.module_from_spec(_spec)
sys.modules["update_fallback_versions"] = update
_spec.loader.exec_module(update)


class TestTheRealFilesAreShapedAsTheScriptExpects:
    """Every edit the yearly run makes, rehearsed against this checkout."""

    def test_the_fallback_list_is_read_from_versions_py(self):
        assert update.current_fallback(update.VERSIONS_PY.read_text()) == FALLBACK_VERSIONS

    def test_versions_py_can_be_rewritten(self):
        text = update.replace_fallback(update.VERSIONS_PY.read_text(), ["3.99"])
        assert update.current_fallback(text) == ["3.99"]

    def test_claude_md_carries_the_same_list(self):
        """Its copy must match, or the script would rewrite a stale one."""
        claude_md = update.CLAUDE_MD.read_text()
        assert f"`{update.render(FALLBACK_VERSIONS)}`" in claude_md
        assert '`["3.99"]`' in update.replace_claude_md(claude_md, ["3.99"])

    def test_the_project_version_is_bumped_in_pyproject_and_the_lock(self):
        pyproject = update.PYPROJECT.read_text()
        version = update.project_version(pyproject)
        bumped = update.bump_patch(version)

        assert (
            update.project_version(update.replace_project_version(pyproject, version, bumped))
            == bumped
        )
        lock = update.replace_lock_version(update.UV_LOCK.read_text(), version, bumped)
        assert f'name = "testudos"\nversion = "{bumped}"' in lock
        workflow = update.replace_workflow_version(update.WORKFLOW.read_text(), version, bumped)
        assert f'"{bumped}"  # testudos-release' in workflow

    def test_the_changelog_has_a_release_heading_to_insert_above(self):
        entry = update.changelog_entry("9.9.9", date(2030, 10, 1), ["3.11"], ["3.12"])
        changelog = update.insert_changelog_entry(update.CHANGELOG.read_text(), entry)
        assert changelog.index("## [9.9.9]") < changelog.index("## [", changelog.index("[9.9.9]"))


class TestEdits:
    """The individual rewrites, on inputs that are easy to read."""

    VERSIONS_PY = 'A = 1\nFALLBACK_VERSIONS = ["3.10", "3.11"]\nB = 2\n'

    def test_render_matches_the_source_style(self):
        assert update.render(["3.11", "3.12"]) == '["3.11", "3.12"]'

    def test_replace_fallback_touches_only_that_line(self):
        assert update.replace_fallback(self.VERSIONS_PY, ["3.11", "3.12"]) == (
            'A = 1\nFALLBACK_VERSIONS = ["3.11", "3.12"]\nB = 2\n'
        )

    @pytest.mark.parametrize(
        "text",
        ["A = 1\n", 'FALLBACK_VERSIONS = ["3.11"]\nFALLBACK_VERSIONS = ["3.12"]\n'],
        ids=["missing", "twice"],
    )
    def test_anything_but_exactly_one_list_is_an_error(self, text):
        with pytest.raises(ValueError, match="exactly one FALLBACK_VERSIONS"):
            update.replace_fallback(text, ["3.11"])

    def test_a_list_that_is_not_strings_is_an_error(self):
        with pytest.raises(ValueError, match="not a list of strings"):
            update.current_fallback("FALLBACK_VERSIONS = [3.11]\n")

    @pytest.mark.parametrize(
        "version, bumped", [("0.34.0", "0.34.1"), ("1.2.9", "1.2.10"), ("0.0.0", "0.0.1")]
    )
    def test_bump_patch(self, version, bumped):
        assert update.bump_patch(version) == bumped

    @pytest.mark.parametrize("version", ["0.34", "0.34.0rc1", "v0.34.0"])
    def test_only_plain_versions_are_bumped(self, version):
        with pytest.raises(ValueError, match="X.Y.Z"):
            update.bump_patch(version)

    def test_the_lock_edit_leaves_every_other_package_alone(self):
        lock = (
            'name = "other"\nversion = "0.34.0"\n\n'
            'name = "testudos"\nversion = "0.34.0"\nsource = { editable = "." }\n'
        )
        assert update.replace_lock_version(lock, "0.34.0", "0.34.1") == (
            'name = "other"\nversion = "0.34.0"\n\n'
            'name = "testudos"\nversion = "0.34.1"\nsource = { editable = "." }\n'
        )

    def test_the_changelog_entry_names_what_changed(self):
        entry = update.changelog_entry(
            "0.34.1", date(2027, 10, 1), ["3.11", "3.12"], ["3.12", "3.16"]
        )

        assert entry.startswith("## [0.34.1] - 2027-10-01\n\n### Changed\n- ")
        assert "(adds 3.16; drops 3.11)" in " ".join(entry.split())
        assert all(len(line) <= 78 for line in entry.splitlines())

    def test_the_entry_goes_above_the_newest_release(self):
        changelog = "# Changelog\n\nIntro.\n\n## [0.34.0] - 2026-10-17\n\nOld.\n"
        assert update.insert_changelog_entry(changelog, "## [0.34.1] - x\n\nNew.\n\n") == (
            "# Changelog\n\nIntro.\n\n## [0.34.1] - x\n\nNew.\n\n## [0.34.0] - 2026-10-17\n\nOld.\n"
        )


def _resolution(source, *versions):
    return VersionResolution(list(versions), source)


class TestOnlyTheApiIsBelieved:
    """A list from the cache or the bundled fallback is never written back."""

    @pytest.mark.parametrize(
        "source", [VersionSource.CACHE, VersionSource.STALE_CACHE, VersionSource.FALLBACK]
    )
    def test_any_other_source_is_refused(self, monkeypatch, source):
        monkeypatch.setattr(
            "testudos.versions.get_supported_versions_with_source",
            lambda **_: _resolution(source, SupportedVersion("3.12")),
        )

        with pytest.raises(RuntimeError, match="refusing"):
            update.supported_stable_versions()

    def test_pre_release_cycles_are_left_out(self, monkeypatch):
        monkeypatch.setattr(
            "testudos.versions.get_supported_versions_with_source",
            lambda **_: _resolution(
                VersionSource.API,
                SupportedVersion("3.12"),
                SupportedVersion("3.13"),
                SupportedVersion("3.14", prerelease=True),
            ),
        )

        assert update.supported_stable_versions() == ["3.12", "3.13"]

    def test_the_cache_is_not_consulted(self, monkeypatch):
        seen = {}

        def fake(**kwargs):
            seen.update(kwargs)
            return _resolution(VersionSource.API, SupportedVersion("3.12"))

        monkeypatch.setattr("testudos.versions.get_supported_versions_with_source", fake)
        update.supported_stable_versions()

        assert seen == {"use_cache": False}


class TestMain:
    """The whole run, against a copy of the files it edits."""

    @pytest.fixture
    def tree(self, tmp_path, monkeypatch):
        files = {
            "VERSIONS_PY": 'FALLBACK_VERSIONS = ["3.10", "3.11"]\n',
            "CLAUDE_MD": '- Fallback versions `["3.10", "3.11"]` used when API/cache unavailable\n',
            "PYPROJECT": '[project]\nname = "testudos"\nversion = "0.34.0"\n',
            "UV_LOCK": 'name = "testudos"\nversion = "0.34.0"\n',
            "CHANGELOG": "# Changelog\n\n## [0.34.0] - 2026-10-17\n\nOld.\n",
            "WORKFLOW": '        default: "0.34.0"  # testudos-release\n',
            "ACTION": '    default: "0.34.0"  # testudos-release\n',
        }
        paths = {}
        for name, text in files.items():
            path = tmp_path / name.lower()
            path.write_text(text)
            monkeypatch.setattr(update, name, path)
            paths[name] = path
        monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "github_output"))
        return paths

    def _api(self, monkeypatch, *cycles):
        monkeypatch.setattr(
            "testudos.versions.get_supported_versions_with_source",
            lambda **_: _resolution(VersionSource.API, *(SupportedVersion(c) for c in cycles)),
        )

    def test_a_changed_list_updates_every_file(self, tree, monkeypatch, tmp_path):
        self._api(monkeypatch, "3.11", "3.12")

        assert update.main() == 0

        assert tree["VERSIONS_PY"].read_text() == 'FALLBACK_VERSIONS = ["3.11", "3.12"]\n'
        assert '`["3.11", "3.12"]`' in tree["CLAUDE_MD"].read_text()
        assert 'version = "0.34.1"' in tree["PYPROJECT"].read_text()
        assert 'version = "0.34.1"' in tree["UV_LOCK"].read_text()
        assert "## [0.34.1]" in tree["CHANGELOG"].read_text()
        assert '"0.34.1"  # testudos-release' in tree["WORKFLOW"].read_text()
        assert '"0.34.1"  # testudos-release' in tree["ACTION"].read_text()
        outputs = (tmp_path / "github_output").read_text().splitlines()
        assert outputs == [
            "changed=true",
            "versions=3.11, 3.12",
            "added=3.12",
            "removed=3.10",
            "version=0.34.1",
        ]

    def test_an_unchanged_list_touches_nothing(self, tree, monkeypatch, tmp_path):
        self._api(monkeypatch, "3.10", "3.11")
        before = {name: path.read_text() for name, path in tree.items()}

        assert update.main() == 0

        assert {name: path.read_text() for name, path in tree.items()} == before
        assert (tmp_path / "github_output").read_text() == "changed=false\n"

    def test_an_unreachable_api_fails_and_touches_nothing(self, tree, monkeypatch, capsys):
        monkeypatch.setattr(
            "testudos.versions.get_supported_versions_with_source",
            lambda **_: _resolution(VersionSource.FALLBACK, SupportedVersion("3.99")),
        )
        before = {name: path.read_text() for name, path in tree.items()}

        assert update.main() == 1

        assert {name: path.read_text() for name, path in tree.items()} == before
        assert "refusing" in capsys.readouterr().err

    def test_a_misshapen_file_stops_the_run_before_anything_is_written(self, tree, monkeypatch):
        self._api(monkeypatch, "3.11", "3.12")
        tree["CHANGELOG"].write_text("# Changelog with no release yet\n")
        before = {name: path.read_text() for name, path in tree.items()}

        with pytest.raises(ValueError, match="release heading"):
            update.main()

        assert {name: path.read_text() for name, path in tree.items()} == before
