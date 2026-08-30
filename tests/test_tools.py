"""Pre-flight tool checks must answer, never raise and never hang.

These exist to turn a missing `uv` or `coverage` into a friendly message, so
an exception out of one defeats its only purpose -- and they run before any
test has started, so a tool that hangs on `--version` hangs the whole run
with nothing to show for it.
"""

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from testudos.coverage import check_coverage_available
from testudos.executor import check_uv_available
from testudos.tools import TOOL_CHECK_TIMEOUT, tool_available

CHECKS = [
    pytest.param(check_uv_available, "testudos.tools.subprocess.run", id="uv"),
    pytest.param(check_coverage_available, "testudos.tools.subprocess.run", id="coverage"),
]


class TestToolAvailable:
    """The shared check both pre-flight functions are built on."""

    @patch("testudos.tools.subprocess.run")
    def test_a_working_tool_is_available(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0)

        assert tool_available("uv") is True

    @patch("testudos.tools.subprocess.run")
    def test_a_nonzero_exit_is_not_available(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1)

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
            subprocess.TimeoutExpired(cmd="uv", timeout=5.0),
        ],
    )
    @patch("testudos.tools.subprocess.run")
    def test_every_failure_answers_rather_than_raising(self, mock_run, failure):
        mock_run.side_effect = failure

        assert tool_available("uv") is False

    @patch("testudos.tools.subprocess.run")
    def test_a_timeout_is_passed(self, mock_run):
        """A tool that hangs must not hang the run before it starts."""
        mock_run.return_value = MagicMock(returncode=0)

        tool_available("uv")

        assert mock_run.call_args.kwargs["timeout"] == TOOL_CHECK_TIMEOUT

    @patch("testudos.tools.subprocess.run")
    def test_the_tool_is_asked_for_its_version(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0)

        tool_available("coverage")

        assert mock_run.call_args.args[0] == ["coverage", "--version"]


class TestBothChecksShareTheBehaviour:
    """uv and coverage are looked up the same way and fail the same ways."""

    @pytest.mark.parametrize(("check", "target"), CHECKS)
    @pytest.mark.parametrize(
        "failure",
        [PermissionError("denied"), subprocess.TimeoutExpired(cmd="x", timeout=5.0)],
    )
    def test_an_unusable_tool_reads_as_unavailable(self, check, target, failure):
        with patch(target, side_effect=failure):
            assert check() is False

    @pytest.mark.parametrize(("check", "target"), CHECKS)
    def test_a_working_tool_reads_as_available(self, check, target):
        with patch(target, return_value=MagicMock(returncode=0)):
            assert check() is True
