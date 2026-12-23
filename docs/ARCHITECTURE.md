# Testudos Architecture

> A testing harness for Python packages using uv's isolated environments.

This describes what the code does today. Where a detail matters, the module
is named — the source is the reference, and this document does not repeat it.

The approach is drawn from:

- [You Just Don't Need Tox](https://lukasatkinson.de/2025/just-dont-tox/) by Lukas Atkinson
- [uv for testing multiple Python versions](https://daniel.feldroy.com/posts/2025-10-uv-just-for-testing-multiple-python-versions) by Daniel Feldroy
- [Testing multiple versions of Python in parallel](https://sebastian.lauwe.rs/blog/parallelising-makefile-uv/) by Sebastian Lauwers

## Goals

1. **Simplicity** — minimal configuration, sensible defaults
2. **Speed** — uv's caching, plus parallelism at two levels
3. **Flexibility** — customisable versions, commands and dependencies
4. **Integration** — everything configurable from an existing `pyproject.toml`

---

## Modules

| Module | Responsibility |
|---|---|
| `cli.py` | Typer commands, option parsing, output routing |
| `multi_cli.py` | The run path, for one package or many: `WorkspaceRequest`, `run_workspace()`, display |
| `coverage_cli.py` | Coverage settings, report rendering, `coverage` subcommands |
| `cli_common.py` | Ending a run: the error message, and the JSON error document |
| `runner.py` | `TestRunner`: version resolution and run orchestration |
| `plan.py` | `RunOptions` → `RunPlan` resolution, validation, and building every `uv run` argv |
| `executor.py` | Results, one version's setup and test run, and the sequential and parallel executors |
| `process.py` | Running one subprocess to completion or its timeout: process groups, bounded capture |
| `cpus.py` | Usable CPUs (affinity and cgroup quotas), the default concurrency ceiling, pytest-xdist's share |
| `versions.py` | endoflife.date fetch (standard library), caching, version resolution |
| `python_version.py` | The validated `PythonVersion` type and sorting |
| `config.py` | `[tool.testudos]` loading and schema validation |
| `coverage.py` | Coverage collection, combining, reporting |
| `_rcfile.py` | Not imported: run as a script under the run's coverage, it writes the project's coverage config plus subprocess measurement as an rcfile |
| `tools.py` | Pre-flight checks for the external tools we shell out to, and process-tree termination |
| `workspace.py` | Package discovery and multi-package result types |
| `changes.py` | `--changed-since`: which packages a change since a git ref reaches |
| `multi_runner.py` | Concurrent orchestration across packages |
| `ui.py` | Rich tables, live progress displays, the stdout/stderr consoles |
| `output.py` | The `--format json` payload |
| `github.py` | GitHub Actions: log groups, annotations, the job summary |
| `junit.py` | JUnit XML for the versions pytest wrote no report for |

`--debug` (or `TESTUDOS_TRACEBACK`) prints the stack behind a failure and the
reasons for what a run decides to skip. The broad handlers exist so that a
typo in a pyproject.toml is one line rather than a traceback; the flag is how
a maintainer reading a CI log asks for the rest.

Two consoles, not one: `ui.console` writes the run's output to stdout, and
`ui.err_console` writes everything else — `print_error` and `print_warning` —
to stderr. `--format json` promises stdout is one parseable document, and
before the split every error path emitted styled, hard-wrapped prose there
instead. Under `--format json --output FILE` stdout is not reserved for the document,
so the run prints exactly what it prints in text mode and writes the document
to the file as well: `json_mode` (a document is produced) and `stdout_json`
(stdout carries nothing else) are separate flags, or `--output` would print
nothing at all.

Progress has two renderings, chosen by `ui.live_display_supported()`: a Rich
`Live` table when stdout is really a TTY, and `ui.PlainProgress` -- one line
per started or finished version, plus a heartbeat -- otherwise.
`ui.run_with_progress()` drives either. The check is the stream's `isatty()`,
not Rich's `is_terminal`: `FORCE_COLOR` and `--color` make Rich treat a pipe as
a terminal, and a live display then wrote ten redraws a second into CI logs.

In JSON mode `cli_common.fail()` also writes an error document
(`{"schema", "success": false, "error", "generated_by"}`) so a consumer
receives an object on the runs it most needs to understand, not just on the
ones that worked.

Every document -- run, workspace, dry run, error -- carries `generated_by`:
the testudos and uv versions (`tools.testudos_version()`, `tools.uv_version()`,
each read once per process), and the GitHub step summary's headline
says the same. `testudos --version` prints both. An organisation bumping
testudos across many repositories reads results side by side, and a result is
only comparable with the tools that produced it.

```mermaid
flowchart TB
    CLI["cli.py"]
    MultiCLI["multi_cli.py"]
    CovCLI["coverage_cli.py"]
    Runner["runner.py<br/><small>TestRunner</small>"]
    Multi["multi_runner.py"]
    Exec["executor.py<br/><small>runs a plan.py RunPlan</small>"]
    Versions["versions.py"]
    Config["config.py"]
    Cov["coverage.py"]
    UI["ui.py / output.py"]

    CLI --> Runner
    CLI --> MultiCLI
    CLI --> CovCLI
    CLI --> UI
    MultiCLI --> Multi
    MultiCLI --> CovCLI
    CovCLI --> Cov
    Multi --> Runner
    Runner --> Config
    Runner --> Versions
    Runner --> Exec
    Exec --> Cov
    Versions --> EOL["endoflife.date"]
    Config --> PyProject["pyproject.toml"]
    Versions --> PyProject
    Exec --> UV["uv run --isolated"]
```

The diagram is orchestration flow, not the import graph: it shows how a run
travels through the modules, and leaves out the leaf utilities almost
everything depends on (`python_version`, `tools`) and the edges into
`ui`/`output`. The real graph has several times as many runtime edges as are
drawn here, so read the source (or `tests/test_import_graph.py`) for coupling
and this for shape.

`RunOptions` and `RunPlan` live in `plan.py`, below the executor that
consumes them. The plan is the executor's input contract -- every executor
entry point takes one -- and nothing it needs sits above it. `runner.py` owns
what it is for: resolving versions and orchestrating a run. `executor.py` was
one 2,200-line module holding the plan, process supervision, scheduling and
CPU detection; each is now its own module (`plan`, `process`, `executor`,
`cpus`). No module re-exports another's names: each is imported from the
module that defines it, so an import shows the real dependency, and only
`__init__.py` gathers names, for the public API. A test patches a name in the
module whose code uses it.

### Layers

The runtime import graph is acyclic. Ordered by what depends on what:

| Layer | Modules |
|---|---|
| L0 | `python_version`, `tools`, `cpus` — stdlib only |
| L1 | `config`, `versions`, `coverage`, `process` |
| L2 | `plan`, `workspace` |
| L3 | `executor`, `changes` |
| L4 | `runner`, `github`, `junit`, `output` |
| L5 | `ui`, `multi_runner` |
| L6 | `cli_common` |
| L7 | `coverage_cli` |
| L8 | `multi_cli` |
| L9 | `cli` |

No edge runs the other way: nothing below the presentation layer imports it,
so the library writes nothing to the terminal. What a core module has to
report comes back as a value for the CLI to print -- a version matrix that
had to fall back is `VersionResolution.warning`.

`tests/test_import_graph.py` holds all of this to it: no runtime cycles, no
core module importing the presentation layer, and every import naming the
module that defines the name.

---

## Version resolution

`versions.py` computes the intersection of two sets:

1. **Cycles endoflife.date still supports**, from API v1's
   `/api/v1/products/python`. A cycle is supported until its `eolFrom` date;
   `isEol` decides only when there is no date, because endoflife.date computes
   it when it builds the site and it lags the date in between. A cycle with
   neither is not tested. API v0 (`/api/python.json`) is deprecated; stay off
   it: a fetch that fails falls back rather than failing the run, so a
   decommissioned endpoint would quietly test the bundled list, with only a
   warning to say so.
2. **Cycles `requires-python` admits.** Each cycle is matched against the
   `SpecifierSet` as the release `uv run --python=X.Y` would install — the
   cycle's `latest` from endoflife.date (`3.12` → `3.12.11`). A cycle with no
   `latest` -- one from `TESTUDOS_PYTHON_VERSIONS`, the bundled list or an old
   cache -- is admitted when the specifier admits any release of it
   (`versions._resolvable_releases()`, over `PATCH_RELEASES`), since the
   command below then asks uv for one of those. Expanding to `X.Y.0`
   unconditionally answered a different question from the one that matters,
   and got patch-level bounds wrong in both directions.

   uv installs the newest release only when it has no 3.12 at all: `--python=3.12`
   takes any installed 3.12 first, and then refuses one `requires-python`
   excludes. So when the specifier rules out any release of a cycle, the
   command asks for the releases it allows -- `--python=>=3.12.4,==3.12.*`
   (`plan.python_request()`, from `RunPlan.requires_python`) -- and uv picks or
   downloads one of those. In a uv workspace `RunPlan.requires_python` joins
   every member's, because uv refuses a member's interpreter over a sibling's
   floor (`plan.project_requires_python()`). Ubuntu 24.04's 3.12.3 failed every 3.12 setup under
   `>=3.12.4` before. Auto-detection intersects with that joined specifier
   too (`resolve_test_versions(workspace_requires_python=)`), so a cycle a
   sibling's floor rules out is not planned: uv would refuse its setup on
   every run. Those cycles are reported with the untested floor's, below.

The cycles `requires-python` admits below the oldest supported one are
recorded too (`versions.untested_admitted()`, any release of each counting, so
`>=3.10.4` admits 3.10): the package claims them and nothing tests them.
So are the cycles its uv workspace's other members rule out. `untested-floor` -- the project's, else `TESTUDOS_UNTESTED_FLOOR`, else `warn`
-- warns, ignores them, or raises in `TestRunner.versions`, where a workspace
records it as that package's error. Named versions are not checked.

Cycles with no stable release yet are then dropped unless
`--include-prerelease` is passed. This matters because endoflife.date lists a
cycle from the moment it is branched and reports it as a bare `"3.15"` — the
cycle string alone cannot tell you whether 3.15 has actually shipped.
`_is_prerelease_cycle()` reads the response's `latest.name` (an unreleased
cycle's newest release parses as `3.15.0a1`) and falls back to `releaseDate`
being in the future.

```mermaid
flowchart LR
    EOL["endoflife.date<br/><small>3.11 … 3.15</small>"] --> Filter["drop pre-release cycles<br/><small>unless --include-prerelease</small>"]
    Filter --> Intersect["∩"]
    PyProj["requires-python<br/><small>'>=3.11'</small>"] --> Intersect
    Intersect --> Result["3.11, 3.12, 3.13, 3.14"]
```

Explicit versions (`--python`, or `python-versions` in config) bypass all of
this: they are validated and used as given, pre-releases and patch releases
included. `PythonVersion.request()` checks a request's shape strictly and
returns it as written, so `--python 3.12.3` reaches uv as `--python=3.12.3`;
`PythonVersion.parse()`, which reduces a version to its cycle, is for
matching and sorting only (#250).

`TESTUDOS_PYTHON_VERSIONS` replaces step 1 instead: the named cycles are the
supported list (`VersionSource.ENV`), checked before the cache or the network,
and still intersected with `requires-python`. It is an organisation's decision
rather than a guess, so it wins over every step of the fallback chain, and the
per-project `python-versions` still wins over it. `TESTUDOS_ENDOFLIFE_URL`
keeps step 1 but fetches it from a mirror.

`strict-versions` turns a `fallback` source into a `VersionResolutionError`,
raised in `TestRunner.versions` so that a workspace records it as each
auto-detecting package's error, the way it records any other resolution
failure.

### Caching and offline behaviour

Responses are cached at `~/.cache/testudos/endoflife.json`
(`XDG_CACHE_HOME` is respected) with a 24-hour TTL. The cache stores cycles
and their release status separately, so it stays readable by versions of
testudos that predate pre-release tracking.

The fallback chain, in order: fresh cache → API → stale cache → the bundled
`FALLBACK_VERSIONS` list. That list is kept current by
`update-fallback-versions.yml`, which runs every 31 October -- after the new
cycle has shipped and the oldest has reached end of life, both of which
happen in October -- and opens a PR when the stable cycles endoflife.date
supports have moved. The script behind it resolves the list
through testudos itself and refuses to write one that did not come from the
API; its assumptions about the files it edits are tested on every CI run,
since the job itself runs once a year. Each fallback warns: resolution returns
the warning (`VersionResolution.warning`) and every command that resolves
versions -- `run`, `run --matrix`, `versions` -- prints it on **stderr**, once,
with `cli_common.say_version_warnings()`, before anything can stop the
command -- not through `warnings.warn`, which a
`PYTHONWARNINGS=ignore` in the environment switches off and which would
otherwise be the whole safety story for a network failure. The step that
answered is also recorded (`VersionSource`: `api`, `cache`, `stale-cache`,
`fallback`) and reported as `version_source` in the `--format json` payloads,
so a CI job can assert its matrix was resolved rather than guessed. A step
that yields *no cycles*
counts as a failure and moves to the next one — an empty API response, or a
cache holding an empty list, is never an answer, and an empty result is never
written to the cache, where it would serve "no Python is supported" for the
whole TTL. The API gets two attempts at a
5-second timeout with a short pause between them; the budget is deliberately
small because this runs before any test starts and a stale cache is a
perfectly good answer.

`--offline` (or `TESTUDOS_OFFLINE`) skips the API entirely and accepts an
expired cache. All three sources are tri-state and read in that order —
`--offline/--no-offline`, then the environment variable, then
`[tool.testudos] offline` — so a configured `true` can be refused;
`include-prerelease` works the same way. The environment variable reads the
usual falsey set — `0`, `false`, `no`, `off`, `n`, `f`, empty — as off,
anything else as on, and *unset* as "said nothing", which is the case that
defers to the configuration. A shorter deny-list would turn
`TESTUDOS_OFFLINE=no` into offline mode *on*, silently and in the direction
opposite to the one asked for.

Nothing about the cache can fail a run. A cache that cannot be read — no
permission, a directory sitting at the path, invalid JSON, or valid JSON of
the wrong shape — is simply a miss, and the chain continues. A cache that
cannot be written is ignored outright: the write is an optimisation for the
next run, so a read-only `$HOME`, a full disk or a hardened sandbox must not
discard an answer already in hand. Writes go through a temporary file and
`os.replace()`, because the file is shared by every testudos process on the
machine and taken under no lock; a concurrent reader sees the old file or the
new one, never a partial write.

`CacheConfig` is injectable, and `cache_config_context()` restores the
previous configuration on exit.

---

## Planning and execution

`RunOptions` is what the user asked for. `RunPlan` is what will happen —
`RunOptions` merged with `[tool.testudos]` by `RunPlan.from_options()`. The
executor takes a plan and nothing else, so there is one description of a run
rather than one per layer.

`from_options()` is the *only* place that merge happens, because only it can
tell an option that was deliberately turned off from one that was never given.
That is why `RunOptions.timeout` keeps `0` apart from `None`: `--timeout 0`
refuses a configured timeout, and collapsed to `None` any earlier it would read
as "unset" and the configured one would win. An absence and a refusal are
different pieces of intent, and only the merge point may collapse them.

The boolean settings say the same thing with a tri-state instead of a second
field: `parallel`, `coverage`, `locked` and the rest are `bool | None`,
`None` meaning "the user said nothing", so a configured `true` can still be
refused (merged with `or`, no value the CLI passed could mean no).
`resolve_flag()` collapses them at the merge point, and the CLI spells the
refusal `--no-parallel`, `--no-coverage`, `--no-locked`.

`RunPlan.__post_init__` builds the argv for every version through
`plan.build_test_command()` and stores it, alongside a `shlex`-quoted
rendering for display. Three consequences follow:

- `--dry-run` shows the planned command. When the choice of `--no-cov`
  depends on the installed pytest, the executor finalizes that switch in
  the same command builder after setup.
- Validation happens at plan time, so an invalid command or argument is
  rejected before anything starts rather than only on execution.
- `working_dir` is resolved to an absolute path. uv resolves `--directory`
  against the process cwd and the executor also sets `cwd`, so a relative
  path would otherwise be applied twice.

### The command

```bash
uv run --isolated --python=3.12 \
  --with pytest --with pytest-asyncio \
  --directory /path/to/project \
  pytest -v
```

`--isolated` gives each version a throwaway environment. `--with` puts the
test command inside it — without that, uv may find a globally installed
pytest running in a different environment with no access to the project's
dependencies. `uv run --isolated` installs the project's runtime dependencies
and its `dev` dependency group, which uv includes by default. Other groups and
extras come from `--group` / `--extra` (`test-groups` / `test-extras`), which
uv installs from `uv.lock` at their locked versions; anything the project does
not declare comes from `test-dependencies` / `--with`, which uv resolves
outside the lockfile, to the newest release unless pinned.
`RunPlan.unpinned_dependencies` names those -- leaving out a requirement that
admits the version `uv.lock` holds of its package, since uv then takes the
locked one, each judged in the environments of the versions tested, where a
marker can leave out a requirement, a pin or a forked lock's entry
(`plan.locked_versions()`, each lockfile parsed once per
modification time and size, since every member of a uv workspace shares the
root's and a 5 MB lock took most of a minute to plan fifty packages against) --
and a run warns about them, the
JSON lists them and `require-pinned` refuses them, since an unpinned plugin is
how a run changes with no change to the project.
`--locked` / `--frozen` pass straight through: without `--locked`, a
`uv.lock` older than `pyproject.toml` is re-resolved in memory, silently.

Where packages come from, how new they may be and which interpreter satisfies
`--python` are uv's own configuration -- `[tool.uv]`, `[[tool.uv.index]]`,
`uv.toml`, `UV_*` -- and testudos has no options for them. Every uv it starts
inherits the environment and runs in the package's directory, so uv reads that
configuration for itself, a workspace root's included. Options of testudos'
own were a second, narrower path to the same settings (an index given as a bare
URL has no name, and uv's `UV_INDEX_<NAME>_*` credentials need one), and a
path that reached the environments but not the host's coverage. Their
`[tool.testudos]` keys and `TESTUDOS_*` variables are refused, exit 4, naming
uv's spelling (`config.REMOVED_UV_SETTINGS`): ignored, they would send
installs to PyPI, or drop an `exclude-newer` cutoff, without a word.

`RunPlan.resolution` other than `locked` adds `--upgrade --resolution
highest|lowest-direct`, and `no_sources` adds `--no-sources`: a fresh
resolution outside the lockfile, which `--isolated` never writes. Both turn a
configured `locked` / `frozen` off -- `--locked` would fail on the new
resolution and `--frozen` would install the lock and ignore it, silently -- and
refuse one asked for explicitly. `lowest-direct` reaches `--with` requirements
too, so `RunPlan.unbounded_requirements` names those with no floor anywhere the
environment installs, and the run warns.

With `--coverage`, the command becomes
`coverage run --rcfile=… --data-file=… -m pytest`, and
`coverage==V` is added to the environment. The host combines and reports with
the same `V`, run by uv (`coverage.coverage_command()`: `uv run --no-project
--python <interpreter> --with coverage==V coverage`), so there is no
host copy to install, find or keep in step: data files carry a schema version that another release may not read, and
both sides are always the one release. `V` is `DEFAULT_COVERAGE_VERSION`,
bumped deliberately, or `TESTUDOS_COVERAGE_VERSION`. A console script, so a
project with its own `coverage/` at the root, where combine and report run,
cannot shadow it (#254). combine's *output* is read, not just its exit code:
`coverage combine` exits 0 when only some inputs are unreadable, naming them
(in wording that changed in 7.14) and carrying on, and trusting the exit code
would let a version vanish from the combined report while the threshold was
checked against what was left. Every report runs with `--fail-under=0`
(`coverage.NO_FAIL_UNDER`): below the project's own `fail_under`, coverage
writes the report and exits 2, the code uv exits with when it cannot run
coverage at all, so any non-zero exit is a failure; `--coverage-fail-under` is
judged by testudos, from the JSON totals. With no threshold of testudos' own,
that is the project's (`coverage_cli.checked_threshold()`): the
`--cov-fail-under` in the same pytest options that decide `--no-cov`
(`plan.pytest_cov_fail_under()`),
which `--no-cov` switches off with the rest of pytest-cov, else its
`[report] fail_under` (read from the run's rcfile by
`coverage.run_config_fail_under()`), which switching coverage's off would
otherwise have dropped without a word. pytest-cov's comes first because it
is the one the project's own `pytest --cov` enforces over coverage's.

Which file sets it depends on the pytest that runs: pytest 9 reads
`pytest.toml`, `.pytest.toml` and `[tool.pytest]`, pytest 8 goes past them to a
`pytest.ini`, and `-c` names one file for either. `plan.PYTEST_READINGS` holds
a release for each way of reading. Where they all give one threshold, nothing
is asked. Where they differ, a run asks each version's environment for its
pytest (`plan.build_pytest_version_command()`) -- only the environment knows,
since versions can lock different releases and `--with` resolves one -- and
applies the coverage configuration fallback separately for each release, then
keeps the highest effective threshold. No answer counts as the
highest of every reading, so not knowing never passes what the project's own
pytest would fail. `testudos coverage report` is always in that position: the
run's environments are gone, and one rebuilt from the configuration would lack
its `--with`.

The command carries no `--branch` either: `[run] branch` is the project's, in
the rcfile, so the percentage is the one its own `coverage run` reports.

A version's data file is `.coverage.<version>`, and under the project's own
parallel mode the run writes that name plus a host, pid and random suffix. A
patch release is a version of its own, so `.coverage.3.12.14` is not a fragment
of 3.12: `coverage._data_file_owner()` gives each file one owner, reading
coverage's suffix from the end of the name, and clearing and consolidating go
by it. coverage's own reporting commands do not -- from 7.15 they combine every
`<data file>.*` into the report and delete it -- so where a data file has such
siblings the reports are made from a copy of it (`_without_siblings()`).

`coverage run` measures its own process and nothing it starts, so a suite whose
tests run in pytest-xdist workers would report 0% from a passing run. coverage
measures subprocesses with `[run] patch = ["subprocess"]`, which is only a
config-file setting, and `--rcfile` replaces the project's configuration rather
than adding to it. So `coverage.write_run_config_async()` reads the project's config
with coverage's own reader -- the same files, in the same order -- by running
`testudos/_rcfile.py` under `uv run --no-project --with coverage==V python -I`, and writes
it to `.testudos/coverage/coveragerc` with `patch` extended, once per run; the
command passes `--rcfile` to it, and coverage hands the merged configuration,
CLI options included, to every subprocess. The rcfile also says what to
measure (below), so the command carries no `--source`. A config that will not
read, or a reader that cannot run, still produces the file, with subprocess
measurement, testudos' own source or the layout, and the reason in a comment,
since the command names it; combine and report then report the project's error in
coverage's words. A report that covers none of its lines warns either
way (`_warn_if_nothing_was_measured()`). A config that could not be read is
also a warning when the run reports (`coverage.run_config_problem()` finds the
reason in the file): the run measured without the project's `plugins` or
`concurrency`, which a comment in a generated file did not tell anyone.

Every host-side coverage command runs through `process._run_process_async()`,
as a version's setup and tests do -- reading the config under `RCFILE_TIMEOUT`
and the run's deadline, combine and each report under
`COVERAGE_COMMAND_TIMEOUT`: in its own process group, with bounded capture,
and stopped the same way, tree and all, when it times out or is cancelled.
Reporting is part of the run, not something after it:
`coverage_cli.report_coverage()` takes the run's deadline and cuts reporting
off `REPORTING_GRACE` (two minutes) past it, as a failed coverage result for
each package not finished by then -- the deadline stops the tests, and the
margin before the job's own limit is for reporting what ran. A command cut
off there gets the same `TERMINATE_GRACE_PERIOD` to exit as any other, so
coverage is not killed mid-write.

Combining and rendering reports are coverage's own work, one host process at a
time per package, so `report_coverage()` runs every package's at once, under a
semaphore sized by the run's ceiling (`MultiPackageRunner.max_concurrency()`):
a monorepo's reports cost the slowest package's time, not the sum. They are
printed one at a time, in workspace order. `handle_coverage_reporting_async()`
prints through the package's `Output` -- a call per message, table and panel.
The package being printed is live: its heading (`multi_cli._report_coverage()`
supplies it) and its output appear as they come, so a slow combine shows
progress in a CI log and a single package prints exactly as it would alone.
Each package behind it holds its output until every package before it has
finished, then prints what it held and goes live: the output is what reporting
the packages one by one would have printed. An exception in one package's
reporting -- a read-only directory, a process that will not start -- is that
package's failed coverage result; the others report on and the later steps
still run. A json report, when one is asked for, is where the summary is read
from, rather than running `coverage json` a second time.

`multi_cli._report()` runs the reporting steps in turn (`_report_results`,
`_report_coverage`, `_write_junit_reports`, `_report_to_github`,
`_write_json`): the first interrupt, during the tests or in a step, ends only
that step, the rest still write what they can, and SIGTERM is held off from the
moment it is caught -- one `ExitStack` spans execution and reporting; a later
interrupt stops at once. An interrupt during coverage cancels every package
still reporting, and so stops each one's coverage command, process group and
all; the packages that had finished are printed and keep their results, as
under the deadline. Coverage is the slow part of reporting, so this is what
keeps a cancelled or time-boxed job's reports.

Every host-side coverage command -- the config reader, combine, report, in
a run or a `coverage` subcommand -- is `uv run --no-project --with
coverage==V`, run in the package's directory, so uv finds the same
`[tool.uv]`, `[[tool.uv.index]]`, `uv.toml` and `UV_*` variables (a uv
workspace root's included) that the environment builds do. Not `uv tool run`: uv's tool
commands ignore project configuration, so coverage would come from PyPI while
the environments installed from the project's index -- behind a firewall,
combine would fail after the whole suite had run. The interpreter is the one
setting it does not take from the project, where uv would pick the project's
`.python-version`, `.venv` or `UV_PYTHON` -- possibly a Python no coverage
release supports. Rendering a report parses the measured source, so a run's
reports go to the newest version that wrote data (`coverage.reporting_python()`:
CPython over PyPy, a free-threaded build only when no other build of its cycle
measured anything). It reads any syntax the project uses, where testudos' own
Python may not -- coverage on 3.11 cannot parse a `type` statement -- and it is
installed, since its tests ran there. Combine and the config reader parse no
source and run on testudos' own `sys.executable`, a Python the pinned coverage
supports (both need 3.11 or newer). `testudos coverage report`, run where the
versions' data was gathered (a fan-out's last job), reads the measured versions
from the `.coverage.<version>` files, which combine keeps, and renders on the
newest of them the same way, uv finding or downloading it. uv accepts an explicit path
under `UV_PYTHON_PREFERENCE=only-managed`, so that setting does not refuse it,
and an embedded interpreter with an empty `sys.executable` leaves the choice
to uv.

One case leaves `--no-project`: a project whose coverage config names
`plugins` (`coverage.run_config_plugins()`, read from the run's rcfile).
coverage imports them for combine and for every report, and they are installed
where the tests ran. `coverage_cli._plugin_command()` then runs the host's
commands in the environment of the newest version that wrote data
(`plan.host_coverage_command()`: the test command's `uv run`, up to
`--directory`, then `coverage`), which uv's cache holds; it reads the project's
uv configuration as `--no-project` does, and `coverage` is still the console
script. A `coverage` subcommand has no plan of a run and builds one from the
project's configuration, for the same environment.

Every command that installs coverage, the environments' and the host's, takes
`coverage.coverage_requirement()`: `--with coverage==V` and
`--exclude-newer-package coverage=false`. A project's `exclude-newer` -- the
cutoff the README recommends for a project without a lock -- predating `V`'s
upload would otherwise leave nothing to resolve, failing every version's setup
with `--coverage`, and recurring with each bump of `V`. Lifting the cutoff for
an exact pin admits no other release, and in an environment the pinned
coverage shadows any the project's own dependencies resolve to. Before uv
0.13.0, any `--exclude-newer-package` on `uv run` made uv judge every
`uv.lock` out of date under `--locked`, which is what sets `MIN_UV_VERSION`.

A suite that turns pytest-cov on in its own options -- `--cov` in the
`addopts` of the file pytest reads (`plan._pytest_addopts()`: the one `-c`
names, else pytest's own candidates in its order, in the first directory from
the package upward that has any, since a monorepo's pytest settings are often
the repository root's), in `PYTEST_ADDOPTS` or in its command's arguments
(`RunPlan.arguments`: those in `test-command`, then the test arguments) --
gets `--no-cov` appended (`plan.asks_for_pytest_cov()`). A dry run previews
the possible switch. When pytest releases disagree about it, the executor
checks the target release before running tests and shares that result with
coverage reporting. If the lookup fails, it leaves the arguments alone.
Otherwise pytest-cov can take over measurement from `coverage run`, leaving
its data file empty and a passing suite reporting 0%. Asking
for `--cov` means the plugin is installed, so `--no-cov` is an option pytest
knows; a suite that does not ask is left alone, since pytest rejects the flag
without the plugin.

What to measure matters more than it looks: coverage collects nothing at all
from a source that does not exist, the test run still exits 0, and every report
format then fails with "No data to report" — naming nothing that would point at
the source. And a project whose own coverage config chooses what to measure
(`source`, `source_pkgs`, `source_dirs`, or `[run] include`) gets a different
percentage from anything else, so a `fail_under` calibrated in its own CI does
not carry over. `coverage._measuring()` settles it when the rcfile is written,
from the project's config as `_rcfile.py` wrote it out -- coverage's own reading,
from the same files in the same order as `coverage run`, whatever coverage
version `TESTUDOS_COVERAGE_VERSION` pins:

1. testudos' own source (`--coverage-source`, then `[tool.testudos]
   coverage-source`) replaces the project's whole choice -- `source`,
   `source_pkgs`, `source_dirs` and `include` -- since coverage measures
   `source_pkgs` and `source_dirs` beside any `source` and ignores `include`
   once one is set;
2. else the project's choice stands, as coverage read it;
3. else the layout (`detect_coverage_source()`): the packages a build backend
   has been told about, else `src/` if it holds Python, else the importable
   packages and modules at the project root; with none of those, coverage's own
   default. A `src/` that does not hold the package the project is named for,
   when the root does, is measured beside it: nothing says whether that `src/`
   is a helper script or the code, and a file too many shows in the report where
   a missing one does not.

Every backend is read — hatchling (wheel target and the global
`[tool.hatch.build]`), setuptools, Poetry, flit and PDM — because reading only
some of them sent the rest to a `src/` their layout does not have. The project
root is never a detected source: `source = .` measures `tests/` and everything
else lying around. Detection returns only what exists, so the one value checked
against the filesystem is testudos' own source (`check_coverage_source()`): a
mistyped `--coverage-source` stops the run (exit 4) rather than reach a coverage
verdict on no data. The project's entries are coverage's to warn about, as in
its own runs: one stale entry does not stop a run that measures the rest. Only
coverage's reader knows whether the project chooses, and it runs when the
rcfile is written, so the dry run shows the `--rcfile` the command names rather
than a value that could differ from what is measured.

`--no-editable` has two more parts, both about testing the wheel and not
something else. uv keeps the wheel it built for a local project until its
`pyproject.toml` or `setup.py` changes, so every command that may build passes
`--refresh-package` for `RunPlan.local_packages` -- the project and its uv
workspace's members (`UvWorkspaces.describe()`) -- and the `--offline` commands
after a setup reuse that build. And `executor._child_environment()` sets
`PYTHONSAFEPATH` for a command that puts the source tree first on `sys.path`
(`plan.imports_the_source_tree()`): `python -m ...`, a console script under
coverage, which becomes `coverage run -m ...`, and a Python script whose own
directory holds the project's packages, as the layout says
(`plan._source_roots()`) -- `python check.py` in a flat layout, not
`python tools/check.py`, nor a root script in a src layout, which a `src/` without Python in it is not. Not for a plain
`pytest`, which does not, because the variable is inherited by everything the
suite starts and takes a spawned script's own directory off its path as well.

With `--no-editable` (`RunPlan.editable` off) the project is installed as a
built wheel into the temporary environment, and the code under test runs from
its site-packages, which is gone before any report is made. A directory or an
`include` pattern in the source tree measures none of that, so each is matched
against the layout's packages (`coverage._installed_copies()`): the packages a
chosen directory holds are added to `source_pkgs` by import name -- `.` adds
the package, not `conftest` -- and a pattern inside a package gains its
`*/site-packages/` twin; a package named outright is measured as it is. The
rcfile gets a `[paths]` alias per root holding the layout's packages, mapping
`*/site-packages/` back to it (`testudos_installed_N`, which
`installed_paths_rcfile()` looks for). Reporting always combines through that
rcfile -- one version included -- so the data names the repository's files.
Combining data from separate CI jobs needs each job's rcfile with its data for
the same reason.

### Execution modes

| Entry point | Concurrency | Output |
|---|---|---|
| `run_tests_sequential_async` | one version at a time | captured, or streamed to the terminal |
| `run_tests_parallel_async` | semaphore-bounded | captured |

There is one execution path, and it is async: every version, setup and
test, runs through `run_single_test_async()` and `process._run_process_async()`.
`run_tests_sequential()` and `run_single_test()` are the same calls under
`asyncio.run()`, for a caller outside an event loop -- `TestRunner.run()` for
one package run sequentially. Streaming is not a second implementation:
`capture=False` spawns the child with the terminal as its stdout and stderr,
so pytest keeps its colours, and the same waits, timeouts and cleanup apply
with no pipes to read. Two copies of this path -- one on `subprocess.Popen`,
one on asyncio -- took every fix twice, and drifted: a suite passed on one
and timed out on the other.

Every test process is spawned as its own process-group leader
(`start_new_session=True`), and a timeout signals the whole group rather than
the process testudos started. `uv run` forks the interpreter that runs the
tests, so killing only the direct child would leave the suite alive holding
the inherited pipes — `await proc.wait()` would block forever, and the timeout
would become the hang it is meant to prevent. Every wait on that path is
bounded for the same reason.

A run ends when `uv` exits, not when its pipes close. `uv run` waits for the
command it runs, so once it has exited the tests are over, and anything still
holding the output open is a process the suite started and never stopped -- a
server, a worker. `process._communicate_into()` waits in short slices,
watching `uv`'s exit through `returncode`, since `proc.wait()` waits for the
pipes too; `LEFTOVER_GRACE` after it, what is left
of the group gets SIGTERM, then SIGKILL, and the version keeps `uv`'s exit
code, with `TestResult.stray_processes` set and a warning naming it. The group
is checked after every run, so nothing a suite started outlives it on any
path. Waiting for the pipes instead reported a passing suite as a timeout,
after the full timeout. Stopping a version (`_terminate_process_group_async()`)
gives the whole group, not just `uv`, `TERMINATE_GRACE_PERIOD` after the first
signal -- on an interrupt the suite's workers and fixtures are still tearing
down, writing coverage data, after `uv` has gone -- reading `uv`'s exit from
`returncode` and the group's from `group_alive()`, never from `proc.wait()`:
a process outside the group can hold the pipes indefinitely. The run's
deadline caps that wait, as it caps the cleanup of leftovers.
`tools.group_of()` refuses
any pid that is not a real child's: cleanup signals a group after every run, and
`killpg(1)` is init's.

The same session that makes the tree signallable also hides it from signals
sent to testudos. Ctrl-C is forwarded explicitly on every path, and
`tools.interrupt_on_termination_signals()`, held by the CLI for the whole
command, turns `SIGTERM` and `SIGHUP` into a `SIGINT` so they take that same
path rather than a second one: `asyncio.run()`'s own handler cancels the
run, and the cancellation stops each running group. Without it, Python's
default action for `SIGTERM` ended testudos at once and orphaned every running
suite -- the signal a cancelled CI job, `docker stop` and `timeout(1)` send.
A signal that is already ignored (`SIGHUP` under `nohup`) is left ignored.
Once the run is stopping, a termination signal is ignored, whether the stop
began with one or with Ctrl-C: raised as SIGINT, it would be asyncio's
second, which ends the graceful stop at once. A Ctrl-C asyncio has taken
is read off its runner's private `_interrupt_count` (`tools._sigint_taken()`),
the one place that knows: asyncio installs its handler only over the default
one, so testudos cannot handle SIGINT itself without losing the cancellation.

The moment of spawning is guarded too. The child is forked before
`create_subprocess_exec()` hands it back, so a cancellation in between would
leave a running tree with no handle to stop it by: the creation is shielded
and, if cancelled, waited for, and what it made is killed
(`_terminate_pending_creation()`).

An interrupt does not lose the run. `run_workspace()` records every result as
its status callback delivers it, because the interrupt unwinds the executors
and their return values with them; on `KeyboardInterrupt` it builds the
workspace from those (`_interrupted_workspace()`), marks every planned version
that had not finished `interrupted` (also `skipped`, so counts treat it as not
run), and runs the reporting tail -- table, JSON with `"interrupted": true`,
step summary, JUnit -- without coverage, before exiting 2. A cancelled GitHub
job gets SIGTERM a few seconds after SIGINT, so
`tools.ignoring_termination_signals()` holds SIGTERM and SIGHUP off while that
is written; SIGINT stays live (#248).

Process groups are POSIX. Elsewhere only `uv` itself can be killed, so a
timeout can leave the interpreter it started running; testudos supports Linux
and macOS, and warns at the start of a run on anything else.

A timed-out version still reports what the suite printed before it was
stopped -- usually the only clue to where it hung. The executor reads the
two pipes into buffers it owns rather than calling
`proc.communicate()`, because cancelling `communicate()` discards everything
it had accumulated and leaves nothing in the reader to recover afterwards.

### Setup, then tests

With `RunPlan.setup` on (the default from options; off for a plan built
directly), each version first runs `build_setup_command()`: the same `uv run`
as the test command -- `_environment_command()` builds both up to
`--directory` -- with `python -c` printing `platform.python_version()` in place
of the suite. It downloads the interpreter and installs the environment into
uv's cache under `setup_timeout`, so `timeout` measures the tests, and it reports
the exact interpreter (`TestResult.python`), which the cycle alone does not
say. A setup that fails or times out ends the version as `setup_failed`, with
uv's output, and no test runs. One that failed because uv has no download for
the Python asked for is also `uv_outdated`, with the uv version and the
upgrade (`executor._no_download_reason()`). uv embeds its list of downloads and
prints a hint (`executor._NO_DOWNLOAD_HINT`) when it was allowed to download
but had nothing to download; it prints the same for 3.7 or 3.12.99, which no
newer uv has. So the hint only opens the question, and `uv python list
--output-format json` answers it: the request's implementation and build has
downloads, the request is a later cycle or pre-release than all of them, and
no installed interpreter is of it. The listing is read once per process, by
the first failure that needs it, through `_run_process_async()`; a listing
that fails or does not parse, or a hint uv rewords, leaves an ordinary setup
failure. Only a read that worked is kept (`executor._read_again()`): after one
that failed, timed out or raised, the next failure to ask reads it again, and
the versions that waited on it keep their setup failures as uv reported them. Only setup's output is read for the hint: with setup off, the same
failure is the test command's, and what a suite prints is its own. Both phases
go through `_run_process_async()`, so they stop the same way.

After a setup, the test command carries `--offline` (`_environment_command(...,
offline=plan.setup)`, so the dry run shows it) and its environment leaves out
the variables uv reads credentials from (`plan.without_uv_credentials()`:
`UV_INDEX_<NAME>_USERNAME` / `_PASSWORD`, `UV_PUBLISH_*`, `UV_GITHUB_TOKEN`,
uv's and pyx's API tokens). uv builds the
environment from the cache setup filled and needs neither the network nor a
credential, and the suite -- a pull request's code, and every plugin it loads
-- cannot read an index token from `os.environ`. The URLs in
`UV_DEFAULT_INDEX`, `UV_INDEX`, `UV_INDEX_URL` and `UV_EXTRA_INDEX_URL` stay,
since uv looks up what setup cached by index, but lose their userinfo: uv keys
that cache on the URL without it; so do the interpreter mirrors'
(`UV_*_INSTALL_MIRROR`) and `UV_PUBLISH_URL`'s, which the offline phase never
uses. `UV_FIND_LINKS` keeps its, since uv caches a
find-links page under the URL as written. The setup phase inherits the
environment unchanged, and so does a test phase with no setup before it.
coverage's own commands follow the same rule when they run in a version's
environment to load the project's plugins (`plan.host_coverage_command()`,
a `coverage.CoverageCommand` carrying its environment): `--offline`, without
the credentials; online, with them.

Setup ends by checking that the offline phase will work: the probe again,
`--offline` and without the credentials (`RunPlan.offline_check_command_for()`).
With no cache to keep (`UV_NO_CACHE`, `no-cache`) or a requirement uv cannot
resolve offline it fails, and that version's tests run online, with the
credentials (`online_command_for()`, `TestResult.ran_online`, a warning).
Without the check, a cache miss failed every version, as a test failure. It
costs one more environment build from a warm cache, under a second.

What this protects against is accidental exposure: a test, a plugin or a crash
report that dumps `os.environ`. It is not a boundary against a hostile pull
request. Setup installs the project, which runs its build backend -- a
`setup.py`, a hatch build hook, whatever `[build-system]` names -- with the
environment, credentials included. A job that tests untrusted code should hold
no credential that matters: a read-only, short-lived token, or none.

That is also why the online fallback stays. The project decides whether the
offline check passes (`no-cache` in its own `[tool.uv]` fails it), so failing
the version instead would look like closing a hole, but a hostile pull request
has the build backend anyway. What failing closed would really do is fail every
version for an organisation with a private index in a container with no cache,
the breakage the check exists to prevent.

The default `timeout` is 30 minutes (`DEFAULT_TIMEOUT`), so a hung suite fails
well before the CI job's own limit. TOML has no null, so `timeout = 0` in
configuration disables it.

Whether output is captured is the sequential path's argument, not a field of
the plan. The parallel path always pipes -- concurrent runs would interleave
-- and so does a workspace, whose packages share one event loop and one
terminal. As a `RunPlan` field it read as a property of the run while most
paths ignored it, in an object `--dry-run` renders and that is exported
publicly. `RunOptions.capture_output` still carries what the user asked for;
`TestRunner.run_async()`, and `run()` through it, hands it to the path that can
act on it, and `MultiPackageRunner` sets it before handing the options to each
package. Every API that takes it defaults to capturing: streaming is the CLI's
choice for one package's sequential run, which it makes explicitly.

Fail-fast applies to the sequential modes. Versions it skips are recorded with
`TestStatus.SKIPPED` and a `skipped` flag rather than being omitted, so the
results table, the summary and the JSON payload all account for every version
that was requested. It does not apply in parallel mode, where every version is
already running before the first failure is known.

---

## Multi-package runs

`MultiPackageRunner` composes one `TestRunner` per package; single-package
behaviour is unchanged. Every package runs at once, each package's versions
run at once or in turn, and one limiter bounds the whole:

```
                    MultiPackageRunner        every package at once
                           │
           ┌───────────────┼───────────────┐
           ▼               ▼               ▼
      TestRunner      TestRunner      TestRunner
           │               │               │        --parallel
       ┌───┼───┐       ┌───┼───┐       ┌───┼───┐
       ▼   ▼   ▼       ▼   ▼   ▼       ▼   ▼   ▼
     3.11 3.12 3.13  3.11 3.12 3.13  3.11 3.12 3.13
       └───┴───┴───────┴───┴───┴───────┴───┴───┘
                  one limiter          --max-concurrency
```

| Flag | Scope |
|---|---|
| `--parallel` (`-P`) | Python versions within a package |
| `--max-concurrency` (`-C`) | `uv` processes anywhere in the run |

Packages and versions multiply, so twenty packages across four versions would
ask for eighty simultaneous environment builds. `MultiPackageRunner.run_all_async()`
creates one `asyncio.Semaphore` and hands it to every package's `TestRunner`,
which passes it to whichever executor path it uses; both async paths take it,
since sequential-within-a-package is still one process per package. Neither
the packages nor a package's versions have a level of their own:
`--parallel-packages`, `--package-jobs` and `--jobs` only lowered a share under
this same ceiling, and `-C` already says "fewer at once".

The default is one process per *usable* CPU, which is not what
`os.cpu_count()` reports: that is the host's logical CPU count, blind to both
affinity masks and cgroup quotas, so a container pinned to 2 CPUs of a 64-core
node would default to 64 — the ceiling that exists to prevent oversubscription,
sized from the wrong machine. `_usable_cpus()` takes the smallest of what
`os.process_cpu_count()` (or `sched_getaffinity`) reports and what a cgroup v2
or v1 CPU quota allows, since a CPU limit does not narrow the affinity mask and
an affinity mask is invisible to the quota.

A ceiling protects one machine, so it belongs to the run: a package's own
`max-concurrency` applies when that package is tested on its own, and in a
workspace only `--max-concurrency` moves the limit
(`MultiPackageRunner.max_concurrency()`). The workspace dry-run reports that
one ceiling once, at the top of the payload, rather than each package's own
value, which is not the number that will be enforced.

Each package keeps its own configuration, its own results and its own
`.testudos/coverage/`, and a `coverage-source` that does not exist stops the
run exactly as it would on its own (`check_coverage_source()` is shared, so the
two paths cannot drift apart again). That includes the coverage settings: report formats,
and `coverage-fail-under` are read from the package being
reported on (`MultiPackageRunner.get_package_config()`), with CLI options
overriding, exactly as in single-package mode. Output is captured per package
and only shown after the run, so nothing interleaves; coverage reporting, which
runs for every package at once, is printed a package at a time, each held
until the packages before it have finished. `workspace.py` holds the
value types
(`PackageSpec`, `PackageResult`, `WorkspaceResult`, `WorkspaceConfig`) and the
`--discover` search.

The workspace table and summary account for every version too, the same way
the single-package ones do: a Skipped column and a `, N skipped` note, both
read from `WorkspaceResult.get_summary()`. Elapsed time is the run's wall
clock, not the sum of every version's duration -- that sum is not elapsed
time once anything runs concurrently, and it overstates by more the higher
the ceiling is.

A package's failure stays that package's. One whose configuration will not
load, or whose `requires-python` leaves no testable version, is recorded as a
`PackageResult` carrying an `error` and no versions — the same way a
fail-fast skip is recorded rather than dropped — so every other package still
runs and still reports. The parallel gather passes `return_exceptions=True`
as a backstop, and the workspace summary counts the packages that could not
be planned and names them. Such a run exits non-zero, dry runs included.

Every run takes this path, a single package included: `cli.run()` collects
the packages and calls `multi_cli.run_workspace()`, with
`WorkspaceRequest.single` set when one package was named and `--discover` was
not passed. Every step -- configuration, version resolution, coverage settings
and their checks, the dry run, coverage reporting, the JSON document, the exit
code -- exists once, so a fix cannot land in one mode only (#216). `single`
changes only how a run is shown and driven:

- a package that cannot be planned stops the run, since there is no rest of the
  workspace to keep running, and `--debug` shows the exception recorded behind
  the error (`MultiPackageRunner.get_package_cause()`);
- the package runs through its own `TestRunner.run()`, so sequential output is
  streamed to the terminal and its own `max-concurrency` applies;
- the header, the results table, the failed-output section and the JSON payload
  are the single-package ones.

`run_workspace()` is the outline, and each phase is a function of its own:
`_plan_run()` loads, resolves, checks and plans, and is where anything that
stops a run before it starts stops it, returning a `_Run`; then `_dry_run()`,
or `_announce()`, `_execute()` (which returns a `_Report` of what ran, an
interrupt included) and `_report()`. `WorkspaceRequest.label()` and
`prefix()` are how a message names its package -- in a workspace only -- and
`json_mode` / `stdout_json` whether stdout is the document's, so each choice
is made in one place.

`RunOptions` is built once in `run()` straight from the parsed arguments;
`_workspace_request()` adds only what is workspace-scoped.

`--changed-since REF` narrows the packages before the run
(`changes.change_impact()`): git's changes since the merge base with REF,
uncommitted and untracked files included, a rename as both of its paths
(`--no-renames`: the package a file left has lost it), mapped to the deepest
package containing each and to every package nested inside that one, then widened to
every package that depends on an affected one -- read from `[project]`
dependencies, optional dependencies, dependency groups, `[tool.uv.sources]`,
Poetry's tables and the requirement files `[tool.setuptools.dynamic]` names
(`changes._dependencies()`), and testudos' own `test-dependencies` and
`--with`, by name or by local path -- until nothing
changes. The graph is every package git lists in the repository, not only the
ones being tested: a dependent reached through a package the run leaves out is
still reached, and the result is then narrowed to the run's packages. Which
package a changed file belongs to is still decided among the tested ones, so a
change inside one left out is a change outside every package. Dependencies declared `dynamic` with nothing readable behind them are
unknown, and a package with unknown dependencies is treated as depending on
every other: a guess that tests too much is the safe one. A change outside every package
affects all of them. The nesting rule is what keeps a distributable root
honest: every file is inside the root, so without it a change to the root's
`uv.lock` or to CI reached the root alone (#246).
A ref HEAD has no merge base with -- the null commit GitHub reports as
`github.event.before` for a push that creates a branch, a commit a force-push
left behind, a ref a shallow clone lacks -- tests every package with a warning
(`ChangeImpact.fallback`) rather than stopping the run: testing everything is
the answer that cannot miss a change. Only no git, or no repository, is an
error.
`[tool.testudos.changed-since]` in the repository root's `pyproject.toml`
adds `ignore` and `global` globs, gitignore-flavoured (`glob_regex()`), and
`change_impact()` records why each package was picked, for `--verbose` and
the JSON's `affected_by`, with unprintable characters in a file name escaped:
git lists are read with `-z`, so the names are the real ones, newlines included. The packages left out travel in
`WorkspaceRequest.not_affected` to the header and the JSON.

`--discover` asks the workspace first: `[tool.uv.workspace]` members and
excludes, else `[tool.testudos.workspace]`'s, both globbed from the root as uv
globs them (`exclude = ["seeds"]` is not `packages/seeds`). The projects git
lists that the definition names neither way are `WorkspaceConfig.outside`,
which the CLI warns about: they are tested by no run of the workspace. Without a definition it lists
`pyproject.toml` files through `git ls-files --cached --others
--exclude-standard`, so ignored trees are skipped, and outside a repository it
walks with `os.walk`, pruning the noise directories out of `dirnames` in place
so an excluded tree is never descended into. `--exclude` globs apply in every
mode.

A package inherits the `[tool.testudos]` of the nearest directory above it whose
`pyproject.toml` declares a workspace (`config.find_workspace_root()`); its own
keys replace the root's, and `workspace` and `changed-since` are not inherited.
The declaration is required so an unrelated parent cannot reach in (#257).

Planning reads the same few files for every package: each one looks up the
root's settings, and each uv workspace member's plan joins every member's
`requires-python`. `config.load_toml()` parses a file once per version of it
(`config.file_signature()`: its inode, modification time and size) and keeps
only a successful parse, since a chmod changes none of those; `read_toml()`
reads a missing or broken file as empty. The parsed table is shared, so a
caller copies what it keeps. A `plan.UvWorkspaces` works out each uv
workspace's members and joined `requires-python` once, and a
`MultiPackageRunner` shares one between its packages' plans for as long as it
holds their configuration -- one run, from the CLI -- so planning N members
globs once and parses N files rather than N². A plan given none reads the
workspace as it is then.

The root is included when its own `pyproject.toml` declares a
package -- a `[project]` or `[tool.poetry]` table -- and skipped when it
holds only tool configuration with the real packages underneath: a
single-package repository has nothing else to find, and a distributable root in
a monorepo must not go untested.

Display names are made unique at construction. Two packages declaring the
same `[project].name` -- which `--discover` can find on the user's behalf --
must not abort the workspace, and cannot simply share a name either:
`_contexts`, `WorkspaceResult.package_results` and `multi_cli._Run.package_coverage`
are all keyed by display name, so one of the two would drop out of the run and
of every count.
`WorkspaceConfig.__post_init__` renames a collision to `shared (libs/a)`
instead, relative to what the colliding packages have in common, and
`validate()` keeps the duplicate check as a backstop.

---

## Safety

Commands are always executed as an argv list with `shell=False`. That is the
control that prevents injection, and it is complete on its own: with no shell
in the picture, `$`, backticks and `&&` are ordinary bytes in an argv element.

So the remaining validation in `plan.py` is not a second security
boundary — it is there to catch values that would otherwise produce a
confusing `uv` failure. A rejection is a `CommandValidationError`, raised at
plan time. What is checked, and why:

| Input | Checked | Why |
|---|---|---|
| Python version | yes | becomes `--python=`; a malformed value fails deep inside uv |
| `test-command` | program only | a program starting with `-` is read by `uv run` as one of its own options, which answers with a usage error |
| `test-args` | **no** | they sit after the command name, where uv stops parsing its own flags, and pass through verbatim |
| `test-dependencies` | yes | become `--with` values, so they must look like requirements |

Credentials in a URL never reach a rendering. `redact_credentials()` writes
every `scheme://userinfo@` as `scheme://****@` in what is displayed or
serialised -- `RunPlan.commands` and `setup_commands`, the dry-run table and
JSON, validation errors -- while `command_args`, the argv that runs, keeps
them (#252). GitHub masks a secret in the log, not in an uploaded JSON
artifact, and not a value that reached the job some other way.

Test arguments are not filtered for shell metacharacters. Nothing can reach a
shell, and such a filter rejects every argument containing a `$` —
`--ignore-glob='*$py.class'`, a `-W` filter whose message regex is anchored,
any path with a `$` in it — with no workaround but rewriting the value. A
check that stops nothing real is worse than no check, because it reads as
protection; narrowed to `` ` `` and `$(` it would keep that appearance while
still letting `--rootdir=$PWD` through un-expanded, which is the mistake such a
check would supposedly catch.

`test-command` is `shlex.split`, so `"python -m unittest discover"` is a
single setting rather than a command plus hand-split `test-args`. Only the
first word is a package name for `--with`; an interpreter is never installed,
and a suite run as `python -m pytest` names pytest in `test-dependencies`.
Nor is a program named by path (`./run-tests`): by `execvp`'s own rule a name
containing a slash is a file, and handed to `--with` uv would try to parse the
script as a wheel. Under `--coverage` the command is rewritten for
`coverage run`, which is itself the interpreter: `python -m unittest` becomes
`-m unittest`, `python script.py` becomes `script.py`, a script named by path
is run as that script, and a console script becomes `-m <script>`.

---

## Error handling

Two conventions, one per kind of failure:

- **Raise** for a problem that stops the run before it starts:
  `VersionResolutionError`, `ConfigValidationError`, `CommandValidationError`.
  The CLI catches these and prints an error rather than a traceback.
- **Return a result object** for a problem that is part of the run's outcome:
  `TestResult` carries its `ending`, `return_code` and `error`;
  `CoverageResult` carries `success` and `error`.

There is no third, ornamental layer: an exception type that nothing raises is
worse than no exception type.

The exit code says which kind of thing stopped a run, so CI can route it
(`cli_common`): 0 passed, 1 tests or coverage failed, 2 interrupted, 3 testudos
could not run, 4 the command line or a configuration is wrong. Everything used
to exit 1. `fail()` takes the code; an exception recorded rather than handled
-- a package's error, kept as `PackageResult.cause` -- is classified by
`exit_code_for()`: configuration, command and resolution errors are usage
errors, except `VersionDataUnavailableError` (strict mode with no data), which
nothing in a project fixes. A setup failure is a failure (1), like a test
failure: it is almost always the project's lockfile, requirements or build,
which no retry fixes (#247). So is a version the run's deadline kept from
starting, though it is `skipped`: the run did not test every version in the
time it had, as with one the deadline stopped (already a failure), and a retry
overruns the same way. `TestResult.deadline_reached` marks both, and
`TestResult.failed` is true of such a skip unless the version is allowed to
fail (`allowed_failure`, set by `_allowing()` as for a version that ran). The
exit code, the counts (`PackageResult.failed_count`, the JSON summary), the
progress displays, the annotations and the JUnit report all read that one
property; `no_verdict` -- fail-fast's skips, which always come with the
failure that caused them, and an interrupt's -- is what is counted as skipped.
The progress status itself is coarser: `FAILED` is every finished version
with a verdict that did not pass, so a display reads the result that comes
with it to tell an allowed failure from one that fails the run.
The executors decide that a version will not start before they announce it, so
nothing shows a version as running that never ran.
The one setup failure that is not a 1 is `TestResult.uv_outdated`, a Python
released after the uv in use: the uv needs changing, not the project.
endoflife.date lists a new cycle each October and a pinned uv cannot download
it, so exit 1 would call every project with an auto-detected matrix broken on
the same day. A run whose only failures are those exits 3; a real failure or a
deadline skip beside them keeps 1, and a package with a usage error beside
them 4, since a newer uv leaves the configuration broken. Nor does one stop
fail-fast or owe coverage data (`executed_versions()`): uv refused it before
it looked at the project.
A result stores how it ended: `TestResult.ending` (an `executor.Ending`) and,
for a failure stopped by something other than its suite's exit code,
`TestResult.cause` (an `executor.Cause`: timed out, stopped at the deadline,
uv too old, did not start, error). Whatever builds a result sets them;
`success`, `skipped`, `setup_failed`, `interrupted`, `deadline_reached`,
`timed_out` and `uv_outdated` are read off them, and a cause on anything but
a failure is refused, so no combination of flags is left for a reader to
decode. How a finished version reads -- "setup failed, allowed (uv too old
for this Python)", "failed (timed out)" -- is `TestResult.headline` (an
`executor.Headline`): the results table, the step summary, the
line-per-event and sequential progress and the live tables case and colour
it, and none classifies a result itself or matches on an error message. Only
a failure with no cause is given its exit code; the -1 recorded for a
version that never had one is not shown.
`cli.entrypoint()` is the console script: click exits 2 for a usage error, the
code an interrupted run has, so it runs the app outside click's standalone
mode and maps that to 4. click's exception classes are read off
`typer.BadParameter`'s MRO rather than imported: typer 0.26 and later vendor
click and do not install it. Any other exception is a crash, reported by
`cli_common.report_crash()` as exit 3 with the JSON error document the command
would have written (`expect_json()` records where); uncaught, Python would exit
1, which reads as failing tests. An exception raised while importing testudos
cannot be caught this way; `install-check.yml` exists to keep one from
shipping.

---

## Decision log

A row is for a decision that constrains later work: something a future change
must not undo without knowing why. What a fix did belongs in the CHANGELOG.

| Date | Decision | Rationale |
|---|---|---|
| 2025-10 | File-based cache with a 24h TTL | Version data changes rarely; a file keeps startup instant and works offline. `XDG_CACHE_HOME` respected. |
| 2025-10 | Fallback chain ending in a bundled list | A missing network should slow you down, not stop you. Every fallback warns. |
| 2025-10 | `uv run --isolated` over persistent venvs | No state leaks between versions, and uv's cache makes creation nearly free. |
| 2025-10 | asyncio for parallelism, not threads | Subprocess supervision is I/O-bound; asyncio gives cleaner cancellation and progress reporting. |
| 2025-10 | endoflife.date over a hardcoded list | The support window moves without us. The bundled list is only a fallback. |
| 2025-10 | `test-command` is configurable | Not everyone uses pytest. |
| 2025-10 | Fail-fast on by default (sequential) | The first failure is usually the informative one. `--no-fail-fast` opts out. |
| 2025-10 | Rich live display for parallel runs | Interleaved raw output from several versions at once is unreadable. |
| 2026-08 | Python 3.10+, not 3.11+ | 3.10 is still supported upstream; `tomli` covers the `tomllib` gap. Superseded by "Python 3.11+". |
| 2026-08 | One `RunPlan`, passed whole | Unpacking options at each layer meant one new flag touched eight places, and the copies drifted. |
| 2026-08 | One command builder | A dry-run built by different code from the real run cannot do its job. |
| 2026-08 | Pre-release cycles excluded by default | endoflife.date lists a cycle before it ships; an unreleased Python should not silently join a matrix. |
| 2026-08 | Test runners are not runtime dependencies | They belong in the isolated environments testudos creates. `test-dependencies` is how a suite names what it needs. |
| 2026-08 | Skipped versions are reported | "0/1 passed" after a fail-fast on three versions is a lie. |
| 2026-08 | Coverage totals come from the JSON report | The terminal report rounds, which made `--coverage-fail-under` depend on which formats were requested. |
| 2026-08 | One merge point, and intent kept distinct from value | Merging CLI options over config in two layers made `--no-timeout` unrepresentable: the second layer could not tell "off" from "unset". |
| 2026-08 | The CLI is three modules, not one | `cli.py` owns the typer signatures — which cannot be collapsed, since typer derives the CLI from them — while the workspace and coverage paths live next to what they orchestrate. |
| 2026-08 | Test arguments are not validated | `shell=False` is the whole control; a metacharacter filter on top stopped nothing and rejected every argument containing a `$`. Validation that cannot fail usefully still reads as protection. |
| 2026-08 | One shared limiter, defaulting to one process per CPU | Two independent semaphores each defaulting to "all of them" have an unbounded product. "At most N uv processes" is the guarantee a user can actually reason about; derived per-level defaults would still multiply. |
| 2026-08 | One console binding, read through the module | `ui.console` is rebound by `--color` / `--no-color`. Importing it by name captures whichever console existed at import time, which is how the flag came to reach only half the output. |
| 2026-08 | Test processes get their own process group | `uv run` forks the interpreter, so killing the direct child orphaned the suite and left it holding the pipes. Signalling the group is what makes a timeout able to stop a run at all. |
| 2026-08 | The async executor owns its read buffers | `communicate()` accumulates into a list local to the call, so the cancellation a timeout performs threw away everything the suite had printed — on the path `--parallel` and every workspace run take. |
| 2026-08 | Coverage is reported even when a version fails | Gating on a clean run meant `--coverage-fail-under` never fired on a build that had any other failure, so a coverage regression could hide behind one. The report names the versions it covers instead. |
| 2026-10 | Python 3.11+ | 3.10 reached end of life on 2026-10-01, the reason for supporting it was that it had not, and testudos tests only supported cycles. Dropping it removed `tomli` and its import shims. Testing a project on 3.10 still works: uv supplies the interpreter. |
| 2026-10 | Messages are plain text, never markup | `print_error`/`print_warning` are almost always handed an exception, a path or a tool's output. Rendered as markup, `[tool.testudos]` vanished as a style tag, and the markup that testudos itself wrote leaked into the JSON error document. |
| 2026-10 | Config warnings are printed by the CLI | `warnings.warn` named a testudos source line instead of the pyproject.toml, printed once per typo however many packages shared it, and was silenced by `PYTHONWARNINGS=ignore`. `config` cannot print -- it sits below the presentation layer -- so it records them and the CLI reports them. Superseded by "An unknown `[tool.testudos]` key is an error". |
| 2026-11 | The release build is pinned by hash | `pip install build` on "3.x" was the one unpinned link in the release path; `uv build` with `--build-constraint` and `--require-hashes` fixes the interpreter, hatchling and its dependencies. |
| 2026-11 | A reusable workflow ships with testudos | The settings that matter in CI -- strict versions, managed interpreters, the lockfile, JUnit -- are easy to miss one by one; one `uses:` line gets them all. Superseded by "No reusable workflow or composite action". |
| 2026-11 | GitHub Actions output is plain text | Groups, annotations and the step summary are lines on stdout and a file; no API, token or dependency is needed, and `--ci-format` turns it off. |
| 2026-11 | Every planned version has a JUnit report | pytest writes its own; a version it never reached gets one from testudos, so a report cannot silently lack a version. Every planned version's earlier report is removed before the first version starts, since a report that exists afterwards is read as this run's: removed as each version started, a version that never did kept an old run's (#462). |
| 2026-11 | `--changed-since` follows dependents and is conservative | A shared library's change must test its consumers; a change outside every package might reach any of them, so it tests all. |
| 2026-11 | The standard library makes the one HTTP request | httpx brought five transitive packages for one GET, two of which needed CVE floors in a week, and it ignored the OS trust store that corporate TLS proxies rely on. |
| 2026-11 | A setup phase before each version's tests | A timeout that counted interpreter downloads and environment builds had to be sized for a cold runner, and an install failure looked like a test failure. |
| 2026-11 | A default timeout of 30 minutes | No default meant a hung suite ran until the CI job limit. |
| 2026-11 | Exit codes say why a run ended | One code for every failure left CI unable to tell an outage from a failing suite or a broken configuration. pytest's numbering is the one Python developers know. |
| 2026-11 | One run path, a single package included | Two copies of every step drifted for as long as both existed. A single package is a workspace of one that is rendered as a single package. |
| 2026-11 | An environment variable can stand in for endoflife.date | Organisations decide their own matrix and need the same commit to test the same versions every day; one variable in a shared CI template sets it for every project without editing each `pyproject.toml`. |
| 2026-11 | `strict-versions` refuses the bundled list | On ephemeral runners every network failure lands on the fallback, and a warning in a long log does not stop a green job testing a guess. |
| 2026-11 | Test dependencies come from the lockfile where they can | `--with` resolves outside `uv.lock`, to the newest release; `--group` / `--extra` install the project's own declared, locked test dependencies. Unpinned `--with` requirements are named in the dry-run, and `--locked` makes a stale lock fail instead of being re-resolved in silence. |
| 2026-11 | Subprocesses are measured through a generated rcfile | `patch = ["subprocess"]` has no command-line form, and `--rcfile` replaces the project's config; reading that config with coverage's own reader and writing it back with the patch keeps every project setting while measuring pytest-xdist workers. |
| 2026-11 | Live progress only on a real TTY | Colour and animation are separate. A colour-forced pipe got every redraw written into it, and a plain pipe got nothing until the run ended; a line per event serves logs. |
| 2026-11 | `--output` keeps the human-readable run | The JSON document and the log a person reads in CI are both wanted; stdout is reserved for the document only when it is the document's destination. |
| 2026-11 | SIGTERM and SIGHUP stop a run like Ctrl-C | Test processes lead their own sessions, so a signal to testudos never reaches them; Python's default SIGTERM action orphaned every running suite. Translating to SIGINT reuses the cleanup Ctrl-C already has on every path. |
| 2026-11 | The library writes nothing to the terminal | Version resolution printed its own fallback warning, so the public API could not be used quietly and the core imported the presentation layer. It returns the warning, and the CLI prints it once per run. |
| 2026-11 | Linux and macOS only | Process-group termination is POSIX. On Windows a timeout stops `uv` but not the interpreter it forks, so the platform is declared unsupported and a run there warns, rather than shipping a partial tree-kill. |
| 2026-11 | click is reached through typer, never imported | typer 0.26 vendored click and dropped the dependency, so `import click` crashed every fresh install of 0.42.0–0.44.1 (#243). |
| 2026-11 | No reusable workflow or composite action | testudos is a command; how an organisation lays out its jobs -- fan-out, required checks, caching, credentials -- is its own decision, and a workflow and action that tried to cover every layout were most of this repository's CI surface and upkeep. The README shows a plain job, and the `run --matrix` fan-out. `run --matrix`, `plan`, the GitHub output and `coverage combine`/`report` stay: they are what a workflow of one's own builds on. Supersedes the rows below on the reusable workflow, the composite action, their pins and their self-tests. Keeping `plan` is superseded by "No `plan` command, and no package-level concurrency". |
| 2026-11 | Fewer, fuller CI jobs | Each job is billed rounded up to a minute. The suite is a step in Checks (2 billed minutes, not 1 + 2); the default-mode reusable-workflow call goes, since the composite action runs the same single test job and the fan-out call covers plan, coverage and result; branch protection requires the jobs, not a Status Check job; the install check builds the release distributions, so publishing has no build job and uploads what was tested; Dependabot's Actions updates are monthly. About 12 billed minutes of CI a pull request, from 17, and 5 a merge, from 8. The composite-action and fan-out jobs it kept are superseded by "No reusable workflow or composite action". |
| 2026-11 | CI repeats nothing a merge already ran, and pays setup once per job | A pull request and its merge cost about 43 billed minutes for about 12 of work: each job is rounded up to a minute, and main re-ran all of CI on the code its pull request had just tested, though nothing waits on main's run. A push to main now runs Checks and Test only; the OSV scan is a step in Checks (every pull request bumps `pyproject.toml`, so its path filter never skipped one); the install check is one job running both resolutions, with a path filter and cancellation of superseded runs. About 25 minutes a pull request. |
| 2026-11 | testudos' dependencies are pinned by the release's upload time | A committed `constraints.txt`, its sha256 in the workflow and action, a release asset and a regeneration step on every `uv.lock` change kept the install on uv.lock's pins -- but the asset 404s while the repository is private, and the upkeep fell on every change. `--exclude-newer` a minute after the release's last upload to PyPI (read from PyPI's JSON API) gives what `install-check.yml`'s `highest` leg tested at the time, needs nothing per release, and a later typer still cannot break it (#243). Callers then get the newest dependencies of release day rather than uv.lock's, so Dependabot updates `uv.lock` weekly to keep the full suite on that set. Supersedes the two constraints rows below. The workflow and action that applied it are superseded by "No reusable workflow or composite action"; the README recommends the same pin. |
| 2026-11 | The wheel is installed fresh before every release | Everything else in CI installs from `uv.lock` and could not see that. `install-check.yml` resolves the declared ranges at their highest and lowest, runs the result end to end, gates `python-publish.yml` and runs weekly, since upstream drift needs no commit here (#244). |
| 2026-11 | A crash exits 3 | Python's own exit code for an uncaught exception is 1, which CI reads as failing tests (#249). |
| 2026-11 | CI calls the reusable workflow on itself | `testudos-from: "."` installs the commit under test, and `.github/smoke-project` gives it a suite to run with coverage, so a broken workflow fails here before it fails a caller -- the `--coverage` example had never worked (#245). Superseded by "No reusable workflow or composite action". |
| 2026-11 | Releases publish their dependency pins | `uvx testudos==X` pins testudos and nothing under it; #243 was a new typer release breaking every pipeline at once. `constraints.txt` (uv.lock, hashed) is attached to each release and the reusable workflow installs through it (#260). Superseded by "testudos' dependencies are pinned by the release's upload time". |
| 2026-11 | The reusable workflow takes environment as inputs | A caller's `env:` does not reach a reusable workflow, so the central matrix and private-index credentials could not get in (#259). Superseded by "No reusable workflow or composite action". |
| 2026-11 | A package's own changes reach the packages nested in it | A root that is also a package contains every file, so its lockfile and CI changes stopped widening to the members it holds (#246). Conservative by design; `ignore` and `global` rules narrow or widen it (#258). |
| 2026-11 | A setup failure exits 1 | It was 3, "could not run, retry", but a stale lock, unresolvable requirements and a broken build are the project's and no retry fixes them; it also made the code depend on `--no-setup` (#247). |
| 2026-11 | An interrupt reports what finished | A cancelled or timed-out CI job left no JSON, summary or JUnit, so everything before the cancellation was lost (#248). |
| 2026-11 | A workspace's JUnit is qualified by package | An absolute `--junit-xml` was keyed on the directory name, so `libs/core` and `services/core` overwrote -- and deleted -- each other's reports, and every package's suite was `python-3.12`. `RunPlan.package` (the unique display name, set only when there are several packages) names both (#253). |
| 2026-11 | Annotations are per test, from the JUnit reports | "Python 3.12 failed: exit code 1" sent every reader to the log. `github.failed_tests()` reads the reports pytest already writes, merges a test's failures across versions, finds the test's own frame in the traceback for `file=`/`line=`, and spends GitHub's ten-per-step limit on the tests failing most widely (#263). |
| 2026-11 | `testudos plan` emits the CI matrix | A monorepo ran every package and version in one job on one runner, a single red check that re-ran everything. `plan` selects packages with the same code as `run` (`cli._select_packages()`), so the jobs together test what one run would; the reusable workflow's `fan-out` consumes it (#261). Superseded by "The matrix comes from `run --matrix`" and "No `plan` command, and no package-level concurrency". |
| 2026-11 | Test output is read verbatim on GitHub | A suite's output comes from a pull request's code and its dependencies, and any line starting with `::` was obeyed by the runner. Streamed and replayed output sits inside `::stop-commands::<random token>`; an interrupted run ends an open block before it reports (#264). |
| 2026-11 | Test arguments can come from the command line | CI varies them by context -- `-m "not slow"` on pull requests -- and editing `pyproject.toml` for that was the only way. `testudos run -- ARGS` is rewritten to `--test-arg=` options by the console script before click parses it, since the optional PATH would take the first word after `--`; they are appended to `test-args` and pass through `build_test_command()` unfiltered like the rest (#265). |
| 2026-11 | pytest-xdist gets a share of the CPUs | The limiter bounds `uv` processes, but each suite's `-n auto` claimed every CPU, so N parallel versions ran N x N workers. Each child gets `PYTEST_XDIST_AUTO_NUM_WORKERS` = usable CPUs / concurrent suites: `plan_slots()` for one package, `MultiPackageRunner.concurrent_demand()` (carried on the `Limiter`) for a workspace (#256). |
| 2026-11 | Free-threaded and PyPy builds are versions | uv takes `3.14t` and `pypy3.10` for `--python`, and organisations need the free-threaded build tested beside the regular one. `PythonVersion` carries `freethreaded` and `implementation` (in its equality, hash and sort key); `with_patch()` stays the language version for `requires-python`; `include-variants` adds `X.Yt` to auto-detection (#251). |
| 2026-11 | Some versions may fail | `--include-prerelease` let a 3.15 beta break the build, which nobody wants and is why nobody turned it on. `RunPlan.allow_failure` (from `allow-failure`, `--allow-failure`, and the cycles auto-detection found unreleased) marks a failure `allowed_failure`; `TestResult.failed` is what every verdict reads -- exit code, fail-fast, package success, counts (#266). |
| 2026-11 | Host-side coverage runs through uv | A coverage installed next to testudos meant an extra that was easy to miss, a pin to whatever the host had, skew detection, and a degraded mode without subprocess measurement. testudos requires uv, so one pinned coverage version runs on both sides through it (#254). |
| 2026-11 | A run can have a deadline | Per-version timeouts leave a workspace's total unbounded, so the CI job's limit ended long runs, losing their results. `--deadline` sets `RunOptions.deadline_at` once as the run starts, shared by every package; each phase's timeout is capped at the time left (`_capped()`), and versions not started are skipped for it (#267). |
| 2026-11 | `executor.py` split in four; GitHub output state per command | One module held the plan, validation and command building, process supervision, scheduling and CPU detection, so a change to one reviewed alongside the rest. `plan`, `process`, `executor` and `cpus` each hold one, `executor` re-exporting so imports keep working; `github`'s globals became one state object in a `ContextVar`, set by each `configure()` (#310). The re-exports are superseded by "Names are imported from the module that defines them". |
| 2026-11 | A recorded stable surface | Organisations pin and bump on a schedule and need to know what a bump can break; exit codes had changed meaning in an ordinary release. `docs/STABILITY.md` names the surface and the deprecation policy, and `tests/test_stability.py` fails when anything recorded disappears (#309). Its deprecation policy is superseded by "No deprecation period". |
| 2026-11 | The rcfile is written off the event loop | A blocking `subprocess.run()` per package serialised a workspace's coverage runs and froze the live display; the async executors await `write_run_config_async()`, in its own process group so a timeout or Ctrl-C stops it, and a run's deadline caps its timeout (#312). |
| 2026-11 | The step summary fits GitHub's 1 MiB | Over the limit GitHub drops the whole summary, and a broken shared fixture fails thousands of tests; the results and coverage tables are kept and the failing-tests grid is cut to what fits, counting what earlier steps wrote (#313). |
| 2026-11 | `--no-editable` tests the built wheel, coverage included | An editable install imports the source tree, so a module or data file the wheel left out passed; tox builds first. Coverage measures by import name and remaps site-packages through the generated rcfile's `[paths]`, combining always, because the environment is deleted before reporting (#304). |
| 2026-11 | Other dependency resolutions: highest, lowest-direct, no sources | Only the lock (or the newest, without one) was ever tested, so a library's declared floors and the next upstream release went unverified; testudos checks itself this way in `install-check.yml`. A fresh resolution turns `--locked`/`--frozen` off, since `--frozen` would ignore it silently (#303, #305). |
| 2026-11 | An untested requires-python floor is reported | `>=3.9` tested 3.11+ in silence while telling installers 3.9 works. The untested cycles are the admitted ones below the oldest supported, so no end-of-life data or cache change is needed; `error` lets an organisation require floors that match the matrix (#306). |
| 2026-11 | A composite action beside the reusable workflow | A reusable workflow owns its jobs, so callers needing `services:`, a `container:`, earlier steps or a runner group fell back to an unpinned hand-written job. `action.yml` installs and runs testudos in the caller's job. `uses:` cannot be computed, so the workflow cannot call the action at its own ref; the install step is copied, and `tests/test_release_pins.py` holds the copies identical (#300). Superseded by "No reusable workflow or composite action". |
| 2026-11 | The workflow's ref pins testudos and its constraints | Two pins that had to agree drifted with every automated bump, and the constraints file was a release asset anyone with write access could replace. `testudos-version` defaults to the workflow's own release, `constraints.txt` is committed, and its sha256 is in the workflow, which checks what it downloads; `tests/test_release_pins.py` keeps all three current (#302). Superseded by "testudos' dependencies are pinned by the release's upload time" and "No reusable workflow or composite action". |
| 2026-11 | The CI cache is one entry per Python version, saved from the default branch | One entry per matrix job, saved by every pull request, filled the repository's 10 GB and evicted main's entries, so jobs started cold (#301). The cache was the reusable workflow's: superseded by "No reusable workflow or composite action". |
| 2026-11 | A minimum uv, checked before a run | testudos passes flags an older uv rejects, so every version failed its setup -- exit 1, "the project is broken". `uv --version` is checked against `MIN_UV_VERSION` (0.4.27, the first `uv run --group`, found by running old releases), exit 3 (#308). Superseded by the 0.13.0 floor ("The pinned coverage ignores exclude-newer"). |
| 2026-11 | Unpinned requirements are named in real runs, and can be refused | Reported only in dry runs, and counting packages `uv.lock` already pins, the list was unseen and noisy. It skips locked names, warns before every run, is in the run JSON, and `require-pinned` refuses a plan with any (#307). |
| 2026-11 | The reusable workflow ends in one `Result` job | Fanned-out job names follow the packages and versions, and the test job is skipped when nothing changed, so branch protection had nothing stable to require (#299). Superseded by "No reusable workflow or composite action". |
| 2026-11 | Coverage under per-version fan-out is combined in its own job | Each job measured one version, so `--coverage-fail-under` failed on version-gated code the versions covered together. The jobs keep their raw data and run with the threshold at 0; a `Coverage` job combines per package and checks it, and `coverage report` defaults to the package's configured threshold (#295). The workflow's `Coverage` job is superseded by "No reusable workflow or composite action"; the README describes the same job. |
| 2026-11 | The matrix comes from `run --matrix` | The reusable workflow passed its `args` to `run` and not to `plan`, so `--include-prerelease`, `--exclude` and `--allow-failure` shaped the run and not the jobs. `run --matrix` plans with `run`'s own parser, so no selection option can be missed, now or later; entries carry `allow-failure`, and named versions fetch the supported list when `prerelease` is asked for, so `--python 3.16` still knows 3.16 is unreleased (#293, #294). |
| 2026-11 | Unknown dependencies are every package | Poetry monorepos and setuptools `dynamic` dependencies were invisible to `--changed-since`, so a shared library's consumers went untested; what cannot be read is assumed to be everything (#298). |
| 2026-11 | A ref that cannot be compared tests everything | GitHub's own `github.event.before` is the null commit on a branch's first push, so failing on it made the documented expression fail; a full run with a warning cannot miss a change (#297). |
| 2026-11 | A rename is both of its paths | `git diff --name-only` reports a rename's new path only, so the package a file left went untested (#296). |
| 2026-11 | Documents say what produced them | Results from many repositories are compared side by side, across testudos and uv bumps; `generated_by`, the step summary and `--version` name both versions. |
| 2026-11 | A run ends when `uv` exits | `uv run` waits for its command, so a process still holding the pipes afterwards is one the suite left running. Waiting for EOF turned passing suites into timeouts under `--parallel`; it is stopped instead, and named. |
| 2026-11 | The tests run offline, without uv's credentials | The suite is the pull request's code, and the recommended `UV_INDEX_<NAME>_PASSWORD` sat in its `os.environ`. After setup the cache holds the environment, so `uv run --offline` needs no credential; dropping the credential variables keeps the token from the suite without a second environment or a wrapper. |
| 2026-11 | Coverage reporting is bounded and interruptible | It ran after the deadline and outside the interrupt handler, before anything was written, so a cancelled or time-boxed job lost every report while coverage combined. |
| 2026-11 | Setup checks the offline phase will work | With no cache (`UV_NO_CACHE`) the offline tests failed every version, reported as a test failure. One more probe, offline, decides; a version it fails runs online and says so, which keeps tests passing and the credentials out of the suite wherever the cache allows. |
| 2026-11 | Reporting gets two minutes past the deadline, and every step survives an interrupt | Bounded at the deadline itself, coverage was never reported for the runs the deadline cut short; protected only around coverage, an interrupt elsewhere in reporting still lost the summary and JSON. |
| 2026-11 | `.testudos/` ignores itself | Run output showed in `git status`, was committed by mistake, and made `--changed-since` test every package after any local run at a root package. |
| 2026-11 | The credential protection is against accidents, and the online fallback stays | Setup runs the project's build backend with the credentials, so no offline phase stops a hostile pull request, and the docs had claimed otherwise. Refusing to fall back online when credentials are set was considered: it closes nothing a build hook leaves open, and it fails every version for a private index in a container with no cache. |
| 2026-11 | No deprecation period | Keeping the surface small means being able to remove from it. A team pinning testudos learns what a bump breaks from the CHANGELOG's `### Breaking` section, which stays, as does the surface record that makes a removal deliberate; the three-minor-release warning period goes. Supersedes the deprecation half of "A recorded stable surface". |
| 2026-11 | No `plan` command, and no package-level concurrency | `plan` printed the matrix `run --matrix` prints, from a smaller set of options, and the two had already drifted (#293); `run --dry-run --format json` carries what its `--format json` added. `--parallel-packages` and `--package-jobs` only lowered the packages' share of the one limiter; `--max-concurrency` covers both. |
| 2026-11 | One execution path, async | The sync path (`Popen`, `deferring_interrupts`, its own drain and cleanup) duplicated the async one line for line for a single caller, a package run sequentially with output streamed. Inheriting the terminal is a spawn argument, so that caller runs the async path under `asyncio.run()`; every fix to a version's run now lands once. Moving it over showed that neither path kept the README's promise of five seconds' teardown after an interrupt: the group was killed once `uv` exited, except where `proc.wait()` (Python 3.14) happened to wait for the pipes. A stop now waits for the group itself. |
| 2026-11 | Releases are batched | Every PR bumped the version and opened its own CHANGELOG section, so any two open PRs conflicted on the same three lines, and an evening's work shipped as four releases for pinned users to review one by one. A PR adds to `## [Unreleased]`; `just release X.Y.Z` files it under a version, and merging that PR is the release -- `release.yml` already released only versions with no tag, so the publishing path is unchanged. `scripts/check_changelog.py` holds both kinds of PR to it. The yearly fallback job adds to `[Unreleased]` too, rather than releasing itself. |
| 2026-11 | Host-side coverage runs as `uv run --no-project`, not `uv tool run` | uv's tool commands ignore `[tool.uv]` and `[[tool.uv.index]]`, so combine and report fetched coverage from PyPI while the environments used the project's index: behind a firewall `--coverage` failed after the whole suite ran. `uv run --no-project --with coverage==V coverage` finds configuration the way the environment builds and the rcfile reader do, and is still a console script, so a project's `coverage/` cannot shadow it. Narrowed by "A project with coverage plugins is reported from its own environment". |
| 2026-11 | No options that only pass a value through to uv | `default-index`, `index`, `find-links`, `no-index`, `index-strategy`, `exclude-newer` and `python-preference` copied uv's configuration through the CLI, variables, config, plan and every host coverage call; that parallel path missed the host's coverage, and a bare-URL `--index` could not name an index for `UV_INDEX_<NAME>_*` credentials. Every uv testudos starts inherits the environment and runs in the package's directory, so uv's own settings reach all of them. The removed keys and variables are errors naming uv's spelling, not ignored, since ignoring one could send installs to PyPI or drop a cutoff. An index URL now comes through `UV_DEFAULT_INDEX` / `UV_INDEX`, where the suite would read its credentials, so the offline test phase takes the userinfo out of those variables' URLs: uv keys its index cache on the URL without it (uv 0.4.27 to 0.13.4 alike), and the setup's offline check runs the same way. |
| 2026-11 | A missed deadline exits 1 | A run whose `--deadline` kept versions from starting fell through to 3, "could not run, retry", because those versions are skipped, not failed; a retry overruns the same way, and a version the deadline stopped mid-run was already a failure. `TestResult.deadline_reached` marks both, and `TestResult.failed` holds the rule: such a skip fails the run unless the version is allowed to fail, and is counted as a failure, not a skip, so the counts agree with the exit code. The versions not started are one annotation for the whole run, inside GitHub's ten-error limit, and a failure in the JUnit fallback report. |
| 2026-11 | What coverage measures follows the project's coverage config, as coverage reads it | testudos always passed `--source`, which overrides the project's `[run] source`, so it measured different files and a different percentage from the project's own `coverage run`. The rcfile writer already runs coverage's own reader once per run, so the choice is made there: testudos' own source replaces the project's `source`, `source_pkgs`, `source_dirs` and `include`; else the project's choice stands as coverage read it; else the detected layout. Reading the files a second time with tomllib/configparser diverged from coverage (which file counts, list syntax, variables, older coverage versions) and could not keep `source_pkgs` apart from `source`. The command carries no `--source`, so the dry run cannot differ from the run on it; only testudos' own source is checked for existence, since a project's stale entry is a warning in coverage. |
| 2026-11 | pyproject.toml files are parsed once per version, and a uv workspace worked out once per run | Every member's plan joined the workspace's requires-python by globbing and parsing every member, so planning N packages parsed N² files (7 s at 400 members, twice per run). Parses are keyed on inode, mtime and size, like the lockfile's names, and only a successful one is kept. The workspace is shared by the MultiPackageRunner's plans rather than cached per process: a process-wide cache could only be checked against the root's file, missing a member edited, added or removed, and globbing and checking every member on every plan is quadratic again (5 s at 400 members). |
| 2026-11 | The pinned coverage ignores exclude-newer; uv 0.13.0 is the floor | A project's exclude-newer before the pin's upload made `coverage==V` unresolvable, failing every setup with `--coverage`, and it would recur with each bump. `coverage_requirement()` adds `--exclude-newer-package coverage=false` wherever coverage is installed: an exact pin lifts the cutoff for nothing else. uv before 0.13.0 (bisected from 0.8.4 to 0.12.4) calls any `uv.lock` stale under `--locked` when that flag is passed, so `MIN_UV_VERSION` is 0.13.0 (also the first uv with CPython 3.15.0). `testudos coverage combine` and `report` check the floor too, since they pass the flag. An install-check leg pins uv to the floor, and a test keeps the two equal. Host coverage takes `--python` rather than the project's `.python-version`, which may name a Python coverage does not support: a run's reports the newest version it measured, since they parse source testudos' own Python may be too old for; combine, the config reader and the `coverage` subcommands testudos' own `sys.executable`. |
| 2026-11 | A uv too old for a version's Python is exit 3 | uv embeds its Python downloads, so each October's new cycle fails a pinned uv's setup in every repository at once, which exit 1 reported as the project's fault. uv's own hint ("uv embeds available Python downloads...") and its `uv python list` together mark the result `uv_outdated`: the hint alone also comes for 3.7 and 3.12.99, and the listing alone cannot tell `--offline` (no hint) from a uv too old. A patch release counts as its cycle, since whether it exists cannot be told offline. A run whose only failures are these exits 3; any real failure or deadline skip keeps 1, a usage error 4; they neither stop fail-fast nor owe coverage. Only setup output is read, since a suite's output is its own. |
| 2026-11 | Coverage reporting runs every package at once, and prints them in turn | Reporting a package is several coverage processes on the host, and a workspace ran them package after package on one core. `report_coverage()` runs them under one semaphore sized by the run's ceiling. Packages are printed one at a time, in workspace order, so the output is what a one-by-one run would print: the one being printed prints as it goes, so a slow combine is not a silent CI log, and each behind it holds its messages and tables (`Output`) until the packages before it have finished. An exception in one package is that package's failed result, not the run's. The deadline cut-off is per package, cancelling a package stops its coverage command's process group, and an interrupt, like the deadline, keeps the packages that had finished. |
| 2026-11 | Names are imported from the module that defines them | `executor` re-exported about thirty names from `plan`, `process` and `cpus`, and `runner` re-exported `RunOptions` and `RunPlan`, so `multi_cli`, `output`, `junit` and others reached the plan through the executor and their real dependencies could not be read off their imports. The Python API outside `__init__.py` carries no stability promise, so the shims protected nothing; `tests/test_import_graph.py` now fails an import from a module that does not define the name. Supersedes the re-exports in "`executor.py` split in four". |
| 2026-11 | One wording for a finished version | The results table, the step summary, the line-per-event progress and the sequential progress each had a chain of checks over `TestResult`'s flags, and every flag added (`deadline_reached`, `uv_outdated`) was threaded through four of them by hand. They drifted: a uv too old for an allowed pre-release read "uv too old" in its annotation and "failed, allowed (exit 2)" in the table, a timeout read "exit -1", and the line-per-event progress, CI's usual output, printed every allowed failure as a red FAILED. `TestResult.headline` classifies once; each display only formats. |
| 2026-11 | Changes outside the release need no CHANGELOG entry | Batched, the CHANGELOG is what a pinned user reads before a bump, and an entry says what a change does for them; a test, a maintainer script or a `.gitignore` line does nothing for them, so the check demanded entries with nothing to say. A change confined to `uv.lock`, `tests/`, `scripts/`, `justfile`, `.gitignore`, `CLAUDE.md` and this document passes without one -- an allowlist, so a path nobody classified still needs an entry. `.github/`, the README and `docs/STABILITY.md` are left out of it: a workflow can change what is published, and the other two are what users read. This document describes the code; a change users would notice shows in `src/` or the README too. |
| 2026-11 | `--changed-since` follows dependencies through packages the run leaves out | The graph was built from the packages being tested, so with `core <- mid <- app` and `mid` excluded, a change to `core` left `app` untested and reported as not affected: a green run on a breaking change. Edges come from every package git lists; file ownership stays with the tested ones, which keeps a change inside an excluded package testing everything (#368). |
| 2026-11 | An unknown `[tool.testudos]` key is an error | A warning let a mistyped gate (`strict_versions`, `coverage-fail_under`) pass as a gate left off, and a workspace root that is not a package -- where shared settings go -- was never loaded as itself, so its typos were not even warned about. `validate_config()` raises, naming the nearest key, as it does for `REMOVED_UV_SETTINGS`; `TestudosConfig.warnings` and `cli_common.warn_about_config()` had nothing else to carry and are gone (#369). |
| 2026-11 | Auto-detection stays inside the uv workspace's requires-python | The matrix came from the member's own `requires-python` while uv enforces every member's, so a library at `>=3.12` beside a service at `>=3.13` failed its 3.12 setup on every run, with uv's hint to upgrade uv. The joined specifier, already used for `--python=`, also filters the cycles; what it drops is reported through `untested-floor`, since it is the same disagreement between what a package declares and what is tested (#375). |
| 2026-11 | `--no-editable` rebuilds the wheel and keeps the working directory off `sys.path` | uv's build cache for a local project is keyed on `pyproject.toml` and `setup.py`, not the sources, so a source-only change was tested as the previous wheel; and under `--coverage` the `-m` form imported a root-level package from the source tree, which is the mistake the option exists to catch. `--refresh-package` on the commands that may build, and `PYTHONSAFEPATH` for the suite (#370). |
| 2026-11 | A project with coverage plugins is reported from its own environment | `[run] plugins` (covdefaults, django_coverage_plugin) is imported by combine and report, and the host's `--no-project` coverage has only coverage in it: every `--coverage` run of such a project failed with `ModuleNotFoundError` after the whole suite had passed. The host's commands run in a version's environment when the rcfile names plugins, and as before otherwise, so a project without plugins builds nothing extra. Installing the plugins beside the host's coverage would need their distribution names, which the config does not give (#372). |
| 2026-11 | A run of the whole matrix clears other versions' files | Only the planned versions' coverage data and JUnit reports were removed before a run, so where `.testudos/` is kept between runs (Jenkins, GitLab, a developer's machine) a version dropped from the matrix left files that `testudos coverage combine` folded in -- a threshold passing on an old run's numbers -- and that a report viewer showed as run. `RunPlan.whole_matrix` (auto-detected or the project's own `python-versions`) clears them; a run of versions the caller picked (`--python`) does not, since a fan-out leg and runs made one version at a time are meant to be combined (#410). |
| 2026-11 | CI timings are taken on the runner | The suite and dogfood changes of #382 were sized on a developer's machine held to two CPUs with `taskset`, which predicted 65 s for Checks and 100 s for dogfood; the runner gives 114 s and 232 s at the median, about what they were. Two cores of a fast machine are not a shared two-vCPU runner: there the suite is bound by CPU. A CI change is judged by `gh run view` on its own pull request, and the comments beside the commands quote those numbers (#412). |
| 2026-11 | `--jobs`, `coverage-combine` and `--no-timeout` are removed | The surface, not dead code, is what grew: 44 `run` options, 35 variables and 32 keys, about 20 settings spelled three ways. `--jobs` only lowered a package's share under `--max-concurrency`, at the cost of a second semaphore and a warning for when it did nothing; `coverage-combine` off reported one version as the run's; `--no-timeout` was a second spelling of `timeout = 0`. Removed keys and variables are refused, naming what to use (#413). |
| 2026-11 | Branch coverage and the default threshold are the project's | `--branch` was always passed and every report runs with `--fail-under=0`, so a project measuring lines got a lower, branch percentage, and one gating on `[report] fail_under` was not gated at all: a threshold calibrated in its own CI carried over in neither direction, against "What coverage measures follows the project's coverage config". The command leaves `branch` to the rcfile, and testudos applies the project's `fail_under` when given none of its own (#374). |
| 2026-12 | How a version ended is stored, not decoded | `TestResult` was eight booleans and three return-code sentinels, and `headline` decoded them in an order of precedence: every constructor had to set a consistent set (an interrupted version was also `skipped`, a deadline skip also `deadline_reached`), and anything missing a case fell through to an ordinary failure -- a test phase that never started, or raised, read "failed (exit code: -1)". The result now stores `ending` and `cause`, the flags are properties of them, and an impossible pair is refused at construction. The Python API changed: a caller building a `TestResult` names its `Ending` (exported, with `Cause`). The JSON fields are read off the same properties and did not change. |
| 2026-12 | A termination signal after Ctrl-C is ignored, read off asyncio's runner | Repeated termination signals were ignored during the graceful stop, but a Ctrl-C followed by SIGTERM -- a cancelled CI job's sequence -- raised the SIGTERM as asyncio's second SIGINT, which ends the stop at once and kills suites mid-teardown. Only asyncio knows a Ctrl-C has arrived, and it installs its cancelling handler only over the default one, so a handler of testudos' own would lose the cancellation. `_interrupt` reads `asyncio.Runner._interrupt_count` through the installed handler, defensively: should a Python release change it, the old behaviour returns, and `test_a_sigterm_after_ctrl_c_leaves_the_graceful_stop_alone` fails on that version in dogfood. |
| 2026-10 | A yearly job maintains the fallback list | The list goes stale on CPython's yearly cadence and is the only guess testudos ships. The PR it opens is the bookkeeping too (version bump, changelog), and CI is dispatched on it because a `GITHUB_TOKEN` PR starts no workflow run. Its version bump is superseded by "Releases are batched". |

---

## Testing

The default suite is hermetic: `tests/conftest.py` stubs the endoflife.date API
with a canned response and redirects the version cache per test, and the stub
raises on any other host so a new network call cannot slip in. Contract tests
exercise the real parsing path against that response.

That stub only covers this process. `tests/test_dependency_installation.py`
really runs `uv`, which resolves packages from PyPI in a subprocess no
in-process stub can see: dependency installation, the resolution modes, the
built wheel under `--no-editable`, and coverage through uv (the pinned host
command, the generated rcfile, pytest-xdist workers measured). They are worth
keeping (they are the only tests that exercise the real `uv` boundary at all)
but their cost is declared: the `network` marker,
`addopts = -m 'not network'`, a CI step of their own so an index outage names
itself, and an explicit timeout on every run so an unreachable index fails
rather than hangs.

The same suite holds the one test that checks the stub against the API it
stands in for (`TestTheLiveEndoflifeApi`). The stub steps aside for `network`
tests, and the test calls the fetch directly, so a shape the parser no longer
understands fails a CI step instead of falling back to the bundled list the
way a run does.

`tests/test_timeout.py` is the exception to "mock the subprocess": a timeout
exists to terminate a real process tree, so a mocked one cannot test it — that
gap is why the timeout hang survived to release. It puts a stub `uv` on PATH
that forks a grandchild outliving it, and asks the three questions that matter
of every executor entry point: does the call return promptly, does the result
name the timeout, and does the tree actually die. Both stub shapes are covered
(`uv` waiting on the interpreter, as the real one does, and `uv` exiting while
a process it left holds the pipes, which is a suite that started something and
never stopped it).

`install-check.yml` covers what the lockfile hides: it builds the sdist and
the wheel from it, installs the wheel with the declared dependency ranges resolved at their highest and
at their lowest (the declared requirements passed as direct ones, so
`lowest-direct` lowers them and not just testudos), and runs it end to end
against `.github/smoke-project`, locked and with `--locked`. A last leg
repeats that with uv pinned to `MIN_UV_VERSION` (a second `setup-uv` step;
`tests/test_executor.py` keeps the two equal), since every other workflow runs
the newest uv and nothing else would see a flag the floor mishandles. It runs
on pull requests, weekly, and before every publish, where the distributions it
built and ran are the ones uploaded.

CI runs lint, strict mypy, the suite on 3.11 (the floor `requires-python`
admits) with an 80% coverage gate, and a dogfood run of testudos against
itself on every version endoflife.date supports that `requires-python` admits
— all of them on pull requests, not just on `main`. The dogfood run is what covers the rest of the
matrix.

---

## Not implemented

- Pre/post hooks — wrap testudos in a script instead
- Generating a CI workflow (`testudos ci --github-actions`)
- Watch mode
- tox.ini migration
- Cross-package coverage aggregation (coverage is per-package today)
