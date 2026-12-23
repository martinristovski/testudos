"""What a change since a git ref reaches, for ``--changed-since``.

``change_impact()`` splits a run's packages into the ones a change affects and
the rest. A changed file affects the package that owns it and every package
nested in that one; then every package that depends on an affected one is
affected too, read from each package's pyproject.toml.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from testudos.config import (
    ConfigValidationError,
    change_rules,
    find_workspace_root,
    read_toml,
    toml_strings,
    toml_table,
)
from testudos.coverage import STATE_DIR
from testudos.workspace import GIT_TIMEOUT, git_package_dirs, glob_regex, matches_any


class ChangeDetectionError(ValueError):
    """``--changed-since`` could not work out what changed."""


class _IncomparableRefError(Exception):
    """The ref exists in no form this checkout can compare HEAD against."""


# What GitHub reports as `github.event.before` for a push that creates a branch.
_NULL_SHA = re.compile(r"0{40}|0{64}")


def _git(root: Path, *args: str) -> str:
    """What a git command prints, decoded as file names are: undecodable bytes survive."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=True,
        )
    except FileNotFoundError as e:
        raise ChangeDetectionError("--changed-since needs git, which was not found") from e
    except subprocess.CalledProcessError as e:
        raise ChangeDetectionError(
            f"git {' '.join(args)} failed: {os.fsdecode(e.stderr or b'').strip() or e}"
        ) from e
    except subprocess.TimeoutExpired as e:
        raise ChangeDetectionError(f"git {' '.join(args)} timed out") from e
    return os.fsdecode(completed.stdout)


def _printable(name: str) -> str:
    """A path to show in a reason, its unprintable characters escaped.

    A file name can hold a newline, which would start a line of its own in a
    CI log (a GitHub workflow command, from a pull request's file name), and
    bytes that do not decode, which no terminal takes.
    """
    return "".join(
        c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in name
    )


def _changed_files(root: Path, ref: str) -> list[Path]:
    """The files that differ from where the branch left ``ref``.

    Against the merge base, as a pull request's diff is, so commits that
    landed on ``ref`` since the branch was cut do not count as this branch's
    changes. Uncommitted and untracked files count: locally they are the
    change being tested. A rename is listed as both of its paths
    (``--no-renames``): the package a file left has lost it.

    Raises:
        _IncomparableRefError: When there is no merge base with ``ref`` to diff
            against: the null commit, a ref this checkout does not have, or
            unrelated history
    """
    if _NULL_SHA.fullmatch(ref):
        raise _IncomparableRefError(
            f"{ref} is the null commit, which a push creating a branch reports"
        )
    try:
        base = _git(root, "merge-base", ref, "HEAD").strip()
    except ChangeDetectionError as e:
        raise _IncomparableRefError(str(e)) from e
    # -z: the names as they are, not quoted (see workspace.git_package_dirs()).
    names = _git(root, "diff", "-z", "--name-only", "--no-renames", base).split("\0")
    names += _git(root, "ls-files", "-z", "--others", "--exclude-standard").split("\0")
    # testudos' own output is never a change to a package, whether or not git
    # ignores the .testudos/ it is in.
    return [(root / name).resolve() for name in names if name and STATE_DIR not in name.split("/")]


def _rules(root: Path) -> dict[str, list[re.Pattern[str]]]:
    """``[tool.testudos.changed-since]`` from the repository root's pyproject.toml."""
    testudos = toml_table(read_toml(root / "pyproject.toml"), "tool", "testudos")
    try:
        # As written, not walked: change_rules() refuses one of the wrong shape.
        rules = change_rules(testudos.get("changed-since", {}))
    except ConfigValidationError as e:
        raise ChangeDetectionError(f"{root / 'pyproject.toml'}: {e}") from e
    return {key: [glob_regex(p) for p in patterns] for key, patterns in rules.items()}


@dataclass
class _Dependencies:
    """What one package depends on: requirement names, and local paths."""

    names: set[str] = field(default_factory=set)
    paths: set[Path] = field(default_factory=set)


def _add_requirement(deps: _Dependencies, line: str, base: Path) -> None:
    """One PEP 508 requirement, or a path to a local package."""
    try:
        deps.names.add(canonicalize_name(Requirement(line).name))
    except InvalidRequirement:
        if line.startswith((".", "/", "~")) or line.startswith("file:"):
            deps.paths.add((base / line.removeprefix("file:")).expanduser().resolve())


def _read_requirements_file(deps: _Dependencies, path: Path, seen: set[Path]) -> bool:
    """A requirements file, following ``-r``; False if one cannot be read."""
    path = path.resolve()
    if path in seen:
        return True
    seen.add(path)
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return False
    for raw in lines:
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        option, _, value = line.partition(" ")
        if option in ("-r", "--requirement"):
            if not _read_requirements_file(deps, path.parent / value.strip(), seen):
                return False
        elif option in ("-e", "--editable"):
            _add_requirement(deps, value.strip(), path.parent)
        elif not line.startswith("-"):
            _add_requirement(deps, line, path.parent)
    return True


def _setuptools_dynamic(deps: _Dependencies, package: Path, dynamic: Mapping[str, object]) -> bool:
    """Requirement files ``[tool.setuptools.dynamic]`` names; False if any is unreadable."""
    tables = [toml_table(dynamic, "dependencies")]
    tables += [toml_table(t) for t in toml_table(dynamic, "optional-dependencies").values()]
    files: list[str] = []
    for table in tables:
        value = table.get("file")
        files += [value] if isinstance(value, str) else toml_strings(value)
    if not files:
        return False
    return all(_read_requirements_file(deps, package / name, set()) for name in files)


def _add_local_paths(deps: _Dependencies, package: Path, spec: object) -> None:
    """The local ``path`` of a dependency's source, or of each source in a list.

    uv and Poetry both take a list of sources for one dependency, each with
    a marker, as well as a single table.
    """
    for entry in spec if isinstance(spec, list) else [spec]:
        local = toml_table(entry).get("path")
        if isinstance(local, str):
            deps.paths.add((package / local).resolve())


def _poetry_dependencies(deps: _Dependencies, package: Path, poetry: Mapping[str, object]) -> bool:
    """Poetry's dependency tables; False if it has none."""
    tables = [poetry.get("dependencies"), poetry.get("dev-dependencies")]
    tables += [
        toml_table(group).get("dependencies") for group in toml_table(poetry, "group").values()
    ]
    found = False
    for table in tables:
        if not isinstance(table, dict):
            continue
        found = True
        for name, spec in table.items():
            if name.lower() == "python":
                continue
            deps.names.add(canonicalize_name(name))
            _add_local_paths(deps, package, spec)
    return found


def _dependencies(package: Path, pyproject: Mapping[str, object]) -> _Dependencies | None:
    """What a package depends on, or None when that cannot be read.

    PEP 621 tables and dependency groups, ``[tool.uv.sources]``, Poetry's own
    tables, and the requirement files setuptools reads for dynamic
    dependencies. Dependencies declared ``dynamic`` with nothing readable
    behind them -- a ``setup.py`` that computes them -- are unknown, and an
    unknown dependency could be any package.
    """
    deps = _Dependencies()
    project = toml_table(pyproject, "project")
    tool = toml_table(pyproject, "tool")
    # Strings only: an {include-group = ...} entry in a group names none.
    requirements = toml_strings(project.get("dependencies"))
    for extra in toml_table(project, "optional-dependencies").values():
        requirements += toml_strings(extra)
    for group in toml_table(pyproject, "dependency-groups").values():
        requirements += toml_strings(group)
    for requirement in requirements:
        _add_requirement(deps, requirement, package)
    for name, source in toml_table(tool, "uv", "sources").items():
        deps.names.add(canonicalize_name(name))
        _add_local_paths(deps, package, source)

    # testudos' own: a local path in test-dependencies is installed into the
    # package's environments like any other dependency. The package's key
    # replaces the workspace root's, as it does in a run.
    own = toml_table(tool, "testudos")
    if "test-dependencies" not in own:
        workspace_root = find_workspace_root(package)
        if workspace_root is not None:
            inherited = read_toml(workspace_root / "pyproject.toml")
            own = toml_table(inherited, "tool", "testudos")
    for requirement in toml_strings(own.get("test-dependencies")):
        _add_requirement(deps, requirement, package)

    poetry = toml_table(tool, "poetry")
    has_poetry = _poetry_dependencies(deps, package, poetry)

    dynamic = set(toml_strings(project.get("dynamic")))
    if {"dependencies", "optional-dependencies"} & dynamic:
        setuptools = toml_table(tool, "setuptools", "dynamic")
        if not has_poetry and not _setuptools_dynamic(deps, package, setuptools):
            return None
    return deps


@dataclass
class ChangeImpact:
    """Which packages a change since a ref reaches, and why.

    Attributes:
        affected: The packages to test, in input order
        not_affected: The rest, in input order
        reasons: Why each affected package is affected, by package path: the
            changed file, or the package it depends on
        fallback: Why every package is affected without looking at the
            change, when the ref could not be compared against; None when the
            change was read
    """

    affected: list[Path]
    not_affected: list[Path]
    reasons: dict[Path, str] = field(default_factory=dict)
    fallback: str | None = None


def change_impact(paths: list[Path], ref: str, requirements: Sequence[str] = ()) -> ChangeImpact:
    """Split packages into those a change since ``ref`` affects, and the rest.

    A changed file affects the deepest package containing it, and every
    package nested inside that one: a file a package owns but none of its
    nested packages does -- a workspace root's ``uv.lock`` or ``conftest.py``
    -- can reach anything beneath it. A change outside every package (CI
    itself, shared configuration) affects all of them. Then every package
    that depends on an affected one, directly or through others, is affected
    too: a change to a shared library tests its consumers. Dependencies are
    followed through every package in the repository, the ones this run does
    not test included: with ``core <- mid <- app`` and ``mid`` left out, a
    change to ``core`` still reaches ``app``.

    ``[tool.testudos.changed-since]`` in the repository root's pyproject.toml
    refines that: files matching an ``ignore`` glob affect nothing, and files
    matching a ``global`` glob affect every package.

    A ref HEAD cannot be compared against -- the null commit GitHub reports
    for a push that creates a branch, a commit a force-push left behind, a
    ref missing from a shallow clone -- affects every package, and
    ``fallback`` says why: testing everything is the answer that cannot miss
    a change.

    Args:
        paths: The packages, as resolved directories
        ref: The git ref the change is measured from, e.g. ``origin/main``
        requirements: Requirements the run adds to every package (``--with``)

    Returns:
        The affected packages, the unaffected ones, and the reasons

    Raises:
        ChangeDetectionError: If git is missing, this is not a repository, or
            the rules are malformed
    """
    if not paths:
        return ChangeImpact([], [])
    packages = sorted((p.resolve() for p in paths), key=lambda p: len(p.parts), reverse=True)
    root = Path(_git(paths[0], "rev-parse", "--show-toplevel").removesuffix("\n")).resolve()
    rules = _rules(root)
    try:
        files = _changed_files(root, ref)
    except _IncomparableRefError as e:
        fallback = (
            f"Cannot compare against {ref}, so every package is tested: {e}. "
            "If the clone is shallow, fetch the history (actions/checkout with fetch-depth: 0)"
        )
        reason = f"cannot compare against {ref}"
        return ChangeImpact(list(paths), [], {p.resolve(): reason for p in paths}, fallback)

    def label(path: Path) -> str:
        return path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)

    reasons: dict[Path, str] = {}
    for changed in files:
        relative = label(changed)
        if matches_any(rules["ignore"], relative):
            continue
        owner = next((p for p in packages if changed.is_relative_to(p)), None)
        shown = _printable(relative)
        if owner is None or matches_any(rules["global"], relative):
            why = "matches a changed-since global rule" if owner else "outside every package"
            reason = f"{shown} changed ({why})"
            return ChangeImpact(list(paths), [], {p.resolve(): reason for p in paths})
        reasons.setdefault(owner, f"{shown} changed")
        for nested in packages:
            if nested != owner and nested.is_relative_to(owner):
                reasons.setdefault(
                    nested,
                    f"{shown} changed in {_printable(label(owner)) or '.'}, which contains it",
                )

    # Package name -> path, and what each package depends on, over every
    # package in the repository: an edge through a package this run leaves
    # out (--exclude, a --package subset) still joins the ones on either side.
    # Which package a changed file belongs to is decided among the tested
    # ones alone, above, so a change inside one left out tests everything.
    known = dict.fromkeys(packages)
    known.update(dict.fromkeys(git_package_dirs(root) or []))
    data = {p: read_toml(p / "pyproject.toml") for p in known}
    # A name can be declared twice (an example or a fixture named after the
    # real package), and which one a requirement means is not knowable here:
    # depending on the name is depending on each.
    by_name: dict[str, set[Path]] = {}
    names: dict[Path, str] = {}
    for path, pyproject in data.items():
        name = toml_table(pyproject, "project").get("name") or toml_table(
            pyproject, "tool", "poetry"
        ).get("name")
        if isinstance(name, str):
            by_name.setdefault(canonicalize_name(name), set()).add(path)
            names[path] = name
    tested = set(packages)
    depends_on: dict[Path, set[Path]] = {}
    unknown: set[Path] = set()
    for path, pyproject in data.items():
        deps = _dependencies(path, pyproject)
        if deps is None:
            unknown.add(path)
            depends_on[path] = set(known) - {path}
            continue
        if path in tested:
            for requirement in requirements:
                _add_requirement(deps, requirement, path)
        named = {p for n in deps.names for p in by_name.get(n, ())}
        depends_on[path] = (named | (deps.paths & known.keys())) - {path}

    grew = True
    while grew:
        grew = False
        for path, dependencies in depends_on.items():
            if path in reasons:
                continue
            reached = sorted(dependencies & reasons.keys())
            if reached:
                which = names.get(reached[0], _printable(label(reached[0])))
                reasons[path] = (
                    f"its dependencies are dynamic, so it is assumed to depend on {which}"
                    if path in unknown
                    else f"depends on {which}"
                )
                grew = True

    return ChangeImpact(
        [p for p in paths if p.resolve() in reasons],
        [p for p in paths if p.resolve() not in reasons],
        {p.resolve(): reasons[p.resolve()] for p in paths if p.resolve() in reasons},
    )
