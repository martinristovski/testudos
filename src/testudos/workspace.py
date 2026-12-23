"""The packages of a workspace: finding them, and their results.

``WorkspaceConfig`` names the packages -- given, or discovered from the
workspace's definition or the tree -- and ``WorkspaceResult`` holds what each
one's run produced. Which of them a change reaches is ``changes``' to say.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from testudos.config import WORKSPACE_KEYS, read_toml, toml_table, workspace_table
from testudos.python_version import version_sort_key

if TYPE_CHECKING:
    from testudos.coverage import CoverageResult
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
    legacy = bool(data.get("build-system")) and any(
        (pyproject_path.parent / name).is_file() for name in ("setup.py", "setup.cfg")
    )
    return bool(data.get("project")) or bool(toml_table(data, "tool", "poetry")) or legacy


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
        # A pyproject.toml that will not parse reads as empty: the directory
        # name is a good fallback, and the file is reported as the package's
        # error when its configuration is loaded.
        data = read_toml(self.path / "pyproject.toml")
        # [project].name (PEP 621), then [tool.poetry].name
        for table in (toml_table(data, "project"), toml_table(data, "tool", "poetry")):
            if table.get("name"):
                return str(table["name"])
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


def package_passed(results: dict[str, TestResult], coverage: CoverageResult | None) -> bool:
    """A package needs passing (or allowed) tests and any requested coverage check."""
    return (
        bool(results)
        and all(r.success or r.allowed_failure for r in results.values())
        and (coverage is None or coverage.success)
    )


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
    coverage: CoverageResult | None = None
    coverage_interrupted: bool = False

    @property
    def errored(self) -> bool:
        """Whether this package could not be planned at all."""
        return self.error is not None

    @property
    def interrupted(self) -> bool:
        """Whether an interrupt stopped a version or coverage reporting."""
        return self.coverage_interrupted or any(r.interrupted for r in self.results.values())

    @property
    def success(self) -> bool:
        """The package verdict, including coverage once reported."""
        return (
            not self.errored
            and not self.coverage_interrupted
            and package_passed(self.results, self.coverage)
        )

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
    def coverage_failed(self) -> bool:
        """Whether a gate or a coverage reporting step failed."""
        return any(
            p.coverage is not None and not p.coverage.success for p in self.package_results.values()
        )

    @property
    def all_passed(self) -> bool:
        """Whether all packages passed, including their coverage checks."""
        if not self.package_results:
            return False
        return all(pr.success for pr in self.package_results.values())

    @property
    def total_packages(self) -> int:
        """Total number of packages."""
        return len(self.package_results)

    @property
    def passed_packages(self) -> int:
        """Number of packages that passed, including their coverage checks."""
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
    for tool in ("uv", "testudos"):
        definition = toml_table(data, "tool", tool, "workspace")
        if definition.get("members"):
            # Only the keys testudos reads: uv's table may hold others.
            globs = workspace_table(
                {k: definition[k] for k in WORKSPACE_KEYS if k in definition},
                f"[tool.{tool}.workspace]",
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


def git_package_dirs(root: Path) -> list[Path] | None:
    """Directories with a pyproject.toml git tracks or would track, or None outside git.

    ``-z``, here and wherever git lists paths: without it git quotes a name
    that is not plain ASCII (``"caf\\303\\251/pyproject.toml"``), and one with a
    newline in it reads as two.
    """
    try:
        listed = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    directories = [root]
    for name in os.fsdecode(listed).split("\0"):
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

        A directory named more than once is one package: two copies would
        share a name disambiguation cannot separate (both ``pkg (.)``).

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
        tracked = git_package_dirs(root)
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
            return matches_any(rules, directory.relative_to(root).as_posix())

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
                if _declares_a_package(root / "pyproject.toml") and not matches_any(rules, "."):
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
GIT_TIMEOUT = 60.0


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
    # DOTALL: a file name can hold a newline, which `**` crosses like any other.
    return re.compile(("" if anchored else "(?:.*/)?") + "".join(out), re.DOTALL)


def matches_any(patterns: list[re.Pattern[str]], relative: str) -> bool:
    """Whether any :func:`glob_regex` pattern matches a whole relative path."""
    return any(p.fullmatch(relative) for p in patterns)
