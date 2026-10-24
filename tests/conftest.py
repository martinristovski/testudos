"""Shared test fixtures.

Three things are isolated for every test in the suite:

* the endoflife.date API, which the version resolver would otherwise really
  call. Those calls used to reach the network in CI, retry three times, and
  pass only because the bundled fallback caught them — so a wrong assumption
  about the API's shape could never be detected by a test.
* the on-disk version cache, which otherwise lands in the developer's real
  ``~/.cache/testudos`` and leaks state between runs.
* which coverage testudos found, which is cached for the life of the
  process.
"""

from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from testudos.coverage import _find_coverage
from testudos.versions import CacheConfig, cache_config_context


def endoflife_release(
    name: str,
    *,
    eol: str | bool,
    latest: str | None = None,
    release_date: str = "2020-01-01",
) -> dict[str, Any]:
    """One release cycle, shaped as endoflife.date API v1 serves it.

    Mirrors ``release_to_json`` in endoflife.date's ``generate-api-v1.rb``
    for the Python product: ``eol`` is a date (``eolFrom``, with ``isEol``
    computed from it the way their site build does) or a bare boolean
    (``isEol`` with no date), and ``latest`` is an object, not a string.
    """
    if isinstance(eol, bool):
        is_eol, eol_from = eol, None
    else:
        is_eol, eol_from = date.today() > date.fromisoformat(eol), eol
    return {
        "name": name,
        "codename": None,
        "label": name,
        "releaseDate": release_date,
        "isLts": False,
        "ltsFrom": None,
        "isEoas": False,
        "eoasFrom": None,
        "isEol": is_eol,
        "eolFrom": eol_from,
        "isMaintained": not is_eol,
        "latest": None if latest is None else {"name": latest, "date": None, "link": None},
        "custom": {"pep": None},
    }


def endoflife_response(releases: list[dict[str, Any]]) -> dict[str, Any]:
    """A v1 "Get a product" response wrapping the given release cycles."""
    return {
        "schema_version": "1.2.1",
        "generated_at": "2026-10-17T00:00:00+00:00",
        "last_modified": "2026-10-17T00:00:00+00:00",
        "result": {"name": "python", "label": "Python", "releases": releases},
    }


# A canned endoflife.date API v1 /products/python response.
#
# The eol dates are deliberately far from the present so the fixture does not
# expire: anything meant to be supported is EOL in 2090, anything meant to be
# dropped is already EOL. 3.15 stands in for a cycle that has been branched
# but has no stable release yet, which is the case the pre-release filter
# exists for.
ENDOFLIFE_PYTHON_RESPONSE: dict[str, Any] = endoflife_response(
    [
        endoflife_release("3.15", eol="2090-10-31", latest="3.15.0a3", release_date="2089-10-01"),
        endoflife_release("3.14", eol="2090-10-31", latest="3.14.0", release_date="2025-10-07"),
        endoflife_release("3.13", eol="2090-10-31", latest="3.13.7", release_date="2024-10-07"),
        endoflife_release("3.12", eol="2090-10-31", latest="3.12.11", release_date="2023-10-02"),
        endoflife_release("3.11", eol="2090-10-31", latest="3.11.13", release_date="2022-10-24"),
        endoflife_release("3.10", eol="2090-10-31", latest="3.10.18", release_date="2021-10-04"),
        endoflife_release("3.9", eol="2020-10-31", latest="3.9.23", release_date="2019-10-05"),
    ]
)

# Cycles the response above should resolve to, for tests that assert on them.
SUPPORTED_CYCLES = ["3.10", "3.11", "3.12", "3.13", "3.14", "3.15"]
STABLE_CYCLES = ["3.10", "3.11", "3.12", "3.13", "3.14"]
PRERELEASE_CYCLES = ["3.15"]


class _StubResponse:
    """Minimal stand-in for httpx.Response."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload

    def raise_for_status(self) -> None:
        return None


@pytest.fixture(autouse=True)
def stub_endoflife_api(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve a canned endoflife.date response instead of reaching the network.

    A test that wants a different response — or a failure — patches
    ``httpx.get`` itself; that patch is applied later and wins. A test in the
    opt-in ``network`` suite gets the real API: checking the canned shape
    against the live one is the point of it.
    """
    if request.node.get_closest_marker("network"):
        return

    def fake_get(url: str, **kwargs: Any) -> _StubResponse:
        if "endoflife.date" in url:
            return _StubResponse(ENDOFLIFE_PYTHON_RESPONSE)
        raise AssertionError(
            f"Test attempted a real HTTP request to {url}. "
            "Patch httpx.get in the test if this is intentional."
        )

    monkeypatch.setattr(httpx, "get", fake_get)


@pytest.fixture(autouse=True)
def isolated_version_cache(tmp_path_factory: pytest.TempPathFactory) -> Iterator[CacheConfig]:
    """Point the version cache at a throwaway directory for each test."""
    cache_dir: Path = tmp_path_factory.mktemp("testudos-cache")
    config = CacheConfig(
        cache_dir=cache_dir,
        cache_file=cache_dir / "endoflife.json",
        ttl=timedelta(hours=24),
    )
    with cache_config_context(config):
        yield config


@pytest.fixture(autouse=True)
def fresh_coverage_probe() -> Iterator[None]:
    """Forget which coverage was found, before and after each test.

    It is cached for the life of the process, so a test that patched the probe
    would otherwise decide what every later test sees.
    """
    _find_coverage.cache_clear()
    yield
    _find_coverage.cache_clear()
