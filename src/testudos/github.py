"""GitHub Actions integration: log groups, annotations and the job summary.

Without help, a run on GitHub Actions is one long log: every version's output
back to back, failures visible only by scrolling, and nothing on the run's
summary page. GitHub reads three things from a job, and this module writes
them:

* ``::group::`` / ``::endgroup::`` lines around each version's output, so
  the log folds to one line per version;
* ``::error`` / ``::warning`` annotations, which appear on the run summary
  and on the pull request's checks without opening the log;
* a Markdown table appended to ``$GITHUB_STEP_SUMMARY``.

All of it is plain text on stdout or in that file -- no API, no token. It is
switched on by ``GITHUB_ACTIONS=true``, which the runner sets, or by
``--ci-format github``, and off by ``--ci-format none``.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from testudos import tools
from testudos.coverage import CoverageResult
from testudos.executor import Ending, TestResult
from testudos.python_version import version_sort_key

# What --ci-format accepts.
CI_FORMATS = ("auto", "github", "none")

# GitHub shows at most this many error annotations per step and drops the
# rest without a word, so the ones written are chosen, and the last says how
# many more there were.
ERROR_ANNOTATION_LIMIT = 10


@dataclass
class _State:
    """What one command has decided and done about GitHub output.

    Attributes:
        enabled: Whether workflow commands are written at all
        to_stderr: Where they go. stdout, so group markers stay in order with
            the test output streamed there -- except when stdout is reserved
            for a --format json document, which a stray "::warning" line
            would corrupt. The runner reads workflow commands from stderr too.
        errors_emitted: Error annotations written so far, against the limit
        open_token: The token of a stop-commands block not yet ended, so a run
            interrupted while output streamed can end it before reporting
        group_open: Whether a log group was started and not yet ended, for the
            same reason: a group the interrupt left open would fold the
            report into it
    """

    enabled: bool = False
    to_stderr: bool = False
    errors_emitted: int = 0
    open_token: str | None = None
    group_open: bool = False


# Per command, not per process: each `configure()` sets a fresh state in the
# current context, so library callers running two commands -- or a test suite
# -- do not share counters or an enabled flag.
_state: ContextVar[_State] = ContextVar("testudos_github_state")


def _current() -> _State:
    try:
        return _state.get()
    except LookupError:
        state = _State()
        _state.set(state)
        return state


# Rows of the step summary's failing-tests grid shown before the rest go in a
# collapsed block.
SUMMARY_TEST_ROWS = 25

# GitHub accepts at most 1 MiB of step summary per step and drops all of it
# beyond that. What testudos writes stays this far inside the limit, counting
# what earlier steps of the job already appended to the file.
SUMMARY_LIMIT = 1024 * 1024
SUMMARY_MARGIN = 64 * 1024


def configure(ci_format: str, *, stdout_reserved: bool = False) -> None:
    """Decide, once per command, whether GitHub output is written, and where.

    Args:
        ci_format: ``auto``, ``github`` or ``none``
        stdout_reserved: Whether stdout carries nothing but a JSON document
    """
    if ci_format == "auto":
        enabled = os.environ.get("GITHUB_ACTIONS") == "true"
    else:
        enabled = ci_format == "github"
    _state.set(_State(enabled=enabled, to_stderr=stdout_reserved))


def enabled() -> bool:
    """Whether GitHub Actions output is being written."""
    return _current().enabled


def _escape_data(value: str) -> str:
    """A workflow command's message, escaped the way the runner unescapes it."""
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(value: str) -> str:
    """A workflow command's property value, escaped likewise."""
    return _escape_data(value).replace(":", "%3A").replace(",", "%2C")


def _command(name: str, message: str = "", **properties: str) -> str:
    props = ",".join(f"{key}={_escape_property(value)}" for key, value in properties.items())
    return f"::{name}{' ' + props if props else ''}::{_escape_data(message)}"


def _emit(line: str) -> None:
    # Flushed at once: a test run streaming to the same file descriptor must
    # not overtake a group marker sitting in a buffer.
    stream = sys.stderr if _current().to_stderr else sys.stdout
    stream.write(line + "\n")
    stream.flush()


def start_group(title: str) -> None:
    """Open a collapsible group in the log, if GitHub output is on."""
    state = _current()
    if state.enabled:
        _emit(_command("group", title))
        state.group_open = True


def end_group() -> None:
    """Close the group opened by :func:`start_group`."""
    state = _current()
    if state.enabled:
        _emit("::endgroup::")
        state.group_open = False


def start_verbatim() -> str | None:
    """Stop the runner reading workflow commands from what follows.

    A test suite's output is untrusted -- a pull request's code and its
    dependencies wrote it -- and any line of it starting with ``::`` is a
    command to the runner: a fake ``::error``, an ``::add-mask::`` that hides
    real output, an ``::endgroup::`` that breaks the log's folding. Between
    this and :func:`end_verbatim` the runner shows such lines as text. The
    token is random, so the output cannot end the block itself.

    Returns:
        The token to pass to :func:`end_verbatim`, or None when GitHub output
        is off
    """
    if not _current().enabled:
        return None
    token = secrets.token_hex(16)
    _emit(f"::stop-commands::{token}")
    _current().open_token = token
    return token


def end_verbatim(token: str | None) -> None:
    """Resume workflow commands after :func:`start_verbatim`."""
    if token is not None:
        _emit(f"::{token}::")
        if token == _current().open_token:
            _current().open_token = None


def end_open_verbatim() -> None:
    """End a stop-commands block an interrupt left open.

    Until it ends the runner reads no workflow command, so the annotations
    and groups an interrupted run reports would be printed as text.
    """
    end_verbatim(_current().open_token)


def end_open_blocks() -> None:
    """End what an interrupt left open: a stop-commands block, then a group.

    A version streaming its output sits in both, and an interrupt stops it
    before either is ended. Left open, the group would fold everything the
    interrupted run then reports -- the results table, the warnings -- into
    that version's collapsed section of the log. The block goes first: inside
    it, the runner would show the group's end as text.
    """
    end_open_verbatim()
    if _current().group_open:
        end_group()


@contextlib.contextmanager
def verbatim() -> Iterator[None]:
    """:func:`start_verbatim` and :func:`end_verbatim` around a block."""
    token = start_verbatim()
    try:
        yield
    finally:
        end_verbatim(token)


def annotate(
    level: str, title: str, message: str, *, file: str | None = None, line: int | None = None
) -> None:
    """Write an ``::error`` or ``::warning`` annotation, if GitHub output is on.

    With ``file`` (relative to the repository root) and ``line``, it is shown
    on that line of a pull request's diff as well as on the run summary.
    """
    if not _current().enabled:
        return
    properties = {"title": title}
    if file is not None:
        properties["file"] = file
        if line is not None:
            properties["line"] = str(line)
    if level == "error":
        _current().errors_emitted += 1
    _emit(_command(level, message, **properties))


def _label(package: str | None, version: str) -> str:
    return f"{package} Python {version}" if package else f"Python {version}"


def annotate_results(
    results: dict[str, TestResult],
    package: str | None = None,
    explained: Iterable[str] = (),
) -> None:
    """Annotate every version that failed, or whose setup failed.

    The versions the run's deadline kept from starting are left to
    :func:`annotate_not_started`, which names them all at once.

    Args:
        results: The package's results
        package: The package's name in a workspace
        explained: Versions whose failures are annotated test by test
            (:func:`annotate_failed_tests`), which need no annotation of
            their own
    """
    if not _current().enabled:
        return
    skip = set(explained)
    for version in sorted(results, key=version_sort_key):
        result = results[version]
        if result.success or result.skipped or version in skip:
            continue
        label = _label(package, version)
        # A failure the run allows is worth seeing and not worth an error.
        level = "warning" if result.allowed_failure else "error"
        allowed = " (allowed)" if result.allowed_failure else ""
        reason = (result.error or "").strip().splitlines()
        first_line = reason[0] if reason else ""
        if result.uv_outdated:
            annotate(level, f"{label}: uv too old{allowed}", first_line)
            continue
        if result.setup_failed:
            annotate(level, f"{label}: setup failed{allowed}", first_line or "uv could not set up")
            continue
        if result.cause is not None:
            # The message says what stopped it: a limit and after how long, a
            # command that could not start, or what running it raised.
            detail = first_line
        else:
            duration = f" after {result.duration:.1f}s" if result.duration else ""
            detail = f"exit code {result.return_code}{duration}"
        annotate(level, f"{label} failed{allowed}", detail)


def _not_started(
    packages: dict[str | None, dict[str, TestResult]], wanted: Callable[[TestResult], bool]
) -> str:
    """``pkg-a Python 3.13, 3.14; pkg-b Python 3.14``: the versions not started that are wanted."""
    named = []
    for package, results in packages.items():
        versions = [
            version
            for version in sorted(results, key=version_sort_key)
            if results[version].skipped and wanted(results[version])
        ]
        if versions:
            named.append(_label(package, ", ".join(versions)))
    return "; ".join(named)


def annotate_not_started(packages: dict[str | None, dict[str, TestResult]]) -> None:
    """Name every version the run's deadline kept from starting, in one annotation.

    One for the whole run, however many packages: GitHub shows ten errors a
    step, and the failing tests (:func:`annotate_failed_tests`) get what is
    left. The versions allowed to fail are named in a warning instead.

    Args:
        packages: Each package's results, keyed by its name in a workspace
            (None for a single package)
    """
    if not _current().enabled:
        return
    advice = "Raise --deadline (and the job's time limit with it), or split the run across jobs."
    failing = _not_started(packages, lambda result: result.failed)
    if failing:
        annotate("error", "Not started: the run's deadline passed", f"{failing}. {advice}")
    allowed = _not_started(packages, lambda result: result.allowed_failure)
    if allowed:
        annotate(
            "warning", "Not started: the run's deadline passed (allowed)", f"{allowed}. {advice}"
        )


@dataclass
class FailedTest:
    """One test that failed on at least one Python version, across all of them.

    Attributes:
        package: The package's name in a workspace, None for a single package
        classname: The JUnit classname pytest wrote (``tests.test_x.TestThing``)
        name: The test's name (``test_method[param]``)
        message: The first line of the failure message, from the first
            version that failed
        file: The test's file, relative to the repository root, when the
            traceback named it
        line: The test's line in that file
        failed_on: The versions it failed (or errored) on
        passed_on: The versions it passed on
    """

    package: str | None
    classname: str
    name: str
    message: str
    file: str | None = None
    line: int | None = None
    failed_on: list[str] = field(default_factory=list)
    passed_on: list[str] = field(default_factory=list)
    # Whether every version it failed on was allowed to fail.
    allowed: bool = False

    @property
    def label(self) -> str:
        """How the test is named in an annotation or the summary."""
        test = f"{self.classname}::{self.name}"
        return f"{self.package}: {test}" if self.package else test


# A traceback location pytest writes: `tests/test_x.py:42: AssertionError`,
# or `tests/test_x.py:8: ` for a frame above the failure.
_LOCATION = re.compile(r"^(?P<path>[^\s:][^:\n]*\.py):(?P<line>\d+):", re.MULTILINE)


def _module_candidates(classname: str) -> list[str]:
    """``a.b.C`` -> ``["a.b.C", "a.b", "a"]``: the module is one of these."""
    parts = classname.split(".")
    return [".".join(parts[:i]) for i in range(len(parts), 0, -1)]


def _test_location(classname: str, traceback: str) -> tuple[str, int] | None:
    """The test's own frame in a pytest traceback, else its last location.

    The first location inside the test's module is the line in the test
    that led to the failure -- what belongs on the pull request's diff --
    even when the assertion that fired is in a helper or a library.
    """
    locations = [(m.group("path"), int(m.group("line"))) for m in _LOCATION.finditer(traceback)]
    if not locations:
        return None
    modules = _module_candidates(classname)
    for path, line in locations:
        dotted = path[:-3].replace("/", ".").replace("\\", ".")
        if any(dotted == m or dotted.endswith("." + m) for m in modules):
            return path, line
    return locations[-1]


def _cases(report: Path) -> list[tuple[str, str, str, str, str]]:
    """``(classname, name, outcome, message, traceback)`` for each test in a report.

    Outcome is ``failed`` (a failure or an error), ``passed`` or ``skipped``.
    A report testudos wrote itself stands for a whole version rather than a
    test, so it yields nothing, and so does one that will not parse.
    """
    try:
        root = ET.parse(report).getroot()
    except (OSError, ET.ParseError):
        return []
    cases = []
    for case in root.iter("testcase"):
        classname = case.get("classname", "")
        if classname.startswith("python-") or "/python-" in classname:
            continue
        outcome, message, traceback = "passed", "", ""
        for child in case:
            if child.tag in ("failure", "error"):
                outcome = "failed"
                message = (child.get("message") or "").strip()
                traceback = child.text or ""
                break
            if child.tag == "skipped":
                outcome = "skipped"
        cases.append((classname, case.get("name", ""), outcome, message, traceback))
    return cases


def _repository_relative(package_dir: Path, path: str) -> str:
    """A path pytest printed, relative to the package, as one relative to the repo."""
    root = Path(os.environ.get("GITHUB_WORKSPACE") or Path.cwd())
    return os.path.relpath(package_dir / path, root).replace(os.sep, "/")


def failed_tests(
    packages: dict[str, tuple[Path, dict[str, TestResult]]], *, single: bool
) -> list[FailedTest]:
    """Every test that failed anywhere, from the JUnit reports the run wrote.

    Args:
        packages: Package name -> (its directory, its results); a result's
            ``junit_xml`` is where its report is
        single: Whether this was a one-package run (no package in labels)

    Returns:
        The failing tests, the ones failing on the most versions first
    """
    found: dict[tuple[str, str, str], FailedTest] = {}
    for package, (directory, results) in packages.items():
        for version in sorted(results, key=version_sort_key):
            report = results[version].junit_xml
            if report is None:
                continue
            for classname, name, outcome, message, traceback in _cases(Path(report)):
                if outcome != "failed":
                    continue
                key = (package, classname, name)
                test = found.get(key)
                if test is None:
                    location = _test_location(classname, traceback)
                    test = found[key] = FailedTest(
                        package=None if single else package,
                        classname=classname,
                        name=name,
                        message=message.splitlines()[0] if message else "failed",
                        file=_repository_relative(directory, location[0]) if location else None,
                        line=location[1] if location else None,
                    )
                test.failed_on.append(version)
    for (package, _, _), test in found.items():
        results = packages[package][1]
        test.allowed = all(results[v].allowed_failure for v in test.failed_on)
    # Then where each of them passed, for the summary's grid.
    for package, (_, results) in packages.items():
        for version in sorted(results, key=version_sort_key):
            result = results[version]
            if result.junit_xml is None:
                continue
            for classname, name, outcome, _, _ in _cases(Path(result.junit_xml)):
                test = found.get((package, classname, name))
                if test is not None and outcome == "passed":
                    test.passed_on.append(version)
    return sorted(found.values(), key=lambda t: (-len(t.failed_on), t.label))


def explained_versions(failed: list[FailedTest]) -> dict[str | None, set[str]]:
    """Per package, the versions whose failures the failing tests account for."""
    explained: dict[str | None, set[str]] = {}
    for test in failed:
        explained.setdefault(test.package, set()).update(test.failed_on)
    return explained


def annotate_failed_tests(failed: list[FailedTest]) -> None:
    """One annotation per failing test, merged across versions, within GitHub's limit.

    A test that fails on every version is one annotation, not one per
    version. The error annotations already written this step count against
    the limit; when the tests do not fit, the last annotation says how many
    more there are and where to find them.
    """
    if not _current().enabled or not failed:
        return
    # Failures the run allows go as warnings, after the errors: they do not
    # spend the error limit.
    failed = [t for t in failed if not t.allowed] + [t for t in failed if t.allowed]
    errors = [t for t in failed if not t.allowed]
    room = ERROR_ANNOTATION_LIMIT - _current().errors_emitted
    shown_errors = errors if len(errors) <= room else errors[: max(room - 1, 0)]
    shown = shown_errors + [t for t in failed if t.allowed][:ERROR_ANNOTATION_LIMIT]
    for test in shown:
        versions = ", ".join(test.failed_on)
        annotate(
            "warning" if test.allowed else "error",
            f"{test.label} -- fails on {versions}{' (allowed)' if test.allowed else ''}",
            test.message,
            file=test.file,
            line=test.line,
        )
    hidden = len(errors) - len(shown_errors)
    if hidden:
        annotate(
            "error",
            f"{hidden} more failing test{'s' if hidden != 1 else ''}",
            "GitHub shows a limited number of annotations; the job summary lists every one.",
        )


def _summary_cell(text: str) -> str:
    """Text for a Markdown table cell: a `|` would end the cell."""
    return text.replace("|", "\\|").replace("\n", " ")


def _failed_tests_section(failed: list[FailedTest], versions: list[str]) -> list[str]:
    """The step summary's grid of failing tests by Python version."""
    header = ["Test", *versions]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    rows = []
    for test in failed:
        cells = [
            "❌" if v in test.failed_on else "✅" if v in test.passed_on else "–" for v in versions
        ]
        rows.append("| " + " | ".join([f"`{_summary_cell(test.label)}`", *cells]) + " |")
    out = ["", "### Failing tests", "", *lines, *rows[:SUMMARY_TEST_ROWS]]
    if len(rows) > SUMMARY_TEST_ROWS:
        out += [
            "",
            f"<details><summary>{len(rows) - SUMMARY_TEST_ROWS} more</summary>",
            "",
            *lines,
            *rows[SUMMARY_TEST_ROWS:],
            "",
            "</details>",
        ]
    return out


def _size(lines: list[str] | tuple[str, ...]) -> int:
    return len("\n".join(lines).encode("utf-8")) + 1


def _fitting_failed_tests(failed: list[FailedTest], versions: list[str], room: int) -> list[str]:
    """The failing-tests grid, cut to the tests that fit in ``room`` bytes.

    The tests failing most widely come first (as :func:`failed_tests` orders
    them), so cutting from the end keeps the ones that matter; the last line
    says how many were left out and where to find them.
    """
    section = _failed_tests_section(failed, versions)
    if _size(section) <= room:
        return section

    def cut(keep: int) -> list[str]:
        note = [
            "",
            f"_... and {len(failed) - keep} more failing tests: see the JUnit reports in "
            "the job's artifacts._",
        ]
        return [*_failed_tests_section(failed[:keep], versions), *note]

    low, high = 0, len(failed)
    while low < high:
        middle = (low + high + 1) // 2
        if _size(cut(middle)) <= room:
            low = middle
        else:
            high = middle - 1
    fitted = cut(low)
    return fitted if _size(fitted) <= room else []


def annotate_coverage(coverage: CoverageResult, package: str | None = None) -> None:
    """Annotate a coverage check that failed."""
    if _current().enabled and not coverage.success:
        title = f"{package}: coverage" if package else "Coverage"
        annotate("error", title, coverage.error or "Coverage check failed")


def _status(result: TestResult) -> str:
    """The step summary's status for a version (:attr:`TestResult.headline`)."""
    headline = result.headline
    if headline.what is Ending.INTERRUPTED:
        return "⏹️ interrupted"
    if headline.what is Ending.SKIPPED:
        return f"⏭️ {headline.verdict}{headline.details()}"
    if headline.what is Ending.PASSED:
        return "✅ passed"
    # An ordinary failure says what the suite exited with.
    exit_code = (
        f"exit {result.return_code}"
        if headline.what is Ending.FAILED and headline.why is None
        else None
    )
    return f"{'⚠️' if headline.allowed else '❌'} {headline.verdict}{headline.details(exit_code)}"


def _rows(results: dict[str, TestResult], package: str | None) -> Iterable[str]:
    for version in sorted(results, key=version_sort_key):
        result = results[version]
        python = f"{version} ({result.python})" if result.python else version
        duration = f"{result.duration:.1f}s" if result.duration else "–"
        cells = [package] if package is not None else []
        yield "| " + " | ".join([*cells, python, _status(result), duration]) + " |"


def write_summary(
    packages: dict[str, dict[str, TestResult]],
    *,
    single: bool,
    coverage: dict[str, CoverageResult],
    errors: dict[str, str],
    version_source: str | None,
    wall_clock_time: float,
    interrupted: bool = False,
    failed: list[FailedTest] | None = None,
) -> None:
    """Append the run's results to ``$GITHUB_STEP_SUMMARY``, if there is one.

    Args:
        packages: Package name -> its results
        single: Whether this was a one-package run (no package column)
        coverage: Package name -> its coverage result, for those measured
        errors: Package name -> why it could not run, for those that did not
        version_source: Where the matrix came from
        wall_clock_time: The run's elapsed time
        interrupted: Whether Ctrl-C, SIGTERM or SIGHUP stopped the run
        failed: The failing tests, for a grid of them by Python version
    """
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not _current().enabled or not target:
        return

    all_results = [r for results in packages.values() for r in results.values()]
    passed = sum(1 for r in all_results if r.success)
    lines = ["## testudos", ""]
    if interrupted:
        lines += ["**Interrupted**: these are the results from before the run was stopped.", ""]
    lines.append(
        f"**{passed}/{len(all_results)} passed** in {wall_clock_time:.1f}s"
        + (f" · matrix from `{version_source}`" if version_source else "")
        + f" · testudos {tools.testudos_version()}, uv {tools.uv_version() or 'unknown'}"
    )
    lines.append("")
    header = ["Python", "Status", "Duration"]
    if not single:
        header.insert(0, "Package")
    lines.append("| " + " | ".join(header) + " |")
    lines.append("|" + "---|" * len(header))
    for name, results in packages.items():
        lines.extend(_rows(results, None if single else name))
    for name, error in errors.items():
        reason = _summary_cell(error.splitlines()[0]) if error else ""
        lines.append(f"| {name} | – | ❌ not run: {reason} | – |")

    coverage_rows = [
        f"| {'total' if single else name} | {result.summary.percent_covered:.1f}% "
        f"({result.summary.covered_lines}/{result.summary.total_lines} lines) "
        f"| {'✅' if result.success else '❌'} |"
        for name, result in coverage.items()
        if result.summary is not None
    ]
    if coverage_rows:
        lines += ["", "| Coverage | Covered | Result |", "|---|---|---|", *coverage_rows]

    try:
        written = Path(target).stat().st_size
    except OSError:
        written = 0
    budget = SUMMARY_LIMIT - SUMMARY_MARGIN - written
    if failed:
        versions = sorted({r.version for r in all_results}, key=version_sort_key)
        lines += _fitting_failed_tests(failed, versions, budget - _size(lines))
    if _size(lines) > budget:
        # Even the results table is too long: keep what fits, and say so.
        note = "", "_The summary was cut to stay within GitHub's 1 MiB; see the job's artifacts._"
        while lines and _size([*lines, *note]) > budget:
            lines.pop()
        lines += note

    try:
        with Path(target).open("a", encoding="utf-8") as summary_file:
            summary_file.write("\n".join(lines) + "\n")
    except OSError:
        # The summary is a convenience; failing to write it must not fail a
        # run whose results have already been printed.
        pass
