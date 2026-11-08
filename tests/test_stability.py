"""The stable surface only grows, except through a breaking release (#309).

docs/STABILITY.md names what callers can build on: commands and their
options, environment variables, `[tool.testudos]` keys, exit codes and the JSON
schema.
`tests/stable_surface.json` records it. Anything added is fine; anything
missing from the record fails here, so a removal is a decision -- announced
under `### Breaking` in the CHANGELOG -- not an accident.

After adding to the surface, refresh the record:

    uv run python tests/test_stability.py --write
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECORD = Path(__file__).with_name("stable_surface.json")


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
    return {
        "commands": commands,
        "environment": sorted(set(re.findall(r"TESTUDOS_[A-Z_]+[A-Z]", source))),
        "config_keys": sorted(CONFIG_SCHEMA),
        "exit_codes": {
            name: getattr(cli_common, name) for name in dir(cli_common) if name.startswith("EXIT_")
        },
        "json_schema": SCHEMA_VERSION,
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
        + ". Say so under ### Breaking in the CHANGELOG, then refresh tests/stable_surface.json"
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
