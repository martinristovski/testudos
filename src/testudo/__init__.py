"""Testudo - A testing harness for Python packages.

Testudo is a thin wrapper around uv and just that simplifies running
your Python package's test suite across multiple Python versions.
"""

__version__ = "0.1.0"

from testudo.config import TestudoConfig
from testudo.executor import (
    ExecutorError,
    TestResult,
    TestStatus,
    check_uv_available,
    run_single_test,
    run_tests_parallel,
    run_tests_sequential,
)
from testudo.justfile import (
    JustfileGenerationError,
    generate_justfile,
    init_project,
)
from testudo.python_version import (
    InvalidPythonVersionError,
    PythonVersion,
)
from testudo.versions import (
    CacheConfig,
    VersionResolutionError,
    get_cache_config,
    get_supported_python_versions,
    parse_requires_python,
    resolve_test_versions,
    set_cache_config,
)

__all__ = [
    # Config
    "TestudoConfig",
    # Executor
    "ExecutorError",
    "TestResult",
    "TestStatus",
    "check_uv_available",
    "run_single_test",
    "run_tests_parallel",
    "run_tests_sequential",
    # Justfile
    "JustfileGenerationError",
    "generate_justfile",
    "init_project",
    # Python Version
    "InvalidPythonVersionError",
    "PythonVersion",
    # Versions
    "CacheConfig",
    "VersionResolutionError",
    "get_cache_config",
    "get_supported_python_versions",
    "parse_requires_python",
    "resolve_test_versions",
    "set_cache_config",
]
