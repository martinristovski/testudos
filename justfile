# Run all CI checks (lint, type-check, test, network-test, dogfood, check-version)
ci: install lint type-check test network-test dogfood check-version

# Run linting checks (ruff check + format check)
lint:
    uv run ruff check src tests
    uv run ruff format --check src tests

# Run type checking with mypy
type-check:
    uv run mypy src

# Run tests with coverage.
#
# -n 16 on a 4-core box is deliberate over-subscription: the suite is
# sleep-bound, not CPU-bound (60s wall for 13s of CPU -- the timeout and
# process-tree tests wait on real clocks), so workers past the core count
# overlap the waiting rather than compete for it. Takes the suite from ~68s
# to ~23s, which is what drops each CI matrix job under the billed minute.
test:
    uv run pytest -n 16 --cov=src/testudos --cov-report=xml --cov-report=term-missing --cov-fail-under=80

# Run the tests that really invoke uv, and so resolve packages from PyPI.
# Deselected from `just test` so their cost is opted into, not paid silently.
network-test:
    uv run pytest -m network -v

# Run testudos on itself (dogfooding)
dogfood:
    uv run testudos run --parallel

# Fix linting issues automatically
fix:
    uv run ruff check --fix src tests
    uv run ruff format src tests

# Check version bump and changelog entry
check-version:
    uv run scripts/check_version_bump.py

# Install dev dependencies
install:
    uv sync --extra dev
