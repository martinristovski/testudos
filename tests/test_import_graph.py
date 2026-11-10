"""The module graph is a design property, so it is checked rather than assumed.

The runtime import graph is acyclic and layered, and that is worth more than
a diagram: a cycle is what turns a small change into an import-order puzzle,
and a core module reaching into the presentation layer is what makes the
library half unusable without the CLI half. Both are easy to break by
accident and invisible in review, so they are asserted here.
"""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "testudos"

# Modules that render for the CLI. Nothing below them should import them.
PRESENTATION = {"ui", "output", "cli", "multi_cli", "coverage_cli", "cli_common"}

# The two edges that do, and why. Each is a single function import, made so a
# core module can report something at the moment it happens rather than
# returning a value nobody reads. Listed rather than hidden: a new entry here
# should be a decision, and anything not listed fails.
KNOWN_PRESENTATION_EDGES = {
    ("versions", "ui"),  # a version matrix that had to fall back
    ("workspace", "ui"),  # a package name that would not parse, under --debug
}


def modules() -> list[str]:
    return sorted(p.stem for p in SRC.glob("*.py") if p.stem != "__init__")


def _imports(module: str) -> tuple[set[str], set[str]]:
    """This module's (runtime, TYPE_CHECKING-only) internal imports."""
    tree = ast.parse((SRC / f"{module}.py").read_text())
    guarded: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and getattr(node.test, "id", None) == "TYPE_CHECKING":
            for sub in ast.walk(node):
                guarded.add(id(sub))

    known = set(modules())
    runtime: set[str] = set()
    type_only: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if not node.module.startswith("testudos"):
            continue
        dep = node.module.split(".")[-1]
        if dep not in known or dep == module:
            continue
        (type_only if id(node) in guarded else runtime).add(dep)
    return runtime, type_only


@pytest.fixture(scope="module")
def graph() -> dict[str, set[str]]:
    return {m: _imports(m)[0] for m in modules()}


class TestTheRuntimeGraphIsAcyclic:
    """A cycle here is an import-order puzzle waiting to happen."""

    def test_no_module_can_reach_itself(self, graph):
        def cycle_from(start: str) -> list[str] | None:
            stack = [(start, [start])]
            while stack:
                node, path = stack.pop()
                for dep in sorted(graph.get(node, ())):
                    if dep == start:
                        return [*path, dep]
                    if dep not in path:
                        stack.append((dep, [*path, dep]))
            return None

        cycles = [c for m in graph if (c := cycle_from(m))]

        assert cycles == [], f"import cycle: {' -> '.join(cycles[0])}"


class TestTheCoreDoesNotImportThePresentationLayer:
    """The library half has to be usable without the CLI half."""

    def test_only_the_known_edges_exist(self, graph):
        found = {
            (module, dep)
            for module, deps in graph.items()
            if module not in PRESENTATION
            for dep in deps
            if dep in PRESENTATION
        }

        assert found == KNOWN_PRESENTATION_EDGES

    def test_the_leaves_import_nothing_internal(self, graph):
        """python_version and tools are the bottom of the graph."""
        assert graph["python_version"] == set()
        assert graph["tools"] == set()


class TestThePlanSitsWithItsConsumer:
    """Regression: RunPlan lived one layer above its only consumer.

    Every executor entry point takes a RunPlan, but RunPlan was defined in
    runner.py, which imports executor -- so executor imported it back under
    `if TYPE_CHECKING:`. There was no runtime cycle, but the guard was
    load-bearing rather than incidental, and the executor's own input
    contract sat above it.
    """

    def test_executor_no_longer_imports_runner_at_all(self):
        runtime, type_only = _imports("executor")

        assert "runner" not in runtime
        assert "runner" not in type_only

    def test_the_plan_is_defined_below_its_consumer(self):
        """The executor imports the plan, and nothing the plan needs sits above it."""
        assert "plan" in _imports("executor")[0]
        runtime, type_only = _imports("plan")
        assert not {"executor", "runner"} & (runtime | type_only)


def _defined(module: str) -> set[str]:
    """The names a module binds at top level itself, rather than imports."""
    names: set[str] = set()

    def visit(body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                names.add(node.name)
            elif isinstance(node, ast.Assign | ast.AnnAssign):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
            elif isinstance(node, ast.If):
                visit(node.body)
                visit(node.orelse)
            elif isinstance(node, ast.Try):
                visit(node.body)
                visit(node.orelse)
                visit(node.finalbody)
                for handler in node.handlers:
                    visit(handler.body)

    visit(ast.parse((SRC / f"{module}.py").read_text()).body)
    return names


class TestNamesAreImportedFromWhereTheyAreDefined:
    """No module re-exports another's names.

    Each import then names the module the code lives in, so the graph tested
    above is the real one, and a name bound in a module is one its own code
    uses -- where a test's patch on it takes effect. `__init__.py` gathers the
    public API, importing each name from its home.
    """

    def test_every_internal_import_names_the_defining_module(self):
        defined = {m: _defined(m) for m in modules()}
        files = [*SRC.glob("*.py"), *sorted((SRC.parent.parent / "tests").glob("*.py"))]
        misplaced = []
        for path in files:
            for node in ast.walk(ast.parse(path.read_text())):
                if not isinstance(node, ast.ImportFrom) or not node.module:
                    continue
                if not node.module.startswith("testudos."):
                    continue
                module = node.module.removeprefix("testudos.")
                misplaced += [
                    f"{path.name}:{node.lineno}: {alias.name} from {module}"
                    for alias in node.names
                    if alias.name not in defined[module]
                ]

        assert misplaced == []
