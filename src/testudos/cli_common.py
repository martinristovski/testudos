"""Helpers shared by the CLI entry points.

``cli.py`` and ``multi_cli.py`` both need to end a run the same way: say what
went wrong where a person will see it, and -- under ``--format json`` -- still
leave one parseable document on stdout for whatever is consuming it.

``output.py`` owns the writing itself and stays free of typer; what lives
here is the CLI's reaction to a write that failed.
"""

import sys
import traceback
from pathlib import Path
from typing import NoReturn

import typer

from testudos import ui
from testudos.config import TestudosConfig
from testudos.output import OutputWriteError, build_error_json, write_json_output
from testudos.ui import print_error, print_warning


def fail(
    message: str,
    *,
    json_mode: bool = False,
    output: Path | None = None,
    cause: BaseException | None = None,
) -> NoReturn:
    """Report a fatal error and exit 1.

    The message goes to stderr. In JSON mode an error document goes to
    stdout (or to ``--output``) as well, so a consumer always receives one
    parseable object rather than prose where a document was promised.

    Args:
        message: What went wrong, in one line where possible
        json_mode: Whether ``--format json`` was requested
        output: The ``--output`` path, when one was given
        cause: The exception behind the message, when it was recorded rather
            than being handled right here -- a package's error, say

    Raises:
        typer.Exit: Always, with code 1
    """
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
    raise typer.Exit(1) from None


def write_json_or_exit(payload: dict[str, object], output: Path | None) -> None:
    """Write the payload, reporting a bad --output path rather than raising.

    The run has already finished by the time this is reached, so a traceback
    here loses its results to a message about a directory.

    This was defined identically in ``cli.py`` and ``multi_cli.py`` -- same
    body, same docstring, same handling -- which is one copy too many for
    something both paths end every JSON run with.

    Args:
        payload: The document to write
        output: The ``--output`` path, or None for stdout

    Raises:
        typer.Exit: With code 1, when the path cannot be written
    """
    try:
        write_json_output(payload, output)
    except OutputWriteError as e:
        fail(str(e))


def warn_about_config(config: TestudosConfig) -> None:
    """Print what loading a package's configuration noticed but let through.

    To stderr, so ``--format json`` keeps stdout one document.

    Args:
        config: A loaded configuration
    """
    for warning in config.warnings:
        print_warning(warning)
