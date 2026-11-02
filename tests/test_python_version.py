"""Tests for PythonVersion type."""

import pytest

from testudos.python_version import (
    InvalidPythonVersionError,
    PythonVersion,
    version_sort_key,
)


class TestPythonVersion:
    """Tests for PythonVersion dataclass."""

    def test_create_valid_version(self):
        """Test creating a valid PythonVersion."""
        version = PythonVersion(3, 11)
        assert version.major == 3
        assert version.minor == 11

    def test_str_representation(self):
        """Test string representation."""
        version = PythonVersion(3, 12)
        assert str(version) == "3.12"

    def test_with_patch(self):
        """Test with_patch method."""
        version = PythonVersion(3, 11)
        assert version.with_patch() == "3.11.0"
        assert version.with_patch(5) == "3.11.5"

    def test_negative_major_raises_error(self):
        """Test that negative major version raises error."""
        with pytest.raises(InvalidPythonVersionError, match="non-negative"):
            PythonVersion(-1, 11)

    def test_negative_minor_raises_error(self):
        """Test that negative minor version raises error."""
        with pytest.raises(InvalidPythonVersionError, match="non-negative"):
            PythonVersion(3, -1)


class TestPythonVersionParse:
    """Tests for PythonVersion.parse method."""

    def test_parse_simple_version(self):
        """Test parsing a simple version string."""
        version = PythonVersion.parse("3.11")
        assert version.major == 3
        assert version.minor == 11

    def test_parse_version_with_patch(self):
        """Test parsing a version with patch component."""
        version = PythonVersion.parse("3.11.5")
        assert version.major == 3
        assert version.minor == 11
        # Patch is ignored

    def test_parse_version_with_whitespace(self):
        """Test parsing version with surrounding whitespace."""
        version = PythonVersion.parse("  3.12  ")
        assert version.major == 3
        assert version.minor == 12

    def test_parse_empty_string_raises_error(self):
        """Test that empty string raises error."""
        with pytest.raises(InvalidPythonVersionError, match="empty"):
            PythonVersion.parse("")

    def test_parse_single_component_raises_error(self):
        """Test that single component raises error."""
        with pytest.raises(InvalidPythonVersionError, match="major.minor"):
            PythonVersion.parse("3")

    def test_parse_non_numeric_raises_error(self):
        """Test that non-numeric components raise error."""
        with pytest.raises(InvalidPythonVersionError, match="integers"):
            PythonVersion.parse("3.eleven")

    def test_parse_invalid_format_raises_error(self):
        """Test that invalid format raises error."""
        with pytest.raises(InvalidPythonVersionError):
            PythonVersion.parse("invalid")


class TestPythonVersionPrerelease:
    """Tests for pre-release version parsing (alpha/beta/rc)."""

    @pytest.mark.parametrize(
        ("version_str", "pre_kind", "pre_num"),
        [
            ("3.14a1", "a", 1),
            ("3.14.0a1", "a", 1),
            ("3.14b2", "b", 2),
            ("3.14.0b2", "b", 2),
            ("3.14rc1", "rc", 1),
            ("3.14.0rc1", "rc", 1),
        ],
    )
    def test_parse_prerelease(self, version_str, pre_kind, pre_num):
        """Test parsing pre-release version strings."""
        version = PythonVersion.parse(version_str)
        assert version.major == 3
        assert version.minor == 14
        assert version.pre_kind == pre_kind
        assert version.pre_num == pre_num
        assert version.is_prerelease is True

    def test_stable_version_is_not_prerelease(self):
        """Test that a stable version is not considered a pre-release."""
        version = PythonVersion.parse("3.11")
        assert version.is_prerelease is False
        assert version.pre_kind is None
        assert version.pre_num is None

    def test_str_prerelease(self):
        """Test string representation of pre-release versions."""
        assert str(PythonVersion.parse("3.14.0rc1")) == "3.14rc1"
        assert str(PythonVersion.parse("3.14a1")) == "3.14a1"

    def test_with_patch_prerelease(self):
        """Test with_patch includes the pre-release suffix."""
        version = PythonVersion.parse("3.14rc1")
        assert version.with_patch() == "3.14.0rc1"

    def test_prerelease_ordering(self):
        """Test that alpha < beta < rc < final for the same major.minor."""
        a1 = PythonVersion.parse("3.14a1")
        b1 = PythonVersion.parse("3.14b1")
        rc1 = PythonVersion.parse("3.14rc1")
        final = PythonVersion.parse("3.14")
        assert a1 < b1 < rc1 < final

    def test_prerelease_num_ordering(self):
        """Test that pre-release numbers order correctly within the same kind."""
        rc1 = PythonVersion.parse("3.14rc1")
        rc2 = PythonVersion.parse("3.14rc2")
        assert rc1 < rc2

    def test_prerelease_equality_and_hash(self):
        """Test equality and hashing for pre-release versions."""
        v1 = PythonVersion.parse("3.14rc1")
        v2 = PythonVersion.parse("3.14.0rc1")
        v3 = PythonVersion.parse("3.14rc2")
        assert v1 == v2
        assert v1 != v3
        assert len({v1, v2, v3}) == 2

    def test_invalid_prerelease_kind_raises_error(self):
        """Test that constructing with an invalid pre-release kind raises an error."""
        with pytest.raises(InvalidPythonVersionError):
            PythonVersion(3, 14, pre_kind="x", pre_num=1)

    def test_mismatched_prerelease_fields_raise_error(self):
        """Test that setting only one of pre_kind/pre_num raises an error."""
        with pytest.raises(InvalidPythonVersionError):
            PythonVersion(3, 14, pre_kind="rc", pre_num=None)


class TestPythonVersionComparison:
    """Tests for PythonVersion comparison operations."""

    def test_equal_versions(self):
        """Test equality comparison."""
        v1 = PythonVersion(3, 11)
        v2 = PythonVersion(3, 11)
        assert v1 == v2

    def test_unequal_versions(self):
        """Test inequality comparison."""
        v1 = PythonVersion(3, 11)
        v2 = PythonVersion(3, 12)
        assert v1 != v2

    def test_less_than_minor(self):
        """Test less than comparison on minor version."""
        v1 = PythonVersion(3, 10)
        v2 = PythonVersion(3, 11)
        assert v1 < v2
        assert not v2 < v1

    def test_less_than_major(self):
        """Test less than comparison on major version."""
        v1 = PythonVersion(2, 7)
        v2 = PythonVersion(3, 0)
        assert v1 < v2

    def test_sorting(self):
        """Test sorting a list of versions."""
        versions = [
            PythonVersion(3, 12),
            PythonVersion(3, 10),
            PythonVersion(3, 11),
            PythonVersion(2, 7),
        ]
        sorted_versions = sorted(versions)
        assert sorted_versions == [
            PythonVersion(2, 7),
            PythonVersion(3, 10),
            PythonVersion(3, 11),
            PythonVersion(3, 12),
        ]

    def test_hash_for_set(self):
        """Test that versions can be used in sets."""
        v1 = PythonVersion(3, 11)
        v2 = PythonVersion(3, 11)
        v3 = PythonVersion(3, 12)

        version_set = {v1, v2, v3}
        assert len(version_set) == 2


class TestRequest:
    """What to run is the request as written, patch included (#250)."""

    @pytest.mark.parametrize(
        "request_str", ["3.12", "3.12.3", "3.14.0rc1", "3.14rc1", "3.15a2", "3.13.0b1"]
    )
    def test_a_request_is_kept_as_written(self, request_str):
        assert PythonVersion.request(f"  {request_str} ") == request_str

    @pytest.mark.parametrize("bad", ["3.12.x", "3.12.3.4", "3", "", "3.12-dev", "3.12.3rc"])
    def test_a_malformed_request_is_rejected(self, bad):
        with pytest.raises(InvalidPythonVersionError):
            PythonVersion.request(bad)


class TestThePatchReachesTheCommand:
    def test_the_command_runs_the_patch_requested(self, tmp_path):
        from testudos.executor import RunPlan

        plan = RunPlan(versions=["3.12.3"], working_dir=tmp_path)

        assert "--python=3.12.3" in plan.command_args[0]


class TestVariants:
    """Free-threaded and PyPy builds are versions too (#251)."""

    @pytest.mark.parametrize(
        ("text", "rendered"),
        [
            ("3.14t", "3.14t"),
            ("3.13+freethreaded", "3.13t"),
            ("pypy3.10", "pypy3.10"),
            ("pypy@3.11", "pypy3.11"),
            ("3.15.0a1t", "3.15a1t"),
        ],
    )
    def test_parse(self, text, rendered):
        assert str(PythonVersion.parse(text)) == rendered

    def test_a_request_is_kept_as_written(self):
        assert PythonVersion.request("3.13+freethreaded") == "3.13+freethreaded"
        assert PythonVersion.request("pypy@3.11") == "pypy@3.11"

    def test_the_language_version_matches_requires_python(self):
        assert PythonVersion.parse("3.14t").with_patch() == "3.14.0"
        assert PythonVersion.parse("pypy3.10").with_patch() == "3.10.0"

    def test_a_variant_is_a_different_version(self):
        assert PythonVersion.parse("3.14t") != PythonVersion.parse("3.14")
        assert len({PythonVersion.parse("3.14"), PythonVersion.parse("3.14t")}) == 2

    def test_sorting(self):
        versions = ["pypy3.10", "3.14t", "3.14", "3.13", "3.14rc1", "3.13t"]
        assert sorted(versions, key=version_sort_key) == [
            "3.13",
            "3.13t",
            "3.14rc1",
            "3.14",
            "3.14t",
            "pypy3.10",
        ]

    def test_pypy_has_no_free_threaded_build(self):
        with pytest.raises(InvalidPythonVersionError, match="Only CPython"):
            PythonVersion.parse("pypy3.10t")

    def test_the_command_asks_uv_for_the_build(self, tmp_path):
        from testudos.executor import RunPlan

        plan = RunPlan(versions=["3.14t", "pypy3.10"], working_dir=tmp_path)

        assert "--python=3.14t" in plan.command_args[0]
        assert "--python=pypy3.10" in plan.command_args[1]
