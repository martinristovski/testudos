"""The reusable workflow and the action pin the release they ship with (#302).

`testudos-version` defaults to their own release, so pinning the ref pins
testudos (and, through `--exclude-newer` at that release's upload, its
dependencies). The default has to move with the code: these tests fail when it
does not.
"""

import re
import textwrap
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "testudos.yml"
ACTION = ROOT / "action.yml"


def _project_version() -> str:
    with open(ROOT / "pyproject.toml", "rb") as f:
        version: str = tomllib.load(f)["project"]["version"]
    return version


@pytest.mark.parametrize("path", [WORKFLOW, ACTION], ids=lambda p: p.name)
def test_the_workflow_and_action_ship_with_this_release(path):
    stamped = re.findall(r'"([^"]+)"  # testudos-release', path.read_text())

    assert stamped == [_project_version()], f"bump {path.name} too"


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
