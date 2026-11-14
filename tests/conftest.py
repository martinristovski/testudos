"""Shared test fixtures.

Three things are isolated for every test in the suite:

* the endoflife.date API, which the version resolver would otherwise really
  call. Those calls used to reach the network in CI, retry three times, and
  pass only because the bundled fallback caught them — so a wrong assumption
  about the API's shape could never be detected by a test.
* the on-disk version cache, which otherwise lands in the developer's real
  ``~/.cache/testudos`` and leaks state between runs.
* the coverage testudos runs on the host, which goes through ``uv`` and so
  would resolve coverage from a package index. The default suite runs the
  dev environment's own copy instead; the ``network`` suite keeps the real
  ``uv`` path.
"""

import ast
import functools
import signal
import sys
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from testudos import config as testudos_config
from testudos import coverage, executor, github, plan, tools, versions
from testudos.coverage import CoverageResult
from testudos.coverage_cli import CoverageJob, CoverageSettings, report_coverage
from testudos.versions import CacheConfig, cache_config_context

# The real fetch, before the autouse stub below replaces it, for the tests
# that exercise it against a local server.
REAL_GET_JSON = versions._get_json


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


@pytest.fixture(autouse=True)
def stub_endoflife_api(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve a canned endoflife.date response instead of reaching the network.

    A test that wants a different response — or a failure — patches
    ``testudos.versions._get_json`` itself; that patch is applied later and
    wins. A test in the
    opt-in ``network`` suite gets the real API: checking the canned shape
    against the live one is the point of it.
    """
    if request.node.get_closest_marker("network"):
        return

    def fake_get_json(url: str) -> dict[str, Any]:
        if "endoflife.date" in url:
            return ENDOFLIFE_PYTHON_RESPONSE
        raise AssertionError(
            f"Test attempted a real HTTP request to {url}. "
            "Patch testudos.versions._get_json in the test if this is intentional."
        )

    monkeypatch.setattr(versions, "_get_json", fake_get_json)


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
def no_github_actions(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run every test as if it were not on GitHub Actions.

    On a runner, GITHUB_ACTIONS turns testudos' workflow commands on and
    GITHUB_STEP_SUMMARY points at the job's real summary, which a test would
    then append to. The switch itself is process-wide, so it is reset too.
    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    github.configure("none")
    yield
    github.configure("none")


@pytest.fixture(autouse=True)
def no_inherited_xdist_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every test without a pytest-xdist pool size from outside.

    testudos sets PYTEST_XDIST_AUTO_NUM_WORKERS for the suites it runs, so when
    it runs this suite (the dogfood job) the variable is already set, and
    _child_environment() rightly keeps a value it finds. pytest-xdist has read
    it by the time a test runs, so clearing it here changes nothing else.
    """
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)


@pytest.fixture(autouse=True)
def no_coverage_rcfile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read each test project's own coverage config.

    coverage reads the file $COVERAGE_RCFILE names ahead of a project's, and so
    does testudos when it works out what a project measures.
    """
    monkeypatch.delenv("COVERAGE_RCFILE", raising=False)


@pytest.fixture(autouse=True)
def local_coverage(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the dev environment's coverage rather than one uv would fetch.

    The ``network`` suite steps aside, so the real ``uv run`` path is
    exercised there. Reports run on this interpreter too, whichever one a
    run asks for.
    """
    if request.node.get_closest_marker("network"):
        return
    monkeypatch.setattr(
        coverage, "coverage_command", lambda python=None: [sys.executable, "-m", "coverage"]
    )
    monkeypatch.setattr(coverage, "coverage_python", lambda: [sys.executable, "-I"])


def _clear_file_caches() -> None:
    plan._LOCK_NAMES.clear()
    testudos_config._TOML.clear()


@pytest.fixture(autouse=True)
def fresh_python_list() -> Iterator[None]:
    """Each test reads `uv python list` afresh: it is read once per process."""
    executor._python_list = None
    yield
    executor._python_list = None


@pytest.fixture(autouse=True)
def fresh_file_caches() -> Iterator[None]:
    """Each test reads lockfiles and pyproject.toml files afresh: the caches
    are per process, and a test that rewrites a file within one mtime tick
    at the same size would otherwise see the last test's answer."""
    _clear_file_caches()
    yield
    _clear_file_caches()


# What the stubbed `uv --version` reports in documents and the step summary.
STUB_UV_VERSION = "0.13.4"


@pytest.fixture(autouse=True)
def stub_uv_version(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer `uv --version` with a fixed version rather than running it.

    The pre-flight check and every document read it, and many tests patch
    subprocess.Popen while they build one; a real call there would talk to
    the mock. It is cached per process, so a stub also keeps one test's uv
    from becoming the next one's.

    The ``network`` suite steps aside: it runs the real uv, so the pre-flight
    check judges the real uv's version.
    """
    if request.node.get_closest_marker("network"):
        return
    monkeypatch.setattr(tools, "uv_version_output", lambda: f"uv {STUB_UV_VERSION}\n")


@pytest.fixture
def ctrl_c() -> Iterator[None]:
    """SIGINT at its default handler, as the CLI leaves it, for the test's duration.

    asyncio.run() turns SIGINT into a cancellation of its main task only over
    the default handler, so a test that raises SIGINT inside a run sees what
    Ctrl-C does there.
    """
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def report_coverage_of(
    paths: dict[str, Path],
    ran: list[str] | None = None,
    formats: list[str] | None = None,
    *,
    fail_under: float | None = None,
    combine: bool = True,
    limit: int = 8,
    deadline_at: float | None = None,
    heading: Callable[[str], None] = lambda _name: None,
    reported: dict[str, CoverageResult] | None = None,
) -> dict[str, CoverageResult]:
    """Each package's coverage through ``report_coverage()``, printed as a run prints it.

    Args:
        paths: Package name -> its directory, in the order they are printed
        ran: The versions that ran in each, 3.12 by default
        formats: The report formats, term by default
        reported: Where each package's result goes, to read when it raises
    """
    settings = CoverageSettings(
        enabled=True,
        report_formats=formats or ["term"],
        fail_under=fail_under,
        combine=combine,
        source=None,
    )
    reported = {} if reported is None else reported
    report_coverage(
        {name: CoverageJob(path, ran or ["3.12"], settings) for name, path in paths.items()},
        limit=limit,
        quiet=False,
        deadline_at=deadline_at,
        heading=heading,
        on_reported=reported.__setitem__,
    )
    return reported


SRC = Path(__file__).resolve().parent.parent / "src" / "testudos"


@functools.cache
def defined_names(module: str) -> frozenset[str]:
    """The names a testudos module binds at top level itself; a name it imports does not count."""
    names: set[str] = set()

    def visit(body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                names.add(node.name)
            elif isinstance(node, ast.Assign | ast.AnnAssign):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
            elif isinstance(node, ast.If):
                visit(node.body)
                visit(node.orelse)
            elif isinstance(node, ast.Try):
                visit(node.body)
                visit(node.orelse)
                visit(node.finalbody)
                for handler in node.handlers:
                    visit(handler.body)

    visit(ast.parse((SRC / f"{module}.py").read_text()).body)
    return frozenset(names)
