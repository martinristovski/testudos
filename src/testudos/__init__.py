"""Testudos - A testing harness for Python packages.

Testudos simplifies running your Python package's test suite across
multiple Python versions using uv's isolated environments.
"""

from testudos.config import ConfigValidationError, TestudosConfig, validate_config
from testudos.coverage import (
    CoverageResult,
    CoverageSummary,
    check_coverage_available,
    clean_coverage_data,
    clear_coverage_data,
    generate_coverage_report,
    get_combined_coverage_path,
    get_coverage_data_path,
    list_coverage_data_files,
    run_coverage_combine,
)
from testudos.executor import (
    CommandValidationError,
    TestResult,
    TestStatus,
    check_uv_available,
    executed_versions,
    run_single_test,
    run_tests_parallel_async,
    run_tests_sequential,
    run_tests_sequential_async,
    validate_test_command,
    validate_version,
)
from testudos.python_version import (
    InvalidPythonVersionError,
    PythonVersion,
    version_sort_key,
)
from testudos.runner import (
    RunOptions,
    RunPlan,
    TestRunner,
)
from testudos.versions import (
    CacheConfig,
    SupportedVersion,
    VersionResolution,
    VersionResolutionError,
    VersionSource,
    cache_config_context,
    get_cache_config,
    get_supported_python_versions,
    get_supported_versions,
    get_supported_versions_with_source,
    parse_requires_python,
    resolve_test_versions,
    set_cache_config,
)

__all__ = [
    # Config
    "ConfigValidationError",
    "TestudosConfig",
    "validate_config",
    # Coverage
    "CoverageResult",
    "CoverageSummary",
    "check_coverage_available",
    "clean_coverage_data",
    "clear_coverage_data",
    "generate_coverage_report",
    "get_combined_coverage_path",
    "get_coverage_data_path",
    "list_coverage_data_files",
    "run_coverage_combine",
    # Executor
    "CommandValidationError",
    "TestResult",
    "TestStatus",
    "check_uv_available",
    "executed_versions",
    "run_single_test",
    "run_tests_parallel_async",
    "run_tests_sequential",
    "run_tests_sequential_async",
    "validate_test_command",
    "validate_version",
    # Python Version
    "InvalidPythonVersionError",
    "PythonVersion",
    "version_sort_key",
    # Runner
    "RunOptions",
    "RunPlan",
    "TestRunner",
    # Versions
    "CacheConfig",
    "SupportedVersion",
    "VersionResolution",
    "VersionResolutionError",
    "VersionSource",
    "cache_config_context",
    "get_cache_config",
    "get_supported_python_versions",
    "get_supported_versions",
    "get_supported_versions_with_source",
    "parse_requires_python",
    "resolve_test_versions",
    "set_cache_config",
]
