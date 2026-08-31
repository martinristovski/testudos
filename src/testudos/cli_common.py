"""Helpers shared by the CLI entry points.

``cli.py`` and ``multi_cli.py`` both need to end a run the same way: say what
went wrong where a person will see it, and -- under ``--format json`` -- still
leave one parseable document on stdout for whatever is consuming it.
"""

from pathlib import Path
from typing import NoReturn

import typer

from testudos.output import OutputWriteError, build_error_json, write_json_output
from testudos.ui import print_error


def fail(message: str, *, json_mode: bool = False, output: Path | None = None) -> NoReturn:
    """Report a fatal error and exit 1.

    The message goes to stderr. In JSON mode an error document goes to
    stdout (or to ``--output``) as well, so a consumer always receives one
    parseable object rather than prose where a document was promised.

    Args:
        message: What went wrong, in one line where possible
        json_mode: Whether ``--format json`` was requested
        output: The ``--output`` path, when one was given

    Raises:
        typer.Exit: Always, with code 1
    """
    print_error(message)
    if json_mode:
        try:
            write_json_output(build_error_json(message), output)
        except OutputWriteError as e:
            # The run has already failed; a write failure on the way out is
            # worth saying, but it must not replace the reason.
            print_error(str(e))
    raise typer.Exit(1) from None
