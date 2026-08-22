"""Shared test fixtures.

Two things are isolated for every test in the suite:

* the endoflife.date API, which the version resolver would otherwise really
  call. Those calls used to reach the network in CI, retry three times, and
  pass only because the bundled fallback caught them — so a wrong assumption
  about the API's shape could never be detected by a test.
* the on-disk version cache, which otherwise lands in the developer's real
  ``~/.cache/testudos`` and leaks state between runs.
"""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from testudos.versions import CacheConfig, cache_config_context

# A canned endoflife.date /api/python.json response.
#
# The eol dates are deliberately far from the present so the fixture does not
# expire: anything meant to be supported is EOL in 2090, anything meant to be
# dropped is already EOL. 3.15 stands in for a cycle that has been branched
# but has no stable release yet, which is the case the pre-release filter
# exists for.
ENDOFLIFE_PYTHON_RESPONSE: list[dict[str, Any]] = [
    {
        "cycle": "3.15",
        "eol": "2090-10-31",
        "latest": "3.15.0a3",
        "releaseDate": "2089-10-01",
        "support": "2090-04-01",
    },
    {
        "cycle": "3.14",
        "eol": "2090-10-31",
        "latest": "3.14.0",
        "releaseDate": "2025-10-07",
        "support": "2027-04-01",
    },
    {
        "cycle": "3.13",
        "eol": "2090-10-31",
        "latest": "3.13.7",
        "releaseDate": "2024-10-07",
        "support": "2026-04-01",
    },
    {
        "cycle": "3.12",
        "eol": "2090-10-31",
        "latest": "3.12.11",
        "releaseDate": "2023-10-02",
        "support": "2025-04-02",
    },
    {
        "cycle": "3.11",
        "eol": "2090-10-31",
        "latest": "3.11.13",
        "releaseDate": "2022-10-24",
        "support": "2024-04-01",
    },
    {
        "cycle": "3.10",
        "eol": "2090-10-31",
        "latest": "3.10.18",
        "releaseDate": "2021-10-04",
        "support": "2023-04-05",
    },
    {
        "cycle": "3.9",
        "eol": "2020-10-31",
        "latest": "3.9.23",
        "releaseDate": "2019-10-05",
        "support": "2019-04-05",
    },
]

# Cycles the response above should resolve to, for tests that assert on them.
SUPPORTED_CYCLES = ["3.10", "3.11", "3.12", "3.13", "3.14", "3.15"]
STABLE_CYCLES = ["3.10", "3.11", "3.12", "3.13", "3.14"]
PRERELEASE_CYCLES = ["3.15"]


class _StubResponse:
    """Minimal stand-in for httpx.Response."""

    def __init__(self, payload: list[dict[str, Any]]) -> None:
        self._payload = payload

    def json(self) -> list[dict[str, Any]]:
        return self._payload

    def raise_for_status(self) -> None:
        return None


@pytest.fixture(autouse=True)
def stub_endoflife_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve a canned endoflife.date response instead of reaching the network.

    A test that wants a different response — or a failure — patches
    ``httpx.get`` itself; that patch is applied later and wins.
    """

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
