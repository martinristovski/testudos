#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "packaging>=24.0",
# ]
# ///
"""Check a pull request's CHANGELOG.md against what it changes.

Two kinds of pull request, told apart by the version in pyproject.toml, both
compared with where the branch left main (the merge base), not main's tip:
main moves while a branch is open.

- An ordinary change leaves the version alone and adds an entry under
  ``## [Unreleased]``, keeping every entry already there. Merging it
  publishes nothing.
- A release raises the version (``just release X.Y.Z``) and files every
  waiting entry under ``## [X.Y.Z]``, leaving ``## [Unreleased]`` empty, so
  nothing ships without its notes. Merging it is the release.

A change confined to files outside the release needs neither: nothing in it
reaches someone using testudos, so there is nothing to tell them. That is
``uv.lock`` (not in the wheel's metadata, so it changes nothing a release would
install -- Dependabot's weekly lock update), the suite, the maintainer scripts,
the design reference and the files that shape only a working copy. CI, the
README and docs/STABILITY.md are not among them: a workflow can change what
gets published, and the other two are what users read.

Usage:
    uv run scripts/check_changelog.py
"""

from __future__ import annotations

import subprocess
import sys

from packaging.version import Version
from release import entries, project_version, release_notes, unreleased

# Paths a change can touch and still release nothing; one ending in "/" is a
# directory and covers everything under it.
RELEASES_NOTHING = (
    "uv.lock",
    ".gitignore",
    "CLAUDE.md",
    "justfile",
    "docs/ARCHITECTURE.md",
    "scripts/",
    "tests/",
)


def _git(*args: str) -> str | None:
    """git's stdout, or None if git fails (no main to compare with)."""
    result = subprocess.run(["git", *args], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else None


def changed_files() -> list[str] | None:
    """The files changed since this branch left main, or None if git cannot say."""
    out = _git("diff", "--name-only", "origin/main...HEAD")
    return None if out is None else [name for name in out.split("\n") if name]


def _outside_release(path: str) -> bool:
    return any(
        path.startswith(entry) if entry.endswith("/") else path == entry
        for entry in RELEASES_NOTHING
    )


def releases_nothing(changed: list[str] | None) -> bool:
    """Whether the change touches only files that do not reach a release."""
    return bool(changed) and all(_outside_release(path) for path in changed or [])


def problems(
    *,
    version: str,
    base_version: str,
    changelog: str,
    base_changelog: str,
) -> list[str]:
    """What is wrong with a pull request's version and CHANGELOG, if anything.

    ``base_*`` are the files where the branch left main.
    """
    if Version(version) < Version(base_version):
        return [f"The version went backwards: {base_version} -> {version}"]
    try:
        waiting = unreleased(changelog)
    except ValueError as e:
        return [str(e)]
    try:
        before = entries(unreleased(base_changelog))
    except ValueError:
        before = set()

    if Version(version) > Version(base_version):
        notes = release_notes(changelog, version)
        if not notes:
            return [f"A release to {version} needs its notes under a '## [{version}]' heading"]
        found = []
        if waiting:
            found.append(
                f"'## [Unreleased]' still has entries; a release files them under "
                f"'## [{version}]' (just release {version} does)"
            )
        if missing := before - entries(notes):
            found.append(
                f"Entries waiting on main are not under '## [{version}]': {sorted(missing)}"
            )
        return found

    after = entries(waiting)
    if removed := before - after:
        return [
            f"This removes entries other changes left under '## [Unreleased]': {sorted(removed)}"
        ]
    if not after - before:
        return [
            "Add an entry under '## [Unreleased]' in CHANGELOG.md saying what this "
            "change does for someone using testudos"
        ]
    return []


def main() -> int:
    base = (_git("merge-base", "origin/main", "HEAD") or "").strip()
    base_pyproject = _git("show", f"{base}:pyproject.toml") if base else None
    if base_pyproject is None:
        print(
            "❌ Cannot find where this branch left origin/main: fetch it "
            "(git fetch origin main) and run the check again"
        )
        return 1

    if releases_nothing(changed_files()):
        print("✓ Nothing changed reaches a release, so no CHANGELOG entry is needed")
        return 0

    with open("pyproject.toml") as f:
        version = project_version(f.read())
    base_version = project_version(base_pyproject)
    with open("CHANGELOG.md") as f:
        changelog = f.read()
    found = problems(
        version=version,
        base_version=base_version,
        changelog=changelog,
        base_changelog=_git("show", f"{base}:CHANGELOG.md") or "",
    )
    if found:
        print("❌ CHANGELOG check failed:\n")
        for problem in found:
            print(f"   • {problem}")
        return 1
    if version != base_version:
        print(f"✓ Release {base_version} -> {version}, its notes filed under '## [{version}]'")
    else:
        print("✓ Added to '## [Unreleased]'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
