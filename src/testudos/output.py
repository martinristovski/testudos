"""Machine-readable JSON output for testudos.

This module builds and writes the JSON payload produced by
``testudos run --format json``, for CI/CD and tooling integration.
"""

import json
from pathlib import Path

from testudos.executor import TestResult
from testudos.python_version import version_sort_key
from testudos.runner import RunPlan


def build_run_result_json(
    results: dict[str, TestResult],
    *,
    wall_clock_time: float | None = None,
) -> dict[str, object]:
    """Build the JSON-serializable payload for a completed test run.

    Args:
        results: Dictionary mapping version to TestResult
        wall_clock_time: Actual elapsed wall-clock time (used instead of the
            sum of individual durations when available, e.g. for parallel runs)

    Returns:
        A dict matching the ``--format json`` schema: success, versions_tested,
        per-version results, and a summary.
    """
    versions_tested = sorted(results.keys(), key=version_sort_key)

    version_results: dict[str, object] = {}
    for version in versions_tested:
        result = results[version]
        entry: dict[str, object] = {
            "success": result.success,
            "return_code": result.return_code,
        }
        if result.skipped:
            entry["skipped"] = True
        if result.duration is not None:
            entry["duration"] = result.duration
        if result.output:
            entry["output"] = result.output
        if result.error:
            entry["error"] = result.error
        version_results[version] = entry

    passed = sum(1 for r in results.values() if r.success)
    skipped = sum(1 for r in results.values() if r.skipped)
    total = len(results)
    if wall_clock_time is not None:
        total_duration = wall_clock_time
    else:
        total_duration = sum(r.duration or 0 for r in results.values())

    return {
        "success": all(r.success for r in results.values()) if results else False,
        "versions_tested": versions_tested,
        "results": version_results,
        "summary": {
            "passed": passed,
            "failed": total - passed - skipped,
            "skipped": skipped,
            "total": total,
            "duration": total_duration,
        },
    }


def build_dry_run_json(plan: RunPlan) -> dict[str, object]:
    """Build the JSON-serializable payload for a dry-run test plan.

    Args:
        plan: The run plan that would be executed

    Returns:
        A dict describing the plan, for ``--dry-run --format json``.
    """
    return {
        "dry_run": True,
        "versions": plan.versions,
        "test_command": plan.test_command,
        "test_args": plan.test_args,
        "working_dir": str(plan.working_dir),
        "parallel": plan.parallel,
        "max_jobs": plan.max_jobs,
        "max_concurrency": plan.max_concurrency,
        "timeout": plan.timeout,
        "coverage": plan.coverage,
        "commands": plan.commands,
    }


def write_json_output(data: dict[str, object], output: Path | None) -> None:
    """Write a JSON payload to a file or stdout.

    Args:
        data: JSON-serializable payload
        output: File path to write to, or None to print to stdout
    """
    text = json.dumps(data, indent=2)
    if output is not None:
        output.write_text(text + "\n")
    else:
        print(text)
