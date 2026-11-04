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
import textwrap
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "testudos.yml"
ACTION = ROOT / "action.yml"
CONSTRAINTS = ROOT / "constraints.txt"


def _project_version() -> str:
    with open(ROOT / "pyproject.toml", "rb") as f:
        version: str = tomllib.load(f)["project"]["version"]
    return version


@pytest.mark.parametrize("path", [WORKFLOW, ACTION], ids=lambda p: p.name)
def test_the_workflow_and_action_ship_with_this_release(path):
    stamped = re.findall(r'"([^"]+)"  # testudos-release', path.read_text())

    assert len(stamped) == 2, "the input default and OWN_VERSION"
    assert set(stamped) == {_project_version()}, f"bump {path.name} too"


@pytest.mark.parametrize("path", [WORKFLOW, ACTION], ids=lambda p: p.name)
def test_the_constraints_files_hash_is_recorded(path):
    recorded = re.search(r'CONSTRAINTS_SHA256: "([0-9a-f]{64})"', path.read_text())

    assert recorded is not None
    actual = hashlib.sha256(CONSTRAINTS.read_bytes()).hexdigest()
    assert recorded.group(1) == actual, "run `just constraints`"


def _install_script(path: Path) -> str:
    """The `run:` block of the step named "Install testudos"."""
    lines = path.read_text().splitlines()
    start = next(
        n
        for n, line in enumerate(lines)
        if line.strip().removeprefix("- ") == "name: Install testudos"
    )
    run = next(n for n in range(start, len(lines)) if lines[n].strip() == "run: |")
    indent = len(lines[run]) - len(lines[run].lstrip())
    body: list[str] = []
    for line in lines[run + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return textwrap.dedent("\n".join(body)).strip()


def test_the_action_installs_exactly_as_the_workflow_does():
    """A reusable workflow cannot `uses:` the action at its own ref: the step is copied (#300)."""
    assert _install_script(ACTION) == _install_script(WORKFLOW)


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
