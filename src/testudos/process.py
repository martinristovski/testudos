"""Running one subprocess to completion, or until its timeout.

Every command testudos starts that runs project code goes through here: a
version's setup and tests, and coverage's commands on the host -- reading the
project's config, combine, each report. The process leads its own group
and is signalled as a group, because ``uv run`` forks the interpreter that
runs the suite; what it prints is kept, in bounded buffers that survive the
cancellation a timeout performs, or goes straight to the terminal.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from testudos.tools import (
    START_NEW_SESSION,
    TERMINATE_GRACE_PERIOD,
    first_signal,
    group_alive,
    group_of,
    signal_group,
)


async def _terminate_pending_creation(
    creation: asyncio.Future[asyncio.subprocess.Process],
) -> None:
    """Kill a child whose creation outlived the cancellation that stopped us.

    Reached only when a cancellation lands between the fork and asyncio
    handing back the transport. The child is already running, so letting the
    creation finish is the only way to get a handle to kill it.

    Bounded like every other wait on this path: if the creation cannot be
    collected in time, returning beats hanging the cancellation forever.
    """
    with contextlib.suppress(Exception):
        proc = await asyncio.wait_for(asyncio.shield(creation), timeout=TERMINATE_GRACE_PERIOD)
        await _terminate_process_group_async(proc, interrupted=True)


async def _kill_after(pgid: int | None, budget: float, running: Callable[[], bool]) -> None:
    """Wait while ``running()`` holds, at most ``budget`` seconds, then SIGKILL the group.

    The SIGKILL is in a ``finally``, so a cancellation landing in the wait
    cannot skip it, and follows a check that the group is still there: once
    its last member is gone the id may belong to an unrelated process.
    """
    end = time.monotonic() + budget
    try:
        while running() and time.monotonic() < end:
            await asyncio.sleep(_POLL_INTERVAL)
    finally:
        if pgid is not None and group_alive(pgid):
            signal_group(pgid, signal.SIGKILL)


async def _terminate_process_group_async(
    proc: asyncio.subprocess.Process,
    *,
    interrupted: bool = False,
    deadline: float | None = None,
) -> None:
    """Stop a process and its group: the first signal, then SIGKILL.

    The group, not just uv, gets :data:`TERMINATE_GRACE_PERIOD` (less near the
    run's ``deadline``) to exit: on an interrupt the suite's workers and
    fixtures are still tearing down, writing coverage data, after uv has
    gone. uv's exit is read from ``returncode`` and the group's from
    :func:`group_alive`, never from ``proc.wait()``, which on some Python
    versions also waits for the pipes, and a process outside the group can
    hold those indefinitely.
    """
    pgid = group_of(proc.pid)
    if pgid is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    else:
        signal_group(pgid, first_signal(interrupted))

    def running() -> bool:
        return proc.returncode is None or (pgid is not None and group_alive(pgid))

    # A cancellation arriving in the wait propagates -- an interrupt during a
    # timeout's stop still ends the run -- and _kill_after's SIGKILL is in a
    # finally, so it cannot skip that.
    await _kill_after(pgid, _budget(TERMINATE_GRACE_PERIOD, deadline), running)


@dataclass
class _Outcome:
    """How one subprocess -- a setup, a test run, a coverage command -- ended."""

    returncode: int
    stdout: str | None
    stderr: str | None
    duration: float
    timed_out: bool = False
    # The program itself was not found: no uv on PATH.
    missing: bool = False
    # The directory it was to run in does not exist -- removed during the run,
    # or never there -- so nothing started.
    no_directory: Path | None = None
    # Processes the run started were still running after uv exited, and were
    # stopped.
    stray: bool = False

    def unstarted(self, missing: str) -> str | None:
        """Why nothing started, if it did not: ``missing`` when the program was not found."""
        if self.missing:
            return missing
        if self.no_directory is not None:
            return missing_directory_message(self.no_directory)
        return None


def missing_directory_message(directory: Path) -> str:
    """What to report for a command that could not start in ``directory``."""
    if directory.exists():
        return f"The path to run in is not a directory: {directory}"
    return f"The directory to run in does not exist: {directory}"


# How long the pipes may stay open after uv has exited before testudos stops
# what is holding them. `uv run` waits for the command it runs, so once it has
# exited the tests are over: anything still holding the output open is a
# process the suite started and never stopped -- a server, a worker -- and
# waiting for it would turn a finished run into a timeout.
LEFTOVER_GRACE = 2.0

# How often a wait checks whether uv has exited while the pipes stay open.
_POLL_INTERVAL = 0.1


def _budget(wanted: float, deadline: float | None) -> float:
    """``wanted`` seconds, or what is left before the run's deadline if that is less.

    Stopping what a suite left behind happens after its timeout has stopped
    counting, so the deadline is what keeps it inside the run's time.
    """
    if deadline is None:
        return wanted
    return max(0.0, min(wanted, deadline - time.monotonic()))


async def _stop_leftovers_async(pgid: int | None, deadline: float | None = None) -> bool:
    """Stop whatever is left in a finished run's process group.

    SIGTERM first, so a server can shut down, then SIGKILL. The wait is
    bounded: a group can hold zombies nobody reaps, which still count.

    uv has been reaped by now, so the group id stays allocated only while a
    member is alive; once the last one is gone the kernel may hand the id to an
    unrelated process. Each signal therefore follows a check that the group is
    still there, which leaves the gap between the two, not the wait.

    Returns:
        Whether anything was left
    """
    if pgid is None or not group_alive(pgid):
        return False
    signal_group(pgid, signal.SIGTERM)
    await _kill_after(pgid, _budget(TERMINATE_GRACE_PERIOD, deadline), lambda: group_alive(pgid))
    return True


# How much of a pipe to take per read. Large enough that a chatty suite does
# not turn into thousands of wakeups, small enough that a partial read still
# lands promptly in the buffer a timeout will report from.
_READ_CHUNK = 65536

# How much of one captured stream is kept. Results are held for the whole run
# and serialised into the JSON payload, and concurrency multiplies them -- a
# workspace of twenty packages on four versions holds eighty -- so capture is
# bounded. A head and a tail is what a reader wants anyway: the first failure,
# and how it ended.
CAPTURE_HEAD_BYTES = 512 * 1024

CAPTURE_TAIL_BYTES = 512 * 1024

# Written in place of what was dropped, so the text says so rather than
# silently lying about what the suite printed. The prefix is stable: it is
# how a result reports that it was truncated.
ELISION_PREFIX = "\n... [testudos elided "


def _elision(dropped: int) -> str:
    """The marker that stands in for the bytes that were dropped."""
    return f"{ELISION_PREFIX}{dropped} bytes] ...\n"


class CappedBuffer:
    """A bytes accumulator that keeps a head and a tail, and counts the rest.

    Unbounded capture is a plausible OOM: a runaway loop printing to stdout,
    or a test dumping a large fixture on failure, is retained in full for the
    whole run. This keeps the two ends that carry the diagnosis and drops the
    middle, so the memory a run can hold is bounded by the number of streams
    rather than by what the suite decided to print.
    """

    def __init__(
        self, head_limit: int = CAPTURE_HEAD_BYTES, tail_limit: int = CAPTURE_TAIL_BYTES
    ) -> None:
        self._head = bytearray()
        self._tail = bytearray()
        self._head_limit = head_limit
        self._tail_limit = tail_limit
        self.dropped = 0

    def extend(self, chunk: bytes) -> None:
        """Take another chunk, keeping the ends and counting what falls out."""
        room = self._head_limit - len(self._head)
        if room > 0:
            self._head.extend(chunk[:room])
            chunk = chunk[room:]
        if not chunk:
            return

        self._tail.extend(chunk)
        overflow = len(self._tail) - self._tail_limit
        if overflow > 0:
            del self._tail[:overflow]
            self.dropped += overflow

    def __len__(self) -> int:
        return len(self._head) + len(self._tail)

    @property
    def truncated(self) -> bool:
        """Whether anything was dropped."""
        return self.dropped > 0

    def text(self) -> str | None:
        """The captured text, or None if nothing was written to the stream.

        ``errors="replace"`` because a timeout can cut the stream
        mid-character, and because a suite's output is not guaranteed to be
        UTF-8 at all. Output kept whole is decoded as one, so a character
        across the head's limit survives; only an elision cuts one.
        """
        if not len(self):
            return None
        if not self.truncated:
            return (self._head + self._tail).decode(errors="replace")
        head = self._head.decode(errors="replace")
        tail = self._tail.decode(errors="replace")
        return head + _elision(self.dropped) + tail


async def _drain(stream: asyncio.StreamReader | None, buf: CappedBuffer) -> None:
    """Read one pipe to EOF, accumulating into a buffer the caller owns."""
    if stream is None:
        return
    while chunk := await stream.read(_READ_CHUNK):
        buf.extend(chunk)


@contextlib.contextmanager
def _reading(
    proc: asyncio.subprocess.Process, out: CappedBuffer, err: CappedBuffer
) -> Iterator[set[asyncio.Task[None]]]:
    """Read both pipes into the buffers, each in a task of its own, for the block.

    What is still reading when the block ends is cancelled, keeping what it
    had already taken in the buffers. Separate tasks rather than a gather:
    asyncio never reports a cancelled task, while a cancelled gather holds a
    CancelledError it reports on stderr as never retrieved unless read.
    """
    reads = {
        asyncio.create_task(_drain(proc.stdout, out)),
        asyncio.create_task(_drain(proc.stderr, err)),
    }
    try:
        yield reads
    finally:
        for read in reads:
            read.cancel()


async def _read_to_eof(reads: set[asyncio.Task[None]], timeout: float | None) -> bool:
    """Wait at most ``timeout`` seconds for every pipe to reach EOF; whether all did.

    A read that failed raises its error here, at once.
    """
    done, pending = await asyncio.wait(reads, timeout=timeout, return_when=asyncio.FIRST_EXCEPTION)
    # Every failure is read, so none is left for asyncio to report as unread.
    errors = [error for error in (read.exception() for read in done) if error is not None]
    if errors:
        raise errors[0]
    return not pending


async def _communicate_into(
    proc: asyncio.subprocess.Process,
    out: CappedBuffer,
    err: CappedBuffer,
    timeout: float | None = None,
    deadline: float | None = None,
) -> tuple[bool, float]:
    """``proc.communicate()``, but the bytes survive cancellation.

    ``communicate()`` accumulates each pipe into a list local to the call, so
    cancelling it -- which is exactly what a timeout does -- throws away
    everything read so far, and the bytes are gone from the StreamReader too:
    a second ``communicate()`` on the killed process returns nothing. Reading
    into buffers owned by the caller is what makes the output printed before a
    timeout still reportable.

    It ends when uv does, not when the pipes do: a process the suite left
    running holds them open after the tests are over, so once uv has exited
    and they have stayed open for :data:`LEFTOVER_GRACE`, what is left of the
    group is stopped. ``proc.wait()`` waits for the pipes too, so uv's exit is
    read from ``returncode``, which is set as soon as the child is reaped.

    With output not captured there are no pipes to read: this waits for uv
    to exit, under the same timeout, and stops what it left in its group.

    Raises:
        TimeoutError: When ``timeout`` passes with uv still running
        OSError: When reading a pipe fails, with uv perhaps still running

    Returns:
        Whether anything was left running, and when the run ended
        (``time.monotonic()``): uv's exit, not the end of the cleanup
    """
    pgid = group_of(proc.pid)
    end = None if timeout is None else time.monotonic() + timeout
    exited_at: float | None = None
    grace = LEFTOVER_GRACE
    # On a timeout, the caller reads what is left once the tree is gone.
    with _reading(proc, out, err) as reads:
        while True:
            finished = await _read_to_eof(reads, _POLL_INTERVAL)
            now = time.monotonic()
            if finished:
                # uv may close its output a moment before it exits. A run that
                # has already exited is never a timeout, whatever the clock
                # says by the time this looks.
                if proc.returncode is None:
                    if end is not None and now >= end:
                        raise TimeoutError
                    await asyncio.wait_for(proc.wait(), timeout=None if end is None else end - now)
                ended = time.monotonic()
                return await _stop_leftovers_async(pgid, deadline), ended
            if proc.returncode is None:
                if end is not None and now >= end:
                    raise TimeoutError
                continue
            if exited_at is None:
                exited_at, grace = now, _budget(LEFTOVER_GRACE, deadline)
            if now - exited_at < grace:
                continue
            await _stop_leftovers_async(pgid, deadline)
            # A process outside the group can still hold the pipes: keep what
            # was read and give up on the rest.
            await _read_to_eof(reads, _budget(TERMINATE_GRACE_PERIOD, deadline))
            return True, exited_at


async def _run_process_async(
    cmd: list[str],
    cwd: Path,
    timeout: float | None,
    *,
    capture: bool = True,
    env: dict[str, str] | None = None,
    deadline: float | None = None,
) -> _Outcome:
    """Run one command to completion, or until its timeout.

    A version's setup and test run, and coverage's host commands, all go
    through here, so they stop the same way: as a process group, with
    whatever was printed kept.
    ``capture`` off sends the output to the terminal instead -- one version
    at a time, streamed as it runs -- and the result carries none.
    ``deadline`` (``time.monotonic()``) bounds stopping what the run left
    behind, which happens after ``timeout`` has stopped counting.
    """
    # monotonic, not wall clock: an NTP step during a long run would turn a
    # duration negative or inflate it. Nothing reads these as timestamps.
    start_time = time.monotonic()
    pipe = asyncio.subprocess.PIPE if capture else None
    stdout_buf, stderr_buf = CappedBuffer(), CappedBuffer()
    # Kept as a future rather than awaited directly: asyncio forks the child
    # well before it hands the transport back, so a cancellation in that
    # window would leave `proc` unbound and the child unkillable. Shielding
    # keeps the creation alive so the cancellation path can still find what
    # it made.
    creation = asyncio.ensure_future(
        asyncio.create_subprocess_exec(
            *cmd,
            stdout=pipe,
            stderr=pipe,
            cwd=cwd,
            env=env,
            start_new_session=START_NEW_SESSION,
        )
    )
    try:
        proc = await asyncio.shield(creation)
    except asyncio.CancelledError:
        await _terminate_pending_creation(creation)
        raise
    except (FileNotFoundError, NotADirectoryError) as e:
        # The child names what it could not find: the program when exec
        # fails, the directory when changing into it does. NotADirectoryError
        # is the same failure with a file in the way. A spawner that names
        # neither leaves the directory to tell them apart.
        unnamed = e.filename is None
        if e.filename == cwd or (unnamed and not cwd.is_dir()):
            return _Outcome(-1, None, None, time.monotonic() - start_time, no_directory=cwd)
        if e.filename == cmd[0] or unnamed:
            return _Outcome(-1, None, None, time.monotonic() - start_time, missing=True)
        raise
    try:
        stray, ended = await _communicate_into(proc, stdout_buf, stderr_buf, timeout, deadline)
    except TimeoutError:
        # Take down the whole tree, not just `uv`: a surviving grandchild
        # holds the pipes open, and waiting on the transport would then never
        # return.
        duration = time.monotonic() - start_time
        await _terminate_process_group_async(proc, deadline=deadline)
        # The buffers are ours, so cancelling the read above did not take
        # what the suite had already printed with it: a cancelled ``read(n)``
        # leaves the reader's buffer intact. Now that the tree is gone the
        # pipes are at EOF, so this picks up the last chunk it managed to
        # write, and returns at once rather than blocking. Bounded anyway,
        # like every wait on this path. It is usually the only clue to where
        # the suite hung.
        # CancelledError is not suppressed: the tree is already dead, so a
        # Ctrl-C landing here should end the run rather than be swallowed
        # into a timeout result.
        with _reading(proc, stdout_buf, stderr_buf) as reads:
            await _read_to_eof(reads, _budget(TERMINATE_GRACE_PERIOD, deadline))
        return _Outcome(-1, stdout_buf.text(), stderr_buf.text(), duration, timed_out=True)
    except asyncio.CancelledError:
        # Ctrl-C, or a sibling package failing the gather. The child leads its
        # own session, so nothing else will stop it.
        await _terminate_process_group_async(proc, interrupted=True, deadline=deadline)
        raise
    except Exception:
        # Anything else -- a pipe that failed to read -- is the caller's to
        # report, but the tree is stopped first, as on every other way out.
        await _terminate_process_group_async(proc, deadline=deadline)
        raise

    return _Outcome(
        proc.returncode or 0,
        stdout_buf.text(),
        stderr_buf.text(),
        ended - start_time,
        stray=stray,
    )
