# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.20.0] - 2026-08-22

### Added
- Periodic dependency vulnerability scanning workflow (closes #37)
  - `.github/workflows/security.yml` runs [OSV Scanner](https://github.com/google/osv-scanner)
    against `uv.lock` weekly, on `pyproject.toml`/`uv.lock` changes, and via manual dispatch
  - Fails the workflow when known vulnerabilities are detected

### Security
- Bumped `click` (8.3.1 → 8.4.2), `idna` (3.11 → 3.19), `pygments` (2.19.2 → 2.21.0),
  and `pytest` (9.0.2 → 9.1.1) to patch vulnerabilities the new OSV Scanner workflow
  flagged in `uv.lock`

## [0.19.0] - 2026-08-22

### Added
- Explicit `--offline` mode flag (closes #29)
  - `testudos run --offline` and `testudos versions --offline` skip the
    endoflife.date API call entirely and use cached version data (even if
    expired) or the bundled `FALLBACK_VERSIONS` if no cache exists
  - Also enabled by setting the `TESTUDOS_OFFLINE` environment variable, or
    `offline = true` in `[tool.testudos]`
  - Prints an "Offline mode" info message when active

## [0.18.0] - 2026-08-22

### Added
- Machine-readable JSON output format (closes #26)
  - `testudos run --format json` outputs a JSON payload (`success`, `versions_tested`,
    per-version `results` with `success`/`return_code`/`duration`/`output`/`error`,
    and a `summary`) instead of Rich tables, and is emitted even when tests fail
    so CI/CD can parse it
  - `--output PATH` writes the JSON to a file instead of stdout (only valid with
    `--format json`)
  - `--dry-run --format json` prints the test plan as JSON instead of a Rich table
  - `--format json` is not currently supported together with `--coverage` or
    multi-package runs (`--package`/`--discover`)

## [0.17.0] - 2026-08-22

### Added
- Support for pre-release Python versions: alpha/beta/rc (closes #25)
  - `PythonVersion` now parses pre-release version strings like `3.14a1`, `3.14b2`,
    `3.14rc1` (and their `.0`-patched forms, e.g. `3.14.0rc1`), and orders them
    correctly (alpha < beta < rc < final)
  - `testudos run --python 3.14.0rc1` tests directly against a pre-release
    interpreter, same as any other explicit `--python` version
  - `--include-prerelease` CLI flag (on `run` and `versions`) and
    `include-prerelease` option in `[tool.testudos]` to include pre-release
    versions when auto-detecting compatible versions from `requires-python`

## [0.16.0] - 2026-08-22

### Added
- Progress display for sequential mode (closes #24)
  - Prints a "Testing Python X.Y..." line before each version starts
  - Prints a pass/fail result line with duration and a running `N/total completed` count after each version finishes
  - `--quiet` suppresses the "Testing Python X.Y..." header lines while still showing the compact result line
  - Existing test output streaming behavior is unchanged

## [0.15.0] - 2026-08-21

### Added
- Configurable coverage source directories (closes #22)
  - `--coverage-source`: Set source directories for coverage measurement (repeatable)
  - `coverage-source` option in `[tool.testudos]` in pyproject.toml
  - Defaults to `["src"]` when not specified, preserving existing behavior
  - Warns when a configured coverage source directory does not exist

## [0.14.0] - 2026-01-30

### Added
- Custom PyPI index URL support for private package repositories (closes #42)
  - `--default-index`: Replace PyPI as the default package index
  - `--index`: Additional package index URLs (repeatable)
  - `--find-links`: Local/remote directories for packages
  - `--no-index`: Disable registry indexes, use only find-links
  - `--index-strategy`: Strategy for multiple indexes (first-index, unsafe-first-match, unsafe-best-match)
  - All options available via CLI and `[tool.testudos]` in pyproject.toml

## [0.13.0] - 2026-01-23

### Added
- Shell completion support via Typer's built-in completion (resolves #21)
  - `--install-completion`: Install completion for the current shell
  - `--show-completion`: Show completion script for the current shell
- Automated release workflow that creates git tags and GitHub releases on merge to main
  - Extracts version from pyproject.toml and creates tag if it doesn't exist
  - Triggers existing PyPI publish workflow
- `CLAUDE.md` project guide for AI assistants with architecture, conventions, and commands
- README status badges for CI, PyPI version, Python versions, and license (closes #28)

## [0.12.0] - 2026-01-23

### Added
- `--color` / `--no-color` CLI flags to control colored output (resolves #20)
  - `--color`: Force colored output even when not connected to a TTY
  - `--no-color`: Disable colored output (useful for CI, piping, or accessibility)
  - Default behavior (no flag): Auto-detect based on terminal capabilities
  - Note: Rich also respects `NO_COLOR` and `FORCE_COLOR` environment variables

## [0.11.1] - 2026-01-23

### Fixed
- Fixed dependency installation for subject projects when using `uv run --isolated`
  - Previously, when the test command (e.g., pytest) was not a direct dependency of the
    subject project, uv would use a globally installed tool that ran in a separate
    environment without access to the project's dependencies
  - Now uses `--with <test_command>` flag to ensure the test command runs in the same
    isolated environment as the project, with full access to all dependencies
  - Also adds `--with coverage` when coverage mode is enabled

### Added
- Comprehensive test suite for dependency installation verification
  (`tests/test_dependency_installation.py`)

## [0.11.0] - 2025-12-27

### Added
- Test timeout configuration to fail tests that exceed a specified duration (resolves #23)
- `--timeout` / `-t` CLI option to set timeout in seconds per Python version
- `--no-timeout` CLI flag to disable timeout (overrides config file setting)
- `timeout` configuration option in `[tool.testudos]` section of pyproject.toml
- Clear timeout error messages indicating which version timed out

## [0.10.0] - 2025-12-27

### Changed
 - Renamed project to testudos

## [0.9.0] - 2025-12-27

### Added
- Strict mypy configuration with comprehensive type checking (resolves #27)
- Version bump validation script (`scripts/check_version_bump.py`)
- CI job to enforce version bump and changelog updates on PRs
- `just check-version` recipe for local validation

### Changed
- Migrated parallel execution to use only asyncio, removing ThreadPoolExecutor (resolves #19)
- `run_tests_parallel` replaced by `run_tests_parallel_async` in public API
- `runner.run()` now uses `asyncio.run()` internally for parallel execution

### Removed
- `run_tests_parallel` function (use `run_tests_parallel_async` instead)
- `concurrent.futures` dependency for parallel execution

### Fixed
- Type errors across codebase to satisfy strict mypy checks
- Added proper type annotations to nested async functions

## [0.8.0] - 2025-12-27

### Added
- GitHub Actions CI/CD workflow with lint, type-check, and test jobs
- Status check job for branch protection
- Local `justfile` for running CI commands during development

### Changed
- CI runs lint and type-check in parallel for faster feedback
- Optimized CI to reduce unnecessary workflow runs

## [0.7.0] - 2025-12-27

### Added
- Python 3.10 support - expanded compatibility from 3.11+ to 3.10+

### Changed
- Updated `requires-python` to `>=3.10`
- Added `tomli` as conditional dependency for Python < 3.11

## [0.6.0] - 2025-12-27

### Added
- Multi-package parallelism support for monorepos and workspaces
- `multi_runner` module for coordinating tests across multiple packages
- Enhanced UI for multi-package test progress display

## [0.5.0] - 2025-12-26

### Changed
- Removed `just` integration in favor of native testudos commands
- Simplified CLI interface - testudos now handles all commands directly

### Removed
- Justfile generation feature (Phase 4 functionality)
- `testudos generate` command

### Dependencies
- Bumped `typer` to >=0.21.0
- Bumped `rich` to >=14.0.0
- Bumped `httpx` to >=0.28.0
- Bumped `packaging` to >=25.0
- Bumped `pytest` to >=9.0.0
- Bumped `coverage` to >=7.13.0

## [0.4.0] - 2025-12-26

### Added
- Coverage aggregation across Python versions
- `testudos run --coverage` flag for collecting coverage data
- `testudos coverage combine` command for merging coverage from multiple versions
- `testudos coverage report` command with multiple format support (term, html, xml, json, lcov)
- `testudos coverage clean` command for removing coverage artifacts
- `--coverage-report` option for specifying report formats
- `--coverage-fail-under` option for enforcing coverage thresholds
- Coverage configuration options in `[tool.testudos]`

## [0.3.0] - 2025-12-26

### Changed
- Migrated parallel test execution from `ThreadPoolExecutor` to `asyncio`
- Improved architecture based on code review feedback
- Enhanced module separation and responsibility boundaries

### Fixed
- Various architectural improvements for better maintainability

## [0.2.0] - 2025-12-26

### Added
- Justfile generation for test commands (later removed in 0.5.0)
- Comprehensive test suite with high coverage
- Configuration validation with schema checking
- Input validation for safe command construction
- Warning system for unknown configuration keys

### Changed
- Polish and refinements across all modules
- Improved error messages and user feedback
- Enhanced documentation

## [0.1.0] - 2025-12-26

### Added
- Initial release of testudos
- Core Python version detection from `pyproject.toml` `requires-python` field
- Automatic fetching of supported Python versions from endoflife.date API
- 24-hour TTL caching for API responses with offline fallback
- Sequential test execution across Python versions
- Parallel test execution with `--parallel` / `-P` flag
- `--jobs` / `-j` option to limit parallel workers
- `--fail-fast` / `-f` flag to stop on first failure
- `--verbose` / `-v` flag for detailed output
- `--dry-run` / `-n` flag to preview commands
- `testudos run` command for executing tests
- `testudos versions` command to display compatible Python versions
- Configuration via `[tool.testudos]` in `pyproject.toml`
- Rich terminal UI with progress display
- Support for custom test commands and arguments

## [0.0.1] - 2025-12-18

### Added
- Initial project setup
- MIT License
- Architecture documentation and implementation roadmap
- Design decisions document

[0.13.0]: https://github.com/martinristovski/testudos/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/martinristovski/testudos/compare/v0.11.1...v0.12.0
[0.11.1]: https://github.com/martinristovski/testudos/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/martinristovski/testudos/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/martinristovski/testudos/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/martinristovski/testudos/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/martinristovski/testudoss/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/martinristovski/testudoss/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/martinristovski/testudoss/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/martinristovski/testudoss/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/martinristovski/testudoss/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/martinristovski/testudoss/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/martinristovski/testudoss/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/martinristovski/testudoss/compare/v0.0.1...v0.1.0
[0.0.1]: https://github.com/martinristovski/testudoss/releases/tag/v0.0.1
