"""Tests for coverage collection and aggregation."""

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from conftest import report_coverage_of

from testudos.coverage import (
    COVERAGE_DIR,
    NO_FAIL_UNDER,
    CoverageCommand,
    CoverageResult,
    CoverageSummary,
    _get_coverage_summary,
    clean_coverage_data,
    clear_coverage_data,
    coverage_command,
    coverage_data_files,
    coverage_data_version,
    coverage_python,
    ensure_coverage_dir,
    generate_coverage_report,
    get_combined_coverage_path,
    get_coverage_data_path,
    list_coverage_data_files,
    run_config_fail_under,
    run_config_path,
    run_coverage_combine,
)
from testudos.coverage_cli import Output, handle_coverage_reporting_async
from testudos.process import _Outcome


def ran(stdout: str = "", stderr: str = "", returncode: int = 0) -> AsyncMock:
    """A `_run_process_async` whose every command printed this and exited so."""
    return AsyncMock(return_value=_Outcome(returncode, stdout or None, stderr or None, 0.0))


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

    def test_every_version_a_run_names_a_file_after_is_listed(self, tmp_path):
        """A file is named after the version as asked for: any request is one.

        The free-threaded build, PyPy and a pinned patch release were left
        out, so `testudos coverage combine` dropped their data without a word.
        """
        requests = ["3.12", "3.12.3", "3.14rc1", "3.14t", "3.14+freethreaded", "pypy3.10"]
        _make_data_files(tmp_path, *requests)

        listed = [coverage_data_version(f) for f in list_coverage_data_files(tmp_path)]

        assert sorted(listed) == sorted(requests)

    def test_cpython_comes_before_pypy_and_a_build_before_its_free_threaded_one(self, tmp_path):
        _make_data_files(tmp_path, "pypy3.10", "3.13t", "3.13", "3.12")

        listed = [coverage_data_version(f) for f in list_coverage_data_files(tmp_path)]

        assert listed == ["3.12", "3.13", "3.13t", "pypy3.10"]

    @pytest.mark.parametrize(
        "name",
        [
            ".coverage.combined",
            ".coverage.3.13t.vm.7140.XPXvIdVx",
            ".coverage.pypy3.10.vm.7140.XPXvIdVx",
            ".coverage.3.12.x",
            ".coverage.",
        ],
    )
    def test_what_names_no_version_is_not_listed(self, tmp_path, name):
        ensure_coverage_dir(tmp_path)
        (tmp_path / COVERAGE_DIR / name).touch()

        assert list_coverage_data_files(tmp_path) == []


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

        with patch("testudos.coverage._run_process_async", ran()) as run:
            result = await run_coverage_combine(tmp_path, [data_file])

        assert result.success
        assert "--keep" in run.call_args.args[0]

    async def test_per_version_files_survive_and_combine_repeats(self, tmp_path):
        """Combining twice works, and leaves the per-version data in place."""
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

    @pytest.mark.parametrize(
        ("name", "owner"),
        [
            ("3.12", "3.12"),
            ("3.12.14", "3.12.14"),
            ("3.12.14rc1", "3.12.14rc1"),
            ("3.12.vm.pid71.XAbCdEfx", "3.12"),
            ("3.12.vm.pid71.XAbCdEfx.HAbCdEfGh01h", "3.12"),
            ("3.12.14.vm.pid71.XAbCdEfx", "3.12.14"),
            ("3.12.14.vm.71.XAbCdEfx", "3.12.14"),
            ("3.12.14rc1.vm.pid71.XAbCdEfx", "3.12.14rc1"),
            ("3.14t.vm.pid71.XAbCdEfx", "3.14t"),
            # Hosts that look like a patch release.
            ("3.12.4071.pid71.XAbCdEfx", "3.12"),
            ("3.12.4071.71.XAbCdEfx", "3.12"),
            ("3.12.4071.pid71.XAbCdEfx.HAbCdEfGh01h", "3.12"),
            # An older coverage, on a host with a domain.
            ("3.12.vm.lan.example.71.XAbCdEfx", "3.12"),
            ("combined", None),
        ],
    )
    def test_a_file_has_one_owner(self, tmp_path, name, owner):
        """Not every version its name starts with (#489)."""
        path = self._fragment(tmp_path, "3.12", "x").with_name(f".coverage.{name}")
        path.write_text("data")

        requests = ["3.12", "3.12.14", "3.12.14rc1", "3.12.4071", "3.14t"]
        assert [v for v in requests if path in coverage_data_files(tmp_path, v)] == (
            [owner] if owner else []
        )

    def test_clearing_a_cycle_keeps_its_patch_releases(self, tmp_path):
        """`-p 3.12` on its own leaves what `-p 3.12.14` saved (#489)."""
        _make_data_files(tmp_path, "3.12", "3.12.14", "3.12.14rc1")
        cycle = self._fragment(tmp_path, "3.12", "vm.pid71.XAbCdEfx")
        kept = [
            self._fragment(tmp_path, version, "vm.pid71.XAbCdEfx")
            for version in ("3.12.14", "3.12.14rc1")
        ]

        clear_coverage_data(tmp_path, ["3.12"])

        assert not cycle.exists() and all(f.exists() for f in kept)
        listed = [coverage_data_version(f) for f in list_coverage_data_files(tmp_path)]
        assert sorted(listed) == ["3.12.14", "3.12.14rc1"]

    def test_the_whole_matrix_clears_a_dropped_versions_fragments(self, tmp_path):
        """Left by a run stopped before reporting folded them into a data file."""
        dropped = self._fragment(tmp_path, "3.12.14", "vm.pid71.XAbCdEfx")

        clear_coverage_data(tmp_path, ["3.12"], others=True)

        assert not dropped.exists()

    @staticmethod
    def _measure(root: Path, name: str, lines: set[int]) -> Path:
        """A real data file, named as given, for a four-line module."""
        from coverage import CoverageData

        (root / "mod.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\n")
        path = ensure_coverage_dir(root) / f".coverage.{name}"
        data = CoverageData(basename=str(path))
        data.add_lines({str(root / "mod.py"): lines})
        data.write()
        return path

    @pytest.mark.parametrize("order", [("3.12", "3.12.14"), ("3.12.14", "3.12")])
    async def test_a_cycle_and_its_patch_release_are_reported_apart(self, tmp_path, order):
        """Each keeps its own measurements, and the combined data has both once (#489)."""
        from coverage import CoverageData

        lines = {"3.12": {1, 2}, "3.12.14": {2, 3}, "3.12.14rc1": {4}}
        source = tmp_path / "mod.py"
        coverage_dir = ensure_coverage_dir(tmp_path)
        for version, measured in lines.items():
            for pid, line in enumerate(sorted(measured)):
                self._measure(tmp_path, f"{version}.vm.pid{pid}.XAbCdEfx", {line})

        def measured_by(name: str) -> set[int]:
            data = CoverageData(basename=str(coverage_dir / f".coverage.{name}"))
            data.read()
            return set(data.lines(str(source)) or ())

        result = await handle_coverage_reporting_async(
            tmp_path, list(order), ["term"], None, output=Output()
        )

        assert result.success
        assert {v: measured_by(v) for v in order} == {v: lines[v] for v in order}
        assert measured_by("combined") == {1, 2, 3}
        # A version this run did not test keeps its fragment.
        assert len(coverage_data_files(tmp_path, "3.12.14rc1")) == 1

    async def test_reporting_a_cycle_leaves_its_patch_releases_out(self, tmp_path):
        """coverage's reports combine `<data file>.*` first, and delete it (#489)."""
        cycle = self._measure(tmp_path, "3.12", {1})
        kept = [
            self._measure(tmp_path, name, {1, 2, 3, 4})
            for name in ("3.12.14", "3.12.14rc1", "3.12.14.vm.pid71.XAbCdEfx")
        ]
        before = [f.read_bytes() for f in kept]

        result = await generate_coverage_report(tmp_path, cycle, ["term", "xml"])

        assert result.success and result.summary is not None
        assert result.summary.covered_lines == 1
        assert result.data_file == cycle
        assert [f.read_bytes() for f in kept] == before
        # The copy the reports were made from is gone.
        assert not [d for d in cycle.parent.iterdir() if d.is_dir()]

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
            tmp_path, ["3.11"], ["term"], None, output=Output()
        )

        assert result.success is True
        assert base.exists()
        # The fragments were consumed, so they cannot pile up run after run.
        assert coverage_data_files(tmp_path, "3.11") == [base]

    @pytest.mark.parametrize("quiet", [True, False])
    async def test_failed_fold_keeps_inputs_and_fails_a_passing_partial_report(
        self, tmp_path, quiet, capsys
    ):
        directory = ensure_coverage_dir(tmp_path)
        healthy = directory / ".coverage.3.12"
        (tmp_path / "m.py").write_text("x = 1\ndef f():\n    return 2\n")
        subprocess.run(
            ["coverage", "run", f"--data-file={healthy}", "m.py"], cwd=tmp_path, check=True
        )
        if quiet:
            # Also exercise a partial report combining two healthy versions.
            shutil.copyfile(healthy, directory / ".coverage.3.10")
        base = directory / ".coverage.3.11"
        good = directory / ".coverage.3.11.host.111.AAA"
        bad = directory / ".coverage.3.11.host.112.BBB"
        for path in (base, good):
            shutil.copyfile(healthy, path)
        bad.write_text("corrupt")
        inputs = {path: path.read_bytes() for path in (base, good, bad)}
        output = Output()
        output.go_live()

        result = await handle_coverage_reporting_async(
            tmp_path, ["3.10", "3.11", "3.12"], ["term"], 60, quiet=quiet, output=output
        )

        assert not result.success
        assert "3.11" in result.error
        assert result.summary.percent_covered == pytest.approx(200 / 3)
        assert result.fail_under == 60
        assert {path: path.read_bytes() for path in inputs} == inputs
        assert not get_combined_coverage_path(tmp_path).exists()
        assert ("3.11" in capsys.readouterr().err) is not quiet

    async def test_bad_fragments_alone_explain_which_version_failed(self, tmp_path):
        (ensure_coverage_dir(tmp_path) / ".coverage.3.11.host.111.AAA").write_text("corrupt")
        result = await handle_coverage_reporting_async(
            tmp_path, ["3.11"], ["term"], None, quiet=True, output=Output()
        )
        assert not result.success
        assert "3.11" in result.error

    async def test_missing_version_without_fragments_does_not_fail_the_report(self, tmp_path):
        _make_data_files(tmp_path, "3.12")
        with patch(
            "testudos.coverage_cli.generate_coverage_report",
            return_value=CoverageResult(success=True),
        ):
            result = await handle_coverage_reporting_async(
                tmp_path, ["3.11", "3.12"], ["term"], None, output=Output()
            )
        assert result.success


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

        printed = ran(
            "Combined data file .coverage.3.11\n"
            "Couldn't combine data file .coverage.3.12: Couldn't use data file "
            "'.coverage.3.12': wrong schema: 99 instead of 7\n"
        )
        with patch("testudos.coverage._run_process_async", printed):
            result = await run_coverage_combine(tmp_path, [good, bad])

        assert result.success is False
        assert ".coverage.3.12" in result.error
        assert "wrong schema" in result.error

    async def test_the_newer_wording_fails_the_combine(self, tmp_path):
        """coverage 7.14+: a warning per input on stderr and a tally on stdout."""
        coverage_dir = ensure_coverage_dir(tmp_path)
        good = coverage_dir / ".coverage.3.11"
        bad = coverage_dir / ".coverage.3.12"
        good.touch()
        bad.touch()

        printed = ran(
            "Combined 1 file, 1 file errored\n",
            "coverage/data.py:213: CoverageWarning: Couldn't use data file "
            "'.coverage.3.12': file is not a database: (SQLITE_NOTADB)\n"
            "  data._warn(str(exc))\n",
        )
        with patch("testudos.coverage._run_process_async", printed):
            result = await run_coverage_combine(tmp_path, [good, bad])

        assert result.success is False
        assert ".coverage.3.12" in result.error

    async def test_the_tally_alone_fails_the_combine(self, tmp_path):
        """With warnings disabled, the tally is the only sign of a dropped input."""
        coverage_dir = ensure_coverage_dir(tmp_path)
        data_file = coverage_dir / ".coverage.3.11"
        data_file.touch()

        printed = ran("Combined 1 file, 2 files errored\n")
        with patch("testudos.coverage._run_process_async", printed):
            result = await run_coverage_combine(tmp_path, [data_file])

        assert result.success is False
        assert "2 of its inputs" in result.error

    async def test_a_clean_tally_is_not_a_failure(self, tmp_path):
        coverage_dir = ensure_coverage_dir(tmp_path)
        data_file = coverage_dir / ".coverage.3.11"
        data_file.touch()

        printed = ran("Combined 2 files, 0 files errored\n")
        with patch("testudos.coverage._run_process_async", printed):
            result = await run_coverage_combine(tmp_path, [data_file])

        assert result.success is True

    async def test_a_duplicate_is_not_a_failure(self, tmp_path):
        """ "Skipping duplicate data" is combine doing its job."""
        coverage_dir = ensure_coverage_dir(tmp_path)
        data_file = coverage_dir / ".coverage.3.11"
        data_file.touch()

        printed = ran("Combined data file .coverage.3.11\nSkipping duplicate data .coverage.3.12\n")
        with patch("testudos.coverage._run_process_async", printed):
            result = await run_coverage_combine(tmp_path, [data_file])

        assert result.success is True

    async def test_a_silent_total_failure_still_says_something(self, tmp_path):
        """With warnings disabled there is nothing on stderr to report."""
        coverage_dir = ensure_coverage_dir(tmp_path)
        data_file = coverage_dir / ".coverage.3.11"
        data_file.touch()

        printed = ran("No usable data files\n", returncode=1)
        with patch("testudos.coverage._run_process_async", printed):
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
        # Combine wrote 3.11's data alone; `coverage report` would read it as the whole.
        assert not get_combined_coverage_path(tmp_path).exists()


class TestAFailedCombineLeavesNoCombinedFile:
    """`testudos coverage report` reads .coverage.combined first, so a partial one must go."""

    @staticmethod
    def _writes_then(outcome: _Outcome | BaseException):
        """A combine that writes its --data-file, then ends this way."""

        async def run(cmd, *_args, **_kwargs):
            target = next(a for a in cmd if a.startswith("--data-file="))
            Path(target.removeprefix("--data-file=")).write_text("partial")
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return run

    @pytest.mark.parametrize(
        "ending",
        [
            _Outcome(1, "No usable data files\n", None, 0.0),
            _Outcome(0, "Combined 1 file, 1 file errored\n", None, 0.0),
            _Outcome(-1, None, None, 600.0, timed_out=True),
            asyncio.CancelledError(),
        ],
        ids=["exit-1", "skipped-input", "timed-out", "cancelled"],
    )
    async def test_it_is_removed(self, tmp_path, ending):
        data = ensure_coverage_dir(tmp_path) / ".coverage.3.11"
        data.write_text("")
        with (
            patch("testudos.coverage._run_process_async", self._writes_then(ending)),
            contextlib.suppress(asyncio.CancelledError),
        ):
            result = await run_coverage_combine(tmp_path, [data])
            assert result.success is False

        assert not get_combined_coverage_path(tmp_path).exists()
        assert data.exists()

    async def test_a_version_folded_into_its_own_file_keeps_it(self, tmp_path):
        own = ensure_coverage_dir(tmp_path) / ".coverage.3.11"
        fragment = own.with_name(".coverage.3.11.host.1234")
        own.write_text("")
        fragment.write_text("")
        failed = _Outcome(1, "No usable data files\n", None, 0.0)

        with patch("testudos.coverage._run_process_async", self._writes_then(failed)):
            result = await run_coverage_combine(tmp_path, [own, fragment], target=own, keep=False)

        assert result.success is False
        assert own.exists()

    async def test_a_combine_that_worked_keeps_it(self, tmp_path):
        data = ensure_coverage_dir(tmp_path) / ".coverage.3.11"
        data.write_text("")
        worked = _Outcome(0, "Combined data file .coverage.3.11\n", None, 0.0)

        with patch("testudos.coverage._run_process_async", self._writes_then(worked)):
            result = await run_coverage_combine(tmp_path, [data])

        assert result.success is True
        assert get_combined_coverage_path(tmp_path).read_text() == "partial"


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

    async def test_a_json_report_is_read_rather_than_produced_twice(self, tmp_path):
        from testudos import coverage

        data_file = self._measured_project(tmp_path)

        with patch(
            "testudos.coverage._run_process_async", wraps=coverage._run_process_async
        ) as run:
            result = await generate_coverage_report(tmp_path, data_file, ["json"], None)

        assert run.call_count == 1, "no second `coverage json` for the summary"
        assert result.summary is not None
        assert result.summary.percent_covered > 0
        assert result.summary.missing_lines

    @pytest.mark.parametrize("data_file_relative", [True, False])
    async def test_relative_paths_mean_what_they_do_here(
        self, tmp_path, monkeypatch, data_file_relative
    ):
        """coverage runs in working_dir; the paths it is given are relative to the caller's."""
        project = tmp_path / "project"
        project.mkdir()
        data_file = self._measured_project(project)
        # What a json report from an earlier run left where this one goes.
        stale = data_file.parent / "coverage.json"
        stale.write_text(json.dumps({"totals": {"num_statements": 99}, "files": {}}))
        monkeypatch.chdir(tmp_path)
        relative = Path("project")
        if data_file_relative:
            data_file = data_file.relative_to(tmp_path)

        result = await generate_coverage_report(relative, data_file, ["json"], None)

        assert result.success, result.error
        assert result.summary is not None
        assert result.summary.total_lines != 99, "the summary is this run's, not the stale one"
        assert result.report_paths["json"].resolve() == stale
        assert json.loads(stale.read_text())["totals"]["num_statements"] != 99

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

        async def fake_run(cmd, cwd, timeout, **kwargs):
            if "json" in cmd:
                # The summary, which coverage writes where -o says.
                Path(cmd[cmd.index("-o") + 1]).write_text(self._totals_json(percent))
                return _Outcome(0, None, None, 0.0)
            return _Outcome(0, "TOTAL 1000 204 80%", None, 0.0)

        with patch("testudos.coverage._run_process_async", side_effect=fake_run):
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

    Every report command runs with it switched off, so coverage exits 0 below
    it and testudos judges only its own `--coverage-fail-under`.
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
        assert "Coverage failure" not in result.terminal_report

    async def test_the_totals_are_still_readable(self, tmp_path):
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

    @pytest.mark.parametrize("fmt", ["html", "xml", "json", "lcov"])
    async def test_a_file_format_is_still_written(self, tmp_path, fmt):
        data_file = self._project_below_its_own_threshold(tmp_path)

        result = await generate_coverage_report(tmp_path, data_file, [fmt], None)

        assert result.success is True
        assert result.report_paths[fmt].exists()

    async def test_a_real_failure_is_still_a_failure(self, tmp_path):
        data_file = ensure_coverage_dir(tmp_path) / ".coverage.3.11"
        data_file.write_text("not a coverage database")

        result = await generate_coverage_report(tmp_path, data_file, ["term"], None)

        assert result.success is False
        assert "Failed to generate term report" in (result.error or "")


class TestUvFailingIsAFailure:
    """uv exits 2 when it cannot run coverage: no report was written.

    2 is also coverage's exit for a report below the project's own
    `fail_under`, which is why that threshold is switched off rather than
    the exit tolerated.
    """

    UV_ERROR = "error: Failed to fetch: `http://127.0.0.1:9/simple/coverage/`\n"

    @staticmethod
    def _uv_fails(monkeypatch):
        from testudos import coverage

        run = ran(stderr=TestUvFailingIsAFailure.UV_ERROR, returncode=2)
        monkeypatch.setattr(coverage, "_run_process_async", run)
        return run

    async def test_a_single_version_run_fails(self, tmp_path, monkeypatch):
        """No combine runs first to fail instead."""
        self._uv_fails(monkeypatch)
        ensure_coverage_dir(tmp_path)
        get_coverage_data_path(tmp_path, "3.12").write_text("")

        result = await handle_coverage_reporting_async(
            tmp_path, ["3.12"], ["xml"], None, quiet=True, output=Output()
        )

        assert result.success is False
        assert "Failed to fetch" in (result.error or "")
        assert "xml" not in result.report_paths

    @pytest.mark.parametrize(
        ("formats", "commands"),
        [
            # One command per format, and one for the summary...
            (["term", "term-missing", "html", "xml", "lcov"], 6),
            # ...which a json report written in the same run stands in for.
            (["term", "json"], 2),
        ],
    )
    async def test_every_report_command_switches_the_projects_threshold_off(
        self, tmp_path, monkeypatch, formats, commands
    ):
        from testudos import coverage

        run = ran()
        monkeypatch.setattr(coverage, "_run_process_async", run)
        monkeypatch.setattr(coverage, "_read_summary", lambda _path: None)
        data_file = tmp_path / ".coverage"
        data_file.write_text("")

        await generate_coverage_report(tmp_path, data_file, formats)

        assert run.await_count == commands
        for call in run.await_args_list:
            assert NO_FAIL_UNDER in call.args[0]

    @pytest.mark.parametrize("payload", ["not json", "[1, 2, 3]"])
    async def test_a_payload_that_is_not_an_object_is_no_summary(
        self, tmp_path, monkeypatch, payload
    ):
        from testudos import coverage

        async def writes(cmd, cwd, timeout, **kwargs):
            Path(cmd[cmd.index("-o") + 1]).write_text(payload)
            return _Outcome(0, None, None, 0.0)

        monkeypatch.setattr(coverage, "_run_process_async", writes)

        command = CoverageCommand(["coverage"])
        assert await _get_coverage_summary(tmp_path, tmp_path / ".coverage", command) is None

    async def test_a_summary_larger_than_the_capture_limit_is_read(self, tmp_path):
        """The payload carries every file's lines: a big project's runs past the
        captured output's head and tail, and a cut one does not parse."""
        from testudos.process import CAPTURE_HEAD_BYTES, CAPTURE_TAIL_BYTES

        writer = (
            "import json, sys; argv = sys.argv; "
            "payload = json.dumps({'totals': {'percent_covered': 42.5}, "
            f"'padding': 'x' * {CAPTURE_HEAD_BYTES + CAPTURE_TAIL_BYTES}}}); "
            "open(argv[argv.index('-o') + 1], 'w').write(payload); print(payload)"
        )

        summary = await _get_coverage_summary(
            tmp_path, tmp_path / ".coverage", CoverageCommand([sys.executable, "-c", writer])
        )

        assert summary is not None
        assert summary.percent_covered == 42.5
        # Written beside the reports, which needs no system temp directory,
        # and gone once read.
        assert list((tmp_path / ".testudos" / "coverage").iterdir()) == []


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
        assert config.coverage_report == ["term"]
        assert config.coverage_fail_under is None

    def test_load_coverage_config(self, temp_pyproject):
        """Test loading coverage configuration."""
        from testudos.config import TestudosConfig

        config_content = """
coverage = true
coverage-report = ["html", "xml"]
coverage-fail-under = 80
"""
        pyproject = temp_pyproject(config_content)
        config = TestudosConfig.from_pyproject(pyproject)

        assert config.coverage is True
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

    async def test_project_settings_survive(self, tmp_path):
        from testudos.coverage import write_run_config_async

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

        rcfile = await write_run_config_async(tmp_path)

        assert rcfile is not None
        config = self._read_back(rcfile)
        assert config.run_omit == ["*/generated/*", "*/$literal/*"]
        assert config.concurrency == ["thread"]
        assert config.exclude_also == ["if TYPE_CHECKING:"]
        assert config.precision == 2
        assert config.paths == {"source": ["src/", "*/site-packages/"]}
        assert "subprocess" in config.patch
        assert "no-data-collected" in config.disable_warnings

    async def test_coveragerc_is_read_too(self, tmp_path):
        from testudos.coverage import write_run_config_async

        (tmp_path / ".coveragerc").write_text("[run]\nomit = */vendored/*\n")

        rcfile = await write_run_config_async(tmp_path)

        assert rcfile is not None
        assert self._read_back(rcfile).run_omit == ["*/vendored/*"]

    async def test_existing_patches_are_kept(self, tmp_path):
        from testudos.coverage import write_run_config_async

        (tmp_path / "pyproject.toml").write_text('[tool.coverage.run]\npatch = ["_exit"]\n')

        rcfile = await write_run_config_async(tmp_path)

        assert rcfile is not None
        assert self._read_back(rcfile).patch == ["_exit", "subprocess"]

    async def test_an_unreadable_project_config_still_gets_a_file(self, tmp_path):
        """The command names the file, so it must exist; combine reports the error."""
        from testudos.coverage import write_run_config_async

        (tmp_path / "pyproject.toml").write_text('[tool.coverage.report]\nexclude_also = ["("]\n')

        rcfile = await write_run_config_async(tmp_path)

        assert rcfile is not None
        assert "was not used" in rcfile.read_text()
        assert self._read_back(rcfile).patch == ["subprocess"]

    async def test_a_reader_that_fails_still_writes_subprocess_measurement(self, tmp_path):
        from testudos import coverage

        failing = [sys.executable, "-c", "import sys; sys.exit('no coverage here')"]
        with patch.object(coverage, "coverage_python", return_value=failing):
            written = await coverage.write_run_config_async(tmp_path)

        text = written.read_text()
        assert "no coverage here" in text
        assert "subprocess" in text

    async def test_output_that_does_not_parse_still_gets_a_working_file(self, tmp_path):
        from testudos import coverage

        garbage = [sys.executable, "-c", "print('not an rcfile')"]
        with patch.object(coverage, "coverage_python", return_value=garbage):
            rcfile = await coverage.write_run_config_async(tmp_path, ["here"])

        assert "did not parse" in rcfile.read_text()
        config = self._read_back(rcfile)
        assert config.patch == ["subprocess"]
        assert config.source == ["here"]

    async def test_no_uv_still_writes_it(self, tmp_path):
        from testudos import coverage

        with patch.object(coverage, "coverage_python", return_value=["/nonexistent/uv"]):
            text = (await coverage.write_run_config_async(tmp_path)).read_text()

        assert "was not used" in text and "subprocess" in text

    def test_the_command_names_the_config(self, tmp_path):
        from testudos.plan import RunPlan

        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, coverage=True)

        rcfile = f"--rcfile={tmp_path.resolve() / '.testudos/coverage/coveragerc'}"
        assert rcfile in plan.command_args[0]
        run = plan.command_args[0].index("run", 2)
        assert plan.command_args[0][run - 1 : run + 2] == ["coverage", "run", rcfile]


class TestNothingMeasuredWarning:
    """A passing run that measured 0% says so, threshold or not (#212)."""

    def test_zero_covered_warns(self, capsys):
        from testudos.coverage_cli import _warn_if_nothing_was_measured

        _warn_if_nothing_was_measured(
            CoverageSummary(covered_lines=0, total_lines=12, percent_covered=0.0)
        )

        assert "Coverage measured none of the 12 lines" in capsys.readouterr().err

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


class TestCoverageRunsThroughUv:
    """One coverage version on both sides, run by uv (#254)."""

    def test_the_host_runs_it_with_uv_run(self, monkeypatch):
        """On testudos' own interpreter, not the one the project's `.python-version`,
        `.venv` or UV_PYTHON names, which coverage may not support; and the pin
        exempt from exclude-newer, whose cutoff may predate its upload."""
        monkeypatch.delenv("TESTUDOS_COVERAGE_VERSION", raising=False)
        from testudos.coverage import DEFAULT_COVERAGE_VERSION

        assert coverage_command() == [
            "uv",
            "run",
            "--quiet",
            "--no-project",
            "--python",
            sys.executable,
            "--exclude-newer-package",
            "coverage=false",
            "--with",
            f"coverage=={DEFAULT_COVERAGE_VERSION}",
            "coverage",
        ]

    def test_the_rcfile_reader_runs_the_same_way(self):
        assert coverage_python() == [*coverage_command()[:-1], "python", "-I"]

    def test_a_report_runs_on_the_interpreter_it_is_given(self):
        expected = coverage_command()
        expected[expected.index("--python") + 1] = "3.13"

        assert coverage_command("3.13") == expected

    @pytest.mark.parametrize("executable", ["", None])
    def test_an_interpreter_without_a_path_leaves_the_choice_to_uv(self, monkeypatch, executable):
        """An embedded interpreter can leave sys.executable empty or None."""
        monkeypatch.setattr(sys, "executable", executable)

        for argv in (coverage_command(), coverage_python()):
            assert "--python" not in argv
            assert argv[:4] == ["uv", "run", "--quiet", "--no-project"]

    def test_the_version_comes_from_the_environment(self, monkeypatch):
        from testudos.coverage import coverage_version

        monkeypatch.setenv("TESTUDOS_COVERAGE_VERSION", " 7.10.2 ")

        assert coverage_version() == "7.10.2"
        assert "coverage==7.10.2" in coverage_command()
        assert "coverage==7.10.2" in coverage_python()


class TestReportsRunOnTheNewestMeasuredPython:
    """Rendering parses the source, which testudos' own Python may be too old for."""

    @pytest.mark.parametrize(
        ("measured", "expected"),
        [
            (["3.11", "3.13", "3.12"], "3.13"),
            (["3.14", "3.15rc1"], "3.15rc1"),
            (["3.12.3", "3.11"], "3.12.3"),
            (["3.13t", "3.13"], "3.13"),
            (["3.12", "3.13t"], "3.13t"),
            (["pypy3.11", "3.10"], "3.10"),
            (["pypy3.10", "pypy3.11"], "pypy3.11"),
            ([], None),
        ],
    )
    def test_the_newest_cpython_measured(self, measured, expected):
        from testudos.coverage import reporting_python

        assert reporting_python(measured) == expected

    async def test_reports_run_there_and_combine_on_testudos_own(self, tmp_path, monkeypatch):
        """3.14 ran but measured nothing, so its interpreter may not even exist."""
        from testudos import coverage

        asked: list[str | None] = []

        def command(python: str | None = None) -> list[str]:
            asked.append(python)
            return [sys.executable, "-m", "coverage"]

        monkeypatch.setattr(coverage, "coverage_command", command)
        measured = TestTerminalReportsProduceOutput._measured_project(tmp_path)
        shutil.copy(measured, get_coverage_data_path(tmp_path, "3.13"))

        result = await handle_coverage_reporting_async(
            tmp_path,
            ["3.11", "3.13", "3.14"],
            ["term", "xml"],
            None,
            quiet=True,
            output=Output(),
        )

        assert result.success, result.error
        # combine, then the one command term, xml and the totals share.
        assert asked == [None, "3.13"]


class TestTheRcfileScript:
    """`_rcfile.render()`: the project's config, plus subprocess measurement."""

    def test_the_projects_settings_are_kept(self, tmp_path):
        from testudos._rcfile import render

        (tmp_path / "pyproject.toml").write_text(
            '[tool.coverage.run]\nomit = ["*/generated/*"]\npatch = ["_exit"]\n'
            '[tool.coverage.report]\nexclude_also = ["if TYPE_CHECKING:"]\n'
            '[tool.coverage.paths]\nsource = ["src/", "*/site-packages/"]\n'
        )

        text = render(tmp_path)

        assert "*/generated/*" in text
        assert "if TYPE_CHECKING:" in text
        assert "_exit" in text and "subprocess" in text
        assert "[paths]" in text and "*/site-packages/" in text

    def test_a_literal_dollar_survives_the_round_trip(self, tmp_path):
        """coverage expands $VAR on reading, so a literal dollar is `$$` both ways."""
        from testudos._rcfile import render

        (tmp_path / "pyproject.toml").write_text('[tool.coverage.run]\nomit = ["*$$py.class"]\n')

        assert "*$$py.class" in render(tmp_path)

    def test_installed_roots_are_added_to_the_projects_aliases(self, tmp_path):
        """--no-editable: the measured code lived in a deleted environment (#304)."""
        from testudos._rcfile import render
        from testudos.coverage import INSTALLED_ALIAS, _measuring

        (tmp_path / "src" / "mypkg").mkdir(parents=True)
        (tmp_path / "src" / "mypkg" / "__init__.py").write_text("")
        (tmp_path / "pyproject.toml").write_text(
            '[tool.coverage.paths]\nsource = ["lib/", "*/lib/"]\n'
        )

        text = _measuring(render(tmp_path), tmp_path, None, installed=True)

        assert f"{INSTALLED_ALIAS}0 = \n\t{tmp_path / 'src'}/\n\t*/site-packages/" in text
        assert "*/lib/" in text, "the project's own aliases stay"

    def test_what_to_measure_is_written_as_coverage_read_it(self, tmp_path):
        """testudos decides from it whether the project's choice applies."""
        import configparser

        from testudos._rcfile import render

        (tmp_path / "pyproject.toml").write_text(
            '[tool.coverage.run]\nsource = ["a"]\nsource_pkgs = ["b"]\nsource_dirs = ["c"]\n'
            'include = ["d/*"]\n'
        )
        parser = configparser.ConfigParser(interpolation=None)

        parser.read_string(render(tmp_path))

        assert {"source", "source_pkgs", "source_dirs", "include"} <= set(parser.options("run"))

    def test_the_reason_a_config_was_not_used_survives_the_choice(self, tmp_path):
        from testudos._rcfile import render
        from testudos.coverage import _measuring

        (tmp_path / "pyproject.toml").write_text('[tool.coverage.report]\nexclude_also = ["("]\n')

        text = _measuring(render(tmp_path), tmp_path, ["here"], installed=False)

        assert text.startswith("# The project's coverage config was not used:")
        assert "source = \n\there" in text

    def test_an_unreadable_config_is_named(self, tmp_path):
        from testudos._rcfile import render

        (tmp_path / ".coveragerc").write_text("[run\nbroken")

        text = render(tmp_path)

        assert text.startswith("# The project's coverage config was not used:")
        assert "subprocess" in text


class TestInstalledSources:
    """What --no-editable measures: import names, and the roots to map back to (#304)."""

    def test_package_dirs_roots_modules_and_names(self, tmp_path):
        from testudos.coverage import installed_sources

        (tmp_path / "src" / "a").mkdir(parents=True)
        (tmp_path / "src" / "a" / "__init__.py").write_text("")
        (tmp_path / "src" / "b").mkdir()
        (tmp_path / "src" / "b" / "__init__.py").write_text("")
        (tmp_path / "src" / "single.py").write_text("")
        (tmp_path / "src" / "notes").mkdir()
        (tmp_path / "tool.py").write_text("")

        assert installed_sources(tmp_path, ["src/a"]) == (["a"], [str(tmp_path / "src")])
        assert installed_sources(tmp_path, ["src"]) == (
            ["a", "b", "single"],
            [str(tmp_path / "src")],
        )
        assert installed_sources(tmp_path, ["tool.py", "pkgname"]) == (
            ["tool", "pkgname"],
            [str(tmp_path), str(tmp_path / "src")],
        )


class TestTheRcfileIsWrittenOffTheEventLoop:
    """The async executors await the rcfile, bounded by a timeout and the deadline (#312)."""

    @staticmethod
    def _slow(monkeypatch, seconds: float) -> None:
        import sys

        from testudos import coverage

        code = f"import time; time.sleep({seconds}); print('[run]')"
        monkeypatch.setattr(coverage, "coverage_python", lambda: [sys.executable, "-c", code])

    async def test_packages_write_theirs_concurrently(self, tmp_path, monkeypatch):
        import asyncio
        import time

        from testudos.coverage import write_run_config_async

        self._slow(monkeypatch, 0.6)
        dirs = [tmp_path / name for name in ("a", "b", "c")]
        for d in dirs:
            d.mkdir()

        start = time.monotonic()
        written = await asyncio.gather(*(write_run_config_async(d) for d in dirs))
        elapsed = time.monotonic() - start

        assert elapsed < 1.5, f"{elapsed:.1f}s: serialised, not concurrent"
        assert all("[run]" in path.read_text() for path in written)

    async def test_a_hung_reader_gives_way_to_its_timeout(self, tmp_path, monkeypatch):
        import time

        from testudos.coverage import write_run_config_async

        self._slow(monkeypatch, 30)
        start = time.monotonic()

        path = await write_run_config_async(tmp_path, timeout=0.3)

        assert time.monotonic() - start < 5
        assert "timed out after 0.3s" in path.read_text()
        assert "subprocess" in path.read_text(), "still measures subprocesses"

    async def test_the_runs_deadline_caps_it(self, tmp_path, monkeypatch):
        import time

        from testudos.executor import _prepare_coverage_async
        from testudos.plan import RunPlan

        self._slow(monkeypatch, 30)
        plan = RunPlan(
            working_dir=tmp_path,
            versions=["3.12"],
            coverage=True,
            deadline_at=time.monotonic() + 0.3,
        )
        start = time.monotonic()

        await _prepare_coverage_async(plan)

        assert time.monotonic() - start < 5


class TestAnUnreadProjectConfigIsReported:
    async def test_the_reason_is_found(self, tmp_path):
        from testudos import coverage

        with patch.object(coverage, "coverage_python", return_value=["/nonexistent/uv"]):
            await coverage.write_run_config_async(tmp_path)

        assert coverage.run_config_problem(tmp_path)

    async def test_a_malformed_project_config_is_found(self, tmp_path):
        """The reader ran, but the project's own config would not read."""
        from testudos import coverage

        (tmp_path / "pyproject.toml").write_text('[tool.coverage.report]\nexclude_also = ["("]\n')
        await coverage.write_run_config_async(tmp_path)

        assert "exclude_also" in (coverage.run_config_problem(tmp_path) or "")

    async def test_a_reason_over_several_lines_leaves_a_readable_rcfile(self, tmp_path):
        """configparser's message for a key before any section runs over lines."""
        from testudos import coverage

        (tmp_path / ".coveragerc").write_text("branch = true\n[run]\n")
        rcfile = await coverage.write_run_config_async(tmp_path)

        assert "no section headers" in (coverage.run_config_problem(tmp_path) or "")
        assert "subprocess" in TestSubprocessMeasurementConfig._read_back(rcfile).patch

    async def test_a_reason_over_several_lines_from_testudos_leaves_a_readable_rcfile(
        self, tmp_path
    ):
        from testudos import coverage

        with patch.object(coverage, "_run_process_async", side_effect=OSError("one\ntwo")):
            rcfile = await coverage.write_run_config_async(tmp_path)

        assert coverage.run_config_problem(tmp_path) == "one two"
        assert "subprocess" in TestSubprocessMeasurementConfig._read_back(rcfile).patch

    def test_both_writers_say_it_the_same_way(self):
        from testudos import _rcfile, coverage

        assert _rcfile.UNREAD_CONFIG == coverage._UNREAD_CONFIG

    async def test_a_config_that_was_read_has_none(self, tmp_path):
        from testudos import coverage

        await coverage.write_run_config_async(tmp_path)

        assert coverage.run_config_problem(tmp_path) is None

    def test_no_rcfile_has_none(self, tmp_path):
        from testudos import coverage

        assert coverage.run_config_problem(tmp_path) is None


class TestHostCoverageCommandsAreBounded:
    """A host coverage command is stopped, tree and all, on a timeout or a cancel."""

    @staticmethod
    def _tree(tmp_path):
        """A command whose child outlives it unless its group is signalled.

        Python rather than sh: a non-interactive shell starts a background
        child with SIGINT ignored, so a cancellation's SIGINT would never
        reach it and only the SIGKILL fallback would. The arguments combine
        appends land in sys.argv, unread. The pid file is written aside and
        renamed into place, so a stop landing mid-write leaves no half of it.
        """
        pid_file = tmp_path / "grandchild.pid"
        script = (
            "import os, pathlib, subprocess; "
            "child = subprocess.Popen(['sleep', '30']); "
            f"aside = pathlib.Path({str(pid_file)!r} + '.tmp'); "
            "aside.write_text(str(child.pid)); "
            f"os.replace(aside, {str(pid_file)!r}); "
            "child.wait()"
        )
        return [sys.executable, "-c", script], pid_file

    @staticmethod
    async def _started(pid_file) -> None:
        """Wait, bounded, until the command has started its grandchild."""
        import time

        deadline = time.monotonic() + 30
        while not pid_file.exists():
            assert time.monotonic() < deadline, "the command never started its grandchild"
            await asyncio.sleep(0.05)

    @staticmethod
    def _dead(pid_file) -> bool:
        import os
        import time

        pid = int(pid_file.read_text())
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    @staticmethod
    def _data(tmp_path):
        data = tmp_path / ".coverage.3.12"
        data.write_text("")
        return data

    async def test_a_timeout_stops_the_tree(self, tmp_path, monkeypatch):
        """Within the grace period: the signal to the group stops it, not the SIGKILL after.

        The timeout runs from the start, so it cannot wait for the tree the
        way a cancellation can: it is long enough for the grandchild to start
        on a runner busy with every version's suite at once.
        """
        import time

        from testudos import coverage
        from testudos.tools import TERMINATE_GRACE_PERIOD

        timeout = 2.0
        monkeypatch.setattr(coverage, "COVERAGE_COMMAND_TIMEOUT", timeout)
        argv, pid_file = self._tree(tmp_path)
        start = time.monotonic()
        result = await coverage.run_coverage_combine(
            tmp_path, [self._data(tmp_path)], command=CoverageCommand(argv)
        )

        assert result.error == f"coverage combine timed out after {timeout:g}s and was stopped"
        assert time.monotonic() - start < timeout + TERMINATE_GRACE_PERIOD
        assert pid_file.exists(), f"the grandchild had not started {timeout:g}s in"
        assert self._dead(pid_file)

    async def test_a_cancellation_stops_the_tree(self, tmp_path):
        """Within the grace period: the SIGINT stops it, not the SIGKILL after."""
        import time

        from testudos import coverage
        from testudos.tools import TERMINATE_GRACE_PERIOD

        argv, pid_file = self._tree(tmp_path)
        combine = asyncio.create_task(
            coverage.run_coverage_combine(
                tmp_path, [self._data(tmp_path)], command=CoverageCommand(argv)
            )
        )
        await self._started(pid_file)
        start = time.monotonic()
        combine.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(combine, timeout=30)

        assert time.monotonic() - start < TERMINATE_GRACE_PERIOD
        assert self._dead(pid_file)

    async def test_every_command_runs_in_the_environment_it_is_given(self, tmp_path):
        """Combine, each report and the summary: the plugins run in each (#446)."""
        from testudos import coverage

        seen = tmp_path / "seen"
        script = (
            "import os, pathlib; "
            f"p = pathlib.Path({str(seen)!r}); "
            "p.write_text(p.read_text() + os.environ.get('UV_INDEX_X_PASSWORD', '-') "
            "if p.exists() else os.environ.get('UV_INDEX_X_PASSWORD', '-'))"
        )
        command = CoverageCommand([sys.executable, "-c", script], env={"PATH": os.environ["PATH"]})
        data = self._data(tmp_path)

        with patch.dict(os.environ, {"UV_INDEX_X_PASSWORD": "s"}):
            await coverage.run_coverage_combine(tmp_path, [data], command=command)
            await coverage.generate_coverage_report(tmp_path, data, ["xml"], command=command)

        assert seen.read_text() == "---"  # combine, the xml report, the summary

    async def test_a_timeout_says_what_uv_last_printed(self, tmp_path, monkeypatch):
        from testudos import coverage

        stuck = _Outcome(-1, None, "Retrying index.example (attempt 3)\n", 600.0, timed_out=True)
        monkeypatch.setattr(coverage, "_run_process_async", AsyncMock(return_value=stuck))

        result = await coverage.run_coverage_combine(tmp_path, [self._data(tmp_path)])

        assert result.error == (
            "coverage combine timed out after 600s and was stopped: "
            "Retrying index.example (attempt 3)"
        )

    @pytest.mark.parametrize(
        ("outcome", "error"),
        [
            (_Outcome(-1, None, None, 0.0, timed_out=True), "timed out after 600s"),
            (_Outcome(-1, None, None, 0.0, missing=True), "uv not found"),
            (
                _Outcome(-1, None, None, 0.0, no_directory=Path("/gone")),
                "The directory to run in does not exist: /gone",
            ),
        ],
        ids=["timed-out", "no-uv", "no-directory"],
    )
    async def test_every_command_says_why_it_did_not_finish(
        self, tmp_path, monkeypatch, outcome, error
    ):
        from testudos import coverage

        monkeypatch.setattr(coverage, "_run_process_async", AsyncMock(return_value=outcome))
        data = self._data(tmp_path)

        combined = await coverage.run_coverage_combine(tmp_path, [data])
        reported = await coverage.generate_coverage_report(tmp_path, data, ["xml"])
        rcfile = await coverage.write_run_config_async(tmp_path)

        assert not combined.success and error in (combined.error or "")
        assert not reported.success and error in (reported.error or "")
        if not outcome.timed_out:  # the rcfile names its own, shorter, timeout
            assert error in (coverage.run_config_problem(tmp_path) or "")
        assert "subprocess" in rcfile.read_text()

    def test_reporting_stops_its_grace_past_the_deadline(self, tmp_path, monkeypatch):
        import time

        from testudos import coverage_cli

        async def slow(*_args, **_kwargs):
            await asyncio.sleep(30)

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", slow)
        monkeypatch.setattr(coverage_cli, "REPORTING_GRACE", 0.3)
        start = time.monotonic()

        result = report_coverage_of({"pkg": tmp_path}, deadline_at=time.monotonic())["pkg"]

        assert time.monotonic() - start < 5
        assert not result.success
        assert result.error == coverage_cli.COVERAGE_DEADLINE_MESSAGE

    def test_a_deadline_the_tests_ran_into_still_gets_a_report(self, tmp_path, monkeypatch):
        """The deadline stops the tests; what ran is still reported."""
        import time

        from testudos import coverage_cli

        reported = CoverageResult(success=True)

        async def quick(*_args, **_kwargs):
            return reported

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", quick)

        result = report_coverage_of({"pkg": tmp_path}, deadline_at=time.monotonic() - 1)["pkg"]

        assert result is reported

    def test_past_the_grace_nothing_is_reported(self, tmp_path, monkeypatch):
        import time

        from testudos import coverage_cli

        called = []

        async def record(*args, **_kwargs):
            called.append(args)

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", record)

        result = report_coverage_of(
            {"pkg": tmp_path}, deadline_at=time.monotonic() - coverage_cli.REPORTING_GRACE - 1
        )["pkg"]

        assert not result.success and not called

    @pytest.mark.parametrize("deadline_in", [None, 3600.0])
    def test_a_timeout_from_inside_is_not_the_deadline(self, tmp_path, monkeypatch, deadline_in):
        import time

        from testudos import coverage_cli

        async def times_out(*_args, **_kwargs):
            raise TimeoutError("a read that stalled")

        monkeypatch.setattr(coverage_cli, "handle_coverage_reporting_async", times_out)

        result = report_coverage_of(
            {"pkg": tmp_path},
            deadline_at=None if deadline_in is None else time.monotonic() + deadline_in,
        )["pkg"]

        assert not result.success
        assert result.error == "Failed to report coverage: a read that stalled"


class TestTheStateDirectoryIgnoresItself:
    """.testudos/ is run output: never in `git status`, never committed."""

    def test_creating_it_writes_a_gitignore(self, tmp_path):
        from testudos.coverage import ensure_coverage_dir

        ensure_coverage_dir(tmp_path)

        assert (tmp_path / ".testudos" / ".gitignore").read_text().splitlines()[-1] == "*"

    def test_an_existing_gitignore_is_left_alone(self, tmp_path):
        from testudos.coverage import ensure_state_dir

        (tmp_path / ".testudos").mkdir()
        (tmp_path / ".testudos" / ".gitignore").write_text("mine\n")

        ensure_state_dir(tmp_path)

        assert (tmp_path / ".testudos" / ".gitignore").read_text() == "mine\n"

    @pytest.mark.parametrize(
        ("report", "ignored"),
        [
            ("pkg/.testudos/junit/3.12.xml", "pkg/.testudos"),
            (".testudos/junit/libs-core/3.12.xml", ".testudos"),
            ("reports/3.12.xml", None),
        ],
    )
    def test_output_inside_it_marks_it(self, tmp_path, report, ignored):
        from testudos.coverage import ignore_state_dir_of

        ignore_state_dir_of(tmp_path / report)

        found = sorted(p.parent.relative_to(tmp_path) for p in tmp_path.rglob(".gitignore"))
        assert found == ([Path(ignored)] if ignored else [])

    def test_marking_it_never_fails_the_writer(self, tmp_path, monkeypatch):
        from testudos import coverage

        def unwritable(_working_dir, **_kwargs):
            raise PermissionError("read-only checkout")

        monkeypatch.setattr(coverage, "ensure_state_dir", unwritable)

        coverage.ignore_state_dir_of(tmp_path / ".testudos" / "junit" / "3.12.xml")

    @pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
    def test_git_does_not_see_it(self, tmp_path):
        from testudos.coverage import ensure_coverage_dir

        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        (ensure_coverage_dir(tmp_path) / ".coverage.3.12").write_text("")

        status = subprocess.run(
            ["git", "-C", str(tmp_path), "status", "--porcelain", "--untracked-files=all"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert status.stdout == ""


class TestTheProjectsOwnThreshold:
    """With no threshold of testudos' own, the project's `[report] fail_under` applies (#374).

    coverage is always run with `--fail-under=0`, so a project gating on its
    coverage configuration passed at any percentage.
    """

    @staticmethod
    async def _report(tmp_path, rcfile: str | None, fail_under: float | None = None):
        measured = TestTerminalReportsProduceOutput._measured_project(tmp_path)
        shutil.copy(measured, get_coverage_data_path(tmp_path, "3.13"))
        if rcfile is not None:
            run_config_path(tmp_path).write_text(rcfile)
        return await handle_coverage_reporting_async(
            tmp_path, ["3.13"], ["term"], fail_under, quiet=True, output=Output()
        )

    @pytest.mark.parametrize(
        ("rcfile", "expected"),
        [
            ("[report]\nfail_under = 95\n", 95.0),
            ("[report]\nfail_under = 87.5\n", 87.5),
            ("[report]\nfail_under = 0\n", None),
            ("[report]\nfail_under = high\n", None),
            ("[run]\nbranch = True\n", None),
            (None, None),
        ],
    )
    def test_it_is_read_from_the_runs_rcfile(self, tmp_path, rcfile, expected):
        ensure_coverage_dir(tmp_path)
        if rcfile is not None:
            run_config_path(tmp_path).write_text(rcfile)

        assert run_config_fail_under(tmp_path) == expected

    async def test_a_run_below_it_fails(self, tmp_path):
        result = await self._report(tmp_path, "[report]\nfail_under = 99\n")

        assert not result.success
        assert result.error is not None and "below threshold 99.0%" in result.error

    async def test_a_run_above_it_passes(self, tmp_path):
        result = await self._report(tmp_path, "[report]\nfail_under = 10\n")

        assert result.success, result.error

    async def test_testudos_own_threshold_wins(self, tmp_path):
        result = await self._report(tmp_path, "[report]\nfail_under = 99\n", fail_under=10)

        assert result.success, result.error

    async def test_without_either_there_is_no_gate(self, tmp_path):
        result = await self._report(tmp_path, None)

        assert result.success, result.error
