"""Tests for the coverage subcommands and shared reporting helpers.

These paths were the largest untested region of the CLI: every branch of
`testudos coverage combine`, `report` and `clean` was unexercised, which is
the same gap that let the `coverage combine` and coverage-gating bugs ship.
"""

import os
import re
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

from testudos import tools
from testudos.cli import app
from testudos.config import TestudosConfig
from testudos.coverage import COVERAGE_DIR, CoverageResult, CoverageSummary, ensure_coverage_dir
from testudos.coverage_cli import handle_coverage_reporting, resolve_coverage_settings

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
        with patch("testudos.coverage_cli.check_coverage_available", return_value=False):
            result = runner.invoke(app, ["coverage", "combine", str(tmp_path)])

        assert result.exit_code == 1
        assert "uv not found" in strip_ansi(result.stderr)

    def test_reports_no_data_files(self, tmp_path):
        with patch("testudos.coverage_cli.check_coverage_available", return_value=True):
            result = runner.invoke(app, ["coverage", "combine", str(tmp_path)])

        assert result.exit_code == 1
        assert "No coverage data files found" in strip_ansi(result.stderr)

    def test_combines_and_names_the_files(self, tmp_path):
        make_data_files(tmp_path, "3.11", "3.12")
        combined = tmp_path / COVERAGE_DIR / ".coverage.combined"

        with (
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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

    def test_reports_a_combine_failure(self, tmp_path):
        make_data_files(tmp_path, "3.11")

        with (
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
        with patch("testudos.coverage_cli.check_coverage_available", return_value=False):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == 1
        assert "uv not found" in strip_ansi(result.stderr)

    def test_reports_no_data(self, tmp_path):
        with patch("testudos.coverage_cli.check_coverage_available", return_value=True):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == 1
        assert "No coverage data found" in strip_ansi(result.stderr)

    def test_prefers_the_combined_data_file(self, tmp_path):
        make_data_files(tmp_path, "3.11")
        combined = tmp_path / COVERAGE_DIR / ".coverage.combined"
        combined.touch()

        with (
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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

        with patch("testudos.coverage_cli.check_coverage_available", return_value=True):
            result = runner.invoke(app, ["coverage", "report", str(tmp_path)])

        assert result.exit_code == 4


class TestTerminalReportReachesTheTerminal:
    """Capturing the report is only half of it; it has to be printed."""

    def test_the_report_is_printed(self, tmp_path, capsys):
        make_data_files(tmp_path, "3.11")
        table = "Name    Stmts   Miss  Cover   Missing\nm.py        4      1    75%   3\n"

        with (
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            result = handle_coverage_reporting(
                tmp_path, ["3.11"], ["term-missing"], None, combine=False
            )

        assert result.terminal_report == table

    def test_a_bracketed_path_in_the_report_is_printed_verbatim(self, tmp_path):
        """The report is coverage's text, not Rich markup."""
        make_data_files(tmp_path, "3.11")
        table = "Name              Stmts   Miss  Cover\nsrc/[slug]/m.py       4      1    75%\n"

        with (
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            patch("testudos.coverage_cli.check_coverage_available", return_value=True),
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
            coverage_combine=False,
            coverage_source=["mypkg"],
        )

        settings = resolve_coverage_settings(config, None, None, None, None)

        assert settings.enabled is True
        assert settings.report_formats == ["html"]
        assert settings.fail_under == 90
        assert settings.combine is False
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


class TestAnUncombinedReportSaysWhatItCovers:
    """Regression: coverage-combine = false reported the first version alone,
    silently, while presenting the result as the run's coverage."""

    def test_reporting_on_one_of_several_versions_warns(self, tmp_path, capsys):
        make_data_files(tmp_path, "3.11", "3.12")

        with patch(
            "testudos.coverage_cli.generate_coverage_report",
            new_callable=AsyncMock,
            return_value=CoverageResult(success=True),
        ) as mock_report:
            handle_coverage_reporting(tmp_path, ["3.11", "3.12"], ["term"], None, combine=False)

        assert mock_report.call_args.args[1].name == ".coverage.3.11"
        err = strip_ansi(capsys.readouterr().err).replace("\n", "")
        assert "reporting on Python 3.11 only; data for 3.12 is also present" in err

    def test_one_version_does_not_warn(self, tmp_path, capsys):
        make_data_files(tmp_path, "3.11")

        with patch(
            "testudos.coverage_cli.generate_coverage_report",
            new_callable=AsyncMock,
            return_value=CoverageResult(success=True),
        ):
            handle_coverage_reporting(tmp_path, ["3.11"], ["term"], None, combine=False)

        assert "reporting on Python" not in capsys.readouterr().err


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
            handle_coverage_reporting(tmp_path, ["3.12"], ["term"], None, combine=combine)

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
            handle_coverage_reporting(tmp_path, ["3.12"], ["term"], None, combine=True)

        combine.assert_not_called()
