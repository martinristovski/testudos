"""Pre-flight checks for the external tools testudos shells out to.

`uv` and `coverage` are looked up the same way and fail the same ways, so
the check lives in one place. It is a leaf module -- stdlib only -- because
both `executor` and `coverage` need it and one already imports the other.
"""

import subprocess

# Generous for a `--version` call, and short enough that a tool which hangs
# fails the check rather than the run. Nothing has started at this point, so
# there is no work to lose by giving up quickly.
TOOL_CHECK_TIMEOUT = 5.0


def tool_available(command: str, *, timeout: float = TOOL_CHECK_TIMEOUT) -> bool:
    """Whether ``command --version`` runs and succeeds.

    Every failure means "not usable", never an exception: this check exists
    to turn a missing tool into a friendly message, so raising out of it
    defeats its only purpose.

    ``FileNotFoundError`` alone used to be caught, which covered a tool that
    is absent but not one that is present and unusable -- a `uv` without its
    execute bit raises ``PermissionError``, and a bad ``PATH`` component
    raises ``NotADirectoryError``. Both are ``OSError``, and both produced a
    traceback. (Note that ``execvp`` skips a ``PATH`` entry that fails with
    EACCES and keeps searching, so this surfaces only when the unusable copy
    is the only one on ``PATH`` -- a broken install or a shim that lost its
    ``+x`` bit.)

    Args:
        command: The executable to look for
        timeout: Seconds to wait for it to report its version

    Returns:
        True if the tool ran and exited 0
    """
    try:
        result = subprocess.run(
            [command, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        # SubprocessError covers TimeoutExpired: a tool that hangs on
        # --version -- a stale network mount, a shim waiting on something --
        # is not usable, and must not hang the run before it starts.
        return False
    return result.returncode == 0
