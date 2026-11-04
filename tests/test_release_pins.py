"""The reusable workflow pins the release it ships with, and that release's constraints (#302).

`testudos-version` defaults to the workflow's own release, so pinning the
workflow's ref pins testudos; the constraints file published with a release is
checked against the sha256 recorded in the workflow. Both have to move with the
code: these tests fail when they do not.
"""

import hashlib
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "testudos.yml"
CONSTRAINTS = ROOT / "constraints.txt"


def _project_version() -> str:
    with open(ROOT / "pyproject.toml", "rb") as f:
        version: str = tomllib.load(f)["project"]["version"]
    return version


def test_the_workflow_ships_with_this_release():
    stamped = re.findall(r'"([^"]+)"  # testudos-release', WORKFLOW.read_text())

    assert len(stamped) == 2, "the input default and OWN_VERSION"
    assert set(stamped) == {_project_version()}, "bump .github/workflows/testudos.yml too"


def test_the_workflow_records_the_constraints_files_hash():
    recorded = re.search(r'CONSTRAINTS_SHA256: "([0-9a-f]{64})"', WORKFLOW.read_text())

    assert recorded is not None
    actual = hashlib.sha256(CONSTRAINTS.read_bytes()).hexdigest()
    assert recorded.group(1) == actual, "run `just constraints`"


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not available")
def test_the_constraints_file_is_what_the_lock_pins():
    """`--frozen --offline`: read from uv.lock, nothing resolved or fetched."""
    exported = subprocess.run(
        [
            "uv",
            "export",
            "--quiet",
            "--frozen",
            "--offline",
            "--no-dev",
            "--extra",
            "coverage",
            "--no-emit-project",
            "--no-header",
            "--no-annotate",
            "--format",
            "requirements.txt",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout

    assert exported == CONSTRAINTS.read_text(), "run `just constraints`"
