"""The Markdown documentation renders, its CI examples fail when they should, and
the code it names by module exists there."""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "testudos"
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


# A whole span of `module.name` or `module.name()`. More parts (`github.event.before`)
# are something else, and `cli.py` is a file.
MODULE_REFERENCE = re.compile(r"`([a-z_]+)\.([A-Za-z_]\w*)(?:\(\))?`")


def _defined(module: str) -> set[str]:
    """The names a module binds at top level itself; a name it imports does not count."""
    names: set[str] = set()
    pending = list(ast.parse((SRC / f"{module}.py").read_text()).body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name))
        elif isinstance(node, ast.If | ast.Try):
            pending += [*node.body, *node.orelse, *getattr(node, "finalbody", [])]
            pending += [stmt for handler in getattr(node, "handlers", []) for stmt in handler.body]
    return names


@pytest.mark.parametrize(
    "document", [ROOT / "CLAUDE.md", ROOT / "docs" / "ARCHITECTURE.md"], ids=lambda p: p.name
)
def test_every_module_reference_names_what_the_module_defines(document):
    """A module-qualified name is where a reader goes to look, so it must be there.

    The decision log is left out: each decision records the names of its day.
    """
    text = document.read_text()
    log = text.find("\n## Decision log\n")
    if log != -1:
        text = text[:log] + text[text.index("\n## ", log + 1) :]
    modules = {p.stem for p in SRC.glob("*.py")}

    stale = [
        f"{module}.{name}"
        for module, name in MODULE_REFERENCE.findall(text)
        if module in modules and name != "py" and name not in _defined(module)
    ]

    assert stale == []
