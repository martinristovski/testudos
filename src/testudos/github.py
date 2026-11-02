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

import os
import sys
from collections.abc import Iterable
from pathlib import Path

from testudos.coverage import CoverageResult
from testudos.executor import TestResult
from testudos.python_version import version_sort_key

# What --ci-format accepts.
CI_FORMATS = ("auto", "github", "none")

_enabled = False
# Where workflow commands are written. stdout, so group markers stay in order
# with the test output streamed there -- except when stdout is reserved for a
# --format json document, which a stray "::warning" line would corrupt. The
# runner reads workflow commands from stderr as well.
_to_stderr = False


def configure(ci_format: str, *, stdout_reserved: bool = False) -> None:
    """Decide, once per command, whether GitHub output is written, and where.

    Args:
        ci_format: ``auto``, ``github`` or ``none``
        stdout_reserved: Whether stdout carries nothing but a JSON document
    """
    global _enabled, _to_stderr
    if ci_format == "auto":
        _enabled = os.environ.get("GITHUB_ACTIONS") == "true"
    else:
        _enabled = ci_format == "github"
    _to_stderr = stdout_reserved


def enabled() -> bool:
    """Whether GitHub Actions output is being written."""
    return _enabled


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
    stream = sys.stderr if _to_stderr else sys.stdout
    stream.write(line + "\n")
    stream.flush()


def start_group(title: str) -> None:
    """Open a collapsible group in the log, if GitHub output is on."""
    if _enabled:
        _emit(_command("group", title))


def end_group() -> None:
    """Close the group opened by :func:`start_group`."""
    if _enabled:
        _emit("::endgroup::")


def annotate(level: str, title: str, message: str) -> None:
    """Write an ``::error`` or ``::warning`` annotation, if GitHub output is on."""
    if _enabled:
        _emit(_command(level, message, title=title))


def _label(package: str | None, version: str) -> str:
    return f"{package} Python {version}" if package else f"Python {version}"


def annotate_results(results: dict[str, TestResult], package: str | None = None) -> None:
    """Annotate every version that failed, or whose setup failed."""
    if not _enabled:
        return
    for version in sorted(results, key=version_sort_key):
        result = results[version]
        if result.success or result.skipped:
            continue
        label = _label(package, version)
        reason = (result.error or "").strip().splitlines()
        first_line = reason[0] if reason else ""
        if result.setup_failed:
            annotate("error", f"{label}: setup failed", first_line or "uv could not set up")
            continue
        duration = f" after {result.duration:.1f}s" if result.duration else ""
        detail = first_line if "timed out" in first_line else f"exit code {result.return_code}"
        annotate("error", f"{label} failed", f"{detail}{duration}")


def annotate_coverage(coverage: CoverageResult, package: str | None = None) -> None:
    """Annotate a coverage check that failed."""
    if _enabled and not coverage.success:
        title = f"{package}: coverage" if package else "Coverage"
        annotate("error", title, coverage.error or "Coverage check failed")


def _status(result: TestResult) -> str:
    if result.interrupted:
        return "⏹️ interrupted"
    if result.skipped:
        return "⏭️ skipped"
    if result.setup_failed:
        return "❌ setup failed"
    return "✅ passed" if result.success else f"❌ failed (exit {result.return_code})"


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
    """
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not _enabled or not target:
        return

    all_results = [r for results in packages.values() for r in results.values()]
    passed = sum(1 for r in all_results if r.success)
    lines = ["## testudos", ""]
    if interrupted:
        lines += ["**Interrupted**: these are the results from before the run was stopped.", ""]
    lines.append(
        f"**{passed}/{len(all_results)} passed** in {wall_clock_time:.1f}s"
        + (f" · matrix from `{version_source}`" if version_source else "")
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
        lines.append(f"| {name} | – | ❌ not run: {error.splitlines()[0] if error else ''} | – |")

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
        with Path(target).open("a", encoding="utf-8") as summary_file:
            summary_file.write("\n".join(lines) + "\n")
    except OSError:
        # The summary is a convenience; failing to write it must not fail a
        # run whose results have already been printed.
        pass
