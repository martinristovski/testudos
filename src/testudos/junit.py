"""JUnit XML for the versions pytest did not write a report for.

``--junit-xml DIR`` asks pytest for ``--junitxml=DIR/<version>.xml``, which
gives CI test reporting -- GitHub check annotations, GitLab's test reports,
Jenkins -- per-test detail for every Python version. Some versions never get
there: a setup that failed, a run killed by its timeout, a version fail-fast
skipped or the run's deadline kept from starting, a suite that is not pytest.
Each still gets a file here, one test case standing for the whole version, so
a report never silently lacks a version that was asked for.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from testudos.coverage import ignore_state_dir_of
from testudos.executor import TestResult
from testudos.plan import junit_suite_name

# How much of what a failing version printed goes into its <failure>.
_TAIL_CHARS = 20_000


def write_fallback_report(path: Path, result: TestResult, package: str | None = None) -> None:
    """Write a one-test-case JUnit report for a version.

    Args:
        path: Where the report goes
        result: The version's result
        package: The package's name in a workspace, which qualifies the suite
    """
    suite_name = junit_suite_name(result.version, package)
    # A version the deadline kept from starting is a failure where it fails
    # the run: a report reader must not show nothing failed when the job did.
    skipped = result.skipped and not result.failed
    failed = not result.success and not skipped
    suite = ET.Element(
        "testsuite",
        name=suite_name,
        tests="1",
        failures="1" if failed else "0",
        skipped="1" if skipped else "0",
        errors="0",
        time=f"{result.duration or 0:.3f}",
    )
    case = ET.SubElement(
        suite,
        "testcase",
        classname=suite_name,
        name="setup" if result.setup_failed else "suite",
        time=f"{result.duration or 0:.3f}",
    )
    if skipped:
        ET.SubElement(case, "skipped", message=result.error or "skipped")
    elif failed:
        message = (result.error or "").strip().splitlines()
        failure = ET.SubElement(
            case,
            "failure",
            message=message[0] if message else f"exit code {result.return_code}",
        )
        printed = "\n".join(part for part in (result.output, result.error) if part)
        failure.text = printed[-_TAIL_CHARS:]

    ignore_state_dir_of(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    root = ET.Element("testsuites", name="testudos")
    root.append(suite)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
