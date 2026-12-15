"""Tests for the single-package UI components in testudos.ui."""

import asyncio
import re
from io import StringIO

import pytest
from rich.console import Console

import testudos.ui as ui_module
from testudos.executor import Cause, Ending, TestResult, TestStatus
from testudos.python_version import version_sort_key
from testudos.ui import ParallelProgressDisplay, display_results, display_versions_table


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from text."""
    ansi_escape = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
    return ansi_escape.sub("", text)


def render_to_text(renderable: object) -> str:
    """Render a Rich renderable to plain text."""
    console = Console(file=StringIO(), width=100)
    console.print(renderable)
    return strip_ansi(console.file.getvalue())  # type: ignore[attr-defined]


def capture_console_output(func: object, *args: object, **kwargs: object) -> str:
    """Run a display function against a temporary console and capture its output."""
    original = ui_module.console
    buffer = StringIO()
    ui_module.console = Console(file=buffer, width=100)
    try:
        func(*args, **kwargs)  # type: ignore[operator]
    finally:
        ui_module.console = original
    return strip_ansi(buffer.getvalue())


class TestVersionSortKey:
    """Tests for the shared version sort key."""

    def test_orders_by_major_minor(self) -> None:
        assert sorted(["3.13", "3.9", "3.11"], key=version_sort_key) == ["3.9", "3.11", "3.13"]

    def test_prerelease_sorts_before_final(self) -> None:
        versions = ["3.14", "3.14rc1", "3.14a1", "3.14b2", "3.13"]
        assert sorted(versions, key=version_sort_key) == [
            "3.13",
            "3.14a1",
            "3.14b2",
            "3.14rc1",
            "3.14",
        ]

    def test_unparseable_sorts_last_without_raising(self) -> None:
        assert sorted(["nonsense", "3.11"], key=version_sort_key) == ["3.11", "nonsense"]


class TestParallelProgressDisplay:
    """Tests for ParallelProgressDisplay."""

    def test_renders_pending_rows(self) -> None:
        display = ParallelProgressDisplay(["3.11", "3.12"])
        text = render_to_text(display.render())
        assert "3.11" in text
        assert "Pending" in text

    def test_renders_status_transitions(self) -> None:
        display = ParallelProgressDisplay(["3.11", "3.12"])
        display.update("3.11", TestStatus.RUNNING, None)
        display.update(
            "3.12",
            TestStatus.PASSED,
            TestResult(version="3.12", ending=Ending.PASSED, return_code=0, duration=2.5),
        )
        text = render_to_text(display.render())
        assert "Running" in text
        assert "Passed" in text
        assert "2.5s" in text

    def test_renders_failure(self) -> None:
        display = ParallelProgressDisplay(["3.11"])
        display.update(
            "3.11",
            TestStatus.FAILED,
            TestResult(version="3.11", ending=Ending.FAILED, return_code=1, duration=1.0),
        )
        assert "Failed" in render_to_text(display.render())

    def test_renders_a_version_the_deadline_kept_from_starting(self) -> None:
        from testudos.executor import deadline_skipped

        display = ParallelProgressDisplay(["3.11"])
        display.update("3.11", TestStatus.FAILED, deadline_skipped("3.11"))

        assert "✗ Not started" in render_to_text(display.render())

    @pytest.mark.parametrize("version", ["3.14a1", "3.14b2", "3.14rc1", "3.14.0rc1"])
    def test_prerelease_versions_render(self, version: str) -> None:
        """Regression: pre-release versions used to raise ValueError while sorting."""
        display = ParallelProgressDisplay(["3.13", version])
        text = render_to_text(display.render())
        assert "3.13" in text

    def test_prerelease_sorted_after_stable_minor(self) -> None:
        display = ParallelProgressDisplay(["3.14rc1", "3.13"])
        text = render_to_text(display.render())
        assert text.index("3.13") < text.index("3.14rc1")


class TestDisplayResults:
    """Tests for display_results."""

    def test_summary_counts(self) -> None:
        results = {
            "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0, duration=1.0),
            "3.12": TestResult(version="3.12", ending=Ending.FAILED, return_code=1, duration=2.0),
        }
        text = capture_console_output(display_results, results)
        assert "PASSED" in text
        assert "FAILED" in text
        assert "1/2 passed" in text

    def test_the_deadline(self) -> None:
        """What the deadline ended says so rather than "exit code: -1", and a
        version it kept from starting counts as a failure, not a skip."""
        from testudos.executor import deadline_skipped

        allowed = deadline_skipped("3.15")
        allowed.allowed_failure = True
        results = {
            "3.12": TestResult("3.12", ending=Ending.FAILED, cause=Cause.DEADLINE, return_code=-1),
            "3.13": TestResult(
                "3.13",
                ending=Ending.FAILED,
                cause=Cause.DEADLINE,
                return_code=-1,
                allowed_failure=True,
            ),
            "3.14": deadline_skipped("3.14"),
            "3.15": allowed,
        }

        text = capture_console_output(display_results, results)

        assert "FAILED (stopped at the deadline)" in text
        assert "FAILED, ALLOWED (stopped at the deadline)" in text
        assert "NOT STARTED (deadline passed)" in text
        assert "NOT STARTED, ALLOWED (deadline passed)" in text
        assert "exit code" not in text
        assert "skipped" not in text
        assert "2 failed but allowed to" in text

    def test_uses_wall_clock_time_when_given(self) -> None:
        results = {
            "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0, duration=9.0)
        }
        text = capture_console_output(display_results, results, wall_clock_time=3.0)
        assert "in 3.0s" in text

    def test_prerelease_version_does_not_crash(self) -> None:
        """Regression: `testudos run --python 3.14.0rc1` crashed rendering its own results."""
        results = {
            "3.14rc1": TestResult(
                version="3.14rc1", ending=Ending.PASSED, return_code=0, duration=1.0
            ),
            "3.13": TestResult(version="3.13", ending=Ending.PASSED, return_code=0, duration=1.0),
        }
        text = capture_console_output(display_results, results)
        assert "3.14rc1" in text
        assert "2/2 passed" in text

    def test_a_uv_too_old_for_a_version_says_so(self) -> None:
        results = {
            "3.16": TestResult(
                version="3.16", ending=Ending.SETUP_FAILED, cause=Cause.UV_OUTDATED, return_code=2
            ),
        }
        text = capture_console_output(display_results, results)
        assert "SETUP FAILED (uv too old for this Python)" in text


class TestDisplayVersionsTable:
    """Tests for display_versions_table."""

    def test_marks_incompatible_versions(self) -> None:
        text = capture_console_output(
            display_versions_table, ["3.10", "3.11", "3.12"], ["3.11", "3.12"]
        )
        assert "3.10" in text
        assert "Will test: 3.11, 3.12" in text

    def test_lists_tested_versions_the_api_does_not_support(self) -> None:
        """A pinned version outside the supported set still gets a row."""
        text = capture_console_output(display_versions_table, ["3.12", "3.13"], ["3.9"])
        assert "3.9" in text
        assert "unsupported" in text
        assert "Will test: 3.9" in text

    def test_rows_are_version_sorted(self) -> None:
        text = capture_console_output(display_versions_table, ["3.9", "3.10"], ["3.10"])
        assert text.index("3.9") < text.index("3.10")


class TestStderrMessagesArePlainText:
    """print_error/print_warning/print_debug print what they are given."""

    @staticmethod
    def _stderr_of(func, message):
        original = ui_module.err_console
        buffer = StringIO()
        ui_module.err_console = Console(file=buffer, width=200)
        try:
            func(message)
        finally:
            ui_module.err_console = original
        return strip_ansi(buffer.getvalue())

    @pytest.mark.parametrize(
        "func", [ui_module.print_error, ui_module.print_warning, ui_module.print_debug]
    )
    def test_brackets_survive(self, func, monkeypatch):
        monkeypatch.setattr(ui_module, "_debug", True)
        text = self._stderr_of(func, "[tool.testudos] in /tmp/[x]/pyproject.toml [/bold]")
        assert "[tool.testudos] in /tmp/[x]/pyproject.toml [/bold]" in text


class _Tty(StringIO):
    """A buffer that says it is a terminal."""

    def isatty(self) -> bool:
        return True


class TestLiveDisplayNeedsARealTerminal:
    """Colour and animation are separate questions (#205)."""

    def test_forced_colour_on_a_pipe_is_not_live(self, monkeypatch):
        """FORCE_COLOR in CI made every redraw land in the log."""
        monkeypatch.setattr(ui_module, "console", Console(file=StringIO(), force_terminal=True))

        assert ui_module.live_display_supported() is False

    def test_a_terminal_is_live(self, monkeypatch):
        monkeypatch.setattr(ui_module, "console", Console(file=_Tty(), force_terminal=True))

        assert ui_module.live_display_supported() is True

    def test_a_dumb_terminal_is_not_live(self, monkeypatch):
        monkeypatch.setenv("TERM", "dumb")
        monkeypatch.setattr(ui_module, "console", Console(file=_Tty(), force_terminal=True))

        assert ui_module.live_display_supported() is False


class TestPlainProgress:
    """A line per state change, for output that cannot redraw (#206)."""

    def test_a_line_per_start_and_finish(self):
        plain = ui_module.PlainProgress(total=2)
        passed = TestResult("3.11", ending=Ending.PASSED, return_code=0, duration=1.5)
        failed = TestResult("3.12", ending=Ending.FAILED, return_code=1, duration=2.0)

        output = capture_console_output(
            lambda: (
                plain.update("Python 3.11", TestStatus.PENDING, None),
                plain.update("Python 3.11", TestStatus.RUNNING, None),
                plain.update("Python 3.12", TestStatus.RUNNING, None),
                plain.update("Python 3.11", TestStatus.PASSED, passed),
                plain.update("Python 3.12", TestStatus.FAILED, failed),
            )
        )

        assert output.splitlines() == [
            "Python 3.11 started",
            "Python 3.12 started",
            "Python 3.11 passed (1.5s)  1/2",
            "Python 3.12 FAILED (2.0s)  2/2",
        ]

    def test_a_skip_counts_as_done(self):
        plain = ui_module.PlainProgress(total=1)
        skipped = TestResult("3.13", ending=Ending.SKIPPED, return_code=-2)

        output = capture_console_output(plain.update, "Python 3.13", TestStatus.SKIPPED, skipped)

        assert output.strip() == "Python 3.13 skipped  1/1"

    def test_a_uv_too_old_says_so(self):
        plain = ui_module.PlainProgress(total=1)
        outdated = TestResult(
            "3.16", ending=Ending.SETUP_FAILED, cause=Cause.UV_OUTDATED, return_code=2
        )

        output = capture_console_output(plain.update, "Python 3.16", TestStatus.FAILED, outdated)

        assert output.strip() == "Python 3.16 SETUP FAILED (uv too old for this Python)  1/1"

    def test_a_deadline_skip_says_so(self):
        from testudos.executor import deadline_skipped

        plain = ui_module.PlainProgress(total=1)

        output = capture_console_output(
            plain.update, "Python 3.13", TestStatus.FAILED, deadline_skipped("3.13")
        )

        assert output.strip() == "Python 3.13 NOT STARTED (deadline passed)  1/1"

    def test_heartbeat_names_what_is_still_running(self, monkeypatch):
        monkeypatch.setattr(ui_module, "HEARTBEAT_INTERVAL", 0.05)
        plain = ui_module.PlainProgress()

        async def run() -> str:
            plain.update("Python 3.12", TestStatus.RUNNING, None)
            await asyncio.sleep(0.2)
            return "done"

        result: list[str] = []
        output = capture_console_output(
            lambda: result.append(
                asyncio.run(ui_module.run_with_progress(run(), lambda: "table", plain))
            )
        )

        assert result == ["done"]
        assert "Still running after 0s: Python 3.12" in output
        assert "table" not in output

    def test_heartbeat_is_silent_when_nothing_runs(self):
        plain = ui_module.PlainProgress()

        assert capture_console_output(plain.heartbeat) == ""

    def test_live_path_returns_the_result(self, monkeypatch):
        monkeypatch.setattr(ui_module, "console", Console(file=_Tty(), force_terminal=True))

        async def run() -> int:
            await asyncio.sleep(0.15)
            return 7

        assert asyncio.run(ui_module.run_with_progress(run(), lambda: "table", None)) == 7


def _not_passed(
    ending: Ending = Ending.FAILED,
    cause: Cause | None = None,
    return_code: int = 2,
    **fields: object,
) -> TestResult:
    return TestResult("3.16", ending, return_code, cause=cause, **fields)  # type: ignore[arg-type]


_SETUP = Ending.SETUP_FAILED
_OUTDATED = Cause.UV_OUTDATED

# A version that did not pass, of each kind the displays have told apart.
_NOT_PASSED = {
    "failed": _not_passed(duration=1.5),
    "allowed failure": _not_passed(allowed_failure=True, duration=1.5),
    "timed out": _not_passed(cause=Cause.TIMED_OUT, duration=60.0),
    "stopped at the deadline": _not_passed(cause=Cause.DEADLINE, duration=12.0),
    "did not start": _not_passed(cause=Cause.DID_NOT_START, return_code=-1),
    "error": _not_passed(cause=Cause.ERROR, return_code=-1),
    "setup failed": _not_passed(_SETUP),
    "allowed setup failure": _not_passed(_SETUP, allowed_failure=True),
    "uv too old": _not_passed(_SETUP, _OUTDATED),
    "allowed uv too old": _not_passed(_SETUP, _OUTDATED, allowed_failure=True),
    "not started": _not_passed(Ending.NOT_STARTED),
    "allowed not started": _not_passed(Ending.NOT_STARTED, allowed_failure=True),
}


class TestOneWordingEverywhere:
    """Every display of a finished version reads it from TestResult.headline.

    The results table, the step summary, the line-per-event progress and the
    sequential progress each had their own chain of checks, and they drifted:
    a uv too old for an allowed pre-release read "uv too old" in its
    annotation but "failed, allowed (exit 2)" in the step summary and the
    table, and the line-per-event progress printed every allowed failure as
    a red FAILED.
    """

    @staticmethod
    def _renderings(result: TestResult) -> dict[str, str]:
        from testudos import github

        def plain() -> None:
            ui_module.PlainProgress(total=1).update("Python 3.16", TestStatus.FAILED, result)

        return {
            "table": capture_console_output(display_results, {"3.16": result}),
            "summary": github._status(result),
            "plain": capture_console_output(plain),
            "sequential": ui_module.failure_line(result).plain,
        }

    @pytest.mark.parametrize("result", _NOT_PASSED.values(), ids=_NOT_PASSED.keys())
    def test_every_display_says_the_same(self, result):
        headline = result.headline

        for where, text in self._renderings(result).items():
            said = " ".join(text.lower().split())
            assert headline.verdict in said, where
            if headline.why:
                assert headline.why.lower() in said, where

    def test_a_uv_too_old_for_an_allowed_version_says_so(self):
        renderings = self._renderings(_NOT_PASSED["allowed uv too old"])

        assert "SETUP FAILED, ALLOWED (uv too old for this Python)" in renderings["table"]
        assert renderings["summary"] == "⚠️ setup failed, allowed (uv too old for this Python)"
        assert renderings["sequential"] == "✗ Setup failed, allowed (uv too old for this Python)"

    def test_a_timeout_says_so_rather_than_exit_minus_one(self):
        renderings = self._renderings(_NOT_PASSED["timed out"])

        assert "FAILED (timed out)" in renderings["table"]
        assert renderings["summary"] == "❌ failed (timed out)"
        assert renderings["plain"].strip() == "Python 3.16 FAILED (timed out, 60.0s)  1/1"
        assert "-1" not in renderings["table"] + renderings["summary"]

    @pytest.mark.parametrize("cause", ["did not start", "error"])
    def test_tests_that_did_not_run_say_why_rather_than_exit_minus_one(self, cause):
        renderings = self._renderings(_NOT_PASSED[cause])

        assert f"FAILED ({cause})" in renderings["table"]
        assert renderings["summary"] == f"❌ failed ({cause})"
        assert renderings["plain"].strip() == f"Python 3.16 FAILED ({cause})  1/1"
        assert "-1" not in renderings["table"] + renderings["summary"]

    def test_an_ordinary_failure_still_gives_its_exit_code(self):
        renderings = self._renderings(_NOT_PASSED["failed"])

        assert "FAILED (exit code: 2)" in renderings["table"]
        assert renderings["summary"] == "❌ failed (exit 2)"
        assert renderings["sequential"] == "✗ Failed (1.5s)"

    @pytest.mark.parametrize(("name", "style"), [("allowed failure", "yellow"), ("failed", "red")])
    def test_an_allowed_failure_is_yellow_in_the_progress(self, name, style):
        assert ui_module.failure_line(_NOT_PASSED[name]).style == style

    def test_a_live_table_leaves_out_why_for_its_narrow_column(self):
        display = ParallelProgressDisplay(["3.16"])
        display.update("3.16", TestStatus.FAILED, _NOT_PASSED["allowed uv too old"])

        text = render_to_text(display.render())

        assert "✗ Setup failed, allowed" in text
        assert "uv too old" not in text
