"""Testudos - A testing harness for Python packages.

Testudos simplifies running your Python package's test suite across
multiple Python versions using uv's isolated environments.

What this module exports is the public API: the types and functions a
caller can build against, and the only names covered by any stability
promise. Everything else is an implementation detail, importable but liable
to move.

Multi-package runs are part of it. They are a documented, flag-supported
feature with their own architecture section, and driving one in code --
``MultiPackageRunner(config=...).run_all(RunOptions(...))`` -- is a
supported call, so its types are exported rather than reachable only
through private module paths.

Deliberately not exported: ``ui`` and ``output``, which render for the CLI
and would tie a caller to Rich and to a JSON schema that moves with the
tool; ``tools``, whose helpers exist for the executor; and ``cli``,
``multi_cli`` and ``coverage_cli``, which are entry points rather than a
library. The CLI is the interface to those.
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
    TestResult,
    TestStatus,
    check_uv_available,
    executed_versions,
    run_single_test,
    run_single_test_async,
    run_tests_parallel_async,
    run_tests_sequential,
    run_tests_sequential_async,
)
from testudos.multi_runner import MultiPackageRunner
from testudos.plan import (
    CommandValidationError,
    RunOptions,
    RunPlan,
    validate_test_command,
    validate_version,
)
from testudos.python_version import (
    InvalidPythonVersionError,
    PythonVersion,
    version_sort_key,
)
from testudos.runner import TestRunner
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
from testudos.workspace import (
    PackageResult,
    PackageSpec,
    WorkspaceConfig,
    WorkspaceResult,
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
    "TestResult",
    "TestStatus",
    "check_uv_available",
    "executed_versions",
    "run_single_test",
    "run_single_test_async",
    "run_tests_parallel_async",
    "run_tests_sequential",
    "run_tests_sequential_async",
    # Plan
    "CommandValidationError",
    "RunOptions",
    "RunPlan",
    "validate_test_command",
    "validate_version",
    # Python Version
    "InvalidPythonVersionError",
    "PythonVersion",
    "version_sort_key",
    # Runner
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
    # Workspace / multi-package
    "MultiPackageRunner",
    "PackageResult",
    "PackageSpec",
    "WorkspaceConfig",
    "WorkspaceResult",
]
