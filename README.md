# testudo

A testing harness for Python packages that is a thin wrapper around [just](https://just.systems/) and [uv](https://docs.astral.sh/uv/).

## Overview

Testudo simplifies running your Python package's test suite across multiple Python versions. It automatically determines which versions to test based on:

1. **Currently supported Python versions** - Fetched from [endoflife.date](https://endoflife.date/python)
2. **Your package's compatibility** - Parsed from `requires-python` in `pyproject.toml`

Only versions that are both *still supported by Python* and *compatible with your package* are tested.

## Quick Start

```bash
# Install testudo
uv tool install testudo

# Run tests on all compatible Python versions
testudo run

# Run tests in parallel for speed
testudo run --parallel

# See which versions would be tested
testudo versions

# Preview commands without running (dry-run)
testudo run --dry-run

# Generate a justfile for your project
testudo init
```

## Installation

```bash
# Using uv (recommended)
uv tool install testudo

# Using pip
pip install testudo
```

### Requirements

- Python 3.10+
- [uv](https://docs.astral.sh/uv/) - Fast Python package installer

## Usage

### Running Tests

```bash
# Run tests on all compatible versions (sequential)
testudo run

# Run tests in parallel
testudo run --parallel
testudo run -P

# Limit parallel jobs
testudo run --parallel --jobs 4
testudo run -P -j 4

# Test specific Python versions
testudo run --python 3.11 --python 3.12
testudo run -p 3.11 -p 3.12

# Fail fast (stop on first failure) - default in sequential mode
testudo run --fail-fast
testudo run -f

# Continue on failures
testudo run --no-fail-fast
testudo run -F

# Verbose output
testudo run --verbose
testudo run -v

# Dry run - show what would be executed
testudo run --dry-run
testudo run -n

# Test a specific project directory
testudo run ./path/to/project
```

### Test Coverage

Testudo can collect and aggregate test coverage data across all Python versions:

```bash
# Run tests with coverage collection
testudo run --coverage

# Run with coverage and generate HTML report
testudo run --coverage --coverage-report html

# Run with coverage threshold (fail if below 80%)
testudo run --coverage --coverage-fail-under 80

# Multiple report formats
testudo run --coverage --coverage-report html --coverage-report xml

# Available report formats: term, term-missing, html, xml, json, lcov
```

#### Coverage Commands

Manage coverage data manually:

```bash
# Combine coverage from multiple Python versions
testudo coverage combine

# Generate coverage report
testudo coverage report
testudo coverage report --format html

# Clean coverage data
testudo coverage clean
```

#### Installing Coverage Support

Coverage collection requires the `coverage` package:

```bash
# Install testudo with coverage support
pip install testudo[coverage]

# Or add coverage to your project dependencies
uv add coverage
```

### Viewing Versions

```bash
# Show versions that would be tested
testudo versions

# Show versions for a specific project
testudo versions ./path/to/project
```

### Generating Justfile

```bash
# Generate a justfile for your project
testudo init

# Generate with parallel execution
testudo init --parallel

# Force overwrite existing justfile
testudo init --force

# Initialize specific project
testudo init ./path/to/project
```

## Configuration

Configure testudo in your `pyproject.toml`:

```toml
[project]
requires-python = ">=3.11"

[tool.testudo]
# Optional: Override auto-detected Python versions
python-versions = ["3.11", "3.12", "3.13"]

# Test command to run (default: "pytest")
test-command = "pytest"

# Additional arguments for test command
test-args = ["-v", "--tb=short"]

# Run tests in parallel by default
parallel = false

# Maximum parallel jobs (default: number of versions)
max-jobs = 4

# Coverage options
coverage = true                     # Enable coverage collection
coverage-combine = true             # Combine coverage from all versions
coverage-report = ["html", "xml"]   # Report formats to generate
coverage-fail-under = 80            # Fail if coverage below threshold
```

### Configuration Validation

Testudo validates your configuration on load and will:
- **Error** on invalid types or values
- **Warn** on unknown configuration keys

## How It Works

Testudo uses `uv run --isolated` to create ephemeral, isolated environments for each Python version. This ensures:

1. **Clean test environments** - No leftover state between versions
2. **Fast execution** - uv's caching makes environment creation nearly instant
3. **No version conflicts** - Each version is completely isolated

### Example Command

For Python 3.11, testudo runs:
```bash
uv run --isolated --python=3.11 pytest
```

## Features

- **Automatic version detection**: Fetches supported versions from endoflife.date API
- **Smart caching**: 24-hour TTL cache for API responses with offline fallback
- **Parallel execution**: Run tests concurrently with live progress display
- **Coverage aggregation**: Collect and combine coverage data across all Python versions
- **Dry-run mode**: Preview commands without execution
- **Configuration validation**: Schema validation for `[tool.testudo]` settings
- **Justfile generation**: Generate `just` recipes for your project
- **Input validation**: Safe command construction with validation

## Documentation

- [Architecture](docs/ARCHITECTURE.md) - Detailed design and component overview
- [Implementation Roadmap](docs/IMPLEMENTATION_ROADMAP.md) - Development phases and tasks
- [Future Enhancements](docs/ISSUES.md) - Planned features and issue descriptions

## Development

```bash
# Clone the repository
git clone https://github.com/your-username/testudo.git
cd testudo

# Install dependencies
uv sync

# Run tests
uv run pytest

# Run testudo on itself
uv run testudo run
```

## License

MIT
