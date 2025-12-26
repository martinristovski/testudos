"""Testudo - A testing harness for Python packages.

Testudo is a thin wrapper around uv and just that simplifies running
your Python package's test suite across multiple Python versions.
"""

__version__ = "0.1.0"

from testudo.config import ConfigValidationError, TestudoConfig, validate_config
from testudo.executor import (
    CommandValidationError,
    ExecutorError,
    TestResult,
    TestStatus,
    check_uv_available,
    run_single_test,
    run_tests_parallel,
    run_tests_sequential,
    validate_test_args,
    validate_test_command,
    validate_version,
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
from testudo.runner import (
    RunOptions,
    RunPlan,
    TestRunner,
)
from testudo.versions import (
    CacheConfig,
    VersionResolutionError,
    cache_config_context,
    get_cache_config,
    get_supported_python_versions,
    parse_requires_python,
    resolve_test_versions,
    set_cache_config,
)

__all__ = [
    # Config
    "ConfigValidationError",
    "TestudoConfig",
    "validate_config",
    # Executor
    "CommandValidationError",
    "ExecutorError",
    "TestResult",
    "TestStatus",
    "check_uv_available",
    "run_single_test",
    "run_tests_parallel",
    "run_tests_sequential",
    "validate_test_args",
    "validate_test_command",
    "validate_version",
    # Justfile
    "JustfileGenerationError",
    "generate_justfile",
    "init_project",
    # Python Version
    "InvalidPythonVersionError",
    "PythonVersion",
    # Runner
    "RunOptions",
    "RunPlan",
    "TestRunner",
    # Versions
    "CacheConfig",
    "VersionResolutionError",
    "cache_config_context",
    "get_cache_config",
    "get_supported_python_versions",
    "parse_requires_python",
    "resolve_test_versions",
    "set_cache_config",
]
