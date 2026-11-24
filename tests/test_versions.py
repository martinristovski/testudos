"""Tests for version resolution."""

import json
import warnings
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import pytest
from conftest import (
    PRERELEASE_CYCLES,
    REAL_GET_JSON,
    STABLE_CYCLES,
    SUPPORTED_CYCLES,
    endoflife_release,
    endoflife_response,
)
from packaging.specifiers import SpecifierSet

from testudos import versions as versions_module
from testudos.python_version import PythonVersion
from testudos.versions import (
    FALLBACK_VERSIONS,
    CacheConfig,
    FetchError,
    SupportedVersion,
    VersionResolutionError,
    VersionSource,
    _fetch_from_api_once,
    _is_prerelease_cycle,
    _save_cache,
    compatibility_check,
    get_supported_python_versions,
    get_supported_versions,
    get_supported_versions_with_source,
    parse_requires_python,
    resolve_test_versions,
    set_cache_config,
)


@pytest.fixture
def mock_api_response():
    """Mock response from endoflife.date API.

    EOL dates are relative to today. Fixed dates made this a time bomb:
    3.10's "2026-10-04" passed, and the test asserting it was still
    supported started failing on every branch with no code change.
    """
    today = datetime.now().date()
    future = (today + timedelta(days=365)).isoformat()
    past = (today - timedelta(days=365)).isoformat()
    return endoflife_response(
        [
            endoflife_release("3.13", eol=False),
            endoflife_release("3.12", eol=False),
            endoflife_release("3.11", eol=future),
            endoflife_release("3.10", eol=future),
            endoflife_release("3.9", eol=past),  # Already EOL
            endoflife_release("3.8", eol=past),  # Already EOL
        ]
    )


@pytest.fixture
def temp_pyproject(tmp_path):
    """Create a temporary pyproject.toml for testing."""

    def _create(requires_python: str | None = ">=3.11"):
        pyproject = tmp_path / "pyproject.toml"
        content = "[project]\n"
        if requires_python:
            content += f'requires-python = "{requires_python}"\n'
        pyproject.write_text(content)
        return pyproject

    return _create


@pytest.fixture
def temp_cache_config(tmp_path):
    """Create a temporary cache configuration for testing."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    config = CacheConfig(
        cache_dir=cache_dir,
        cache_file=cache_dir / "endoflife.json",
        ttl=timedelta(hours=24),
    )
    set_cache_config(config)
    yield config
    # Reset to default after test
    set_cache_config(CacheConfig.default())


class TestGetSupportedPythonVersions:
    """Tests for get_supported_python_versions."""

    def test_fetch_from_api(self, mock_api_response, temp_cache_config):
        """Test fetching versions from API."""
        with patch("testudos.versions._get_json", return_value=mock_api_response):
            versions = get_supported_python_versions(use_cache=False)

            # 3.10 through 3.13 are not EOL; 3.9 and 3.8 are (dates in the past)
            assert versions == ["3.10", "3.11", "3.12", "3.13"]

    def test_fallback_on_api_failure(self, temp_cache_config):
        """Test fallback to bundled versions when API fails."""
        with patch("testudos.versions._get_json", side_effect=FetchError("Network error")):
            versions = get_supported_python_versions(use_cache=False)
            resolution = get_supported_versions_with_source(use_cache=False)

        assert versions == FALLBACK_VERSIONS
        assert "bundled fallback" in (resolution.warning or "")

    def test_cache_saving(self, mock_api_response, temp_cache_config):
        """Test that successful API calls save to cache."""
        with patch("testudos.versions._get_json", return_value=mock_api_response):
            versions = get_supported_python_versions(use_cache=False)

            # Check cache file was created
            assert temp_cache_config.cache_file.exists()
            cache_data = json.loads(temp_cache_config.cache_file.read_text())
            assert "timestamp" in cache_data
            assert "versions" in cache_data
            assert cache_data["versions"] == versions

    def test_cache_loading(self, temp_cache_config):
        """Test loading from valid cache."""
        cached_versions = ["3.11", "3.12", "3.13"]
        cache_data = {
            "timestamp": datetime.now().isoformat(),
            "versions": cached_versions,
        }
        temp_cache_config.cache_file.write_text(json.dumps(cache_data))

        # Should load from cache without hitting API
        with patch("testudos.versions._get_json") as mock_get:
            versions = get_supported_python_versions(use_cache=True)
            assert versions == cached_versions
            mock_get.assert_not_called()

    def test_expired_cache_refetch(self, temp_cache_config, mock_api_response):
        """Test that expired cache triggers refetch."""
        # Create expired cache
        old_timestamp = (datetime.now() - timedelta(hours=25)).isoformat()
        cache_data = {
            "timestamp": old_timestamp,
            "versions": ["3.10"],
        }
        temp_cache_config.cache_file.write_text(json.dumps(cache_data))

        with patch("testudos.versions._get_json", return_value=mock_api_response) as mock_get:
            versions = get_supported_python_versions(use_cache=True)

            # Should have fetched from API (not returned cached ["3.10"])
            assert "3.12" in versions
            mock_get.assert_called_once()

    def test_offline_skips_api_call(self, temp_cache_config):
        """Test that offline mode never hits the API, even with a valid cache."""
        cached_versions = ["3.11", "3.12", "3.13"]
        cache_data = {
            "timestamp": datetime.now().isoformat(),
            "versions": cached_versions,
        }
        temp_cache_config.cache_file.write_text(json.dumps(cache_data))

        with patch("testudos.versions._get_json") as mock_get:
            versions = get_supported_python_versions(offline=True)
            assert versions == cached_versions
            mock_get.assert_not_called()

    def test_offline_uses_expired_cache(self, temp_cache_config):
        """Test that offline mode uses stale cache instead of the bundled fallback."""
        old_timestamp = (datetime.now() - timedelta(hours=25)).isoformat()
        cached_versions = ["3.10", "3.11"]
        cache_data = {
            "timestamp": old_timestamp,
            "versions": cached_versions,
        }
        temp_cache_config.cache_file.write_text(json.dumps(cache_data))

        with patch("testudos.versions._get_json") as mock_get:
            versions = get_supported_python_versions(offline=True)
            assert versions == cached_versions
            mock_get.assert_not_called()

    def test_offline_falls_back_without_cache(self, temp_cache_config):
        """Test that offline mode falls back to bundled versions with no cache."""
        with patch("testudos.versions._get_json") as mock_get:
            resolution = get_supported_versions_with_source(offline=True)

        assert [v.cycle for v in resolution.versions] == FALLBACK_VERSIONS
        assert "Offline mode" in (resolution.warning or "")
        mock_get.assert_not_called()


class TestParseRequiresPython:
    """Tests for parse_requires_python."""

    def test_parse_valid_specifier(self, temp_pyproject):
        """Test parsing valid requires-python."""
        pyproject = temp_pyproject(">=3.11")
        specifier = parse_requires_python(pyproject)

        assert isinstance(specifier, SpecifierSet)
        assert "3.11.0" in specifier
        assert "3.12.0" in specifier
        assert "3.10.0" not in specifier

    def test_complex_specifier(self, temp_pyproject):
        """Test parsing complex version specifier."""
        pyproject = temp_pyproject(">=3.10,<3.13")
        specifier = parse_requires_python(pyproject)

        assert "3.10.0" in specifier
        assert "3.11.0" in specifier
        assert "3.12.0" in specifier
        assert "3.13.0" not in specifier
        assert "3.9.0" not in specifier

    def test_missing_file(self):
        """Test error when pyproject.toml doesn't exist."""
        with pytest.raises(VersionResolutionError, match="not found"):
            parse_requires_python("nonexistent.toml")

    def test_missing_requires_python(self, temp_pyproject):
        """Test error when requires-python is not specified."""
        pyproject = temp_pyproject(requires_python=None)

        with pytest.raises(VersionResolutionError, match="not specified"):
            parse_requires_python(pyproject)

    @pytest.mark.parametrize("value", ['"x"', "3", '["a"]'])
    def test_a_project_that_is_not_a_table_is_a_resolution_error(self, tmp_path, value):
        """Valid TOML, so it reached `.get` on a string: "testudos crashed"."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(f"project = {value}\n")

        with pytest.raises(VersionResolutionError, match=r"\[project\] must be a table"):
            parse_requires_python(pyproject)


class TestExplicitVersionsAreRunAsWritten:
    """A version named is the version run, and each is run once (#250).

    `--python 3.12.3` ran `--python=3.12`, whatever 3.12 uv found: the patch
    was dropped without a word. A repeated request is still one run, since
    results are keyed by version.
    """

    def test_a_patch_is_kept(self, temp_pyproject):
        pyproject = temp_pyproject(">=3.11")

        assert resolve_test_versions(pyproject, explicit_versions=["3.12.3"]) == ["3.12.3"]

    def test_a_patch_and_its_cycle_are_two_requests(self, temp_pyproject):
        pyproject = temp_pyproject(">=3.11")

        versions = resolve_test_versions(pyproject, explicit_versions=["3.11.9", "3.11"])

        assert versions == ["3.11", "3.11.9"]

    def test_an_exact_repeat_collapses(self, temp_pyproject):
        pyproject = temp_pyproject(">=3.11")

        assert resolve_test_versions(pyproject, explicit_versions=["3.12", " 3.12 "]) == ["3.12"]

    def test_the_rest_is_still_sorted(self, temp_pyproject):
        pyproject = temp_pyproject(">=3.11")

        versions = resolve_test_versions(pyproject, explicit_versions=["3.13", "3.11.9", "3.12"])

        assert versions == ["3.11.9", "3.12", "3.13"]

    def test_a_prerelease_sorts_before_its_release(self, temp_pyproject):
        pyproject = temp_pyproject(">=3.11")

        versions = resolve_test_versions(pyproject, explicit_versions=["3.14", "3.14.0rc1"])

        assert versions == ["3.14.0rc1", "3.14"]

    @pytest.mark.parametrize("bad", ["3.12.x", "3.12.3.4", "3", "3.12-dev", "py3.12"])
    def test_a_malformed_request_is_an_error(self, temp_pyproject, bad):
        pyproject = temp_pyproject(">=3.11")

        with pytest.raises(VersionResolutionError, match="Expected a version like"):
            resolve_test_versions(pyproject, explicit_versions=[bad])


class TestInvalidRequiresPython:
    """A `requires-python` PEP 440 rejects is an error message, not a traceback.

    Regression: `SpecifierSet()` raised `InvalidSpecifier` (or `TypeError`
    for a non-string) straight through a CLI that catches only
    `VersionResolutionError`, so the two most common ways to get the field
    wrong both dumped a full Rich traceback.
    """

    @staticmethod
    def _pyproject(tmp_path, line):
        path = tmp_path / "pyproject.toml"
        path.write_text(f'[project]\nname = "probe"\n{line}\n')
        return path

    def test_poetry_caret_syntax_is_named(self, tmp_path):
        pyproject = self._pyproject(tmp_path, 'requires-python = "^3.11"')

        with pytest.raises(VersionResolutionError) as exc:
            parse_requires_python(pyproject)

        assert "^3.11" in str(exc.value)
        assert "Poetry" in str(exc.value)
        assert '">=3.11"' in str(exc.value)

    def test_poetry_tilde_syntax_is_named_too(self, tmp_path):
        pyproject = self._pyproject(tmp_path, 'requires-python = "~3.11"')

        with pytest.raises(VersionResolutionError, match="Poetry"):
            parse_requires_python(pyproject)

    def test_a_compatible_release_specifier_is_valid(self, tmp_path):
        """`~=` is PEP 440 and must not be mistaken for Poetry's `~`."""
        pyproject = self._pyproject(tmp_path, 'requires-python = "~=3.11"')

        assert "3.11.4" in parse_requires_python(pyproject)

    def test_a_missing_operator_is_named(self, tmp_path):
        pyproject = self._pyproject(tmp_path, 'requires-python = "3.11"')

        with pytest.raises(VersionResolutionError) as exc:
            parse_requires_python(pyproject)

        assert "needs an operator" in str(exc.value)

    def test_a_non_string_is_named(self, tmp_path):
        """`requires-python = 3.11` is a TOML float, not a specifier."""
        pyproject = self._pyproject(tmp_path, "requires-python = 3.11")

        with pytest.raises(VersionResolutionError) as exc:
            parse_requires_python(pyproject)

        assert "must be a string" in str(exc.value)
        assert "float" in str(exc.value)

    def test_anything_else_still_explains_itself(self, tmp_path):
        pyproject = self._pyproject(tmp_path, 'requires-python = ">= not a version"')

        with pytest.raises(VersionResolutionError, match="PEP 440 specifier"):
            parse_requires_python(pyproject)


class TestResolveTestVersions:
    """Tests for resolve_test_versions."""

    def test_basic_resolution(self, temp_pyproject):
        """Test basic version resolution."""
        pyproject = temp_pyproject(">=3.11")

        with patch(
            "testudos.versions.get_supported_versions",
            return_value=[
                SupportedVersion("3.10"),
                SupportedVersion("3.11"),
                SupportedVersion("3.12"),
                SupportedVersion("3.13"),
            ],
        ):
            versions = resolve_test_versions(pyproject)

            # Should only include versions >= 3.11
            assert "3.11" in versions
            assert "3.12" in versions
            assert "3.13" in versions
            assert "3.10" not in versions

    def test_supported_param_skips_get_supported_versions(self, temp_pyproject):
        """A caller that already fetched supported versions gets a pure match.

        The multi-package runner prefetches ``get_supported_versions()``
        once for the whole workspace; each package's ``resolve_test_versions``
        call must not call it again.
        """
        pyproject = temp_pyproject(">=3.11")

        with patch("testudos.versions.get_supported_versions") as mock_get_supported:
            versions = resolve_test_versions(
                pyproject,
                supported=[
                    SupportedVersion("3.10"),
                    SupportedVersion("3.11"),
                    SupportedVersion("3.12"),
                ],
            )

        mock_get_supported.assert_not_called()
        assert versions == ["3.11", "3.12"]

    def test_explicit_versions_override(self, temp_pyproject):
        """Test that explicit versions override auto-detection."""
        pyproject = temp_pyproject(">=3.11")

        versions = resolve_test_versions(pyproject, explicit_versions=["3.10", "3.12"])

        # Should use explicit versions, ignoring requires-python
        assert versions == ["3.10", "3.12"]

    def test_explicit_versions_sorted(self, temp_pyproject):
        """Test that explicit versions are sorted."""
        pyproject = temp_pyproject(">=3.11")

        versions = resolve_test_versions(pyproject, explicit_versions=["3.13", "3.11", "3.12"])

        # Should be sorted
        assert versions == ["3.11", "3.12", "3.13"]

    def test_explicit_versions_validation(self, temp_pyproject):
        """Test that invalid explicit versions raise an error."""
        pyproject = temp_pyproject(">=3.11")

        with pytest.raises(VersionResolutionError, match="Invalid Python version"):
            resolve_test_versions(pyproject, explicit_versions=["3.11", "invalid"])

    def test_no_compatible_versions(self, temp_pyproject):
        """Test error when no compatible versions found."""
        pyproject = temp_pyproject(">=3.20")

        with patch(
            "testudos.versions.get_supported_versions",
            return_value=[
                SupportedVersion("3.10"),
                SupportedVersion("3.11"),
                SupportedVersion("3.12"),
            ],
        ):
            with pytest.raises(VersionResolutionError, match="No Python versions found"):
                resolve_test_versions(pyproject)

    def test_explicit_prerelease_version(self, temp_pyproject):
        """Test that an explicit pre-release version is accepted."""
        pyproject = temp_pyproject(">=3.11")

        versions = resolve_test_versions(pyproject, explicit_versions=["3.13", "3.14.0rc1"])

        assert versions == ["3.13", "3.14.0rc1"]

    def test_include_prerelease_false_excludes_prerelease(self, temp_pyproject):
        """A cycle with no stable release is excluded by default.

        endoflife.date lists a cycle as soon as it is branched, reporting it
        as a bare "3.15" while 3.15 is still in alpha. Without the release
        status this looks identical to a stable cycle.
        """
        pyproject = temp_pyproject(">=3.11")

        with patch(
            "testudos.versions.get_supported_versions",
            return_value=[
                SupportedVersion("3.13"),
                SupportedVersion("3.14"),
                SupportedVersion("3.15", prerelease=True),
            ],
        ):
            versions = resolve_test_versions(pyproject)

        assert versions == ["3.13", "3.14"]

    def test_include_prerelease_true_includes_prerelease(self, temp_pyproject):
        """--include-prerelease opts back in to unreleased cycles."""
        pyproject = temp_pyproject(">=3.11")

        with patch(
            "testudos.versions.get_supported_versions",
            return_value=[
                SupportedVersion("3.13"),
                SupportedVersion("3.14"),
                SupportedVersion("3.15", prerelease=True),
            ],
        ):
            versions = resolve_test_versions(pyproject, include_prerelease=True)

        assert versions == ["3.13", "3.14", "3.15"]

    def test_error_mentions_excluded_prereleases(self, temp_pyproject):
        """If only pre-releases match, say so instead of just 'none found'."""
        pyproject = temp_pyproject(">=3.15")

        with patch(
            "testudos.versions.get_supported_versions",
            return_value=[
                SupportedVersion("3.14"),
                SupportedVersion("3.15", prerelease=True),
            ],
        ):
            with pytest.raises(VersionResolutionError, match="include-prerelease"):
                resolve_test_versions(pyproject)

    def test_offline_passed_to_get_supported_versions(self, temp_pyproject):
        """Test that offline=True is forwarded to get_supported_python_versions."""
        pyproject = temp_pyproject(">=3.11")

        with patch(
            "testudos.versions.get_supported_versions",
            return_value=[SupportedVersion("3.11"), SupportedVersion("3.12")],
        ) as mock_get_supported:
            resolve_test_versions(pyproject, offline=True)

            mock_get_supported.assert_called_once_with(offline=True)

    def test_narrow_range(self, temp_pyproject):
        """Test resolution with narrow version range."""
        pyproject = temp_pyproject(">=3.11,<3.13")

        with patch(
            "testudos.versions.get_supported_versions",
            return_value=[
                SupportedVersion("3.10"),
                SupportedVersion("3.11"),
                SupportedVersion("3.12"),
                SupportedVersion("3.13"),
            ],
        ):
            versions = resolve_test_versions(pyproject)

            assert versions == ["3.11", "3.12"]
            assert "3.10" not in versions
            assert "3.13" not in versions


class TestPatchLevelRequiresPython:
    """A cycle is placed by the release uv will install, not by X.Y.0.

    Regression: a cycle was admitted or rejected on whether its ``.0``
    release satisfied ``requires-python``, but ``uv run --python=3.12``
    installs the newest 3.12.x. The two disagree for every patch-level
    bound, in both directions.
    """

    SUPPORTED = [
        SupportedVersion("3.10", latest="3.10.18"),
        SupportedVersion("3.11", latest="3.11.13"),
        SupportedVersion("3.12", latest="3.12.11"),
        SupportedVersion("3.13", latest="3.13.7"),
    ]

    def _resolve(self, temp_pyproject, requires_python, supported=None):
        return resolve_test_versions(
            temp_pyproject(requires_python), supported=supported or self.SUPPORTED
        )

    def test_a_patch_level_floor_keeps_its_cycle(self, temp_pyproject):
        """`>=3.12.4` is satisfied by 3.12.11, which is what uv installs."""
        assert self._resolve(temp_pyproject, ">=3.12.4") == ["3.12", "3.13"]

    def test_a_patch_level_ceiling_drops_its_cycle(self, temp_pyproject):
        """`<3.12.5` is not satisfied by 3.12.11, so 3.12 must not be tested."""
        assert self._resolve(temp_pyproject, ">=3.11,<3.12.5") == ["3.11"]

    def test_an_exclusive_floor_keeps_the_cycle_above_it(self, temp_pyproject):
        """PEP 440 `>3.10` excludes 3.10.0 but not 3.10.18."""
        assert self._resolve(temp_pyproject, ">3.10") == ["3.10", "3.11", "3.12", "3.13"]

    def test_one_excluded_patch_does_not_drop_the_cycle(self, temp_pyproject):
        assert self._resolve(temp_pyproject, ">=3.10,!=3.11.0") == [
            "3.10",
            "3.11",
            "3.12",
            "3.13",
        ]

    def test_a_cycle_without_a_known_latest_is_any_of_its_releases(self, temp_pyproject):
        """TESTUDOS_PYTHON_VERSIONS and the bundled fallback record no `latest` (#371).

        Matched as X.Y.0, a patch-level floor dropped its own cycle -- the
        floor, with nothing saying so -- and one excluded release dropped
        the whole cycle. uv is asked for a release the specifier allows.
        """
        supported = [SupportedVersion("3.11"), SupportedVersion("3.12"), SupportedVersion("3.13")]

        assert self._resolve(temp_pyproject, ">=3.11.4", supported) == ["3.11", "3.12", "3.13"]
        assert self._resolve(temp_pyproject, ">=3.11,!=3.12.0", supported) == [
            "3.11",
            "3.12",
            "3.13",
        ]
        assert self._resolve(temp_pyproject, ">=3.12", supported) == ["3.12", "3.13"]
        assert self._resolve(temp_pyproject, "<3.12", supported) == ["3.11"]
        assert self._resolve(temp_pyproject, "<3.12.5", supported) == ["3.11", "3.12"]

    def test_an_unparseable_latest_is_any_of_the_cycles_releases(self, temp_pyproject):
        supported = [SupportedVersion("3.12", latest="not-a-version")]

        assert self._resolve(temp_pyproject, ">=3.12") == ["3.12", "3.13"]
        assert self._resolve(temp_pyproject, ">=3.12.4", supported) == ["3.12"]

    def test_a_cycle_that_is_not_a_version_is_skipped(self, temp_pyproject):
        supported = [SupportedVersion("nightly", latest="4.0.0"), SupportedVersion("3.12")]

        assert self._resolve(temp_pyproject, ">=3.11", supported) == ["3.12"]

    def test_the_canned_api_response_drives_the_same_answer(
        self, temp_pyproject, temp_cache_config
    ):
        """End to end, through the real parsing path: 3.12's latest is 3.12.11."""
        assert resolve_test_versions(temp_pyproject(">=3.12.4")) == ["3.12", "3.13", "3.14"]


class TestLatestSurvivesTheCache:
    """The release to match against has to outlive one process."""

    def test_round_trip(self, temp_cache_config):
        first = get_supported_versions()
        assert {v.cycle: v.latest for v in first}["3.12"] == "3.12.11"

        # Second call is served from the cache written by the first.
        with patch("testudos.versions._fetch_from_api") as mock_fetch:
            cached = get_supported_versions()

        mock_fetch.assert_not_called()
        assert {v.cycle: v.latest for v in cached} == {v.cycle: v.latest for v in first}

    def test_a_cache_written_before_latest_existed_is_still_usable(self, temp_cache_config):
        temp_cache_config.cache_dir.mkdir(parents=True, exist_ok=True)
        temp_cache_config.cache_file.write_text(
            json.dumps(
                {
                    "timestamp": datetime.now().isoformat(),
                    "versions": ["3.11", "3.12"],
                    "prereleases": [],
                }
            )
        )

        with patch("testudos.versions._fetch_from_api") as mock_fetch:
            versions = get_supported_versions()

        mock_fetch.assert_not_called()
        assert [(v.cycle, v.latest) for v in versions] == [("3.11", None), ("3.12", None)]

    def test_a_malformed_latest_map_is_not_a_usable_cache(self, temp_cache_config):
        temp_cache_config.cache_dir.mkdir(parents=True, exist_ok=True)
        temp_cache_config.cache_file.write_text(
            json.dumps(
                {
                    "timestamp": datetime.now().isoformat(),
                    "versions": ["3.11"],
                    "prereleases": [],
                    "latest": ["3.11.13"],
                }
            )
        )

        # Falls through to the API rather than reading a shape it cannot trust.
        assert [v.cycle for v in get_supported_versions()] == SUPPORTED_CYCLES


class TestPrereleaseCycleDetection:
    """Tests for reading release status out of an endoflife.date entry."""

    def test_latest_alpha_marks_cycle_prerelease(self):
        assert _is_prerelease_cycle(endoflife_release("3.15", eol=False, latest="3.15.0a1"))

    def test_latest_rc_marks_cycle_prerelease(self):
        assert _is_prerelease_cycle(endoflife_release("3.15", eol=False, latest="3.15.0rc2"))

    def test_stable_latest_is_not_prerelease(self):
        assert not _is_prerelease_cycle(endoflife_release("3.13", eol=False, latest="3.13.2"))

    def test_future_release_date_marks_cycle_prerelease(self):
        future = (datetime.now() + timedelta(days=200)).date().isoformat()
        assert _is_prerelease_cycle(endoflife_release("3.15", eol=False, release_date=future))

    def test_past_release_date_is_not_prerelease(self):
        past = (datetime.now() - timedelta(days=200)).date().isoformat()
        assert not _is_prerelease_cycle(endoflife_release("3.13", eol=False, release_date=past))

    def test_latest_wins_over_release_date(self):
        past = (datetime.now() - timedelta(days=10)).date().isoformat()
        entry = endoflife_release("3.15", eol=False, latest="3.15.0rc1", release_date=past)
        assert _is_prerelease_cycle(entry) is True

    def test_missing_fields_default_to_stable(self):
        assert _is_prerelease_cycle({"name": "3.13"}) is False

    def test_unparseable_fields_default_to_stable(self):
        entry = {"name": "3.13", "latest": {"name": "??"}, "releaseDate": "??"}
        assert _is_prerelease_cycle(entry) is False

    def test_a_null_latest_falls_back_to_the_release_date(self):
        """v1 sends `latest: null` for a cycle with no documented release."""
        future = (datetime.now() + timedelta(days=200)).date().isoformat()
        entry = endoflife_release("3.16", eol=False, release_date=future)
        assert entry["latest"] is None
        assert _is_prerelease_cycle(entry) is True


class TestSupportedVersionCache:
    """The cache must round-trip release status, and tolerate older caches."""

    def test_prerelease_flag_survives_the_cache(self, temp_cache_config):
        fetched = [SupportedVersion("3.14"), SupportedVersion("3.15", prerelease=True)]
        with patch("testudos.versions._fetch_from_api", return_value=fetched):
            get_supported_versions()

        cached = get_supported_versions()
        assert cached == fetched

    def test_cache_without_prerelease_key_reads_as_stable(self, temp_cache_config):
        """A cache written before release status existed still loads."""
        temp_cache_config.cache_dir.mkdir(parents=True, exist_ok=True)
        temp_cache_config.cache_file.write_text(
            json.dumps({"timestamp": datetime.now().isoformat(), "versions": ["3.13", "3.14"]})
        )

        assert get_supported_versions() == [SupportedVersion("3.13"), SupportedVersion("3.14")]


class TestUnusableCacheFallsThrough:
    """A cache the process cannot write or read is never fatal.

    The documented chain is fresh cache -> API -> stale cache -> bundled
    fallback. Every failure below used to break out of it with an unhandled
    exception, which surfaced as a raw traceback at the CLI.
    """

    @pytest.mark.parametrize(
        "failing",
        ["testudos.versions._ensure_cache_dir", "tempfile.mkstemp", "os.replace"],
    )
    def test_unwritable_cache_does_not_discard_a_successful_fetch(self, temp_cache_config, failing):
        """The answer is already in hand; a failed write must not lose it.

        Each patched call is one step of the write: a read-only $HOME fails
        at the mkdir, a full disk or hardened sandbox at the temp file, and
        a cross-device or permission problem at the rename.
        """
        fetched = [SupportedVersion("3.12")]
        with (
            patch("testudos.versions._fetch_from_api", return_value=fetched),
            patch(failing, side_effect=PermissionError("read-only file system")),
        ):
            assert get_supported_versions(use_cache=False) == fetched

    def test_failed_write_leaves_no_temp_file_behind(self, temp_cache_config):
        """A rename that fails must not litter the cache directory."""
        temp_cache_config.cache_dir.mkdir(parents=True, exist_ok=True)
        with (
            patch("testudos.versions._fetch_from_api", return_value=[SupportedVersion("3.12")]),
            patch("os.replace", side_effect=OSError("boom")),
        ):
            get_supported_versions(use_cache=False)

        assert list(temp_cache_config.cache_dir.iterdir()) == []

    def test_directory_at_the_cache_path_is_a_miss(self, temp_cache_config):
        """A stale directory where the cache file belongs reads as no cache."""
        temp_cache_config.cache_file.mkdir(parents=True)

        resolution = get_supported_versions_with_source(offline=True)

        assert resolution.versions == [SupportedVersion(v) for v in FALLBACK_VERSIONS]
        assert "no cached version data" in (resolution.warning or "")

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param('{"timestamp": "2026-01-01T00:00:00"}', id="missing-versions-key"),
            pytest.param("[1, 2, 3]", id="list-not-object"),
            pytest.param(
                '{"timestamp": "2026-01-01T00:00:00", "versions": null}', id="versions-null"
            ),
            pytest.param('{"timestamp": 5, "versions": ["3.12"]}', id="timestamp-not-a-string"),
            pytest.param(
                '{"timestamp": "nonsense", "versions": ["3.12"]}', id="timestamp-unparseable"
            ),
            pytest.param(
                '{"timestamp": "2026-01-01T00:00:00", "versions": [3.12]}',
                id="versions-not-strings",
            ),
            pytest.param(
                '{"timestamp": "2026-01-01T00:00:00", "versions": ["3.12"], "prereleases": 1}',
                id="prereleases-not-a-list",
            ),
            pytest.param("{not json", id="truncated"),
            # Valid JSON of the right shape that the *age* computation used
            # to raise TypeError on: "can't subtract offset-naive and
            # offset-aware datetimes", straight out of `testudos run`.
            pytest.param(
                '{"timestamp": "2026-01-01T00:00:00+00:00", "versions": ["3.12"]}',
                id="timestamp-timezone-aware",
            ),
        ],
    )
    @pytest.mark.parametrize("offline", [False, True])
    def test_malformed_cache_payloads_fall_through(self, temp_cache_config, payload, offline):
        """Valid JSON of the wrong shape is a cache miss, not a crash.

        These shapes are reachable without hand-editing: the cache file is
        shared by every testudos process and written without a lock.
        """
        temp_cache_config.cache_dir.mkdir(parents=True, exist_ok=True)
        temp_cache_config.cache_file.write_text(payload)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            versions = get_supported_versions(offline=offline)

        assert versions

    def test_cache_file_stays_readable(self, temp_cache_config):
        """A shared cache directory must not end up with a 0600 cache file."""
        with patch("testudos.versions._fetch_from_api", return_value=[SupportedVersion("3.12")]):
            get_supported_versions(use_cache=False)

        assert temp_cache_config.cache_file.stat().st_mode & 0o777 == 0o644

    def test_cache_write_is_atomic(self, temp_cache_config):
        """A reader never sees a half-written file, and no temp file is left."""
        fetched = [SupportedVersion("3.13"), SupportedVersion("3.15", prerelease=True)]
        with patch("testudos.versions._fetch_from_api", return_value=fetched):
            get_supported_versions(use_cache=False)

        assert json.loads(temp_cache_config.cache_file.read_text())["versions"] == [
            "3.13",
            "3.15",
        ]
        assert [p.name for p in temp_cache_config.cache_dir.iterdir()] == [
            temp_cache_config.cache_file.name
        ]


class TestDegenerateApiResponse:
    """A response that yields no cycles is a failure, not an answer.

    Regression: an empty parse result raised nothing, so it was returned
    with no warning and written to the cache, where it served "no Python is
    supported" for the full 24-hour TTL -- long after the API recovered.
    Every run in that window died with "No Python versions found ...
    Supported versions: ".
    """

    def test_an_empty_response_falls_back_and_warns(self, temp_cache_config):
        with patch("testudos.versions._fetch_from_api", return_value=[]):
            resolution = get_supported_versions_with_source()

        assert [v.cycle for v in resolution.versions] == FALLBACK_VERSIONS
        assert "bundled fallback versions" in (resolution.warning or "")

    def test_an_empty_response_is_not_cached(self, temp_cache_config):
        with patch("testudos.versions._fetch_from_api", return_value=[]):
            get_supported_versions()

        assert not temp_cache_config.cache_file.exists()

    def test_an_empty_response_prefers_a_stale_cache(self, temp_cache_config):
        temp_cache_config.cache_file.write_text(
            json.dumps(
                {
                    "timestamp": (datetime.now() - timedelta(days=7)).isoformat(),
                    "versions": ["3.11", "3.12"],
                    "prereleases": [],
                }
            )
        )

        with patch("testudos.versions._fetch_from_api", return_value=[]):
            resolution = get_supported_versions_with_source()

        assert [v.cycle for v in resolution.versions] == ["3.11", "3.12"]
        assert "using cached version data" in (resolution.warning or "")

    def test_a_cache_holding_no_versions_is_not_usable(self, temp_cache_config):
        """A cache poisoned by an older testudos must not be believed."""
        temp_cache_config.cache_file.write_text(
            json.dumps(
                {
                    "timestamp": datetime.now().isoformat(),
                    "versions": [],
                    "prereleases": [],
                }
            )
        )

        with patch(
            "testudos.versions._fetch_from_api", return_value=[SupportedVersion("3.13")]
        ) as mock_fetch:
            versions = get_supported_versions()

        mock_fetch.assert_called_once()
        assert [v.cycle for v in versions] == ["3.13"]

    def test_saving_no_versions_writes_nothing(self, temp_cache_config):
        _save_cache([])

        assert not temp_cache_config.cache_file.exists()

    @pytest.mark.parametrize("field", ["eolFrom", "releaseDate"])
    def test_an_offset_bearing_date_is_never_a_type_error(self, temp_cache_config, field):
        """An aware datetime cannot be compared with naive `now()`. The v1
        fields are dates, so a value carrying a time is not one: the cycle is
        judged by its other fields instead of raising out of the run."""
        entry = endoflife_release("3.13", eol=False, latest="3.13.7")
        entry[field] = "2090-01-01T00:00:00+00:00"
        response = endoflife_response([entry])

        with patch("testudos.versions._get_json", return_value=response):
            resolution = get_supported_versions_with_source()

        assert resolution.source is VersionSource.API
        assert resolution.versions == [SupportedVersion("3.13", latest="3.13.7")]

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"message": "blocked by proxy"}, id="json-object"),
            pytest.param({"result": {"releases": "3.12"}}, id="releases-not-a-list"),
            pytest.param(endoflife_response(["3.12", "3.13"]), id="entries-not-objects"),
            pytest.param(
                endoflife_response([{"name": 3.12, "isEol": False}]), id="name-not-a-string"
            ),
            pytest.param(endoflife_response([{"isEol": False}]), id="name-missing"),
            # API v0's bare array: if the endpoint were ever pointed back at
            # it, that is a failure, not "no Python".
            pytest.param([{"cycle": "3.13", "eol": False}], id="v0-array"),
        ],
    )
    def test_a_malformed_response_falls_back_instead_of_raising(self, temp_cache_config, payload):
        """A response of the wrong shape is a failed step, not an error out of the chain."""
        response = payload

        with patch("testudos.versions._get_json", return_value=response):
            resolution = get_supported_versions_with_source()

        assert [v.cycle for v in resolution.versions] == FALLBACK_VERSIONS
        assert "bundled fallback versions" in (resolution.warning or "")
        assert not temp_cache_config.cache_file.exists()


class TestDegradedResolutionIsAlwaysReported:
    """The fallback warnings must reach the user from every command that resolves.

    "Each fallback warns" is the whole safety story for a network failure:
    unwarned, a project tests the bundled guess instead of its own matrix and
    reports success. So the CLI prints them, rather than `warnings.warn`, which
    a `PYTHONWARNINGS=ignore` set in CI for unrelated reasons switches off.
    """

    # Named versions: each package asks for the list as it plans, to
    # tell which are pre-releases.
    NAMED = '[tool.testudos]\npython-versions = ["3.12"]\nallow-failure = ["prerelease"]\n'

    @staticmethod
    def _invoke(args):
        from typer.testing import CliRunner

        from testudos.cli import app

        with patch("testudos.versions._get_json", side_effect=FetchError("down")):
            return CliRunner().invoke(app, args)

    @staticmethod
    def _project(path, extra=""):
        path.mkdir(parents=True, exist_ok=True)
        (path / "pyproject.toml").write_text(
            f'[project]\nname = "{path.name}"\nrequires-python = ">=3.11"\n{extra}'
        )
        return path

    def test_the_warning_names_the_guess(self, temp_cache_config):
        with patch("testudos.versions._get_json", side_effect=FetchError("down")):
            resolution = get_supported_versions_with_source(use_cache=False)

        assert ", ".join(FALLBACK_VERSIONS) in (resolution.warning or "")

    def test_resolving_prints_nothing(self, temp_cache_config, capsys):
        """A library call: the warning is returned, for the caller to show."""
        with patch("testudos.versions._get_json", side_effect=FetchError("down")):
            get_supported_versions_with_source(use_cache=False)

        assert capsys.readouterr() == ("", "")

    def test_the_cli_prints_it_on_stderr_whatever_the_filter(self, temp_cache_config, tmp_path):
        """stdout is reserved for --format json, which must stay parseable."""
        from typer.testing import CliRunner

        from testudos.cli import app

        project = self._project(tmp_path / "p")
        with (
            patch("testudos.versions._get_json", side_effect=FetchError("down")),
            warnings.catch_warnings(),
        ):
            warnings.simplefilter("ignore")
            result = CliRunner().invoke(app, ["versions", str(project), "--format", "json"])

        assert result.exit_code == 0, result.output
        json.loads(result.stdout)
        assert "bundled fallback" in " ".join(result.stderr.split())

    @pytest.mark.parametrize("settings", ["", NAMED], ids=["auto-detected", "named"])
    @pytest.mark.parametrize(
        "mode", [["--dry-run"], ["--matrix", "package-version"]], ids=["run", "matrix"]
    )
    def test_a_workspace_says_it_once(self, temp_cache_config, tmp_path, settings, mode):
        for name in ("alpha", "beta"):
            self._project(tmp_path / name, settings)

        result = self._invoke(["run", str(tmp_path), "--discover", *mode])

        assert result.exit_code == 0, result.output
        assert " ".join(result.stderr.split()).count("No usable version data") == 1

    def test_named_versions_hear_what_the_fallback_costs_them(self, temp_cache_config, tmp_path):
        """Their matrix is their own: it is which of them are pre-releases that is guessed."""
        for name in ("alpha", "beta"):
            self._project(tmp_path / name, self.NAMED)

        result = self._invoke(["run", str(tmp_path), "--discover", "--dry-run"])

        assert result.exit_code == 0, result.output
        stderr = " ".join(result.stderr.split())
        assert stderr.count('allow-failure "prerelease" lets none of them fail') == 1
        assert "the matrix is a guess" not in stderr

    @pytest.mark.parametrize(
        "mode", [["--dry-run"], ["--matrix", "package-version"]], ids=["run", "matrix"]
    )
    def test_a_run_refused_as_it_plans_says_it_first(self, temp_cache_config, tmp_path, mode):
        """Planning named versions fetches the list before it checks the options."""
        project = self._project(tmp_path / "p", self.NAMED)

        result = self._invoke(["run", str(project), "--resolution", "highest", "--locked", *mode])

        assert result.exit_code == 4, result.output
        stderr = " ".join(result.stderr.split())
        assert "cannot be combined with --locked" in stderr
        assert stderr.index("No usable version data") < stderr.index("cannot be combined")


class TestVersionSourceIsReported:
    """Which step of the chain answered, for a machine to assert on."""

    def test_api(self, temp_cache_config):
        assert get_supported_versions_with_source().source is VersionSource.API

    def test_fresh_cache(self, temp_cache_config):
        get_supported_versions()  # writes the cache

        assert get_supported_versions_with_source().source is VersionSource.CACHE

    def test_stale_cache(self, temp_cache_config):
        temp_cache_config.cache_file.write_text(
            json.dumps(
                {
                    "timestamp": (datetime.now() - timedelta(days=7)).isoformat(),
                    "versions": ["3.11"],
                    "prereleases": [],
                }
            )
        )

        with patch("testudos.versions._get_json", side_effect=FetchError("down")):
            resolution = get_supported_versions_with_source()

        assert resolution.source is VersionSource.STALE_CACHE

    def test_fallback(self, temp_cache_config):
        with patch("testudos.versions._get_json", side_effect=FetchError("down")):
            resolution = get_supported_versions_with_source(use_cache=False)

        assert resolution.source is VersionSource.FALLBACK

    def test_offline_reads_the_cache_without_warning(self, temp_cache_config):
        get_supported_versions()  # writes the cache

        resolution = get_supported_versions_with_source(offline=True)

        assert resolution.source is VersionSource.CACHE
        assert resolution.warning is None

    def test_offline_with_an_expired_cache_says_it_was_stale(self, temp_cache_config):
        """--offline asks for this, so it is labelled but not warned about."""
        temp_cache_config.cache_file.write_text(
            json.dumps(
                {
                    "timestamp": (datetime.now() - timedelta(days=7)).isoformat(),
                    "versions": ["3.11"],
                    "prereleases": [],
                }
            )
        )

        resolution = get_supported_versions_with_source(offline=True)

        assert resolution.source is VersionSource.STALE_CACHE
        assert resolution.warning is None


class TestEndoflifeApiV1:
    """The v1 response is read the way endoflife.date documents it.

    Regression: testudos called API v0 (/api/python.json), which
    endoflife.date has deprecated and will decommission. A fetch that fails
    does not fail a run -- it falls back to the bundled list -- so the day v0
    went away every run would have tested a guess, with only a warning to say
    so.
    """

    def _resolve(self, *releases):
        response = endoflife_response(list(releases))
        with patch("testudos.versions._get_json", return_value=response) as mock_get:
            resolution = get_supported_versions_with_source(use_cache=False)
        return resolution, mock_get

    def test_the_v1_product_endpoint_is_requested(self, temp_cache_config):
        _, mock_get = self._resolve(endoflife_release("3.13", eol=False))

        assert mock_get.call_args.args[0] == "https://endoflife.date/api/v1/products/python"

    def test_the_eol_date_decides_even_when_is_eol_is_stale(self, temp_cache_config):
        """isEol is computed at site build time, so it lags the date."""
        yesterday = (datetime.now() - timedelta(days=1)).date().isoformat()
        stale = endoflife_release("3.10", eol=yesterday)
        stale["isEol"] = False

        resolution, _ = self._resolve(stale, endoflife_release("3.13", eol=False))

        assert [v.cycle for v in resolution.versions] == ["3.13"]

    def test_a_cycle_is_eol_on_its_eol_date(self, temp_cache_config):
        today = datetime.now().date().isoformat()

        resolution, _ = self._resolve(
            endoflife_release("3.10", eol=today), endoflife_release("3.13", eol=False)
        )

        assert [v.cycle for v in resolution.versions] == ["3.13"]

    @pytest.mark.parametrize("is_eol, kept", [(False, True), (True, False)])
    def test_is_eol_decides_when_there_is_no_date(self, temp_cache_config, is_eol, kept):
        resolution, _ = self._resolve(
            endoflife_release("3.12", eol=is_eol), endoflife_release("3.13", eol=False)
        )

        assert ("3.12" in [v.cycle for v in resolution.versions]) is kept

    def test_a_cycle_with_no_support_status_is_not_tested(self, temp_cache_config):
        unknown = endoflife_release("3.12", eol=False)
        del unknown["isEol"], unknown["eolFrom"]

        resolution, _ = self._resolve(unknown, endoflife_release("3.13", eol=False))

        assert [v.cycle for v in resolution.versions] == ["3.13"]

    def test_latest_is_read_from_its_object(self, temp_cache_config):
        resolution, _ = self._resolve(
            endoflife_release("3.13", eol=False, latest="3.13.16"),
            endoflife_release("3.14", eol=False),  # latest: null
        )

        assert resolution.versions == [
            SupportedVersion("3.13", latest="3.13.16"),
            SupportedVersion("3.14", latest=None),
        ]

    def test_the_cache_written_from_v1_is_the_cache_format_it_always_was(self, temp_cache_config):
        """Caches are shared between testudos versions, so the format holds."""
        self._resolve(
            endoflife_release("3.13", eol=False, latest="3.13.16"),
            endoflife_release("3.15", eol=False, latest="3.15.0rc1"),
        )

        cached = json.loads(temp_cache_config.cache_file.read_text())
        assert cached["versions"] == ["3.13", "3.15"]
        assert cached["prereleases"] == ["3.15"]
        assert cached["latest"] == {"3.13": "3.13.16", "3.15": "3.15.0rc1"}


@pytest.mark.network
class TestTheLiveEndoflifeApi:
    """The canned v1 response above, checked against the real one.

    Everything else in this file trusts that the stub is shaped like the live
    API. This is the test that would notice if it stopped being: a fetch
    that fails, or whose shape no longer parses, raises here instead of
    falling back to the bundled list the way a run does.
    """

    def test_the_live_response_parses_into_supported_cycles(self, temp_cache_config):
        versions = _fetch_from_api_once()

        assert versions, "endoflife.date returned no supported Python cycle"
        for version in versions:
            PythonVersion.parse(version.cycle)
            if version.latest is not None:
                assert version.latest.startswith(f"{version.cycle}.")
        # A newly branched cycle may have no release yet; every cycle lacking
        # one means `latest` is no longer where it is read from.
        assert any(v.latest for v in versions), "no cycle reports a latest release"
        assert any(not v.prerelease for v in versions), "no stable cycle is supported"


class TestEndoflifeApiContract:
    """Exercise the real parsing path against a canned API response.

    These used to reach the network and pass only because the bundled
    fallback caught the failure, so a wrong assumption about the response
    shape was invisible.
    """

    def test_supported_cycles_parsed_from_response(self, temp_cache_config):
        assert [v.cycle for v in get_supported_versions()] == SUPPORTED_CYCLES

    def test_eol_cycles_are_dropped(self, temp_cache_config):
        assert "3.9" not in [v.cycle for v in get_supported_versions()]

    def test_release_status_read_from_response(self, temp_cache_config):
        versions = get_supported_versions()
        assert [v.cycle for v in versions if v.prerelease] == PRERELEASE_CYCLES
        assert [v.cycle for v in versions if not v.prerelease] == STABLE_CYCLES

    def test_resolution_excludes_unreleased_cycle(self, temp_pyproject, temp_cache_config):
        pyproject = temp_pyproject(">=3.11")
        assert resolve_test_versions(pyproject) == ["3.11", "3.12", "3.13", "3.14"]

    def test_resolution_includes_unreleased_cycle_on_request(
        self, temp_pyproject, temp_cache_config
    ):
        pyproject = temp_pyproject(">=3.11")
        assert resolve_test_versions(pyproject, include_prerelease=True) == [
            "3.11",
            "3.12",
            "3.13",
            "3.14",
            "3.15",
        ]

    def test_no_real_http_request_is_attempted(self, temp_cache_config):
        """The autouse stub fails loudly on any other host."""
        with pytest.raises(AssertionError, match="real HTTP request"):
            versions_module._get_json("https://example.com/whatever")


class TestCacheAgeIsNeverFatalAndNeverNegative:
    """Nothing about the cache may fail a run, or pin it forever.

    Regression: an offset-bearing ISO timestamp is valid JSON of the right
    shape and parses fine, and then `datetime.now() - cached_time` raised
    TypeError out of `testudos run`. A future-dated one made the age
    negative, and a negative age is never greater than the TTL, so the cache
    never expired.
    """

    @staticmethod
    def _cache(config, timestamp, versions=("3.12",)):
        config.cache_dir.mkdir(parents=True, exist_ok=True)
        config.cache_file.write_text(
            json.dumps({"timestamp": timestamp, "versions": list(versions), "prereleases": []})
        )

    def test_an_aware_timestamp_is_a_miss_not_a_crash(self, temp_cache_config):
        self._cache(temp_cache_config, datetime.now(UTC).isoformat())

        with patch(
            "testudos.versions._fetch_from_api", return_value=[SupportedVersion("3.13")]
        ) as mock_fetch:
            versions = get_supported_versions()

        mock_fetch.assert_called_once()
        assert [v.cycle for v in versions] == ["3.13"]

    def test_offline_still_accepts_an_aware_timestamp(self, temp_cache_config):
        """--offline ignores the TTL, so the age is never computed at all."""
        self._cache(temp_cache_config, datetime.now(UTC).isoformat())

        versions = get_supported_versions(offline=True)

        assert [v.cycle for v in versions] == ["3.12"]

    def test_a_future_timestamp_expires(self, temp_cache_config):
        """Clock skew must not pin a stale cache indefinitely."""
        self._cache(temp_cache_config, (datetime.now() + timedelta(days=30)).isoformat())

        with patch(
            "testudos.versions._fetch_from_api", return_value=[SupportedVersion("3.13")]
        ) as mock_fetch:
            versions = get_supported_versions()

        mock_fetch.assert_called_once()
        assert [v.cycle for v in versions] == ["3.13"]

    def test_a_fresh_timestamp_is_still_used(self, temp_cache_config):
        self._cache(temp_cache_config, datetime.now().isoformat())

        with patch("testudos.versions._fetch_from_api") as mock_fetch:
            versions = get_supported_versions()

        mock_fetch.assert_not_called()
        assert [v.cycle for v in versions] == ["3.12"]


class TestCompatibilityCheck:
    """The `testudos versions` Compatible column: requires-python alone."""

    def _project(self, tmp_path, requires_python: str | None) -> object:
        project = '[project]\nname = "p"\nversion = "0"\n'
        if requires_python is not None:
            project += f'requires-python = "{requires_python}"\n'
        (tmp_path / "pyproject.toml").write_text(project)
        return tmp_path / "pyproject.toml"

    def test_admitted_and_excluded_cycles(self, tmp_path):
        check = compatibility_check(self._project(tmp_path, ">=3.11"), [])

        assert check is not None
        assert check("3.11") is True
        assert check("3.10") is False

    def test_a_pre_release_cycle_requires_python_admits_is_compatible(self, tmp_path):
        """Whether it is tested is the Test column's question, not this one."""
        supported = [SupportedVersion("3.15", prerelease=True, latest="3.15.0a3")]

        check = compatibility_check(self._project(tmp_path, ">=3.11"), supported)

        assert check is not None
        assert check("3.15") is True

    def test_an_unreadable_requires_python_has_no_check(self, tmp_path):
        assert compatibility_check(self._project(tmp_path, None), []) is None


class TestOrganisationVersionList:
    """TESTUDOS_PYTHON_VERSIONS stands in for endoflife.date (#213)."""

    def test_named_cycles_are_the_supported_list(self, monkeypatch):
        from testudos.versions import VersionSource, get_supported_versions_with_source

        monkeypatch.setenv("TESTUDOS_PYTHON_VERSIONS", "3.13, 3.11 3.12.4")
        monkeypatch.setattr(
            versions_module, "_get_json", Mock(side_effect=AssertionError("no network"))
        )

        resolution = get_supported_versions_with_source()

        assert [v.cycle for v in resolution.versions] == ["3.11", "3.12", "3.13"]
        assert resolution.source is VersionSource.ENV

    def test_it_wins_offline_too(self, monkeypatch):
        from testudos.versions import VersionSource, get_supported_versions_with_source

        monkeypatch.setenv("TESTUDOS_PYTHON_VERSIONS", "3.12")

        assert get_supported_versions_with_source(offline=True).source is VersionSource.ENV

    def test_blank_says_nothing(self, monkeypatch):
        from testudos.versions import versions_from_env

        monkeypatch.setenv("TESTUDOS_PYTHON_VERSIONS", "  ")

        assert versions_from_env() is None

    def test_a_bad_value_is_an_error(self, monkeypatch):
        from testudos.versions import VersionResolutionError, versions_from_env

        monkeypatch.setenv("TESTUDOS_PYTHON_VERSIONS", "3.12 three")

        with pytest.raises(VersionResolutionError, match="TESTUDOS_PYTHON_VERSIONS"):
            versions_from_env()

    def test_still_intersected_with_requires_python(self, monkeypatch, tmp_path):
        from testudos.runner import TestRunner

        monkeypatch.setenv("TESTUDOS_PYTHON_VERSIONS", "3.11 3.12 3.13")
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.12"\n'
        )

        assert TestRunner(project_path=tmp_path).versions == ["3.12", "3.13"]

    def test_a_pinned_project_still_wins(self, monkeypatch, tmp_path):
        from testudos.runner import TestRunner

        monkeypatch.setenv("TESTUDOS_PYTHON_VERSIONS", "3.11 3.12 3.13")
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.11"\n'
            '[tool.testudos]\npython-versions = ["3.14"]\n'
        )

        assert TestRunner(project_path=tmp_path).versions == ["3.14"]


class TestEndoflifeMirror:
    """TESTUDOS_ENDOFLIFE_URL points the fetch at an internal mirror (#213)."""

    def test_the_mirror_is_asked(self, monkeypatch):
        from testudos.versions import get_supported_versions_with_source

        asked: list[str] = []
        stubbed = versions_module._get_json

        def recording_get(url):
            asked.append(url)
            return stubbed("https://endoflife.date/api/v1/products/python")

        monkeypatch.setenv("TESTUDOS_ENDOFLIFE_URL", "https://mirror.internal/python.json")
        monkeypatch.setattr(versions_module, "_get_json", recording_get)

        get_supported_versions_with_source(use_cache=False)

        assert asked == ["https://mirror.internal/python.json"]


class TestStrictVersions:
    """A matrix guessed from the bundled list can be refused (#214)."""

    @staticmethod
    def _project(tmp_path, extra=""):
        (tmp_path / "pyproject.toml").write_text(
            f'[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.11"\n{extra}'
        )
        return tmp_path

    def test_fallback_is_refused(self, monkeypatch, tmp_path):
        from testudos.runner import TestRunner
        from testudos.versions import VersionResolutionError

        monkeypatch.setattr(versions_module, "_get_json", Mock(side_effect=FetchError("blocked")))
        monkeypatch.setattr("testudos.versions.time.sleep", lambda _s: None)

        runner = TestRunner(project_path=self._project(tmp_path), strict_versions=True)

        with pytest.raises(VersionResolutionError, match="strict-versions"):
            _ = runner.versions

    def test_the_config_turns_it_on(self, monkeypatch, tmp_path):
        from testudos.runner import TestRunner
        from testudos.versions import VersionResolutionError

        monkeypatch.setattr(versions_module, "_get_json", Mock(side_effect=FetchError("blocked")))
        monkeypatch.setattr("testudos.versions.time.sleep", lambda _s: None)

        runner = TestRunner(
            project_path=self._project(tmp_path, "[tool.testudos]\nstrict-versions = true\n")
        )

        with pytest.raises(VersionResolutionError):
            _ = runner.versions

    def test_off_by_default(self, monkeypatch, tmp_path):
        from testudos.runner import TestRunner

        monkeypatch.setattr(versions_module, "_get_json", Mock(side_effect=FetchError("blocked")))
        monkeypatch.setattr("testudos.versions.time.sleep", lambda _s: None)

        assert TestRunner(project_path=self._project(tmp_path)).versions

    def test_live_data_passes(self, tmp_path):
        from testudos.runner import TestRunner

        assert TestRunner(project_path=self._project(tmp_path), strict_versions=True).versions


class _Handler:
    """Routes for the local server the real fetch is exercised against."""

    @staticmethod
    def make():
        from http.server import BaseHTTPRequestHandler

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(301)
                    self.send_header("Location", "/ok")
                    self.end_headers()
                elif self.path == "/ok":
                    body = json.dumps({"result": {"releases": []}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/html":
                    body = b"<html>blocked by proxy</html>"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(503)
                    self.end_headers()

        return Handler


@pytest.fixture
def local_server():
    import threading
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler.make())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


class TestTheStandardLibraryFetch:
    """The real request, against a local server (#217).

    httpx did not follow redirects by default; urllib does, and an error
    status, a refused connection or a non-JSON body must each fall back
    rather than escape the chain.
    """

    def test_redirects_are_followed(self, local_server):
        assert REAL_GET_JSON(f"{local_server}/redirect") == {"result": {"releases": []}}

    def test_an_error_status_is_a_fetch_error(self, local_server):
        with pytest.raises(FetchError, match="503"):
            REAL_GET_JSON(f"{local_server}/missing")

    def test_a_refused_connection_is_a_fetch_error(self, local_server):
        port = int(local_server.rsplit(":", 1)[1])
        # The server is still up, so pick the port after it, which nothing
        # in this test is listening on.
        with pytest.raises(FetchError):
            REAL_GET_JSON(f"http://127.0.0.1:{port + 1}/ok")

    def test_a_body_that_is_not_json_is_a_value_error(self, local_server):
        with pytest.raises(ValueError):
            REAL_GET_JSON(f"{local_server}/html")

    def test_the_chain_falls_back_on_each(self, local_server, monkeypatch, temp_cache_config):
        monkeypatch.setattr(versions_module, "_get_json", REAL_GET_JSON)
        monkeypatch.setattr("testudos.versions.time.sleep", lambda _s: None)
        monkeypatch.setenv("TESTUDOS_ENDOFLIFE_URL", f"{local_server}/missing")

        assert get_supported_versions_with_source(use_cache=False).source is VersionSource.FALLBACK


class TestFreeThreadedAutoDetection:
    """include-variants = ["freethreaded"] adds X.Yt where the build exists (#251)."""

    SUPPORTED = [SupportedVersion("3.12"), SupportedVersion("3.13"), SupportedVersion("3.14")]

    def test_each_cycle_since_3_13_gains_its_build(self, temp_pyproject):
        versions = resolve_test_versions(
            temp_pyproject(">=3.11"), supported=self.SUPPORTED, variants=["freethreaded"]
        )

        assert versions == ["3.12", "3.13", "3.13t", "3.14", "3.14t"]

    def test_without_it_nothing_is_added(self, temp_pyproject):
        versions = resolve_test_versions(temp_pyproject(">=3.11"), supported=self.SUPPORTED)

        assert versions == ["3.12", "3.13", "3.14"]

    def test_a_central_matrix_can_name_them(self, temp_pyproject, monkeypatch):
        from testudos.versions import versions_from_env

        monkeypatch.setenv("TESTUDOS_PYTHON_VERSIONS", "3.13 3.14 3.14t")
        supported = versions_from_env()

        versions = resolve_test_versions(temp_pyproject(">=3.13"), supported=supported)

        assert versions == ["3.13", "3.14", "3.14t"]

    def test_the_config_names_only_known_variants(self, tmp_path):
        from testudos.config import ConfigValidationError, TestudosConfig

        path = tmp_path / "pyproject.toml"
        path.write_text('[tool.testudos]\ninclude-variants = ["freethreaded"]\n')
        assert TestudosConfig.from_pyproject(path).include_variants == ["freethreaded"]

        path.write_text('[tool.testudos]\ninclude-variants = ["debug"]\n')
        with pytest.raises(ConfigValidationError, match="include-variants"):
            TestudosConfig.from_pyproject(path)
