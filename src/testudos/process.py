"""Running one subprocess to completion, or until its timeout.

Every setup and test run goes through here, synchronously or awaited. The
process leads its own group and is signalled as a group, because ``uv run``
forks the interpreter that runs the suite; what it prints is kept, in bounded
buffers that survive the cancellation a timeout performs.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from testudos.tools import (
    START_NEW_SESSION,
    TERMINATE_GRACE_PERIOD,
    deferring_interrupts,
    first_signal,
    group_alive,
    group_of,
    signal_group,
)
from testudos.tools import (
    terminate_process_group as _terminate_process_group,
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


async def _terminate_process_group_async(
    proc: asyncio.subprocess.Process, *, interrupted: bool = False
) -> None:
    """Async counterpart of :func:`_terminate_process_group`.

    Every wait here is bounded: a grandchild that survives holding the pipes
    can otherwise block ``await proc.wait()`` forever.
    """
    pgid = group_of(proc.pid)
    if pgid is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    else:
        signal_group(pgid, first_signal(interrupted))

    try:
        # CancelledError is suppressed too: this runs while the task is being
        # cancelled, and a second cancellation must not skip the SIGKILL.
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(proc.wait(), timeout=TERMINATE_GRACE_PERIOD)
    finally:
        if pgid is not None:
            signal_group(pgid, signal.SIGKILL)


@dataclass
class _Outcome:
    """How one subprocess -- a setup or a test run -- ended."""

    returncode: int
    stdout: str | None
    stderr: str | None
    duration: float
    timed_out: bool = False
    # The program itself was not found: no uv on PATH.
    missing: bool = False
    # Processes the run started were still running after uv exited, and were
    # stopped.
    stray: bool = False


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


def _stop_leftovers(pgid: int | None, deadline: float | None = None) -> bool:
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
    end = time.monotonic() + _budget(TERMINATE_GRACE_PERIOD, deadline)
    while time.monotonic() < end and group_alive(pgid):
        time.sleep(_POLL_INTERVAL)
    if group_alive(pgid):
        signal_group(pgid, signal.SIGKILL)
    return True


async def _stop_leftovers_async(pgid: int | None, deadline: float | None = None) -> bool:
    """:func:`_stop_leftovers`, without blocking the event loop."""
    if pgid is None or not group_alive(pgid):
        return False
    signal_group(pgid, signal.SIGTERM)
    end = time.monotonic() + _budget(TERMINATE_GRACE_PERIOD, deadline)
    while time.monotonic() < end and group_alive(pgid):
        await asyncio.sleep(_POLL_INTERVAL)
    if group_alive(pgid):
        signal_group(pgid, signal.SIGKILL)
    return True


def _communicate(
    proc: subprocess.Popen[bytes], timeout: float | None, deadline: float | None = None
) -> tuple[bytes | None, bytes | None, bool, float]:
    """``proc.communicate(timeout)``, finished by uv's exit rather than the pipes'.

    ``communicate()`` waits for end-of-file on both pipes, which a process the
    suite left running holds open after uv and the tests have exited. This
    waits in short slices instead; once uv has exited and the pipes have
    stayed open for :data:`LEFTOVER_GRACE` (less, near the run's
    ``deadline``), what is left of the group is stopped and the output read to
    its end. Retrying ``communicate()`` after its own timeout loses nothing it
    has read.

    Raises:
        subprocess.TimeoutExpired: When ``timeout`` passes with uv still running

    Returns:
        stdout, stderr, whether anything was left running, and when the run
        ended (``time.monotonic()``): uv's exit, not the end of the cleanup
    """
    pgid = group_of(proc.pid)
    end = None if timeout is None else time.monotonic() + timeout
    exited_at: float | None = None
    grace = LEFTOVER_GRACE
    while True:
        wait = (
            _POLL_INTERVAL if end is None else max(min(_POLL_INTERVAL, end - time.monotonic()), 0)
        )
        try:
            out, err = proc.communicate(timeout=wait)
        except subprocess.TimeoutExpired:
            now = time.monotonic()
            if proc.poll() is None:
                if end is not None and now >= end:
                    raise
                continue
            if exited_at is None:
                exited_at, grace = now, _budget(LEFTOVER_GRACE, deadline)
            if now - exited_at < grace:
                continue
            _stop_leftovers(pgid, deadline)
            # A process outside the group -- a double fork, start_new_session
            # -- can still hold the pipes. Keep what was read and give up.
            try:
                out, err = proc.communicate(timeout=_budget(TERMINATE_GRACE_PERIOD, deadline))
            except subprocess.TimeoutExpired as drain_timeout:
                out, err = drain_timeout.output or b"", drain_timeout.stderr or b""
            return out, err, True, exited_at
        ended = time.monotonic()
        return out, err, _stop_leftovers(pgid, deadline), ended


def _run_process(
    cmd: list[str],
    cwd: Path,
    timeout: float | None,
    *,
    capture: bool,
    env: dict[str, str] | None = None,
    deadline: float | None = None,
) -> _Outcome:
    """Run one command to completion, or until its timeout.

    The setup and the test run of a version both go through here, so they
    stop the same way: as a process group, with whatever was printed kept.
    ``deadline`` (``time.monotonic()``) bounds stopping what the run left
    behind, which happens after ``timeout`` has stopped counting.
    """
    # monotonic, not wall clock: an NTP step during a long run would turn a
    # duration negative or inflate it. Nothing reads these as timestamps.
    start_time = time.monotonic()
    pipe = subprocess.PIPE if capture else None

    # Popen rather than subprocess.run: run() kills only the direct child on
    # timeout, which leaves the test process orphaned and still writing to the
    # project (and, on Windows, still holding the pipes run() then waits on).
    #
    # Bytes rather than text=True: text mode decodes with errors="strict",
    # and one undecodable byte -- a check mark in a plugin's summary under
    # LC_ALL=C -- would raise out of communicate() and end the whole run.
    # _decoded() replaces such bytes, as the async path does, and keeps
    # pytest's \r progress rewrites intact, so captured text is the same
    # with or without --parallel.
    #
    # The spawn is inside the try, and holds an interrupt back until `proc` is
    # bound: Popen() forks before it returns, and a KeyboardInterrupt raised in
    # that window would leave a child leading its own session with no handle
    # to stop it by.
    proc: subprocess.Popen[bytes] | None = None
    try:
        with deferring_interrupts():
            proc = subprocess.Popen(
                cmd,
                stdout=pipe,
                stderr=pipe,
                cwd=cwd,
                env=env,
                start_new_session=START_NEW_SESSION,
            )
        out_bytes, err_bytes, stray, ended = _communicate(proc, timeout, deadline)
    except FileNotFoundError:
        return _Outcome(-1, None, None, time.monotonic() - start_time, missing=True)
    except subprocess.TimeoutExpired:
        assert proc is not None  # only communicate() times out
        # Measured before termination: the grace period is time spent stopping
        # the run, not running it, and reporting 310s against a 300s timeout
        # reads as a contradiction in the results table.
        duration = time.monotonic() - start_time
        _terminate_process_group(proc)
        # With the tree gone the pipes are usually closed, so this drains
        # whatever the suite managed to print before it was stopped -- usually
        # the only clue to where it hung.
        #
        # "Usually": a suite that left a process outside the group -- a
        # double-forking daemon, a fixture using start_new_session -- still
        # holds the inherited write ends, so this drain can time out in turn.
        # TimeoutExpired carries every byte read before it gave up, so the
        # output is read off the exception.
        try:
            out_bytes, err_bytes = proc.communicate(timeout=TERMINATE_GRACE_PERIOD)
        except subprocess.TimeoutExpired as drain_timeout:
            out_bytes = drain_timeout.output or b""
            err_bytes = drain_timeout.stderr or b""
        return _Outcome(-1, _decoded(out_bytes), _decoded(err_bytes), duration, timed_out=True)
    except KeyboardInterrupt:
        # The child leads its own session, so Ctrl-C at the terminal does not
        # reach it. Forward the interrupt to the tree, so the suite shuts
        # itself down as it would on Ctrl-C.
        if proc is not None:
            _terminate_process_group(proc, interrupted=True)
        raise

    return _Outcome(
        proc.returncode,
        _decoded(out_bytes),
        _decoded(err_bytes),
        ended - start_time,
        stray=stray,
    )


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
        UTF-8 at all.
        """
        if not len(self):
            return None
        head = self._head.decode(errors="replace")
        tail = self._tail.decode(errors="replace")
        if not self.truncated:
            return head + tail
        return head + _elision(self.dropped) + tail


async def _drain(stream: asyncio.StreamReader | None, buf: CappedBuffer) -> None:
    """Read one pipe to EOF, accumulating into a buffer the caller owns."""
    if stream is None:
        return
    while chunk := await stream.read(_READ_CHUNK):
        buf.extend(chunk)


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
    timeout still reportable, matching the sequential path.

    It ends when uv does, not when the pipes do: a process the suite left
    running holds them open after the tests are over, so once uv has exited
    and they have stayed open for :data:`LEFTOVER_GRACE`, what is left of the
    group is stopped (see :func:`_communicate`). ``proc.wait()`` waits for the
    pipes too, so uv's exit is read from ``returncode``, which is set as soon
    as the child is reaped.

    Raises:
        TimeoutError: When ``timeout`` passes with uv still running

    Returns:
        Whether anything was left running, and when the run ended
        (``time.monotonic()``): uv's exit, not the end of the cleanup
    """
    pgid = group_of(proc.pid)
    end = None if timeout is None else time.monotonic() + timeout
    reading = asyncio.ensure_future(
        asyncio.gather(_drain(proc.stdout, out), _drain(proc.stderr, err))
    )
    exited_at: float | None = None
    grace = LEFTOVER_GRACE
    try:
        while True:
            await asyncio.wait({reading}, timeout=_POLL_INTERVAL)
            now = time.monotonic()
            if reading.done():
                reading.result()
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
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.shield(reading), timeout=_budget(TERMINATE_GRACE_PERIOD, deadline)
                )
            return True, exited_at
    finally:
        # A cancelled read leaves what it had already taken in the buffers,
        # and the timeout path drains the rest itself.
        reading.cancel()


def _decoded(buf: bytes | bytearray | None) -> str | None:
    """Text for a captured pipe, or None if nothing was written to it.

    Capped the same way the async path caps as it reads: ``communicate()``
    has already buffered the whole stream by the time this is called, but
    what the result *retains* -- and serialises into the JSON payload -- is
    bounded either way.

    ``errors="replace"`` because a timeout can cut the stream mid-character,
    and because a suite's output is not guaranteed to be UTF-8 at all -- under
    ``LC_ALL=C`` any non-ASCII byte pytest prints would otherwise raise. A
    diagnostic with a replacement character in it is worth more than a run
    that dies with UnicodeDecodeError and loses the versions that passed.

    Both executor paths decode through here, so the captured text does not
    depend on which one ran.
    """
    if not buf:
        return None
    capped = CappedBuffer()
    capped.extend(bytes(buf))
    return capped.text()


async def _run_process_async(
    cmd: list[str],
    cwd: Path,
    timeout: float | None,
    *,
    env: dict[str, str] | None = None,
    deadline: float | None = None,
) -> _Outcome:
    """:func:`_run_process`, awaited, with output always captured."""
    # monotonic, not wall clock: see _run_process.
    start_time = time.monotonic()
    stdout_buf, stderr_buf = CappedBuffer(), CappedBuffer()
    try:
        # Kept as a future rather than awaited directly: asyncio forks the
        # child well before it hands the transport back, so a cancellation in
        # that window would leave `proc` unbound and the child unkillable.
        # Shielding keeps the creation alive so the cancellation path can
        # still find what it made.
        creation = asyncio.ensure_future(
            asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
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
        try:
            stray, ended = await _communicate_into(proc, stdout_buf, stderr_buf, timeout, deadline)
        except TimeoutError:
            # Take down the whole tree, not just `uv`: a surviving grandchild
            # holds the pipes open, and waiting on the transport would then
            # never return.
            duration = time.monotonic() - start_time
            await _terminate_process_group_async(proc)
            # The buffers are ours, so cancelling the read above did not take
            # what the suite had already printed with it: a cancelled
            # ``read(n)`` leaves the reader's buffer intact. Now that the tree
            # is gone the pipes are at EOF, so this picks up the last chunk it
            # managed to write, and returns at once rather than blocking.
            # Bounded anyway, like every wait on this path. It is usually the
            # only clue to where the suite hung.
            # CancelledError is not suppressed: the tree is already dead, so a
            # Ctrl-C landing here should end the run rather than be swallowed
            # into a timeout result.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(
                        _drain(proc.stdout, stdout_buf), _drain(proc.stderr, stderr_buf)
                    ),
                    timeout=TERMINATE_GRACE_PERIOD,
                )
            return _Outcome(-1, stdout_buf.text(), stderr_buf.text(), duration, timed_out=True)
        except asyncio.CancelledError:
            # Ctrl-C, or a sibling package failing the gather. The child leads
            # its own session, so nothing else will stop it.
            await _terminate_process_group_async(proc, interrupted=True)
            raise
    except FileNotFoundError:
        return _Outcome(-1, None, None, time.monotonic() - start_time, missing=True)

    return _Outcome(
        proc.returncode or 0,
        stdout_buf.text(),
        stderr_buf.text(),
        ended - start_time,
        stray=stray,
    )
