"""How many CPUs this process may use, and what that number sizes.

The default ceiling on concurrent ``uv`` processes, and pytest-xdist's share
of the CPUs when several suites run at once. Both come from what this process
may really use -- affinity and cgroup quotas included -- not from the host.
"""

from __future__ import annotations

import os
from pathlib import Path

# Ceiling used when nothing else says how many uv processes a run may have in
# flight, and the machine will not say how many CPUs it has.
FALLBACK_MAX_CONCURRENCY = 4


def _cgroup_cpu_quota() -> int | None:
    """CPUs a cgroup v2 (or v1) quota allows this process, if one is set.

    A CPU limit imposed by a container runtime or a Kubernetes pod spec does
    not narrow the affinity mask, so neither ``os.process_cpu_count()`` nor
    ``sched_getaffinity`` can see it: on a pod limited to 2 CPUs of a 64-core
    node they both still say 64. The quota is readable, so it is read.

    Returns:
        The whole number of CPUs the quota allows (at least 1), or None when
        there is no quota, it is unlimited, or the files are unreadable.
    """
    # cgroup v2: "<quota> <period>", quota "max" when unlimited.
    try:
        quota_s, period_s = Path("/sys/fs/cgroup/cpu.max").read_text().split()[:2]
    except (OSError, ValueError, IndexError):
        pass
    else:
        if quota_s == "max":
            return None
        try:
            quota_v2, period_v2 = int(quota_s), int(period_s)
        except ValueError:
            return None
        if quota_v2 <= 0 or period_v2 <= 0:
            return None
        return max(1, int(quota_v2 / period_v2))

    # cgroup v1: the same pair, in two files; a negative quota is unlimited.
    try:
        quota = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read_text())
        period = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read_text())
    except (OSError, ValueError):
        return None
    if quota <= 0 or period <= 0:
        return None
    return max(1, int(quota / period))


def _usable_cpus() -> int | None:
    """How many CPUs this process may actually use.

    ``os.cpu_count()`` reports the host's logical CPUs and is blind to both
    affinity masks and cgroup quotas, so in a container pinned to 2 CPUs of a
    64-core node it says 64 -- and the ceiling that exists to prevent
    oversubscription is then sized from the wrong machine. Each source below
    sees something the ones after it cannot.
    """
    counts: list[int] = []

    # Affinity, from the most informed source this interpreter has. Each may
    # come back empty -- process_cpu_count() is 3.13+ and may return None,
    # sched_getaffinity is Linux-only -- so they are tried in order rather
    # than assumed.
    affinity: int | None = None
    process_cpu_count = getattr(os, "process_cpu_count", None)
    if process_cpu_count is not None:
        affinity = process_cpu_count()
    if affinity is None and hasattr(os, "sched_getaffinity"):
        affinity = len(os.sched_getaffinity(0))
    if affinity is None:
        affinity = os.cpu_count()
    if affinity:
        counts.append(affinity)

    # A cgroup CPU limit does not narrow the affinity mask, so nothing above
    # can see it; equally, a quota knows nothing about pinning. Whichever is
    # tighter is the one this process actually has.
    quota = _cgroup_cpu_quota()
    if quota is not None:
        counts.append(quota)

    return min(counts) if counts else None


def default_max_concurrency() -> int:
    """How many concurrent ``uv`` processes a run gets by default.

    One per usable CPU. Each process resolves and builds an isolated
    environment, which is CPU- and IO-heavy enough that oversubscribing shows
    up as timeouts rather than as throughput -- so "usable" has to mean what
    this process may really use, not what the host happens to have.
    """
    return _usable_cpus() or FALLBACK_MAX_CONCURRENCY


def resolve_max_concurrency(*values: int | None) -> int:
    """Pick the first ceiling that was actually specified.

    Callers pass their sources in precedence order (CLI option, then
    configuration); the default applies when none of them said anything.
    Both the plan builder and the multi-package runner resolve through here,
    so what a dry-run prints is the ceiling that will be enforced.

    The result is at least 1, whatever a library caller passes:
    ``Semaphore(0)`` would admit nobody and hang the run, and a negative
    value would raise mid-run rather than at plan time.
    """
    for value in values:
        if value is not None:
            return max(1, value)
    return default_max_concurrency()


# The variable pytest-xdist reads for `-n auto` and `-n logical`.
XDIST_WORKERS_ENV = "PYTEST_XDIST_AUTO_NUM_WORKERS"


def xdist_workers(slots: int) -> int:
    """How many pytest-xdist workers each of ``slots`` concurrent suites gets.

    `-n auto` sizes the pool to every CPU, and testudos runs several suites at
    once, so four versions on four CPUs would run sixteen busy workers: slower,
    and timing-sensitive tests flake. The CPUs are shared out instead.
    """
    return max(1, (_usable_cpus() or FALLBACK_MAX_CONCURRENCY) // max(1, slots))
