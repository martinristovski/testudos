# Stability

testudos is meant to be pinned and bumped on a schedule across many
repositories. This page says what a bump can change and what it cannot, so
automation can be built on the parts that hold still.

## What is stable

These do not lose anything, change meaning, or become errors where they were
not, except in a release that says so under `### Breaking` -- from 1.0 on,
only in a new major version (below):

| Surface | What that covers |
|---|---|
| Commands and options | `run`, `versions`, `coverage combine/report/clean`, the global `--color`/`--debug`, and every option of each, with its default |
| Environment variables | Every `TESTUDOS_*` variable, and how its value is read (the falsey set for flags, space-separated lists) |
| Exit codes | 0 passed, 1 failed, 2 interrupted, 3 could not run, 4 usage or configuration -- and which outcome gets which code |
| `[tool.testudos]` | Every key, its type and its default; how a workspace member inherits its root's |
| JSON documents | Every field of the `--format json` payloads (run, dry run, workspace, error, `versions`), per `schema` version |
| CI matrix | The `include` entries of `run --matrix`: `package`, `path`, `python`, `id`, `versions`, `allow-failure` |

`tests/stable_surface.json` records the names, and `tests/test_stability.py`
fails when one disappears.

Additions are not breaking: a new option, variable, key, JSON field, input or
matrix field can arrive in any release. Consumers should ignore what they do not
recognise.

### Adding to it

An addition is free to make and costly to keep: once released, removing it is
a breaking change, and every option, variable and key is one more thing each
release must keep working. So a new one needs:

- a need an existing option, variable or key cannot meet, alone or combined --
  a value for an existing option, or a JSON field, before a new flag -- and
  that uv's own configuration does not already meet: every uv testudos starts
  reads `[tool.uv]`, `uv.toml` and `UV_*` for itself, so a setting that only
  passes a value through to uv does not belong here;
- one spelling in each place that takes it: an option, its `TESTUDOS_*`
  variable and its `[tool.testudos]` key mean the same thing and merge the
  same way (option over variable over key);
- a test that pins its behaviour, and a line in the README where a reader of
  that feature would look.

## What is not

- Human-readable output: the text of tables, warnings, errors and the step
  summary. Parse the JSON, not the prose.
- GitHub annotation wording, log groups, and how many annotations are written.
- The default version matrix: it follows endoflife.date by design. Pin it with
  `TESTUDOS_PYTHON_VERSIONS` or `python-versions` for a fixed one.
- The coverage version a release pins, which is bumped deliberately (in the
  CHANGELOG).
- The Python API (`TestRunner`, `RunPlan`, ...). It is importable, but the CLI is
  the product; it may change in a minor release.
- Anything in a release while the project is below 1.0, *only* as far as this
  page says -- see "Before 1.0".

## Breaking changes

A release that changes or removes anything stable has a `### Breaking` section
at the top of its CHANGELOG entry, saying what to change. It bumps the major
version from 1.0 on, and the minor version before it. Dependabot and Renovate
show that section in the PR that bumps testudos. There is no deprecation
period: a removal takes effect in the release that announces it, and updates
`tests/stable_surface.json` in the same change.

## The JSON schema

Every JSON document carries `schema`. It goes up when a field is removed or
changes meaning; adding a field does not change it. A consumer that sees a
`schema` it does not know should fail loudly rather than guess.

## Before 1.0

testudos is at 0.x. Changes are released in batches, each release's notes
gathered from what merged since the last. Until 1.0 a breaking
change may come in a minor release, but always under `### Breaking`. The
criteria for 1.0:

- the surface above has gone a few months without a breaking change;
- testudos is used in CI outside this repository;
- the Development Status classifier moves from Alpha to Production/Stable.
