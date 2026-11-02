"""Workspace and multi-package support for testudos.

This module provides data structures and utilities for testing multiple
packages in a workspace or monorepo setup.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from testudos.python_version import version_sort_key
from testudos.ui import print_debug

if TYPE_CHECKING:
    from testudos.executor import TestResult


def _declares_a_package(pyproject_path: Path) -> bool:
    """Whether a pyproject.toml describes a package rather than just settings.

    A repository root often carries a pyproject.toml holding only tool
    configuration -- ruff, pytest, testudos itself -- with the real packages
    underneath. A ``[project]`` or ``[tool.poetry]`` table is what makes it a
    package in its own right and therefore something to test.

    Args:
        pyproject_path: The file to read

    Returns:
        True when the file declares a package; False for anything
        unreadable, which is the same answer as "not a package" here
    """
    try:
        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError):
        return False
    tool = data.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    return bool(data.get("project")) or bool(poetry)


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
                with open(pyproject_path, "rb") as f:
                    data = tomllib.load(f)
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
        """Whether all tests passed for this package."""
        if self.errored or not self.results:
            return False
        return all(r.success for r in self.results.values())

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
        """Number of versions that ran and failed."""
        return sum(1 for r in self.results.values() if not r.success and not r.skipped)

    @property
    def skipped_count(self) -> int:
        """Number of versions fail-fast prevented from running."""
        return sum(1 for r in self.results.values() if r.skipped)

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

        for pr in self.package_results.values():
            total_versions += len(pr.results)
            passed_versions += pr.passed_count
            failed_versions += pr.failed_count
            skipped_versions += pr.skipped_count

        return {
            "total_packages": self.total_packages,
            "passed_packages": self.passed_packages,
            "failed_packages": self.failed_packages,
            "errored_packages": self.errored_packages,
            "total_versions": total_versions,
            "passed_versions": passed_versions,
            "failed_versions": failed_versions,
            "skipped_versions": skipped_versions,
        }


def _disambiguate_names(packages: list[PackageSpec]) -> None:
    """Give packages that share a name a distinguishable one.

    Two packages declaring the same ``[project].name`` used to abort the
    whole workspace -- "Duplicate package name: shared", exit 1, nothing
    tested -- for packages ``--discover`` found on the user's behalf. The
    guard was load-bearing rather than cosmetic: the runner's contexts, the
    workspace results and the per-package coverage settings are all keyed by
    display name, so simply dropping it would silently lose one of the two
    from the run and from every count.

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
        parallel_packages: Whether to run packages in parallel
        max_package_workers: Maximum number of packages to test concurrently
    """

    packages: list[PackageSpec] = field(default_factory=list)
    parallel_packages: bool = True
    max_package_workers: int | None = None

    def __post_init__(self) -> None:
        """Make every package's display name unique."""
        _disambiguate_names(self.packages)

    @classmethod
    def from_paths(
        cls,
        paths: list[Path],
        parallel: bool = True,
        max_workers: int | None = None,
    ) -> WorkspaceConfig:
        """Create configuration from explicit paths.

        A directory named more than once is one package. Kept twice, the two
        shared a name that disambiguation could not separate -- both became
        ``pkg (.)`` -- and ``validate()`` rejected the workspace.

        Args:
            paths: List of paths to package directories
            parallel: Whether to run packages in parallel
            max_workers: Maximum concurrent packages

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

        return cls(
            packages=packages,
            parallel_packages=parallel,
            max_package_workers=max_workers,
        )

    @classmethod
    def auto_discover(
        cls,
        root: Path,
        exclude_patterns: list[str] | None = None,
        parallel: bool = True,
        max_workers: int | None = None,
    ) -> WorkspaceConfig:
        """Auto-discover packages in a directory.

        Searches for directories containing pyproject.toml files.
        Excludes common non-package directories like .git, node_modules, etc.

        Args:
            root: Root directory to search
            exclude_patterns: Additional directory names to exclude
            parallel: Whether to run packages in parallel
            max_workers: Maximum concurrent packages

        Returns:
            WorkspaceConfig with discovered packages
        """
        root = root.resolve()
        exclude = {".git", ".hg", ".svn", "node_modules", "venv", ".venv", "__pycache__"}
        if exclude_patterns:
            exclude.update(exclude_patterns)

        packages: list[PackageSpec] = []
        # os.walk rather than rglob so an excluded directory is never
        # descended into. rglob traversed every .git, .venv and node_modules
        # in full and filtered the results afterwards, which on a monorepo
        # with a few populated virtualenvs was the slowest part of
        # --discover and bought nothing.
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                name for name in dirnames if not name.startswith(".") and name not in exclude
            ]
            if "pyproject.toml" not in filenames:
                continue

            pkg_dir = Path(dirpath)
            # The root counts when it is itself a package. Skipping it
            # unconditionally meant `--discover` failed with "No packages
            # found" on a single-package repository -- testudos does this to
            # its own -- and, in a monorepo whose root is also distributable,
            # silently left that package untested behind a plausible count.
            if pkg_dir == root and not _declares_a_package(pkg_dir / "pyproject.toml"):
                continue

            packages.append(PackageSpec(path=pkg_dir))

        # Sort by path for consistent ordering
        packages.sort(key=lambda p: p.path)

        return cls(
            packages=packages,
            parallel_packages=parallel,
            max_package_workers=max_workers,
        )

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

        if self.max_package_workers is not None and self.max_package_workers < 1:
            errors.append("max_package_workers must be at least 1")

        return errors


# How long one git query may take. Generous for `git diff` on a large
# repository, short enough that a hung git fails the run rather than stalls it.
_GIT_TIMEOUT = 60.0


class ChangeDetectionError(ValueError):
    """``--changed-since`` could not work out what changed."""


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


def _changed_files(start: Path, ref: str) -> list[Path]:
    """Files that differ from where the current branch left ``ref``.

    Against the merge base, as a pull request's diff is, so commits that
    landed on ``ref`` since the branch was cut do not count as this branch's
    changes. Uncommitted and untracked files count: locally they are the
    change being tested.
    """
    root = Path(_git(start, "rev-parse", "--show-toplevel").strip())
    base = _git(root, "merge-base", ref, "HEAD").strip()
    names = _git(root, "diff", "--name-only", base).splitlines()
    names += _git(root, "ls-files", "--others", "--exclude-standard").splitlines()
    return [(root / name).resolve() for name in names if name]


def _dependency_names(pyproject: dict[str, object]) -> set[str]:
    """Every package a pyproject.toml depends on, by canonical name."""
    project = pyproject.get("project")
    project = project if isinstance(project, dict) else {}
    requirements: list[object] = list(project.get("dependencies") or [])
    for extra in (project.get("optional-dependencies") or {}).values():
        requirements += list(extra or [])
    groups = pyproject.get("dependency-groups")
    for group in (groups if isinstance(groups, dict) else {}).values():
        requirements += list(group or [])

    names: set[str] = set()
    for requirement in requirements:
        if not isinstance(requirement, str):
            continue  # an {include-group = ...} entry
        with contextlib.suppress(InvalidRequirement):
            names.add(canonicalize_name(Requirement(requirement).name))
    tool = pyproject.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    sources = uv.get("sources") if isinstance(uv, dict) else None
    if isinstance(sources, dict):
        names.update(canonicalize_name(name) for name in sources)
    return names


def _read_pyproject(path: Path) -> dict[str, object]:
    try:
        with open(path / "pyproject.toml", "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def changed_packages(paths: list[Path], ref: str) -> tuple[list[Path], list[Path]]:
    """Split packages into those a change since ``ref`` affects, and the rest.

    A package is affected when a file inside it changed, or when it depends
    -- directly or through other packages here -- on one that is: a change to
    a shared library tests its consumers too. A change outside every package
    (a root lockfile, shared configuration, CI itself) affects all of them,
    since nothing here can tell what it reaches.

    Args:
        paths: The packages, as resolved directories
        ref: The git ref the change is measured from, e.g. ``origin/main``

    Returns:
        The affected packages and the unaffected ones, each in input order

    Raises:
        ChangeDetectionError: If git is missing, this is not a repository, or
            ``ref`` does not exist
    """
    if not paths:
        return [], []
    packages = sorted((p.resolve() for p in paths), key=lambda p: len(p.parts), reverse=True)

    touched: set[Path] = set()
    for changed in _changed_files(paths[0], ref):
        owner = next((p for p in packages if changed.is_relative_to(p)), None)
        if owner is None:
            return list(paths), []
        touched.add(owner)

    # Package name -> path, and what each package depends on, for the
    # packages being tested; a dependency on anything else is not followed.
    data = {p: _read_pyproject(p) for p in packages}
    by_name: dict[str, Path] = {}
    for path, pyproject in data.items():
        project = pyproject.get("project")
        name = project.get("name") if isinstance(project, dict) else None
        if isinstance(name, str):
            by_name[canonicalize_name(name)] = path
    depends_on = {
        path: {by_name[n] for n in _dependency_names(pyproject) if n in by_name}
        for path, pyproject in data.items()
    }

    affected = set(touched)
    grew = True
    while grew:
        grew = False
        for path, dependencies in depends_on.items():
            if path not in affected and dependencies & affected:
                affected.add(path)
                grew = True

    return (
        [p for p in paths if p.resolve() in affected],
        [p for p in paths if p.resolve() not in affected],
    )
