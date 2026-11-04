"""The stable surface only grows, except through a deprecation (#309).

docs/STABILITY.md names what callers can build on: commands and their
options, environment variables, `[tool.testudos]` keys, exit codes, the JSON
schema, and the reusable workflow's and the action's interface.
`tests/stable_surface.json` records it. Anything added is fine; anything
missing from the record fails here, so a removal is a decision made through
the deprecation policy, not an accident.

After adding to the surface, refresh the record:

    uv run python tests/test_stability.py --write
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECORD = Path(__file__).with_name("stable_surface.json")


def _yaml_keys(path: Path, section: str, indent: int) -> list[str]:
    """The keys directly under ``section:`` in a workflow or action file."""
    keys: list[str] = []
    inside = False
    for line in path.read_text().splitlines():
        stripped = line.lstrip(" ")
        depth = len(line) - len(stripped)
        if stripped == f"{section}:" and depth == indent - 2:
            inside = True
            continue
        if inside and stripped and depth <= indent - 2:
            break
        if inside and depth == indent and (match := re.match(r"([A-Za-z0-9_-]+):", stripped)):
            keys.append(match.group(1))
    return sorted(keys)


def current_surface() -> dict[str, object]:
    import typer.main

    from testudos import cli_common
    from testudos.cli import app
    from testudos.config import CONFIG_SCHEMA
    from testudos.output import SCHEMA_VERSION

    commands: dict[str, dict[str, list[str]]] = {}

    def walk(group: object, prefix: str) -> None:
        for name, sub in sorted(getattr(group, "commands", {}).items()):
            full = f"{prefix}{name}"
            if hasattr(sub, "commands"):
                walk(sub, f"{full} ")
                continue
            options = sorted(
                opt
                for param in sub.params
                for opt in [*param.opts, *getattr(param, "secondary_opts", [])]
                if opt.startswith("-")
            )
            commands[full] = {"options": options}

    root = typer.main.get_command(app)
    walk(root, "")
    commands["(global)"] = {
        "options": sorted(o for p in root.params for o in p.opts if not o.endswith("completion"))
    }

    source = "\n".join(p.read_text() for p in (ROOT / "src" / "testudos").glob("*.py"))
    workflow = ROOT / ".github" / "workflows" / "testudos.yml"
    action = ROOT / "action.yml"
    return {
        "commands": commands,
        "environment": sorted(set(re.findall(r"TESTUDOS_[A-Z_]+[A-Z]", source))),
        "config_keys": sorted(CONFIG_SCHEMA),
        "exit_codes": {
            name: getattr(cli_common, name) for name in dir(cli_common) if name.startswith("EXIT_")
        },
        "json_schema": SCHEMA_VERSION,
        "workflow": {
            "inputs": _yaml_keys(workflow, "inputs", 6),
            "secrets": _yaml_keys(workflow, "secrets", 6),
            "outputs": _yaml_keys(workflow, "outputs", 6),
        },
        "action": {"inputs": _yaml_keys(action, "inputs", 2)},
    }


def _missing(recorded: object, current: object, where: str) -> list[str]:
    """What the record has that the current surface lacks, as readable paths."""
    if isinstance(recorded, dict):
        assert isinstance(current, dict)
        return [
            item
            for key, value in recorded.items()
            for item in (
                [f"{where}{key}"]
                if key not in current
                else _missing(value, current[key], f"{where}{key} / ")
            )
        ]
    if isinstance(recorded, list):
        assert isinstance(current, list)
        return [f"{where}{item}" for item in recorded if item not in current]
    return [] if recorded == current else [f"{where}{recorded!r} is now {current!r}"]


def test_nothing_stable_has_gone():
    recorded = json.loads(RECORD.read_text())
    current = current_surface()
    current_schema = current.pop("json_schema")
    recorded_schema = recorded.pop("json_schema")

    missing = _missing(recorded, current, "")

    assert not missing, (
        "Removed from the stable surface (docs/STABILITY.md): "
        + "; ".join(missing)
        + ". Deprecate first; once it is removed, refresh tests/stable_surface.json"
    )
    assert current_schema >= recorded_schema, "the JSON schema version only goes up"


def test_the_record_is_current():
    """New surface is recorded, so the next removal of it is caught too."""
    recorded = json.loads(RECORD.read_text())
    assert current_surface() == recorded, (
        "Run `uv run python tests/test_stability.py --write` and commit the record"
    )


if __name__ == "__main__":
    if sys.argv[1:] != ["--write"]:
        sys.exit(__doc__)
    sys.path.insert(0, str(ROOT / "src"))
    RECORD.write_text(json.dumps(current_surface(), indent=2, sort_keys=True) + "\n")
    print(f"Wrote {RECORD.relative_to(ROOT)}")
