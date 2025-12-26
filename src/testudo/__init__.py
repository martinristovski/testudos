"""Testudo - A testing harness for Python packages.

Testudo is a thin wrapper around uv and just that simplifies running
your Python package's test suite across multiple Python versions.
"""

__version__ = "0.1.0"

from testudo.config import TestudoConfig
from testudo.versions import (
    VersionResolutionError,
    get_supported_python_versions,
    parse_requires_python,
    resolve_test_versions,
)

__all__ = [
    "TestudoConfig",
    "VersionResolutionError",
    "get_supported_python_versions",
    "parse_requires_python",
    "resolve_test_versions",
]
