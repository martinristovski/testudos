"""Tests for the coverage subcommands and shared reporting helpers.

These paths were the largest untested region of the CLI: every branch of
`testudos coverage combine`, `report` and `clean` was unexercised, which is
the same gap that let the `coverage combine` and coverage-gating bugs ship.
"""

import asyncio
import contextlib
import os
import re
import signal
import time
from functools import partial
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from conftest import report_coverage_of
from rich.console import Console
from typer.testing import CliRunner

from testudos import coverage_cli, tools, ui
from testudos.cli import app
from testudos.cli_common import EXIT_ERROR, EXIT_USAGE
from testudos.config import TestudosConfig
from testudos.coverage import (
    COVERAGE_DIR,
    CoverageCommand,
    CoverageResult,
    CoverageSummary,
    coverage_version,
    ensure_coverage_dir,
    run_config_path,
    run_config_plugins,
)
from testudos.coverage_cli import (
    COVERAGE_DEADLINE_MESSAGE,
    CoverageJob,
    CoverageSettings,
    Output,
    handle_coverage_reporting_async,
    resolve_coverage_settings,
)
from testudos.plan import (
    RunOptions,
    RunPlan,
    fail_under_depends_on_pytest,
    pytest_cov_fail_under,
)
from testudos.process import _Outcome
from testudos.ui import print_info, print_warning

runner = CliRunner()


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from text."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def make_data_files(root: Path, *versions: str) -> list[Path]:
    """Create empty per-version coverage data files."""
    ensure_coverage_dir(root)
    files = []
    for version in versions:
        f = root / COVERAGE_DIR / f".coverage.{version}"
        f.touch()
        files.append(f)
    return files


class TestCoverageCombineCommand:
    """`testudos coverage combine`."""

    def test_reports_missing_coverage_tool(self, tmp_path):
        with patch("testudos.tools.uv_version_output", return_value=None):
            result = runner.invoke(app, ["coverage", "combine", str(tmp_path)])

        assert result.exit_code == EXIT_ERROR
        assert "uv not found, and coverage runs through it" in strip_ansi(result.stderr)

    def test_reports_no_data_files(self, tmp_path):
        result = runner.invoke(app, ["coverage", "combine", str(tmp_path)])

        assert result.exit_code == 1
        assert "No coverage data files found" in strip_ansi(result.stderr)

    def test_combines_and_names_the_files(self, tmp_path):
        make_data_files(tmp_path, "3.11", "3.12")
        combined = tmp_path / COVERAGE_DIR / ".coverage.combined"

        with (
            patch(
                "testudos.coverage_cli.run_coverage_combine",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True, data_file=combined),
            ),
        ):
            result = runner.invoke(app, ["coverage", "combine", str(tmp_path)])

        output = strip_ansi(result.stdout)
        assert result.exit_code == 0
        assert "Found 2 coverage data file(s)" in output
        assert ".coverage.3.11" in output
        assert ".coverage.combined" in output

    def test_combines_the_free_threaded_and_pypy_versions_too(self, tmp_path):
        """A fan-out's last job combines every job's data, whatever build it was."""
        files = make_data_files(tmp_path, "3.13", "3.13t", "pypy3.10")
        combine = AsyncMock(return_value=CoverageResult(success=True, data_file=files[0]))

        with (
            patch("testudos.coverage_cli.run_coverage_combine", combine),
        ):
            result = runner.invoke(app, ["coverage", "combine", str(tmp_path)])

        assert result.exit_code == 0, result.output
        assert "Found 3 coverage data file(s)" in strip_ansi(result.stdout)
        assert combine.await_args.args[1] == files

    def test_reports_a_combine_failure(self, tmp_path):
        make_data_files(tmp_path, "3.11")

        with (
            patch(
                "testudos.coverage_cli.run_coverage_combine",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=False, error="disk full"),
            ),
        ):
            result = runner.invoke(app, ["coverage", "combine", str(tmp_path)])

        assert result.exit_code == 1
        assert "disk full" in strip_ansi(result.stderr)


class TestTheSubcommandsCheckUv:
    """combine and report install coverage through uv, with a flag an older uv rejects."""

    @pytest.mark.parametrize("command", ["combine", "report"])
    @pytest.mark.parametrize(
        ("printed", "exit_code", "said"),
        [
            ("uv 0.12.4\n", 3, "uv 0.12.4 is too old: testudos needs 0.13.0 or later"),
            ("uv-wrapper (dev)\n", 0, "Could not tell uv's version"),
        ],
        ids=["too-old", "unreadable"],
    )
    def test_as_run_does(self, tmp_path, monkeypatch, command, printed, exit_code, said):
        make_data_files(tmp_path, "3.11")
        monkeypatch.setattr(tools, "uv_version_output", lambda: printed)
        done = CoverageResult(success=True, data_file=tmp_path / COVERAGE_DIR / ".coverage.3.11")

        with (
            patch(
                "testudos.coverage_cli.run_coverage_combine",
                new_callable=AsyncMock,
                return_value=done,
            ) as combine,
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=done,
            ) as report,
        ):
            result = runner.invoke(app, ["coverage", command, str(tmp_path)])

        assert result.exit_code == exit_code, result.output
        assert said in " ".join(strip_ansi(result.stderr).split())
        assert (combine.called or report.called) is (exit_code == 0)


class TestCoverageReportCommand:
    """`testudos coverage report`."""

    def test_reports_missing_coverage_tool(self, tmp_path):
        with patch("testudos.tools.uv_version_output", return_value=None):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == EXIT_ERROR
        assert "uv not found, and coverage runs through it" in strip_ansi(result.stderr)

    def test_reports_no_data(self, tmp_path):
        result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == 1
        assert "No coverage data found" in strip_ansi(result.stderr)

    def test_prefers_the_combined_data_file(self, tmp_path):
        make_data_files(tmp_path, "3.11")
        combined = tmp_path / COVERAGE_DIR / ".coverage.combined"
        combined.touch()

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True),
            ) as mock_report,
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == 0
        assert "Using combined coverage data" in strip_ansi(result.stdout)
        assert mock_report.call_args.args[1] == combined

    def test_falls_back_to_per_version_data(self, tmp_path):
        files = make_data_files(tmp_path, "3.11", "3.12")

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True),
            ) as mock_report,
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == 0
        assert mock_report.call_args.args[1] == files[-1]

    def test_picks_the_most_recently_written_file(self, tmp_path):
        """ "Most recent" was a lexicographic pick: 3.9 wins over 3.10 by name."""
        files = make_data_files(tmp_path, "3.9", "3.10", "3.13")
        by_version = dict(zip(["3.9", "3.10", "3.13"], files, strict=True))
        # 3.10 written last, whatever the names sort to.
        os.utime(by_version["3.9"], (1000, 1000))
        os.utime(by_version["3.13"], (2000, 2000))
        os.utime(by_version["3.10"], (3000, 3000))

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True),
            ) as mock_report,
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == 0
        assert mock_report.call_args.args[1] == by_version["3.10"]
        assert mock_report.call_args.kwargs["python"] == "3.10"

    def test_combined_data_is_rendered_on_the_newest_python_that_measured_it(self, tmp_path):
        """A fan-out's last job: testudos' own Python may not parse the source."""
        make_data_files(tmp_path, "3.11", "3.14", "3.13")
        (tmp_path / COVERAGE_DIR / ".coverage.combined").touch()

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True),
            ) as mock_report,
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == 0, result.output
        assert mock_report.call_args.kwargs["python"] == "3.14"

    def test_equal_mtimes_are_broken_by_version(self, tmp_path):
        """Versions of one run finish close enough to share an mtime."""
        files = make_data_files(tmp_path, "3.9", "3.10", "3.13")
        for f in files:
            os.utime(f, (1000, 1000))

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True),
            ) as mock_report,
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == 0
        assert mock_report.call_args.args[1].name == ".coverage.3.13"

    def test_a_single_version_report_says_so(self, tmp_path):
        """Reporting one version out of several looked like the whole run."""
        make_data_files(tmp_path, "3.11", "3.12")

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True),
            ),
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        output = strip_ansi(result.stderr).replace("\n", " ")
        assert "only" in output
        assert "coverage combine" in output

    def test_one_data_file_needs_no_warning(self, tmp_path):
        make_data_files(tmp_path, "3.11")

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True),
            ),
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert "coverage combine" not in strip_ansi(result.stdout)

    def test_shows_the_summary_and_report_paths(self, tmp_path):
        make_data_files(tmp_path, "3.11")
        html = tmp_path / COVERAGE_DIR / "htmlcov" / "index.html"

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(
                    success=True,
                    summary=CoverageSummary(
                        covered_lines=80, total_lines=100, percent_covered=80.0
                    ),
                    report_paths={"html": html},
                ),
            ),
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path), "-f", "html"])

        output = strip_ansi(result.stdout)
        assert result.exit_code == 0
        assert "80.0%" in output
        assert "index.html" in output

    def test_a_failed_gate_exits_nonzero(self, tmp_path):
        make_data_files(tmp_path, "3.11")

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=False, error="Coverage 40.0% is below 80%"),
            ),
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path), "--fail-under", "80"])

        assert result.exit_code == 1
        assert "below 80%" in strip_ansi(result.stderr)

    @pytest.mark.parametrize(
        ("args", "expected"),
        [((), 90.0), (("--fail-under", "50"), 50.0), (("--fail-under", "0"), 0.0)],
    )
    def test_the_packages_threshold_applies_unless_one_is_given(self, tmp_path, args, expected):
        """A CI job combining coverage across jobs reports this way (#295)."""
        (tmp_path / "pyproject.toml").write_text("[tool.testudos]\ncoverage-fail-under = 90\n")
        make_data_files(tmp_path, "3.11")

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True),
            ) as report,
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path), *args])

        assert result.exit_code == 0, result.output
        assert report.call_args.args[3] == expected

    def test_an_invalid_configuration_is_a_usage_error(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text('[tool.testudos]\ncoverage-fail-under = "x"\n')
        make_data_files(tmp_path, "3.11")

        result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == 4


class TestTerminalReportReachesTheTerminal:
    """Capturing the report is only half of it; it has to be printed."""

    def test_the_report_is_printed(self, tmp_path, capsys):
        make_data_files(tmp_path, "3.11")
        table = "Name    Stmts   Miss  Cover   Missing\nm.py        4      1    75%   3\n"

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(
                    success=True,
                    terminal_report=table,
                    summary=CoverageSummary(covered_lines=3, total_lines=4, percent_covered=75.0),
                ),
            ),
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path), "-f", "term-missing"])

        output = strip_ansi(result.stdout)
        assert result.exit_code == 0
        assert "m.py" in output
        assert "Missing" in output

    def test_the_report_is_printed_by_the_run_path_too(self, tmp_path):
        """`testudos run --coverage` and `testudos coverage report` both show it."""
        make_data_files(tmp_path, "3.11")
        table = "Name    Stmts   Miss  Cover   Missing\nm.py        4      1    75%   3\n"

        with patch(
            "testudos.coverage_cli.generate_coverage_report",
            new_callable=AsyncMock,
            return_value=CoverageResult(success=True, terminal_report=table),
        ):
            result = report_coverage_of({"pkg": tmp_path}, ["3.11"], ["term-missing"])["pkg"]

        assert result.terminal_report == table

    def test_a_bracketed_path_in_the_report_is_printed_verbatim(self, tmp_path):
        """The report is coverage's text, not Rich markup."""
        make_data_files(tmp_path, "3.11")
        table = "Name              Stmts   Miss  Cover\nsrc/[slug]/m.py       4      1    75%\n"

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True, terminal_report=table),
            ),
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path), "-f", "term"])

        assert result.exit_code == 0
        assert "src/[slug]/m.py" in strip_ansi(result.stdout)

    def test_no_terminal_report_prints_nothing_extra(self, tmp_path, capsys):
        """A file-only format must not print an empty block."""
        make_data_files(tmp_path, "3.11")

        with (
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True, terminal_report=None),
            ),
        ):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path), "-f", "html"])

        assert result.exit_code == 0
        assert "Missing" not in strip_ansi(result.stdout)


class TestCoverageCleanCommand:
    """`testudos coverage clean`."""

    def test_says_so_when_there_is_nothing_to_clean(self, tmp_path):
        result = runner.invoke(app, ["coverage", "clean", str(tmp_path)])

        assert result.exit_code == 0
        assert "No coverage data to clean" in strip_ansi(result.stdout)

    def test_removes_the_coverage_directory(self, tmp_path):
        make_data_files(tmp_path, "3.11", "3.12")

        result = runner.invoke(app, ["coverage", "clean", str(tmp_path)])

        assert result.exit_code == 0
        assert "Cleaned coverage data" in strip_ansi(result.stdout)
        assert not (tmp_path / COVERAGE_DIR).exists()


class TestResolveCoverageSettings:
    """CLI options over a package's own configuration."""

    def test_config_supplies_what_the_cli_omits(self):
        config = TestudosConfig(
            coverage=True,
            coverage_report=["html"],
            coverage_fail_under=90,
            coverage_source=["mypkg"],
        )

        settings = resolve_coverage_settings(config, None, None, None, None)

        assert settings.enabled is True
        assert settings.report_formats == ["html"]
        assert settings.fail_under == 90
        assert settings.source == ["mypkg"]

    def test_no_coverage_turns_off_a_configured_true(self):
        """--coverage and --no-coverage are both explicit; only None defers."""
        config = TestudosConfig(coverage=True)

        assert resolve_coverage_settings(config, False, None, None, None).enabled is False
        assert resolve_coverage_settings(config, True, None, None, None).enabled is True
        assert resolve_coverage_settings(config, None, None, None, None).enabled is True

    def test_coverage_turns_on_what_config_leaves_off(self):
        config = TestudosConfig(coverage=False)

        assert resolve_coverage_settings(config, True, None, None, None).enabled is True
        assert resolve_coverage_settings(config, None, None, None, None).enabled is False

    def test_cli_wins_where_it_was_given(self):
        config = TestudosConfig(coverage_report=["html"], coverage_fail_under=90)

        settings = resolve_coverage_settings(config, True, ["xml"], 50, ["src"])

        assert settings.report_formats == ["xml"]
        assert settings.fail_under == 50
        assert settings.source == ["src"]

    def test_a_zero_threshold_is_not_mistaken_for_unset(self):
        """`--coverage-fail-under 0` is a real value, not a missing one."""
        config = TestudosConfig(coverage_fail_under=90)

        assert resolve_coverage_settings(config, True, None, 0, None).fail_under == 0


class TestSeveralVersionsAreAlwaysCombined:
    """A report on one of several versions would read as the run's (#413)."""

    def test_two_versions_are_combined_before_reporting(self, tmp_path):
        make_data_files(tmp_path, "3.11", "3.12")
        combined = CoverageResult(success=True, data_file=tmp_path / ".coverage.combined")

        with (
            patch(
                "testudos.coverage_cli.run_coverage_combine",
                new_callable=AsyncMock,
                return_value=combined,
            ) as combine,
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True),
            ) as report,
        ):
            report_coverage_of({"pkg": tmp_path}, ["3.11", "3.12"], ["term"])

        assert len(combine.call_args.args[1]) == 2
        assert report.call_args.args[1].name == ".coverage.combined"

    def test_a_failed_combine_is_reported_in_its_own_words(self, tmp_path):
        """combine's error already says what failed; it is not prefixed a second time."""
        make_data_files(tmp_path, "3.11", "3.12")
        error = "Failed to combine coverage: Couldn't use data file '.coverage.3.11'"

        with patch(
            "testudos.coverage_cli.run_coverage_combine",
            new_callable=AsyncMock,
            return_value=CoverageResult(success=False, error=error),
        ):
            results = report_coverage_of({"pkg": tmp_path}, ["3.11", "3.12"], ["term"])

        assert results["pkg"].error == error


class TestAnInstalledPackagesDataIsMappedBack:
    """--no-editable data points into a deleted site-packages until combined (#304)."""

    def _rcfile(self, root: Path, aliased: bool) -> None:
        ensure_coverage_dir(root)
        alias = "[paths]\ntestudos_installed_0 =\n\t/src/\n\t*/site-packages/\n" if aliased else ""
        (root / COVERAGE_DIR / "coveragerc").write_text(f"[run]\nbranch = true\n{alias}")

    @pytest.mark.parametrize("combine", [True, False])
    def test_one_version_is_still_combined_through_the_rcfile(self, tmp_path, combine):
        make_data_files(tmp_path, "3.12")
        self._rcfile(tmp_path, aliased=True)
        combined = tmp_path / COVERAGE_DIR / ".coverage.combined"

        with (
            patch(
                "testudos.coverage_cli.run_coverage_combine",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True, data_file=combined),
            ) as combine_mock,
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True),
            ) as report,
        ):
            report_coverage_of({"pkg": tmp_path}, ["3.12"], ["term"])

        assert combine_mock.call_args.kwargs["rcfile"] == tmp_path / COVERAGE_DIR / "coveragerc"
        assert report.call_args.args[1] == combined

    def test_an_editable_runs_single_version_is_reported_directly(self, tmp_path):
        make_data_files(tmp_path, "3.12")
        self._rcfile(tmp_path, aliased=False)

        with (
            patch("testudos.coverage_cli.run_coverage_combine", new_callable=AsyncMock) as combine,
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new_callable=AsyncMock,
                return_value=CoverageResult(success=True),
            ),
        ):
            report_coverage_of({"pkg": tmp_path}, ["3.12"], ["term"])

        combine.assert_not_called()


class TestAWorkspaceReportsConcurrently:
    """Every package's coverage is reported at once; each is printed whole, in order."""

    @staticmethod
    def _transcript(monkeypatch) -> StringIO:
        """Both streams into one, so their interleaving is visible."""
        transcript = StringIO()
        monkeypatch.setattr(ui, "console", Console(file=transcript, width=200))
        monkeypatch.setattr(ui, "err_console", Console(file=transcript, width=200))
        return transcript

    def test_the_packages_overlap(self, tmp_path, monkeypatch):
        names = ["a", "b", "c"]
        started: list[str] = []
        everyone = asyncio.Event()

        async def fake(working_dir, *_args, **_kwargs):
            started.append(working_dir.name)
            if len(started) == len(names):
                everyone.set()
            # Reported one after another, the first would wait here for ever.
            await asyncio.wait_for(everyone.wait(), timeout=10)
            return CoverageResult(success=True)

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", fake)

        reported = report_coverage_of({name: tmp_path / name for name in names})

        assert sorted(started) == names
        assert all(result.success for result in reported.values())

    def test_no_more_than_the_ceiling_report_at_once(self, tmp_path, monkeypatch):
        running = peak = 0

        async def fake(*_args, **_kwargs):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            for _ in range(5):
                await asyncio.sleep(0)
            running -= 1
            return CoverageResult(success=True)

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", fake)

        reported = report_coverage_of({name: tmp_path / name for name in "abcdef"}, limit=2)

        assert peak == 2
        assert len(reported) == 6

    def test_each_package_is_printed_whole_and_in_order(self, tmp_path, monkeypatch):
        names = ["a", "b", "c"]
        finished: list[str] = []
        done = {name: asyncio.Event() for name in names}

        async def fake(working_dir, *_args, output, **_kwargs):
            name = working_dir.name
            output.append(partial(print_info, f"{name} combining"))
            # Each waits for the package after it, so they finish c, b, a.
            after = names[names.index(name) + 1 :]
            if after:
                await done[after[0]].wait()
            output.append(partial(print_warning, f"{name} warned"))
            finished.append(name)
            done[name].set()
            return CoverageResult(success=True)

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", fake)
        transcript = self._transcript(monkeypatch)

        report_coverage_of({name: tmp_path / name for name in names}, heading=print_info)

        assert finished == ["c", "b", "a"]
        assert strip_ansi(transcript.getvalue()).splitlines() == [
            line
            for name in names
            for line in (name, f"{name} combining", f"Warning: {name} warned")
        ]

    def test_the_package_being_printed_prints_as_it_goes(self, tmp_path, monkeypatch):
        """A slow combine still shows progress; only the packages behind it hold theirs."""
        transcript = self._transcript(monkeypatch)
        seen: dict[str, list[str]] = {}
        b_looked = asyncio.Event()

        async def fake(working_dir, *_args, output, **_kwargs):
            name = working_dir.name
            output.append(partial(print_info, f"{name} combining"))
            await asyncio.sleep(0)
            seen[name] = strip_ansi(transcript.getvalue()).splitlines()
            # "a" is still reporting when "b" looks.
            if name == "a":
                await b_looked.wait()
            else:
                b_looked.set()
            return CoverageResult(success=True)

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", fake)

        report_coverage_of({name: tmp_path / name for name in "ab"}, heading=print_info)

        assert seen["a"] == ["a", "a combining"], "printed while it was still reporting"
        assert seen["b"] == ["a", "a combining"], "held while a was being printed"
        assert strip_ansi(transcript.getvalue()).splitlines() == [
            "a",
            "a combining",
            "b",
            "b combining",
        ]

    async def test_reporting_holds_its_output_until_it_goes_live(self, tmp_path, capsys):
        make_data_files(tmp_path, "3.11")
        output = Output()

        with patch(
            "testudos.coverage_cli.generate_coverage_report",
            new_callable=AsyncMock,
            return_value=CoverageResult(
                success=False,
                error="Coverage 0.0% is below threshold 80%",
                terminal_report="TOTAL      10     10     0%\n",
                summary=CoverageSummary(covered_lines=0, total_lines=10, percent_covered=0.0),
            ),
        ):
            await handle_coverage_reporting_async(
                tmp_path, ["3.11", "3.12"], ["term"], 80, output=output
            )

        assert capsys.readouterr() == ("", "")
        output.go_live()
        captured = capsys.readouterr()
        out = strip_ansi(captured.out)
        err = " ".join(strip_ansi(captured.err).split())
        assert "Generating coverage report..." in out
        assert "TOTAL      10     10     0%" in out
        assert "Coverage Summary" in out
        assert "No coverage data for 3.12" in err
        assert "measured none of the 10 lines" in err
        assert "Error: Coverage 0.0% is below threshold 80%" in err

    def test_a_package_that_raises_fails_only_its_own_coverage(self, tmp_path, monkeypatch, capsys):
        async def fake(working_dir, *_args, **_kwargs):
            if working_dir.name == "read-only":
                raise PermissionError(13, "Permission denied", str(working_dir / ".testudos"))
            if working_dir.name == "bare":
                raise RuntimeError
            await asyncio.sleep(0)
            return CoverageResult(success=True)

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", fake)
        names = ["first", "read-only", "bare", "last"]

        reported = report_coverage_of({name: tmp_path / name for name in names})

        assert list(reported) == names
        assert reported["first"].success and reported["last"].success
        assert not reported["read-only"].success
        assert (reported["read-only"].error or "").startswith(
            "Failed to report coverage: [Errno 13] Permission denied"
        )
        assert reported["bare"].error == "Failed to report coverage: RuntimeError"
        err = " ".join(strip_ansi(capsys.readouterr().err).split())
        assert "Error: Failed to report coverage: [Errno 13]" in err

    def test_the_deadline_cuts_off_only_the_packages_not_finished(
        self, tmp_path, monkeypatch, capsys
    ):
        quick = CoverageResult(success=True)
        called: list[str] = []

        async def fake(working_dir, *_args, output, **_kwargs):
            called.append(working_dir.name)
            if working_dir.name == "quick":
                return quick
            output.append(partial(print_info, "Combining coverage data..."))
            await asyncio.sleep(30)

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", fake)
        monkeypatch.setattr(coverage_cli, "REPORTING_GRACE", 0.3)
        start = time.monotonic()

        # One at a time: "queued" is still waiting for its turn when time runs out.
        reported = report_coverage_of(
            {name: tmp_path / name for name in ["quick", "slow", "queued"]},
            limit=1,
            deadline_at=time.monotonic(),
        )

        assert time.monotonic() - start < 5
        assert called == ["quick", "slow"]
        assert reported["quick"] is quick
        for name in ("slow", "queued"):
            assert not reported[name].success
            assert reported[name].error == COVERAGE_DEADLINE_MESSAGE
        # What a cut-off package had got to is printed before why it stopped.
        captured = capsys.readouterr()
        assert "Combining coverage data..." in captured.out
        assert COVERAGE_DEADLINE_MESSAGE in " ".join(strip_ansi(captured.err).split())

    async def test_a_slot_freed_at_the_cutoff_starts_nothing(self, tmp_path, monkeypatch):
        """Every package's cut-off is the same moment, so the package ahead, cut off,
        could hand its slot to one still waiting before that one's own timer had
        stopped it: the waiting package then started reporting past the cutoff."""

        class FreedAtTheCutoff(asyncio.Semaphore):
            """The slot comes free as the cut-off fires, before the waiting package stops."""

            async def acquire(self) -> bool:
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.sleep(30)
                return True

        started = AsyncMock(return_value=CoverageResult(success=True))
        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", started)
        settings = CoverageSettings(
            enabled=True, report_formats=["term"], fail_under=None, source=None
        )
        job = CoverageJob(tmp_path, ["3.12"], settings)

        result = await coverage_cli._report_package(
            job, Output(), FreedAtTheCutoff(0), quiet=True, cutoff=time.monotonic() + 0.1
        )

        started.assert_not_called()
        assert not result.success and result.error == COVERAGE_DEADLINE_MESSAGE

    def test_an_interrupt_stops_every_package_still_reporting(self, tmp_path, monkeypatch, ctrl_c):
        names = ["a", "b", "c"]
        started: list[str] = []
        cancelled: list[str] = []

        async def fake(working_dir, *_args, **_kwargs):
            started.append(working_dir.name)
            if len(started) == len(names):
                signal.raise_signal(signal.SIGINT)
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(working_dir.name)
                raise

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", fake)

        with pytest.raises(KeyboardInterrupt):
            report_coverage_of({name: tmp_path / name for name in names})

        assert sorted(cancelled) == names

    def test_an_interrupt_keeps_the_packages_that_had_finished(self, tmp_path, monkeypatch, ctrl_c):
        finished = CoverageResult(success=True)

        async def fake(working_dir, *_args, output, **_kwargs):
            name = working_dir.name
            output.append(partial(print_info, f"{name} reported"))
            if name == "b":
                # "a", before it, is still reporting when Ctrl-C arrives.
                signal.raise_signal(signal.SIGINT)
                return finished
            await asyncio.sleep(30)

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", fake)
        transcript = self._transcript(monkeypatch)
        reported: dict[str, CoverageResult] = {}

        with pytest.raises(KeyboardInterrupt):
            report_coverage_of(
                {name: tmp_path / name for name in "abc"}, heading=print_info, reported=reported
            )

        assert reported == {"b": finished}
        assert strip_ansi(transcript.getvalue()).splitlines() == [
            "a",
            "a reported",
            "b",
            "b reported",
        ]


class TestAProjectsCoveragePlugins:
    """With `[run] plugins`, the host's coverage runs in the project's environment (#372)."""

    @staticmethod
    def _project(tmp_path: Path, rcfile: str | None, tool: str = "") -> Path:
        (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "p"\nversion = "0"\n{tool}')
        if rcfile is not None:
            ensure_coverage_dir(tmp_path)
            run_config_path(tmp_path).write_text(rcfile)
        return tmp_path

    def test_the_rcfile_names_them(self, tmp_path):
        self._project(tmp_path, "[run]\nplugins =\n    covdefaults\n    other.plugin\n")

        assert run_config_plugins(tmp_path) == ["covdefaults", "other.plugin"]

    @pytest.mark.parametrize("rcfile", [None, "[run]\nbranch = true\n", "not an ini file ["])
    def test_none_without_the_setting_or_a_readable_rcfile(self, tmp_path, rcfile):
        self._project(tmp_path, rcfile)

        assert run_config_plugins(tmp_path) == []
        assert coverage_cli._plugin_command(tmp_path, None, ["3.12"]) is None

    def test_the_command_is_the_runs_environment_for_the_newest_measured_version(self, tmp_path):
        self._project(tmp_path, "[run]\nplugins = covdefaults\n")
        plan = RunPlan.from_options(
            ["3.12", "3.13"],
            tmp_path,
            TestudosConfig(test_groups=["cov"]),
            RunOptions(coverage=True, setup=True),
        )

        command = coverage_cli._plugin_command(tmp_path, plan, ["3.12", "3.13"])

        assert command is not None
        argv = command.argv
        assert argv[:4] == ["uv", "run", "--isolated", "--offline"]
        assert "--python=3.13" in argv and argv[-1] == "coverage"
        assert argv[argv.index("--group") + 1] == "cov"
        assert f"coverage=={coverage_version()}" in argv

    def test_a_subcommand_builds_the_environment_from_the_projects_configuration(self, tmp_path):
        self._project(
            tmp_path,
            "[run]\nplugins = covdefaults\n",
            '[tool.testudos]\ntest-dependencies = ["covdefaults"]\n',
        )

        command = coverage_cli._plugin_command(tmp_path, None, ["3.12"])

        assert command is not None
        argv = command.argv
        assert "--offline" not in argv and "--python=3.12" in argv
        assert argv[argv.index("covdefaults") - 1] == "--with"

    def test_a_version_that_ran_online_is_reported_online(self, tmp_path):
        """uv's cache could not build its environment for the tests, so it cannot here (#406)."""
        self._project(tmp_path, "[run]\nplugins = covdefaults\n")
        plan = RunPlan.from_options(
            ["3.12", "3.13"], tmp_path, TestudosConfig(), RunOptions(coverage=True, setup=True)
        )

        online = coverage_cli._plugin_command(tmp_path, plan, ["3.12", "3.13"], {"3.13"})
        other = coverage_cli._plugin_command(tmp_path, plan, ["3.12", "3.13"], {"3.12"})

        assert online is not None and "--offline" not in online.argv
        assert other is not None and "--offline" in other.argv

    def test_a_failed_subcommand_says_where_its_environment_comes_from(self, tmp_path, capsys):
        self._project(tmp_path, "[run]\nplugins = covdefaults\n")

        coverage_cli._explain_plugin_environment(
            tmp_path, CoverageCommand(["uv", "run", "coverage"])
        )
        coverage_cli._explain_plugin_environment(tmp_path, None)

        err = strip_ansi(capsys.readouterr().err).replace("\n", " ")
        assert err.count("covdefaults") == 1 and "test-groups" in err

    def test_no_measured_version_is_no_command(self, tmp_path):
        self._project(tmp_path, "[run]\nplugins = covdefaults\n")

        assert coverage_cli._plugin_command(tmp_path, None, []) is None

    def test_offline_the_plugins_get_none_of_uvs_credentials(self, tmp_path, monkeypatch):
        """They are project code, as the suite is, and the suite gets none (#446)."""
        self._project(tmp_path, "[run]\nplugins = covdefaults\n")
        monkeypatch.setenv("UV_INDEX_PRIVATE_PASSWORD", "hunter2")
        monkeypatch.setenv("UV_INDEX_URL", "https://me:token@index.example/simple")
        plan = RunPlan.from_options(
            ["3.12", "3.13"], tmp_path, TestudosConfig(), RunOptions(coverage=True, setup=True)
        )

        offline = coverage_cli._plugin_command(tmp_path, plan, ["3.13"])
        online = coverage_cli._plugin_command(tmp_path, plan, ["3.13"], {"3.13"})

        assert offline is not None and offline.env is not None
        assert "UV_INDEX_PRIVATE_PASSWORD" not in offline.env
        assert offline.env["UV_INDEX_URL"] == "https://index.example/simple"
        # Online, uv may need them to build the environment, as the test phase does.
        assert online is not None and online.env is None


class TestPytestCovsOwnThreshold:
    """`--no-cov` switches pytest-cov's `--cov-fail-under` off, so the run applies it.

    A project gated only through pytest's options would otherwise pass at
    any percentage under `--coverage`.
    """

    @pytest.mark.parametrize(
        ("addopts", "expected"),
        [
            ("--cov=pkg --cov-fail-under=80", 80.0),
            ("--cov=pkg --cov-fail-under 72.5", 72.5),
            ("--cov-fail-under=60 --cov-fail-under=90", 90.0),
            ("--cov=pkg --cov-fail-under=0", None),
            ("--cov=pkg --cov-fail-under=lots", None),
            ("--cov=pkg", None),
        ],
    )
    def test_it_is_read_from_the_pytest_options(self, tmp_path, addopts, expected):
        (tmp_path / "pytest.ini").write_text(f"[pytest]\naddopts = {addopts}\n")

        assert pytest_cov_fail_under(tmp_path) == expected

    def test_the_environment_wins_over_the_file(self, tmp_path, monkeypatch):
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --cov-fail-under=60\n")
        monkeypatch.setenv("PYTEST_ADDOPTS", "--cov-fail-under=85")

        assert pytest_cov_fail_under(tmp_path) == 85.0

    def test_zero_switches_the_projects_threshold_off(self, tmp_path):
        """A fan-out leg measures one version: `--coverage-fail-under 0` (#404)."""
        ensure_coverage_dir(tmp_path)
        run_config_path(tmp_path).write_text("[report]\nfail_under = 100\n")
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --cov-fail-under=80\n")

        assert coverage_cli.checked_threshold(0.0, tmp_path) == 0.0

    @pytest.mark.parametrize(
        ("releases", "expected"),
        [
            ([(8, 3)], 100.0),
            ([(9, 2)], 40.0),
            ([(8, 3), (9, 2)], 100.0),
            ([(9, 2), None], 100.0),
            ([None], 100.0),
        ],
    )
    def test_fallback_applies_to_each_release(self, tmp_path, releases, expected):
        write_both_configurations(tmp_path)
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --cov=foo\n")
        ensure_coverage_dir(tmp_path)
        run_config_path(tmp_path).write_text("[report]\nfail_under = 100\n")

        assert coverage_cli.checked_threshold(None, tmp_path, (), releases) == expected
        assert coverage_cli.checked_threshold(0.0, tmp_path, (), releases) == 0.0

    def test_the_order_of_thresholds(self, tmp_path):
        """testudos' own, then pytest-cov's, then coverage's own."""
        ensure_coverage_dir(tmp_path)
        run_config_path(tmp_path).write_text("[report]\nfail_under = 70\n")

        assert coverage_cli.checked_threshold(None, tmp_path) == 70.0

        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --cov-fail-under=80\n")
        assert coverage_cli.checked_threshold(None, tmp_path) == 80.0
        assert coverage_cli.checked_threshold(50.0, tmp_path) == 50.0


class TestPytestOptionsAboveThePackageAndInTestArgs:
    """pytest reads the first configuration upward from the package, then its arguments (#403)."""

    def test_a_monorepo_roots_addopts_reach_a_package(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\naddopts = "--cov=pa --cov-fail-under=50"\n'
        )
        package = tmp_path / "packages" / "a"
        package.mkdir(parents=True)
        (package / "pyproject.toml").write_text('[project]\nname = "a"\nversion = "0"\n')

        assert pytest_cov_fail_under(package) == 50.0
        plan = RunPlan(versions=["3.12"], working_dir=package, coverage=True)
        assert plan.command_for("3.12")[-1] == "--no-cov"

    def test_the_nearest_configuration_wins(self, tmp_path):
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --cov --cov-fail-under=50\n")
        package = tmp_path / "a"
        package.mkdir()
        (package / "pytest.ini").write_text("[pytest]\naddopts = -q\n")

        assert pytest_cov_fail_under(package) is None
        plan = RunPlan(versions=["3.12"], working_dir=package, coverage=True)
        assert "--no-cov" not in plan.command_for("3.12")

    def test_a_threshold_in_the_runs_test_arguments_carries_over(self, tmp_path):
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --cov-fail-under=60\n")

        assert pytest_cov_fail_under(tmp_path, ["--cov=pc", "--cov-fail-under=90"]) == 90.0
        assert coverage_cli.checked_threshold(None, tmp_path, ["--cov-fail-under", "85"]) == 85.0


class TestOneOrderedSetOfPytestOptions:
    """Wherever a pytest option is written, `--no-cov` and the threshold both see it (#486)."""

    @staticmethod
    def _threshold(directory, command="pytest", test_args=()):
        plan = RunPlan(working_dir=directory, test_command=command, test_args=list(test_args))
        return coverage_cli.checked_threshold(None, directory, plan.arguments)

    @pytest.mark.parametrize(
        "command",
        [
            "pytest --cov-fail-under=100",
            "pytest --cov-fail-under 100",
            "python -m pytest --cov-fail-under=100",
        ],
    )
    def test_the_test_commands_own_arguments_count(self, tmp_path, command):
        assert self._threshold(tmp_path, command) == 100.0

    def test_each_place_overrides_the_ones_pytest_reads_before_it(self, tmp_path, monkeypatch):
        """The file, PYTEST_ADDOPTS, the test command, then the test arguments."""
        (tmp_path / "pytest.toml").write_text('[pytest]\naddopts = ["--cov-fail-under=10"]\n')
        assert self._threshold(tmp_path) == 10.0

        monkeypatch.setenv("PYTEST_ADDOPTS", "--cov-fail-under=20")
        assert self._threshold(tmp_path) == 20.0

        command = "pytest --cov-fail-under=30"
        assert self._threshold(tmp_path, command) == 30.0
        assert self._threshold(tmp_path, command, ["--cov-fail-under=40"]) == 40.0

    def test_the_files_are_read_in_pytests_order(self, tmp_path):
        """pytest.toml, .pytest.toml, pytest.ini, .pytest.ini, then the shared files."""
        files = {
            "pytest.toml": '[pytest]\naddopts = ["--cov-fail-under=10"]\n',
            ".pytest.toml": '[pytest]\naddopts = ["--cov-fail-under=20"]\n',
            "pytest.ini": "[pytest]\naddopts = --cov-fail-under=30\n",
            ".pytest.ini": "[pytest]\naddopts = --cov-fail-under=40\n",
            "pyproject.toml": '[tool.pytest]\naddopts = ["--cov-fail-under=50"]\n',
        }
        for name, text in files.items():
            (tmp_path / name).write_text(text)

        found = []
        for name in files:
            found.append(pytest_cov_fail_under(tmp_path, (), (9, 2)))
            (tmp_path / name).unlink()

        assert found == [10.0, 20.0, 30.0, 40.0, 50.0]

    def test_an_empty_pytest_toml_is_still_the_configuration(self, tmp_path):
        """pytest 9 stops at it, so the files after it say nothing."""
        (tmp_path / "pytest.toml").write_text("")
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --cov-fail-under=90\n")

        assert pytest_cov_fail_under(tmp_path, (), (9, 0)) is None

    def test_testudos_own_zero_still_wins(self, tmp_path):
        plan = RunPlan(working_dir=tmp_path, test_command="pytest --cov-fail-under=100")

        assert coverage_cli.checked_threshold(0.0, tmp_path, plan.arguments) == 0.0

    @pytest.mark.parametrize(
        ("option", "checked"), [((), 100.0), (("--fail-under", "0"), 0.0)], ids=["none", "zero"]
    )
    def test_the_coverage_report_command_applies_it(self, tmp_path, option, checked):
        make_data_files(tmp_path, "3.12")
        (tmp_path / "pyproject.toml").write_text(
            '[tool.testudos]\ntest-command = "pytest --cov-fail-under=100"\n'
        )

        with patch(
            "testudos.coverage_cli.generate_coverage_report",
            new_callable=AsyncMock,
            return_value=CoverageResult(success=True),
        ) as report:
            result = runner.invoke(app, ["coverage", "report", str(tmp_path), *option])

        assert result.exit_code == 0
        assert report.call_args.args[3] == checked

    def test_the_coverage_report_command_refuses_an_invalid_test_command(self, tmp_path):
        """Its threshold, if it sets one, cannot be read, so none is applied in silence."""
        make_data_files(tmp_path, "3.12")
        (tmp_path / "pyproject.toml").write_text(
            '[tool.testudos]\ntest-command = "pytest \'unclosed"\n'
        )

        result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == EXIT_USAGE
        assert "could not be parsed" in " ".join(strip_ansi(result.stderr).split())


PYTEST_8, PYTEST_9, PYTEST_9_2 = (8, 3), (9, 0), (9, 2)


def write_both_configurations(directory):
    """40% in the file only pytest 9 reads, 100% in the one pytest 8 stops at."""
    (directory / "pytest.toml").write_text(
        '[pytest]\naddopts = ["--cov=foo", "--cov-fail-under=40"]\n'
    )
    (directory / "pytest.ini").write_text("[pytest]\naddopts = --cov=foo --cov-fail-under=100\n")


class TestTheFileTheTargetPytestReads:
    """Which file sets `--cov-fail-under` depends on `-c` and on the pytest that runs (#486)."""

    @pytest.mark.parametrize(
        ("name", "text", "on_8", "on_9"),
        [
            ("pytest.toml", '[pytest]\naddopts = ["--cov-fail-under=70"]\n', None, 70.0),
            (".pytest.toml", '[pytest]\naddopts = ["--cov-fail-under=70"]\n', None, 70.0),
            ("pyproject.toml", '[tool.pytest]\naddopts = ["--cov-fail-under=70"]\n', None, 70.0),
            (
                "pyproject.toml",
                '[tool.pytest.ini_options]\naddopts = "--cov-fail-under=70"\n',
                70.0,
                70.0,
            ),
            ("pytest.ini", "[pytest]\naddopts = --cov-fail-under=70\n", 70.0, 70.0),
        ],
    )
    def test_discovery(self, tmp_path, name, text, on_8, on_9):
        (tmp_path / name).write_text(text)

        assert pytest_cov_fail_under(tmp_path, (), PYTEST_8) == on_8
        assert pytest_cov_fail_under(tmp_path, (), PYTEST_9) == on_9
        assert fail_under_depends_on_pytest(tmp_path) == (on_8 != on_9)

    def test_pytest_8_reads_past_the_files_it_does_not_know(self, tmp_path):
        write_both_configurations(tmp_path)

        assert pytest_cov_fail_under(tmp_path, (), PYTEST_8) == 100.0
        assert pytest_cov_fail_under(tmp_path, (), PYTEST_9) == 40.0

    def test_a_pytest_that_is_not_known_gets_the_highest(self, tmp_path):
        """Not knowing must not pass what the project's own pytest would fail."""
        write_both_configurations(tmp_path)

        assert pytest_cov_fail_under(tmp_path) == 100.0

    @pytest.mark.parametrize(
        "option",
        [
            ["-c", "pytest.ini"],
            ["-cpytest.ini"],
            ["-c=pytest.ini"],
            ["-vc", "pytest.ini"],
            ["--config-file", "pytest.ini"],
            ["--config-file=pytest.ini"],
            ["-c", "pytest.toml", "-c", "pytest.ini"],
        ],
        ids=" ".join,
    )
    def test_an_explicit_file_is_the_one_read(self, tmp_path, monkeypatch, option):
        write_both_configurations(tmp_path)

        assert pytest_cov_fail_under(tmp_path, option, PYTEST_9) == 100.0
        assert not fail_under_depends_on_pytest(tmp_path, option)

        monkeypatch.setenv("PYTEST_ADDOPTS", " ".join(option))
        assert pytest_cov_fail_under(tmp_path, (), PYTEST_9) == 100.0
        # The command line comes after the environment.
        assert pytest_cov_fail_under(tmp_path, ["-c", "pytest.toml"], PYTEST_9) == 40.0

    def test_an_explicit_file_with_no_settings_leaves_none(self, tmp_path):
        """pytest does not go on to look for another."""
        write_both_configurations(tmp_path)
        (tmp_path / "bare.ini").write_text("[other]\n")

        assert pytest_cov_fail_under(tmp_path, ["-c", "bare.ini"], PYTEST_9) is None
        assert pytest_cov_fail_under(tmp_path, ["-c", "/dev/null"], PYTEST_9) is None

    def test_an_explicit_toml_file_of_any_name(self, tmp_path):
        """pytest 9.2 reads its [pytest] table; before that, only [tool.pytest]."""
        (tmp_path / "ci.toml").write_text('[pytest]\naddopts = ["--cov-fail-under=70"]\n')
        arguments = ["-c", "ci.toml"]

        assert pytest_cov_fail_under(tmp_path, arguments, PYTEST_9_2) == 70.0
        assert pytest_cov_fail_under(tmp_path, arguments, PYTEST_9) is None

    @pytest.mark.parametrize(
        "arguments",
        [["-c", "import pytest; pytest.main()"], ["-c", "x" * 5000], ["--", "-c", "pytest.toml"]],
        ids=["code", "long code", "after --"],
    )
    def test_what_only_looks_like_an_explicit_file(self, tmp_path, arguments):
        write_both_configurations(tmp_path)

        assert pytest_cov_fail_under(tmp_path, arguments, PYTEST_8) == 100.0

    def test_cov_in_either_reading_switches_pytest_cov_off(self, tmp_path):
        """The command is built before anything knows which pytest it will run."""
        (tmp_path / "pytest.toml").write_text("[pytest]\n")
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --cov=foo\n")
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, coverage=True)

        assert plan.command_for("3.12")[-1] == "--no-cov"


class TestARunAsksWhichPytestItRan:
    """A run holds coverage to the threshold its own environments' pytest would enforce (#486)."""

    @staticmethod
    async def _report(directory, answers, *, fail_under=None, online=(), **plan_fields):
        """Report on a run whose environments answer with ``answers``, by version."""
        make_data_files(directory, *answers)
        asked = []

        async def answer(argv, working_dir, timeout, **_):
            version = next(v for v in answers if any(v in word for word in argv[:6]))
            asked.append(argv)
            said = answers[version]
            return _Outcome(1 if said is None else 0, said, "", 0.1)

        output = Output()
        output.go_live()
        generated = CoverageResult(success=True, summary=CoverageSummary(3, 4, 75.0))
        plan = RunPlan(versions=list(answers), working_dir=directory, coverage=True, **plan_fields)
        with (
            patch("testudos.executor._run_process_async", side_effect=answer),
            patch(
                "testudos.coverage_cli.run_coverage_combine",
                new=AsyncMock(
                    return_value=CoverageResult(success=True, data_file=directory / "combined")
                ),
            ),
            patch(
                "testudos.coverage_cli.generate_coverage_report",
                new=AsyncMock(return_value=generated),
            ) as report,
        ):
            result = await handle_coverage_reporting_async(
                directory,
                list(answers),
                ["term"],
                fail_under,
                output=output,
                plan=plan,
                online=online,
            )
        assert result.fail_under == report.call_args.args[3]
        return result.fail_under, asked

    @pytest.mark.parametrize(
        ("answers", "expected"),
        [
            ({"3.12": "8.3.5\n"}, 100.0),
            ({"3.12": "9.2.0\n"}, 40.0),
            ({"3.12": "9.2.0\n", "3.13": "9.2.0\n"}, 40.0),
            ({"3.12": "8.3.5\n", "3.13": "9.2.0\n"}, 100.0),
        ],
        ids=["8", "9", "9 on both", "8 and 9"],
    )
    async def test_the_environments_pytest_decides(self, tmp_path, capsys, answers, expected):
        write_both_configurations(tmp_path)

        fail_under, asked = await self._report(tmp_path, answers)

        assert fail_under == expected
        assert len(asked) == len(answers)
        assert "Could not find out" not in capsys.readouterr().err

    @pytest.mark.parametrize("said", [None, "", "who knows\n"])
    async def test_no_answer_is_the_highest_and_says_so(self, tmp_path, capsys, said):
        write_both_configurations(tmp_path)

        fail_under, _ = await self._report(tmp_path, {"3.12": said})

        assert fail_under == 100.0
        err = " ".join(strip_ansi(capsys.readouterr().err).split())
        assert "Could not find out which pytest ran on 3.12" in err

    async def test_nothing_is_asked_when_it_makes_no_difference(self, tmp_path):
        write_both_configurations(tmp_path)
        answers = {"3.12": "9.2.0\n"}

        assert await self._report(tmp_path, answers, fail_under=0.0) == (0.0, [])
        arguments = ["-c", "pytest.ini"]
        assert await self._report(tmp_path, answers, test_args=arguments) == (100.0, [])

    async def test_the_environment_asked_is_the_one_the_tests_ran_in(self, tmp_path):
        write_both_configurations(tmp_path)
        fields = {"setup": True, "test_dependencies": ["pytest==9.2.0"]}

        _, [offline] = await self._report(tmp_path, {"3.12": "9.2.0\n"}, **fields)
        _, [online] = await self._report(tmp_path, {"3.12": "9.2.0\n"}, online=["3.12"], **fields)

        assert "pytest==9.2.0" in offline
        assert "--offline" in offline
        assert "--offline" not in online

    def test_the_coverage_report_command_holds_to_the_highest(self, tmp_path):
        """The run's environments are gone, so it cannot ask them."""
        write_both_configurations(tmp_path)
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "foo"\nversion = "0"\n')
        make_data_files(tmp_path, "3.12")

        with patch(
            "testudos.coverage_cli.generate_coverage_report",
            new=AsyncMock(return_value=CoverageResult(success=False, error="below")),
        ) as report:
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == 1
        assert report.call_args.args[3] == 100.0
        assert "Pass --fail-under to choose" in " ".join(strip_ansi(result.stderr).split())
