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

# Generate a justfile for your project
testudo init
```

## Documentation

- [Architecture Plan](docs/ARCHITECTURE.md) - Detailed design and component overview
- [Implementation Roadmap](docs/IMPLEMENTATION_ROADMAP.md) - Development phases and tasks

## License

MIT
