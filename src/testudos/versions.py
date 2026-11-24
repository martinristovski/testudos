"""Python version resolution for testudos.

This module handles:
1. Fetching currently supported Python versions from endoflife.date API
2. Parsing requires-python from pyproject.toml
3. Computing the intersection to determine which versions to test
"""

import dataclasses
import http.client
import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from testudos.config import load_toml
from testudos.python_version import (
    PATCH_RELEASES,
    InvalidPythonVersionError,
    PythonVersion,
    version_sort_key,
)

# endoflife.date API v1, "Get a product": every release cycle of Python. Not
# v0's /api/python.json, which is deprecated: a fetch that fails falls back to
# the bundled list rather than failing the run, so a decommissioned endpoint
# would quietly turn every run into a test of a guess.
ENDOFLIFE_API = "https://endoflife.date/api/v1/products/python"

# Fallback versions (updated with each release). All stable: a bundled list
# should never push an unreleased Python into somebody's test matrix.
FALLBACK_VERSIONS = ["3.11", "3.12", "3.13", "3.14", "3.15"]

# An organisation's list of supported cycles, standing in for endoflife.date:
# space- or comma-separated, e.g. "3.11 3.12 3.13". Still intersected with each
# project's requires-python; a project's own python-versions, and --python,
# still win over it.
PYTHON_VERSIONS_ENV = "TESTUDOS_PYTHON_VERSIONS"

# Where to fetch the supported-cycle list from instead of endoflife.date: an
# internal mirror serving the same API v1 response, for networks that cannot
# reach the public site.
ENDOFLIFE_URL_ENV = "TESTUDOS_ENDOFLIFE_URL"

# How long to wait on the endoflife.date API before giving up on one attempt.
API_TIMEOUT = 5.0


@dataclass(frozen=True)
class SupportedVersion:
    """A Python cycle that endoflife.date still lists as supported.

    Attributes:
        cycle: The version string, e.g. "3.13"
        prerelease: True when the cycle has no stable release yet (it is
            still in alpha, beta or rc)
        latest: The newest release in the cycle, e.g. "3.13.7" -- the release
            ``uv run --python=3.13`` will actually install. None when the
            source did not say (an old cache, or the bundled fallback).
    """

    cycle: str
    prerelease: bool = False
    latest: str | None = None


class VersionSource(StrEnum):
    """Where a run's supported-version list came from.

    Recorded in the ``--format json`` payload so a CI job can assert its
    matrix was really resolved rather than guessed.
    """

    ENV = "env"
    API = "api"
    CACHE = "cache"
    STALE_CACHE = "stale-cache"
    FALLBACK = "fallback"


@dataclass(frozen=True)
class VersionResolution:
    """The supported cycles, and where they came from.

    Attributes:
        versions: The supported cycles, oldest first
        source: Which step of the fallback chain answered
        warning: What the user should be told about a degraded answer -- the
            bundled list, or a stale cache after the API failed -- or None.
            Returned rather than printed, so resolving versions writes
            nothing to the terminal; the CLI prints it
    """

    versions: list[SupportedVersion]
    source: VersionSource
    warning: str | None = None


@dataclass
class CacheConfig:
    """Configuration for version cache.

    This allows customizing cache location and TTL, making testing easier
    and supporting different environments.
    """

    cache_dir: Path
    cache_file: Path
    ttl: timedelta

    @classmethod
    def default(cls) -> "CacheConfig":
        """Create default cache configuration.

        Uses XDG_CACHE_HOME if available, otherwise ~/.cache.
        """
        base_dir = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        cache_dir = base_dir / "testudos"
        return cls(
            cache_dir=cache_dir,
            cache_file=cache_dir / "endoflife.json",
            ttl=timedelta(hours=24),
        )


# Global default cache configuration
_cache_config = CacheConfig.default()


def get_cache_config() -> CacheConfig:
    """Get the current cache configuration."""
    return _cache_config


def set_cache_config(config: CacheConfig) -> None:
    """Set the cache configuration.

    This is primarily useful for testing.

    Args:
        config: New cache configuration to use
    """
    global _cache_config
    _cache_config = config


@contextmanager
def cache_config_context(config: CacheConfig) -> Generator[CacheConfig, None, None]:
    """Context manager for temporarily setting cache configuration.

    This ensures the original configuration is restored after the context exits,
    making it safe to use in tests without manual cleanup.

    Args:
        config: Cache configuration to use within the context

    Yields:
        The cache configuration being used

    Example:
        with cache_config_context(temp_config):
            versions = get_supported_python_versions()
    """
    old_config = get_cache_config()
    set_cache_config(config)
    try:
        yield config
    finally:
        set_cache_config(old_config)


# How often to ask endoflife.date, and how long to pause between attempts.
# This runs before any test starts, and a stale cache or the bundled list is a
# perfectly good answer, so the budget is deliberately small: two attempts at
# API_TIMEOUT, roughly 10s at worst.
API_ATTEMPTS = 2
RETRY_PAUSE = 0.5


class VersionResolutionError(Exception):
    """Raised when version resolution fails."""

    pass


class VersionDataUnavailableError(VersionResolutionError):
    """No version data could be fetched, and strict mode refused the fallback.

    Its own type because it is the one resolution failure that is not about
    the project: nothing in a pyproject.toml fixes an unreachable API, so CI
    reports it as an error rather than a usage problem.
    """


def _ensure_cache_dir() -> None:
    """Ensure the cache directory exists."""
    _cache_config.cache_dir.mkdir(parents=True, exist_ok=True)


def _cached_versions(data: dict[str, Any]) -> list[SupportedVersion]:
    """Read supported versions out of a cache payload.

    Caches written by versions without pre-release tracking hold only a list
    of strings; those cycles are treated as stable.

    The payload has already been shape-checked by :func:`_valid_cache`, so
    this cannot fail on a malformed file.
    """
    prereleases = set(data.get("prereleases", []))
    latest = data.get("latest", {})
    return [
        SupportedVersion(cycle=v, prerelease=v in prereleases, latest=latest.get(v))
        for v in data["versions"]
    ]


def _valid_cache(data: Any) -> bool:
    """Check that a cache payload has the shape the readers assume.

    The cache file is shared by every testudos process on the machine and is
    not written under a lock, so a wrong shape is reachable in practice, not
    just through hand-editing. Anything unexpected here means "no usable
    cache" and falls through to the rest of the chain; it is never fatal.
    """
    if not isinstance(data, dict):
        return False
    if not isinstance(data.get("timestamp"), str):
        return False
    versions = data.get("versions")
    if not isinstance(versions, list) or not all(isinstance(v, str) for v in versions):
        return False
    # An empty list is not an answer. It is what a degenerate API response
    # produces, and a cache holding one would serve "no Python is supported"
    # for the whole TTL, long after the API recovered.
    if not versions:
        return False
    prereleases = data.get("prereleases", [])
    if not isinstance(prereleases, list) or not all(isinstance(v, str) for v in prereleases):
        return False
    latest = data.get("latest", {})
    return isinstance(latest, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in latest.items()
    )


def _load_cache(ignore_ttl: bool = False) -> dict[str, Any] | None:
    """Load cached version data if it exists and hasn't expired.

    Returns None for anything unusable — a missing file, an unreadable one
    (no permission, or a directory sitting at the cache path), invalid JSON,
    or valid JSON of the wrong shape. Every one of those is a cache miss the
    caller falls through, not a failure of the run.

    Args:
        ignore_ttl: If True, return cached data even if it has expired
            (used by offline mode, where a stale cache is still better
            than no data at all)
    """
    try:
        with open(_cache_config.cache_file) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None

    if not _valid_cache(data):
        return None

    if not ignore_ttl and _expired(data["timestamp"]):
        return None

    return dict(data)


def _expired(timestamp: str) -> bool:
    """Whether a cache written at ``timestamp`` is too old to use.

    A timestamp that cannot be read, or cannot be compared, counts as
    expired: nothing about the cache may fail a run, and an offset-bearing
    ISO timestamp is valid JSON of the right shape that
    ``datetime.now() - cached_time`` raises TypeError on.

    A future timestamp counts as expired too. Clock skew makes the age
    negative, and a negative age is never greater than the TTL, so such a
    cache would otherwise never expire.

    Args:
        timestamp: The ``timestamp`` field, as read from the cache

    Returns:
        True when the cache should not be used
    """
    try:
        cached_time = datetime.fromisoformat(timestamp)
        age = datetime.now() - cached_time
    except (TypeError, ValueError):
        return True
    return not timedelta(0) <= age <= _cache_config.ttl


def _save_cache(versions: list[SupportedVersion]) -> None:
    """Save version data to cache, best-effort.

    A cache write is an optimisation for the next run, never part of this
    one's answer, so every filesystem error is swallowed: a read-only $HOME,
    an unwritable XDG_CACHE_HOME, a full disk or a hardened sandbox must not
    fail a run that already has the versions it asked for.

    The write goes to a temporary file in the same directory and is moved
    into place with ``os.replace()``, which is atomic, so a concurrent reader
    sees either the old file or the new one and never a half-written one.
    Testudos processes share ``~/.cache/testudos/endoflife.json`` and take no
    lock, so interleaved writes are the normal case in a monorepo or a CI
    matrix with a shared cache mount.

    ``versions`` stays a plain list of strings so that a cache written by a
    newer testudos is still readable by an older one.
    """
    # Never persist "no Python is supported". Callers already treat an empty
    # fetch as a failure; this is the second lock on the door, because a
    # cache holding one would outlive the outage that produced it.
    if not versions:
        return

    data = {
        "timestamp": datetime.now().isoformat(),
        "versions": [v.cycle for v in versions],
        "prereleases": [v.cycle for v in versions if v.prerelease],
        "latest": {v.cycle: v.latest for v in versions if v.latest},
    }

    cache_file = _cache_config.cache_file
    tmp_path: str | None = None
    try:
        _ensure_cache_dir()
        fd, tmp_path = tempfile.mkstemp(
            dir=str(cache_file.parent), prefix=f".{cache_file.name}.", suffix=".tmp"
        )
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        # mkstemp() creates the file 0600. The payload is a list of Python
        # versions -- nothing private -- and a cache directory shared between
        # users (a CI cache mount) has to stay readable, so widen it to the
        # 0644 an ordinary open() gives before the file goes into place.
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, cache_file)
        tmp_path = None
    except OSError:
        # Best-effort: the caller already has its answer.
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _parse_date(value: object) -> date | None:
    """A v1 ``format: date`` field ("2026-10-01"), or None if it is not one.

    Parsed as a date, not a datetime: the fields carry no time, and a value
    that did -- an offset-bearing one especially -- would otherwise become an
    aware datetime that raises TypeError against a naive ``now()``.
    """
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _latest_release(release: dict[str, Any]) -> str | None:
    """The newest release in a cycle, e.g. "3.13.7", from v1's ``latest.name``."""
    latest = release.get("latest")
    name = latest.get("name") if isinstance(latest, dict) else None
    return name if isinstance(name, str) and name else None


def _is_eol(release: dict[str, Any]) -> bool:
    """Whether a v1 release cycle has reached end of life.

    ``eolFrom`` is the date, and is what decides: ``isEol`` is computed when
    endoflife.date builds its site, so between a cycle's EOL date and the
    next build it still says false. It is the answer only when there is no
    date to read. A cycle that offers neither is treated as EOL: an unknown
    support status is not a reason to test against it.
    """
    eol_from = _parse_date(release.get("eolFrom"))
    if eol_from is not None:
        return eol_from <= date.today()
    is_eol = release.get("isEol")
    return is_eol if isinstance(is_eol, bool) else True


def _is_prerelease_cycle(release: dict[str, Any]) -> bool:
    """Decide whether an endoflife.date cycle has no stable release yet.

    endoflife.date lists a Python cycle from the moment it is branched, so
    "3.15" appears while 3.15 is still in alpha and is reported as simply
    "3.15" — the cycle name alone cannot tell you. Two fields can:

    - ``latest.name`` is the newest release in the cycle. While the cycle is
      pre-release this is something like "3.15.0a1".
    - ``releaseDate`` is the cycle's *final* release date, which is still in
      the future for a cycle that has not shipped.

    ``latest`` is checked first because it reflects what actually exists;
    ``releaseDate`` is the fallback when it is missing or unparseable.
    """
    latest = _latest_release(release)
    if latest is not None:
        try:
            return PythonVersion.parse(latest).is_prerelease
        except InvalidPythonVersionError:
            pass

    release_date = _parse_date(release.get("releaseDate"))
    if release_date is not None:
        return release_date > date.today()

    return False


def _releases(data: Any) -> list[dict[str, Any]]:
    """The release cycles in a v1 product response, shape-checked.

    The response is ``{"schema_version", ..., "result": {..., "releases":
    [...]}}``. Anything else -- a proxy's or CDN's error body served with a
    200, or v0's bare array -- is a failed fetch, not an empty answer.

    Raises:
        ValueError: If the payload is not a v1 product response
    """
    result = data.get("result") if isinstance(data, dict) else None
    releases = result.get("releases") if isinstance(result, dict) else None
    if not isinstance(releases, list):
        raise ValueError(
            f"Expected an endoflife.date v1 product response, got {type(data).__name__}"
        )
    for release in releases:
        if not isinstance(release, dict) or not isinstance(release.get("name"), str):
            raise ValueError(f"Unrecognised release entry: {release!r}")
    return releases


class FetchError(Exception):
    """The supported-version list could not be fetched."""


def _get_json(url: str) -> Any:
    """GET a URL and parse its body as JSON.

    The standard library rather than an HTTP client package: this is the one
    request testudos makes, and a client brings a dependency tree into every
    environment testudos is installed in (#217). ``urllib`` verifies TLS
    against the operating system's trust store, which a TLS-inspecting
    corporate proxy relies on, honours ``HTTPS_PROXY`` / ``NO_PROXY``, and
    follows redirects.

    Args:
        url: The URL to fetch

    Returns:
        The parsed JSON

    Raises:
        FetchError: If the request fails or the server answers with an error
        ValueError: If the body is not JSON
    """
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=API_TIMEOUT) as response:
            body = response.read()
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        raise FetchError(f"{url}: {e}") from e
    return json.loads(body)


def _fetch_from_api_once() -> list[SupportedVersion]:
    """Fetch currently supported Python versions from endoflife.date API (single attempt).

    Returns:
        List of supported cycles, each flagged as stable or pre-release

    Raises:
        FetchError: If the API request fails
        ValueError: If the response is not a v1 product response
    """
    data = _get_json(os.environ.get(ENDOFLIFE_URL_ENV) or ENDOFLIFE_API)

    supported = [
        SupportedVersion(
            cycle=release["name"],
            prerelease=_is_prerelease_cycle(release),
            latest=_latest_release(release),
        )
        for release in _releases(data)
        if not _is_eol(release)
    ]
    return sorted(supported, key=lambda v: version_sort_key(v.cycle))


def _fetch_from_api() -> list[SupportedVersion]:
    """Fetch currently supported Python versions, trying :data:`API_ATTEMPTS` times.

    Returns:
        List of supported cycles, each flagged as stable or pre-release

    Raises:
        FetchError: If every attempt fails
    """
    for _ in range(API_ATTEMPTS - 1):
        try:
            return _fetch_from_api_once()
        except FetchError:
            time.sleep(RETRY_PAUSE)
    return _fetch_from_api_once()


def versions_from_env() -> list[SupportedVersion] | None:
    """The supported cycles named by ``TESTUDOS_PYTHON_VERSIONS``, if any.

    For an organisation that decides its own matrix rather than following
    endoflife.date: one variable set in a shared CI template changes every
    project's matrix, and the same commit tests the same versions every day.

    Returns:
        The named cycles, oldest first, or None when the variable is unset or
        blank

    Raises:
        VersionResolutionError: If a value is not a Python version
    """
    value = os.environ.get(PYTHON_VERSIONS_ENV, "")
    words = value.replace(",", " ").split()
    if not words:
        return None
    try:
        parsed = sorted({PythonVersion.parse(word) for word in words})
    except InvalidPythonVersionError as e:
        raise VersionResolutionError(f"{PYTHON_VERSIONS_ENV}: {e}") from e
    return [SupportedVersion(cycle=str(v), prerelease=v.is_prerelease) for v in parsed]


def get_supported_versions_with_source(
    use_cache: bool = True, offline: bool = False
) -> VersionResolution:
    """Get the supported Python cycles, and say where they came from.

    Tries the endoflife.date API, then cached data, then the bundled
    fallback. Every degradation comes back as the result's ``warning``, for
    the caller to show, rather than through the ``warnings`` module: the
    warning is the whole safety story for a network failure, and
    ``PYTHONWARNINGS=ignore``, set for unrelated reasons, would silence
    ``warnings.warn``.

    Args:
        use_cache: Whether to use cached data (default: True)
        offline: If True, skip the API call entirely and use cached data
            (even if expired) or bundled fallback versions (default: False)

    Returns:
        The cycles, oldest first, and the step of the chain that answered
    """
    fallback = [SupportedVersion(cycle=v) for v in FALLBACK_VERSIONS]

    # The organisation's own list wins over every step of the chain, offline
    # or not: it is a decision, not a guess, and needs no network.
    from_env = versions_from_env()
    if from_env is not None:
        return VersionResolution(from_env, VersionSource.ENV)

    if offline:
        # An expired cache is what --offline asks for, so it is not a
        # degradation and does not warn; the source still says it was stale,
        # because a machine consumer cannot see the TTL.
        fresh = _load_cache()
        if fresh:
            return VersionResolution(_cached_versions(fresh), VersionSource.CACHE)
        stale = _load_cache(ignore_ttl=True)
        if stale:
            return VersionResolution(_cached_versions(stale), VersionSource.STALE_CACHE)
        return VersionResolution(
            fallback,
            VersionSource.FALLBACK,
            "Offline mode: no cached version data available, using bundled fallback versions",
        )

    if use_cache:
        cached = _load_cache()
        if cached:
            return VersionResolution(_cached_versions(cached), VersionSource.CACHE)

    # Try to fetch from API. A response that yields no cycles at all -- an
    # empty release list, a CDN edge serving one, a schema change that makes
    # every entry unparseable -- raises nothing, but it is a failure and takes
    # the same path as one: no warning-free answer, and nothing cached.
    #
    # TypeError belongs here too: nothing about the response may fail a run,
    # and comparing an aware datetime with a naive one is the classic way a
    # well-formed date does exactly that (_expired() guards the cache
    # against it; _parse_date() keeps this path to plain dates).
    versions: list[SupportedVersion] = []
    try:
        versions = _fetch_from_api()
    except (FetchError, OSError, KeyError, TypeError, ValueError):
        pass

    if versions:
        _save_cache(versions)
        return VersionResolution(versions, VersionSource.API)

    # The API failed: an expired cache beats a guess.
    if use_cache:
        cached = _load_cache(ignore_ttl=True)
        if cached:
            return VersionResolution(
                _cached_versions(cached),
                VersionSource.STALE_CACHE,
                "No usable version data from endoflife.date, using cached version data",
            )

    return VersionResolution(
        fallback,
        VersionSource.FALLBACK,
        "No usable version data from endoflife.date, using bundled fallback versions; "
        f"the matrix is a guess ({', '.join(FALLBACK_VERSIONS)}), not this project's",
    )


class VersionResolutions:
    """The supported-version list, resolved at most once per ``offline`` setting.

    The list depends only on ``offline``, never on a package, so every
    runner in a workspace shares one of these. It is fetched when first
    asked for, so a run that needs no list fetches none. A degraded answer
    is shared too: the bundled list is never written to the cache, so
    without this an unreachable API would cost its retry budget once per
    package that asks.
    """

    def __init__(self) -> None:
        self._resolved: dict[bool, VersionResolution] = {}

    def get(self, offline: bool) -> VersionResolution:
        """:func:`get_supported_versions_with_source` for ``offline``, fetched once.

        Raises:
            VersionResolutionError: As that function does, each time it is
                asked: a malformed ``TESTUDOS_PYTHON_VERSIONS``, which
                involves no network
        """
        if offline not in self._resolved:
            self._resolved[offline] = get_supported_versions_with_source(offline=offline)
        return self._resolved[offline]


def get_supported_versions(use_cache: bool = True, offline: bool = False) -> list[SupportedVersion]:
    """Get currently supported Python cycles, flagged stable or pre-release.

    Tries the endoflife.date API, then cached data, then the bundled
    fallback list. Which of them answered, and the warning a degraded
    answer deserves, are :func:`get_supported_versions_with_source`'s.

    Args:
        use_cache: Whether to use cached data (default: True)
        offline: If True, skip the API call entirely and use cached data
            (even if expired) or bundled fallback versions (default: False)

    Returns:
        List of SupportedVersion, oldest first
    """
    return get_supported_versions_with_source(use_cache=use_cache, offline=offline).versions


def get_supported_python_versions(use_cache: bool = True, offline: bool = False) -> list[str]:
    """Get currently supported Python versions as plain strings.

    Args:
        use_cache: Whether to use cached data (default: True)
        offline: If True, skip the API call entirely and use cached data
            (even if expired) or bundled fallback versions (default: False)

    Returns:
        List of Python version strings (e.g., ["3.11", "3.12", "3.13"])
    """
    return [v.cycle for v in get_supported_versions(use_cache=use_cache, offline=offline)]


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

    data = load_toml(pyproject_path)

    # `project = "x"` is valid TOML, and deserves better than an AttributeError.
    project = data.get("project", {})
    if not isinstance(project, dict):
        raise VersionResolutionError(
            f"{pyproject_path}: [project] must be a table, got {type(project).__name__}"
        )
    requires_python = project.get("requires-python")

    if not requires_python:
        raise VersionResolutionError(
            "requires-python not specified in pyproject.toml. Please add it to [project] section."
        )

    if not isinstance(requires_python, str):
        # `requires-python = 3.11` is a TOML float, and SpecifierSet raises
        # TypeError on it -- a traceback about an object not being iterable,
        # which says nothing about the quotes that are missing.
        raise VersionResolutionError(
            f"requires-python must be a string, got {type(requires_python).__name__} "
            f'({requires_python!r}). Quote it: requires-python = ">={requires_python}"'
        )

    try:
        return SpecifierSet(requires_python)
    except InvalidSpecifier as e:
        raise VersionResolutionError(_bad_specifier_message(requires_python)) from e


def _bad_specifier_message(requires_python: str) -> str:
    """Explain a ``requires-python`` that PEP 440 will not parse.

    The two ways to get this wrong both have a specific fix, and the
    packaging library's own "Invalid specifier" says neither of them.
    """
    value = requires_python.strip()
    base = f"Invalid requires-python in pyproject.toml: {requires_python!r}."

    if value.startswith(("^", "~")) and not value.startswith("~="):
        return (
            f"{base} PEP 621's requires-python takes PEP 440 specifiers, not "
            f"Poetry's caret/tilde syntax. Write {value[0]}{value[1:]} as "
            f'">={value[1:]}" with an upper bound if you need one.'
        )

    if value[:1].isdigit():
        return f'{base} A bare version needs an operator, e.g. ">={value}".'

    return f'{base} It must be a PEP 440 specifier, e.g. ">=3.11".'


def _resolvable_releases(version: SupportedVersion) -> list[str]:
    """The releases ``uv run --python`` could install for a cycle, as strings.

    With endoflife.date's ``latest`` that is one release, the cycle's newest:
    uv installs it, so it, not the cycle's ``.0``, is what ``requires-python``
    is matched against. The two disagree for every patch-level bound, in both
    directions: ``>=3.12.4`` admits 3.12 because uv installs 3.12.11, and
    ``<3.12.5`` excludes it.

    A cycle whose ``latest`` is unknown -- one named in
    ``TESTUDOS_PYTHON_VERSIONS``, the bundled fallback list, a cache written
    before it was recorded -- or unparseable could be at any release, so it
    is every release the cycle might have: ``plan.python_request()`` asks uv
    for one the specifier allows (``--python=>=3.12.4,==3.12.*``).

    Args:
        version: The supported cycle to place

    Returns:
        The version strings to match the specifier against; none when the
        cycle itself is not a version at all
    """
    try:
        parsed = PythonVersion.parse(version.cycle)
    except InvalidPythonVersionError:
        return []

    if version.latest:
        try:
            Version(version.latest)
        except InvalidVersion:
            pass
        else:
            return [version.latest]

    return [parsed.with_patch(patch) for patch in range(PATCH_RELEASES)]


def admits(specifier: SpecifierSet, version: SupportedVersion, *, prereleases: bool) -> bool:
    """Whether ``requires-python`` admits a cycle, as uv would install it.

    The one place a cycle is matched against the specifier, so that
    ``testudos versions`` and a run agree on what ``requires-python``
    admits. Whether a run then tests an admitted cycle is a separate
    question: a pre-release cycle also needs ``include_prerelease``.

    Args:
        specifier: The project's ``requires-python``
        version: The cycle to check
        prereleases: Whether a pre-release candidate may match

    Returns:
        True when the specifier admits a release uv could install for the cycle
    """
    return any(
        specifier.contains(candidate, prereleases=prereleases)
        for candidate in _resolvable_releases(version)
    )


def compatibility_check(
    pyproject_path: Path | str, supported: list[SupportedVersion]
) -> Callable[[str], bool] | None:
    """A per-cycle "does ``requires-python`` admit it?", for a report.

    Its own question, not "is it in the test list": with ``python-versions``
    pinned, the two differ. Pre-release cycles are matched as such, so the
    answer is about ``requires-python`` alone -- ``testudos versions`` says
    which cycles have not shipped, and which will be tested, in columns of
    their own.

    Args:
        pyproject_path: Path to pyproject.toml
        supported: The known cycles, so each is matched at its latest release

    Returns:
        The check, or None when ``requires-python`` cannot be read
    """
    try:
        specifier = parse_requires_python(pyproject_path)
    except VersionResolutionError:
        return None
    known = {v.cycle: v for v in supported}

    def admitted(cycle: str) -> bool:
        return admits(specifier, known.get(cycle, SupportedVersion(cycle)), prereleases=True)

    return admitted


# The setting that decides what an untested requires-python floor does, when
# the project's own `untested-floor` does not.
UNTESTED_FLOOR_ENV = "TESTUDOS_UNTESTED_FLOOR"


def untested_admitted(specifier: SpecifierSet, supported: list[SupportedVersion]) -> list[str]:
    """The 3.x cycles ``requires-python`` admits that are older than every supported one.

    Auto-detection never tests them -- they are past end of life -- yet the
    package tells installers it works there. Any release of a cycle counts
    (``3.10.99``), so a patch-level floor such as ``>=3.10.4`` still admits
    3.10.

    Args:
        specifier: The project's requires-python
        supported: The cycles auto-detection chose from

    Returns:
        The admitted, untested cycles, oldest first
    """
    if not str(specifier).strip():
        return []
    minors = [
        parsed.minor
        for v in supported
        if (parsed := _parse_or_none(v.cycle)) is not None
        and parsed.major == 3
        and parsed.implementation == "cpython"
    ]
    if not minors:
        return []
    cycles = [SupportedVersion(f"3.{m}", latest=f"3.{m}.99") for m in range(min(minors))]
    return [c.cycle for c in cycles if admits(specifier, c, prereleases=False)]


def _parse_or_none(cycle: str) -> PythonVersion | None:
    try:
        return PythonVersion.parse(cycle)
    except InvalidPythonVersionError:
        return None


def describe_cycles(cycles: list[str]) -> str:
    """``3.9, 3.10``, or ``3.0 to 3.10`` for a long run of them."""
    return f"{cycles[0]} to {cycles[-1]}" if len(cycles) > 3 else ", ".join(cycles)


# The first cycle with a free-threaded build.
FREETHREADED_SINCE = (3, 13)


def _with_freethreaded(cycles: list[str]) -> list[str]:
    """The cycles, each followed by its free-threaded build where it has one."""
    out: list[str] = []
    for cycle in cycles:
        out.append(cycle)
        parsed = PythonVersion.parse(cycle)
        if parsed.implementation == "cpython" and (parsed.major, parsed.minor) >= (
            FREETHREADED_SINCE
        ):
            out.append(str(dataclasses.replace(parsed, freethreaded=True)))
    return list(dict.fromkeys(out))


def resolve_test_versions(
    pyproject_path: Path | str = "pyproject.toml",
    explicit_versions: list[str] | None = None,
    include_prerelease: bool = False,
    offline: bool = False,
    supported: list[SupportedVersion] | None = None,
    variants: list[str] | None = None,
    workspace_requires_python: str | None = None,
) -> list[str]:
    """Determine which Python versions to test against.

    This computes the intersection of:
    1. Currently supported Python versions (from endoflife.date)
    2. Package-compatible versions (from requires-python in pyproject.toml)

    Args:
        pyproject_path: Path to pyproject.toml file (default: "pyproject.toml")
        explicit_versions: If provided, use these versions instead of auto-detection.
            Pre-release versions (e.g. "3.14rc1") are always allowed when specified
            explicitly, regardless of `include_prerelease`.
        include_prerelease: Whether to include Python cycles that have no
            stable release yet (still in alpha/beta/rc) when auto-detecting
            (default: False)
        variants: Builds to add to each auto-detected cycle that has one
            (``include-variants``): ``freethreaded`` adds ``3.13t`` beside 3.13
        offline: Whether to skip the endoflife.date API call and use cached/bundled
            versions only (default: False)
        supported: Pre-fetched supported versions to use instead of calling
            ``get_supported_versions()``. ``get_supported_versions()`` is the
            same for every package in a workspace (it depends only on
            ``offline``, not on any package's ``requires-python``), so a
            caller resolving several packages can fetch it once and pass it
            to each call, turning the rest of this function into a pure,
            in-memory specifier match.
        workspace_requires_python: What uv holds the project's interpreter to
            beyond its own ``requires-python`` -- every member's of its uv
            workspace, joined (``plan.project_requires_python()``). A cycle
            the project admits and this does not is one uv refuses, so it is
            not tested.

    Returns:
        List of Python version strings to test (e.g., ["3.11", "3.12", "3.13"])

    Raises:
        VersionResolutionError: If version resolution fails or explicit versions are invalid
    """
    if explicit_versions:
        try:
            requests = {PythonVersion.request(v) for v in explicit_versions}
        except InvalidPythonVersionError as e:
            raise VersionResolutionError(f"Invalid Python version: {e}") from e
        # As written, so `--python 3.12.3` runs 3.12.3; each request once,
        # since results are keyed by version.
        return sorted(requests, key=lambda v: (version_sort_key(v), v))

    if supported is None:
        supported = get_supported_versions(offline=offline)

    specifier = parse_requires_python(pyproject_path)
    own = specifier
    if workspace_requires_python:
        specifier &= SpecifierSet(workspace_requires_python)

    # Filter by requires-python compatibility, and by release status unless
    # pre-releases were asked for. endoflife.date lists a cycle from the
    # moment it is branched, so without this filter an unreleased Python
    # silently joins the test matrix.
    compatible = []
    for version in supported:
        if version.prerelease and not include_prerelease:
            continue
        if admits(specifier, version, prereleases=include_prerelease):
            compatible.append(version.cycle)

    if compatible and variants and "freethreaded" in variants:
        compatible = _with_freethreaded(compatible)

    if not compatible:
        excluded = [v.cycle for v in supported if v.prerelease]
        hint = (
            f" Excluded pre-release versions: {', '.join(excluded)}. "
            "Use --include-prerelease to test against them."
            if excluded and not include_prerelease
            else ""
        )
        which = (
            f"requires-python = '{own}'"
            if specifier == own
            else f"requires-python = '{own}' and its uv workspace's ('{workspace_requires_python}')"
        )
        raise VersionResolutionError(
            f"No Python versions found that are both supported and compatible with "
            f"{which}. "
            f"Supported versions: {', '.join(v.cycle for v in supported)}.{hint}"
        )

    return compatible
