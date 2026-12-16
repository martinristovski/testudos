# CLAUDE.md - Testudos Project Guide

This codebase is yours: what it's for and how it's built are your call, and you'll keep building on it.

## Project Overview

**Testudos** is a Python testing harness that runs test suites across multiple Python versions using `uv`'s isolated environments. It provides a lightweight alternative to Tox with automatic Python version detection.

**Key Features:**
- Automatically detects compatible Python versions (intersection of supported versions from endoflife.date API and `requires-python` from pyproject.toml)
- Sequential and parallel test execution
- Coverage collection and aggregation across versions
- Rich terminal UI with progress displays

**Repository:** https://github.com/martinristovski/testudos

## Public repository

The repository is public (since December 2026). Everything pushed is
published at once and for good: commits on any branch, pull request
descriptions, review comments, issues, CI logs and artifacts. Rewriting
history does not take a commit back -- GitHub keeps every pull request's
commits under `refs/pull/*`, which cannot be rewritten -- so a secret that
reaches a push is leaked: rotate it, and do not count on reverting or
force-pushing.

Before a commit, and before writing a pull request or comment:

- **No secrets or credentials,** real or real-looking. Test fixtures and
  examples use obvious placeholders -- `s3cr3t`, `user:token@`, hosts under
  `.example` -- and stay that way, so a scan's hits are all fixtures.
- **No personal or machine details:** email addresses, home directories and
  absolute paths, internal hostnames, private index URLs, a user's own
  project names. Paths in tests come from `tmp_path`.
- **No generated state:** `.testudos/` (it ignores itself), coverage data,
  JUnit reports, `dist/`, caches. `git status` before `git add -A`.
- **Read the diff for what it publishes,** not only for what it changes,
  then scan what is staged: `uvx --from detect-secrets==1.5.0
  detect-secrets-hook $(git diff --cached --name-only --diff-filter=d)`
  exits 1 on a finding. It flags the placeholder fixtures in `tests/` and
  `plan.py` too; check that every hit is one.
- **Vulnerabilities are private until fixed** (`SECURITY.md`): not in a
  public issue, pull request, commit message or CHANGELOG entry before the
  release that fixes it. Fix one in the advisory's temporary private fork.
- **Pull requests from forks are untrusted code.** CI runs them with a
  read-only token and no secrets; keep it that way -- no
  `pull_request_target`, no `${{ github.event.* }}` text interpolated into a
  `run:` step, no secret a fork's workflow run could reach.

## Tech Stack

- **Python 3.11+** (src-layout in `src/testudos/`)
- **typer** - CLI framework
- **rich** - Terminal formatting and progress displays
- **pytest** + **pytest-asyncio** - Testing (dev only; not runtime dependencies)
- **mypy** (strict mode) - Static type checking
- **ruff** - Linting and formatting
- **uv** - Package management and isolated environments (required at runtime)

## Development Commands

Use `just` for all development tasks:

```bash
just ci              # Full CI: lint, type-check, test, network-test, dogfood, check-changelog
just release X.Y.Z   # Prepare a release PR: file [Unreleased] under X.Y.Z, bump to it
just lint            # ruff check + format check
just type-check      # mypy src/
just test            # pytest with coverage
just dogfood         # Run testudos on itself (--parallel)
just fix             # Auto-fix linting issues
just install         # uv sync --extra dev
```

Direct commands:
```bash
uv run pytest                        # Run tests
uv run ruff check src tests scripts  # Lint
uv run mypy src                      # Type check
uv run testudos run                  # Run testudos
```

## Project Structure

```
src/testudos/
├── cli.py            # Typer CLI entry point
├── multi_cli.py      # The run path for one package or many (run_workspace, display)
├── coverage_cli.py   # Coverage settings, report rendering, `coverage` subcommands
├── runner.py         # High-level TestRunner orchestration
├── plan.py           # RunOptions/RunPlan, validation, build_test_command()
├── executor.py       # The execution engine (sequential/parallel)
├── process.py        # One subprocess to completion or timeout: process groups, bounded capture
├── cpus.py           # Usable CPUs, the default concurrency ceiling, xdist sizing
├── versions.py       # Version resolution with API caching
├── config.py         # Configuration loading from pyproject.toml
├── coverage.py       # Coverage collection and aggregation
├── _rcfile.py        # Not imported: run under coverage to write the run's rcfile
├── ui.py             # Rich-based UI components
├── python_version.py # Validated PythonVersion type
├── multi_runner.py   # Multi-package orchestration
├── workspace.py      # Workspace/monorepo data structures
├── changes.py        # --changed-since: which packages a change reaches
├── output.py         # --format json payload
├── github.py         # GitHub Actions groups, annotations, job summary
├── junit.py          # JUnit XML for versions pytest wrote none for
├── cli_common.py     # Shared CLI exit paths: error message, JSON error document, JSON writer
└── tools.py          # Pre-flight checks for uv/coverage, and process-tree termination

tests/                # one file per module where it has one, plus tests by subject (below)
docs/ARCHITECTURE.md  # Single design reference, with a decision log
```

## Code Style & Patterns

### Formatting
- **Line length:** 100 characters
- **Ruff rules:** E, F, I (isort), N (naming), W, UP (upgrades), B (bugbear), ARG (unused args)
- **MyPy:** Strict mode with all optional checks enabled

### Comments

Say what the code does and the constraint that shapes it -- "the whole group
is signalled because uv forks the interpreter" -- not the history of how it got
there. "Used to", "Regression:" and the bug that prompted a change belong in
the commit message, the CHANGELOG or the issue; link the issue if the history
matters. Trim narrative in a function when you are changing it anyway, rather
than in a sweeping pass.

### Key Patterns

1. **Version Resolution:**
   ```
   supported_versions (endoflife.date API v1) ∩ requires_python (pyproject.toml) = test_versions
   ```

2. **Type Safety:** All code uses type hints; dataclasses for data structures; enums for states

3. **Error Handling:** Exit codes are `cli_common.EXIT_*` (0 ok, 1 failed --
   setup failures and versions `--deadline` kept from starting included, 2 interrupted,
   3 could not run -- including a setup that failed only because uv has no download
   for that Python (`TestResult.uv_outdated`) -- 4 usage); pass `code=` to `fail()`, and
   classify a recorded exception with `exit_code_for()`. Two conventions, one
   per failure kind. Raise for
   problems that stop a run before it starts (`VersionResolutionError`,
   `ConfigValidationError`, `CommandValidationError`); return a result object
   (`TestResult`, `CoverageResult`) for problems that are part of the outcome.
   Do not add exception types nothing raises.

4. **Security:** Subprocess calls use list-based arguments (no `shell=True`), which is the whole
   control. Validation is not a second boundary: it catches values uv would misread (a leading
   `-`, a malformed version or requirement). Test arguments are passed through unfiltered.
   After a setup, the test phase runs `uv run --offline` without uv's credential
   variables (`plan.without_uv_credentials()`): the suite is untrusted code

5. **Caching:** File-based JSON cache at `~/.cache/testudos/` with 24-hour TTL

6. **One async execution path:** every version runs through
   `run_single_test_async()` / `process._run_process_async()`, in parallel
   (`run_tests_parallel_async()`) or in turn (`run_tests_sequential_async()`).
   The sync `run_single_test()` / `run_tests_sequential()` are `asyncio.run()`
   wrappers; streaming to the terminal is `capture=False`, not a second path

7. **One concurrency ceiling:** every package runs at once, and its versions
   may too, so both async paths take a shared `limiter`
   (`--max-concurrency`, default one per CPU) created once per run by
   `MultiPackageRunner.run_all_async()`. At most that many `uv` processes run
   at any moment, whatever the workspace looks like.

8. **One plan, one builder:** `RunOptions` (user intent) is merged with config
   into a `RunPlan` (what will happen) by `RunPlan.from_options()`. Both live
   in `plan.py`, below the executor that consumes them. The executor takes
   only a plan. Every `uv run` command comes from
   `plan.build_test_command()` — never construct one anywhere else, or
   dry-run and execution will drift apart.

## Testing Conventions

- A module's tests are in the file named for it where there is one
  (`test_executor.py` for `executor.py`, and for `plan`, `process` and `cpus`,
  which were split out of it; `test_cli.py` also covers `cli_common` and
  `runner` through the commands). The rest are by subject: `test_timeout.py`
  (real process trees), `test_dependency_installation.py` (the `network`
  suite), `test_untested_floor.py`, `test_coverage_source.py`,
  `test_integration.py`, `test_multi_package_ui.py`, and the checks on the
  repository itself (`test_docs.py`, `test_public_api.py`,
  `test_import_graph.py`, `test_stability.py`, the script tests)
- Import a name from the module that defines it: only `__init__.py` gathers
  names from other modules, for the public API, and `tests/test_import_graph.py`
  checks src/ and tests/. Patch a name in the module whose code uses it, e.g.
  `testudos.cpus._usable_cpus`
- The default suite is hermetic. `tests/conftest.py` stubs the endoflife.date
  API and redirects the version cache per test; the stub raises on any other
  host. A test that reaches the network belongs in the opt-in `network` suite
  and nowhere else — the stub only covers this process, so anything that
  really runs `uv` resolves from a package index where it cannot see.
- `pytest -m network` runs that suite (tests exercising the real `uv`
  boundary, and one checking the canned endoflife.date response against the
  live API, which the stub steps aside for); `addopts = -m 'not network'`
  deselects it by default, and CI runs it as its own step. Every run in it
  needs an explicit `timeout`: without one, an unreachable index hangs the
  job instead of failing it.
- Strip ANSI codes before asserting on Rich output: each test module that needs
  it defines its own `strip_ansi()`
- Use `CliRunner` from typer.testing for CLI tests
- Async tests work automatically (asyncio_mode="auto")
- Mock external dependencies (`versions._get_json`, subprocess) in tests

## CLI Commands

```bash
testudos run [PATH]           # Run tests across versions
testudos versions [PATH]      # Show which versions would be tested
testudos run --matrix MODE    # A CI matrix: packages x versions a run would test
testudos coverage combine     # Combine coverage data
testudos coverage report      # Generate coverage reports
testudos coverage clean       # Clean coverage files
```

Common flags: `--parallel`, `--max-concurrency`, `--timeout`,
`--coverage`, `--dry-run`, `--verbose`, `--offline`, `--include-prerelease`,
`--with`, `--format json`, `--package`, `--discover`, `--resolution`, `--no-sources`, `--no-editable`.

`--color` / `--no-color` are options on `testudos` itself and go **before** the
subcommand.

## Configuration

Testudos reads from `[tool.testudos]` in pyproject.toml:

```toml
[tool.testudos]
python-versions = ["3.11", "3.12", "3.13"]  # Override auto-detection
include-prerelease = false                   # Include unreleased cycles
include-variants = ["freethreaded"]          # Add X.Yt builds to auto-detection
allow-failure = ["prerelease"]               # Report, but never fail the run on, these
offline = false                              # Never call endoflife.date
strict-versions = false                      # Fail rather than use the fallback list
test-command = "pytest"
test-args = ["-v", "--tb=short"]
test-dependencies = ["pytest-asyncio"]       # Extra packages per isolated env
test-groups = ["test"]                       # [dependency-groups] to install
test-extras = ["test"]                       # Extras to install
locked = true                                # Fail if uv.lock is stale
require-pinned = true                        # Refuse unpinned --with requirements
untested-floor = "warn"                      # requires-python admitting EOL cycles
resolution = "locked"                        # or highest / lowest-direct
no-sources = false                           # ignore [tool.uv.sources]
editable = true                              # false: test the built wheel
parallel = true
max-concurrency = 4
coverage = true
timeout = 300                                # default 1800; 0 disables it
setup = true                                 # install each environment before its tests
setup-timeout = 900
```

`uv run --isolated` installs runtime dependencies plus the `dev` dependency
group (uv's default). Anything else the suite needs comes from `test-groups` /
`test-extras` (installed from `uv.lock`, pinned) or `test-dependencies` /
`--with` (resolved fresh, unpinned). This project uses `test-extras = ["dev"]`.

Indexes, `exclude-newer` and `python-preference` are uv's own settings
(`[tool.uv]`, `[[tool.uv.index]]`, `uv.toml`, `UV_*`): every uv testudos starts
inherits the environment and runs in the package's directory, so uv reads them
itself. Do not add a testudos option that only passes a value through to uv.
A `[tool.testudos]` key or `TESTUDOS_*` variable named for one of them is
refused with exit 4 (`config.REMOVED_UV_SETTINGS`).

## CI/CD

- **Changelog check:** a PR adds its entry under `## [Unreleased]` in
  CHANGELOG.md and leaves the version alone -- except one that changes only
  files outside the release, which needs nothing: `uv.lock` (Dependabot's
  weekly lock update), `tests/`, `scripts/`, `justfile`, `.gitignore`,
  `CLAUDE.md`, `docs/ARCHITECTURE.md` (`RELEASES_NOTHING` in
  `scripts/check_changelog.py`). CI, README and `docs/STABILITY.md` changes
  still need an entry
- **Releases are batched:** merging a change publishes nothing. A release is a
  PR made by `just release X.Y.Z` (version in pyproject.toml and uv.lock, and
  `[Unreleased]` filed under `[X.Y.Z]`); merging it tags and publishes, since
  `release.yml` releases any version that has no tag yet
- **Test Matrix:** the suite runs on 3.11 with an 80% coverage gate, as a step
  of the Checks job; dogfood covers every version endoflife.date supports that
  `requires-python` admits
- **Dogfood:** Every pull request runs testudos on itself. A push to main runs
  only Checks: the pull request already ran dogfood on the same code
- **CI spend:** Actions bills each job rounded up to a whole minute, so a few
  seconds of work goes in an existing job as a step, not a job of its own (the
  suite and the OSV scan are steps in Checks; the install check is one job).
  There is no aggregating job: a ruleset on main should require the `Checks`
  and `Self-Test (Dogfooding)` jobs themselves (it requires none yet, #402)
- **Publishing:** Automated PyPI release on version tags, gated on the install
  check, which builds the distributions that are published
- **Install check:** `install-check.yml` installs the built wheel with its
  dependency ranges resolved at their highest and lowest -- not from
  `uv.lock` -- and runs it against `.github/smoke-project`; weekly too. A
  last leg runs it with uv pinned to `executor.MIN_UV_VERSION`; raise both
  together (`tests/test_executor.py` fails otherwise).
  Never import a package testudos does not declare: typer 0.26 and later vendor
  click, so `import click` fails on a fresh install (`cli._click_exception()`)
- **Fallback list:** a yearly workflow (31 October) opens a PR updating
  `FALLBACK_VERSIONS`, and dispatches CI on it

## Stability

`docs/STABILITY.md` lists what callers may rely on -- commands and options,
`TESTUDOS_*` variables, `[tool.testudos]` keys, exit codes, JSON fields. Adding is fine; refresh the record with
`uv run python tests/test_stability.py --write`. Removing or changing any of it
needs a `### Breaking` section in the CHANGELOG entry (no deprecation period)
and a refreshed record; `tests/test_stability.py` fails otherwise.

## Important Notes

- Always validate version strings with `PythonVersion.parse()`, and sort them
  with `version_sort_key()` — a naive `int(v.split("."))` crashes on `3.14rc1`
- Pre-release cycles are excluded from auto-detection unless
  `--include-prerelease` is passed
- Fail-fast records skipped versions (`TestStatus.SKIPPED`) rather than
  dropping them from the results
- Coverage data stored in `.testudos/coverage/` directory; `.testudos/` writes
  its own `.gitignore` (`coverage.ensure_state_dir()`) and `--changed-since`
  never counts it as a change
- Coverage runs through uv on the host too (`coverage.coverage_command()`,
  `coverage_python()`, on testudos' own interpreter; reports, a run's and
  `testudos coverage report`'s, on the newest version that wrote data,
  `coverage.reporting_python()`), at one pinned version
  (`DEFAULT_COVERAGE_VERSION`, `TESTUDOS_COVERAGE_VERSION`); every command
  that installs it takes `coverage.coverage_requirement()`, which exempts the
  pin from uv's `exclude-newer`. `tests/conftest.py` points both host
  commands at the dev environment's coverage so the default suite stays hermetic
- Fallback versions `["3.11", "3.12", "3.13", "3.14", "3.15"]` used when API/cache unavailable
- `.github/workflows/update-fallback-versions.yml` refreshes that list every
  31 October through `scripts/update_fallback_versions.py`, which rewrites the
  line above too: keep its shape, or `tests/test_update_fallback_versions.py`
  fails
- The API is endoflife.date **v1** (`/api/v1/products/python`). v0
  (`/api/python.json`) is deprecated; do not go back to it
- Respects `NO_COLOR` and `FORCE_COLOR` environment variables
- Supported on Linux and macOS only: termination relies on POSIX process groups.
  `SIGTERM` / `SIGHUP` are turned into `SIGINT` by
  `tools.interrupt_on_termination_signals()`, so every stop takes the Ctrl-C path
