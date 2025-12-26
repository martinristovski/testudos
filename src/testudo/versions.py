"""Python version resolution for testudo.

This module handles:
1. Fetching currently supported Python versions from endoflife.date API
2. Parsing requires-python from pyproject.toml
3. Computing the intersection to determine which versions to test
"""

import os
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from packaging.specifiers import SpecifierSet

# API endpoint for Python version data
ENDOFLIFE_API = "https://endoflife.date/api/python.json"

# Cache configuration
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "testudo"
CACHE_FILE = CACHE_DIR / "endoflife.json"
CACHE_TTL = timedelta(hours=24)

# Fallback versions (updated with each release)
FALLBACK_VERSIONS = ["3.11", "3.12", "3.13", "3.14"]


class VersionResolutionError(Exception):
    """Raised when version resolution fails."""

    pass


def _ensure_cache_dir() -> None:
    """Ensure the cache directory exists."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _load_cache() -> dict[str, Any] | None:
    """Load cached version data if it exists and hasn't expired."""
    if not CACHE_FILE.exists():
        return None

    try:
        with open(CACHE_FILE) as f:
            import json

            data = json.load(f)

        # Check if cache has expired
        cached_time = datetime.fromisoformat(data["timestamp"])
        if datetime.now() - cached_time > CACHE_TTL:
            return None

        return data
    except (KeyError, ValueError, json.JSONDecodeError):
        return None


def _save_cache(versions: list[str]) -> None:
    """Save version data to cache."""
    _ensure_cache_dir()

    import json

    data = {"timestamp": datetime.now().isoformat(), "versions": versions}

    with open(CACHE_FILE, "w") as f:
        json.dump(data, f)


def _fetch_from_api() -> list[str]:
    """Fetch currently supported Python versions from endoflife.date API.

    Returns:
        List of Python version strings (e.g., ["3.11", "3.12", "3.13"])

    Raises:
        httpx.HTTPError: If the API request fails
    """
    response = httpx.get(ENDOFLIFE_API, timeout=10.0)
    response.raise_for_status()
    data = response.json()

    supported = []
    for release in data:
        # Include versions that are not EOL (either in bugfix or security support)
        # eol can be a date string or boolean False
        eol = release.get("eol")

        if eol is False:
            # Not EOL yet
            supported.append(release["cycle"])
        elif isinstance(eol, str):
            # Check if EOL date is in the future
            try:
                eol_date = datetime.fromisoformat(eol)
                if eol_date > datetime.now():
                    supported.append(release["cycle"])
            except ValueError:
                # If we can't parse the date, skip this version
                continue

    # Sort versions by semantic version
    return sorted(supported, key=lambda v: tuple(map(int, v.split("."))))


def get_supported_python_versions(use_cache: bool = True) -> list[str]:
    """Get currently supported Python versions.

    This function tries to fetch versions from the endoflife.date API.
    If that fails, it falls back to cached data or bundled fallback versions.

    Args:
        use_cache: Whether to use cached data (default: True)

    Returns:
        List of Python version strings (e.g., ["3.11", "3.12", "3.13"])
    """
    # Try cache first if enabled
    if use_cache:
        cached = _load_cache()
        if cached:
            return cached["versions"]

    # Try to fetch from API
    try:
        versions = _fetch_from_api()
        _save_cache(versions)
        return versions
    except (httpx.HTTPError, httpx.TimeoutException, KeyError, Exception):
        # If API fails, try cache (even if expired)
        if use_cache:
            cached = _load_cache()
            if cached:
                import warnings

                warnings.warn(
                    "Could not reach endoflife.date API, using cached version data",
                    UserWarning,
                    stacklevel=2,
                )
                return cached["versions"]

        # Fall back to bundled versions
        import warnings

        warnings.warn(
            "Could not reach endoflife.date API, using bundled fallback versions",
            UserWarning,
            stacklevel=2,
        )
        return FALLBACK_VERSIONS


def parse_requires_python(pyproject_path: Path | str) -> SpecifierSet:
    """Parse requires-python from pyproject.toml.

    Args:
        pyproject_path: Path to pyproject.toml file

    Returns:
        SpecifierSet representing the Python version requirement

    Raises:
        VersionResolutionError: If pyproject.toml is missing or requires-python is not specified
    """
    pyproject_path = Path(pyproject_path)

    if not pyproject_path.exists():
        raise VersionResolutionError(f"pyproject.toml not found at {pyproject_path}")

    with open(pyproject_path, "rb") as f:
        data = tomllib.load(f)

    requires_python = data.get("project", {}).get("requires-python")

    if not requires_python:
        raise VersionResolutionError(
            "requires-python not specified in pyproject.toml. "
            "Please add it to [project] section."
        )

    return SpecifierSet(requires_python)


def resolve_test_versions(
    pyproject_path: Path | str = "pyproject.toml",
    explicit_versions: list[str] | None = None,
    include_prerelease: bool = False,
) -> list[str]:
    """Determine which Python versions to test against.

    This computes the intersection of:
    1. Currently supported Python versions (from endoflife.date)
    2. Package-compatible versions (from requires-python in pyproject.toml)

    Args:
        pyproject_path: Path to pyproject.toml file (default: "pyproject.toml")
        explicit_versions: If provided, use these versions instead of auto-detection
        include_prerelease: Include pre-release Python versions (default: False)

    Returns:
        List of Python version strings to test (e.g., ["3.11", "3.12", "3.13"])

    Raises:
        VersionResolutionError: If version resolution fails
    """
    # If explicit versions provided, use those
    if explicit_versions:
        return explicit_versions

    # Get supported versions
    supported = get_supported_python_versions()

    # Parse requires-python specifier
    specifier = parse_requires_python(pyproject_path)

    # Filter supported versions by requires-python compatibility
    # We need to convert version strings like "3.11" to "3.11.0" for specifier matching
    compatible = []
    for version in supported:
        # Try matching with .0 appended (e.g., "3.11.0")
        version_with_patch = f"{version}.0"
        if version_with_patch in specifier:
            compatible.append(version)

    if not compatible:
        raise VersionResolutionError(
            f"No Python versions found that are both supported and compatible with "
            f"requires-python = '{specifier}'. "
            f"Supported versions: {', '.join(supported)}"
        )

    return compatible
