"""The Markdown documentation renders, and its CI examples fail when they should."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCUMENTS = [ROOT / "README.md", ROOT / "CHANGELOG.md", *sorted((ROOT / "docs").glob("*.md"))]

# A fence opens with an optional info string (one word: the language) and
# closes bare. Text after a closing fence is not a close (CommonMark), so the
# block runs on and swallows the sections after it (#311).
FENCE = re.compile(r"^\s*```")
OPENING = re.compile(r"^\s*```[\w+-]*\s*$")
CLOSING = re.compile(r"^\s*```\s*$")


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda p: p.name)
def test_every_code_block_closes(document):
    open_at = None
    for number, line in enumerate(document.read_text().splitlines(), start=1):
        if not FENCE.match(line):
            continue
        if open_at is None:
            assert OPENING.match(line), f"{document.name}:{number}: text after an opening fence"
            open_at = number
        else:
            assert CLOSING.match(line), f"{document.name}:{number}: text after a closing fence"
            open_at = None
    assert open_at is None, f"{document.name}:{open_at}: code block never closes"


def test_no_example_hides_a_failing_command_in_echo():
    """`echo "x=$(cmd)"` exits 0 when cmd fails, even under `bash -e`: a failed
    `run --matrix` became a skipped test job, which required checks pass.
    Assign the substitution to a variable first, so the failure stops the step."""
    for document in (ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))):
        for number, line in enumerate(document.read_text().splitlines(), start=1):
            assert not re.search(r"\b(?:echo|printf)\b.*\$\(", line), f"{document.name}:{number}"
