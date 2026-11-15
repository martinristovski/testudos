"""Python version type for testudos.

This module provides a validated PythonVersion type that ensures
version strings are properly formatted.
"""

import re
import sys
from dataclasses import dataclass
from functools import total_ordering

# Matches pre-release version strings like "3.14a1", "3.14.0a1",
# "3.14b2", "3.14.0b2", "3.14rc1", "3.14.0rc1".
_PRERELEASE_PATTERN = re.compile(
    r"^(?P<base>\d+\.\d+)(?:\.\d+)?(?P<pre_kind>a|b|rc)(?P<pre_num>\d+)$"
)

# A version request as uv takes it for --python: an optional implementation
# (PyPy), a cycle, optionally a patch, optionally a pre-release, optionally
# the free-threaded build. Anything after that is a typo, not a detail.
_REQUEST_PATTERN = re.compile(
    r"^(?P<impl>pypy@?)?(?P<major>\d+)\.(?P<minor>\d+)(?:\.\d+)?"
    r"(?:(?P<pre_kind>a|b|rc)(?P<pre_num>\d+))?(?P<freethreaded>t|\+freethreaded)?$"
)

# The interpreters a request can name besides CPython.
IMPLEMENTATIONS = ("cpython", "pypy")

# Ordering of pre-release kinds: alpha < beta < rc < final
_PRERELEASE_ORDER = {"a": 0, "b": 1, "rc": 2}


SortKey = tuple[int, int, int, int, int, int, int]


# More patch releases than any cycle has had: the range to ask requires-python
# about when the question is whether it admits any release of a cycle.
PATCH_RELEASES = 40


class InvalidPythonVersionError(ValueError):
    """Raised when a Python version string is invalid."""

    pass


@total_ordering
@dataclass(frozen=True)
class PythonVersion:
    """A validated Python version with major and minor components.

    This class ensures Python version strings are properly formatted
    and provides comparison operations for sorting. Pre-release versions
    (alpha, beta, release candidate) are also supported via the
    ``pre_kind``/``pre_num`` fields.

    Examples:
        >>> PythonVersion.parse("3.11")
        PythonVersion(major=3, minor=11, pre_kind=None, pre_num=None)
        >>> str(PythonVersion(3, 12))
        '3.12'
        >>> str(PythonVersion.parse("3.14.0rc1"))
        '3.14rc1'
    """

    major: int
    minor: int
    pre_kind: str | None = None
    pre_num: int | None = None
    # The free-threaded build (`3.14t`), which needs testing on its own: C
    # extensions and thread-safety assumptions break there first.
    freethreaded: bool = False
    implementation: str = "cpython"

    def __post_init__(self) -> None:
        """Validate version components."""
        if self.major < 0:
            raise InvalidPythonVersionError(f"Major version must be non-negative, got {self.major}")
        if self.minor < 0:
            raise InvalidPythonVersionError(f"Minor version must be non-negative, got {self.minor}")
        if (self.pre_kind is None) != (self.pre_num is None):
            raise InvalidPythonVersionError("pre_kind and pre_num must both be set or both be None")
        if self.pre_kind is not None and self.pre_kind not in _PRERELEASE_ORDER:
            raise InvalidPythonVersionError(
                f"Invalid pre-release kind '{self.pre_kind}', expected one of: "
                f"{', '.join(sorted(_PRERELEASE_ORDER))}"
            )
        if self.pre_num is not None and self.pre_num < 0:
            raise InvalidPythonVersionError(
                f"Pre-release number must be non-negative, got {self.pre_num}"
            )
        if self.implementation not in IMPLEMENTATIONS:
            raise InvalidPythonVersionError(
                f"Unknown Python implementation '{self.implementation}', expected one of: "
                f"{', '.join(IMPLEMENTATIONS)}"
            )
        if self.freethreaded and self.implementation != "cpython":
            raise InvalidPythonVersionError("Only CPython has a free-threaded build")

    @classmethod
    def parse(cls, version_str: str) -> "PythonVersion":
        """Parse a version string into a PythonVersion.

        Args:
            version_str: A version string like "3.11", "3.12", or a pre-release
                like "3.14a1", "3.14b2", "3.14rc1" (patch component, if any, is
                ignored, e.g. "3.14.0rc1" is equivalent to "3.14rc1")

        Returns:
            A PythonVersion instance

        Raises:
            InvalidPythonVersionError: If the version string is invalid
        """
        version_str = version_str.strip()

        if not version_str:
            raise InvalidPythonVersionError("Version string cannot be empty")

        request = _REQUEST_PATTERN.match(version_str)
        if request and (request.group("impl") or request.group("freethreaded")):
            pre_kind, pre_num = request.group("pre_kind"), request.group("pre_num")
            return cls(
                major=int(request.group("major")),
                minor=int(request.group("minor")),
                pre_kind=pre_kind,
                pre_num=int(pre_num) if pre_num is not None else None,
                freethreaded=request.group("freethreaded") is not None,
                implementation="pypy" if request.group("impl") else "cpython",
            )

        pre_match = _PRERELEASE_PATTERN.match(version_str)
        if pre_match:
            major_str, minor_str = pre_match.group("base").split(".")
            return cls(
                major=int(major_str),
                minor=int(minor_str),
                pre_kind=pre_match.group("pre_kind"),
                pre_num=int(pre_match.group("pre_num")),
            )

        parts = version_str.split(".")

        if len(parts) < 2:
            raise InvalidPythonVersionError(
                f"Version must have major.minor format, got '{version_str}'"
            )

        # Only use major.minor, ignore patch if present
        try:
            major = int(parts[0])
            minor = int(parts[1])
        except ValueError as e:
            raise InvalidPythonVersionError(
                f"Version components must be integers, got '{version_str}'"
            ) from e

        return cls(major=major, minor=minor)

    @staticmethod
    def request(version_str: str) -> str:
        """Validate a version request and return it as written, patch included.

        ``parse()`` reduces a version to its cycle, which is right for
        matching and sorting and wrong for what to run: ``--python 3.12.3``
        asks for that release, and ran whatever 3.12 uv found. This keeps the
        request -- ``3.12.3``, ``3.14.0rc1`` -- and is strict about its shape,
        so ``3.12.x`` is an error rather than 3.12.

        Args:
            version_str: A request like "3.12", "3.12.3", "3.14.0rc1", "3.14t"
                (free-threaded) or "pypy3.10"

        Returns:
            The request, stripped of surrounding whitespace

        Raises:
            InvalidPythonVersionError: If it is not a version request
        """
        request = version_str.strip()
        if not _REQUEST_PATTERN.match(request):
            raise InvalidPythonVersionError(
                "Expected a version like 3.12, 3.12.3, 3.14.0rc1, 3.14t or pypy3.10, "
                f"got '{request}'"
            )
        PythonVersion.parse(request)
        return request

    @property
    def is_prerelease(self) -> bool:
        """Whether this version is a pre-release (alpha/beta/rc)."""
        return self.pre_kind is not None

    def __str__(self) -> str:
        """Return the version as a string: ``3.14``, ``3.14t``, ``pypy3.10``."""
        base = f"{self.major}.{self.minor}"
        if self.pre_kind is not None:
            base = f"{base}{self.pre_kind}{self.pre_num}"
        if self.freethreaded:
            base = f"{base}t"
        return f"pypy{base}" if self.implementation == "pypy" else base

    def _sort_key(self) -> SortKey:
        """CPython before PyPy, cycles in order, pre-releases before their
        release, and a build before its free-threaded variant."""
        implementation = IMPLEMENTATIONS.index(self.implementation)
        variant = 1 if self.freethreaded else 0
        if self.pre_kind is None:
            return (implementation, self.major, self.minor, 1, 0, 0, variant)
        pre = _PRERELEASE_ORDER[self.pre_kind]
        return (implementation, self.major, self.minor, 0, pre, self.pre_num or 0, variant)

    def __lt__(self, other: object) -> bool:
        """Compare versions for sorting."""
        if not isinstance(other, PythonVersion):
            return NotImplemented
        return self._sort_key() < other._sort_key()

    def __eq__(self, other: object) -> bool:
        """Check version equality."""
        if not isinstance(other, PythonVersion):
            return NotImplemented
        return self._sort_key() == other._sort_key()

    def __hash__(self) -> int:
        """Hash the version for use in sets/dicts."""
        return hash(self._sort_key())

    def with_patch(self, patch: int = 0) -> str:
        """Return version string with patch component.

        Args:
            patch: Patch version number (default: 0)

        Returns:
            Version string like "3.11.0", or "3.14.0rc1" for pre-releases --
            the language version, for matching ``requires-python``, so a
            free-threaded or PyPy build gives its plain CPython number
        """
        base = f"{self.major}.{self.minor}.{patch}"
        if self.pre_kind is not None:
            return f"{base}{self.pre_kind}{self.pre_num}"
        return base


def version_sort_key(version: str) -> SortKey:
    """Return a sort key for a Python version string.

    Handles pre-release versions (e.g. "3.14rc1") correctly, unlike a naive
    ``tuple(map(int, v.split(".")))``. Version strings that cannot be parsed
    sort last rather than raising, so a display can never crash on unexpected
    input.

    Args:
        version: A version string like "3.11" or "3.14rc1"

    Returns:
        A tuple suitable for use as a ``sorted()`` key
    """
    try:
        return PythonVersion.parse(version)._sort_key()
    except InvalidPythonVersionError:
        return (sys.maxsize, 0, 0, 0, 0, 0, 0)
