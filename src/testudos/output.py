"""Machine-readable JSON output for testudos.

This module builds and writes the JSON payload produced by
``testudos run --format json``, for CI/CD and tooling integration. It covers
single-package and multi-package (workspace) runs, and coverage data, so a
CI pipeline gets one machine-readable shape whichever mode produced it.
"""

import json
from collections.abc import Callable, Mapping
from pathlib import Path

from testudos import tools
from testudos.coverage import CoverageResult, ignore_state_dir_of
from testudos.executor import TestResult
from testudos.plan import RunPlan, redact_credentials
from testudos.python_version import version_sort_key
from testudos.versions import SupportedVersion, VersionSource
from testudos.workspace import WorkspaceResult


def generated_by() -> dict[str, str | None]:
    """What produced a document: the testudos and uv versions.

    A result is only as comparable as the tools behind it, and an
    organisation bumping testudos across many repositories needs to know
    which version wrote which result.
    """
    return {"testudos": tools.testudos_version(), "uv": tools.uv_version()}


# Bumped whenever a key is removed or an existing key's meaning changes.
# Additive fields (a new key) do not require a bump.
SCHEMA_VERSION = 3


def _versions_tested(results: dict[str, TestResult]) -> list[str]:
    """Version keys, sorted so "3.9" never sorts after "3.10"."""
    return sorted(results.keys(), key=version_sort_key)


def _version_results_json(results: dict[str, TestResult]) -> dict[str, object]:
    """Build the per-version ``results`` mapping shared by both payload shapes."""
    version_results: dict[str, object] = {}
    for version in _versions_tested(results):
        result = results[version]
        entry: dict[str, object] = {
            "success": result.success,
            "return_code": result.return_code,
        }
        if result.skipped:
            entry["skipped"] = True
        if result.interrupted:
            entry["interrupted"] = True
        if result.deadline_reached:
            entry["deadline_reached"] = True
        if result.allowed_failure:
            entry["allowed_failure"] = True
        if result.duration is not None:
            entry["duration"] = result.duration
        if result.output:
            entry["output"] = result.output
        if result.error:
            entry["error"] = result.error
        if result.python is not None:
            entry["python"] = result.python
        if result.setup_duration is not None:
            entry["setup_duration"] = result.setup_duration
        if result.setup_failed:
            entry["setup_failed"] = True
        if result.uv_outdated:
            entry["uv_outdated"] = True
        if result.junit_xml is not None:
            entry["junit_xml"] = result.junit_xml
        if result.stray_processes:
            entry["stray_processes"] = True
        if result.ran_online:
            entry["ran_online"] = True
        if result.output_truncated:
            # The captured streams are capped, so a consumer is told when it
            # is not seeing everything the suite printed.
            entry["output_truncated"] = True
        version_results[version] = entry
    return version_results


def _summary_json(
    results: dict[str, TestResult], *, wall_clock_time: float | None = None
) -> dict[str, object]:
    """Build the ``summary`` block shared by both payload shapes."""
    if wall_clock_time is not None:
        total_duration = wall_clock_time
    else:
        total_duration = sum(r.duration or 0 for r in results.values())

    # Each version is counted once: a version the deadline kept from starting
    # is a failure, or an allowed one, not a skip.
    return {
        "passed": sum(1 for r in results.values() if r.success),
        "failed": sum(1 for r in results.values() if r.failed),
        "skipped": sum(1 for r in results.values() if r.no_verdict),
        "allowed_failures": sum(1 for r in results.values() if r.allowed_failure),
        "total": len(results),
        "duration": total_duration,
    }


def _coverage_json(coverage: CoverageResult, fail_under: float | None) -> dict[str, object]:
    """Build the ``coverage`` block for one package's CoverageResult.

    Always returns a populated dict rather than omitting the key on failure:
    coverage can fail for reasons other than a threshold miss (no data,
    a combine error), and a consumer that only sees the key when reporting
    succeeded can't tell "coverage passed" from "coverage was never
    attempted" -- exactly the ambiguity #53 fixed for the text output.

    Args:
        coverage: The result of the coverage reporting step
        fail_under: The threshold that was checked, if any

    Returns:
        A dict with ``passed`` always present, plus whichever of the
        summary/threshold/reports/error fields apply
    """
    entry: dict[str, object] = {"passed": coverage.success}

    if coverage.summary is not None:
        summary = coverage.summary
        entry["percent_covered"] = summary.percent_covered
        entry["covered_lines"] = summary.covered_lines
        entry["total_lines"] = summary.total_lines
        if summary.covered_branches is not None:
            entry["covered_branches"] = summary.covered_branches
        if summary.total_branches is not None:
            entry["total_branches"] = summary.total_branches

    if fail_under is not None:
        entry["fail_under"] = fail_under

    if coverage.report_paths:
        entry["reports"] = {fmt: str(path) for fmt, path in coverage.report_paths.items()}

    if coverage.summary is not None and coverage.summary.missing_lines:
        entry["missing_lines"] = {
            name: list(lines) for name, lines in coverage.summary.missing_lines.items()
        }

    if coverage.error:
        entry["error"] = coverage.error

    return entry


def build_run_result_json(
    results: dict[str, TestResult],
    *,
    wall_clock_time: float | None = None,
    coverage: CoverageResult | None = None,
    coverage_fail_under: float | None = None,
    version_source: VersionSource | None = None,
    unpinned_dependencies: list[str] | None = None,
) -> dict[str, object]:
    """Build the JSON-serializable payload for a completed single-package run.

    Args:
        results: Dictionary mapping version to TestResult
        wall_clock_time: Actual elapsed wall-clock time (used instead of the
            sum of individual durations when available, e.g. for parallel runs)
        coverage: The coverage reporting result, if coverage was enabled
        coverage_fail_under: The threshold coverage was checked against, if any
        version_source: Which step of the fallback chain resolved the
            matrix, when it was auto-detected. Omitted for a run given
            explicit versions, where no chain was consulted.
        unpinned_dependencies: The ``--with`` requirements the run resolved
            outside the lockfile (see ``RunPlan.unpinned_dependencies``)

    Returns:
        A dict matching the ``--format json`` schema: success, versions_tested,
        per-version results, a summary, and (when coverage was enabled) a
        coverage block.
    """
    success = all(r.success or r.allowed_failure for r in results.values()) if results else False
    if coverage is not None and not coverage.success:
        success = False

    payload: dict[str, object] = {
        "schema": SCHEMA_VERSION,
        "success": success,
        "versions_tested": _versions_tested(results),
        "results": _version_results_json(results),
        "summary": _summary_json(results, wall_clock_time=wall_clock_time),
        "unpinned_dependencies": list(unpinned_dependencies or []),
        "generated_by": generated_by(),
    }
    if version_source is not None:
        payload["version_source"] = version_source.value
    if coverage is not None:
        payload["coverage"] = _coverage_json(coverage, coverage_fail_under)
    return payload


def build_workspace_result_json(
    workspace_result: WorkspaceResult,
    *,
    wall_clock_time: float | None = None,
    package_coverage: dict[str, CoverageResult] | None = None,
    package_fail_under: dict[str, float | None] | None = None,
    version_source: VersionSource | None = None,
    package_unpinned: dict[str, list[str]] | None = None,
) -> dict[str, object]:
    """Build the JSON-serializable payload for a completed multi-package run.

    Args:
        workspace_result: Results for every package in the workspace
        wall_clock_time: Actual elapsed wall-clock time for the whole
            workspace run, used for the top-level summary duration only --
            each package's own summary keeps its own duration, since
            packages may have run concurrently
        package_coverage: Coverage reporting result per package display
            name, for packages that had coverage enabled
        package_fail_under: The threshold each package's coverage was
            checked against, if any, keyed the same way
        version_source: Which step of the fallback chain resolved the
            matrix. Workspace-wide: the list is fetched once for the whole
            run, not per package
        package_unpinned: Each package's ``--with`` requirements resolved
            outside the lockfile, by display name

    Returns:
        A dict with success, a per-package breakdown (each shaped like the
        single-package payload, coverage included), and a workspace summary.
    """
    package_coverage = package_coverage or {}
    package_fail_under = package_fail_under or {}

    packages: dict[str, object] = {}
    for name, pkg_result in workspace_result.package_results.items():
        entry: dict[str, object] = {
            "success": pkg_result.success,
            "versions_tested": _versions_tested(pkg_result.results),
            "results": _version_results_json(pkg_result.results),
            "unpinned_dependencies": list((package_unpinned or {}).get(name, [])),
        }
        if pkg_result.error is not None:
            # A package that never ran is not the same as one that ran
            # nothing: consumers need to tell "could not be planned" from
            # "no versions matched".
            entry["error"] = pkg_result.error
        if name in package_coverage:
            entry["coverage"] = _coverage_json(package_coverage[name], package_fail_under.get(name))
        packages[name] = entry

    success = workspace_result.all_passed
    if any(not c.success for c in package_coverage.values()):
        success = False

    workspace_summary: dict[str, object] = dict(workspace_result.get_summary())
    workspace_summary["duration"] = (
        wall_clock_time if wall_clock_time is not None else workspace_result.total_duration
    )

    payload: dict[str, object] = {
        "schema": SCHEMA_VERSION,
        "success": success,
        "packages": packages,
        "summary": workspace_summary,
        "generated_by": generated_by(),
    }
    if version_source is not None:
        payload["version_source"] = version_source.value
    return payload


def build_error_json(message: str) -> dict[str, object]:
    """Build the payload for a run that failed before it could report results.

    ``--format json`` promises stdout is one parseable document, and keeps
    that promise on exactly the runs a consumer most needs to understand.

    Args:
        message: The error, in the same words the terminal was given

    Returns:
        A dict carrying ``schema``, ``success: false`` and ``error``
    """
    return {
        "schema": SCHEMA_VERSION,
        "success": False,
        "error": message,
        "generated_by": generated_by(),
    }


def build_dry_run_json(
    plan: RunPlan,
    *,
    version_source: VersionSource | None = None,
    include_max_concurrency: bool = True,
) -> dict[str, object]:
    """Build the JSON-serializable payload for a dry-run test plan.

    Args:
        plan: The run plan that would be executed
        version_source: Which step of the fallback chain resolved the matrix
        include_max_concurrency: Whether the plan's own ceiling is this run's.
            False in a workspace, where one shared limiter covers every
            package: the plan carries the value that package would get on
            its own, which is not the number that will be enforced. The
            workspace payload reports the real ceiling once, at the top.

    Returns:
        A dict describing the plan, for ``--dry-run --format json``, carrying
        the same ``schema`` key as the run payloads, so a consumer can check
        the version of every shape this module produces.
    """
    payload: dict[str, object] = {
        "schema": SCHEMA_VERSION,
        "dry_run": True,
        "versions": plan.versions,
        "allow_failure": plan.allow_failure,
        "test_command": redact_credentials(plan.test_command),
        "test_args": [redact_credentials(arg) for arg in plan.test_args],
        "working_dir": str(plan.working_dir),
        "parallel": plan.parallel,
        # Kept in place rather than appended, so the single-package payload's
        # key order is unchanged by the workspace case.
        **({"max_concurrency": plan.max_concurrency} if include_max_concurrency else {}),
        "timeout": plan.timeout,
        "coverage": plan.coverage,
        "commands": plan.commands,
        # Resolved fresh, outside any lockfile: see RunPlan.unpinned_dependencies.
        "unpinned_dependencies": plan.unpinned_dependencies,
        "resolution": plan.resolution,
        "no_sources": plan.no_sources,
        "editable": plan.editable,
        "setup": plan.setup,
        "setup_timeout": plan.setup_timeout,
        "setup_commands": plan.setup_commands,
        "generated_by": generated_by(),
    }
    if version_source is not None:
        payload["version_source"] = version_source.value
    return payload


def build_workspace_dry_run_json(
    plans: Mapping[str, tuple[RunPlan | None, str | None]],
    *,
    max_concurrency: int,
    version_source: VersionSource | None = None,
) -> dict[str, object]:
    """Build the JSON-serializable payload for a workspace dry run.

    Args:
        plans: Every package's plan, or why it has none, by package name
        max_concurrency: The one ceiling the workspace's packages share
        version_source: Which step of the fallback chain resolved the matrix

    Returns:
        A dict with each package's plan, shaped like the single-package
        ``--dry-run --format json`` payload.
    """
    packages: dict[str, object] = {}
    for name, (plan, error) in plans.items():
        if plan is None:
            # An empty version list would read as "nothing to do" rather
            # than "this package could not be planned".
            packages[name] = {"dry_run": True, "error": error}
        else:
            # Without the per-package ceiling: each plan carries what that
            # package would get on its own, and a workspace enforces one
            # shared limiter instead, reported once below, as the text
            # rendering reports it.
            packages[name] = build_dry_run_json(plan, include_max_concurrency=False)

    payload: dict[str, object] = {
        "schema": SCHEMA_VERSION,
        "dry_run": True,
        "max_concurrency": max_concurrency,
        "packages": packages,
        "generated_by": generated_by(),
    }
    # Workspace-wide: the supported-version list is fetched once for the
    # whole run, so it belongs beside the packages rather than inside each.
    if version_source is not None:
        payload["version_source"] = version_source.value
    return payload


def build_versions_json(
    test_versions: list[str],
    supported: list[SupportedVersion],
    compatible: Callable[[str], bool] | None,
    version_source: VersionSource | None,
    untested_admitted: list[str] | None = None,
) -> dict[str, object]:
    """Build the payload for ``testudos versions --format json``.

    ``versions`` is what ``run`` would test, in the shape a GitHub Actions
    matrix reads with ``fromJSON``; ``supported`` is the detail behind it.

    Args:
        test_versions: The versions a run would test
        supported: Every cycle the version source listed
        compatible: Whether ``requires-python`` admits a cycle, or None when
            it could not be read
        version_source: Which step of the chain answered, or None when the
            versions were named rather than resolved
        untested_admitted: The cycles requires-python admits that are too old
            to be tested
    """
    tested = set(test_versions)
    return {
        "schema": SCHEMA_VERSION,
        "versions": test_versions,
        "version_source": version_source.value if version_source is not None else None,
        "untested_admitted": list(untested_admitted or []),
        "supported": [
            {
                "cycle": v.cycle,
                "prerelease": v.prerelease,
                "latest": v.latest,
                "admitted": compatible(v.cycle) if compatible is not None else None,
                "tested": v.cycle in tested,
            }
            for v in supported
        ],
    }


class OutputWriteError(Exception):
    """Raised when a ``--output`` path cannot be written."""


def write_json_output(data: dict[str, object], output: Path | None) -> None:
    """Write a JSON payload to a file or stdout.

    A missing parent directory is created: ``--output`` is a CI-facing flag,
    and naming a directory that does not exist yet is the ordinary first use.
    Anything else that stops the write is raised as an OutputWriteError for
    the CLI to report, because the alternative -- a traceback about the
    output path -- arrives at the worst possible moment, with a completed
    test run's results behind it.

    Args:
        data: JSON-serializable payload
        output: File path to write to, or None to print to stdout

    Raises:
        OutputWriteError: If the file cannot be written
    """
    text = json.dumps(data, indent=2)
    if output is None:
        print(text)
        return

    try:
        ignore_state_dir_of(output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text + "\n")
    except OSError as e:
        raise OutputWriteError(f"Cannot write --output {output}: {e}") from e
