# Run all CI checks (lint, type-check, test, network-test, dogfood, check-changelog)
ci: install lint type-check test network-test dogfood check-changelog

# Run linting checks (ruff check + format check)
lint:
    uv run ruff check src tests scripts
    uv run ruff format --check src tests scripts

# Run type checking with mypy
type-check:
    uv run mypy src

# Run tests with coverage, the way CI runs them. Why -n 8 --dist worksteal:
# beside [tool.testudos] test-args in pyproject.toml.
test:
    uv run pytest -n 8 --dist worksteal --cov=src/testudos --cov-report=term-missing --cov-fail-under=80

# Run the tests that really invoke uv, and so resolve packages from PyPI.
# Deselected from `just test` so their cost is opted into, not paid silently.
network-test:
    uv run pytest -m network -v

# Run testudos on itself (dogfooding)
dogfood:
    uv run testudos run --parallel

# Fix linting issues automatically
fix:
    uv run ruff check --fix src tests scripts
    uv run ruff format src tests scripts

# Check the CHANGELOG: an entry under [Unreleased], or a release's notes filed
check-changelog:
    uv run scripts/check_changelog.py

# Cut a release: file [Unreleased] under VERSION and bump to it (then open a PR)
release version:
    uv run python scripts/release.py {{version}}

# Record the stable surface after adding to it (docs/STABILITY.md)
stable-surface:
    uv run python tests/test_stability.py --write

# Install dev dependencies
install:
    uv sync --extra dev
