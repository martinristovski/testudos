#!/usr/bin/env python3
"""Cut a release: move ``## [Unreleased]`` under a version, and bump to it.

Ordinary pull requests add to ``## [Unreleased]`` in CHANGELOG.md and leave
the version alone; merging one publishes nothing. A release is the pull
request this script prepares:

    just release 0.72.0

It sets the version in pyproject.toml and uv.lock, and files what
``## [Unreleased]`` holds under ``## [0.72.0] - <today>``, leaving an empty
``## [Unreleased]`` above it for the next change. Merging that pull request
is the release: release.yml tags any version that has no tag yet, and
publishes it.

The CHANGELOG and version helpers here are shared by check_changelog.py and
update_fallback_versions.py, so the three agree on what the file looks like.
"""

from __future__ import annotations

import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"
UV_LOCK = ROOT / "uv.lock"
CHANGELOG = ROOT / "CHANGELOG.md"

UNRELEASED = "## [Unreleased]"
_PROJECT_VERSION = re.compile(r'^version = "([^"]+)"$', re.MULTILINE)
_PLAIN_VERSION = re.compile(r"\d+\.\d+\.\d+")


def project_version(pyproject: str) -> str:
    """The ``[project]`` version: the first ``version = "..."`` line."""
    match = _PROJECT_VERSION.search(pyproject)
    if match is None:
        raise ValueError("No version found in pyproject.toml")
    return match.group(1)


def replace_project_version(pyproject: str, old: str, new: str) -> str:
    """pyproject.toml with its ``[project]`` version changed from ``old`` to ``new``."""
    line = f'version = "{old}"'
    if pyproject.count(f"\n{line}\n") != 1:
        raise ValueError(f"Expected exactly one {line!r} in pyproject.toml")
    return pyproject.replace(f"\n{line}\n", f'\nversion = "{new}"\n', 1)


def replace_lock_version(uv_lock: str, old: str, new: str) -> str:
    """uv.lock with testudos' own entry moved to ``new``.

    Edited rather than regenerated with ``uv lock``, which would also be free
    to re-resolve everything else and turn a release into a dependency update.
    """
    entry = f'name = "testudos"\nversion = "{old}"'
    if uv_lock.count(entry) != 1:
        raise ValueError(f"Expected exactly one testudos {old} entry in uv.lock")
    return uv_lock.replace(entry, f'name = "testudos"\nversion = "{new}"', 1)


_UNRELEASED_HEADING = re.compile(r"^## \[Unreleased\][^\n]*\n", re.MULTILINE)
_NEXT_HEADING = re.compile(r"^## \[", re.MULTILINE)


def _section_bounds(changelog: str, heading: re.Pattern[str]) -> tuple[int, int] | None:
    """Where the body under ``heading`` starts and ends: up to the next ``## [``."""
    match = heading.search(changelog)
    if match is None:
        return None
    following = _NEXT_HEADING.search(changelog, match.end())
    return match.end(), following.start() if following else len(changelog)


def _unreleased_bounds(changelog: str) -> tuple[int, int]:
    bounds = _section_bounds(changelog, _UNRELEASED_HEADING)
    if bounds is None:
        raise ValueError(f"No {UNRELEASED!r} heading in CHANGELOG.md")
    return bounds


def unreleased(changelog: str) -> str:
    """What ``## [Unreleased]`` holds, stripped: empty when nothing is waiting."""
    start, end = _unreleased_bounds(changelog)
    return changelog[start:end].strip()


def release_notes(changelog: str, version: str) -> str | None:
    """What ``## [version]`` holds, stripped, or None without that heading."""
    heading = re.compile(rf"^## \[{re.escape(version)}\][^\n]*\n", re.MULTILINE)
    bounds = _section_bounds(changelog, heading)
    return None if bounds is None else changelog[bounds[0] : bounds[1]].strip()


def entries(section: str) -> set[str]:
    """The first line of each entry in a section: what identifies it."""
    return {line.strip() for line in section.splitlines() if line.startswith("- ")}


def add_unreleased(changelog: str, section: str, bullet: str) -> str:
    """CHANGELOG.md with ``bullet`` added under ``### section`` in ``## [Unreleased]``."""
    start, end = _unreleased_bounds(changelog)
    lines = changelog[start:end].strip("\n").splitlines()
    heading = f"### {section}"
    if heading in lines:
        index = lines.index(heading) + 1
        lines[index:index] = bullet.splitlines()
    else:
        lines += ([""] if lines else []) + [heading, *bullet.splitlines()]
    body = "\n".join(lines)
    return f"{changelog[:start]}\n{body}\n\n{changelog[end:]}"


def cut_release(changelog: str, version: str, today: date) -> str:
    """CHANGELOG.md with ``## [Unreleased]``'s entries filed under ``version``."""
    start, end = _unreleased_bounds(changelog)
    body = changelog[start:end].strip()
    if not body:
        raise ValueError(f"{UNRELEASED} is empty: there is nothing to release")
    released = f"## [{version}] - {today.isoformat()}\n\n{body}\n\n"
    return f"{changelog[:start]}\n{released}{changelog[end:]}"


def main(argv: list[str]) -> int:
    if len(argv) != 1 or not _PLAIN_VERSION.fullmatch(argv[0]):
        print("usage: just release X.Y.Z", file=sys.stderr)
        return 2
    new = argv[0]

    from packaging.version import Version

    pyproject = PYPROJECT.read_text()
    old = project_version(pyproject)
    if Version(new) <= Version(old):
        print(f"error: {new} is not after the current version, {old}", file=sys.stderr)
        return 1

    # Computed before anything is written, so a file that is not shaped as
    # expected stops the release with the tree untouched.
    try:
        edits = {
            PYPROJECT: replace_project_version(pyproject, old, new),
            UV_LOCK: replace_lock_version(UV_LOCK.read_text(), old, new),
            CHANGELOG: cut_release(CHANGELOG.read_text(), new, date.today()),
        }
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    for path, text in edits.items():
        path.write_text(text)

    print(f"Release {old} -> {new}: pyproject.toml, uv.lock and CHANGELOG.md updated.")
    print("Read the CHANGELOG section, then commit and open the pull request;")
    print("merging it tags and publishes the release.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
