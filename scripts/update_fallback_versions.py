#!/usr/bin/env python3
"""Refresh the bundled fallback Python versions from endoflife.date.

Run by .github/workflows/update-fallback-versions.yml every 31 October, and
by hand with:

    uv run python scripts/update_fallback_versions.py

The list is resolved through testudos itself, so "supported" means exactly
what a run means by it: not past end of life, and stable -- a bundled list
must never push an unreleased Python into somebody's test matrix. When it
differs from ``FALLBACK_VERSIONS``, every place the list is recorded is
rewritten, and an entry is added under ``## [Unreleased]`` in CHANGELOG.md.
It ships with the next release, which can be cut as soon as the PR merges.

A list that did not come from the API is never written. The resolver falls
back to a cache, and then to the bundled list itself, rather than fail a run;
for this script that would mean writing a guess into the source, so an
unreachable or unparseable API fails the job instead.

When ``GITHUB_OUTPUT`` is set, the outcome is written there for the
workflow: ``changed``, and when it is true, ``versions``, ``added`` and
``removed``.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path

from release import CHANGELOG, add_unreleased

ROOT = Path(__file__).resolve().parent.parent
VERSIONS_PY = ROOT / "src" / "testudos" / "versions.py"
CLAUDE_MD = ROOT / "CLAUDE.md"

_FALLBACK_LINE = re.compile(r"^FALLBACK_VERSIONS = (\[.*\])$", re.MULTILINE)
_CLAUDE_LINE = re.compile(r"^(- Fallback versions `)(\[.*?\])(`)", re.MULTILINE)


def _sub_once(
    pattern: re.Pattern[str], replacement: Callable[[re.Match[str]], str], text: str, what: str
) -> str:
    """Replace exactly one match, or fail loudly: a silent no-op is a stale file.

    The replacement is a function, so nothing in it is read as a backreference.
    """
    new, count = pattern.subn(replacement, text)
    if count != 1:
        raise ValueError(f"Expected exactly one {what}, found {count}")
    return new


def render(versions: list[str]) -> str:
    """The list as it is written in the source: ["3.11", "3.12"]."""
    return json.dumps(versions)


def current_fallback(versions_py: str) -> list[str]:
    """The ``FALLBACK_VERSIONS`` list as versions.py currently declares it."""
    match = _FALLBACK_LINE.search(versions_py)
    if match is None:
        raise ValueError("FALLBACK_VERSIONS not found in versions.py")
    value = ast.literal_eval(match.group(1))
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"FALLBACK_VERSIONS is not a list of strings: {value!r}")
    return value


def replace_fallback(versions_py: str, versions: list[str]) -> str:
    """versions.py with ``FALLBACK_VERSIONS`` set to ``versions``."""
    line = f"FALLBACK_VERSIONS = {render(versions)}"
    return _sub_once(_FALLBACK_LINE, lambda _: line, versions_py, "FALLBACK_VERSIONS")


def replace_claude_md(claude_md: str, versions: list[str]) -> str:
    """CLAUDE.md with its copy of the fallback list updated."""
    return _sub_once(
        _CLAUDE_LINE,
        lambda m: f"{m.group(1)}{render(versions)}{m.group(3)}",
        claude_md,
        "fallback list in CLAUDE.md",
    )


def changelog_bullet(old: list[str], new: list[str]) -> str:
    """The CHANGELOG entry describing the change from ``old`` to ``new``."""
    added = [v for v in new if v not in old]
    removed = [v for v in old if v not in new]
    details = []
    if added:
        details.append(f"adds {', '.join(added)}")
    if removed:
        details.append(f"drops {', '.join(removed)}")
    reason = f" ({'; '.join(details)})" if details else ""
    return textwrap.fill(
        f"- The bundled fallback Python versions are now `{render(new)}`{reason}: "
        "the stable cycles endoflife.date supports today. Updated by the yearly "
        "`update-fallback-versions` workflow.",
        width=78,
        subsequent_indent="  ",
        break_on_hyphens=False,
    )


def supported_stable_versions() -> list[str]:
    """The stable cycles endoflife.date supports today, oldest first.

    Raises:
        RuntimeError: If the answer did not come from the API
    """
    from testudos.versions import VersionSource, get_supported_versions_with_source

    resolution = get_supported_versions_with_source(use_cache=False)
    if resolution.source is not VersionSource.API:
        raise RuntimeError(
            f"endoflife.date did not answer (resolved from {resolution.source.value}); "
            "refusing to write a fallback list that is not the API's"
        )
    stable = [v.cycle for v in resolution.versions if not v.prerelease]
    if not stable:
        raise RuntimeError("endoflife.date reports no supported stable Python cycle")
    return stable


def _write_outputs(outputs: dict[str, str]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a") as f:
        for key, value in outputs.items():
            f.write(f"{key}={value}\n")


def main() -> int:
    versions_py = VERSIONS_PY.read_text()
    old = current_fallback(versions_py)
    try:
        new = supported_stable_versions()
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    if new == old:
        print(f"FALLBACK_VERSIONS is up to date: {render(old)}")
        _write_outputs({"changed": "false"})
        return 0

    # Every edit is computed before anything is written, so a file that is
    # not shaped as expected stops the run with the tree untouched.
    edits = {
        VERSIONS_PY: replace_fallback(versions_py, new),
        CLAUDE_MD: replace_claude_md(CLAUDE_MD.read_text(), new),
        CHANGELOG: add_unreleased(CHANGELOG.read_text(), "Changed", changelog_bullet(old, new)),
    }
    for path, text in edits.items():
        path.write_text(text)

    print(f"FALLBACK_VERSIONS: {render(old)} -> {render(new)}")
    _write_outputs(
        {
            "changed": "true",
            "versions": ", ".join(new),
            "added": ", ".join(v for v in new if v not in old) or "none",
            "removed": ", ".join(v for v in old if v not in new) or "none",
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
