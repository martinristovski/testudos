"""Workspace and multi-package support for testudos.

This module provides data structures and utilities for testing multiple
packages in a workspace or monorepo setup.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from testudos.config import (
    ConfigValidationError,
    change_rules,
    find_workspace_root,
    load_toml,
    read_toml,
    workspace_table,
)
from testudos.coverage import STATE_DIR
from testudos.python_version import version_sort_key
from testudos.ui import print_debug

if TYPE_CHECKING:
    from testudos.executor import TestResult


def _declares_a_package(pyproject_path: Path) -> bool:
    """Whether a pyproject.toml describes a package rather than just settings.

    A repository root often carries a pyproject.toml holding only tool
    configuration -- ruff, pytest, testudos itself -- with the real packages
    underneath. A ``[project]`` or ``[tool.poetry]`` table is what makes it a
    package in its own right and therefore something to test, and so is a
    ``[build-system]`` beside a ``setup.py`` or ``setup.cfg``: a project
    whose metadata is in one of those has nothing else in the file. A
    ``[build-system]`` on its own is not: a workspace root can have one and
    declare no package.

    Args:
        pyproject_path: The file to read

    Returns:
        True when the file declares a package; False for anything
        unreadable, which is the same answer as "not a package" here
    """
    data = read_toml(pyproject_path)
    tool = data.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    legacy = bool(data.get("build-system")) and any(
        (pyproject_path.parent / name).is_file() for name in ("setup.py", "setup.cfg")
    )
    return bool(data.get("project")) or bool(poetry) or legacy


@dataclass
class PackageSpec:
    """Specification for a single package in a workspace.

    Attributes:
        path: Absolute path to the package directory
        name: Display name for the package (derived from pyproject.toml or path)
    """

    path: Path
    name: str | None = None

    def __post_init__(self) -> None:
        """Ensure path is absolute and derive name if not provided."""
        self.path = self.path.resolve()
        if self.name is None:
            self.name = self._derive_name()

    def _derive_name(self) -> str:
        """Derive package name from pyproject.toml or directory name."""
        pyproject_path = self.path / "pyproject.toml"
        if pyproject_path.exists():
            try:
                data = load_toml(pyproject_path)
                # Try [project].name first (PEP 621)
                project_name = data.get("project", {}).get("name")
                if project_name:
                    return str(project_name)
                # Fallback to [tool.poetry].name for Poetry projects
                poetry_name = data.get("tool", {}).get("poetry", {}).get("name")
                if poetry_name:
                    return str(poetry_name)
            except Exception as e:  # noqa: BLE001 - a name is not worth failing over
                # The directory name below is a perfectly good fallback, so
                # this is not a failure -- but --debug can ask what happened.
                print_debug(f"Could not read a package name from {pyproject_path}: {e}")
        # Fallback to directory name
        return self.path.name

    @property
    def display_name(self) -> str:
        """Short name for display purposes."""
        return self.name or self.path.name

    @property
    def pyproject_path(self) -> Path:
        """Path to the package's pyproject.toml."""
        return self.path / "pyproject.toml"

    def has_pyproject(self) -> bool:
        """Check if the package has a pyproject.toml file."""
        return self.pyproject_path.exists()


@dataclass
class PackageResult:
    """Results for a single package across all Python versions.

    Attributes:
        package: The package specification
        results: Dictionary mapping version string to TestResult
        error: Why this package never ran, if it never ran. A package whose
            configuration cannot be loaded, or whose ``requires-python``
            leaves no testable version, is a failure of that package and
            nothing more -- it is recorded here so the rest of the workspace
            still runs and still reports, the same way a skipped version is
            recorded rather than dropped.
    """

    package: PackageSpec
    results: dict[str, TestResult] = field(default_factory=dict)
    error: str | None = None
    # The exception behind ``error``, which decides the run's exit code: a
    # broken configuration is a usage error, anything else an error.
    cause: BaseException | None = field(default=None, compare=False, repr=False)

    @property
    def errored(self) -> bool:
        """Whether this package could not be planned at all."""
        return self.error is not None

    @property
    def success(self) -> bool:
        """Whether every version passed, or was allowed to fail."""
        if self.errored or not self.results:
            return False
        return all(r.success or r.allowed_failure for r in self.results.values())

    @property
    def total_duration(self) -> float:
        """Total duration of all test runs for this package."""
        return sum(r.duration or 0 for r in self.results.values())

    @property
    def passed_count(self) -> int:
        """Number of versions that passed."""
        return sum(1 for r in self.results.values() if r.success)

    @property
    def failed_count(self) -> int:
        """Number of versions that failed the run, those the deadline kept
        from starting included."""
        return sum(1 for r in self.results.values() if r.failed)

    @property
    def allowed_failure_count(self) -> int:
        """Number of versions that failed but were allowed to."""
        return sum(1 for r in self.results.values() if r.allowed_failure)

    @property
    def skipped_count(self) -> int:
        """Number of versions fail-fast kept from starting or an interrupt stopped."""
        return sum(1 for r in self.results.values() if r.no_verdict)

    def get_failed_output(self) -> str:
        """Get formatted output for failed tests.

        A package that never ran has no such output; its ``error`` is
        reported with the summary instead, which ``--quiet`` does not
        suppress.

        Returns:
            Formatted string with failure details for each failed version
        """
        lines: list[str] = []
        for version in sorted(self.results, key=version_sort_key):
            result = self.results[version]
            if not result.success and not result.skipped:
                lines.append(f"\n{'=' * 60}")
                lines.append(f"Package: {self.package.display_name}")
                lines.append(f"Python {version}")
                lines.append("=" * 60)
                if result.output:
                    lines.append(result.output)
                if result.error:
                    lines.append(result.error)
        return "\n".join(lines)


@dataclass
class WorkspaceResult:
    """Aggregated results for all packages in a workspace.

    Attributes:
        package_results: Dictionary mapping package name to PackageResult
    """

    package_results: dict[str, PackageResult] = field(default_factory=dict)

    @property
    def all_passed(self) -> bool:
        """Whether all packages passed all tests."""
        if not self.package_results:
            return False
        return all(pr.success for pr in self.package_results.values())

    @property
    def total_packages(self) -> int:
        """Total number of packages."""
        return len(self.package_results)

    @property
    def passed_packages(self) -> int:
        """Number of packages where all tests passed."""
        return sum(1 for pr in self.package_results.values() if pr.success)

    @property
    def failed_packages(self) -> int:
        """Number of packages with at least one failure.

        A package that could not be planned counts here too: it did not
        pass, and the run must not exit zero because of it.
        """
        return sum(1 for pr in self.package_results.values() if not pr.success)

    @property
    def errored_packages(self) -> int:
        """Number of packages that could not be planned at all."""
        return sum(1 for pr in self.package_results.values() if pr.errored)

    @property
    def total_duration(self) -> float:
        """Total duration across all packages."""
        return sum(pr.total_duration for pr in self.package_results.values())

    def get_summary(self) -> dict[str, int]:
        """Get a summary of results.

        Returns:
            Dictionary with counts of passed/failed packages and versions
        """
        total_versions = 0
        passed_versions = 0
        failed_versions = 0
        skipped_versions = 0
        allowed_failures = 0

        for pr in self.package_results.values():
            total_versions += len(pr.results)
            passed_versions += pr.passed_count
            failed_versions += pr.failed_count
            skipped_versions += pr.skipped_count
            allowed_failures += pr.allowed_failure_count

        return {
            "total_packages": self.total_packages,
            "passed_packages": self.passed_packages,
            "failed_packages": self.failed_packages,
            "errored_packages": self.errored_packages,
            "total_versions": total_versions,
            "passed_versions": passed_versions,
            "failed_versions": failed_versions,
            "skipped_versions": skipped_versions,
            "allowed_failures": allowed_failures,
        }


# Directories never searched for packages when walking the tree.
_NOT_SEARCHED = {".git", ".hg", ".svn", "node_modules", "venv", ".venv", "__pycache__"}


def _workspace_globs(root: Path) -> tuple[list[str], list[str]]:
    """``members`` and ``exclude`` from the root's workspace definition, if any."""
    data = read_toml(root / "pyproject.toml")
    tool = data.get("tool")
    tool = tool if isinstance(tool, dict) else {}
    for table in (
        (tool.get("uv") or {}).get("workspace") if isinstance(tool.get("uv"), dict) else None,
        (tool.get("testudos") or {}).get("workspace")
        if isinstance(tool.get("testudos"), dict)
        else None,
    ):
        if isinstance(table, dict) and table.get("members"):
            globs = workspace_table(
                {k: table.get(k, []) for k in ("members", "exclude") if k in table}
            )
            return globs["members"], globs["exclude"]
    return [], []


def _members(root: Path, members: list[str]) -> list[Path]:
    """The directories a workspace's member globs name that hold a pyproject.toml."""
    found = [root]
    for pattern in members:
        found += [d for d in root.glob(pattern) if (d / "pyproject.toml").is_file()]
    return [d.resolve() for d in found]


def _hidden_or_noise(relative_parts: tuple[str, ...]) -> bool:
    return any(part.startswith(".") or part in _NOT_SEARCHED for part in relative_parts)


def _git_package_dirs(root: Path) -> list[Path] | None:
    """Directories with a pyproject.toml git tracks or would track, or None outside git."""
    try:
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    directories = [root]
    for name in listed.splitlines():
        relative = Path(name)
        if relative.name != "pyproject.toml" or _hidden_or_noise(relative.parent.parts):
            continue
        if (root / relative).is_file():
            directories.append((root / relative).parent.resolve())
    return directories


def _walked_package_dirs(root: Path) -> list[Path]:
    """Directories with a pyproject.toml, by walking the tree.

    os.walk rather than rglob so an excluded directory is never descended
    into: a .venv or node_modules can hold more files than the rest of the
    repository.
    """
    directories = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name for name in dirnames if not name.startswith(".") and name not in _NOT_SEARCHED
        ]
        if "pyproject.toml" in filenames:
            directories.append(Path(dirpath).resolve())
    return directories


def _disambiguate_names(packages: list[PackageSpec]) -> None:
    """Give packages that share a name a distinguishable one.

    Two packages may declare the same ``[project].name`` -- ``--discover``
    finds them on the user's behalf -- and aborting the workspace over it
    would test nothing. The name cannot simply be shared either: the
    runner's contexts, the workspace results and the per-package coverage
    settings are all keyed by display name, so one of the two would drop out
    of the run and of every count.

    Making the name unique keeps that key sound and puts the difference where
    a reader needs it: ``shared (libs/a)`` and ``shared (libs/b)``. Paths are
    shown relative to what the packages have in common, which is the part
    that differs.

    Args:
        packages: The workspace's packages, renamed in place
    """
    by_name: dict[str, list[PackageSpec]] = {}
    for pkg in packages:
        by_name.setdefault(pkg.display_name, []).append(pkg)

    collisions = [group for group in by_name.values() if len(group) > 1]
    if not collisions:
        return

    for group in collisions:
        shared = _common_parent([pkg.path for pkg in group])
        for pkg in group:
            try:
                where = pkg.path.relative_to(shared)
            except ValueError:  # pragma: no cover - defensive
                where = pkg.path
            pkg.name = f"{pkg.display_name} ({where})"


def _common_parent(paths: list[Path]) -> Path:
    """The deepest directory every path is under.

    Falls back to the filesystem root rather than raising, so paths on
    different drives (Windows) still produce a name.
    """
    try:
        return Path(os.path.commonpath([str(path) for path in paths]))
    except ValueError:  # pragma: no cover - different drives
        return Path(paths[0].anchor)


@dataclass
class WorkspaceConfig:
    """Configuration for multi-package testing.

    Attributes:
        packages: List of package specifications to test
        outside: Projects in the repository that discovery left out because
            the workspace's definition does not name them -- neither a member
            nor excluded -- for the caller to say so
    """

    packages: list[PackageSpec] = field(default_factory=list)
    outside: list[Path] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Make every package's display name unique."""
        _disambiguate_names(self.packages)

    @classmethod
    def from_paths(
        cls,
        paths: list[Path],
    ) -> WorkspaceConfig:
        """Create configuration from explicit paths.

        A directory named more than once is one package. Kept twice, the two
        shared a name that disambiguation could not separate -- both became
        ``pkg (.)`` -- and ``validate()`` rejected the workspace.

        Args:
            paths: List of paths to package directories

        Returns:
            WorkspaceConfig instance

        Raises:
            ValueError: If any path doesn't exist or isn't a directory
        """
        packages: list[PackageSpec] = []
        seen: set[Path] = set()
        for path in paths:
            resolved = path.resolve()
            if not resolved.exists():
                raise ValueError(f"Package path does not exist: {path}")
            if not resolved.is_dir():
                raise ValueError(f"Package path is not a directory: {path}")
            if resolved in seen:
                continue
            seen.add(resolved)
            packages.append(PackageSpec(path=resolved))

        return cls(packages=packages)

    @classmethod
    def auto_discover(
        cls,
        root: Path,
        exclude_patterns: list[str] | None = None,
    ) -> WorkspaceConfig:
        """Find the packages under a directory.

        The workspace's own definition decides when there is one:
        ``[tool.uv.workspace]``'s ``members`` and ``exclude`` globs, else
        ``[tool.testudos.workspace]``'s. Otherwise every directory holding a
        pyproject.toml is a package, except what git ignores (build output,
        vendored trees) -- found through ``git ls-files`` inside a repository
        and by walking the tree outside one, and only when the file declares
        a package: one holding a tool's settings alone (``docs/pyproject.toml``
        with ``[tool.ruff]``) has no suite to run. The root counts when it is
        itself a package. ``exclude_patterns`` are path globs, relative to
        the root, that apply whichever way the packages were found.

        The definition's ``exclude`` is matched as uv matches it, as globs
        from the root like ``members``: ``exclude = ["seeds"]`` is the
        root's ``seeds``, not ``packages/seeds``, which uv keeps a member.
        ``exclude_patterns`` are gitignore's, where a bare name matches at
        any depth.

        Args:
            root: Root directory to search
            exclude_patterns: Path globs for directories that are not packages

        Returns:
            WorkspaceConfig with discovered packages
        """
        root = root.resolve()
        members, excluded = _workspace_globs(root)
        not_members = {d.resolve() for pattern in excluded for d in root.glob(pattern)}
        tracked = _git_package_dirs(root)
        if members:
            directories = [d for d in _members(root, members) if d not in not_members]
        else:
            directories = [
                d
                for d in tracked or _walked_package_dirs(root)
                if d == root or _declares_a_package(d / "pyproject.toml")
            ]
        rules = [glob_regex(pattern) for pattern in exclude_patterns or []]

        def left_out(directory: Path) -> bool:
            return _matches(rules, directory.relative_to(root).as_posix())

        # A project the definition does not mention is one uv does not manage
        # with the rest, and nothing else would say it went untested.
        outside = [
            d
            for d in sorted(set(tracked or []) - set(directories) - not_members - {root})
            if members and _declares_a_package(d / "pyproject.toml") and not left_out(d)
        ]

        packages: list[PackageSpec] = []
        for directory in sorted(set(directories)):
            if directory == root:
                # The root counts when it is itself a package: a single-package
                # repository has nothing else to find, and a monorepo whose
                # root is also distributable would otherwise leave it untested.
                # `--exclude .` leaves it out: a root that is a project only
                # to hold the workspace's settings has no suite of its own.
                if _declares_a_package(root / "pyproject.toml") and not _matches(rules, "."):
                    packages.append(PackageSpec(path=root))
                continue
            if left_out(directory):
                continue
            packages.append(PackageSpec(path=directory))

        return cls(packages=packages, outside=outside)

    def validate(self) -> list[str]:
        """Validate the workspace configuration.

        Returns:
            List of validation error messages (empty if valid)
        """
        errors: list[str] = []

        if not self.packages:
            errors.append("No packages specified")

        for pkg in self.packages:
            if not pkg.path.exists():
                errors.append(f"Package path does not exist: {pkg.path}")
            elif not pkg.has_pyproject():
                errors.append(f"Package has no pyproject.toml: {pkg.path}")

        # Check for duplicate names
        names = [pkg.display_name for pkg in self.packages]
        seen: set[str] = set()
        for name in names:
            if name in seen:
                errors.append(f"Duplicate package name: {name}")
            seen.add(name)

        return errors


# How long one git query may take. Generous for `git diff` on a large
# repository, short enough that a hung git fails the run rather than stalls it.
_GIT_TIMEOUT = 60.0


class ChangeDetectionError(ValueError):
    """``--changed-since`` could not work out what changed."""


class _IncomparableRefError(Exception):
    """The ref exists in no form this checkout can compare HEAD against."""


# What GitHub reports as `github.event.before` for a push that creates a branch.
_NULL_SHA = re.compile(r"0{40}|0{64}")


def _git(root: Path, *args: str) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            check=True,
        )
    except FileNotFoundError as e:
        raise ChangeDetectionError("--changed-since needs git, which was not found") from e
    except subprocess.CalledProcessError as e:
        raise ChangeDetectionError(
            f"git {' '.join(args)} failed: {(e.stderr or '').strip() or e}"
        ) from e
    except subprocess.TimeoutExpired as e:
        raise ChangeDetectionError(f"git {' '.join(args)} timed out") from e
    return completed.stdout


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
    names = _git(root, "diff", "--name-only", "--no-renames", base).splitlines()
    names += _git(root, "ls-files", "--others", "--exclude-standard").splitlines()
    # testudos' own output is never a change to a package, whether or not git
    # ignores the .testudos/ it is in.
    return [(root / name).resolve() for name in names if name and STATE_DIR not in name.split("/")]


def glob_regex(pattern: str) -> re.Pattern[str]:
    """A path glob as a regex over a ``/``-separated path relative to the root.

    gitignore's conventions, which are the ones a repository's maintainers
    already write: a pattern with no slash matches a name at any depth
    (``*.md``); one with a slash is anchored at the root (``docs/**``); ``**``
    crosses directories, ``*`` and ``?`` do not; a trailing ``/`` matches
    everything beneath.
    """
    anchored = pattern.startswith("/") or "/" in pattern.rstrip("/")
    body = pattern.strip("/") + ("/**" if pattern.endswith("/") else "")
    out: list[str] = []
    i = 0
    while i < len(body):
        if body.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif body.startswith("**", i):
            out.append(".*")
            i += 2
        elif body[i] == "*":
            out.append("[^/]*")
            i += 1
        elif body[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(body[i]))
            i += 1
    return re.compile(("" if anchored else "(?:.*/)?") + "".join(out))


def _matches(patterns: list[re.Pattern[str]], relative: str) -> bool:
    return any(p.fullmatch(relative) for p in patterns)


def _rules(root: Path) -> dict[str, list[re.Pattern[str]]]:
    """``[tool.testudos.changed-since]`` from the repository root's pyproject.toml."""
    tool = read_toml(root / "pyproject.toml").get("tool")
    testudos = tool.get("testudos") if isinstance(tool, dict) else None
    table = testudos.get("changed-since", {}) if isinstance(testudos, dict) else {}
    try:
        rules = change_rules(table)
    except ConfigValidationError as e:
        raise ChangeDetectionError(f"{root / 'pyproject.toml'}: {e}") from e
    return {key: [glob_regex(p) for p in patterns] for key, patterns in rules.items()}


@dataclass
class _Dependencies:
    """What one package depends on: requirement names, and local paths."""

    names: set[str] = field(default_factory=set)
    paths: set[Path] = field(default_factory=set)


def _dict(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[object]:
    return value if isinstance(value, list) else []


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


def _setuptools_dynamic(deps: _Dependencies, package: Path, dynamic: dict[str, object]) -> bool:
    """Requirement files ``[tool.setuptools.dynamic]`` names; False if any is unreadable."""
    tables = [_dict(dynamic.get("dependencies"))]
    tables += [_dict(t) for t in _dict(dynamic.get("optional-dependencies")).values()]
    files: list[str] = []
    for table in tables:
        value = table.get("file")
        if isinstance(value, str):
            files.append(value)
        elif isinstance(value, list):
            files += [f for f in value if isinstance(f, str)]
    if not files:
        return False
    return all(_read_requirements_file(deps, package / name, set()) for name in files)


def _poetry_dependencies(deps: _Dependencies, package: Path, poetry: dict[str, object]) -> bool:
    """Poetry's dependency tables; False if it has none."""
    tables = [poetry.get("dependencies"), poetry.get("dev-dependencies")]
    tables += [_dict(group).get("dependencies") for group in _dict(poetry.get("group")).values()]
    found = False
    for table in tables:
        if not isinstance(table, dict):
            continue
        found = True
        for name, spec in table.items():
            if name.lower() == "python":
                continue
            deps.names.add(canonicalize_name(name))
            for entry in spec if isinstance(spec, list) else [spec]:
                local = _dict(entry).get("path")
                if isinstance(local, str):
                    deps.paths.add((package / local).resolve())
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
    project = _dict(pyproject.get("project"))
    tool = _dict(pyproject.get("tool"))
    requirements = list(_list(project.get("dependencies")))
    for extra in _dict(project.get("optional-dependencies")).values():
        requirements += _list(extra)
    for group in _dict(pyproject.get("dependency-groups")).values():
        requirements += _list(group)
    for requirement in requirements:
        if isinstance(requirement, str):  # not an {include-group = ...} entry
            _add_requirement(deps, requirement, package)
    for name, source in _dict(_dict(tool.get("uv")).get("sources")).items():
        deps.names.add(canonicalize_name(name))
        local = _dict(source).get("path")
        if isinstance(local, str):
            deps.paths.add((package / local).resolve())

    # testudos' own: a local path in test-dependencies is installed into the
    # package's environments like any other dependency. The package's key
    # replaces the workspace root's, as it does in a run.
    own = _dict(tool.get("testudos"))
    if "test-dependencies" not in own:
        workspace_root = find_workspace_root(package)
        if workspace_root is not None:
            inherited = read_toml(workspace_root / "pyproject.toml").get("tool")
            own = _dict(_dict(inherited).get("testudos"))
    for requirement in _list(own.get("test-dependencies")):
        if isinstance(requirement, str):
            _add_requirement(deps, requirement, package)

    poetry = _dict(tool.get("poetry"))
    has_poetry = _poetry_dependencies(deps, package, poetry)

    dynamic = project.get("dynamic")
    if isinstance(dynamic, list) and {"dependencies", "optional-dependencies"} & set(dynamic):
        setuptools = _dict(_dict(tool.get("setuptools")).get("dynamic"))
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
    root = Path(_git(paths[0], "rev-parse", "--show-toplevel").strip()).resolve()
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
        if _matches(rules["ignore"], relative):
            continue
        owner = next((p for p in packages if changed.is_relative_to(p)), None)
        if owner is None or _matches(rules["global"], relative):
            why = "matches a changed-since global rule" if owner else "outside every package"
            reason = f"{relative} changed ({why})"
            return ChangeImpact(list(paths), [], {p.resolve(): reason for p in paths})
        reasons.setdefault(owner, f"{relative} changed")
        for nested in packages:
            if nested != owner and nested.is_relative_to(owner):
                reasons.setdefault(
                    nested, f"{relative} changed in {label(owner) or '.'}, which contains it"
                )

    # Package name -> path, and what each package depends on, over every
    # package in the repository: an edge through a package this run leaves
    # out (--exclude, a --package subset) still joins the ones on either side.
    # Which package a changed file belongs to is decided among the tested
    # ones alone, above, so a change inside one left out tests everything.
    known = dict.fromkeys(packages)
    known.update(dict.fromkeys(_git_package_dirs(root) or []))
    data = {p: read_toml(p / "pyproject.toml") for p in known}
    # A name can be declared twice (an example or a fixture named after the
    # real package), and which one a requirement means is not knowable here:
    # depending on the name is depending on each.
    by_name: dict[str, set[Path]] = {}
    names: dict[Path, str] = {}
    for path, pyproject in data.items():
        name = _dict(pyproject.get("project")).get("name") or _dict(
            _dict(pyproject.get("tool")).get("poetry")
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
                which = names.get(reached[0], label(reached[0]))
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


def changed_packages(paths: list[Path], ref: str) -> tuple[list[Path], list[Path]]:
    """The packages a change since ``ref`` affects, and the rest.

    :func:`change_impact` without the reasons.

    Raises:
        ChangeDetectionError: As :func:`change_impact` does
    """
    impact = change_impact(paths, ref)
    return impact.affected, impact.not_affected
