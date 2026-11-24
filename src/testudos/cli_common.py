"""Helpers shared by the CLI entry points.

``cli.py`` and ``multi_cli.py`` both need to end a run the same way: say what
went wrong where a person will see it, and -- under ``--format json`` -- still
leave one parseable document on stdout for whatever is consuming it.

``output.py`` owns the writing itself and stays free of typer; what lives
here is the CLI's reaction to a write that failed.
"""

import sys
import tomllib
import traceback
from collections.abc import Iterable
from pathlib import Path
from typing import NoReturn

import typer

from testudos import ui
from testudos.config import ConfigValidationError
from testudos.output import OutputWriteError, build_error_json, write_json_output
from testudos.plan import CommandValidationError
from testudos.runner import TestRunner
from testudos.ui import print_error, print_warning
from testudos.versions import VersionDataUnavailableError, VersionResolutionError

# What a run's exit code says, following pytest's numbering, so CI can tell a
# failing suite from a run that never got going and route each one: retry an
# outage, page whoever owns the configuration, mark a job errored rather than
# failed.
EXIT_OK = 0
# Tests failed, an environment could not be set up, or the coverage threshold
# was missed.
EXIT_FAILED = 1
# Ctrl-C, SIGTERM or SIGHUP stopped the run.
EXIT_INTERRUPTED = 2
# testudos could not run: uv or coverage missing, no version data in strict
# mode, an unwritable --output, a crash.
EXIT_ERROR = 3
# The command line or a configuration is wrong: an unknown option or value,
# an invalid [tool.testudos], a requires-python nothing satisfies.
EXIT_USAGE = 4


def exit_code_for(cause: BaseException | None) -> int:
    """The exit code for a run stopped by ``cause``.

    A problem the user fixes by editing a command or a file is a usage
    error; anything else that kept the run from starting is an error.
    """
    if isinstance(cause, VersionDataUnavailableError):
        return EXIT_ERROR
    if isinstance(
        cause,
        ConfigValidationError
        | CommandValidationError
        | VersionResolutionError
        | tomllib.TOMLDecodeError,
    ):
        return EXIT_USAGE
    return EXIT_ERROR


# Where an error document goes if the command crashes rather than failing:
# (json requested, --output path). Set by a command once it has parsed
# --format and --output, read by the console script's last-resort handler.
_json_target: tuple[bool, Path | None] = (False, None)


def expect_json(json_mode: bool, output: Path | None) -> None:
    """Record where this command's JSON document goes, for :func:`report_crash`.

    Args:
        json_mode: Whether ``--format json`` was requested
        output: The ``--output`` path, when one was given
    """
    global _json_target
    _json_target = (json_mode, output)


def _report(
    message: str, *, json_mode: bool, output: Path | None, cause: BaseException | None
) -> None:
    """Say what went wrong on stderr, and in JSON mode leave an error document."""
    print_error(message)
    # Under --debug, the stack behind the message. Every handler that reaches
    # here collapses an exception into one line and raises `from None`, which
    # is right for a user whose pyproject.toml has a typo and useless for a
    # maintainer reading a CI log for a bug in the run path.
    if ui.debug_enabled():
        if cause is not None:
            traceback.print_exception(cause)
        elif sys.exc_info()[0] is not None:
            traceback.print_exc()
    if json_mode:
        try:
            write_json_output(build_error_json(message), output)
        except OutputWriteError as e:
            # The run has already failed; a write failure on the way out is
            # worth saying, but it must not replace the reason.
            print_error(str(e))


def fail(
    message: str,
    *,
    json_mode: bool = False,
    output: Path | None = None,
    cause: BaseException | None = None,
    code: int = EXIT_ERROR,
) -> NoReturn:
    """Report a fatal error and exit.

    The message goes to stderr. In JSON mode an error document goes to
    stdout (or to ``--output``) as well, so a consumer always receives one
    parseable object rather than prose where a document was promised.

    Args:
        message: What went wrong, in one line where possible
        json_mode: Whether ``--format json`` was requested
        output: The ``--output`` path, when one was given
        cause: The exception behind the message, when it was recorded rather
            than being handled right here -- a package's error, say
        code: The exit code: ``EXIT_ERROR`` when testudos could not run,
            ``EXIT_USAGE`` when the command or configuration is wrong

    Raises:
        typer.Exit: Always, with ``code``
    """
    _report(message, json_mode=json_mode, output=output, cause=cause)
    raise typer.Exit(code) from None


def report_crash(error: BaseException) -> int:
    """Report an exception nothing else handled, and return the exit code.

    Uncaught, Python exits 1 -- ``EXIT_FAILED``, which CI reads as a failing
    suite -- and a ``--format json`` consumer gets a traceback where a
    document was promised. A crash is testudos failing to run, so it is
    ``EXIT_ERROR``, with the error document the command would have written.

    Args:
        error: The exception that escaped the command

    Returns:
        ``EXIT_ERROR``
    """
    json_mode, output = _json_target
    detail = str(error) or "no message"
    hint = "" if ui.debug_enabled() else "; rerun with --debug for the traceback"
    _report(
        f"testudos crashed: {type(error).__name__}: {detail}. This is a bug in testudos{hint}",
        json_mode=json_mode,
        output=output,
        cause=error,
    )
    return EXIT_ERROR


def write_json_or_exit(payload: dict[str, object], output: Path | None) -> None:
    """Write the payload, reporting a bad --output path rather than raising.

    The run has already finished by the time this is reached, so a traceback
    here loses its results to a message about a directory.

    Args:
        payload: The document to write
        output: The ``--output`` path, or None for stdout

    Raises:
        typer.Exit: With ``EXIT_ERROR``, when the path cannot be written
    """
    try:
        write_json_output(payload, output)
    except OutputWriteError as e:
        fail(str(e))


def say_version_warnings(warnings: Iterable[str | None], said: set[str] | None = None) -> None:
    """Print what the user should know about the supported-version lists, each once.

    Resolution returns a degraded list's warning -- the bundled guess, a
    stale cache -- instead of printing it, so every command that resolves
    versions says it here. A run can fetch more than one list: the
    workspace's, then any a package with named versions fetches as it
    plans. A command calls this after each fetch and before anything can
    stop it, with one ``said`` throughout.

    Args:
        warnings: The warnings, None for a list that needed none
        said: Those already printed, which are skipped; each printed is added
    """
    said = set() if said is None else said
    for warning in warnings:
        if warning is not None and warning not in said:
            print_warning(warning)
            said.add(warning)


def warn_about_untested_floor(runner: TestRunner | None, package: str | None = None) -> None:
    """Warn that a package's requires-python admits versions it will never test.

    Args:
        runner: The package's runner, its versions already resolved
        package: Its name, to prefix the warning with in a workspace
    """
    warning = runner.untested_floor_warning if runner is not None else None
    if warning:
        print_warning(f"{package}: {warning}" if package else warning)
