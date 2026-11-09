#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "packaging>=24.0",
# ]
# ///
"""Check a pull request's CHANGELOG.md against what it changes.

Two kinds of pull request, told apart by the version in pyproject.toml:

- An ordinary change leaves the version alone and adds its entry under
  ``## [Unreleased]``. Merging it publishes nothing.
- A release raises the version (``just release X.Y.Z``) and files every
  entry under ``## [X.Y.Z]``, leaving ``## [Unreleased]`` empty, so nothing
  ships without its notes. Merging it is the release.

A change to ``uv.lock`` alone needs neither: the lock is not in the wheel's
metadata, so it changes nothing a release would install. That is Dependabot's
weekly lock update.

Usage:
    uv run scripts/check_changelog.py
"""

from __future__ import annotations

import subprocess
import sys
import tomllib

from packaging.version import Version
from release import project_version, unreleased

# Files a change to which alone releases nothing.
RELEASES_NOTHING = frozenset({"uv.lock"})


def _git(*args: str) -> str | None:
    """git's stdout, or None if git fails (no main to compare with)."""
    result = subprocess.run(["git", *args], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else None


def changed_files() -> list[str] | None:
    """The files changed since this branch left main, or None if git cannot say."""
    out = _git("diff", "--name-only", "origin/main...HEAD")
    return None if out is None else [name for name in out.split("\n") if name]


def releases_nothing(changed: list[str] | None) -> bool:
    """Whether the change touches only files that do not reach a release."""
    return bool(changed) and set(changed or []) <= RELEASES_NOTHING


def problems(
    *,
    version: str,
    main_version: str,
    changelog: str,
    main_changelog: str,
) -> list[str]:
    """What is wrong with a pull request's version and CHANGELOG, if anything."""
    if Version(version) < Version(main_version):
        return [f"The version went backwards: {main_version} -> {version}"]
    try:
        waiting = unreleased(changelog)
    except ValueError as e:
        return [str(e)]

    if Version(version) > Version(main_version):
        found = []
        if f"## [{version}]" not in changelog:
            found.append(f"A release to {version} needs a '## [{version}]' section in CHANGELOG.md")
        if waiting:
            found.append(
                f"'## [Unreleased]' still has entries; a release files them under "
                f"'## [{version}]' (just release {version} does)"
            )
        return found

    try:
        before = unreleased(main_changelog)
    except ValueError:
        before = ""
    if waiting == before:
        return [
            "Add an entry under '## [Unreleased]' in CHANGELOG.md saying what this "
            "change does for someone using testudos"
        ]
    return []


def main() -> int:
    with open("pyproject.toml", "rb") as f:
        version = tomllib.load(f)["project"]["version"]
    main_pyproject = _git("show", "origin/main:pyproject.toml")
    if main_pyproject is None:
        print("No origin/main to compare with; nothing to check")
        return 0
    main_version = project_version(main_pyproject)

    if releases_nothing(changed_files()):
        print("✓ Only uv.lock changed: nothing reaches a release, so no CHANGELOG entry is needed")
        return 0

    with open("CHANGELOG.md") as f:
        changelog = f.read()
    found = problems(
        version=version,
        main_version=main_version,
        changelog=changelog,
        main_changelog=_git("show", "origin/main:CHANGELOG.md") or "",
    )
    if found:
        print("❌ CHANGELOG check failed:\n")
        for problem in found:
            print(f"   • {problem}")
        return 1
    if version != main_version:
        print(f"✓ Release {main_version} -> {version}, its notes filed under '## [{version}]'")
    else:
        print("✓ Added to '## [Unreleased]'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
