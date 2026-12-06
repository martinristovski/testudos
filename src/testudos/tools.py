"""The external tools testudos runs, and the process groups it runs them in.

A leaf module -- stdlib only -- because ``process``, ``executor`` and
``coverage`` all need it:

* the pre-flight check of a tool (``tool_version()``), and the uv and
  testudos versions a result records;
* the process-group primitives every subprocess is stopped with
  (``signal_group()``, ``group_alive()``, ``first_signal()``), and the
  blocking stop the pre-flight check uses (``terminate_process_group()``);
  ``process`` builds the asynchronous one on the same primitives, which
  every setup, test run and host coverage command uses;
* turning SIGTERM and SIGHUP into the Ctrl-C path
  (``interrupt_on_termination_signals()``).
"""

import asyncio
import contextlib
import functools
import os
import re
import signal
import subprocess
import threading
from collections.abc import Iterator, Sequence
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from types import FrameType

# Generous for a `--version` call, and short enough that a tool which hangs
# fails the check rather than the run. Nothing has started at this point, so
# there is no work to lose by giving up quickly.
TOOL_CHECK_TIMEOUT = 5.0


# How long a doomed process tree gets to exit on its own before SIGKILL.
TERMINATE_GRACE_PERIOD = 5.0

# Process groups are a POSIX concept. Windows would need
# CREATE_NEW_PROCESS_GROUP plus taskkill; testudos is not tested there, so the
# helpers below degrade to killing the direct child.
HAVE_PROCESS_GROUPS = hasattr(os, "killpg") and hasattr(os, "getpgid")


# Spawn every test process as its own process-group leader.
#
# ``uv run`` forks the interpreter that actually runs the tests, so the tree is
# ``testudos -> uv -> python``. Killing only ``uv`` leaves the test process
# alive, holding the pipes it inherited, so a wait for them would never end. A
# process group is what makes the whole tree signallable.
#
# ``subprocess`` accepts and ignores this on Windows, so passing False there is
# a no-op rather than a special case at each call site.
START_NEW_SESSION = HAVE_PROCESS_GROUPS


def signal_group(pgid: int, sig: int) -> None:
    """Signal a process group, ignoring one that has already exited."""
    with contextlib.suppress(OSError):
        os.killpg(pgid, sig)


def group_of(pid: int) -> int | None:
    """The group led by a child we spawned, or None if it does not lead one.

    ``start_new_session`` makes the child its own group leader, so the group
    id *is* the child's pid. Deriving it that way rather than asking
    ``os.getpgid()`` matters: once the leader is reaped ``getpgid`` raises,
    and that is exactly when processes the run left behind still need
    stopping. The kernel keeps a group id allocated while any member is
    alive; once none is, the id is free for reuse, so a caller signalling a
    group after its leader was reaped checks first that it is still there. It
    is also the safer failure mode, since a pid that leads no group resolves to
    no group at all rather than to whichever group the pid happens to sit in.

    Only a real child's pid qualifies. 0 and 1 are never a child: ``killpg(0)``
    signals testudos' own group and ``killpg(1)`` init's, and an object that
    merely converts to an int -- a test double's ``pid`` converts to 1 -- must
    not get that far. Nor may testudos' own group.
    """
    if not START_NEW_SESSION or type(pid) is not int or pid <= 1 or pid == os.getpgrp():
        return None
    return pid


def group_alive(pgid: int) -> bool:
    """Whether any process is left in a group.

    True for a group whose only members are zombies waiting to be reaped,
    which is why every wait on this answer is bounded.
    """
    try:
        os.killpg(pgid, 0)
    except PermissionError:
        # A member we cannot signal still exists.
        return True
    except OSError:
        return False
    return True


def first_signal(interrupted: bool) -> int:
    """What to send before SIGKILL.

    An interrupted run forwards SIGINT, which is what Ctrl-C would deliver if
    the child shared the terminal's process group: pytest handles SIGINT by
    running fixture teardown, flushing coverage and printing a summary, and
    dies silently on SIGTERM. A timeout is not a user interrupt, so it asks
    for a plain SIGTERM.
    """
    return signal.SIGINT if interrupted else signal.SIGTERM


def terminate_process_group(proc: subprocess.Popen[bytes], *, interrupted: bool = False) -> None:
    """Stop a subprocess and everything it started: the first signal, then SIGKILL.

    For the blocking pre-flight check of a tool's version; a version's own run
    is stopped by ``process._terminate_process_group_async()``.
    """
    pgid = group_of(proc.pid)
    if pgid is None:
        proc.kill()
        return

    signal_group(pgid, first_signal(interrupted))
    try:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=TERMINATE_GRACE_PERIOD)
    finally:
        # In a finally so a second Ctrl-C landing in the wait above cannot
        # skip it: a tree that ignored the first signal must still be killed.
        # Checked first: once the group's last member is gone its id may
        # belong to an unrelated process.
        if group_alive(pgid):
            signal_group(pgid, signal.SIGKILL)


# Signals that ask a run to stop, besides Ctrl-C: SIGTERM is what CI
# cancellation, `docker stop`, Kubernetes and `timeout(1)` send, and SIGHUP is
# a closed terminal or SSH session. Absent on Windows.
TERMINATION_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)
)

# The signal that is stopping this run, once one has arrived: a termination
# signal, or SIGINT when a termination signal found a Ctrl-C already doing it.
_stopping_on: int | None = None


def _sigint_taken() -> bool:
    """Whether the ``asyncio.run()`` in progress has already taken a Ctrl-C.

    It cancels its task on the first SIGINT and raises KeyboardInterrupt on
    the next, cutting that cancellation short. Its handler is
    ``functools.partial(runner._on_sigint, main_task=...)``, and the runner
    counts the SIGINTs it took in ``_interrupt_count``. Both are private, so
    they are read defensively: should either change, a termination signal
    after Ctrl-C is raised as SIGINT again, as when nothing was taken.
    """
    handler = signal.getsignal(signal.SIGINT)
    runner = getattr(getattr(handler, "func", None), "__self__", None)
    return isinstance(runner, asyncio.Runner) and getattr(runner, "_interrupt_count", 0) > 0


def _interrupt(signum: int, _frame: FrameType | None) -> None:
    """Turn a termination signal into the interrupt every executor handles.

    Test processes lead their own sessions, so a signal sent to testudos never
    reaches them, and Python's default action for SIGTERM ends testudos on the
    spot, orphaning every running suite. Ctrl-C already stops a run cleanly:
    asyncio.run()'s own SIGINT handler cancels it, and the cancellation stops
    each running group. Raising SIGINT puts a termination signal on that same
    path rather than a second one.

    A termination signal is ignored once the run is stopping -- on an earlier
    termination signal, or on a Ctrl-C asyncio has taken: the cleanup is
    bounded, and raising SIGINT in it would only skip the graceful stop. A
    cancelled CI job sends SIGINT, then SIGTERM seconds later. A second
    Ctrl-C still goes straight to asyncio, so a person can insist.
    """
    global _stopping_on
    if _stopping_on is not None:
        return
    if _sigint_taken():
        _stopping_on = signal.SIGINT
        return
    _stopping_on = signum
    signal.raise_signal(signal.SIGINT)


@contextlib.contextmanager
def interrupt_on_termination_signals() -> Iterator[None]:
    """Stop a run on SIGTERM or SIGHUP the way Ctrl-C stops it.

    A signal that is already ignored (SIGHUP under ``nohup``) or already
    handled by an embedding application is left alone. SIGINT itself is
    re-enabled if it was inherited ignored, as it is for a background job
    started by a non-interactive shell: the translation needs it, and so does
    asyncio.run(), which installs its cancelling handler only over the default.
    """
    global _stopping_on
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    previous: dict[int, signal.Handlers] = {}
    if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
        previous[signal.SIGINT] = signal.SIG_IGN
        signal.signal(signal.SIGINT, signal.default_int_handler)
    for sig in TERMINATION_SIGNALS:
        if signal.getsignal(sig) is signal.SIG_DFL:
            previous[sig] = signal.SIG_DFL
            signal.signal(sig, _interrupt)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        _stopping_on = None


@contextlib.contextmanager
def ignoring_termination_signals() -> Iterator[None]:
    """Hold off SIGTERM and SIGHUP while an interrupted run writes its results.

    A cancelled CI job is sent SIGINT, then SIGTERM seconds later, then
    SIGKILL. The first stops the tests; reporting what had finished takes a
    moment, and the second would otherwise cut that short and throw the
    results away. SIGINT still works, so a person can insist with Ctrl-C.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in TERMINATION_SIGNALS}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def tool_version(
    command: str | Sequence[str], *, timeout: float = TOOL_CHECK_TIMEOUT
) -> str | None:
    """What ``command --version`` prints, if it runs and succeeds.

    Every failure means "not usable", never an exception: this check exists
    to turn a missing tool into a friendly message, so raising out of it
    defeats its only purpose.

    That means all of ``OSError``, not just ``FileNotFoundError``: a tool can
    be present and unusable -- a `uv` without its execute bit raises
    ``PermissionError``, and a bad ``PATH`` component raises
    ``NotADirectoryError``. (``execvp`` skips a ``PATH`` entry that fails
    with EACCES and keeps searching, so this surfaces only when the unusable
    copy is the only one on ``PATH`` -- a broken install or a shim that lost
    its ``+x`` bit.)

    Args:
        command: The executable to look for, or the argv that runs it (e.g.
            ``[sys.executable, "-P", "-m", "coverage"]``)
        timeout: Seconds to wait for it to report its version

    Returns:
        Its stdout if the tool ran and exited 0, else None
    """
    argv = [command] if isinstance(command, str) else list(command)
    try:
        proc = subprocess.Popen(
            [*argv, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # Its own process group, for the same reason the executor spawns
            # one: `subprocess.run(timeout=...)` kills the direct child only,
            # and anything a hanging shim forked would outlive the check.
            start_new_session=START_NEW_SESSION,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    try:
        stdout, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # A tool that hangs on --version -- a stale network mount, a shim
        # waiting on something -- is not usable, and must not hang the run
        # before it starts. Take its whole tree with it.
        terminate_process_group(proc)
        # communicate() that timed out has reaped nothing and closed nothing,
        # so this one collects the child and the pipes we opened. With the
        # tree gone it returns at once; it is bounded anyway, in case
        # something escaped the group still holding the write ends.
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            proc.communicate(timeout=TERMINATE_GRACE_PERIOD)
        return None
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return stdout.decode(errors="replace")


@functools.cache
def testudos_version() -> str:
    """The installed testudos' version, or "unknown" when it is not installed.

    Read once per process: a workspace's dry-run document records it for
    every package, and each read parses the distribution's metadata.
    """
    try:
        return distribution_version("testudos")
    except PackageNotFoundError:
        return "unknown"


UV_VERSION = re.compile(r"\buv (\S+)")


@functools.cache
def uv_version_output() -> str | None:
    """What ``uv --version`` prints, or None when uv will not run.

    Asked once per process: the pre-flight check reads it, and so does every
    document and summary that records which uv produced a result -- including
    the ones written while an interrupted or crashed run reports.
    """
    return tool_version("uv")


def parse_uv_version(printed: str | None) -> str | None:
    """The version in ``uv --version`` output -- "0.11.32" -- else its first line.

    None when there is nothing to read: no uv, or a wrapper that printed its
    version anywhere but stdout.
    """
    if printed is None:
        return None
    match = UV_VERSION.search(printed)
    if match:
        return match.group(1)
    lines = printed.strip().splitlines()
    return lines[0] if lines else None


def uv_version() -> str | None:
    """The version of the uv on PATH, as recorded with a run's results."""
    return parse_uv_version(uv_version_output())
