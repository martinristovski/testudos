"""Tests for coverage collection and aggregation."""

import asyncio
import json
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from testudos.coverage import (
    COVERAGE_DIR,
    CoverageResult,
    CoverageSummary,
    _leading_json,
    check_coverage_available,
    clean_coverage_data,
    clear_coverage_data,
    coverage_command,
    coverage_data_files,
    coverage_data_version,
    ensure_coverage_dir,
    generate_coverage_report,
    get_combined_coverage_path,
    get_coverage_data_path,
    host_coverage_pin,
    host_coverage_version,
    list_coverage_data_files,
    run_coverage_combine,
)
from testudos.coverage_cli import handle_coverage_reporting_async


class TestCoveragePaths:
    """Tests for coverage path utilities."""

    def test_get_coverage_data_path(self, tmp_path):
        """Test coverage data path generation."""
        path = get_coverage_data_path(tmp_path, "3.11")
        assert path == tmp_path / COVERAGE_DIR / ".coverage.3.11"

    def test_path_getters_do_not_touch_the_filesystem(self, tmp_path):
        """Asking where a file would go must not create anything.

        Regression: the getters used to mkdir, so `--dry-run --coverage`
        left a .testudos/coverage directory in the user's project.
        """
        get_coverage_data_path(tmp_path, "3.12")
        get_combined_coverage_path(tmp_path)
        assert not (tmp_path / COVERAGE_DIR).exists()

    def test_ensure_coverage_dir_creates_directory(self, tmp_path):
        """The explicit creator is what makes the directory."""
        created = ensure_coverage_dir(tmp_path)
        assert created == tmp_path / COVERAGE_DIR
        assert created.exists()

    def test_get_combined_coverage_path(self, tmp_path):
        """Test combined coverage path generation."""
        path = get_combined_coverage_path(tmp_path)
        assert path == tmp_path / COVERAGE_DIR / ".coverage.combined"


class TestListCoverageDataFiles:
    """Tests for listing coverage data files."""

    def test_list_empty_directory(self, tmp_path):
        """Test listing when no coverage directory exists."""
        files = list_coverage_data_files(tmp_path)
        assert files == []

    def test_list_coverage_files(self, tmp_path):
        """Test listing version-specific coverage files."""
        coverage_dir = tmp_path / COVERAGE_DIR
        coverage_dir.mkdir(parents=True)

        # Create some coverage files
        (coverage_dir / ".coverage.3.11").touch()
        (coverage_dir / ".coverage.3.12").touch()
        (coverage_dir / ".coverage.combined").touch()  # Should not be included

        files = list_coverage_data_files(tmp_path)
        assert len(files) == 2
        assert coverage_dir / ".coverage.3.11" in files
        assert coverage_dir / ".coverage.3.12" in files


class TestRunCoverageCombine:
    """Combining must not consume the per-version data it reads.

    Regression: `coverage combine` deletes its inputs unless `--keep` is
    passed, so `testudos coverage combine` worked exactly once and then
    reported "No coverage data files found. Run tests with --coverage
    first." to someone who had just done that. It also made per-version
    coverage unrecoverable after any `testudos run --coverage`.
    """

    @staticmethod
    def _write_data_file(path: Path, measured: Path, lines: list[int]) -> None:
        """Write a real coverage data file recording `lines` in `measured`."""
        from coverage import CoverageData

        data = CoverageData(basename=str(path))
        data.add_lines({str(measured): lines})
        data.write()

    async def test_combine_passes_keep(self, tmp_path):
        """The combine invocation asks coverage to keep its inputs."""
        coverage_dir = ensure_coverage_dir(tmp_path)
        data_file = coverage_dir / ".coverage.3.11"
        data_file.touch()

        proc = AsyncMock()
        proc.communicate.return_value = (b"", b"")
        proc.returncode = 0

        with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
            result = await run_coverage_combine(tmp_path, [data_file])

        assert result.success
        assert "--keep" in mock_exec.call_args.args

    async def test_per_version_files_survive_and_combine_repeats(self, tmp_path):
        """Combining twice works, and leaves the per-version data in place."""
        if not check_coverage_available():
            pytest.skip("coverage is not installed")

        module = tmp_path / "measured.py"
        module.write_text("a = 1\nb = 2\nc = 3\n")

        coverage_dir = ensure_coverage_dir(tmp_path)
        file_311 = coverage_dir / ".coverage.3.11"
        file_312 = coverage_dir / ".coverage.3.12"
        self._write_data_file(file_311, module, [1, 2])
        self._write_data_file(file_312, module, [3])

        first = await run_coverage_combine(tmp_path, [file_311, file_312])
        assert first.success, first.error
        assert file_311.exists()
        assert file_312.exists()
        assert list_coverage_data_files(tmp_path) == [file_311, file_312]

        # The second run has something to work with, rather than failing with
        # advice to re-run the tests that produced the data it deleted.
        second = await run_coverage_combine(tmp_path, [file_311, file_312])
        assert second.success, second.error
        assert file_311.exists()
        assert file_312.exists()


class TestParallelModeFragments:
    """A project's own `[tool.coverage.run] parallel = true` is survivable.

    Regression: parallel mode turns `--data-file=X` into a *base* name --
    coverage writes `X.<machine>.<pid>.<random>` and never X -- so every
    `testudos run --coverage` ended with "No coverage data files found" and
    exit 1, with the data sitting right there.
    """

    @staticmethod
    def _fragment(tmp_path, version, suffix):
        base = get_coverage_data_path(tmp_path, version)
        ensure_coverage_dir(tmp_path)
        path = base.parent / f"{base.name}.{suffix}"
        path.write_text("fragment")
        return path

    def test_fragments_are_found(self, tmp_path):
        one = self._fragment(tmp_path, "3.11", "vm.7140.XPXvIdVx")
        two = self._fragment(tmp_path, "3.11", "vm.7141.ABCDefGh")

        assert coverage_data_files(tmp_path, "3.11") == sorted([one, two])

    def test_the_base_file_comes_first(self, tmp_path):
        base = get_coverage_data_path(tmp_path, "3.11")
        ensure_coverage_dir(tmp_path)
        base.write_text("base")
        fragment = self._fragment(tmp_path, "3.11", "vm.1.a")

        assert coverage_data_files(tmp_path, "3.11") == [base, fragment]

    def test_no_data_is_no_files(self, tmp_path):
        assert coverage_data_files(tmp_path, "3.11") == []

    def test_fragments_are_not_listed_as_versions(self, tmp_path):
        """`.coverage.3.11.vm.7140.X` is not a version's data file."""
        self._fragment(tmp_path, "3.11", "vm.7140.XPXvIdVx")
        base = get_coverage_data_path(tmp_path, "3.12")
        base.write_text("base")

        assert list_coverage_data_files(tmp_path) == [base]

    def test_a_prerelease_version_is_still_listed(self, tmp_path):
        ensure_coverage_dir(tmp_path)
        path = get_coverage_data_path(tmp_path, "3.14rc1")
        path.write_text("base")

        assert list_coverage_data_files(tmp_path) == [path]

    def test_clearing_removes_fragments_too(self, tmp_path):
        fragment = self._fragment(tmp_path, "3.11", "vm.7140.XPXvIdVx")

        clear_coverage_data(tmp_path, ["3.11"])

        assert not fragment.exists()

    async def test_reporting_folds_them_into_the_versions_file(self, tmp_path):
        """End to end, with real coverage data written in parallel mode."""
        (tmp_path / "m.py").write_text("def f(x):\n    return x\n")
        (tmp_path / "t.py").write_text("import m\n\nm.f(1)\n")
        (tmp_path / ".coveragerc").write_text("[run]\nparallel = true\n")
        base = get_coverage_data_path(tmp_path, "3.11")
        ensure_coverage_dir(tmp_path)
        subprocess.run(
            ["coverage", "run", f"--data-file={base}", "--source=.", "t.py"],
            cwd=tmp_path,
            capture_output=True,
        )

        # Parallel mode means the base name is not what got written.
        assert not base.exists()
        assert coverage_data_files(tmp_path, "3.11")

        result = await handle_coverage_reporting_async(
            tmp_path, ["3.11"], ["term"], None, combine=False
        )

        assert result.success is True
        assert base.exists()
        # The fragments were consumed, so they cannot pile up run after run.
        assert coverage_data_files(tmp_path, "3.11") == [base]


class TestCleanCoverageData:
    """Tests for cleaning coverage data."""

    def test_clean_coverage_data(self, tmp_path):
        """Test cleaning coverage directory."""
        coverage_dir = tmp_path / COVERAGE_DIR
        coverage_dir.mkdir(parents=True)
        (coverage_dir / ".coverage.3.11").touch()
        (coverage_dir / ".coverage.3.12").touch()

        clean_coverage_data(tmp_path)

        assert not coverage_dir.exists()

    def test_clean_nonexistent_directory(self, tmp_path):
        """Test cleaning when directory doesn't exist."""
        # Should not raise
        clean_coverage_data(tmp_path)


def _make_data_files(root: Path, *versions: str) -> None:
    """Create empty per-version coverage data files."""
    ensure_coverage_dir(root)
    for version in versions:
        (root / COVERAGE_DIR / f".coverage.{version}").touch()


class TestDataFileOrdering:
    """Version order, not name order: "3.9" is newer than "3.10" as a string."""

    def test_files_are_sorted_by_version_not_by_name(self, tmp_path):
        _make_data_files(tmp_path, "3.9", "3.10", "3.13")

        listed = [coverage_data_version(f) for f in list_coverage_data_files(tmp_path)]

        assert listed == ["3.9", "3.10", "3.13"]

    def test_a_prerelease_version_sorts_where_it_belongs(self, tmp_path):
        _make_data_files(tmp_path, "3.13", "3.14")

        listed = [coverage_data_version(f) for f in list_coverage_data_files(tmp_path)]

        assert listed == ["3.13", "3.14"]

    def test_the_combined_file_is_not_listed(self, tmp_path):
        _make_data_files(tmp_path, "3.11")
        (tmp_path / COVERAGE_DIR / ".coverage.combined").touch()

        listed = [f.name for f in list_coverage_data_files(tmp_path)]

        assert listed == [".coverage.3.11"]

    def test_the_version_is_read_off_the_filename(self):
        assert coverage_data_version(Path("/x/.testudos/coverage/.coverage.3.14")) == "3.14"


class TestCheckCoverageAvailable:
    """Tests for coverage availability check."""

    @patch("testudos.tools.subprocess.Popen")
    def test_coverage_available(self, mock_popen):
        """Test when coverage is available."""
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = (b"", b"")
        mock_popen.return_value = proc
        assert check_coverage_available() is True

    @patch("testudos.tools.subprocess.Popen")
    def test_coverage_not_available(self, mock_popen):
        """Test when coverage is not available."""
        mock_popen.side_effect = FileNotFoundError()
        assert check_coverage_available() is False


class TestCoverageCommand:
    """Which coverage testudos runs.

    Regression: a bare `coverage` was looked up on PATH, and `uv tool install
    'testudos[coverage]'` -- the install the README recommends -- puts it in
    the tool's environment, which is not on PATH. The extra did nothing:
    `testudos run --coverage` refused to start with coverage installed.
    """

    INTERPRETER = [sys.executable, "-P", "-m", "coverage"]

    def test_testudos_own_interpreter_is_preferred(self):
        with patch("testudos.coverage.tool_version", return_value="Coverage.py") as mock_version:
            assert coverage_command() == self.INTERPRETER

        assert list(mock_version.call_args.args[0]) == self.INTERPRETER

    def test_path_is_the_fallback_without_the_extra(self):
        with patch("testudos.coverage.tool_version", side_effect=[None, "Coverage.py"]):
            assert coverage_command() == ["coverage"]
            assert check_coverage_available() is True

    def test_neither_running_is_unavailable(self):
        with patch("testudos.coverage.tool_version", return_value=None):
            assert check_coverage_available() is False
            assert coverage_command() == ["coverage"]

    @patch("testudos.tools.subprocess.Popen")
    def test_the_availability_check_asks_that_coverage(self, mock_popen):
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = (b"", b"")
        mock_popen.return_value = proc

        assert check_coverage_available() is True

        assert mock_popen.call_args.args[0] == [*self.INTERPRETER, "--version"]

    async def test_combine_runs_that_coverage(self, tmp_path):
        data_file = ensure_coverage_dir(tmp_path) / ".coverage.3.11"
        data_file.touch()
        proc = MagicMock(returncode=0)
        proc.communicate = AsyncMock(return_value=(b"", b""))

        with (
            patch("testudos.coverage.tool_version", return_value="Coverage.py"),
            patch(
                "testudos.coverage.asyncio.create_subprocess_exec", return_value=proc
            ) as mock_exec,
        ):
            await run_coverage_combine(tmp_path, [data_file])

        assert mock_exec.call_args.args[:5] == (*self.INTERPRETER, "combine")

    async def test_a_slow_probe_does_not_block_the_event_loop(self, tmp_path):
        """The first coroutine to ask runs the probe, in a thread.

        Regression: run in the coroutine, a coverage that hung on --version
        stalled every report being generated alongside it.
        """
        data_file = ensure_coverage_dir(tmp_path) / ".coverage.3.11"
        data_file.touch()
        proc = MagicMock(returncode=0)
        proc.communicate = AsyncMock(return_value=(b"", b""))
        other_coroutine_ran = threading.Event()
        probe_saw_it: list[bool] = []

        def slow_probe(_command):
            # A blocked loop cannot run the other coroutine, so this times out.
            probe_saw_it.append(other_coroutine_ran.wait(timeout=2))
            return "Coverage.py"

        async def other_coroutine():
            other_coroutine_ran.set()

        with (
            patch("testudos.coverage.tool_version", side_effect=slow_probe),
            patch("testudos.coverage.asyncio.create_subprocess_exec", return_value=proc),
        ):
            combine = asyncio.create_task(run_coverage_combine(tmp_path, [data_file]))
            await asyncio.sleep(0)  # let combine start, and reach the probe
            await asyncio.wait_for(other_coroutine(), timeout=1)
            await combine

        assert probe_saw_it[0] is True

    def test_a_project_coverage_module_does_not_shadow_it(self, tmp_path):
        """Combine and report run in the project, and ``-m`` puts it on sys.path.

        Regression: a project with its own ``coverage/`` at the root -- coverage.py's
        own repository, for one -- had that run in place of coverage.
        """
        shadow = tmp_path / "coverage"
        shadow.mkdir()
        (shadow / "__init__.py").write_text("")
        (shadow / "__main__.py").write_text("print('SHADOWED')\n")

        result = subprocess.run(
            [*coverage_command(), "--version"],
            capture_output=True,
            text=True,
            check=False,
            cwd=tmp_path,
        )

        assert "SHADOWED" not in result.stdout
        assert "Coverage.py" in result.stdout

    def test_a_real_coverage_is_found_this_way(self):
        """End to end: the dev environment has coverage, and this finds it."""
        result = subprocess.run(
            [*coverage_command(), "--version"], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0
        assert "Coverage.py" in result.stdout


class TestHostCoverageVersion:
    """The version the isolated environment is pinned to.

    Coverage data files carry a schema version, and a newer writer and an
    older reader do not interoperate. The environment used to get `coverage`
    unpinned -- whatever was newest on PyPI at run time -- while combine and
    report shell out to the host's copy.
    """

    @pytest.mark.parametrize(
        ("stdout", "expected"),
        [
            ("Coverage.py, version 7.13.0 with C extension\n", "7.13.0"),
            ("Coverage.py, version 7.6 with C extension\n", "7.6"),
            ("Coverage.py, version 8.0.0b1 without C extension\n", "8.0.0b1"),
            ("something unexpected\n", None),
        ],
    )
    @patch("testudos.coverage.tool_version")
    def test_version_is_parsed(self, mock_version, stdout, expected):
        mock_version.return_value = stdout
        assert host_coverage_version() == expected

    @pytest.mark.parametrize(
        ("version_line", "expected"),
        [
            ("Coverage.py, version 7.13.0 with C extension\n", "7.13.0"),
            ("Coverage.py, version 7.6 with C extension\n", "7.6"),
            # Not on PyPI under this name: pinning to it would turn a working
            # run into a resolution failure, which is worse than the skew.
            ("Coverage.py, version 8.0.0b1 without C extension\n", None),
            ("Coverage.py, version 7.14.0a0.dev1\n", None),
            ("Coverage.py, version 7.6.0+ubuntu1\n", None),
            ("something unexpected\n", None),
        ],
    )
    @patch("testudos.coverage.tool_version")
    def test_only_a_plain_release_is_pinnable(self, mock_version, version_line, expected):
        mock_version.return_value = version_line
        assert host_coverage_pin() == expected

    @patch("testudos.coverage.tool_version", return_value=None)
    def test_a_coverage_that_does_not_run_has_no_version(self, _mock_version):
        assert host_coverage_version() is None

    @patch("testudos.coverage.tool_version")
    def test_the_version_is_read_once(self, mock_version):
        mock_version.return_value = "Coverage.py, version 7.13.0\n"
        host_coverage_version()
        host_coverage_version()
        coverage_command()
        check_coverage_available()
        assert mock_version.call_count == 1


class TestCombineNamesVersionSkew:
    """coverage's own message names the data file, not the skew."""

    async def _combine_failing_with(self, tmp_path, stderr):
        coverage_dir = ensure_coverage_dir(tmp_path)
        data_file = coverage_dir / ".coverage.3.11"
        data_file.touch()

        proc = AsyncMock()
        proc.communicate.return_value = (b"", stderr.encode())
        proc.returncode = 1
        with patch("asyncio.create_subprocess_exec", return_value=proc):
            return await run_coverage_combine(tmp_path, [data_file])

    async def test_a_schema_error_explains_the_skew(self, tmp_path):
        with patch("testudos.coverage.tool_version", return_value="Coverage.py, version 7.6.0\n"):
            result = await self._combine_failing_with(
                tmp_path, "Couldn't use data file '.coverage.3.11': wrong schema: 8 instead of 7"
            )

        assert result.success is False
        assert "wrong schema" in result.error
        assert "different version" in result.error
        assert "coverage 7.6.0" in result.error

    async def test_an_unrelated_error_is_left_alone(self, tmp_path):
        result = await self._combine_failing_with(tmp_path, "Permission denied")

        assert result.success is False
        assert "Permission denied" in result.error
        assert "different version" not in result.error


class TestPartialCombineIsAFailure:
    """`coverage combine` exits 0 when only *some* inputs are unreadable.

    Regression: only the exit code was inspected, so a version whose data
    coverage could not read was dropped from the combined report in silence
    -- and `--coverage-fail-under` was then checked against the versions that
    were left, and reported green. The skew hint was unreachable in exactly
    the case it was written for.
    """

    async def test_a_skipped_input_fails_the_combine(self, tmp_path):
        """The real shape: exit 0, the complaint on stdout."""
        coverage_dir = ensure_coverage_dir(tmp_path)
        good = coverage_dir / ".coverage.3.11"
        bad = coverage_dir / ".coverage.3.12"
        good.touch()
        bad.touch()

        proc = AsyncMock()
        proc.communicate.return_value = (
            b"Combined data file .coverage.3.11\n"
            b"Couldn't combine data file .coverage.3.12: Couldn't use data file "
            b"'.coverage.3.12': wrong schema: 99 instead of 7\n",
            b"",
        )
        proc.returncode = 0

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await run_coverage_combine(tmp_path, [good, bad])

        assert result.success is False
        assert ".coverage.3.12" in result.error
        assert "wrong schema" in result.error

    async def test_the_skew_hint_reaches_the_partial_case(self, tmp_path):
        coverage_dir = ensure_coverage_dir(tmp_path)
        data_file = coverage_dir / ".coverage.3.11"
        data_file.touch()

        proc = AsyncMock()
        proc.communicate.return_value = (
            b"Couldn't combine data file .coverage.3.11: Couldn't use data file "
            b"'.coverage.3.11': wrong schema: 99 instead of 7\n",
            b"",
        )
        proc.returncode = 0

        with patch("testudos.coverage.tool_version", return_value="Coverage.py, version 7.6.0\n"):
            with patch("asyncio.create_subprocess_exec", return_value=proc):
                result = await run_coverage_combine(tmp_path, [data_file])

        assert result.success is False
        assert "different version" in result.error
        assert "coverage 7.6.0" in result.error

    async def test_the_newer_wording_fails_the_combine(self, tmp_path):
        """coverage 7.14+: a warning per input on stderr and a tally on stdout."""
        coverage_dir = ensure_coverage_dir(tmp_path)
        good = coverage_dir / ".coverage.3.11"
        bad = coverage_dir / ".coverage.3.12"
        good.touch()
        bad.touch()

        proc = AsyncMock()
        proc.communicate.return_value = (
            b"Combined 1 file, 1 file errored\n",
            b"coverage/data.py:213: CoverageWarning: Couldn't use data file "
            b"'.coverage.3.12': file is not a database: (SQLITE_NOTADB)\n"
            b"  data._warn(str(exc))\n",
        )
        proc.returncode = 0

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await run_coverage_combine(tmp_path, [good, bad])

        assert result.success is False
        assert ".coverage.3.12" in result.error

    async def test_the_tally_alone_fails_the_combine(self, tmp_path):
        """With warnings disabled, the tally is the only sign of a dropped input."""
        coverage_dir = ensure_coverage_dir(tmp_path)
        data_file = coverage_dir / ".coverage.3.11"
        data_file.touch()

        proc = AsyncMock()
        proc.communicate.return_value = (b"Combined 1 file, 2 files errored\n", b"")
        proc.returncode = 0

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await run_coverage_combine(tmp_path, [data_file])

        assert result.success is False
        assert "2 of its inputs" in result.error

    async def test_a_clean_tally_is_not_a_failure(self, tmp_path):
        coverage_dir = ensure_coverage_dir(tmp_path)
        data_file = coverage_dir / ".coverage.3.11"
        data_file.touch()

        proc = AsyncMock()
        proc.communicate.return_value = (b"Combined 2 files, 0 files errored\n", b"")
        proc.returncode = 0

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await run_coverage_combine(tmp_path, [data_file])

        assert result.success is True

    async def test_a_duplicate_is_not_a_failure(self, tmp_path):
        """ "Skipping duplicate data" is combine doing its job."""
        coverage_dir = ensure_coverage_dir(tmp_path)
        data_file = coverage_dir / ".coverage.3.11"
        data_file.touch()

        proc = AsyncMock()
        proc.communicate.return_value = (
            b"Combined data file .coverage.3.11\nSkipping duplicate data .coverage.3.12\n",
            b"",
        )
        proc.returncode = 0

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await run_coverage_combine(tmp_path, [data_file])

        assert result.success is True

    async def test_a_silent_total_failure_still_says_something(self, tmp_path):
        """With warnings disabled there is nothing on stderr to report."""
        coverage_dir = ensure_coverage_dir(tmp_path)
        data_file = coverage_dir / ".coverage.3.11"
        data_file.touch()

        proc = AsyncMock()
        proc.communicate.return_value = (b"No usable data files\n", b"")
        proc.returncode = 1

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await run_coverage_combine(tmp_path, [data_file])

        assert result.success is False
        assert "No usable data files" in result.error
        assert "Unknown error" not in result.error

    async def test_a_real_partial_skew_is_caught(self, tmp_path):
        """End to end against real `coverage combine`, no mocks."""
        (tmp_path / "m.py").write_text("x = 1\n")
        coverage_dir = ensure_coverage_dir(tmp_path)
        good = coverage_dir / ".coverage.3.11"
        subprocess.run(
            ["coverage", "run", f"--data-file={good}", "--source=.", "m.py"],
            cwd=tmp_path,
            capture_output=True,
        )
        bad = coverage_dir / ".coverage.3.12"
        bad.write_text("not a database")

        result = await run_coverage_combine(tmp_path, [good, bad])

        assert result.success is False
        assert ".coverage.3.12" in result.error


class TestTerminalReportsProduceOutput:
    """term and term-missing write to stdout, so the capture is the report.

    Their stdout was read only on the failure path and dropped on success,
    and neither format produces a file, so both were no-ops -- and
    indistinguishable from each other, which is the whole difference
    term-missing exists for.
    """

    @staticmethod
    def _measured_project(tmp_path: Path) -> Path:
        """A real coverage data file with a genuinely uncovered line."""
        (tmp_path / "m.py").write_text("def f(x):\n    if x:\n        return 1\n    return 2\n")
        (tmp_path / "t.py").write_text("from m import f\n\n\ndef test_f():\n    assert f(1) == 1\n")
        data_file = ensure_coverage_dir(tmp_path) / ".coverage.3.11"
        subprocess.run(
            [
                "coverage",
                "run",
                f"--data-file={data_file}",
                "--source=.",
                "--branch",
                "-m",
                "pytest",
                "-q",
                "t.py",
            ],
            cwd=tmp_path,
            capture_output=True,
        )
        return data_file

    async def test_term_returns_its_table(self, tmp_path):
        data_file = self._measured_project(tmp_path)

        result = await generate_coverage_report(tmp_path, data_file, ["term"], None)

        assert result.success is True
        assert result.terminal_report is not None
        assert "TOTAL" in result.terminal_report
        assert "m.py" in result.terminal_report

    async def test_term_missing_names_the_missing_lines(self, tmp_path):
        data_file = self._measured_project(tmp_path)

        result = await generate_coverage_report(tmp_path, data_file, ["term-missing"], None)

        assert result.terminal_report is not None
        assert "Missing" in result.terminal_report

    async def test_the_two_terminal_formats_differ(self, tmp_path):
        """They were the same output before; that is the bug in one line."""
        data_file = self._measured_project(tmp_path)

        term = await generate_coverage_report(tmp_path, data_file, ["term"], None)
        term_missing = await generate_coverage_report(tmp_path, data_file, ["term-missing"], None)

        assert term.terminal_report != term_missing.terminal_report

    async def test_a_file_format_has_no_terminal_report(self, tmp_path):
        data_file = self._measured_project(tmp_path)

        result = await generate_coverage_report(tmp_path, data_file, ["json"], None)

        assert result.success is True
        assert result.terminal_report is None
        assert "json" in result.report_paths

    async def test_missing_lines_are_populated(self, tmp_path):
        """The field was declared and never assigned anywhere."""
        data_file = self._measured_project(tmp_path)

        result = await generate_coverage_report(tmp_path, data_file, ["term"], None)

        assert result.summary is not None
        assert result.summary.missing_lines
        assert all(
            isinstance(lines, list) and all(isinstance(n, int) for n in lines)
            for lines in result.summary.missing_lines.values()
        )

    async def test_the_terminal_report_survives_a_failed_threshold(self, tmp_path):
        """Seeing what is uncovered matters most when the gate just failed."""
        data_file = self._measured_project(tmp_path)

        result = await generate_coverage_report(tmp_path, data_file, ["term-missing"], 100.0)

        assert result.success is False
        assert result.terminal_report is not None
        assert "Missing" in result.terminal_report


class TestCoverageThresholdPrecision:
    """The fail-under threshold must use exact totals, not a rounded report.

    Regression: the summary was scraped from the terminal report, whose
    percentage is rounded to a whole number, so 79.6% coverage passed
    --coverage-fail-under 80 whenever a term format was also requested.
    """

    @staticmethod
    def _totals_json(percent: float) -> str:
        return json.dumps(
            {
                "totals": {
                    "covered_lines": 796,
                    "num_statements": 1000,
                    "percent_covered": percent,
                }
            }
        )

    async def _report(self, tmp_path, formats, percent):
        data_file = tmp_path / ".coverage"
        data_file.write_text("")

        async def fake_exec(*cmd, **kwargs):
            proc = MagicMock()
            proc.returncode = 0
            is_json_to_stdout = "json" in cmd and "-" in cmd
            payload = self._totals_json(percent) if is_json_to_stdout else "TOTAL 1000 204 80%"
            proc.communicate = AsyncMock(return_value=(payload.encode(), b""))
            return proc

        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            return await generate_coverage_report(tmp_path, data_file, formats, fail_under=80)

    async def test_rounded_up_percentage_still_fails(self, tmp_path):
        result = await self._report(tmp_path, ["term"], 79.6)
        assert result.success is False
        assert "79.6" in (result.error or "")

    async def test_threshold_verdict_is_independent_of_report_format(self, tmp_path):
        with_term = await self._report(tmp_path, ["term"], 79.6)
        without_term = await self._report(tmp_path, ["xml"], 79.6)
        assert with_term.success == without_term.success is False

    async def test_coverage_above_threshold_passes(self, tmp_path):
        result = await self._report(tmp_path, ["term"], 80.4)
        assert result.success is True


class TestProjectFailUnderIsNotAGenerationFailure:
    """The project's own `[tool.coverage.report] fail_under` is not our verdict.

    Regression: `coverage report/html/json` exit 2 when the project's own
    threshold is not met -- *after* writing the report. Any non-zero exit was
    read as a generation failure, so the rendered table was surfaced as an
    error message, and `_get_coverage_summary()` returned None, which made
    testudos' own `--coverage-fail-under` unevaluable.
    """

    @staticmethod
    def _project_below_its_own_threshold(tmp_path: Path) -> Path:
        """Real coverage data, and a project threshold it does not meet."""
        (tmp_path / "m.py").write_text("def f(x):\n    if x:\n        return 1\n    return 2\n")
        (tmp_path / "t.py").write_text("from m import f\n\n\ndef test_f():\n    assert f(1) == 1\n")
        (tmp_path / ".coveragerc").write_text("[report]\nfail_under = 99\n")
        data_file = ensure_coverage_dir(tmp_path) / ".coverage.3.11"
        subprocess.run(
            [
                "coverage",
                "run",
                f"--data-file={data_file}",
                "--source=.",
                "--branch",
                "-m",
                "pytest",
                "-q",
                "t.py",
            ],
            cwd=tmp_path,
            capture_output=True,
        )
        return data_file

    async def test_the_report_succeeds_and_is_the_report(self, tmp_path):
        data_file = self._project_below_its_own_threshold(tmp_path)

        result = await generate_coverage_report(tmp_path, data_file, ["term"], None)

        assert result.success is True
        assert result.error is None
        assert result.terminal_report is not None
        assert "TOTAL" in result.terminal_report

    async def test_the_totals_are_still_readable(self, tmp_path):
        """`coverage json -o -` appends its failure line after the payload."""
        data_file = self._project_below_its_own_threshold(tmp_path)

        result = await generate_coverage_report(tmp_path, data_file, ["term"], None)

        assert result.summary is not None
        assert result.summary.percent_covered > 0

    async def test_testudos_own_threshold_is_still_evaluated(self, tmp_path):
        data_file = self._project_below_its_own_threshold(tmp_path)

        passing = await generate_coverage_report(tmp_path, data_file, ["term"], 1.0)
        failing = await generate_coverage_report(tmp_path, data_file, ["term"], 100.0)

        assert passing.success is True
        assert failing.success is False
        assert "below threshold" in (failing.error or "")
        assert "cannot be checked" not in (failing.error or "")

    async def test_a_file_format_is_still_written(self, tmp_path):
        data_file = self._project_below_its_own_threshold(tmp_path)

        result = await generate_coverage_report(tmp_path, data_file, ["xml"], None)

        assert result.success is True
        assert result.report_paths["xml"].exists()

    async def test_a_real_failure_is_still_a_failure(self, tmp_path):
        """Exit 1 -- no data at all -- must not be swallowed with exit 2."""
        data_file = ensure_coverage_dir(tmp_path) / ".coverage.3.11"
        data_file.write_text("not a coverage database")

        result = await generate_coverage_report(tmp_path, data_file, ["term"], None)

        assert result.success is False
        assert "Failed to generate term report" in (result.error or "")


class TestLeadingJson:
    """Trailing text after the JSON payload is ignored, not fatal."""

    def test_trailing_failure_line_is_ignored(self):
        payload = json.dumps({"totals": {"percent_covered": 12.0}})
        data = _leading_json(payload + "\nCoverage failure: total of 12 is less than 90\n")

        assert data is not None
        assert data["totals"]["percent_covered"] == 12.0

    def test_garbage_is_none(self):
        assert _leading_json("Coverage failure: nothing to report") is None

    def test_a_non_object_payload_is_none(self):
        assert _leading_json("[1, 2, 3]") is None


class TestCoverageSummary:
    """Tests for CoverageSummary dataclass."""

    def test_missed_lines_property(self):
        """Test missed_lines property calculation."""
        summary = CoverageSummary(
            covered_lines=80,
            total_lines=100,
            percent_covered=80.0,
        )
        assert summary.missed_lines == 20

    def test_summary_with_branches(self):
        """Test summary with branch coverage."""
        summary = CoverageSummary(
            covered_lines=80,
            total_lines=100,
            percent_covered=80.0,
            covered_branches=15,
            total_branches=20,
        )
        assert summary.covered_branches == 15
        assert summary.total_branches == 20


class TestCoverageResult:
    """Tests for CoverageResult dataclass."""

    def test_success_result(self):
        """Test successful coverage result."""
        summary = CoverageSummary(
            covered_lines=80,
            total_lines=100,
            percent_covered=80.0,
        )
        result = CoverageResult(
            success=True,
            summary=summary,
            data_file=Path(".coverage"),
        )
        assert result.success
        assert result.summary is not None
        assert result.error is None

    def test_failure_result(self):
        """Test failed coverage result."""
        result = CoverageResult(
            success=False,
            error="Coverage collection failed",
        )
        assert not result.success
        assert result.error == "Coverage collection failed"
        assert result.summary is None


class TestCoverageConfig:
    """Tests for coverage configuration loading."""

    @pytest.fixture
    def temp_pyproject(self, tmp_path):
        """Create a temporary pyproject.toml for testing."""

        def _create(config_content: str = ""):
            pyproject = tmp_path / "pyproject.toml"
            content = "[project]\nname = 'test'\n"
            if config_content:
                content += "\n[tool.testudos]\n" + config_content
            pyproject.write_text(content)
            return pyproject

        return _create

    def test_default_coverage_config(self):
        """Test default coverage configuration values."""
        from testudos.config import TestudosConfig

        config = TestudosConfig()

        assert config.coverage is False
        assert config.coverage_combine is True
        assert config.coverage_report == ["term"]
        assert config.coverage_fail_under is None

    def test_load_coverage_config(self, temp_pyproject):
        """Test loading coverage configuration."""
        from testudos.config import TestudosConfig

        config_content = """
coverage = true
coverage-combine = true
coverage-report = ["html", "xml"]
coverage-fail-under = 80
"""
        pyproject = temp_pyproject(config_content)
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.coverage is True
        assert config.coverage_combine is True
        assert config.coverage_report == ["html", "xml"]
        assert config.coverage_fail_under == 80


class TestCoverageConfigValidation:
    """Tests for coverage configuration validation."""

    @pytest.fixture
    def temp_pyproject(self, tmp_path):
        """Create a temporary pyproject.toml for testing."""

        def _create(config_content: str = ""):
            pyproject = tmp_path / "pyproject.toml"
            content = "[project]\nname = 'test'\n"
            if config_content:
                content += "\n[tool.testudos]\n" + config_content
            pyproject.write_text(content)
            return pyproject

        return _create

    def test_invalid_coverage_report_format(self, temp_pyproject):
        """Test that invalid report format raises error."""
        from testudos.config import ConfigValidationError, TestudosConfig

        config_content = 'coverage-report = ["invalid_format"]'
        pyproject = temp_pyproject(config_content)

        with pytest.raises(ConfigValidationError) as exc_info:
            TestudosConfig.from_pyproject(pyproject)

        assert "invalid_format" in str(exc_info.value)

    def test_invalid_coverage_fail_under_negative(self, temp_pyproject):
        """Test that negative fail-under raises error."""
        from testudos.config import ConfigValidationError, TestudosConfig

        config_content = "coverage-fail-under = -10"
        pyproject = temp_pyproject(config_content)

        with pytest.raises(ConfigValidationError) as exc_info:
            TestudosConfig.from_pyproject(pyproject)

        assert "between 0 and 100" in str(exc_info.value)

    def test_invalid_coverage_fail_under_over_100(self, temp_pyproject):
        """Test that fail-under over 100 raises error."""
        from testudos.config import ConfigValidationError, TestudosConfig

        config_content = "coverage-fail-under = 150"
        pyproject = temp_pyproject(config_content)

        with pytest.raises(ConfigValidationError) as exc_info:
            TestudosConfig.from_pyproject(pyproject)

        assert "between 0 and 100" in str(exc_info.value)

    def test_valid_coverage_report_formats(self, temp_pyproject):
        """Test all valid report formats."""
        from testudos.config import TestudosConfig

        for fmt in ["term", "term-missing", "html", "xml", "json", "lcov"]:
            config_content = f'coverage-report = ["{fmt}"]'
            pyproject = temp_pyproject(config_content)
            config = TestudosConfig.from_pyproject(pyproject)
            assert config.coverage_report == [fmt]


class TestSubprocessMeasurementConfig:
    """`coverage run` measured its own process only (#212).

    A suite whose tests run in pytest-xdist workers reported 0% with a passing
    run. testudos now hands coverage a config with ``patch = ["subprocess"]``,
    built from the project's own settings so none of them are lost.
    """

    @staticmethod
    def _read_back(rcfile: Path):
        from coverage.config import CoverageConfig

        config = CoverageConfig()
        assert config.from_file(str(rcfile), lambda _msg: None, our_file=True)
        return config

    def test_project_settings_survive(self, tmp_path):
        from testudos.coverage import write_run_config

        (tmp_path / "pyproject.toml").write_text(
            "[tool.coverage.run]\n"
            'omit = ["*/generated/*", "*/$$literal/*"]\n'
            'concurrency = ["thread"]\n'
            "[tool.coverage.report]\n"
            'exclude_also = ["if TYPE_CHECKING:"]\n'
            "precision = 2\n"
            "[tool.coverage.paths]\n"
            'source = ["src/", "*/site-packages/"]\n'
        )

        rcfile = write_run_config(tmp_path)

        assert rcfile is not None
        config = self._read_back(rcfile)
        assert config.run_omit == ["*/generated/*", "*/$literal/*"]
        assert config.concurrency == ["thread"]
        assert config.exclude_also == ["if TYPE_CHECKING:"]
        assert config.precision == 2
        assert config.paths == {"source": ["src/", "*/site-packages/"]}
        assert "subprocess" in config.patch
        assert "no-data-collected" in config.disable_warnings

    def test_coveragerc_is_read_too(self, tmp_path):
        from testudos.coverage import write_run_config

        (tmp_path / ".coveragerc").write_text("[run]\nomit = */vendored/*\n")

        rcfile = write_run_config(tmp_path)

        assert rcfile is not None
        assert self._read_back(rcfile).run_omit == ["*/vendored/*"]

    def test_existing_patches_are_kept(self, tmp_path):
        from testudos.coverage import write_run_config

        (tmp_path / "pyproject.toml").write_text('[tool.coverage.run]\npatch = ["_exit"]\n')

        rcfile = write_run_config(tmp_path)

        assert rcfile is not None
        assert self._read_back(rcfile).patch == ["_exit", "subprocess"]

    def test_an_unreadable_project_config_still_gets_a_file(self, tmp_path):
        """The command names the file, so it must exist; combine reports the error."""
        from testudos.coverage import write_run_config

        (tmp_path / "pyproject.toml").write_text('[tool.coverage.report]\nexclude_also = ["("]\n')

        rcfile = write_run_config(tmp_path)

        assert rcfile is not None
        assert "was not used" in rcfile.read_text()
        assert self._read_back(rcfile).patch == ["subprocess"]

    def test_unsupported_writes_nothing(self, tmp_path):
        from testudos import coverage

        with patch.object(coverage, "subprocess_measurement_supported", return_value=False):
            assert coverage.write_run_config(tmp_path) is None
        assert not coverage.run_config_path(tmp_path).exists()

    def test_the_command_names_the_config(self, tmp_path):
        from testudos.runner import RunPlan

        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, coverage=True)

        rcfile = f"--rcfile={tmp_path.resolve() / '.testudos/coverage/coveragerc'}"
        assert rcfile in plan.command_args[0]
        run = plan.command_args[0].index("run", 2)
        assert plan.command_args[0][run - 1 : run + 2] == ["coverage", "run", rcfile]

    def test_without_support_the_command_is_unchanged(self, tmp_path):
        from testudos.runner import RunPlan

        with patch("testudos.executor.subprocess_measurement_supported", return_value=False):
            plan = RunPlan(versions=["3.12"], working_dir=tmp_path, coverage=True)

        assert not any(arg.startswith("--rcfile") for arg in plan.command_args[0])


class TestNothingMeasuredWarning:
    """A passing run that measured 0% says so, threshold or not (#212)."""

    def test_zero_covered_warns(self, capsys):
        from testudos.coverage_cli import _warn_if_nothing_was_measured

        _warn_if_nothing_was_measured(
            CoverageSummary(covered_lines=0, total_lines=12, percent_covered=0.0)
        )

        assert "Coverage measured none of the 12 lines" in capsys.readouterr().err

    def test_the_hint_names_the_extra_when_subprocesses_are_not_measured(self, capsys):
        from testudos.coverage_cli import _warn_if_nothing_was_measured

        with patch("testudos.coverage_cli.subprocess_measurement_supported", return_value=False):
            _warn_if_nothing_was_measured(
                CoverageSummary(covered_lines=0, total_lines=3, percent_covered=0.0)
            )

        assert "coverage extra" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "summary",
        [
            None,
            CoverageSummary(covered_lines=1, total_lines=12, percent_covered=8.3),
            CoverageSummary(covered_lines=0, total_lines=0, percent_covered=100.0),
        ],
    )
    def test_anything_measured_is_quiet(self, summary, capsys):
        from testudos.coverage_cli import _warn_if_nothing_was_measured

        _warn_if_nothing_was_measured(summary)

        assert capsys.readouterr().err == ""
