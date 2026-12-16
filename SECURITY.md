# Security policy

## Reporting a vulnerability

Report it privately, through GitHub: the repository's **Security** tab, then
**Report a vulnerability**
(<https://github.com/martinristovski/testudos/security/advisories/new>).
Please do not open a public issue or pull request for it.

Say what you found, the testudos and uv versions, and how to reproduce it. The
report is discussed in that private advisory, and the advisory is published
with the release that fixes it.

## Supported versions

Fixes go into the next release only. testudos is below 1.0 and releases are
batched (see [Stability](docs/STABILITY.md)), so upgrade to the newest release
before reporting, and to get a fix.

## What counts

testudos starts `uv` to run a project's test suite on several Pythons. It
runs every command as a list of arguments, never through a shell, and keeps
uv's index credentials from the test phase as described under
[Private indexes](README.md#private-indexes). A vulnerability is testudos
doing something that description, or this page, says it does not. For example:

- a value from the command line, `pyproject.toml`, a `TESTUDOS_*` variable or
  the endoflife.date response reaching a process as anything but one argument,
  or starting a command testudos did not plan (`--dry-run` shows the plan);
- a credential reaching the test phase that the README says is removed, or
  printed unredacted where testudos renders a URL (`--dry-run`, the JSON
  document, an error message).

What is not, by design:

- what the test suite, or the project's build code, does when testudos runs
  it. It runs with the permissions of whoever started testudos, and setup
  installs the project with the credentials its environment holds. Test pull
  requests from outside your organisation with no credential that matters;
  the README's [Private indexes](README.md#private-indexes) section says why;
- a vulnerability in uv, coverage.py or Python itself: report it to that
  project.
