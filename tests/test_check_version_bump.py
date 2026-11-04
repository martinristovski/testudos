"""Tests for scripts/check_version_bump.py: which changes need a release."""

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_version_bump.py"

_spec = importlib.util.spec_from_file_location("check_version_bump", SCRIPT)
assert _spec is not None and _spec.loader is not None
check = importlib.util.module_from_spec(_spec)
sys.modules["check_version_bump"] = check
_spec.loader.exec_module(check)


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (["uv.lock"], True),
        (["uv.lock", "src/testudos/cli.py"], False),
        (["pyproject.toml", "uv.lock"], False),
        (["src/testudos/cli.py"], False),
        ([], False),
        (None, False),
    ],
    ids=["lock-only", "lock-and-code", "lock-and-pyproject", "code", "nothing", "unknown"],
)
def test_only_a_lock_change_releases_nothing(changed, expected):
    assert check.releases_nothing(changed) is expected


def test_a_lock_only_change_passes_without_a_bump(monkeypatch, capsys):
    monkeypatch.setattr(check, "get_current_version", lambda: "1.0.0")
    monkeypatch.setattr(check, "get_main_version", lambda: "1.0.0")
    monkeypatch.setattr(check, "changed_files", lambda: ["uv.lock"])

    assert check.main() == 0
    assert "Only uv.lock changed" in capsys.readouterr().out


def test_a_code_change_still_needs_a_bump(monkeypatch):
    monkeypatch.setattr(check, "get_current_version", lambda: "1.0.0")
    monkeypatch.setattr(check, "get_main_version", lambda: "1.0.0")
    monkeypatch.setattr(check, "changed_files", lambda: ["src/testudos/cli.py"])

    assert check.main() == 1
