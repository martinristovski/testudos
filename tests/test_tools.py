"""Pre-flight tool checks must answer, never raise and never hang.

These exist to turn a missing `uv` or `coverage` into a friendly message, so
an exception out of one defeats its only purpose -- and they run before any
test has started, so a tool that hangs on `--version` hangs the whole run
with nothing to show for it.
"""

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from testudos.coverage import check_coverage_available
from testudos.executor import check_uv_available
from testudos.tools import (
    START_NEW_SESSION,
    TOOL_CHECK_TIMEOUT,
    group_of,
    tool_available,
    tool_version,
)

CHECKS = [
    pytest.param(check_uv_available, id="uv"),
    pytest.param(check_coverage_available, id="coverage"),
]


def fake_proc(returncode: int = 0) -> MagicMock:
    """Stand in for a finished `command --version` process."""
    proc = MagicMock()
    proc.returncode = returncode
    proc.communicate.return_value = (b"", b"")
    return proc


class TestToolAvailable:
    """The shared check both pre-flight functions are built on."""

    @patch("testudos.tools.subprocess.Popen")
    def test_a_working_tool_is_available(self, mock_popen):
        mock_popen.return_value = fake_proc()

        assert tool_available("uv") is True

    @patch("testudos.tools.subprocess.Popen")
    def test_a_nonzero_exit_is_not_available(self, mock_popen):
        mock_popen.return_value = fake_proc(returncode=1)

        assert tool_available("uv") is False

    @pytest.mark.parametrize(
        "failure",
        [
            FileNotFoundError("not found"),
            # Present but unusable: a copy without its execute bit, and a
            # PATH component that is not a directory. Both are OSError, and
            # neither used to be caught.
            PermissionError("permission denied"),
            NotADirectoryError("not a directory"),
            OSError("something else"),
        ],
    )
    @patch("testudos.tools.subprocess.Popen")
    def test_a_tool_that_will_not_start_answers_rather_than_raising(self, mock_popen, failure):
        mock_popen.side_effect = failure

        assert tool_available("uv") is False

    @patch("testudos.tools.terminate_process_group")
    @patch("testudos.tools.subprocess.Popen")
    def test_a_hanging_tool_answers_rather_than_raising(self, mock_popen, mock_terminate):
        proc = fake_proc()
        proc.communicate.side_effect = subprocess.TimeoutExpired(cmd="uv", timeout=5.0)
        mock_popen.return_value = proc

        assert tool_available("uv") is False

    @patch("testudos.tools.terminate_process_group")
    @patch("testudos.tools.subprocess.Popen")
    def test_a_hanging_tool_takes_its_tree_with_it(self, mock_popen, mock_terminate):
        """`subprocess.run(timeout=...)` kills the direct child only, so
        anything a hanging shim forked outlived the check."""
        proc = fake_proc()
        proc.communicate.side_effect = subprocess.TimeoutExpired(cmd="uv", timeout=5.0)
        mock_popen.return_value = proc

        tool_available("uv")

        mock_terminate.assert_called_once_with(proc)

    @patch("testudos.tools.subprocess.Popen")
    def test_the_check_is_its_own_process_group(self, mock_popen):
        """Which is what makes the tree signallable at all."""
        mock_popen.return_value = fake_proc()

        tool_available("uv")

        assert mock_popen.call_args.kwargs["start_new_session"] is START_NEW_SESSION

    @patch("testudos.tools.subprocess.Popen")
    def test_a_timeout_is_passed(self, mock_popen):
        """A tool that hangs must not hang the run before it starts."""
        mock_popen.return_value = fake_proc()

        tool_available("uv")

        proc = mock_popen.return_value
        assert proc.communicate.call_args.kwargs["timeout"] == TOOL_CHECK_TIMEOUT

    @patch("testudos.tools.subprocess.Popen")
    def test_the_tool_is_asked_for_its_version(self, mock_popen):
        mock_popen.return_value = fake_proc()

        tool_available("coverage")

        assert mock_popen.call_args.args[0] == ["coverage", "--version"]


class TestToolVersion:
    """What `--version` printed, for a caller that needs more than yes or no."""

    @patch("testudos.tools.subprocess.Popen")
    def test_the_output_is_returned(self, mock_popen):
        proc = fake_proc()
        proc.communicate.return_value = (b"Coverage.py, version 7.13.0\n", b"")
        mock_popen.return_value = proc

        assert tool_version("coverage") == "Coverage.py, version 7.13.0\n"

    @patch("testudos.tools.subprocess.Popen")
    def test_a_failing_tool_has_none(self, mock_popen):
        mock_popen.return_value = fake_proc(returncode=1)

        assert tool_version("coverage") is None

    @patch("testudos.tools.subprocess.Popen", side_effect=FileNotFoundError())
    def test_a_missing_tool_has_none(self, _mock_popen):
        assert tool_version("coverage") is None

    @patch("testudos.tools.subprocess.Popen")
    def test_a_tool_can_be_an_argv(self, mock_popen):
        """`python -m coverage` is one tool, not a program named that."""
        mock_popen.return_value = fake_proc()

        tool_version(["/usr/bin/python3", "-P", "-m", "coverage"])

        assert mock_popen.call_args.args[0] == [
            "/usr/bin/python3",
            "-P",
            "-m",
            "coverage",
            "--version",
        ]


class TestBothChecksShareTheBehaviour:
    """uv and coverage are looked up the same way and fail the same ways."""

    @pytest.mark.parametrize("check", CHECKS)
    def test_a_tool_that_will_not_start_reads_as_unavailable(self, check):
        with patch("testudos.tools.subprocess.Popen", side_effect=PermissionError("denied")):
            assert check() is False

    @pytest.mark.parametrize("check", CHECKS)
    def test_a_hanging_tool_reads_as_unavailable(self, check):
        proc = fake_proc()
        proc.communicate.side_effect = subprocess.TimeoutExpired(cmd="x", timeout=5.0)

        with (
            patch("testudos.tools.subprocess.Popen", return_value=proc),
            patch("testudos.tools.terminate_process_group"),
        ):
            assert check() is False

    @pytest.mark.parametrize("check", CHECKS)
    def test_a_working_tool_reads_as_available(self, check):
        with patch("testudos.tools.subprocess.Popen", return_value=fake_proc()):
            assert check() is True


@pytest.mark.skipif(os.name != "posix", reason="process-group termination is POSIX-only")
class TestAHangingToolLeavesNothingBehind:
    """The check returned promptly; what it left running was the defect.

    Regression: `subprocess.run(timeout=...)` kills only the direct child, so
    anything a hanging shim forked -- the shape of a `uv` wrapper waiting on a
    stale network mount -- survived the check and the run.
    """

    def test_the_forked_child_does_not_outlive_the_check(self, tmp_path, monkeypatch):
        marker = tmp_path / "grandchild.log"
        bindir = tmp_path / "bin"
        bindir.mkdir()
        stub = bindir / "hangs"
        stub.write_text(
            "#!/bin/sh\n"
            f'( while true; do echo tick >> "{marker}"; sleep 0.05; done ) &\n'
            "sleep 600\n"
        )
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

        try:
            assert tool_available("hangs", timeout=1.0) is False

            # A process killed microseconds ago may still have a write in
            # flight, so the question is whether the marker stops growing.
            time.sleep(0.3)
            before = marker.stat().st_size if marker.exists() else 0
            time.sleep(0.5)
            after = marker.stat().st_size if marker.exists() else 0

            assert after == before, (
                f"the forked child outlived the check ({before} -> {after} bytes)"
            )
        finally:
            _kill_survivors(tmp_path)


def _kill_survivors(tmp_path) -> None:
    """Kill anything still referencing this test's tmp_path.

    The stub forks a process designed to outlive its parent, so a failed
    assertion would otherwise leak one that spins forever.
    """
    proc_fs = Path("/proc")
    if not proc_fs.is_dir():  # pragma: no cover - Linux-only best effort
        return
    for entry in proc_fs.iterdir():
        if not entry.name.isdigit():
            continue
        with contextlib.suppress(OSError):
            if str(tmp_path) in (entry / "cmdline").read_bytes().decode(errors="replace"):
                os.kill(int(entry.name), signal.SIGKILL)


class TestGroupOfOnlyNamesARealChild:
    """A pid that is not a real child's must never reach killpg.

    killpg(0) signals testudos' own group and killpg(1) init's; a test
    double's pid converts to 1, and cleanup now runs after every run.
    """

    @pytest.mark.parametrize("pid", [0, 1, -5])
    def test_reserved_pids(self, pid: int):
        assert group_of(pid) is None

    def test_a_test_double(self):
        assert group_of(MagicMock().pid) is None

    def test_our_own_group(self):
        assert group_of(os.getpgrp()) is None

    def test_a_child_pid(self):
        assert group_of(os.getpgrp() + 100_000) == os.getpgrp() + 100_000


class TestVersionsForTheRecord:
    def test_testudos_reads_its_metadata(self):
        from importlib.metadata import version

        from testudos.tools import testudos_version

        assert testudos_version() == version("testudos")

    @pytest.mark.parametrize(
        ("printed", "expected"),
        [
            ("uv 0.11.32 (x86_64-unknown-linux-gnu)\n", "0.11.32"),
            ("uv 0.13.6\n", "0.13.6"),
            ("a wrapper said this\n", "a wrapper said this"),
            # A wrapper that exits 0 having printed its version elsewhere.
            ("", None),
            (" \n", None),
            (None, None),
        ],
    )
    def test_uv_is_parsed(self, printed, expected):
        from testudos.tools import parse_uv_version

        assert parse_uv_version(printed) == expected

    def test_uv_is_asked_once(self, monkeypatch):
        from testudos import tools

        monkeypatch.undo()  # conftest's stub stands in for the cached function
        tools.uv_version_output.cache_clear()
        try:
            with patch("testudos.tools.tool_version", return_value="uv 0.9.1\n") as asked:
                first, second = tools.uv_version_output(), tools.uv_version_output()
        finally:
            tools.uv_version_output.cache_clear()

        assert first == second == "uv 0.9.1\n"
        assert asked.call_count == 1
