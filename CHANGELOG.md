# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Breaking
- `--discover` now names a malformed candidate pyproject.toml and exits 4
  before running or emitting a partial matrix. Use `--exclude` to skip
  intentionally invalid fixtures (#494).
- JSON schema 4 includes coverage failures in workspace package `success`,
  `passed_packages` and `failed_packages`. Update schema checks and use
  per-version results for test-only counts. An interrupted run reports
  `success: false` even during reporting. Coverage includes `fail_under`
  only when a threshold was evaluated (#491, #506).

### Added
- `SECURITY.md`: report a vulnerability privately through the repository's
  Security tab, not in a public issue; fixes go into the next release only;
  and what counts as a vulnerability in testudos -- a value reaching a process
  other than as one argument, or a credential reaching the test phase or
  printed unredacted -- and what does not: what a test suite or the project's
  build code does when it runs. Linked from the README.

### Fixed
- Packages whose names become identical when formatted for file paths
  now get distinct matrix IDs and absolute JUnit report directories, in
  either selection order (#496).
- A failed coverage fragment merge fails the run even when the remaining
  measurements clear the threshold. A version whose tests failed under
  `allow-failure` warns instead. The report keeps the partial diagnostics
  and the failed version's original files for investigation (#492).
- Under `--coverage`, a pytest-cov threshold written in `test-command`
  (`pytest --cov-fail-under=100`) or in a `pytest.toml` / `.pytest.toml` is
  applied, as one in the other pytest configuration files, `PYTEST_ADDOPTS` or
  the test arguments already was. testudos switches pytest-cov off and applies
  its threshold itself, but did not look in these places, so a project gated
  there passed at any percentage. `--cov` in them is seen too, so the run no
  longer lets pytest-cov take over its data file. `testudos coverage report`
  reads the threshold the same way, and exits 4 when `test-command` cannot be
  parsed (#486).
- That threshold comes from the file pytest itself reads: the one `-c` /
  `--config-file` names, else the one the installed pytest finds. pytest 9
  reads `pytest.toml`, `.pytest.toml` and `[tool.pytest]` and pytest 8 does
  not, so where that changes the threshold a run asks each environment which
  pytest it holds. When it cannot tell, and in `testudos coverage report`,
  coverage is held to the highest threshold either would enforce (#486).
- `--require-pinned`, the warning about unpinned requirements and
  `unpinned_dependencies` in the JSON no longer miss two kinds of open
  requirement. One whose package `uv.lock` pins at a version it does not
  admit -- `--with 'pytest>=9'` over a locked 8.3.5 -- counted as locked,
  though uv resolves it to the newest release. And a wildcard, `pytest==8.*`,
  counted as an exact pin. Under `--require-pinned` both now exit 4 before
  anything runs. A requirement that admits the locked version, `pytest>=8`
  or a bare `pytest`, still counts as pinned, since uv takes that version.
  Requirements, pins and a forked lock's entries count only for the Pythons
  tested that their markers apply to: `pytest==8.3.5; python_version < '3.12'`
  pins nothing on 3.12 (#487).
- `--no-editable` tests the built wheel when the test command is a Python
  script beside the package: `python check.py`, `./check.py` or the same under
  `--coverage`, in a flat layout. Python puts a script's own directory first on
  `sys.path`, so it imported the checkout and a file the wheel leaves out went
  unnoticed. Such a command now runs with `PYTHONSAFEPATH=1`, as
  `python -m ...` already did, and so do `python -c ...` and `-m` after other
  interpreter options (`python -u -m pytest`). A script there can no longer
  import a module next to it that is not installed; set `PYTHONSAFEPATH=`
  (empty) to restore Python's usual path. A script in another directory, or
  at the root of a `src/` layout, runs as before; a `src/` of C or Rust beside
  a root-level package is not one (#488).
- Coverage of a cycle and of one of its patch releases are kept apart.
  `testudos run -p 3.12 -p 3.12.14 --coverage` kept only `.coverage.3.12`, with
  both versions' measurements folded into it, and a later run of 3.12 alone
  deleted what 3.12.14 or 3.12.14rc1 had saved for `testudos coverage combine`:
  `.coverage.3.12.14` was taken for one of 3.12's parallel-mode fragments. Each
  data file now belongs to the one version it was written for. coverage 7.15 and
  later made the same mistake when reporting on 3.12, in a run or in
  `testudos coverage report`: every report merged 3.12.14's data in and deleted
  the file. Reports no longer see it (#489).
- `--discover` finds a package in a directory whose name is not plain ASCII
  (`café/`), and `--changed-since` counts a change to a file with such a name
  against the package it is in. git quotes these names in what it lists by
  default, so the package was left out of the run and its matrix without a
  word, and the change was taken for one outside every package, or missed by an
  `ignore` rule. A reason `--verbose` and `affected_by` give shows an
  unprintable character in a file name escaped (#490).

## [0.76.0] - 2026-12-15

### Changed
- Python API: `TestResult` stores how a version ended -- `ending`, an
  `Ending`, and for a failure stopped by something other than its suite's
  exit code, `cause`, a `Cause` -- and is built with them:
  `TestResult(..., success=False, setup_failed=True)` is now
  `TestResult(..., ending=Ending.SETUP_FAILED)`. `success`, `skipped`,
  `setup_failed`, `interrupted`, `deadline_reached`, `timed_out` and
  `uv_outdated` are read-only properties of the two, and a cause on anything
  but a failure raises `ValueError`. `Ending` and `Cause` are exported from
  `testudos`. The `--format json` output is unchanged.

### Fixed
- A version whose tests could not start -- its directory gone, or no uv with
  `setup = false` -- reads "failed (did not start)", and one that raised while
  it ran "failed (error)", in the results table, the progress and the step
  summary, rather than "failed (exit code: -1)". Its GitHub annotation gives
  the reason rather than "exit code -1", and a setup that could not start
  reads "setup failed (did not start)".
- A `uv python list` that failed, timed out or raised was kept for the rest
  of the process, so a uv too old for a version's Python was reported as an
  ordinary setup failure (exit 1, not 3) by every version after it; and a
  read that raised was raised again into each version that asked, which
  then read "failed (exit code: -1)" with the exception in place of uv's
  output. Only a read that worked is kept now: the next version to ask reads
  it again, and a read that raised leaves an ordinary setup failure.

## [0.75.2] - 2026-12-14

### Fixed
- A SIGTERM or SIGHUP that arrives while a run is stopping on Ctrl-C no
  longer cuts that stop short. Termination signals were ignored once a
  termination signal had stopped the run, but not once a Ctrl-C had, so the
  SIGTERM a cancelled CI job sends after its SIGINT was raised as a second
  Ctrl-C, which ends the stop at once: suites still tearing down -- fixture
  teardown, writing coverage data -- were killed half way. A second Ctrl-C
  still ends the stop, so a person can insist.
- The results table of an interrupted workspace run reads `INTERRUPTED` for
  a package stopped before it finished with nothing failed, rather than
  `FAILED` beside a failure count of 0. A package with a failure still reads
  `FAILED`.
- The live table of a workspace run shows a package that cannot be planned
  as "✗ Not planned" for the whole run. It read "○ Initializing..." when its
  configuration would not load or its versions would not resolve, "○
  Pending" when its command is invalid, and with `--verbose` it had no row.

## [0.75.1] - 2026-12-06

### Changed
- CI runs `astral-sh/setup-uv` v10.4.0 (was v10.3.3) in every workflow,
  the install check that gates publishing included, and the OSV scanner
  v2.7.1 (was v2.7.0) (#461).

### Fixed
- With `--deadline` and coverage in a workspace, a package still waiting for
  one of the run's slots when reporting's cut-off passed could start a
  coverage command anyway, only for it to be stopped at once. Every
  package's cut-off is the same moment, and the package ahead, cut off by
  its own, could free the slot before the waiting one's had fired. A
  package now checks the cut-off once it has a slot, as a version checks
  the deadline (#476).
- With `--junit-xml` and a report directory kept between runs (Jenkins,
  GitLab, a developer's machine), a version that never started -- skipped by
  fail-fast, kept from starting by `--deadline`, or interrupted first -- no
  longer keeps an earlier run's report. Each version removed its report as
  it started, so one that never started kept the old one: testudos wrote no
  report of its own for it, `junit_xml` in the JSON named the old file, and
  its old failures were annotated on GitHub. Every planned version's report
  is now removed before the first version starts (#462).
- The live table of a workspace run (one row per package) no longer shows a
  version allowed to fail (`allow-failure`) as a red failure: it is counted
  apart, in yellow -- "✓ 2 passed, 1 allowed to fail" -- as the per-version
  tables and the line-per-event progress already showed it, and a package
  whose only failures are allowed no longer reads as failed (#463).
- On GitHub Actions, an interrupted run ends the log group of the version
  it stopped before reporting. It ended only the block that keeps the
  suite's output from being read as workflow commands, so the results
  table and warnings were folded into that version's collapsed group, in a
  one-package run without `--parallel`, or when reporting the output of
  what failed was interrupted (#464).
- Without `--parallel`, an error inside one version -- writing `.testudos/`
  into a directory that cannot be written, say -- is that version's
  failure, as it already was with `--parallel`. It escaped the run with
  every finished version's result: a one-package run was reported as a
  crash (exit 3) with no results, and in a workspace the package read as not
  run, though versions before it had passed (#465).
- Python API: `run_single_test()` and `run_single_test_async()` write the
  coverage config the command names (`.testudos/coverage/coveragerc`) for
  their own plan. They wrote it only when none was there, so a version run
  on its own used an earlier run's -- one measuring another
  `coverage-source`, one written for the editable install under
  `editable = False`, whose missing `[paths]` alias left combining unable to
  find the files, or one predating a change to the project's coverage
  configuration. The executors still write it once for all their versions,
  and say so with the new `run_config_written=True` (#466).
- Python API: `MultiPackageRunner.version_source` resolves the workspace's
  supported-version list when asked first, as `version_warnings` does. It
  read `None` on a fresh runner, and the real source once another getter had
  run; its docstring named an `initialize()` that does not exist (#467).

## [0.75.0] - 2026-11-24

### Breaking
- `--deadline` and `TESTUDOS_DEADLINE` refuse a number with no unit after
  `h` or `m`, exit 4: `1h30` meant one hour and 30 *seconds*, failing a run
  29.5 minutes before the hour and a half it reads as. Write `1h30m`. A
  number on its own (`90`) is still seconds, and only ASCII digits count
  (#435). The error says which number needs a unit.
- Python API: everything that takes `capture_output` defaults to capturing,
  so a version's output is in its result. `run_single_test()`,
  `run_tests_sequential()` and `TestRunner.run()` (through
  `RunOptions.capture_output`) streamed it to the terminal by default, the
  opposite of their async counterparts; pass `capture_output=False` to
  stream. `TestRunner.run_async()` acts on `RunOptions(capture_output=False)`
  in a sequential run, which it ignored, and `TestRunner.run()` is now
  `run_async()` under `asyncio.run()`. The CLI is unchanged (#436).

### Security
- Combine and report no longer give uv's index credentials to the project's
  coverage plugins. With `[tool.coverage.run] plugins` set, they run in a
  version's environment, `--offline` after a setup, and coverage imports
  the plugins there; the test phase run the same way already got the
  environment without `UV_INDEX_*` passwords, tokens, or the userinfo in
  index URLs, and now so do they (#446).

### Changed
- A fallback warning about the version matrix is printed once per run. A
  workspace whose packages name their versions and allow pre-releases to
  fail printed it once per package (#437).
- Python API: version resolution prints nothing. The warning about a
  degraded matrix is `VersionResolution.warning`, also
  `TestRunner.version_warning` and `MultiPackageRunner.version_warnings`,
  for the caller to show. `get_supported_versions()` and
  `resolve_test_versions()` return only the list, so their warning is no
  longer seen: call `get_supported_versions_with_source()` and pass its
  versions as `supported=` to have both. `change_impact`, `ChangeImpact` and
  `ChangeDetectionError` moved from `testudos.workspace` to the new
  `testudos.changes` (#437).
- `testudos run` and the `coverage` commands ask `uv --version` once before
  starting, where they asked twice (#438).
- Python API: `check_coverage_available()` is removed; it was
  `check_uv_available()` under another name, which now reads the answer the
  run's own check got rather than starting `uv --version` again.
  `tools.tool_available()` is removed: `tool_version()` is not None is the
  same question. `Headline.what` is an `Ending` (a `StrEnum`, so it still
  reads as "passed", "setup failed", ...) (#438).
- Internal: every reader of a pyproject.toml walks its tables with
  `config.toml_table()` and `toml_strings()`; the suite's xdist flags are
  explained once, in pyproject.toml; `scripts/` is linted, locally and in
  CI (#438).

### Fixed
- A bad `TESTUDOS_DEADLINE` is reported as that variable, not as
  `--deadline`, which the user never passed; and a deadline too long to
  count is a usage error (exit 4) rather than a crash (#450).
- A suite's captured output between 512 KiB and 1 MiB, kept whole, no longer
  shows a non-ASCII character that straddled 512 KiB as two `�`: the two ends
  testudos keeps were decoded apart even when nothing between them was
  dropped (#448).
- In a workspace whose packages name their versions and allow pre-releases
  to fail, the supported-version list is fetched once for the run rather
  than once per such package, each of which paid the full retry budget in
  turn when endoflife.date was unreachable. When the list falls back to the
  bundled one, those packages are told what that costs them -- no named
  version counts as a pre-release, so `allow-failure = ["prerelease"]` lets
  none of them fail -- rather than that their matrix is a guess (#451).
- `--changed-since` follows a `[tool.uv.sources]` entry given as a list of
  sources with markers, as uv allows: a change under its local `path` reaches
  the package. It read only a single table, so the path was missed unless
  the local package's name matched the key. A `dynamic` entry that is not a
  string, in any package of the repository, no longer crashes it (#449).
- A malformed `[tool.uv.workspace]` -- an `exclude` that is not a list, say --
  is reported as `[tool.uv.workspace]`; the error named
  `[tool.testudos.workspace]`, a table the project may not have (#438).
- `testudos coverage combine` and `coverage report` exit 3 when uv is
  missing, as `run` does and docs/STABILITY.md promises; they exited 1, the
  code for failing tests.
- A coverage combine that fails says so once: its error was printed as
  "Failed to combine coverage: Failed to combine coverage: ...".
- Coverage reporting no longer crashes on a report, or a combine message,
  that is not valid UTF-8; the bytes are replaced.
- A version whose run raised in a parallel run is marked as an allowed
  failure when `allow-failure` covers it, as every other failure is.
- `testudos run --help` no longer shows `--jobs`, which 0.74.0 removed.
- A version whose directory does not exist -- a workspace member removed
  during the run, or a path handed to the Python API -- says so; it was
  reported as "uv not found", with advice to install uv (#434). Neither
  coverage nor a JUnit report recreates the directory any more, which hid
  the problem behind uv's own error from an empty directory; a file in its
  place is reported too; and the reason is printed when the suite's output
  was streamed.
- Coverage commands on the host -- reading the project's config, combine,
  each report -- stop the way a version's tests do: SIGTERM on a timeout,
  SIGINT when the run is interrupted or reporting is cut off, and a grace
  period before SIGKILL, where they were killed at once; what they print is
  capped, and a timeout says the last thing uv printed. The totals are read from a file
  rather than from what coverage prints, which the cap would cut short on a
  large project (#432).
- A combine that fails -- an input it could not read, a non-zero exit, a
  timeout, an interrupt -- no longer leaves `.coverage.combined` behind.
  `testudos coverage report` read that partial file first and judged
  `--fail-under` on the versions that were left (#447).

## [0.74.0] - 2026-11-15

### Breaking
- `--jobs` / `-j`, `TESTUDOS_JOBS` and `max-jobs` are removed. `--parallel`
  runs a package's versions at once and `--max-concurrency` (`-C`,
  `TESTUDOS_MAX_CONCURRENCY`, `max-concurrency`) is the one ceiling on what
  runs at once: `--jobs` could only lower a package's share under it. Use
  `--max-concurrency` where you used `--jobs`. The key and the variable stop
  the run, exit 4, naming it (#413).
- `coverage-combine` is removed. Coverage from several versions is always
  combined; with it off, a run reported its first version alone. The key
  stops the run, exit 4; delete it (#413).
- `--no-timeout` and `TESTUDOS_NO_TIMEOUT` are removed. `--timeout 0` (or
  `TESTUDOS_TIMEOUT=0`) runs without a timeout, as `timeout = 0` in
  `[tool.testudos]` always has. The variable stops the run, exit 4 (#413).
- JSON: the dry-run document no longer has `max_jobs`, and `schema` is 3.
- Python API: `RunOptions.max_jobs`, `RunOptions.no_timeout`,
  `RunPlan.max_jobs`, `TestudosConfig.max_jobs` and
  `TestudosConfig.coverage_combine` are removed.

### Security
- The publish workflow refuses any ref but the release's own tag. It could
  be dispatched by hand against a branch, which built and published that
  branch with that branch's copy of the workflow; it now publishes only on
  a tag, and only when the tag names the version that was built. Three
  repository settings close the rest and are the owner's to make (#402).
- The suite no longer sees `UV_GITHUB_TOKEN`, `UV_API_KEY`, `UV_AUTH_TOKEN`,
  `PYX_API_KEY` or `PYX_AUTH_TOKEN`, nor a credential written into
  `UV_PYTHON_INSTALL_MIRROR`, `UV_PYPY_INSTALL_MIRROR` (and uv's other
  `*_INSTALL_MIRROR` variables) or `UV_PUBLISH_URL`. The test phase already
  dropped uv's index and publish credentials; these are uv's too, and a
  mirror behind a token is a common organisation setup (#409).

### Changed
- Docs: the README has a contents line under the overview, and no longer
  says an unrecognised key is a warning (an error since 0.73.0) or lists the
  `TESTUDOS_*` variables, a list that had fallen behind `testudos run
  --help`, which it now points to (#414).
- Internal: the timings quoted for testudos' own CI are the runner's. 0.73.0's
  entry gave 28 seconds for the suite and 85 for the dogfood run, measured
  on a developer's machine held to two CPUs; on GitHub's runner the suite
  takes 55-85 seconds and the dogfood run 162-259, about what they took
  before, because there the suite is bound by its CPUs and not by its
  sleeping tests. `--dist worksteal` stays; `--max-concurrency 3` on the
  dogfood step, which bought nothing there, is removed (#412).
- Docs: the CI examples start testudos with `exec`. GitHub's runner signals
  a cancelled step's shell and nothing else, and bash does not pass the
  signal on, so a cancelled job wrote no summary, JUnit or JSON and left its
  suites running; with `exec` testudos is the process signalled, stops them
  and reports what finished. Checked by signalling a step's shell locally,
  not yet on a runner (#405).
- Docs: the fan-out recipe no longer passes main untested. It had
  `--changed-since origin/main` in the plan step, which on a push to main
  compares main with itself, plans an empty matrix and skips the tests; it
  now takes the base from `TESTUDOS_CHANGED_SINCE`, set only on a pull
  request. It gains a `tests-pass` job, the one check a branch rule can
  require, and says how the legs run without a threshold
  (`--coverage-fail-under 0`: a project's own threshold otherwise fails
  each single-version leg since 0.73.0) and where a monorepo's coverage
  artifacts go (each package's own directory; in one, they overwrite each
  other) (#404).

### Fixed
- `--changed-since` follows a package name declared twice to every package
  that declares it. With an example or fixture named after a real package,
  only the first was followed, and a dependent reached through the real one
  could be reported as not affected (#411).
- `--discover` no longer tests a workspace root that has `[build-system]`
  and no `[project]`. 0.73.0 counted any `[build-system]` as a package; it
  now counts beside a `setup.py` or `setup.cfg`, where the metadata is
  (#411).
- `--exclude .` leaves the root out of `--discover`, for a root that is a
  project only to hold the workspace (#411).
- A run of the project's whole matrix deletes the coverage data and JUnit
  reports an earlier run left for versions it no longer tests. Where
  `.testudos/` is kept between runs -- Jenkins, GitLab, `actions/checkout`
  with `clean: false`, a developer's machine -- `testudos coverage combine`
  folded a dropped version's data in, so `coverage report --fail-under`
  could pass on an old run's numbers, and a report viewer showed results
  for a version that had not run. A run given its versions with `--python`
  leaves other versions' files alone, so legs run one at a time still
  combine (#410).
- `--no-editable` sets `PYTHONSAFEPATH` only for a command that would import
  the project root: `python -m ...`, or any console script under
  `--coverage`. 0.73.0 set it for every suite, and every process a suite
  starts inherits it, so a test running `python tools/script.py` failed to
  import the modules beside the script. A plain `pytest` run is no longer
  affected; under `--coverage`, `PYTHONSAFEPATH=` (empty) in the job restores
  Python's usual path, and the README says what that costs (#408).
- With coverage plugins, a version whose tests had to run online (uv keeps
  no cache, or a requirement does not resolve offline) is combined and
  reported online too. 0.73.0 built the reporting environment offline
  regardless, so such a run passed its tests and then failed with "No
  coverage data files found" (#406).
- `testudos coverage combine` and `report`, when they fail in a project with
  coverage plugins, say that their environment comes from `[tool.testudos]`
  alone: a plugin the run installed with `--group`, `--extra` or `--with`
  is missing there, and coverage's `ModuleNotFoundError` did not say why
  (#406).
- With `--coverage`, pytest-cov is recognised in pytest configuration above
  the package. pytest reads the first directory from the package upward that
  holds its settings, and testudos read the package's own only, so in a
  monorepo with `--cov` in the repository root's `addopts` a package still
  reported 0%, and the root's `--cov-fail-under` was not applied (#403).
- A `--cov-fail-under` in the run's test arguments (`test-args`, or after
  `--`) is applied as the threshold. 0.73.0 switched it off with `--no-cov`
  and did not carry it over, so a suite that failed below it under 0.72
  passed (#403).
- The JSON for a run of one named package in which `--changed-since` leaves
  nothing to test is that run's document with nothing in it (`results`,
  `versions_tested`), not a workspace's (`packages`). 0.73.0 gave it the
  workspace's shape whatever the run was, so a consumer reading `results`
  still failed on the pull requests that changed nothing (#407).

## [0.73.0] - 2026-11-14

### Breaking
- With `--coverage`, branch coverage is your coverage configuration's choice.
  testudos always passed `--branch`, so a project that measures lines got a
  different, lower percentage than its own `coverage run` (100% of lines read
  as 80% with three one-sided `if`s). Set `[tool.coverage.run] branch = true`
  to keep measuring branches; a `--coverage-fail-under` calibrated on the old
  number may need raising (#374).
- With `--coverage` and no threshold of testudos' own, your coverage
  configuration's `[report] fail_under` is applied, by a run and by `testudos
  coverage report`. It was switched off without a word, so a project gating
  on it passed at any percentage; such a run now fails below it, exit 1, and
  the JSON's `fail_under` names it. `--coverage-fail-under`,
  `TESTUDOS_COVERAGE_FAIL_UNDER` and `coverage-fail-under` still win (#374).
- An unknown `[tool.testudos]` key is an error (exit 4), not a warning. A
  mistyped `strict_versions`, `require_pinned` or `coverage-fail_under` left
  the check off and the run green; in a workspace root that is not itself a
  package, where shared settings go, it was not even warned about. The error
  names the nearest key: `Unknown configuration key: 'strict_versions' (did
  you mean 'strict-versions'?)`. A configuration that only warned before now
  stops the run until the key is fixed or removed (#369).
- Python API: `TestudosConfig.warnings` is removed, and `validate_config()`
  returns nothing; an unknown key raises `ConfigValidationError`.

### Changed
- Docs: combining coverage from fanned-out jobs needs the jobs' checkout path,
  or coverage's `[paths]` setting where the jobs do not share one
  (self-hosted runners, GitLab, Jenkins): the README says so and gives the
  setting. Without it, one file measured in two jobs was reported as two,
  and the percentage was wrong (#377).

### Fixed
- A project that sets its coverage threshold in pytest's options
  (`addopts = "--cov=pkg --cov-fail-under=80"`) keeps it under `--coverage`.
  `--no-cov` switches pytest-cov off, its `--cov-fail-under` included, so
  with no threshold of testudos' own the run now applies that number itself,
  ahead of the coverage configuration's `fail_under`; `testudos coverage
  report` and the JSON's `fail_under` do the same.
- The JSON for a run in which `--changed-since` leaves nothing to test has
  the fields every other run's has: an empty `packages`, a zero `summary`,
  `generated_by` and an empty `affected_by`, beside `not_affected`. It had
  only `schema`, `success` and `not_affected`, so a consumer reading
  `packages` failed on exactly the pull requests that changed nothing (#380).
- `require-pinned` accepts a test runner pinned in `test-dependencies`.
  `test-dependencies = ["pytest==8.4.2"]` was refused -- "pytest would be
  resolved outside the lockfile" -- and warned about on every run, because
  the test command adds a bare `pytest` beside it; the pin decides the
  version, so nothing is unpinned (#379).
- `--discover` reads a workspace's `exclude` as uv does, as globs from the
  root. It was read as a gitignore pattern, where a bare name matches at any
  depth, so `exclude = ["seeds"]` dropped `packages/seeds`, which uv keeps a
  member, and the package went untested (#378).
- `--discover` warns about a project in the repository that the workspace's
  `members` and `exclude` do not mention: it was skipped with nothing saying
  so (#378).
- `--discover` without a workspace definition no longer takes a
  `pyproject.toml` holding only a tool's settings (`docs/pyproject.toml` with
  `[tool.ruff]`) for a package to test. A package is a file with `[project]`,
  `[tool.poetry]` or `[build-system]` (#378).
- Where stdout is not a terminal -- every CI log -- a failing version's
  output, and coverage's own report, are printed as they were written. They
  were hard-wrapped at 80 columns, which split paths, assertion lines and
  uv's resolver errors mid-token, so a line no longer matched a search or
  pasted back whole (#376).
- `--coverage` no longer reports 0% for a suite with pytest-cov in its own
  pytest options (`addopts = "--cov=pkg"`). pytest-cov started a second
  coverage inside testudos' and took over, so testudos reported "Coverage
  measured none of the lines in its source" from a passing run, and would
  fail `--coverage-fail-under` at 0%. Such a suite now runs with `--no-cov`
  under `--coverage`, which the dry run shows; without `--coverage` it runs
  as before (#373).
- `--coverage` works for a project whose coverage configuration names
  plugins (`[tool.coverage.run] plugins = ["covdefaults"]`, or
  `django_coverage_plugin`, `Cython.Coverage`). Combining and reporting on the
  host ran a coverage with nothing else installed, so after every version had
  passed the run ended with `ModuleNotFoundError: No module named
  'covdefaults'` and "No coverage data files found". Those commands now run
  in the project's own environment when it has plugins, and so do `testudos
  coverage combine` and `testudos coverage report` (#372).
- `--no-editable` tests the sources as they are. uv keeps the wheel it built
  for a local project until `pyproject.toml` or `setup.py` changes, so after
  a change to source files alone the suite ran against the previous build --
  on a developer's machine, and on a CI runner that keeps its workspace
  between jobs. The project, and its uv workspace's members, are rebuilt in
  each version's setup (`--refresh-package`) (#370).
- `--no-editable --coverage` tests the wheel for a package at the project
  root too. `coverage run -m pytest` puts the working directory first on
  `sys.path`, so a flat-layout package was imported from the source tree and
  a module the wheel left out still passed. The suite now runs with
  `PYTHONSAFEPATH=1` under `--no-editable`, on Python 3.11 and later, which
  read it; set it yourself to choose otherwise. A suite that imports helpers
  from the project root by relying on the working directory needs them on
  `pythonpath` (pytest's setting) under `--no-editable` (#370).
- In a uv workspace whose members have different `requires-python` floors, a
  member is no longer planned on the cycles another member rules out. uv
  holds every member's interpreter to all of them, so with `core` at `>=3.12`
  beside `app` at `>=3.13`, `core`'s 3.12 failed its setup on every run ("No
  interpreter found for Python ==3.12.*, >=3.12, >=3.13", with a hint to
  upgrade uv). Those cycles are left out and reported like an untested floor:
  a warning naming the workspace's `requires-python`, in `untested_admitted`
  in the JSON, and an error under `untested-floor = "error"` (#375).
- With `TESTUDOS_PYTHON_VERSIONS`, or the bundled list when endoflife.date
  cannot be reached, a patch-level bound in `requires-python` no longer drops
  the cycle it is about. `>=3.11.4` tested 3.12 and 3.13 from a matrix of
  `3.11 3.12 3.13`, with no warning, and `!=3.12.0` dropped 3.12: a cycle
  with no known newest release was matched as its `.0`. It is now tested
  when the specifier admits any release of it, and uv is asked for one that
  it does (`--python=>=3.11.4,==3.11.*`) (#371).
- `--changed-since` no longer skips a package that depends on a changed one
  through a package the run leaves out. With `core <- mid <- app` and `mid`
  excluded (`--exclude`, a uv workspace `exclude`, or a `--package` list that
  does not name it), a change to `core` reported `app` as not affected and the
  run passed without testing it. Dependencies are now followed through every
  package in the repository (#368).
- `--changed-since` follows a local path in `test-dependencies` (a package's
  own or the workspace root's) and in `--with`: a change to a shared
  test-helpers package tests the packages that install it (#368).

## [0.72.0] - 2026-11-14

### Breaking
- The options that only passed a value through to uv are removed. uv reads its
  own configuration -- the environment, `[tool.uv]`, `[[tool.uv.index]]`,
  `uv.toml` -- for every command testudos runs, the test environments and the
  host's coverage alike, so set uv's spelling instead:
  - `--default-index`, `TESTUDOS_DEFAULT_INDEX`, `default-index`:
    `UV_DEFAULT_INDEX`, or a `[[tool.uv.index]]` with `default = true`
  - `--index`, `TESTUDOS_INDEX`, `index`: `UV_INDEX` (space-separated;
    `name=url` names the index, which `UV_INDEX_<NAME>_USERNAME` / `_PASSWORD`
    credentials need), or `[[tool.uv.index]]`
  - `--find-links`, `find-links`: `UV_FIND_LINKS`, or `find-links` in
    `[tool.uv]`
  - `--no-index` / `--use-index`, `no-index`: `no-index = true` in `[tool.uv]`
    or `uv.toml` (uv has no variable for it)
  - `--index-strategy`, `index-strategy`: `UV_INDEX_STRATEGY`, or
    `index-strategy` in `[tool.uv]`
  - `--exclude-newer`, `TESTUDOS_EXCLUDE_NEWER`, `exclude-newer`:
    `UV_EXCLUDE_NEWER`, or `exclude-newer` in `[tool.uv]`
  - `--python-preference`, `TESTUDOS_PYTHON_PREFERENCE`, `python-preference`:
    `UV_PYTHON_PREFERENCE`, or `python-preference` in `[tool.uv]`

  Moving a workspace root's key into its `[tool.uv]` is enough for a uv
  workspace. In a `[tool.testudos.workspace]` monorepo it is not: uv reads
  `[tool.uv]` from the first `pyproject.toml` that has one, going up from the
  package, so a member with a `[tool.uv]` table of its own -- even only
  `[tool.uv.sources]` -- ignores the root's and resolves from PyPI. Name the
  index in that member too, or use the `UV_*` variable, which reaches every
  package.

  None of them is ignored, since that could send installs to PyPI or drop a
  cutoff without a word: a removed `[tool.testudos]` key -- the package's own,
  or one inherited from a workspace root -- is a configuration error, and one
  of the four removed `TESTUDOS_*` variables set to a value stops
  `testudos run`; both exit 4 and name the replacement. The flags fail as
  unknown options (exit 4).
- A run whose `--deadline` kept versions from running exits 1, not 3. Exit 3
  means testudos could not run and a retry may help; a run that ran out of
  time overruns the same way when retried, so it is now reported as the
  result, like a version the deadline stopped mid-run already was. If your CI
  retries on 3 to cover deadline overruns, raise `--deadline` (and the job's
  time limit) or split the run across jobs instead. A version on the
  `allow-failure` list is the exception: the deadline keeping it from starting
  no longer fails the run at all (it exited 3).
- In the JSON summary, a version `--deadline` kept from starting counts under
  `failed` (`failed_versions` for a workspace), or under `allowed_failures`
  when it is allowed to fail, and no longer under `skipped`, so the counts
  agree with the exit code and each version is counted once. `skipped` now
  counts only the versions fail-fast kept from starting or an interrupt
  stopped. Per version, such a result still carries `"skipped": true`, now
  beside `"deadline_reached": true`, and `"allowed_failure": true` when
  allowed. Every JSON document's `schema` goes from 1 to 2 for it.
- With `--coverage`, testudos measures what your project's own coverage
  configuration chooses -- `source`, `source_pkgs`, `source_dirs` or
  `[run] include`, read by coverage itself from the same files as
  `coverage run` -- and detects the layout only when it chooses nothing. It
  always passed its own `--source`, which overrode that choice, so it measured
  different files from your `coverage run` or `pytest --cov`. If your
  configuration chooses, the files measured, the percentage and the
  `--coverage-fail-under` verdict can change after upgrading; check the
  threshold, and if you set `coverage-source` only to match your coverage
  configuration, you can remove it.
  - `--coverage-source` and `coverage-source` now replace your configuration's
    choice entirely: coverage no longer measures your `source_pkgs` or
    `source_dirs` beside them.
  - Only those two are checked before the run. An entry of your own
    configuration that does not exist no longer stops the run with
    "Coverage source not found" (exit 4); coverage warns about it and measures
    the rest, as in your own runs. Nor does a project in which testudos finds
    nothing to measure: coverage measures by its own default instead.
  - The `coverage run` command shows no `--source`: what to measure is in
    `.testudos/coverage/coveragerc`, which the command names.
- testudos needs uv 0.13.0 or newer (was 0.4.27); an older uv stops a run,
  `testudos coverage combine` and `testudos coverage report` with exit 3 and
  says so. Before 0.13.0, the flag that exempts coverage from
  `exclude-newer` (below) made `uv run --locked` call any `uv.lock` out of
  date, and 0.13.0 is also the first uv that can download CPython 3.15.0,
  which the default matrix includes. Upgrade uv (`uv self update`), or move
  the version you pin in CI.
- A version whose setup failed because the uv in use cannot download its
  Python now exits 3, not 1, when nothing else failed. uv embeds its list of
  Python downloads, so a uv released before a cycle cannot install it, and
  when endoflife.date lists a new cycle each October a pinned uv failed that
  version as though every project were broken. It counts when uv says it has
  no download for the Python and `uv python list` agrees that the cycle is
  later than any it can download; an older Python or a patch release that may
  not exist (`3.12.99`) stays an ordinary setup failure. Such a version does
  not stop `--fail-fast`, and coverage expects no data from it. A real failure
  or a missed deadline alongside it still exits 1, and a configuration error
  4. A retry with the same uv fails the same way: move the uv pin when the
  matrix grows, or set `TESTUDOS_PYTHON_VERSIONS` so the matrix grows only
  when you decide.

### Added
- `"deadline_reached": true` on a version in the JSON results when the run's
  deadline cut it short: beside `"skipped": true` for one it kept from
  starting, alone for one it stopped.
- `"uv_outdated": true` on a version in the JSON results when uv had no
  download for its Python, beside `"setup_failed": true`. The message names the
  uv version and says to upgrade it; the GitHub annotation, the step summary
  and the results table say "uv too old".

### Changed
- Releases are batched. A merged change no longer publishes a release on its
  own: it waits under `## [Unreleased]` until a release is cut, so one release
  can carry several changes and a single `### Breaking` section to read. Pin
  and bump as before; releases are less frequent and fuller.
- Python API: `RunOptions`, `RunPlan` and `TestudosConfig` lose their index,
  `exclude_newer` and `python_preference` fields; `validate_index_url`,
  `validate_find_links`, `validate_index_strategy`, `validate_exclude_newer`,
  `DANGEROUS_ARG_PATTERN`, `PYTHON_PREFERENCES`, `uv_index_options`,
  `config_uv_options`, `RunPlan.host_uv_options` and
  `coverage_cli.package_uv_options` are gone, and the coverage functions no
  longer take `uv_options`. The Python API is not part of the stable surface
  (`docs/STABILITY.md`).
- A workspace's coverage is reported for every package at once, within
  `--max-concurrency`, rather than one package after another once the tests
  have finished: combining and rendering reports is coverage's own work, and a
  monorepo spent minutes of it on one core. What is printed is unchanged --
  each package's section appears whole, in workspace order, the one being
  printed as it goes -- and the deadline and Ctrl-C still stop it: a package
  not finished two minutes past `--deadline` fails its coverage, an interrupt
  stops every coverage command still running, and either way the packages
  that finished keep theirs. A package whose reporting raises fails its own
  coverage rather than ending the run. When `json` is among the report
  formats, the totals are read from that report rather than by running
  coverage a second time.
- Docs: the fan-out example passes the matrix's path and version to its script
  through `env:` rather than writing `${{ matrix.path }}` into `run:`, which
  workflow linters flag as template injection, and runs a `--matrix package`
  entry (`python: all`, as `package-version` gives past 256 jobs) without
  `--python`, which refused `all` with exit 4 in every job. The README now says
  where uv downloads interpreters from (CPython from `releases.astral.sh`, PyPy
  from `downloads.python.org`) and which variables point it at a mirror
  (`UV_PYTHON_INSTALL_MIRROR`, `UV_PYPY_INSTALL_MIRROR`); that interpreters
  are best left uncached on GitHub-hosted runners, and which `cache-suffix` to
  give setup-uv's `cache-python` elsewhere; and that per-test annotations need
  a JUnit directory.
- Internal: every module and test imports a name from the module that
  defines it. `executor` no longer re-exports what moved to `plan`, `process`
  and `cpus`, nor `runner` `RunOptions` and `RunPlan`; the Python API outside
  `testudos/__init__.py`, which is unchanged, was never part of the stable
  surface.
- Internal: docs/ARCHITECTURE.md names the code as it is, its decision log
  marks the decisions later rows replaced, and a test fails when it or
  CLAUDE.md names a function a module does not define.
- Internal: testudos' own suite runs with `--dist worksteal`, and CI's dogfood
  run with `--max-concurrency 3`. The suite's clock-bound tests waited behind
  each other on one worker; on two CPUs the suite takes 28 seconds, from 90,
  and the dogfood run 85, from 220 (#381).

### Fixed
- With `--coverage`, combining and reporting on the host now install coverage
  from the index the project configures in `[[tool.uv.index]]` or `[tool.uv]`
  -- wherever uv itself finds it -- as the test environments already did.
  They ran through `uv tool run`, which ignores project configuration, so
  coverage came from PyPI: behind a firewall the run failed at combine after
  the whole suite had run, and with egress it bypassed the mirror. Nothing to
  change; `UV_*` variables were honoured before and still are.
- A coverage report uv could not run -- an unreachable index, no interpreter
  -- is a failure, in a `--coverage` run and in `testudos coverage report`. uv
  exits 2 when it fails, which testudos read as coverage's "report written,
  below the project's own `fail_under`": wherever no combine ran first to fail
  instead, the run passed and listed report files that were never written.
  Reports now run with that threshold switched off (`--fail-under=0`), so any
  non-zero exit is a failure. The project's own `fail_under` never decided the
  run; `--coverage-fail-under` still does.
- On GitHub Actions, versions `--deadline` kept from starting had no
  annotation, so the run failed with nothing on the checks page saying why.
  They are now named in one error annotation for the whole run, which leaves
  the rest of GitHub's ten for the failing tests (a warning for those allowed
  to fail). A version stopped mid-run at the deadline was annotated, and shown
  in the step summary and the results table, as "exit code -1"; it now says it
  was stopped at the deadline. The step summary, the results table and the
  progress lines show a version the deadline kept from starting as not
  started -- a failure, unless it is allowed to fail -- rather than as skipped
  like a fail-fast one, and a workspace's live table no longer reads "All
  passed" for its package.
- With `--junit-xml`, the report testudos writes for a version `--deadline`
  kept from starting is a failure rather than a skip, so GitLab's and
  Jenkins' test reports no longer show nothing failed in a job that did.
- A version `--deadline` kept from starting while it waited for a free slot
  was first announced as started: a "started" line, a Running row, and in a
  sequential run on GitHub Actions a log group left open, so the annotations
  written after it appeared as plain text.
- Planning a uv workspace no longer takes time in proportion to the square of
  its size. Every member's plan globbed the workspace and parsed every
  member's `pyproject.toml` to join their `requires-python`, and every package
  re-read the root's, so at 400 members `run --matrix` and `run --dry-run`
  took 7 seconds, and a real run paid it twice before its first test started.
  A run now works out each uv workspace once, and a `pyproject.toml` that
  several packages read is parsed once per version of the file; the same runs
  take a third of a second.
- With `--coverage`, a uv `exclude-newer` cutoff older than the pinned
  coverage's release (`[tool.uv]`, `UV_EXCLUDE_NEWER`, `uv.toml`) no longer
  fails every version's setup and the host's combine and report. Every uv
  command that installs coverage passes
  `--exclude-newer-package coverage=false`, so the cutoff is lifted for that
  one exact pin and nothing else. You no longer need to move your cutoff each
  time testudos bumps coverage.
- Host-side coverage no longer runs on the Python your project's
  `.python-version`, `.venv` or `UV_PYTHON` names, so a project pinned to a
  Python coverage does not support no longer fails at combine after the whole
  suite has run. A run's reports use the newest Python it measured (CPython
  first), which reads all of your code, even syntax newer than testudos' own
  Python. `testudos coverage report` does the same with the versions whose
  data it finds, so a CI job that combines the per-version jobs' data reports
  on the newest of them (uv downloads it if the runner lacks it); combining
  and reading the coverage configuration use testudos' own Python.
- A version stopped by its timeout or the run's deadline, or interrupted while
  testudos read the last of its output, no longer prints an
  "_GatheringFuture exception was never retrieved" traceback, ending in
  `CancelledError`, on stderr. It looked like a crash beside a timeout that
  had been handled. If reading a version's output fails, its processes are
  now stopped before the error is reported, rather than left running.
- When the project's own coverage configuration does not parse, the run now
  warns that it measured without it (the project's plugins, `concurrency` and
  other `[run]` settings), as documented. The rcfile said so in one wording and
  the check looked for another, so the warning only appeared when the reader
  itself could not run; and a parse error that ran over several lines, such
  as a setting before any `[section]`, broke the rcfile, so every version
  failed instead.
- `testudos coverage combine` and `testudos coverage report` find the data of
  a free-threaded build (`3.14t`), PyPy (`pypy3.10`) or a pinned patch release
  (`3.12.3`). They looked only for names like `3.12` and `3.14rc1`, so a
  fan-out's last job combined every other job's data and dropped those
  without a word, and its report and `--coverage-fail-under` verdict covered
  less than the run had measured. A run's own reporting was not affected.
- A `pyproject.toml` whose `project` is not a table (`project = "x"`) is a
  configuration error, exit 4, naming the file. `testudos versions` said
  "testudos crashed", `testudos run` exited 3 with an `AttributeError`'s
  message, and a workspace listed that member as "Cannot be planned: 'str'
  object has no attribute 'get'".
- Every display of a version's result says the same thing. A setup that
  failed because uv was too old, for a version allowed to fail -- the usual
  case, a new cycle tried as an allowed pre-release -- read "uv too old" in its
  annotation but "failed, allowed (exit 2)" in the step summary and the results
  table; any allowed setup failure read as a failed test; a timeout read
  "exit -1"; and the line-per-event progress, which CI logs show, printed
  every allowed failure as a red FAILED. Each now says what happened and why
  -- "SETUP FAILED, ALLOWED (uv too old for this Python)", "FAILED (timed
  out)" -- with an allowed failure in yellow. The step summary and progress
  lines write the reason in brackets, as the results table did: "setup failed
  (uv too old for this Python)", "skipped (fail-fast)".

### Security
- Credentials written into an index URL no longer reach the suite. After
  setup, the offline test phase takes the userinfo out of the URLs in
  `UV_DEFAULT_INDEX`, `UV_INDEX`, `UV_INDEX_URL` and `UV_EXTRA_INDEX_URL`, as
  it already left out `UV_INDEX_<NAME>_*`; uv finds what setup cached without
  it. A `UV_FIND_LINKS` URL keeps its credentials, since uv caches a find-links
  page under the URL as written: put those in `.netrc` or a keyring.
- The error for a `--with` requirement or test command that starts with `-`
  (`--with "--extra-index-url=https://user:token@host/simple"`), or a test
  command that does not parse, writes a URL's credentials `****`, as the other
  validation errors already did.

## [0.71.1] - 2026-11-08

### Fixed
- After an interrupt, SIGTERM and SIGHUP are held off from the moment the
  interrupt is caught. They were held off only once reporting began, so a
  cancelled CI job's SIGTERM, arriving seconds after its SIGINT, could still
  land in between and lose the results table, JUnit reports, step summary and
  JSON.

### Changed
- Internal: the run path (`multi_cli.run_workspace()`) is split into its phases
  -- planning, the dry run, the header, execution, and one function per
  reporting step -- in place of one 450-line function.

## [0.71.0] - 2026-11-08

### Fixed
- An interrupt -- Ctrl-C, or the SIGINT/SIGTERM of a cancelled CI job -- now
  gives each running suite the five seconds of teardown the README promises.
  The process group was killed as soon as `uv` exited, so pytest-xdist workers
  and fixtures still shutting down, or writing coverage data, were killed
  mid-teardown. testudos now waits for the group itself to exit, up to five
  seconds (less near `--deadline`), then kills what is left.
- A process outside the suite's process group that still holds its output no
  longer adds the full five seconds to stopping a version. On Python 3.14 the
  stop waited for the output pipes to close, so a cancelled job spent most of
  the seconds it has before its SIGKILL waiting -- seconds the results, JUnit
  reports and step summary are written in.
- An interrupt that arrived while a timed-out version was being stopped was
  lost: the version was recorded as a timeout, and the run went on to the next
  version (with `--parallel`, the others kept running) until a second Ctrl-C.
  It now ends the run.

### Changed
- A package run sequentially with its output streamed to the terminal runs
  through the same async code as every other run, instead of a separate
  `subprocess.Popen` implementation of the same steps. The tests' output still
  goes straight to the terminal, colours included.
- Python API: `run_single_test()` and `run_tests_sequential()` are now
  `asyncio.run()` wrappers around their async versions, so they cannot be
  called from inside a running event loop; await `run_single_test_async()` /
  `run_tests_sequential_async()` there. Those take `capture_output` too, which
  defaults to True; the sync wrappers' defaults to False, as before.
  The Python API is not part of the stable surface (`docs/STABILITY.md`).

### Removed
- Python API: `coverage.write_run_config()` (use `write_run_config_async()`),
  `executor.prepare_coverage_run()` (use `prepare_coverage_run_async()`) and
  `tools.deferring_interrupts()`.

## [0.70.0] - 2026-11-08

### Breaking
- `testudos plan` is removed. `testudos run --matrix package-version` (or
  `package`) prints the same matrix and takes every option a run takes; swap
  `plan` for `run --matrix <granularity>`, where `--matrix` names the
  granularity as it did for `plan`. For what `plan --format json` added beside
  the matrix -- each package's versions, which may fail, and what
  `--changed-since` left out -- run the same selection with
  `--dry-run --format json`.
- `--parallel-packages` / `--no-parallel-packages`, `--package-jobs` (`-J`) and
  `TESTUDOS_PACKAGE_JOBS` are removed. Packages always run alongside each
  other, under the run's one ceiling, `--max-concurrency` (`-C`): use `-C`
  where you used `--package-jobs`, and `-C 1` for one package at a time. Each
  of these options now fails as unknown (exit 4).
  If your packages' tests share something -- one database, a fixed port, a
  fixture directory -- and you used `--no-parallel-packages` to keep them
  apart, use `-C 1` (or `TESTUDOS_MAX_CONCURRENCY=1`). It runs one suite at a
  time, which such suites already needed: a package's own versions clash over
  a shared resource the same way, so they could not run in parallel either,
  and the run takes as long as it did.

### Added
- The dry run's JSON gives each package's `allow_failure`: the versions whose
  failure is reported without failing the run.

## [0.69.0] - 2026-11-08

### Breaking
- No deprecation period. Removing or changing anything `docs/STABILITY.md`
  calls stable is announced under `### Breaking` in the release that does it,
  with no warnings in the releases before. If you automate testudos bumps, hold
  back a release with a `### Breaking` section for a person to read. Nothing
  stable changes in this release.

### Fixed
- The README's fan-out example lost a failing `run --matrix`: inside
  `echo "matrix=$(...)"` the command's exit code is discarded, the step passed,
  and the test job was skipped -- which required checks count as passing. The
  example assigns the matrix first, so the step fails, and a docs test rejects
  the pattern.
- The README's examples pinned testudos 0.66.0, older than 0.68.0's credential
  protection. They now write `testudos@<version>`, `--exclude-newer
  <upload-time>` and uv's `<uv-version>` as placeholders, as they already did
  `<sha>` for actions: a concrete pin went stale with every release, and a
  copied example installed it without a word.
- The README and architecture notes overstated what the offline test phase
  protects against. It keeps a token from being exposed by accident (a test,
  plugin or crash report that dumps `os.environ`); it is not a boundary against
  a hostile pull request, since setup installs the project, which runs its
  build backend (`setup.py`, build hooks) with the credentials. A job testing
  untrusted code should hold no credential that matters. The README also says
  when the tests do get the credentials: with no uv cache to keep
  (`UV_NO_CACHE`, `no-cache`), or under `--no-setup`.

## [0.68.1] - 2026-11-07

### Fixed
- With no uv cache to keep (`UV_NO_CACHE=1`, common in container images), every
  version failed in 0.68.0: the offline test phase could not rebuild what setup
  had installed, and the failure was reported as a failing suite. Setup now
  checks that the environment rebuilds offline; where it does not -- no cache,
  or a requirement uv cannot resolve offline -- that version's tests run online
  with uv's credentials, testudos warns, and the JSON says `"ran_online": true`.
- Coverage was never reported for a run its `--deadline` cut short, since
  reporting was itself cut off at the deadline. Reporting now gets two minutes
  past it.
- An interrupt anywhere in reporting -- the results table, JUnit reports,
  GitHub annotations and summary, the JSON -- ends only the step it arrives in;
  the rest are still written and the run exits 2. Only coverage was covered.
- A timeout raised inside coverage reporting is no longer reported as the run's
  deadline, with or without one.
- Making a `.testudos/` ignore itself before writing JUnit or `--output` there
  can no longer fail a version, or the run, when the directory cannot be
  created.

### Changed
- The coverage-configuration reader runs through the same bounded host runner
  as combine and the reports.

## [0.68.0] - 2026-11-07

### Security
- The test phase no longer gets uv's index credentials. After a successful
  setup the tests run with `uv run --offline` from the cache setup filled, and
  `UV_INDEX_<NAME>_USERNAME`, `UV_INDEX_<NAME>_PASSWORD` and `UV_PUBLISH_*` are
  left out of the test process's environment -- so a pull request's suite, or a
  plugin it loads, cannot read the index token the README's organisation
  baseline puts in `env:`. The setup phase keeps them, and so does a run with
  `--no-setup`. Credentials written into an index URL still reach the suite;
  keep them out of URLs.

### Changed
- The test command shows `--offline` in `--dry-run` and the JSON whenever a
  setup phase runs before it. A suite that needs a credential of its own reads
  it under its own name rather than uv's.
- Coverage reporting counts against `--deadline`. When the deadline passes
  during reporting, the package's coverage fails, and the JUnit reports, step
  summary and JSON are still written.
- Every coverage command testudos runs on the host (combine, each report, the
  totals) runs in its own process group with a 10-minute timeout, and is
  stopped with what it started when it times out or the run is interrupted.
- `.testudos/` writes a `.gitignore` of its own the first time it is created,
  or the first time a run writes JUnit or `--output` into one, so run output
  stays out of `git status` and out of commits.
- CI runs with a read-only token, checkout keeps no credentials, and each job
  has a time limit; dogfood runs with a deadline inside it.

### Fixed
- An interrupt (Ctrl-C, `SIGTERM`, `SIGHUP`) while coverage was being reported
  exited 2 having written nothing: no JUnit reports, step summary or JSON. It
  now reports what ran, with `"interrupted": true`, and exits 2.
- `--changed-since` treated files under `.testudos/` as changes, so after any
  run that wrote there -- at a root that is itself a package -- every package
  was tested. testudos' own output is no longer a change.
- This repository no longer commits a generated `.testudos/coverage/coveragerc`.

## [0.67.0] - 2026-11-07

### Added
- `testudos --version` prints the testudos version and the version of the uv
  on `PATH`.
- Every `--format json` document -- run, workspace, dry run and error -- has
  `"generated_by": {"testudos": ..., "uv": ...}`, and the GitHub step summary's
  headline names both versions, so results gathered across many repositories
  say which tools produced them.

### Changed
- The README's GitHub Actions examples run the suite -- a pull request's code
  -- with `permissions: { contents: read }` and `persist-credentials: false`,
  warn against `pull_request_target`, keep the JUnit reports with
  `if: always()`, pin testudos' dependencies with `--exclude-newer` as the text
  recommends, use `--python-preference only-managed`, and give the fanned-out
  jobs a time limit and a deadline.

## [0.66.5] - 2026-11-07

### Removed
- `testudos.executor` no longer re-exports the 24 private names (`_drain`,
  `_environment_command`, `_usable_cpus`, ...) that moved to `plan`, `process`
  and `cpus` when it was split. Nothing in testudos used them through
  `executor`, and patching one there changed nothing, since the code that uses
  it lives elsewhere. The public names it re-exports are unchanged. Private
  names are not part of the stable surface.

### Changed
- `docs/STABILITY.md` sets a bar for adding to the stable surface: a need no
  existing option, variable or key meets, one meaning across option, variable
  and key, and a test and a README line.
- The architecture document no longer says the network tests resolve httpx
  (removed in 0.42.0), and the README and contributor guide no longer give a
  test count that had gone stale.

## [0.66.4] - 2026-11-07

### Fixed
- A large uv workspace no longer spends most of a minute planning before its
  first test. Every member shares the root's `uv.lock`, and it was parsed
  again for each package, more than once, to find which test dependencies it
  pins: fifty packages against a 5.4 MB lock took 58 s to plan, and take 0.7 s
  now. Each lockfile is read once per modification time and size.

## [0.66.3] - 2026-11-07

### Fixed
- The coverage testudos runs on the host -- reading the project's coverage
  configuration, `combine`, `report` -- uses the run's package-index options
  (`--default-index`, `--index`, `--find-links`, `--no-index`,
  `--index-strategy`) and `--exclude-newer`, as the test environments do. It
  went to PyPI: where only a private index is reachable, combine and report
  failed, and the configuration reader fell back to coverage's defaults with
  the reason only in a comment in `.testudos/coverage/coveragerc`.
  `testudos coverage combine` and `report` take the package's configured ones.

### Added
- A warning when the project's coverage configuration could not be read for a
  run, naming why: the run measured without its `plugins`, `concurrency` and
  other `[run]` settings.

## [0.66.2] - 2026-11-07

### Fixed
- A `requires-python` with a patch-level floor no longer fails setup on a
  machine whose own interpreter is older. `uv run --python=3.12` takes any
  installed 3.12 -- Ubuntu 24.04, `ubuntu-latest` on GitHub Actions, ships
  3.12.3 -- and then refuses it under `>=3.12.4`, so 3.12 was `SETUP FAILED`
  (exit 1) and fail-fast skipped the rest. When `requires-python` rules out
  any release of a cycle, testudos now asks uv for the releases it allows
  (`--python=>=3.12.4,==3.12.*`), and uv picks or downloads one of those. In
  a uv workspace that is every member's `requires-python` together, since uv
  checks a member's interpreter against its siblings' too. A patch release, a
  free-threaded build or PyPy named explicitly is still asked for as written.

## [0.66.1] - 2026-11-07

### Fixed
- A suite that leaves a process running -- a server or worker a test started
  and never stopped -- is no longer reported as a timeout. The leftover process
  held the output pipes open, and testudos waited for them to close, so a
  passing suite failed after the full timeout (30 minutes by default), and only
  where output is captured: the same suite passed sequentially and failed with
  `--parallel`, in a workspace, or with `--format json`. A version now ends when
  `uv` exits; what is left of its process group is stopped (SIGTERM, then
  SIGKILL) and the version keeps the suite's exit code. Its duration is the
  suite's, to uv's exit, and stopping what it left counts against the run's
  `--deadline`.
- Processes a suite leaves behind no longer outlive testudos on any path,
  sequential and streamed included.

### Added
- `"stray_processes": true` on a version in the JSON results, and a warning
  naming the version, when testudos had to stop processes its suite left
  running.

## [0.66.0] - 2026-11-05

### Breaking
- The reusable workflow (`.github/workflows/testudos.yml`), the composite
  action (`action.yml`) and the starter workflow template
  (`docs/workflow-templates/`) are removed. testudos is a command: run it in a
  job of your own -- the README's "Running in CI" shows a plain job and a
  fan-out with `testudos run --matrix`. A caller pinned to an earlier release's
  commit keeps working; the next bump of that pin fails. Move the inputs to
  the job:
  - `args` -> arguments to `testudos run`;
  - `python-versions`, `env`, `index-name` and the index secrets -> the job's
    `env:` (`TESTUDOS_PYTHON_VERSIONS`, `UV_INDEX_<NAME>_USERNAME`/`_PASSWORD`);
  - `fan-out` -> a plan job running `testudos run --matrix`;
  - `coverage-fail-under` with per-version jobs -> a job running
    `testudos coverage combine` and `testudos coverage report`.

### Removed
- The workflow's and action's interface from `docs/STABILITY.md` and
  `tests/stable_surface.json`; `tests/test_release_pins.py`; the
  `# testudos-release` lines the version bump and the yearly fallback-list
  update kept current.
- CI's calls of the workflow and the action. The smoke project stays, for the
  install check.

## [0.65.4] - 2026-11-05

### Changed
- CI spends about 12 billed minutes on a pull request, from 17, and a merge
  costs about 5 in all (CI, Release, publishing), from 8:
  - the suite and its coverage gate are a step in the Checks job instead of a
    `Test (Python 3.11)` job of their own;
  - the reusable workflow is called once, fanned out. The default-mode call
    went: the composite action's job runs the same single test job, and the
    fan-out call covers the plan, coverage and result jobs;
  - there is no `Status Check` job. Branch protection requires `Checks`,
    `Self-Test (Dogfooding)`, `Reusable workflow (fan-out) / Result` and
    `Composite action` directly;
  - publishing has no build job: the install check builds the sdist and wheel,
    installs and runs them, and keeps them for the upload, so what reaches
    PyPI is exactly what was tested;
  - Dependabot's GitHub Actions updates are monthly. Security updates still
    arrive as soon as they are published.

## [0.65.3] - 2026-11-05

### Changed
- CI spends about 25 billed minutes on a pull request and its merge, from
  about 43. Actions rounds every job up to a whole minute, and main re-ran all
  of CI on the code its pull request had just tested:
  - a push to main runs Checks and Test only. Dogfood, the reusable-workflow
    runs and the composite action run on pull requests, and nothing waits on
    main's run (`release.yml` publishes on its own);
  - the OSV scan is a step in the Checks job, not a workflow of its own on
    every pull request and push. `security.yml` keeps the weekly scan;
  - the install check is one job, not two, running both resolutions in turn
    through `scripts/install_check.sh`. It skips docs-only pull requests and
    cancels a run a newer push supersedes. Its check is now named
    `Install check`.

## [0.65.2] - 2026-11-04

### Changed
- The code passes ruff 0.17 and mypy 2.4 as well as the versions `uv.lock`
  pins today, so Dependabot's lock update (#330) can move the dev tools
  without a code change of its own. `VersionSource` is a `StrEnum` (its JSON
  values are unchanged), and config validation checks a value's type through a
  helper, since mypy 2 narrows a value checked against a schema-supplied type
  to `object`.

## [0.65.1] - 2026-11-04

### Changed
- The version-bump check passes a PR that changes only `uv.lock`: the lock is
  not in the wheel's metadata, so a release would install exactly what the last
  one did. Dependabot's weekly lock update no longer needs a version and a
  CHANGELOG entry added by hand.

## [0.65.0] - 2026-11-04

### Removed
- `constraints.txt` is gone: it is no longer committed, attached to releases,
  or checked by the workflow and action, and `just constraints` and the
  workflow's `CONSTRAINTS_SHA256` go with it. Releases before this one keep
  their asset. A hand-written `uvx --constraints <release URL>` should switch
  to `--exclude-newer` (README, "Pin testudos").
- `install-check.yml`'s `locked` leg, which installed through that file.
- The workflow and action no longer export a `testudos-from` checkout's
  `uv.lock` as constraints: a path or URL resolves its dependencies to the
  newest releases, as a caller's install would on release day.

### Changed
- The reusable workflow and the action pin testudos' own dependencies with
  `--exclude-newer`, a minute after the release's last upload to PyPI (read
  from PyPI's JSON API), so a later typer or rich still cannot change what
  runs (#243). Nothing has to be regenerated per release, and it works for any
  `testudos-version`, not only the one the workflow ships with. If PyPI cannot
  be reached, or the caller's index serves no upload times, the install warns
  and resolves the newest dependencies instead.
- Dependabot opens a weekly PR updating `uv.lock` (versions only, not
  pyproject.toml's ranges), so the full suite runs on close to the dependency
  set callers install. The runtime pins had not moved since August: typer
  0.21.0 and rich 14.2.0 where a fresh install gets typer 0.27 and rich 15.

## [0.64.3] - 2026-11-03

### Changed
- `executor.py` (2,200 lines) is split by concern: `plan.py` (options, the
  plan, validation, command building), `process.py` (running one subprocess:
  process groups, bounded capture), `cpus.py` (usable CPUs, the concurrency
  ceiling, xdist sizing) and `executor.py` (results, one version's run, the
  executors). `executor` re-exports every name it defined, so imports from it
  keep working. No behaviour changes (#310).
- GitHub Actions output keeps its state -- enabled, where it writes, the
  annotations written, an open stop-commands block -- in one object per
  command (a `ContextVar` set by `configure()`) rather than module globals, so
  two commands in one process do not share it.

## [0.64.2] - 2026-11-03

### Added
- `docs/STABILITY.md`: what callers can rely on across a bump -- commands and
  options, `TESTUDOS_*` variables, `[tool.testudos]` keys, exit codes, the JSON
  documents, the CI matrix, and the reusable workflow's and action's interface
  -- what is not covered, the deprecation policy (three minor releases, with a
  warning), and the criteria for 1.0 (#309).
- `tests/test_stability.py` records that surface in `tests/stable_surface.json`
  and fails when anything recorded disappears, or when the record falls behind
  an addition (`just stable-surface` refreshes it).
- From this release, a CHANGELOG entry that changes or removes anything stable
  opens with `### Breaking`.

## [0.64.1] - 2026-11-03

### Fixed
- The coverage rcfile was written with a blocking `subprocess.run()` inside
  the async executors, once per package: a workspace's `--coverage` runs
  queued behind it and the live display froze, for up to its 300 s timeout
  with an unreachable index. The async paths now await it, in its own process
  group so a timeout or Ctrl-C stops it, and a run's `--deadline` caps the
  timeout on every path (#312).
- The step summary could exceed GitHub's 1 MiB per step -- thousands of
  failing tests in a monorepo -- and GitHub then drops it entirely. The results
  and coverage tables are kept, the failing-tests grid is cut to what fits
  (counting what earlier steps wrote) and says how many more there are (#313).

## [0.64.0] - 2026-11-03

### Added
- `--no-editable` (`editable = false`, `TESTUDOS_EDITABLE`): install the
  project as a built wheel rather than editable, so a module or data file the
  wheel leaves out fails the run instead of passing from the source tree (#304).
- Coverage under `--no-editable`: sources are measured by import name, and the
  generated rcfile maps `*/site-packages/` back to the source roots, through
  which reporting always combines -- one version included. `testudos coverage
  combine` uses it too, and the reusable workflow stages it with the coverage
  data.
- The dry run says when the project is installed as a wheel (`editable` in
  JSON).

## [0.63.0] - 2026-11-03

### Added
- `--resolution highest|lowest-direct` (`resolution`, `TESTUDOS_RESOLUTION`):
  test the newest releases, or every direct requirement at its declared floor,
  resolved anew outside `uv.lock` (which is not written). `locked`, the
  default, is today's behaviour (#303).
- `--no-sources` (`no-sources`, `TESTUDOS_NO_SOURCES`): ignore
  `[tool.uv.sources]` and resolve against the published metadata, so a
  workspace member is tested against the releases its dependencies allow
  rather than its siblings' working trees (#305).
- Under `lowest-direct`, a run warns about `--with` requirements nothing gives
  a lower bound -- an unbounded `pytest` would be its first release.
- The dry run, text and JSON (`resolution`, `no_sources`), says which
  dependency versions a run resolves.

### Changed
- A fresh resolution or `--no-sources` turns a configured `locked` / `frozen`
  off, and is refused alongside `--locked` / `--frozen` asked for explicitly:
  `--frozen` would install the lock and ignore the resolution in silence.
- Under a fresh resolution, `unpinned_dependencies` no longer leaves out what
  `uv.lock` pins, since the lock is not what is installed.

## [0.62.0] - 2026-11-02

### Added
- A `requires-python` that admits cycles older than every supported one --
  `>=3.9` when 3.11 is the oldest -- is reported: auto-detection never tests
  them, yet the package claims them. `untested-floor` (`warn`, the default;
  `ignore`; `error`, exit 4), or `TESTUDOS_UNTESTED_FLOOR` as an
  organisation's default below a project's own setting, decides what happens.
  `testudos versions --format json` lists them as `untested_admitted`. Named
  versions are not checked (#306).

## [0.61.0] - 2026-11-02

### Added
- A composite action, `uses: martinristovski/testudos@<sha>`, for a job of the
  caller's own: what the reusable workflow cannot host -- `services:`, a
  `container:`, steps before the run, runner groups. It installs uv and
  testudos, pinned by its ref with the release's checked constraints, and runs
  `testudos run <args>` with the workflow's defaults (uv-managed interpreters,
  `--strict-versions`, `--locked` with a committed `uv.lock`), which the job's
  `env` overrides; empty `args` installs only (#300).
- Reusable workflow: `runs-on` takes JSON for a list of labels or a runner
  group (#300).

## [0.60.0] - 2026-11-02

### Changed
- Reusable workflow: `testudos-version` defaults to the release the workflow
  ships with, so pinning the workflow's ref pins testudos too -- one pin, which
  Dependabot or Renovate can bump. Empty still means the newest release (#302).
- Reusable workflow: the uv cache is one entry per Python version, shared by
  every job testing it, and saved from the default branch only; new `cache`
  and `save-cache` inputs change that. It was one entry per matrix job, saved
  on every pull request. The plan and coverage jobs no longer cache (#301).
- `constraints.txt` is committed (`just constraints` regenerates it from
  `uv.lock`). The release attaches it after checking it against `uv.lock`, and
  the workflow verifies the file it downloads for its own release against the
  sha256 it records (#302).
- `scripts/update_fallback_versions.py` bumps the workflow's default along
  with `pyproject.toml` and `uv.lock`.

## [0.59.0] - 2026-11-02

### Added
- `--require-pinned` (`require-pinned = true`, `TESTUDOS_REQUIRE_PINNED`):
  refuse to run, exit 4, when a test dependency would be resolved outside the
  lockfile, unpinned -- naming them and how to fix them (#307).
- A run warns about unpinned `--with` / `test-dependencies` requirements before
  it starts, and the run JSON lists them as `unpinned_dependencies` (per
  package in a workspace); they were reported only by `--dry-run` (#307).
- testudos checks uv's version before running: older than 0.4.27 (the first
  `uv run --group`) stops the run with exit 3 and how to upgrade, where every
  version failed its setup with a uv usage error and the run exited 1. A
  version that cannot be read is a warning (#308).

### Changed
- `unpinned_dependencies` leaves out packages `uv.lock` pins -- the project's
  own lockfile, or its uv workspace's -- since the environment already has them
  at their locked versions. The default `pytest` was flagged for nearly every
  project (#307).

## [0.58.0] - 2026-11-02

### Added
- Reusable workflow: a `Result` job, the one check to require in branch
  protection. It passes when the plan, every test job that may not fail and the
  coverage check passed, or when a change reached nothing to test (#299).
- Reusable workflow: a `coverage-fail-under` input, which turns on `--coverage`
  and checks coverage across every Python version. With `fan-out:
  package-version` the test jobs keep their raw data and no threshold, and a
  `Coverage` job combines it per package, checks the threshold, writes a table
  to the step summary and keeps the combined reports as
  `<artifact-prefix>-coverage`; `--coverage-fail-under` in `args` is refused
  there, since it would be checked against one version (#295).

### Changed
- `testudos coverage report` applies the package's configured
  `coverage-fail-under` when `--fail-under` is not given, as `testudos run`
  does. An invalid configuration exits 4.
- Reusable workflow: testudos is installed once per job by its own step, which
  puts a pinned `testudos` on `PATH`; it and the caller-environment step are
  shared by every job.
- The smoke project covers one branch on each side of 3.13, and
  `install-check.yml` runs it on 3.12 and 3.13, so combining across versions is
  part of what the install check proves.

## [0.57.0] - 2026-11-02

### Added
- `testudos run ... --matrix package|package-version` prints the GitHub
  Actions matrix the run would fan out to and runs nothing. Every option a run
  takes applies, so the matrix and the jobs cannot select differently (#293).
- Matrix entries (`run --matrix` and `testudos plan`) carry `allow-failure`:
  whether every version the job tests is one the run may let fail. `plan
  --format json` lists each package's `allow_failure` (#294).

### Fixed
- Reusable workflow: the plan job passed none of the caller's `args` to the
  matrix, so `--include-prerelease`, `--exclude`, `--package`, `--python` and
  `--allow-failure` had no effect on which jobs existed -- an unreleased Python
  never got one, and excluded packages were tested anyway. It now plans with
  `testudos run <args> --matrix`, and a job that may fail is named "(allowed to
  fail)" and set to `continue-on-error` (#293, #294).
- `--allow-failure prerelease` matched nothing when versions were named
  (`--python 3.16`, what a fanned-out job runs): the supported list, which says
  3.16 is unreleased, was only read for auto-detection. It is now fetched (cache
  first) when `prerelease` is asked for; without it, a named cycle counts as
  released (#294).
- `--allow-failure prerelease` did not match an unreleased cycle's
  free-threaded build (`3.16t`).

## [0.56.4] - 2026-11-02

### Fixed
- `--changed-since` follows dependencies declared outside PEP 621 tables, so a
  shared library's change tests its consumers in more monorepos (#298):
  - Poetry's `[tool.poetry.dependencies]`, `dev-dependencies` and group tables,
    by name and by `path`, and a package named only in `[tool.poetry]`;
  - the requirement files `[tool.setuptools.dynamic]` names, following `-r`
    and reading `-e <path>` and path lines as local packages;
  - path sources in `[tool.uv.sources]`.

  A package whose dependencies are `dynamic` with nothing readable behind them
  is assumed to depend on every package, and says so in `affected_by`.

## [0.56.3] - 2026-11-02

### Fixed
- `--changed-since` tests the package a file was moved out of, not only the one
  it moved to: a rename is read as both of its paths (#296).
- `--changed-since` with a ref that cannot be compared against -- the null
  commit GitHub reports as `github.event.before` when a push creates a branch,
  a commit a force-push left behind, a ref missing from a shallow clone -- tests
  every package and warns why, where it exited 4. Missing git, or no
  repository, is still an error, and its message no longer blames a shallow
  clone (#297).
- README: an unclosed code block rendered the Exit codes, Environment
  variables and Proxies sections as code; the artifact name is
  `<artifact-prefix>-<id>`. A test now checks every code block in the docs
  closes (#311).

### Changed
- The recommended `changed-since` expression (README, workflow template)
  compares a pull request with its base and a merge queue entry with
  `merge_group.base_sha`, and leaves pushes to the default branch and scheduled
  runs to test everything. The workflow template triggers on `merge_group`.

## [0.56.2] - 2026-11-02

### Fixed
- A SIGTERM, SIGHUP or Ctrl-C arriving while a sequential run was starting a
  version's process left that process tree running: the interrupt was raised
  inside `subprocess.Popen()`, after the fork but before testudos held the
  process. The interrupt is now held back until it does, as the async path
  already did. Seen as a flaky `test_signal_kills_the_tree[--no-parallel]` in
  the dogfood job.
- The test suite no longer inherits `PYTEST_XDIST_AUTO_NUM_WORKERS` from a
  testudos run around it, so it passes when testudos runs it (the dogfood job).

## [0.56.1] - 2026-11-02

### Added
- README: a recommended GitHub Actions setup for organisations -- one
  copy-pasteable baseline of settings, and what each buys: a central matrix,
  pinning, time limits, early warning without blocked merges, monorepos, and
  exit codes outside GitHub (#268).
- `docs/workflow-templates/`: a starter workflow and its metadata for an
  organisation's `.github` repository, calling the reusable workflow (#268).

## [0.56.0] - 2026-11-02

### Added
- `--deadline` (or `TESTUDOS_DEADLINE`): the whole run's time limit, as `90`,
  `90s`, `50m` or `1h30m`, shared by every package in a workspace. When it
  passes, versions not yet started are recorded as skipped for it, running ones
  are stopped the way a timeout stops them ("Stopped at the run's deadline"),
  and the results are reported. The reusable workflow sets it from
  `timeout-minutes`, five minutes short, unless `env` names it (#267).

### Changed
- A skipped version reports the `skipped` status to progress displays, where
  it reported `failed`.

## [0.55.0] - 2026-11-02

### Changed
- Coverage runs through uv on the host as well as in the test environments:
  `uv tool run --from coverage==V coverage` combines and reports, with the same
  `V` the environments measure with -- 7.17.0, or `TESTUDOS_COVERAGE_VERSION`.
  The `coverage` extra is no longer needed (it still installs, empty), the
  host copy is no longer probed or pinned to, and version-skew errors cannot
  happen (#254).
- Subprocess measurement (pytest-xdist workers) is always on: the project's
  coverage config is merged into the rcfile by a script run under that
  coverage, where it needed coverage importable in testudos' interpreter (#254).
- The rcfile is written once per run rather than once per version.

### Removed
- The `coverage not found` pre-flight check: uv, which the run already
  requires, is what runs coverage.

## [0.54.0] - 2026-11-02

### Changed
- `--discover` follows the workspace's definition: `[tool.uv.workspace]`
  `members` / `exclude`, or the new `[tool.testudos.workspace]` for monorepos
  uv does not manage. Without one, git-ignored directories are no longer
  packages (it lists files through git inside a repository) (#257).

### Added
- `--exclude` / `-x` path globs for directories that are not packages (test
  fixtures, examples, templates), on `run` and `plan` (#257).
- A workspace root's `[tool.testudos]` is inherited by its members: a member's
  own setting replaces the root's, lists included. Only a root that declares a
  workspace is inherited from, and `--dry-run` names what was inherited (#257).

## [0.53.0] - 2026-11-02

### Added
- Allowed-to-fail versions: `allow-failure` in `[tool.testudos]`,
  `--allow-failure` or `TESTUDOS_ALLOW_FAILURE`, taking versions (matched by
  cycle and build) and the words `prerelease` and `freethreaded`. Such a
  version runs and reports -- `FAILED, ALLOWED`, `"allowed_failure": true` per
  version and `allowed_failures` in the summary, a GitHub `::warning` rather
  than an `::error` -- and does not fail the run or stop fail-fast (#266).

## [0.52.0] - 2026-11-02

### Added
- Free-threaded and PyPy builds as Python versions: `--python 3.14t` (or
  `3.14+freethreaded`) and `--python pypy3.10`, and the same in
  `python-versions` and `TESTUDOS_PYTHON_VERSIONS`. `requires-python` is
  matched against the language version (#251).
- `include-variants = ["freethreaded"]` adds the free-threaded build of every
  auto-detected cycle that has one, 3.13 onwards, to the matrix (#251).

## [0.51.0] - 2026-11-02

### Changed
- Each test process gets `PYTEST_XDIST_AUTO_NUM_WORKERS`, the usable CPUs
  divided by the suites running at once, so pytest-xdist's `-n auto` and
  `-n logical` share the machine rather than each claiming all of it: four
  parallel versions on four CPUs ran sixteen busy workers, slowly and with
  timing-sensitive flakes. A workspace counts every package it overlaps, capped
  by `--max-concurrency`. An explicit `-n N`, and a value already set in the
  environment, are left alone (#256).

## [0.50.0] - 2026-11-02

### Added
- Test arguments from the command line, appended to the configured
  `test-args`: everything after `--` (`testudos run -- -m "not slow" -x`),
  `--test-arg` one at a time, or `TESTUDOS_TEST_ARGS` for a shared CI
  template, split the way a shell would. The command line wins over the
  variable; `--` after any other command is a usage error (#265).

### Fixed
- The reusable workflow put its own options after the caller's `args`, so
  `args` ending in `-- <test arguments>` would have handed `--format json` to
  pytest. Its options now come first.

## [0.49.1] - 2026-11-02

### Security
- On GitHub Actions, a line a test suite printed that started with `::` was
  obeyed as a workflow command: a pull request's code could add fake error
  annotations, mask real output with `::add-mask::`, or close testudos' log
  groups. Streamed output and the failed output testudos replays are now
  inside a `::stop-commands::` block with a random token, and an interrupted
  run ends an open block before reporting (#264).

## [0.49.0] - 2026-11-02

### Added
- `testudos plan`: the CI matrix a run would test, as
  `{"include": [{"package", "path", "python", "id"}, ...]}` for
  `strategy.matrix`. It selects packages exactly as `run` does -- named,
  `--discover`ed, narrowed by `--changed-since` -- one entry per package and
  Python version, or per package with `--matrix package`. Past GitHub's 256-job
  limit it falls back to one entry per package. `--format json` adds the
  packages, their versions and what `--changed-since` left out (#261).
- The reusable workflow's `fan-out` input (`none`, `package`,
  `package-version`) runs `testudos plan` in the plan job and one test job per
  entry, with a `discover` input to go with it; a change that reaches nothing
  skips the test job. `per-version-jobs: true` still works and now means
  `fan-out: package-version`, for monorepos too (#261).
- CI calls the reusable workflow a second time, fanned out, so the plan path
  is exercised on every pull request.

## [0.48.0] - 2026-11-02

### Added
- GitHub Actions annotations per failing test, read from the JUnit reports
  `--junit-xml` writes: one `::error` per test, on the test's line in the pull
  request's diff (`file=`, `line=`, found from the test's own frame in the
  traceback), merged across versions -- `tests.test_x::test_parse -- fails on
  3.12, 3.13` -- with the first line of the failure as its message. A version
  the tests account for no longer gets an annotation of its own. GitHub shows
  ten error annotations per step: the tests failing on the most versions come
  first, and the last says how many more there are (#263).
- The job summary gains a grid of the failing tests by Python version
  (❌ / ✅ / –), the first 25 rows shown and the rest collapsed (#263).

### Fixed
- A `|` in a package's error broke the job summary's table.

## [0.47.3] - 2026-11-02

### Fixed
- JUnit reports collided in workspaces. An absolute `--junit-xml` directory was
  keyed on each package's directory name, so `libs/core` and `services/core`
  wrote the same files -- and each version's pre-run cleanup deleted the other
  package's finished report. It is keyed on the package's unique name now. And
  every package named its suite `python-<version>`, so report viewers merged
  them; with more than one package the suite is `<package>/python-<version>`,
  in pytest's reports and in testudos' fallback ones (#253).

## [0.47.2] - 2026-11-02

### Security
- Credentials in a URL -- an index URL like `https://__token__:...@host`, a
  `git+https://<token>@...` test dependency, a test argument carrying a
  database URL -- were printed verbatim by `--dry-run`, in the JSON document's
  `commands`, `setup_commands`, `test_args` and `unpinned_dependencies`, and in
  validation errors. Every rendering now writes the userinfo as `****`; the
  command that runs is unchanged. The README recommends uv's
  `UV_INDEX_<NAME>_USERNAME` / `_PASSWORD`, `.netrc` or a keyring instead (#252).

## [0.47.1] - 2026-11-02

### Fixed
- An explicit patch release was silently dropped: `--python 3.12.3` (or
  `python-versions = ["3.12.3"]`) ran `--python=3.12`, whatever 3.12 uv found.
  A version request now reaches uv as written, pre-releases included
  (`3.14.0rc1` is no longer rewritten to `3.14rc1`), and its shape is checked
  strictly, so `3.12.x` is an error rather than 3.12. `--python 3.11 --python
  3.11.9` now runs both (#250).

## [0.47.0] - 2026-11-02

### Changed
- A setup failure now exits 1, like a test failure; it exited 3, which the
  README told CI to retry. A stale lock under `--locked`, requirements that do
  not resolve and a build that fails are the project's to fix, and the same
  breakage already exited 1 under `--no-setup` (#247).

### Fixed
- An interrupted run -- Ctrl-C, or the SIGTERM a cancelled or timed-out CI job
  sends -- wrote nothing: no JSON document, no step summary, no JUnit. It now
  reports the versions that finished, marks the rest `INTERRUPTED`
  (`"interrupted": true` per version and on the document), writes the JUnit and
  the summary, and exits 2. Coverage is not combined. A further SIGTERM or
  SIGHUP is held off while that is written (#248).

## [0.46.0] - 2026-11-02

### Fixed
- `--changed-since` skipped every member package when the repository root was
  itself a package: every file is inside the root, so a change to its
  `uv.lock`, to CI or to a shared `conftest.py` was attributed to the root
  alone. A change a package owns now also affects the packages nested inside
  it (#246).

### Added
- `[tool.testudos.changed-since]` in the repository root's `pyproject.toml`:
  `ignore` globs for changes that affect no package (`*.md`, `docs/**`) and
  `global` globs for changes that affect all of them, written the way
  `.gitignore` writes them (#258).
- Why each package was picked -- the file that changed, or the package it
  depends on -- in `--verbose` output and as `affected_by` in the JSON (#258).

## [0.45.0] - 2026-11-02

### Added
- Reusable-workflow inputs for what a caller's `env:` cannot pass into a
  reusable workflow (#259):
  - `python-versions`, the organisation's matrix, as `TESTUDOS_PYTHON_VERSIONS`;
  - `env` and the `env-secrets` secret, extra environment one `KEY=VALUE` per
    line, secret values masked;
  - `index-name` with the `index-username` / `index-password` secrets, set as
    `UV_INDEX_<NAME>_USERNAME` / `_PASSWORD` for a private index.
- Each release publishes `constraints.txt`: testudos' runtime dependencies as
  `uv.lock` pins them, with hashes. The reusable workflow installs with it,
  and `uvx --constraints <its URL>` does the same by hand, so a new upstream
  release cannot change or break what runs (#260).
- A `uv-version` input on the reusable workflow, defaulting to the uv it was
  tested with (0.13.6) rather than whatever is newest (#260).
- `install-check.yml` gains a third leg, installing through the constraints
  file the way the reusable workflow does.
- `.github/dependabot.yml` keeps the SHA-pinned actions current.

### Changed
- `astral-sh/setup-uv` is v10.3.3 everywhere (was v4); the reusable workflow
  also caches uv-managed interpreters, which `only-managed` otherwise
  downloads in every job (#260).

## [0.44.3] - 2026-11-02

### Fixed
- The reusable workflow installed testudos without the `coverage` extra, so
  `--coverage` -- the README's own example -- stopped at the pre-flight check
  with exit 3. It installs `testudos[coverage]` now (#245).
- Reusable-workflow artifacts were named `junit-<python>`, so a workflow
  calling it twice failed the second upload. They are
  `<artifact-prefix>-<python>`, the prefix derived from a new `name` input or
  from `working-directory`, and exposed as the `artifact-prefix` output (#262).
- Every test job cloned the full history, which only `--changed-since` needs.
  The checkout is shallow unless the new `changed-since` input is set or `args`
  mentions the flag, and blobless when it is not (#262).
- Matrix jobs shared one uv cache key and raced to save it; each job has its
  own suffix (#262).
- `args` was split on whitespace with no way to pass an argument containing a
  space or a quote. A multi-line `args` is read as one argument per line
  (#262).

### Added
- The reusable workflow writes `--format json --output .testudos/results.json`
  and uploads it with the JUnit XML and any coverage reports (#262).
- README: a `--changed-since` setup that works on pushes as well as pull
  requests, where `github.base_ref` is empty (#262).

## [0.44.2] - 2026-11-02

### Fixed
- Every fresh install of 0.42.0 to 0.44.1 crashed on start with
  `ModuleNotFoundError: No module named 'click'`. testudos imported click
  without declaring it, and typer 0.26 vendors click and no longer installs
  it. click's exceptions are now read off `typer.BadParameter`, so usage
  errors exit 4 on every typer from 0.21 up (#243).
- `coverage combine` from coverage 7.14 on reports an unreadable input in new
  words ("Couldn't use data file", "N files errored"), and a combine that
  dropped a version was reported as a success. Both wordings are recognised,
  and the tally alone is enough when warnings are disabled.
- An exception nothing handled exited 1, which CI reads as failing tests, and
  left no JSON document under `--format json`. It is now reported as a crash
  and exits 3, with the error document written to stdout or `--output` (#249).

### Added
- `install-check.yml` builds the wheel, installs it with its declared
  dependency ranges resolved at their highest and at their lowest rather than
  from `uv.lock`, and runs it end to end against `.github/smoke-project`:
  setup, the suite, coverage and JUnit. It runs on pull requests, weekly, and
  before `python-publish.yml` publishes anything (#244).

## [0.44.1] - 2026-11-02

### Changed
- Comments and docstrings across `src/` and the body of `docs/ARCHITECTURE.md`
  state what the code does and the constraint behind it, not the history of
  how it got there, following the convention CLAUDE.md now sets (#231). The
  decision log keeps the history. No code changes: every module's syntax tree
  is identical once docstrings are removed.

## [0.44.0] - 2026-11-02

### Added
- A reusable GitHub Actions workflow, `.github/workflows/testudos.yml`: it
  resolves the matrix with `--strict-versions`, optionally fans it out to one
  job per Python version, uses uv-managed interpreters, enforces `uv.lock` when
  there is one, and keeps JUnit XML as an artifact (#227).
- A "Running in CI" guide in the README: the reusable workflow, a single job, a
  per-version matrix, and the settings that matter in CI, starting with pinning
  testudos itself (#227).

### Changed
- The release build is pinned by hash: `uv build` on Python 3.13 with
  `--build-constraint .github/build-constraints.txt --require-hashes`, and
  `hatchling==1.33.0` in `build-system.requires`. It installed an unpinned
  `build` on whatever Python "3.x" meant that day (#228).
- CI syncs with `uv sync --locked`, so a `uv.lock` that has drifted from
  `pyproject.toml` fails the job instead of being re-resolved; testudos' own
  dogfood run sets `locked = true` too (#229).
- The dogfood job installs the interpreters `testudos versions --format plain
  --strict-versions` names instead of a hard-coded list that went stale every
  October, runs with `--no-fail-fast`, and keeps its JUnit reports (#230).
- CLAUDE.md asks for comments that state a constraint rather than its history,
  and `executor.py`'s most narrative docstrings are trimmed to match (#231).

## [0.43.0] - 2026-11-02

### Added
- GitHub Actions integration, on when `GITHUB_ACTIONS=true`: each version's
  output in a collapsible `::group::`, an `::error` annotation for each failed
  version, setup failure, timeout or missed coverage threshold (and a
  `::warning` for each warning), and a results table in
  `$GITHUB_STEP_SUMMARY`. `--ci-format github|none` overrides the detection
  (#223). Under `--format json` without `--output`, the workflow commands go to
  stderr, so stdout stays exactly one JSON document.
- `--junit-xml DIR` (config `junit-xml`) writes a JUnit XML report per Python
  version: pytest's own, with a suite named `python-<version>`, and a
  one-test-case report from testudos for any version pytest did not write one
  for -- a setup failure, a timeout, a fail-fast skip, a suite that is not
  pytest. Paths are in the JSON as `junit_xml` (#224).
- `--changed-since REF` tests only the packages a change since `REF` reaches:
  those with a changed file, and those that depend on them, transitively. A
  change outside every package tests all of them. The others are reported as
  not affected (`not_affected` in JSON), and a run with nothing affected exits
  0 (#225).

## [0.42.0] - 2026-11-02

### Added
- A setup phase before each version's tests: the same `uv run` with a probe in
  place of the suite, under its own timeout (`--setup-timeout`, config
  `setup-timeout`, default 900s). It downloads the interpreter and installs the
  environment first, so `--timeout` measures the tests and a slow first install
  no longer eats into it; a failure to install is reported as `SETUP FAILED`,
  with uv's output, instead of as a failing suite (#218). `--no-setup` (config
  `setup = false`) skips it.
- The exact interpreter each version ran on, from the setup probe: in the
  results table (`3.12 (3.12.11)`) and as `"python"` in JSON, with
  `"setup_duration"` and `"setup_failed"` alongside (#222).
- Environment variables for the `run` options -- `TESTUDOS_TIMEOUT`,
  `TESTUDOS_PARALLEL`, `TESTUDOS_GROUP` and the rest, listed in `--help` -- so
  a shared CI template can configure runs through `env:` (#221).

### Changed
- Exit codes say why a run ended: 0 passed, 1 tests or coverage failed, 2
  interrupted, 3 testudos could not run (uv or coverage missing, no version
  data under `--strict-versions`, an environment uv could not install, an
  unwritable `--output`), 4 the command line or a configuration is wrong.
  Everything used to exit 1, and an interrupt exited 130 (#220). The console
  script is now `testudos.cli:entrypoint`.
- Every version runs under a 30-minute timeout unless configured otherwise; a
  hung suite used to run until the CI job's own limit. `timeout = 0` in config
  or `--no-timeout` disables it (#219).
- The endoflife.date request uses Python's standard library instead of httpx.
  httpx, anyio, certifi, httpcore, h11 and idna are no longer installed with
  testudos, and the request verifies TLS against the operating system's trust
  store, so a TLS-inspecting corporate proxy the machine trusts no longer sends
  every run to the bundled fallback list (#217).

## [0.41.0] - 2026-11-02

### Changed
- A single-package run goes through the same path as a workspace run
  (`multi_cli.run_workspace()`, with `WorkspaceRequest.single`), instead of a
  copy of every step in `cli.run()`. Configuration, version resolution,
  coverage settings and their checks, the dry run, coverage reporting, the
  JSON document and the exit code now exist once, so a fix to one mode can no
  longer miss the other -- the drift behind #196, #197, #201 and earlier
  fixes (#216). Output, JSON shape and exit codes are unchanged: a single
  package still streams its output and renders its own table and payload.
- `MultiPackageRunner` records a package whose `TestRunner` cannot be built
  as that package's error, like one whose configuration will not load, and
  keeps the exception (`get_package_cause()`) so `--debug` can show it.
  `get_package_runner()` returns a package's runner.
- `cli_common.fail()` takes the exception behind a recorded error as `cause`.

## [0.40.0] - 2026-11-02

### Added
- `TESTUDOS_PYTHON_VERSIONS="3.11 3.12 3.13"` names the supported cycles in
  place of endoflife.date, so an organisation decides its matrix in one place
  and a commit tests the same versions every day. It is still intersected with
  each project's `requires-python`, a project's `python-versions` still wins,
  and `version_source` reports `env` (#213).
- `TESTUDOS_ENDOFLIFE_URL` fetches the supported cycles from a mirror of the
  endoflife.date API (#213).
- `--strict-versions` (config `strict-versions`, environment
  `TESTUDOS_STRICT_VERSIONS`) fails the run instead of testing the bundled
  fallback list when neither endoflife.date nor the cache answers (#214).
- `testudos versions --format json` prints the versions a run would test, in
  the shape a CI matrix reads with `fromJSON`, with `version_source` and each
  supported cycle's status; `--format plain` prints them space-separated
  (#215).
- `--python-preference` (config `python-preference`) passes through to `uv run`;
  `only-managed` tests uv's own builds, so the patch release no longer depends
  on which Python the runner image has installed (#222).

## [0.39.0] - 2026-11-02

### Added
- `--group NAME` and `--extra NAME` (repeatable), and `test-groups` /
  `test-extras` in `[tool.testudos]`, install a dependency group or an extra in
  each isolated environment, at the versions in `uv.lock`. Test dependencies a
  project already declares no longer have to be copied into
  `test-dependencies`, where they were installed unpinned (#209).
- `--locked` / `--frozen` (and `locked` / `frozen` in config, with
  `--no-locked` / `--no-frozen` to override) pass through to `uv run`. Without
  them a `uv.lock` older than `pyproject.toml` is re-resolved in memory, without
  a word, so the run tests something other than what is committed (#211).
- `--exclude-newer DATE` (config `exclude-newer`) makes uv ignore packages
  released after that date, so unpinned dependencies resolve the same way every
  run (#210).
- The dry-run names the `--with` requirements that resolve to the newest
  release on every run ("Unpinned --with" in text, `unpinned_dependencies` in
  JSON) (#210).

### Fixed
- The README, CLAUDE.md and ARCHITECTURE.md said `uv run --isolated` installs
  only a project's runtime dependencies. It also installs the `dev` dependency
  group, which uv includes by default; other groups and extras are not
  installed unless named (#208).

### Changed
- testudos' own dogfood run installs its test runners from the `dev` extra,
  pinned by `uv.lock`, instead of `test-dependencies`.

## [0.38.0] - 2026-11-02

### Fixed
- `--coverage` measures tests that run in subprocesses, pytest-xdist workers
  above all. `coverage run` measured only its own process, so a fully tested
  project run with `-n 2` reported 0% from a passing run -- testudos' own
  configuration included (#212). With the `coverage` extra installed, the run
  is given the project's coverage configuration plus `patch = ["subprocess"]`,
  in `.testudos/coverage/coveragerc`; every setting of the project's own is
  kept. Without the extra, only the top process is measured, as before.
- A coverage report that measured none of its source's lines warns, with or
  without `--coverage-fail-under`. Such a run used to pass silently.

## [0.37.0] - 2026-11-02

### Fixed
- `FORCE_COLOR` or `--color` no longer floods CI logs during a parallel or
  workspace run. Either made Rich treat the log as a terminal, and the live
  progress table was redrawn into it ten times a second: a 3-second run wrote
  58 copies of the table (29 KB). The live table is now used only when stdout
  is really a terminal (#205).
- A parallel or workspace run whose output is not a terminal prints a line as
  each version starts and finishes (`Python 3.12 passed (41.2s)  2/5`) and,
  while nothing finishes, a `Still running after 5m00s: ...` line every
  minute. It printed nothing between its header and its results, however long
  the slowest version took, so a long CI job looked hung (#206).
- `--format json --output FILE` prints the same readable run as text mode --
  progress, the results table, and the output of failed versions -- and writes
  the document to the file. It printed nothing at all, so a CI job could keep
  a JSON artifact or a readable log, not both (#207). Without `--output`,
  stdout is still exactly one JSON document.

## [0.36.0] - 2026-11-02

### Fixed
- `SIGTERM` and `SIGHUP` stop a run the way Ctrl-C does: every running test
  process is interrupted, given its grace period, then killed, and testudos
  exits 130. Test processes lead their own sessions, so a signal sent to
  testudos never reached them, and Python's default `SIGTERM` action ended
  testudos at once -- a cancelled CI job, `docker stop`, a Kubernetes eviction
  or `timeout(1)` left every running suite behind (#204). A signal that is
  already ignored, such as `SIGHUP` under `nohup`, stays ignored.

### Changed
- testudos declares Linux and macOS as its supported platforms, in the README
  and the package classifiers. Elsewhere a run starts with a warning that a
  timeout or an interrupt stops `uv` but can leave the test process it started
  running (#226).

## [0.35.0] - 2026-10-24

### Fixed
- The `coverage` extra now works when testudos is installed with
  `uv tool install 'testudos[coverage]'`, as the README recommends. testudos
  looked for a bare `coverage` on `PATH`, and a uv tool exposes only its own
  entry point, so `testudos run --coverage` refused to start and
  `testudos coverage combine` reported coverage missing with it installed.
  Coverage now runs through testudos' own interpreter (`python -P -m
  coverage`, so a project's own `coverage/` module in the working directory is
  not run in its place) when that works, and falls back to `coverage` on
  `PATH` when it does not -- including when the extra is installed but broken.
  Which one runs is decided once per process. The
  "coverage not found" message names the extra instead of `pip install
  coverage`, and the README no longer says `run --coverage` works without it.
- Error and warning messages are printed as plain text. They were rendered as
  Rich markup, so `[tool.testudos] must be a table` printed as `must be a
  table`; and under `--format json` the "uv not found" error document carried
  a literal `[link]...[/link]`. Package names and paths in the workspace and
  coverage output are escaped the same way.
- An unknown `[tool.testudos]` key is reported through testudos' own
  warning, naming the `pyproject.toml` it is in, once per package. It went
  through Python's `warnings` module: it named a testudos source line,
  appeared once however many packages shared the typo, and was silenced by
  `PYTHONWARNINGS=ignore`.
- A workspace whose packages all pin `python-versions` no longer looks up the
  supported versions. It printed a fallback warning about a list nothing used
  and reported `"version_source": "fallback"`; a runner given explicit
  versions now never reports a version source, as in single-package mode.
- `testudos versions` marks a cycle compatible when `requires-python` admits
  it. The column was read off the test list, so with `python-versions` pinned
  every other cycle was shown as incompatible.
- `--no-parallel --jobs N` warns that `--jobs` has no effect in a workspace
  too. A package's configured `parallel = true` silenced the warning, though
  `--no-parallel` had made the run sequential.
- Timeouts print as `300s`, not `300.0s`, in the plan, the run header, the
  workspace summary and the timed-out message.
- pytest no longer tries to collect `TestResult`, `TestStatus`, `TestRunner`
  and `TestudosConfig` from the test modules that import them, which printed a
  `PytestCollectionWarning` for each.

### Changed
- `TestudosConfig.from_pyproject()` (and so `TestRunner` and
  `MultiPackageRunner`) no longer raises a `UserWarning` for an unknown
  `[tool.testudos]` key. The message is in the new `TestudosConfig.warnings`
  field instead, and a caller using testudos as a library must read it there;
  the CLI prints it.
- `TestRunner.auto_detects_versions` says whether a runner's versions come
  from the supported-version list, and a workspace hands that list only to the
  packages that read it.
- `tools.tool_version()` returns what `--version` printed; it accepts an
  argv as well as a command name, and `tool_available()` is built on it.
- `CLAUDE.md` no longer says command validation rejects shell metacharacters
  (that filter was removed), and `just ci` is described with the network-test
  step it runs.

## [0.34.1] - 2026-10-24

### Security
- Pinned `certifi` to `>=2026.10.19` directly in `[project.dependencies]`,
  and regenerated `uv.lock` (now at 2026.10.23). It was previously pulled
  in transitively via `httpx` at 2025.11.12, which an OSV scan flagged for
  [GHSA-6q48-6c7w-9gw2](https://osv.dev/vulnerability/GHSA-6q48-6c7w-9gw2)
  ([PYSEC-2026-4320](https://osv.dev/vulnerability/PYSEC-2026-4320)): the
  bundle still trusted the emSign ECC Root CA - G3, under which eight
  revoked eMudhra intermediates had compromised private keys, so anyone
  holding one could mint a certificate for any host. testudos uses that
  bundle for its endoflife.date requests. Fixed upstream in certifi
  2026.10.19.

## [0.34.0] - 2026-10-17

### Removed
- Python 3.10 support for testudos itself: `requires-python` is now
  `>=3.11`. 3.10 reached end of life on 2026-10-01, and testudos tests only
  supported cycles -- its dogfood run had already stopped testing it. This
  is about the interpreter testudos runs on, not the ones it tests: a
  project can still be tested on 3.10 with `--python 3.10` or
  `python-versions`, since uv supplies that interpreter.
- The `tomli` dependency, and the `tomllib` import shims in `config`,
  `versions`, `coverage` and `workspace` (and in
  `scripts/check_version_bump.py`) that existed only for 3.10.

### Changed
- `pyupgrade --py311-plus` over the codebase, with ruff's `UP` rules now
  targeting 3.11 as well: `asyncio.TimeoutError` is the builtin
  `TimeoutError` and `timezone.utc` is `datetime.UTC`.
- ruff and mypy target Python 3.11. The classifiers list 3.11 through 3.15;
  they had stopped at 3.13.
- CI's test job runs on 3.11, the new floor.
- `uv.lock` drops the 3.10-only `exceptiongroup` and
  `backports-asyncio-runner`, and the cp310 wheels. No other package moved.

### Added
- `.github/workflows/update-fallback-versions.yml`, which runs every
  31 October (and on demand) and opens a PR when the stable cycles
  endoflife.date supports no longer match `FALLBACK_VERSIONS`. The edit is
  made by `scripts/update_fallback_versions.py`, which resolves the list
  through testudos, refuses a list that did not come from the API, and
  writes the version bump and changelog entry CI's version check requires.
  CI is dispatched on the PR's branch, because a PR opened with the default
  `GITHUB_TOKEN` starts no workflow run; `ci.yml` gains `workflow_dispatch`
  for it, and its version check runs on a dispatched branch too.
- Tests that rehearse every edit the yearly run makes against this
  checkout's real files, so a change that would break it fails CI the day
  it is made.

## [0.33.28] - 2026-10-17

### Changed
- Supported Python versions come from endoflife.date API **v1**
  (`/api/v1/products/python`) instead of API v0 (`/api/python.json`).
  endoflife.date has deprecated v0 and will decommission it, and a failing
  fetch never fails a run: it falls back to the cache, then to the bundled
  list, with a warning. The day v0 went away, every run would have tested a
  guess. For today's data both APIs resolve the same matrix -- 3.11 through
  3.15, with the same latest releases -- checked by running endoflife.date's
  own v0 generator and a reproduction of its v1 generator over its current
  `products/python.md`.
- A cycle is supported until its `eolFrom` date. v1's `isEol` decides only
  when there is no date: endoflife.date computes it when it builds the site,
  so it lags the date in between. A cycle with neither is not tested.
- The request follows redirects. httpx does not by default and
  `raise_for_status()` treats a 3xx as an error, so a redirect on the API's
  side would have sent every run to the fallback.
- The bundled fallback list gains 3.15, which shipped on 2026-10-09.
- CI's dogfood job pre-installs 3.11 through 3.15, what the run now
  resolves. It was installing 3.10, EOL since 2026-10-01 and no longer
  tested, and downloading 3.15 mid-run.
- `librt`, which mypy depends on in the `dev` extra, is locked at 0.16.0
  rather than 0.7.5. uv builds the dogfood job's dev environment on the
  newest interpreter installed, now 3.15, and 0.7.5 has no 3.15 wheel: its
  source build failed `uv sync` before testudos ran. 0.16.0 ships one, and
  mypy 1.19.1 accepts it (`librt>=0.6.2`).

### Added
- A `network` test that calls the live endoflife.date API and checks the
  response still parses, so a change in its shape fails a CI step instead of
  quietly falling back. The autouse API stub now steps aside for `network`
  tests.

## [0.33.27] - 2026-10-15

### Fixed
- A `test-command` naming a script by path, such as the README's own
  `test-command = "./run-tests"`, works. Its program was passed to
  `uv run --with`, which parses a value containing a slash as a wheel or
  sdist and failed every run. A program containing a `/` is now a file in
  the project, as `execvp` treats it: nothing is installed for it, and under
  `--coverage` it is run as a script rather than as `-m ./run-tests`.
- An unknown `--coverage-report` format fails before any test runs. It was
  only read once reporting began, after the whole suite, and then ended the
  report before the summary and the `--coverage-fail-under` check. The
  configuration already rejected one at load time; both now check the same
  set.
- A version that fail-fast skipped is printed as `- Skipped` in sequential
  progress, not as a second `✗ Failed`.
- With `coverage-combine = false` and data for several versions, the run
  says it is reporting on one of them, as `testudos coverage report` already
  did. It used to report the oldest version alone, with no indication.
- The dry-run plan table and the `--verbose` command line show test
  arguments and paths verbatim: `test_a[param1]` lost its brackets to Rich
  markup there too.
- `--discover` keeps packages named with `--package`, which it used to drop
  without a word.
- A directory named twice (`testudos run . --package .`) is one package. The
  two copies shared a name disambiguation could not separate, and the run
  aborted with "Duplicate package name: pkg (.)".
- An endoflife.date date carrying a UTC offset falls back with a warning
  instead of raising `TypeError` out of the run.
- `[tool.testudos]` that is not a table -- `testudos = "pytest"` under
  `[tool]` -- is reported as such rather than as
  "'str' object has no attribute 'get'".

### Documentation
- README: `--format json` does cover `--coverage` and multi-package runs; the
  coverage source is detected from the layout rather than defaulting to
  `src`; and a path-named `test-command` installs nothing. The
  `--coverage-source` help text said `default: src` as well.
- ARCHITECTURE: `RunOptions`/`RunPlan` live in `executor.py`;
  `resolve_flag()` and `check_coverage_source()` are named correctly, the
  latter stopping the run rather than warning; CI's matrix is described as it
  is (3.10 for the suite, 3.10 and up for dogfood); and the stale import-edge
  counts are gone.
- CLAUDE.md: the same CI matrix correction, and `multi_cli.py` and
  `coverage_cli.py` in the project structure.

## [0.33.26] - 2026-10-15

### Fixed
- Captured test output is printed as plain text rather than Rich markup.
  pytest's parametrize ids are bracketed, so a failing `test_a[param1]` was
  shown as `test_a` (Rich took `[param1]` for a style tag), and one like
  `test_b[/tmp/x]` raised a `MarkupError` after the run, ending it in a
  traceback. Applies to the single-package and workspace "failed output"
  sections and to coverage's own `term`/`term-missing` table.
- `--dry-run` prints the commands verbatim. A requirement with extras,
  `--with 'pkg[extra]'`, was shown as `--with 'pkg'` -- the one thing a dry
  run exists to show was not the command that would run.
- In a workspace, `--no-offline` (or `TESTUDOS_OFFLINE=0`) now overrides a
  package's configured `offline = true`. The workspace merged the two with
  `or`, the merge `TestRunner` had already dropped, so the supported-version
  list was still resolved offline while the package reported itself online.
- A malformed endoflife.date response -- a JSON object such as a proxy's
  error body served with a 200, entries that are not objects, a non-string
  `cycle` -- falls back to the cache or bundled versions with a warning.
  It used to escape the fallback chain as an `AttributeError` traceback.
- The workspace header and dry run report each package's configured
  `parallel` setting when `--parallel`/`--no-parallel` is not given, instead
  of always saying "sequential".
- Workspace failed output lists versions in version order: a plain sort put
  3.10 before 3.9.
- A package whose run raises an exception with no message is reported with
  the exception's type name rather than an empty error, on every path rather
  than only the parallel-packages one.
- A test of the endoflife.date parser hardcoded 3.10's EOL as 2026-10-04 and
  began failing once that date passed. Its dates are now relative to today.

## [0.33.25] - 2026-09-21

### Security
- Pinned `anyio` to `>=4.14.2` directly in `[project.dependencies]`, and
  regenerated `uv.lock` (now at 4.15.1). It was previously pulled in
  transitively via `httpx` at 4.12.0, which an OSV scan flagged for
  [GHSA-82r6-8w77-94w6](https://osv.dev/vulnerability/GHSA-82r6-8w77-94w6)
  (CVE-2026-63374, TLS certificate validation for internationalized domain
  names could accept a cert issued for the wrong IDNA encoding of the host)
  and [GHSA-5p39-cfhj-2xmp](https://osv.dev/vulnerability/GHSA-5p39-cfhj-2xmp)
  (CVE-2026-64847, an undrained stderr pipe on process-pool workers that lets
  attacker-influenced output wedge the pool). Both are fixed upstream in
  anyio 4.14.2.

## [0.33.24] - 2026-09-01

### Changed
- CI runs the test suite under `pytest-xdist`. The suite is sleep-bound
  rather than CPU-bound -- 60s of wall time for 13s of CPU, because the
  timeout and process-tree tests wait on real clocks -- so over-subscribing
  workers past the core count overlaps the waiting instead of competing for
  it. `-n 24` takes a matrix job's pytest step from ~68s to ~20s; the
  dogfood run gets `-n 8` per version in `[tool.testudos] test-args`, since
  its versions already run concurrently.
- The test matrix runs one version, 3.10, rather than four. Testing only the
  oldest was tried once before and reverted because version-specific
  regressions reached main unseen; what makes it safe now is that the dogfood
  job runs the same suite on 3.10 through 3.14 on every pull request, a
  superset of the matrix it replaces. A version-specific failure is now
  reported by dogfood, which names the version in its own results table,
  instead of by four jobs each paying a billed minute to repeat the others.
  3.10 is the one kept because it is the floor `requires-python` admits.
  Coverage moves onto it, with no version condition left to go stale.

### Removed
- The Codecov upload, and the `--cov-report=xml` that existed only to feed
  it. It had been failing on every run with `Token required - not valid
  tokenless upload`, and `fail_ci_if_error: false` reported that failure as
  success -- so the step looked like it worked while posting nowhere. There
  is no token, no `codecov.yml`, no badge and no status check consuming the
  data. The `--cov-fail-under=80` gate is untouched and still runs; only the
  upload is gone. Restoring it needs `CODECOV_TOKEN` in the repo secrets,
  the xml report back, and `fail_ci_if_error: true`.
- Lint, type-check, the version check and the network tests are one `Checks`
  job rather than four. Each was paying ~12s of checkout and `uv sync` to do
  a few seconds of work, and Actions bills every job rounded up to a whole
  minute. They remain separate steps, so a failure still names its own cause.
  The job checks out full history, which only the version check needs, since
  a second of fetching costs less than the job it replaces.

### Fixed
- Cancelling a run no longer leaks the process tree when the cancellation
  lands during subprocess creation. asyncio forks the child well before it
  hands the transport back, and a cancellation arriving in that window left
  `run_single_test_async` without a handle to the child -- so the handler
  that kills the tree was unreachable and Ctrl-C during startup orphaned the
  whole `uv` tree. The creation is now shielded, so the cancellation path can
  still collect what it made and kill it. Rare on an idle machine, reliable
  on a loaded one, which is how running the suite under xdist surfaced it.
- The dogfood job installs 3.14 alongside 3.10-3.13. The run resolves five
  cycles, not four, so every CI run was downloading an interpreter in the
  middle of the timed step -- the thing the job's own comment warned about.

## [0.33.23] - 2026-08-31

### Changed
- `RunOptions` and `RunPlan` are defined in `executor.py`, with the code that
  consumes them, and re-exported from `runner.py`. Every executor entry point
  takes a `RunPlan`, but the plan lived in `runner.py`, which imports
  `executor` -- so `executor` imported it back under `if TYPE_CHECKING:`. That
  was correct and there was never a runtime cycle, but the guard was
  load-bearing rather than incidental, and the executor's input contract sat
  one layer above it. Importing either name from `testudos.runner` keeps
  working.
- `resolve_flag()` is public. It crosses a module boundary now that
  `TestRunner` resolves `offline` and `include_prerelease` with the same
  merge rule the plan builder uses.

### Added
- `tests/test_import_graph.py` asserts the properties the architecture
  claims: the runtime import graph is acyclic, the leaf modules import
  nothing internal, and no core module imports the presentation layer except
  the two edges that do, named explicitly. A new edge fails the test rather
  than passing unnoticed.

## [0.33.22] - 2026-08-31

### Added
- The workspace types are part of the public API: `MultiPackageRunner`,
  `WorkspaceConfig`, `WorkspaceResult`, `PackageSpec` and `PackageResult`.
  Multi-package testing is a documented, flag-supported feature, and
  `MultiPackageRunner(...).run_all(RunOptions(...))` was already treated as a
  supported call -- but driving one in code meant importing private module
  paths covered by no stability promise.
- `run_single_test_async` is exported, so all three async entry points are.
  Two of them were, which was an arbitrary line.

### Documentation
- `testudos/__init__.py` says what the public API is and what is
  deliberately outside it -- `ui` and `output` (which would tie a caller to
  Rich and to a moving JSON schema), `tools`, and the CLI entry points -- so
  the omissions read as decisions rather than oversights.

## [0.33.21] - 2026-08-31

### Documentation
- `docs/ARCHITECTURE.md`'s module diagram says what it is. It drew 14 edges
  of a 51-edge runtime graph and read as complete, understating coupling in
  the one place a reader checks it. It is now labelled as orchestration flow,
  the `executor -> runner` `TYPE_CHECKING` edge is drawn explicitly (the one
  mutual dependency in the codebase, and the one a reader would most want to
  see), and a layer table records the acyclic structure -- including the two
  edges that run against it, `versions -> ui` and `workspace -> ui`.

## [0.33.20] - 2026-08-31

### Changed
- A workspace dry run builds each package's plan once. The dry-run branch
  rendered the workspace -- which plans every package -- and then called
  `_package_plans()` a second time purely to compute the exit code, so the
  whole workspace was planned twice. `RunPlan.__post_init__` renders and
  validates the argv for every version, so that validation ran twice too,
  and any future side effect in plan construction would have as well.

## [0.33.19] - 2026-08-31

### Changed
- `_write_json_or_exit()` lives in `cli_common.py` as `write_json_or_exit()`
  instead of being defined identically in both `cli.py` and `multi_cli.py` --
  same body, same docstring, same handling. `output.py` keeps owning the
  writing and stays free of typer; the CLI's reaction to a write that failed
  sits next to `fail()`, which it uses.

## [0.33.18] - 2026-08-31

### Changed
- `capture_output` is an argument to the sequential executor path rather
  than a `RunPlan` field. `run_single_test()` read it; both async paths
  ignored it entirely and always piped, since concurrent runs would
  interleave -- so the same field meant "maybe" on one path and nothing on
  the other two, in an object `--dry-run` renders and that is exported
  publicly. `RunOptions.capture_output` still carries what the user asked
  for, and `TestRunner.run()` passes it to the one path with a choice to
  make. Library callers of `run_single_test()` or `run_tests_sequential()`
  that set it on the plan should pass `capture_output=` instead.

## [0.33.17] - 2026-08-31

### Changed
- The CLI builds `RunOptions` once and hands the same object to both
  branches. It was forwarded by hand to a 28-parameter `_workspace_request()`
  at two call sites, and single-package mode built a third `RunOptions`
  inline -- so adding one flag touched six places in `cli.py`, which is the
  drift `RunOptions` exists to prevent. `_workspace_request()` now takes 13
  parameters, all of them genuinely workspace-scoped.

### Fixed
- `capture_output` is set for workspace runs. It was set only in the inline
  single-package construction, so it was silently `False` for every
  workspace run. No behaviour changes today -- the async executor paths
  capture unconditionally -- but the two paths no longer disagree about what
  was asked for.

## [0.33.16] - 2026-08-31

### Fixed
- A package that could not be planned no longer gets a coverage report. With
  `--coverage` it still went through `handle_coverage_reporting()` with an
  empty version list, which printed "No coverage data files found" and set
  `coverage_failed` -- a second, misleading failure for a package that never
  ran and whose real reason was already recorded.
- An exception with no message no longer renders as an unexplained NOT
  PLANNED. The gather backstop stored `str(outcome)`, which is `""` for
  `raise RuntimeError`, and an empty error is falsy everywhere it is read --
  so the package was counted as errored and no reason appeared in the table,
  the summary or the JSON. It falls back to the exception's type name.

### Changed
- `--discover` prunes excluded directories instead of filtering them out
  afterwards. `root.rglob("pyproject.toml")` traversed every `.git`, `.venv`
  and `node_modules` in full and dropped the results at the end; on a
  monorepo with several populated virtualenvs that was the slowest part of
  discovery and found exactly the same packages.

## [0.33.15] - 2026-08-31

### Fixed
- The workspace dry-run JSON reports the ceiling that will actually be
  enforced. Each package's plan carries the `max_concurrency` that package
  would get on its own, which is right for a standalone run and wrong once a
  workspace shares one limiter -- a package configuring
  `max-concurrency = 64` was reported as 64 while the run enforced 4. The
  text dry-run had this right all along; only the JSON disagreed. The
  workspace payload now reports the resolved ceiling once, at the top, and
  omits the per-package key. Single-package payloads are unchanged, key
  order included.

## [0.33.14] - 2026-08-31

### Fixed
- Test durations are measured with `time.monotonic()` rather than
  `time.time()`. A wall-clock step during a long matrix run -- an NTP
  correction is the ordinary case -- produced a negative or wildly inflated
  duration in the results table and in the JSON payload. Nothing reads these
  as absolute timestamps, and `cli.py` already measured its wall clock this
  way; both executor paths now match it.

## [0.33.13] - 2026-08-31

### Fixed
- Explicit Python versions are de-duplicated after patch truncation.
  `--python 3.11 --python 3.11.9` names one cycle twice and both truncate to
  `3.11`, and neither was dropped: the dry run reported two identical
  `uv run` commands, the suite ran twice, and it was counted once -- results
  are keyed by version, so the second run overwrote the first. The same
  applied to `python-versions = ["3.11", "3.11.9"]` in `[tool.testudos]`.

## [0.33.12] - 2026-08-31

### Fixed
- A timezone-aware cache timestamp is a cache miss rather than a crash. An
  offset-bearing ISO timestamp is valid JSON of the right shape and parses
  fine, and then `datetime.now() - cached_time` raised `TypeError: can't
  subtract offset-naive and offset-aware datetimes` out of `testudos run` --
  contradicting the rule that nothing about the cache may fail a run.
- A future-dated cache timestamp expires instead of never expiring. Clock
  skew, or a machine whose clock was later corrected, made the age negative,
  and a negative age is never greater than the TTL, so a stale cache was
  pinned indefinitely. The age must now fall between zero and the TTL.

## [0.33.11] - 2026-08-31

### Fixed
- The pre-flight `uv` and `coverage` checks no longer leave orphaned
  processes behind when a tool hangs. `subprocess.run(..., timeout=...)` kills
  the direct child only, so anything a hanging shim had forked -- the shape of
  a `uv` wrapper waiting on a stale network mount -- survived the check and
  the whole run. The check itself always returned promptly; the leaked
  processes were the defect. It now spawns into its own process group and
  signals the group on timeout, then reaps the child and closes the pipes.

### Changed
- Process-tree termination moved from `executor.py` to `tools.py`, which both
  the executor and the pre-flight check already depend on. The alternative
  was a second copy of process-group handling; `tools.py` stays stdlib-only.

## [0.33.10] - 2026-08-31

### Fixed
- `testudos run` announces offline mode when it comes from configuration.
  The announcement was computed from the flag and the environment before the
  `TestRunner` existed, so a project with `offline = true` in
  `[tool.testudos]` was resolved offline in silence -- while `testudos
  versions`, which reads `runner.offline`, said so. Both now read the
  resolved setting. The workspace path reads it from the packages, since
  offline can come from any package's own configuration.
- A workspace dry run reports the timeout its packages configure. The line
  read `options.timeout`, the CLI request, so a workspace whose packages
  configure one displayed nothing. It now names the number when the packages
  agree, says "per-package configuration" when they do not, and "none" when
  there is no timeout at all.

## [0.33.9] - 2026-08-31

### Added
- `--debug` (and `TESTUDOS_TRACEBACK`) prints the traceback behind a failure
  and the reasons for what a run skips. Every broad handler collapsed its
  exception into one line and re-raised `from None`, which suppresses the
  chain entirely, so a bug in the run path reached a CI log as a single
  sentence with no stack. The collapsing is right for a user whose
  pyproject.toml has a typo; the flag is how a maintainer asks for the rest.
  The two handlers that swallowed silently -- reading a package name from
  pyproject.toml, and pre-registering a package's versions with the live
  display -- now say what they skipped and why under the same flag.
  `--no-debug` overrides the environment variable.

## [0.33.8] - 2026-08-31

### Changed
- `--offline` and `--include-prerelease` are tri-state, like `--parallel`,
  `--coverage` and `--no-index` already were. They merged with `or` against
  the configuration, so a project with `offline = true` in `[tool.testudos]`
  had no CLI value that meant "no". Both now accept `--no-offline` /
  `--no-include-prerelease` and route through `_resolve_flag()`: the flag
  wins where it was given, the configuration decides where it was not.
  `TESTUDOS_OFFLINE` gained the same third answer -- unset says nothing and
  defers to the configuration, while a falsey value is a refusal that
  overrides a configured `true`.

### Fixed
- `_offline_from_env()`'s docstring said a bare `TESTUDOS_OFFLINE=` means
  yes; the empty string is in `_FALSEY_ENV_VALUES`, so it means no. Rewritten
  to describe what the code does. `README.md` also listed the falsey values
  incompletely -- it omitted `""`, `n` and `f` -- and did not mention that
  case and surrounding whitespace are ignored.

## [0.33.7] - 2026-08-31

### Fixed
- Two packages sharing a `[project].name` no longer abort the whole
  workspace. `--discover` could find them on the user's behalf and the run
  then failed with "Duplicate package name: shared" and tested nothing. The
  guard was load-bearing -- the runner's contexts, the workspace results and
  the per-package coverage settings are all keyed by display name -- so the
  names are now made unique at construction instead: a collision renders as
  `shared (libs/a)`, relative to what the colliding packages have in common.
  `validate()` keeps its duplicate check as a backstop.

## [0.33.6] - 2026-08-31

### Fixed
- `--discover` no longer skips the package at the discovery root. The search
  excluded the root's own `pyproject.toml` unconditionally, so `--discover`
  failed with "No packages found" on a single-package repository -- testudos'
  own among them -- and, in a monorepo whose root is also distributable,
  silently left that package untested behind a count that looked plausible.
  The root is now included when its `pyproject.toml` declares a package (a
  `[project]` or `[tool.poetry]` table) and still skipped when it carries
  only tool configuration.

## [0.33.5] - 2026-08-31

### Fixed
- The multi-package results table and summary now account for versions that
  fail-fast skipped. `WorkspaceResult.get_summary()` computed
  `skipped_versions` and no text renderer read it, so a package that stopped
  on its first version rendered a row that did not reconcile -- 4 versions,
  0 passed, 1 failed, nothing saying where the other three went -- right
  after the live display had correctly shown "1 failed, 3 skipped". The
  table gains a Skipped column and the summary a `, N skipped` note,
  matching what the single-package path and the JSON payload already did.
- The workspace summary reports elapsed wall-clock time rather than the sum
  of every version's duration. `wall_clock_time` was measured and handed to
  the JSON payload only; the text summary fell back to
  `WorkspaceResult.total_duration`, so four packages across three versions
  finishing in 1.7s were reported as 5.0s. The overstatement grew with the
  concurrency ceiling -- the output was least accurate exactly where
  parallelism helped most.

## [0.33.4] - 2026-08-31

### Fixed
- A concurrency ceiling below one no longer hangs the run.
  `resolve_max_concurrency()` returned the first value it was given with no
  lower bound, so `RunOptions(max_concurrency=0)` -- a supported call, since
  `RunOptions` and `MultiPackageRunner` are both public exports -- produced
  an `asyncio.Semaphore(0)`, which never admits anyone: the run never
  completed and never spawned a single process. A negative value raised
  `ValueError` from the semaphore constructor mid-run rather than at plan
  time. The resolved ceiling is now at least 1, whichever source supplied
  it. The CLI (`--max-concurrency`, `min=1`) and the config schema already
  rejected these values, so nothing reachable from the command line
  changes.

## [0.33.3] - 2026-08-31

### Fixed
- A partial `coverage combine` failure is no longer silent. `coverage
  combine` exits **0** when only *some* inputs are unreadable: it prints
  "Couldn't combine data file ..." and skips them. Only the exit code was
  inspected, so a version whose data could not be read vanished from the
  combined report and `--coverage-fail-under` was checked against the
  versions that were left -- reporting green. The realistic trigger is a
  schema skew, host coverage 7.x against a 8.x isolated environment, which
  is exactly the case the skew hint was written for and could never reach.
  Combine's output is now read as well as its exit code, and its stdout is
  captured into the error, so a total failure with `disable_warnings` set no
  longer reports only "Unknown error".
  ([#134](https://github.com/martinristovski/testudos/issues/134))

## [0.33.2] - 2026-08-31

### Fixed
- `--dry-run` prints commands that can be copied and run. They went through
  the Rich console, which hard-wraps at the console width -- 80 whenever
  stdout is not a terminal -- so `testudos run --dry-run > plan.txt` on a
  project with a moderately long path produced a command broken mid-token,
  which is the one thing `--dry-run` exists not to do. Command lines are now
  printed with `soft_wrap`, as are errors and warnings, whose text was
  wrapped mid-sentence for the same reason.
  ([#133](https://github.com/martinristovski/testudos/issues/133))

## [0.33.1] - 2026-08-31

### Fixed
- Captured test output is capped rather than accumulated without limit.
  Every byte a suite wrote was kept in memory for the whole run and then
  serialised into the `--format json` payload, and concurrency multiplies it
  -- a workspace of twenty packages across four versions holds eighty of
  those buffers at once, so a runaway loop printing to stdout, or a test
  dumping a large fixture on failure, was a plausible OOM. Each stream now
  keeps 512 KiB of its head and 512 KiB of its tail, with a marker naming the
  bytes elided between them; the async path applies the cap as it reads.
  `output_truncated` in the JSON payload tells a consumer it is not seeing
  everything.
  ([#132](https://github.com/martinristovski/testudos/issues/132))

## [0.33.0] - 2026-08-31

### Fixed
- `--with` and `test-dependencies` accept the PEP 508 direct references they
  always should have. The character class they were matched against omitted
  `#`, so installing from a monorepo subdirectory
  (`pkg @ git+https://host/r.git@main#subdirectory=libs/pkg`) and pinning a
  wheel by hash (`...whl#sha256=...`) were both rejected at plan time with no
  workaround; it omitted `\` too, so a Windows path could not be passed
  either. Requirements are parsed with `packaging.requirements.Requirement`
  now -- which answers the actual question -- with paths and URLs uv can
  install from allowed alongside, and the value is stripped rather than
  forwarded to uv with its whitespace. A leading `-`, which uv would read as
  one of its own options, is still rejected.
  ([#131](https://github.com/martinristovski/testudos/issues/131))

## [0.32.3] - 2026-08-31

### Fixed
- A timed-out sequential run keeps what the suite printed even when the
  post-kill drain times out too. The pipes can outlive the kill whenever the
  suite left a process outside the group -- a double-forking daemon, or a
  fixture using `Popen(start_new_session=True)` -- and the second
  `communicate()` was wrapped in `suppress(TimeoutExpired)` with the locals
  left at None, so the bytes the exception carried were dropped on the floor.
  That is the only clue to where a suite hung, on the path that is the
  default mode. They are read off the exception now.
  ([#130](https://github.com/martinristovski/testudos/issues/130))

## [0.32.2] - 2026-08-31

### Fixed
- A project whose own `[tool.coverage.run] parallel = true` is set can
  collect coverage again. Parallel mode turns `--data-file=X` into a *base*
  name -- coverage appends a machine/pid/random suffix and never writes X --
  so every `testudos run --coverage` ended with "No coverage data files
  found" and exit 1 with the data sitting right there, the suffixed files
  were never overwritten and grew without bound, and
  `list_coverage_data_files()`'s unanchored regex matched them anyway,
  yielding versions like `3.11.vm.7140.XPXvIdVx`. Each version's fragments
  are now folded back into its own data file before reporting, the fragments
  are consumed rather than left behind, clearing a run's data removes them
  too, and the version regex is anchored.
  ([#129](https://github.com/martinristovski/testudos/issues/129))

## [0.32.1] - 2026-08-31

### Fixed
- An invalid `requires-python` is reported instead of dumping a traceback.
  `SpecifierSet()` raises `InvalidSpecifier` -- or `TypeError` for a
  non-string -- and the CLI catches only `VersionResolutionError`, so
  `"^3.11"` (Poetry syntax in a PEP 621 field), `"3.11"` (missing operator)
  and `3.11` (a TOML float) each produced a full Rich traceback from both
  `testudos run` and `testudos versions`. Each now names what is wrong and
  what to write instead.
  ([#128](https://github.com/martinristovski/testudos/issues/128))

## [0.32.0] - 2026-08-31

### Fixed
- Errors go to stderr, so `--format json` is machine-readable on every path.
  There was no stderr console at all: `print_error` wrote to the same console
  as `print_info`, so `testudos run --format json | jq .` failed to parse on
  every error exit -- the tool skipped Rich displays, passed `quiet=json_mode`
  and gated every info print to keep stdout pure, and then each error path
  defeated all of it with styled prose hard-wrapped at 80 columns.
  ([#127](https://github.com/martinristovski/testudos/issues/127))

### Added
- A JSON error document. In `--format json`, a run that fails before it can
  report results writes `{"schema", "success": false, "error"}` to stdout (or
  to `--output`), so a consumer always receives one parseable object. The new
  `cli_common.fail()` is the one place that ends a run this way, shared by the
  single-package and workspace paths.
  ([#127](https://github.com/martinristovski/testudos/issues/127))

## [0.31.1] - 2026-08-31

### Fixed
- Undecodable test output no longer crashes the run. The sequential capture
  path opened its pipes with `text=True`, which wraps them in a
  `TextIOWrapper` with `errors="strict"`, so one byte the locale cannot
  decode raised `UnicodeDecodeError` out of `communicate()` and took down the
  whole run -- losing the results of versions that had already passed. Under
  `LC_ALL=C` in a minimal container, a check mark in a plugin's summary line
  is enough. Both executor paths now capture bytes and decode through
  `_decoded()` with `errors="replace"`, as the async path always did, and the
  timeout path's post-kill drain is covered too. This also removes a second
  inconsistency: `text=True` translated pytest's `\r` progress rewrites to
  `\n`, so the same run reported different captured text depending on
  `--parallel`.
  ([#126](https://github.com/martinristovski/testudos/issues/126))

## [0.31.0] - 2026-08-31

### Fixed
- The fallback warnings can no longer be switched off by the environment.
  All three went through `warnings.warn`, so a CI job with
  `PYTHONWARNINGS=ignore` set for unrelated reasons lost them entirely and
  the run proceeded on the bundled `FALLBACK_VERSIONS` with no indication at
  all -- a project with `requires-python = ">=3.9"` silently dropped 3.9 and
  3.10 from its matrix and reported success. They go through the project's
  own `print_warning` now, which also drops the `versions.py:529: UserWarning:`
  prefix that meant nothing to anyone without the source.
  ([#125](https://github.com/martinristovski/testudos/issues/125))

### Added
- `version_source` in the `--format json` payloads (`api`, `cache`,
  `stale-cache` or `fallback`), so a machine consumer can tell a resolved
  matrix from a guessed one. Present for run, dry-run and workspace payloads
  whenever versions were auto-detected; omitted when the user named them, as
  no fallback chain was consulted. The workspace reports the least
  trustworthy source any of its packages resolved through.
  ([#125](https://github.com/martinristovski/testudos/issues/125))
- `ui.err_console`, a stderr console. `print_warning` writes there, so a
  warning can no longer land in the middle of the JSON document `--format
  json` promises on stdout.
  ([#125](https://github.com/martinristovski/testudos/issues/125))

## [0.30.1] - 2026-08-31

### Fixed
- An endoflife.date response that yields no cycles is treated as a failure
  rather than an answer. An empty array, a CDN edge serving `[]`, or a schema
  change that makes every entry unparseable raises nothing, so the result was
  returned without a warning and written to the cache -- where it served "no
  Python is supported" for the full 24-hour TTL, long after the API
  recovered, and every run in that window died with "No Python versions
  found ... Supported versions: ". The documented fallback chain now engages:
  stale cache, then the bundled list, warning on the way. A cache holding an
  empty version list is not usable either, so one poisoned by an older
  testudos is ignored, and an empty result is never written.
  ([#124](https://github.com/martinristovski/testudos/issues/124))

## [0.30.0] - 2026-08-31

### Fixed
- Coverage source detection reads every build backend the ecosystem uses.
  Only hatchling's wheel target and setuptools were consulted, so Poetry,
  flit, PDM and hatch's *global* `[tool.hatch.build]` table were invisible
  and detection fell through to a `src/` those layouts do not have --
  coverage measured nothing, the run still exited 0, and every report failed
  with "No data to report". Also fixed alongside it: a `py-modules` entry can
  now survive the existence check (`mymod` is on disk as `mymod.py`), a PEP
  420 namespace package is found without an `__init__.py` at its root, and
  the project root is never offered as a source -- `--source=.`, which
  `[tool.setuptools.packages.find] where = ["."]` produced, measures
  `tests/` and everything else lying around and dilutes the total until a
  threshold means nothing.
  ([#123](https://github.com/martinristovski/testudos/issues/123))

### Changed
- A coverage source that does not exist now stops the run instead of warning
  and continuing. Nothing would be measured, so the coverage verdict would
  be reached on no data at all; the run failed a step later anyway, with
  "No data to report" naming nothing that would point at the source. The
  workspace path names every package with a missing source before it stops,
  not just the first.
  ([#123](https://github.com/martinristovski/testudos/issues/123))

## [0.29.0] - 2026-08-31

### Changed
- Auto-detection now places a Python cycle by the release `uv` will actually
  install, not by `X.Y.0`. A cycle used to be admitted or rejected on whether
  its `.0` release satisfied `requires-python`, while `uv run --python=3.12`
  installs the newest 3.12.x -- so `>=3.12.4` dropped 3.12 although uv
  installs 3.12.11, and `>=3.11,<3.12.5` tested 3.12 with a release the
  project declares unsupported. The cycle's `latest` from endoflife.date is
  matched instead, with `X.Y.0` kept as the fallback when it is unknown (an
  older cache, or the bundled fallback list). **This changes which versions
  get tested for any project with a patch-level bound in `requires-python`.**
  ([#122](https://github.com/martinristovski/testudos/issues/122))

## [0.28.2] - 2026-08-31

### Fixed
- A project's own `[tool.coverage.report] fail_under` no longer turns a
  successful report into a testudos error. `coverage report/html/json/lcov`
  exit 2 when that threshold is not met -- *after* writing the report -- and
  any non-zero exit was read as a generation failure, so the rendered
  coverage table was surfaced as an error message. It also made
  `_get_coverage_summary()` return None, which left testudos' own
  `--coverage-fail-under` unevaluable ("Could not read coverage totals").
  Exit 2 is now "written, threshold not met", and the totals are parsed off
  the front of `coverage json -o -` so the `Coverage failure: ...` line
  coverage appends after the payload no longer breaks the parse.
  ([#121](https://github.com/martinristovski/testudos/issues/121))

## [0.28.1] - 2026-08-31

### Fixed
- A coverage run now owns its data directory: every planned version's data
  file, and the combined file, are deleted before the first version runs.
  `coverage run --data-file=X` only truncates `X` for a version that actually
  executes, so a fail-fast skipped or timed-out version left the previous
  run's file in place -- and the reporting step, which selects data files by
  existence, folded a run-old number into this run's totals. A
  `--coverage-fail-under` gate could pass on coverage nothing in this run had
  measured. Reporting is also handed the versions that ran rather than the
  versions that were requested.
  ([#120](https://github.com/martinristovski/testudos/issues/120))

## [0.28.0] - 2026-08-30

### Fixed
- A timeout in the async executor now reports what the suite printed before it
  was killed, as the sequential path already did. That is the path `--parallel`
  and every multi-package run take, so the common case was the one with no
  diagnostic at all: the version failed with nothing but "Test timed out after
  N seconds", and `--format json` emitted `null` for its output. The fix is to
  read the two pipes into buffers the executor owns instead of calling
  `proc.communicate()`, whose accumulated chunks are discarded when a timeout
  cancels it -- and are gone from the stream reader too, so no second call can
  recover them. ([#96](https://github.com/martinristovski/testudos/issues/96))

## [0.27.12] - 2026-08-30

### Fixed
- `--jobs` without parallel mode says so instead of being silently ignored.
  It caps concurrency inside the parallel executor and is read nowhere else,
  while its help text promised "maximum number of parallel jobs" without
  mentioning the requirement. The check reads the resolved plan rather than
  the flag, so `parallel = true` in `[tool.testudos]` counts -- and in a
  workspace, one package configuring parallelism is enough to make the flag
  meaningful. ([#90](https://github.com/martinristovski/testudos/issues/90))

### Changed
- `CLAUDE.md` no longer states a test count. It said 347 against a suite of
  449, and a hardcoded number drifts on every PR that adds a test --
  `docs/ARCHITECTURE.md` dropped its own in 0.26.9 for the same reason.

## [0.27.11] - 2026-08-30

### Fixed
- The `uv` and `coverage` pre-flight checks answer instead of raising. Only
  `FileNotFoundError` was caught, which covers a tool that is absent but not
  one that is present and unusable: a `uv` without its execute bit raises
  `PermissionError` and a bad `PATH` component raises `NotADirectoryError`.
  Both are `OSError`, so the check that exists to produce a friendly message
  produced a traceback instead.
  ([#89](https://github.com/martinristovski/testudos/issues/89))
- Both checks pass a timeout. A tool that hangs on `--version` -- a stale
  network mount, a shim waiting on something -- hung the run before any test
  had started, with nothing to show for the wait.

### Changed
- The two checks share one `tools.tool_available()`, so they cannot diverge.

## [0.27.10] - 2026-08-30

### Fixed
- `RunPlan.from_options()` copies every list instead of storing the config's
  own list object. `test_args` was a direct alias, and the `or` expressions
  for `coverage_source`, `index` and `find_links` yielded the config's list
  whenever the CLI side was empty, so a plan and the `TestudosConfig` it came
  from shared mutable state. Nothing mutates them today, but in a workspace
  that config is held for the whole run and re-read afterwards for coverage
  settings, so one `plan.test_args.append(...)` would have quietly rewritten a
  package's configuration for every later reader. `test_dependencies` already
  copied; the rest now match it, as do the caller's `versions` and any list
  arriving from the CLI.
  ([#88](https://github.com/martinristovski/testudos/issues/88))

## [0.27.9] - 2026-08-30

### Fixed
- `--output` into a directory that does not exist creates it, rather than
  ending the command in an unhandled `FileNotFoundError`. `--output` is
  CI-facing, so naming a not-yet-existing reports directory is the ordinary
  first use. ([#87](https://github.com/martinristovski/testudos/issues/87))
- An `--output` path that genuinely cannot be written -- a directory in the
  way, no permission, a full disk -- is reported as an error and exits 1
  instead of raising a traceback. It lands at the worst moment: the whole test
  run has finished, and its results were being lost to a message about the
  output path.

## [0.27.8] - 2026-08-30

### Fixed
- A workspace text dry-run prints the commands that would run, per package.
  It stopped at the version list, while the single-package text output and the
  workspace JSON output both showed them -- and per-package configuration (a
  differing `test-command`, `test-dependencies` or index setting) is exactly
  what a workspace dry-run exists to verify, and is invisible in the settings
  block above. ([#86](https://github.com/martinristovski/testudos/issues/86))
- A package whose plan will not build -- an invalid test command, say -- is
  reported as that package's error in both renderings rather than leaving the
  command as an unhandled exception. Building a plan renders the argv, so this
  is where such a command is rejected.

### Changed
- Both workspace dry-run renderings build their plans through one helper, so
  the text output cannot show something the JSON output does not.

## [0.27.7] - 2026-08-30

### Fixed
- A workspace run warns about coverage source directories that do not exist,
  naming the package. Only the single-package path checked, so in a monorepo a
  package whose `coverage-source` pointed at a missing directory collected
  nothing and reported "No data to report" -- warned when tested on its own,
  silent when tested alongside its neighbours. The check is now one shared
  helper, so the two paths cannot drift apart again.
  ([#85](https://github.com/martinristovski/testudos/issues/85))
- The workspace resolves complete coverage settings. `coverage_source` was
  never passed in, so `settings.source` came out None and nothing read it --
  the executed command was right, which is exactly what made the omission
  invisible. It is now resolved from the same inputs the plan builder uses,
  and it is what the warning checks.

## [0.27.6] - 2026-08-30

### Fixed
- Config validation rejects booleans for numeric settings. `bool` is a
  subclass of `int`, so `isinstance(True, int)` is true and every setting
  declared `int` or `float` -- `max-jobs`, `max-concurrency`, `timeout`,
  `coverage-fail-under` -- accepted a TOML boolean. The range checks did not
  catch it either (`True < 1` is false), so `max-jobs = true` validated and
  became 1, and `timeout = true` became a one-second timeout that fails a real
  suite for reasons that look nothing like a config typo.
  ([#84](https://github.com/martinristovski/testudos/issues/84))

### Changed
- Type errors in configuration name the accepted types readably (`expected int
  or float or null`) rather than printing a raw tuple of Python classes.

## [0.27.5] - 2026-08-30

### Fixed
- `TESTUDOS_OFFLINE=no` no longer enables offline mode. Only `""`, `"0"` and
  `"false"` counted as off, so every other value -- including the ones a user
  reaches for to turn something off -- enabled it. The failure was silent and
  in the wrong direction: someone overriding an inherited `TESTUDOS_OFFLINE`
  got exactly what they were trying to disable, and the version matrix then
  came from a stale cache with nothing looking wrong. `no`, `off`, `n`, `f`
  and surrounding whitespace are now handled, and the `--offline` help says
  which values mean off.
  ([#83](https://github.com/martinristovski/testudos/issues/83))

## [0.27.4] - 2026-08-30

### Fixed
- The dry-run JSON payloads carry the `schema` key. Both run payloads had it,
  and `output.py` exists to give CI "one machine-readable shape whichever mode
  produced it", but a consumer reading a dry run had to special-case the one
  shape missing the key it was told to version-check against. Additive, so the
  schema version is unchanged.
  ([#82](https://github.com/martinristovski/testudos/issues/82))

## [0.27.3] - 2026-08-30

### Fixed
- The collapsed multi-package progress display counts skipped versions as
  done. `TestStatus.SKIPPED` was tallied nowhere, so a package whose run
  fail-fasted sat at "1/3" for the rest of the workspace run despite having
  finished -- the same defect the decision log already records for the
  single-package results table ("0/1 passed after a fail-fast on three
  versions is a lie"). The status text names them too (`1 failed, 2
  skipped`), and a package whose versions were all skipped no longer reports
  "All 0 passed". ([#81](https://github.com/martinristovski/testudos/issues/81))

## [0.27.2] - 2026-08-30

### Fixed
- `testudos coverage report` picks the data file it says it does. The comment
  said "most recent" but the code took the last of a lexicographic sort, which
  is neither chronological nor version order: with data from 3.9, 3.10 and
  3.13 present it chose 3.9. It now takes the most recently written file, with
  the newest Python version breaking a tie -- versions of one run finish close
  enough together to share an mtime.
  ([#80](https://github.com/martinristovski/testudos/issues/80))
- Reporting on one version when several data files exist now says so, and
  points at `testudos coverage combine`. Silently, a single-version report
  looked like a report on the whole run.
- `list_coverage_data_files()` sorts by `version_sort_key` rather than by
  filename, so "3.9" no longer sorts after "3.10" and a pre-release suffix
  lands where it belongs.

## [0.27.1] - 2026-08-30

### Fixed
- `--coverage-report term` and `term-missing` produce output again. Both
  formats write to stdout rather than to a file, so they have no
  `report_paths` entry, and their captured stdout was read only on the
  failure path and dropped on success -- leaving both as no-ops, and
  indistinguishable from each other, which is the entire difference
  `term-missing` exists for. The captured table is now returned and printed
  by both `testudos run --coverage` and `testudos coverage report`, including
  when a `--coverage-fail-under` gate has just failed, which is when seeing
  what is uncovered matters most.
  ([#79](https://github.com/martinristovski/testudos/issues/79))
- `CoverageSummary.missing_lines` is populated. It was declared, documented
  and never assigned anywhere; the per-file arrays are already in the JSON
  payload the summary is read from.

### Added
- `--format json` coverage blocks carry `missing_lines` (file -> line
  numbers) when anything is uncovered. Additive, so the schema version is
  unchanged.

## [0.27.0] - 2026-08-30

### Changed
- The five tests that really run `uv` -- and so really resolve packages from
  PyPI, in a subprocess the in-process stub cannot see -- are marked `network`
  and deselected by default (`addopts = -m 'not network'`). They are worth
  keeping, being the only tests that exercise the real `uv` boundary, but the
  suite was documented as hermetic in three places while they quietly were
  not, and on a warm cache they are fast enough to look like the rest. Run
  them with `pytest -m network`; CI runs them as their own step, so an index
  outage fails a step that names the cause.
  ([#78](https://github.com/martinristovski/testudos/issues/78))
- Those tests are skipped for the right reason. The guard was "is `uv`
  installed", never "is there an index", so in an offline or index-restricted
  environment they failed rather than skipped.
- `CLAUDE.md`, `README.md` and `docs/ARCHITECTURE.md` now say the *default*
  suite is hermetic, and that an opt-in network suite is not.

### Fixed
- Every run in the network suite has an explicit timeout. Without one, a slow
  or unreachable index hung the tests until CI's own limit killed the job,
  with nothing said about why.

## [0.26.9] - 2026-08-30

### Added
- Timeout tests for the two executor entry points that still had none:
  `run_tests_sequential()` and `run_tests_sequential_async()`. The
  single-version calls and the parallel orchestrator were already covered;
  these close the matrix, and one of them asserts the property that path is
  async for -- that a timing-out run does not block a concurrent one.
  Fail-fast after a timeout is covered too: the remaining versions are
  recorded as skipped rather than dropped.
  ([#77](https://github.com/martinristovski/testudos/issues/77))

### Changed
- `docs/ARCHITECTURE.md` records why the timeout tests own a real process tree
  instead of mocking the subprocess, and drops a test count that goes stale
  with every change.

## [0.26.8] - 2026-08-30

### Fixed
- The isolated environment's `coverage` is pinned to the version on the host's
  PATH. It was installed unpinned, so it resolved to whatever was newest on
  PyPI at run time, while `combine` and `report` shell out to the host's copy.
  Coverage data files carry a schema version and a newer writer cannot be read
  by an older reader, so the first time a machine's pinned coverage fell behind
  -- a long-lived CI image, a lockfile-pinned dev environment -- every project
  on it started failing to combine.
  ([#76](https://github.com/martinristovski/testudos/issues/76))
  The pin applies only to a plain release version: a host running a
  pre-release, a dev build or a locally patched coverage is left unpinned,
  since asking PyPI for a version that is not there would turn a working run
  into a resolution failure.
- A combine failure caused by that skew now says so. coverage's own message
  names the data file and the two schema numbers, but not the fact that two
  different coverage versions were involved, which is the piece of information
  needed to fix it.

## [0.26.7] - 2026-08-30

### Fixed
- The default `--max-concurrency` is now measured from the CPUs this process
  can actually use. It came from `os.cpu_count()`, which reports the host's
  logical CPUs and is blind to both affinity masks and cgroup quotas, so a
  container pinned to 2 CPUs of a 64-core node defaulted to a ceiling of 64 --
  the limiter that exists to prevent exactly that oversubscription, sized from
  the wrong machine. Kubernetes runners with a `cpu` limit, `docker run
  --cpus=N` and `taskset` are all affected; GitHub-hosted runners are full VMs,
  which is why it had not bitten yet. The default is now the smallest of
  `os.process_cpu_count()` (or `sched_getaffinity` before Python 3.13) and any
  cgroup v2/v1 CPU quota, since a CPU limit does not narrow the affinity mask
  and an affinity mask is invisible to the quota.
  ([#75](https://github.com/martinristovski/testudos/issues/75))

## [0.26.6] - 2026-08-30

### Fixed
- Coverage no longer silently measures nothing on a flat-layout project. With
  no `coverage-source` configured, `src` was substituted deep inside the
  command builder -- downstream of the only place that checks the value
  against the filesystem -- so a project whose code sits at the repo root got
  `--source=src` pointing at nothing, with no warning. Coverage then collected
  no data, the test run still exited 0, and every report format failed with
  "No data to report" without naming the `src` assumption that caused it.
  ([#74](https://github.com/martinristovski/testudos/issues/74))

### Added
- The coverage source is detected instead of assumed when none is configured:
  the packages declared to the build backend (hatch or setuptools), else
  `src/`, else the importable packages and modules at the project root. The
  resolution now happens where the value is validated, so a source that does
  not exist is warned about however it was chosen, and the warning says how to
  set one.

## [0.26.5] - 2026-08-30

### Fixed
- `parallel`, `coverage` and `no-index` set to true in `[tool.testudos]` can
  now be turned off from the CLI. All three merged with `or`, so once the
  config said true no invocation could say false: a project with
  `parallel = true` could not be run one version at a time to read streamed
  output while debugging -- the one situation where sequential mode matters
  most -- without editing pyproject.toml. Each is now a tri-state option
  (`--parallel/--no-parallel`, `--coverage/--no-coverage`, and
  `--no-index/--use-index`, the last spelled that way because `--index`
  already names an extra index URL), defaulting to "unset" and resolved at
  the single merge point, which generalises the `--no-timeout` fix rather
  than adding a flag per setting.
  ([#73](https://github.com/martinristovski/testudos/issues/73))

## [0.26.4] - 2026-08-30

### Fixed
- `--package` no longer silently adds the current directory. The positional
  path defaulted to `.` and was always seeded into the package list, so
  `testudos run --package ./pkg1 --package ./pkg2` -- the form printed in the
  README and in the command's own help -- tested three packages, or failed
  outright on a directory the user never named when the current one was not
  a package. The positional path now joins the list only when it is actually
  given, which is what `testudos run . --package ./other` means and what
  `--discover` already did. ([#72](https://github.com/martinristovski/testudos/issues/72))
- `testudos run --package ./other` tests `./other`, not the current
  directory. With one `--package` and no positional path the run took the
  single-package route, which read the positional path and so tested the
  wrong package entirely.

## [0.26.3] - 2026-08-30

### Fixed
- One unresolvable package no longer aborts the entire workspace run. The
  parallel gather ran without `return_exceptions`, so the first package that
  failed to resolve cancelled its siblings and discarded every result already
  collected -- in a monorepo, one package's configuration mistake became a
  total CI outage with no signal about the rest of the workspace. A package
  that cannot be planned (its config will not load, or its `requires-python`
  leaves no testable version) is now recorded as that package's own failure,
  the run continues, and the summary reports `N could not be planned` and
  names each one with its reason. The run still exits non-zero.
  ([#71](https://github.com/martinristovski/testudos/issues/71))
- A workspace dry-run reports a package it cannot plan instead of showing it
  with an empty version list, and exits non-zero.

### Added
- The workspace summary gains an `errored_packages` count, and a package that
  could not be planned carries an `error` field in `--format json` output --
  additive, so the schema version is unchanged.

## [0.26.2] - 2026-08-30

### Fixed
- A version cache that cannot be written or read no longer aborts the run.
  Three paths broke out of the documented fallback chain (fresh cache -> API
  -> stale cache -> bundled list) with an unhandled exception, which reached
  the CLI as a raw traceback: a successful API fetch was discarded when the
  cache write failed (read-only `$HOME`, unwritable `XDG_CACHE_HOME`, a full
  disk, a hardened sandbox); an unreadable cache file raised `OSError`; and
  valid JSON of the wrong shape raised `KeyError` or `TypeError`. Cache
  writes are now best-effort, and anything unusable on read is treated as a
  miss. ([#70](https://github.com/martinristovski/testudos/issues/70))
- The cache is written through a temporary file and `os.replace()` rather
  than in place. The file is shared by every testudos process on the machine
  and written under no lock, so interleaved writes -- the normal state of
  affairs in a monorepo or a CI matrix with a shared cache mount -- could
  leave a partially written file for a concurrent reader to trip over.

## [0.26.1] - 2026-08-30

### Fixed
- `testudos versions` now answers with the versions `run` would actually
  test. It resolved versions without ever loading `[tool.testudos]`, so a
  pinned `python-versions` matrix was ignored entirely, `offline = true` was
  overridden by a network call the project had disabled, and
  `include-prerelease` had no effect. It now resolves through the same
  `TestRunner` that `run` uses, and the supported-version list is fetched
  once and handed to that resolution, so the API is consulted a single time
  and a fallback warning is printed once rather than twice.
  ([#69](https://github.com/martinristovski/testudos/issues/69))
- The `versions` table now lists a version that will be tested even when
  endoflife.date does not list it as supported (a pinned `python-versions`
  entry for an EOL cycle), rather than printing a `Will test:` line naming a
  version with no row above it. Rows are version-sorted.

## [0.26.0] - 2026-08-30

### Fixed
- `--timeout` now ends a run instead of hanging it. `uv run` forks the
  interpreter that runs the tests, so the tree is `testudos -> uv -> python`;
  killing only the direct child left the test process alive holding the
  inherited pipes, and the async executor's `await proc.wait()` then never
  returned. A configured timeout therefore hung `--parallel` runs and every
  multi-package run -- both go through the async path -- rather than stopping
  them. Test processes are now spawned as their own process-group leader and
  the whole group is signalled on timeout (SIGTERM, then SIGKILL), and every
  wait on the way out is bounded so no descendant can block the coroutine
  again. ([#67](https://github.com/martinristovski/testudos/issues/67))
- A timeout no longer orphans the test process. Previously it kept running
  after the run recorded it as timed out: burning CPU, still writing
  `.testudos/coverage/`, invisible to the `--max-concurrency` limiter, and
  holding the inherited stdout so anything piping testudos' output blocked
  until the runaway finished on its own. Interrupting a run (Ctrl-C, or a
  cancelled task in a workspace) takes the tree down for the same reason.
  ([#68](https://github.com/martinristovski/testudos/issues/68))
- The sequential path now reports whatever the suite printed before a timeout,
  rather than discarding it. (The async path still discards it; recovering it
  means owning the read buffers, which is left to its own change.)
- An interrupted run forwards SIGINT to the tree rather than SIGTERM, so the
  suite still runs its own teardown -- pytest flushes coverage and prints a
  summary on SIGINT and dies silently on SIGTERM. Giving the child its own
  session is what stopped the terminal from delivering that SIGINT itself.
- A timed-out result no longer counts the time spent stopping the run toward
  its duration, which could report 310s against a 300s timeout.

### Added
- `tests/test_timeout.py`: the timeout paths had no test at all, which is how
  the hang shipped. The new tests drive a stub `uv` that forks a grandchild
  and assert the tree is actually dead afterwards -- they fail on the previous
  release. ([#77](https://github.com/martinristovski/testudos/issues/77))

## [0.25.4] - 2026-08-30

### Fixed
- Releases reach PyPI again. 0.25.3 calls `python-publish.yml` as a reusable
  workflow, which fixed the trigger but broke the upload: PyPI Trusted
  Publishing does not support reusable workflows, and rejected the artifact
  because the attestation's Build Config URI named `release.yml` (the caller)
  rather than the configured `python-publish.yml`. Authentication matched --
  the OIDC exchange uses `job_workflow_ref` -- so the failure surfaced only at
  the attestation check, and v0.25.3 was tagged but never published.
  `release.yml` now dispatches `python-publish.yml` with `gh workflow run`
  instead. `workflow_dispatch` is one of the two events the default
  `GITHUB_TOKEN` may still trigger, so this keeps the fix for the original bug
  while leaving the publishing job a top-level workflow, which is the
  configuration PyPI supports. The dispatch is asynchronous, so the release job
  polls for the resulting run and fails if the upload failed rather than going
  green over it.
  ([#93](https://github.com/martinristovski/testudos/issues/93))

## [0.25.3] - 2026-08-29

### Fixed
- Merging to main now actually publishes to PyPI. `release.yml` creates the
  GitHub release with the default `GITHUB_TOKEN`, and GitHub does not start a
  workflow run from an event created with that token, so
  `python-publish.yml`'s `on: release` trigger never fired for an automated
  release. Nine releases (0.15.0-0.19.0, 0.22.0-0.24.0, 0.25.1) were tagged on
  GitHub and never uploaded to PyPI; every version that did land had been
  published by a manual `workflow_dispatch`. `release.yml` now calls
  `python-publish.yml` directly as a reusable workflow, which runs under its
  own `push` event rather than depending on one that will never be delivered.
  `workflow_dispatch` is kept for manual publishes and backfills.
  ([#91](https://github.com/martinristovski/testudos/issues/91))

## [0.25.2] - 2026-08-29

### Added
- `--format json` now covers multi-package (`--package`/`--discover`) runs
  and `--coverage`, instead of being rejected for either. A workspace run
  produces a `packages` object keyed by package name, each shaped like the
  single-package payload; coverage (single- or multi-package) adds a
  `coverage` block with `percent_covered`, `covered_lines`/`total_lines`,
  `fail_under` and `passed`, and generated report paths. The `coverage` key
  is always present when coverage was enabled, even when reporting failed
  outright (no data, a combine error) with no summary to show, so a
  consumer can tell "coverage passed" from "coverage was never attempted"
  rather than the key being silently absent. Both payloads now carry a
  `schema` version key. `--dry-run --format json` also now works for a
  workspace, listing each package's plan.
  ([#58](https://github.com/martinristovski/testudos/issues/58))

## [0.25.1] - 2026-08-29

### Fixed
- Multi-package startup no longer resolves each package's supported Python
  versions one at a time. `get_supported_versions()` depends only on the
  offline flag, not on any package's `requires-python`, so it is now fetched
  once per distinct effective offline setting (usually once for the whole
  workspace) and shared with every `TestRunner`, instead of being called
  serially inside `MultiPackageRunner._ensure_initialized()`. With a cold
  cache and an unreachable API, this used to make every package pay the full
  retry budget before the first test could start; now only one package does.
  ([#59](https://github.com/martinristovski/testudos/issues/59))

## [0.25.0] - 2026-08-22

### Fixed
- `--no-timeout` no longer does nothing when a timeout is configured. The
  CLI/config merge ran twice: `cli.py` resolved the flag to "no timeout"
  correctly, and `RunPlan.from_options` then read that absence as "the user
  said nothing" and put `timeout = 300` back. `RunOptions` now carries
  `no_timeout` alongside `timeout`, and `from_options` is the only place the
  two are merged, so a refusal and an omission stay distinguishable. This
  affected single-package and workspace runs alike.
  ([#57](https://github.com/martinristovski/testudos/issues/57))
- A project that enables parallelism through `[tool.testudos] parallel = true`
  alone gets the parallel display again. Moving the CLI/config merge into
  `RunPlan.from_options` left the single-package display branches reading the
  un-merged `--parallel` flag, so the run went parallel while the CLI printed
  the sequential header and took the sequential display. Worst of all it
  skipped the failed-output block, and since the parallel executor always
  captures, a failing run printed no test output whatsoever. Those branches
  now read the plan, as the dry-run table already did.

### Changed
- The CLI is three modules instead of one. `cli.py` keeps the typer command
  signatures — those cannot be collapsed, since typer derives the entire CLI
  from them — while `multi_cli.py` holds the workspace path and
  `coverage_cli.py` holds coverage settings, report rendering and the
  `testudos coverage` subcommands. `cli.py` went from 1,493 lines to 893.
- The workspace path takes one `WorkspaceRequest` rather than twenty-four
  hand-forwarded parameters. Forwarding by hand is how `--no-timeout` came to
  be collapsed en route in the first place.
- Coverage rose from 83% to 90%, with the `coverage` subcommands, the
  workspace routing, the dry-run rendering and the live display now covered.
  CI enforces a floor of 80%.

## [0.24.0] - 2026-08-22

### Changed
- Test arguments are no longer filtered for shell metacharacters. Commands run
  as an argv list with `shell=False`, and arguments sit after the command name
  where `uv run` stops parsing its own flags — so nothing in an argument could
  reach a shell or reconfigure uv, and the filter was rejecting every argument
  containing a `$` — `--ignore-glob='*$py.class'`, a `-W` filter with an
  anchored message regex, any path with a `$` in it — with no workaround but
  rewriting the value. `--rootdir=$PWD` is accepted too, and arrives as the
  literal `$PWD`, since nothing expands it either.
  ([#55](https://github.com/martinristovski/testudos/issues/55))
- `test-command` is a command line rather than a single program name. It is
  split with `shlex`, so `test-command = "python -m unittest discover"` is one
  setting instead of a program plus hand-split `test-args` — a papercut for
  anyone migrating from tox. Only the first word is treated as a package name
  for `--with`; an interpreter is never installed, so a suite run as
  `python -m pytest` should name pytest in `test-dependencies`. Under
  `--coverage` the command is rewritten for `coverage run`, which is itself
  the interpreter: `python -m unittest` becomes `-m unittest`,
  `python script.py` becomes `script.py`, and a console script keeps its
  existing `-m <script>` form.
- A `test-command` starting with `-` is now rejected with an explanation.
  `uv run` reads it as one of its own options and answers with a usage error;
  the old character-class check happened to reject `--python=3.9` but let `-c`
  through.

### Removed
- `validate_test_args` is no longer exported from `testudos`, and
  `validate_test_arg` is gone. `validate_test_command` now returns the command
  split into a list of argv words rather than the string it was given.

## [0.23.0] - 2026-08-22

### Added
- `--max-concurrency` (`-C`), a ceiling on how many `uv` processes a run has in
  flight at once — packages and versions together — defaulting to one per CPU.
  Package-level and version-level concurrency were bounded by two independent
  semaphores, each defaulting to "all of them", with nothing bounding their
  product: `testudos run --discover --parallel` on a twenty-package monorepo
  across four Python versions asked for eighty simultaneous environment builds,
  which on a laptop or a 2-core runner causes timeouts and OOM kills that look
  like flaky tests. One limiter is now shared by every package and every
  version of a run, so the guarantee is a count of processes whatever the
  workspace looks like. `--jobs` and `--package-jobs` stay as per-level caps
  within it, and `max-concurrency` can be set in `[tool.testudos]` for a
  package tested on its own. The dry-run plan and `--format json` report the
  ceiling that will be enforced.
  ([#54](https://github.com/martinristovski/testudos/issues/54))

## [0.22.0] - 2026-08-22

The four open bug reports against the coverage path and the colour flag.

### Fixed
- Multi-package mode honours each package's coverage configuration. Report
  formats, `coverage-fail-under` and `coverage-combine` were hardcoded to
  `["term"]`, no threshold and always-combine, so a package that asked for
  HTML and a 90% gate in its own `pyproject.toml` got a plain terminal report
  and no gate as soon as it was tested alongside another package. Settings are
  now read from the package being reported on, with CLI options overriding,
  exactly as in single-package mode — and a package whose config sets
  `coverage = true` now gets a report even without `--coverage` on the command
  line. ([#51](https://github.com/martinristovski/testudos/issues/51))
- `coverage combine` no longer destroys the per-version data it reads.
  coverage.py deletes its inputs unless `--keep` is passed, which was not,
  so `testudos coverage combine` worked exactly once and then answered "No
  coverage data files found. Run tests with --coverage first." to someone who
  had just done that — and per-version coverage was unrecoverable after any
  `testudos run --coverage`, since that combines automatically. `testudos
  coverage clean` is now the only thing that removes coverage data.
  ([#52](https://github.com/martinristovski/testudos/issues/52))

- `--color` and `--no-color` reach all of the output. `cli.py` imported the
  console object by value at import time, while `configure_console()` rebinds
  the module global, so the flag only ever applied to what `ui.py` printed:
  the dry-run table, the failed-test output and the live progress display kept
  the console they were handed at import and stayed coloured through
  `--no-color`. `cli.py` reads `ui.console` through the module, so there is one
  binding. ([#56](https://github.com/martinristovski/testudos/issues/56))

### Changed
- Coverage is reported whenever data was collected, not only when every
  version passed. Gating it on a clean run meant the data was collected and
  then thrown away, no report was generated in any requested format, and
  **`--coverage-fail-under` did not run at all** — a coverage regression could
  hide behind an unrelated test failure. The test verdict and the coverage
  gate are now independent and both feed the exit code, and a report that
  covers only some of the versions tested says which ones.
  ([#53](https://github.com/martinristovski/testudos/issues/53))

## [0.21.0] - 2026-08-22

Follow-up to an architecture review. Two advertised features were broken, the
option-threading that caused them is gone, and the docs now describe what
actually ships.

### Fixed
- `testudos run --python 3.14.0rc1` — an example in the CLI's own help —
  crashed with an unhandled `ValueError`. Three sort keys in `ui.py` split each
  version on `.` and called `int()` on the parts, so `"3.14rc1"` raised while
  rendering the results table. A shared `version_sort_key()` now parses
  properly and sorts unparseable input last instead of raising.
- `--parallel-packages` did not run packages in parallel. `TestRunner.run_async()`
  fell through to the blocking `run_tests_sequential()`, stalling the event
  loop and serialising every package (and freezing the live display).
  `run_tests_sequential_async()` awaits each subprocess instead.
- Pre-release Python cycles are now genuinely excluded by default. The
  `--include-prerelease` flag previously had no effect at all: endoflife.date
  reports an in-development cycle as a bare `"3.15"`, so both branches of the
  check returned the same answer and unreleased Pythons could silently join a
  test matrix. Release status is now read from the API's `latest` and
  `releaseDate` fields.
- `--dry-run --coverage` no longer creates `.testudos/coverage/` in a project
  it promised not to touch. The coverage path getters created directories as a
  side effect; creation moved to an explicit `ensure_coverage_dir()`.
- Fail-fast no longer erases the versions it never reached. A three-version run
  that failed on the first reported `0/1 passed` and dropped the rest; skipped
  versions are now recorded with `TestStatus.SKIPPED`, rendered as `SKIPPED`,
  counted separately in the summary, and reported in `--format json`.
- `--coverage-fail-under` is checked against exact totals. The summary was
  scraped from the terminal report when a `term` format was requested, and that
  report rounds — at 79.6% coverage it says 80%, and the threshold passed.
- A relative `working_dir` was applied twice. uv resolves `--directory` against
  the process cwd and the executor also sets `cwd`, so
  `TestRunner(project_path=Path("pkg"))` looked for `pkg/pkg`. Plans now resolve
  it to an absolute path.

### Added
- `test-dependencies` config key and a matching `--with` flag, injecting extra
  packages into each isolated environment. `uv run --isolated` installs only a
  project's *runtime* dependencies, so a suite needing pytest plugins
  previously had no way to get them.
- `testudos versions` shows whether each cycle is stable or pre-release, and
  names any pre-release it excluded.
- `tests/conftest.py` stubs the endoflife.date API and isolates the version
  cache per test.

### Changed
- `RunPlan` is now the single fully resolved execution spec, built by
  `RunPlan.from_options()`, and the executor takes nothing else:
  `run_tests_sequential` went from 15 parameters to 2,
  `run_tests_parallel_async` from 14 to 2, `build_test_command` from 11 to 2.
  A single option like `index-strategy` appeared 46 times across four modules;
  it now appears 23.
- Every `uv run` command comes from `executor.build_test_command()`. `RunPlan`
  re-implemented it (without validation, and joining argv on spaces) and
  `coverage.build_coverage_test_args()` was a third, unreferenced copy. Dry-run
  output is now the real command, shell-quoted.
- `pytest`, `pytest-asyncio` and `pytest-cov` are dev dependencies rather than
  runtime dependencies, so installing testudos no longer pulls a test stack
  into the tool environment. `coverage` moved to a `coverage` extra — the one
  the README already documented.
- The endoflife.date retry budget is two attempts at a 5s timeout, down from
  three at 10s plus 3s of backoff; an offline invocation blocked for up to ~33s
  before falling back.
- CI runs the full 3.10–3.13 matrix and the dogfood job on pull requests, not
  only on `main`.
- Documentation rewritten to describe what ships. `docs/ARCHITECTURE.md` is now
  a single reference with a dated decision log; `DESIGN_DECISIONS.md`,
  `MULTI_PACKAGE_DESIGN.md` and `IMPLEMENTATION_ROADMAP.md` folded into it. The
  README documents every current flag, and no longer suggests
  `pip install testudos[coverage]` against a non-existent extra or
  `testudos run --no-color` against an option that lives on the app.

### Removed
- `ExecutorError`, `CoverageError`, `CoverageNotAvailableError` and
  `MultiPackageRunnerError`, none of which were ever raised, plus a dead
  `except ExecutorError` handler.
- `TestudosConfig.get_effective_max_jobs()`, `validate_version_list()` and
  `version_strings()`, none of which had a caller outside their own tests.
- `coverage.build_coverage_test_args()` and `_parse_coverage_report()`.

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
