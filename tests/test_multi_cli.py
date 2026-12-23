"""Tests for the multi-package half of the CLI.

Routing into this path, its dry-run rendering and its failure branches were
untested — the region the coverage gap in #57 named first, and where the
per-package coverage bug (#51) lived.
"""

import asyncio
import json
import re
import signal
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import typer
from rich.console import Console
from typer.testing import CliRunner

from testudos import multi_cli, ui
from testudos.cli import app
from testudos.coverage import (
    CoverageResult,
    CoverageSummary,
    ensure_coverage_dir,
    get_coverage_data_path,
)
from testudos.executor import Cause, Ending, TestResult, TestStatus, deadline_skipped
from testudos.multi_cli import (
    WorkspaceRequest,
    _package_plans,
    _run_multi_package_with_display_async,
    _show_failed_output,
    run_workspace,
)
from testudos.multi_runner import MultiPackageRunner
from testudos.output import SCHEMA_VERSION, build_dry_run_json
from testudos.plan import CommandValidationError, RunOptions, RunPlan
from testudos.runner import TestRunner
from testudos.versions import SupportedVersion, VersionSource
from testudos.workspace import PackageResult, PackageSpec, WorkspaceConfig, WorkspaceResult

runner = CliRunner()


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from text."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


@pytest.fixture
def packages(tmp_path):
    """Two importable packages pinned to one version, so no API is needed."""
    made = []
    for name in ("pkg-a", "pkg-b"):
        pkg = tmp_path / name
        pkg.mkdir()
        (pkg / "pyproject.toml").write_text(
            f"""[project]
name = "{name}"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
"""
        )
        made.append(pkg)
    return made


def passing_result(packages, version="3.11"):
    """A WorkspaceResult in which every package passed."""
    return WorkspaceResult(
        package_results={
            pkg.name: PackageResult(
                package=PackageSpec(path=pkg),
                results={version: TestResult(version=version, ending=Ending.PASSED, return_code=0)},
            )
            for pkg in packages
        }
    )


def failing_result(packages, version="3.11"):
    """A WorkspaceResult in which every package failed, with output."""
    return WorkspaceResult(
        package_results={
            pkg.name: PackageResult(
                package=PackageSpec(path=pkg),
                results={
                    version: TestResult(
                        version=version, ending=Ending.FAILED, return_code=1, output="assert 1 == 2"
                    )
                },
            )
            for pkg in packages
        }
    )


class TestMultiPackageRouting:
    """Every run goes through run_workspace; one named package is `single` (#216)."""

    def test_a_discovered_single_package_is_still_a_workspace(self, packages, tmp_path):
        """--discover reports as a workspace however many packages it finds."""
        packages[1].rename(tmp_path / "elsewhere-b")
        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            runner.invoke(app, ["run", str(tmp_path), "--discover"])

        assert mock_run.call_args.args[0].single is False

    def test_two_explicit_packages_route_to_the_workspace(self, packages):
        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            result = runner.invoke(app, ["run", str(packages[0]), "--package", str(packages[1])])

        assert result.exit_code == 0
        request = mock_run.call_args.args[0]
        assert [p.name for p in request.paths] == ["pkg-a", "pkg-b"]

    def test_package_options_alone_do_not_add_the_current_directory(self, packages, monkeypatch):
        """--package names the packages; the cwd is not silently one of them."""
        elsewhere = packages[0].parent / "not-a-package"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)

        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            result = runner.invoke(
                app,
                ["run", "--package", str(packages[0]), "--package", str(packages[1])],
            )

        assert result.exit_code == 0
        request = mock_run.call_args.args[0]
        assert [p.name for p in request.paths] == ["pkg-a", "pkg-b"]

    def test_a_named_current_directory_is_still_tested(self, packages, monkeypatch):
        """`testudos run . --package ./other` means both, and still does."""
        monkeypatch.chdir(packages[0])

        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            result = runner.invoke(app, ["run", ".", "--package", str(packages[1])])

        assert result.exit_code == 0
        request = mock_run.call_args.args[0]
        assert [p.name for p in request.paths] == ["pkg-a", "pkg-b"]

    def test_one_package_option_is_a_single_package_run(self, packages, monkeypatch):
        """One --package is one package, not that package plus the cwd."""
        monkeypatch.chdir(packages[0])

        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            result = runner.invoke(app, ["run", "--package", str(packages[1]), "--dry-run"])

        assert result.exit_code == 0
        request = mock_run.call_args.args[0]
        assert request.paths == [packages[1].resolve()]
        assert request.single is True

    def test_bare_run_still_tests_the_current_directory(self, packages, monkeypatch):
        """No positional and no --package still means "test where I am"."""
        monkeypatch.chdir(packages[0])

        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            result = runner.invoke(app, ["run", "--dry-run"])

        assert result.exit_code == 0
        request = mock_run.call_args.args[0]
        assert request.paths == [packages[0].resolve()]
        assert request.single is True

    def test_discover_routes_to_the_workspace(self, packages, tmp_path):
        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            result = runner.invoke(app, ["run", str(tmp_path), "--discover"])

        assert result.exit_code == 0
        request = mock_run.call_args.args[0]
        assert sorted(p.name for p in request.paths) == ["pkg-a", "pkg-b"]

    def test_discover_keeps_an_additional_package(self, packages, tmp_path):
        """Regression: --package ("additional package path(s)") was dropped."""
        other = tmp_path / "elsewhere" / "pkg-c"
        other.mkdir(parents=True)
        (other / "pyproject.toml").write_text('[project]\nname = "pkg-c"\n')
        discover_root = packages[0].parent / "root"
        discover_root.mkdir()
        packages[0].rename(discover_root / "pkg-a")

        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            result = runner.invoke(
                app, ["run", str(discover_root), "--discover", "--package", str(other)]
            )

        assert result.exit_code == 0
        request = mock_run.call_args.args[0]
        assert [p.name for p in request.paths] == ["pkg-a", "pkg-c"]

    def test_discover_does_not_test_a_named_package_twice(self, packages, tmp_path):
        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            result = runner.invoke(
                app, ["run", str(tmp_path), "--discover", "--package", str(packages[0])]
            )

        assert result.exit_code == 0
        request = mock_run.call_args.args[0]
        assert sorted(p.name for p in request.paths) == ["pkg-a", "pkg-b"]

    def test_the_same_directory_twice_is_one_package(self, packages, monkeypatch):
        """Regression: `run . --package .` aborted on "Duplicate package name"."""
        monkeypatch.chdir(packages[0])

        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            result = runner.invoke(app, ["run", ".", "--package", ".", "--dry-run"])

        assert result.exit_code == 0
        request = mock_run.call_args.args[0]
        assert request.paths == [packages[0].resolve()]
        assert request.single is True

    def test_discover_with_no_packages_is_an_error(self, tmp_path):
        result = runner.invoke(app, ["run", str(tmp_path), "--discover"])

        assert result.exit_code == 4
        assert "No packages found" in strip_ansi(result.stderr)

    def test_cli_options_reach_the_request(self, packages):
        """The request carries user intent, unmerged with any config."""
        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            runner.invoke(
                app,
                [
                    "run",
                    str(packages[0]),
                    "--package",
                    str(packages[1]),
                    "--parallel",
                    "--max-concurrency",
                    "4",
                    "--timeout",
                    "0",
                    "--quiet",
                ],
            )

        request = mock_run.call_args.args[0]
        assert request.options.parallel is True
        assert request.options.max_concurrency == 4
        assert request.options.timeout == 0
        assert request.quiet is True

    def test_no_timeout_survives_the_trip_to_the_workspace(self, packages):
        """`--timeout 0` must not arrive as "said nothing".

        A package configuring its own timeout then had that timeout applied,
        because nothing downstream could tell "disabled" from "unset".
        """
        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            runner.invoke(
                app, ["run", str(packages[0]), "--package", str(packages[1]), "--timeout", "0"]
            )

        assert mock_run.call_args.args[0].options.timeout == 0


class TestWorkspaceDryRun:
    """A workspace dry-run describes the run without executing anything."""

    def test_lists_packages_and_settings(self, packages):
        request = WorkspaceRequest(
            paths=packages,
            options=RunOptions(parallel=True, max_concurrency=3, dry_run=True),
        )

        run_workspace(request)  # does not raise

    def test_reports_the_timeout_the_cli_asked_for(self, packages, capsys):
        request = WorkspaceRequest(paths=packages, options=RunOptions(dry_run=True, timeout=0))

        run_workspace(request)

        assert "disabled" in strip_ansi(capsys.readouterr().out)

    def test_says_the_default_when_nothing_configures_a_timeout(self, packages, capsys):
        """No flag and no package setting is the default timeout (#219)."""
        request = WorkspaceRequest(paths=packages, options=RunOptions(dry_run=True))

        run_workspace(request)

        assert "Timeout: 1800s per version" in strip_ansi(capsys.readouterr().out)

    def test_says_disabled_when_every_package_disables_it(self, tmp_path, capsys):
        paths = []
        for name in ("a", "b"):
            pkg = tmp_path / name
            pkg.mkdir()
            (pkg / "pyproject.toml").write_text(
                f'[project]\nname = "{name}"\nversion = "0"\nrequires-python = ">=3.11"\n'
                '[tool.testudos]\npython-versions = ["3.11"]\ntimeout = 0\n'
            )
            paths.append(pkg)

        run_workspace(WorkspaceRequest(paths=paths, options=RunOptions(dry_run=True)))

        assert "Timeout: disabled" in strip_ansi(capsys.readouterr().out)


class TestWorkspaceDryRunShowsCommands:
    """The commands are what a workspace dry-run is for.

    Per-package configuration -- a differing test-command,
    test-dependencies, index settings -- is invisible in the workspace
    settings block, and the text rendering stopped at the version list. The
    JSON rendering carried the commands all along.
    """

    @pytest.fixture
    def differing_packages(self, tmp_path):
        made = []
        for name, extra in (
            ("pkg-a", 'test-command = "pytest"\ntest-args = ["-v"]\n'),
            ("pkg-b", 'test-command = "nose2"\ntest-dependencies = ["pytest-mock"]\n'),
        ):
            pkg = tmp_path / name
            pkg.mkdir()
            (pkg / "pyproject.toml").write_text(
                f"""[project]
name = "{name}"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
{extra}"""
            )
            made.append(pkg)
        return made

    def _dry_run(self, paths, capsys):
        request = WorkspaceRequest(paths=paths, options=RunOptions(dry_run=True))
        run_workspace(request)
        return strip_ansi(capsys.readouterr().out).replace("\n", "")

    def test_a_bracketed_extra_survives_the_rendering(self, packages, capsys):
        """Regression: `pkg[extra]` was printed as `pkg`, a markup tag eaten."""
        request = WorkspaceRequest(
            paths=packages,
            options=RunOptions(dry_run=True, test_dependencies=["pytest-foo[bar]"]),
        )

        run_workspace(request)

        assert "'pytest-foo[bar]'" in strip_ansi(capsys.readouterr().out)

    def test_each_package_shows_its_own_command(self, differing_packages, capsys):
        output = self._dry_run(differing_packages, capsys)

        assert "Commands that would be executed" in output
        assert "pytest -v" in output
        assert "nose2" in output
        assert "pytest-mock" in output

    def test_both_renderings_come_from_the_same_plans(self, differing_packages, capsys):
        """The text output wraps, so compare the source rather than the pixels."""
        request = WorkspaceRequest(
            paths=differing_packages, options=RunOptions(dry_run=True), format="json"
        )
        run_workspace(request)
        payload = json.loads(capsys.readouterr().out)

        multi_runner = MultiPackageRunner(config=WorkspaceConfig.from_paths(differing_packages))
        plans = _package_plans(multi_runner, RunOptions(dry_run=True))

        for name in ("pkg-a", "pkg-b"):
            plan, error = plans[name]
            assert error is None
            assert plan is not None
            assert plan.commands == payload["packages"][name]["commands"]

    def test_a_package_that_cannot_be_planned_shows_why_instead(self, tmp_path, capsys):
        good = tmp_path / "good"
        good.mkdir()
        (good / "pyproject.toml").write_text(
            '[project]\nname = "good"\nrequires-python = ">=3.11"\nversion = "0.1.0"\n'
            '\n[tool.testudos]\npython-versions = ["3.11"]\n'
        )
        bad = tmp_path / "bad"
        bad.mkdir()
        (bad / "pyproject.toml").write_text(
            '[project]\nname = "bad"\nrequires-python = ">=99.0"\nversion = "0.1.0"\n'
        )

        with pytest.raises(typer.Exit):
            self._dry_run([good, bad], capsys)

        output = strip_ansi(capsys.readouterr().out).replace("\n", "")
        assert "Cannot be planned" in output

    def test_a_plan_that_will_not_build_is_that_package_s_error(self, differing_packages, capsys):
        """Building a plan renders the argv, so it can reject the command."""
        request = WorkspaceRequest(paths=differing_packages, options=RunOptions(dry_run=True))

        with patch(
            "testudos.multi_cli.RunPlan.from_options",
            side_effect=CommandValidationError("shell metacharacters are not allowed"),
        ):
            with pytest.raises(typer.Exit) as exc:
                run_workspace(request)

        output = strip_ansi(capsys.readouterr().out).replace("\n", "")
        assert exc.value.exit_code == 4
        assert "Cannot be planned" in output
        assert "shell metacharacters" in output

    def test_the_json_rendering_records_it_too(self, differing_packages, capsys):
        request = WorkspaceRequest(
            paths=differing_packages, options=RunOptions(dry_run=True), format="json"
        )

        with patch(
            "testudos.multi_cli.RunPlan.from_options",
            side_effect=CommandValidationError("shell metacharacters are not allowed"),
        ):
            with pytest.raises(typer.Exit):
                run_workspace(request)

        payload = json.loads(capsys.readouterr().out)
        assert "shell metacharacters" in payload["packages"]["pkg-a"]["error"]


class TestWorkspaceJsonFormat:
    """--format json for a workspace (#58): previously rejected outright."""

    def test_dry_run_json_lists_every_package(self, packages, capsys):
        request = WorkspaceRequest(paths=packages, options=RunOptions(dry_run=True), format="json")

        run_workspace(request)

        import json

        payload = json.loads(capsys.readouterr().out)
        assert payload["dry_run"] is True
        assert set(payload["packages"]) == {"pkg-a", "pkg-b"}
        assert payload["packages"]["pkg-a"]["versions"] == ["3.11"]

    def test_dry_run_json_carries_the_schema(self, packages, capsys):
        """The workspace dry-run payload was the other one missing it."""
        request = WorkspaceRequest(paths=packages, options=RunOptions(dry_run=True), format="json")

        run_workspace(request)

        payload = json.loads(capsys.readouterr().out)
        assert payload["schema"] == SCHEMA_VERSION
        assert payload["dry_run"] is True

    def test_dry_run_json_prints_no_rich_text(self, packages, capsys):
        request = WorkspaceRequest(paths=packages, options=RunOptions(dry_run=True), format="json")

        run_workspace(request)

        assert "Dry run mode" not in capsys.readouterr().out

    def test_run_json_reports_every_package_with_no_rich_text(self, packages, capsys):
        request = WorkspaceRequest(paths=packages, options=RunOptions(), format="json")

        with patch(
            "testudos.multi_cli.MultiPackageRunner.run_all",
            return_value=passing_result(packages),
        ):
            run_workspace(request)

        import json

        out = capsys.readouterr().out
        assert "Testing" not in out
        payload = json.loads(out)
        assert payload["success"] is True
        assert set(payload["packages"]) == {pkg.name for pkg in packages}

    def test_run_json_exits_one_on_a_failing_package(self, packages, capsys):
        request = WorkspaceRequest(paths=packages, options=RunOptions(), format="json")

        with patch(
            "testudos.multi_cli.MultiPackageRunner.run_all",
            return_value=failing_result(packages),
        ):
            with pytest.raises(typer.Exit) as exc:
                run_workspace(request)

        assert exc.value.exit_code == 1
        import json

        payload = json.loads(capsys.readouterr().out)
        assert payload["success"] is False


def _passing_run_async(version="3.11"):
    """A TestRunner.run_async stand-in whose single version passes."""
    return AsyncMock(
        return_value={version: TestResult(version=version, ending=Ending.PASSED, return_code=0)}
    )


class TestUnplannablePackage:
    """One package that cannot be planned must not take the workspace down."""

    @pytest.fixture
    def mixed(self, tmp_path):
        """One runnable package and one whose requires-python matches nothing."""
        good = tmp_path / "goodpkg"
        good.mkdir()
        (good / "pyproject.toml").write_text(
            '[project]\nname = "goodpkg"\nrequires-python = ">=3.11"\nversion = "0.1.0"\n'
            '\n[tool.testudos]\npython-versions = ["3.11"]\n'
        )
        bad = tmp_path / "badpkg"
        bad.mkdir()
        (bad / "pyproject.toml").write_text(
            '[project]\nname = "badpkg"\nrequires-python = ">=99.0"\nversion = "0.1.0"\n'
        )
        return [good, bad]

    def _run(self, mixed, **kwargs):
        request = WorkspaceRequest(paths=mixed, options=RunOptions(), **kwargs)
        with patch("testudos.runner.TestRunner.run_async", _passing_run_async()):
            with pytest.raises(typer.Exit) as exc:
                run_workspace(request)
        return exc.value.exit_code

    def test_the_other_package_still_runs_and_the_run_exits_usage(self, mixed, capsys):
        exit_code = self._run(mixed)

        out = strip_ansi(capsys.readouterr().out)
        assert exit_code == 4
        assert "1/2 packages passed" in out
        assert "1 could not be planned" in out

    def test_the_unplannable_package_is_named_with_its_reason(self, mixed, capsys):
        self._run(mixed)

        out = strip_ansi(capsys.readouterr().out)
        assert "badpkg" in out
        assert "requires-python" in out

    def test_the_reason_survives_quiet(self, mixed, capsys):
        """--quiet drops captured test output, not the reason a package never ran."""
        self._run(mixed, quiet=True)

        out = strip_ansi(capsys.readouterr().out)
        assert out.count("requires-python") == 1

    def test_dry_run_names_the_package_and_exits_usage(self, mixed, capsys):
        request = WorkspaceRequest(paths=mixed, options=RunOptions(dry_run=True))

        with pytest.raises(typer.Exit) as exc:
            run_workspace(request)

        out = strip_ansi(capsys.readouterr().out)
        assert exc.value.exit_code == 4
        assert "Cannot be planned" in out
        assert "3.11" in out  # the good package's plan is still shown

    def test_json_run_carries_the_error_per_package(self, mixed, capsys):
        request = WorkspaceRequest(paths=mixed, options=RunOptions(), format="json")

        with patch("testudos.runner.TestRunner.run_async", _passing_run_async()):
            with pytest.raises(typer.Exit):
                run_workspace(request)

        payload = json.loads(capsys.readouterr().out)
        assert payload["success"] is False
        assert payload["packages"]["goodpkg"]["success"] is True
        assert "error" not in payload["packages"]["goodpkg"]
        assert payload["packages"]["badpkg"]["success"] is False
        assert "requires-python" in payload["packages"]["badpkg"]["error"]
        assert payload["summary"]["errored_packages"] == 1


class TestWorkspaceCoverageSourceWarning:
    """The check the single-package path runs, which the workspace lacked.

    Coverage collects nothing from a source that does not exist, so the run
    would pass its tests and then fail its report with "No data to report" --
    warned when a package is tested on its own, silent when it is tested
    alongside its neighbours. It now stops the run in both.
    """

    @pytest.fixture
    def packages_with_bad_source(self, tmp_path):
        made = []
        for name in ("pkg-a", "pkg-b"):
            pkg = tmp_path / name
            pkg.mkdir()
            (pkg / "pyproject.toml").write_text(
                f"""[project]
name = "{name}"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
coverage = true
coverage-source = ["missing-{name}"]
"""
            )
            made.append(pkg)
        return made

    def _dry_run(self, paths, capsys, **kwargs):
        request = WorkspaceRequest(
            paths=paths, options=RunOptions(dry_run=True, **kwargs), format="text"
        )
        try:
            run_workspace(request)
        except typer.Exit as exit_signal:
            self.exit_code = exit_signal.exit_code
        else:
            self.exit_code = 0
        captured = capsys.readouterr()
        # Both streams: the plan goes to stdout, errors to stderr.
        return strip_ansi(captured.out + captured.err).replace("\n", " ")

    def test_every_package_with_a_missing_source_is_named(self, packages_with_bad_source, capsys):
        output = self._dry_run(packages_with_bad_source, capsys)

        assert self.exit_code == 4
        assert "pkg-a: Coverage source not found: missing-pkg-a" in output
        assert "pkg-b: Coverage source not found: missing-pkg-b" in output

    def test_a_source_that_exists_is_not_warned_about(self, packages_with_bad_source, capsys):
        for pkg in packages_with_bad_source:
            (pkg / f"missing-{pkg.name}").mkdir()

        assert "not found" not in self._dry_run(packages_with_bad_source, capsys)
        assert self.exit_code == 0

    def test_a_cli_source_overrides_the_configured_one(self, packages_with_bad_source, capsys):
        """--coverage-source wins, so it is what gets checked."""
        output = self._dry_run(packages_with_bad_source, capsys, coverage_source=["also-missing"])

        assert "also-missing" in output
        assert "missing-pkg-a" not in output

    def test_json_mode_stays_pure_json(self, packages_with_bad_source, capsys):
        for pkg in packages_with_bad_source:
            (pkg / f"missing-{pkg.name}").mkdir()
        request = WorkspaceRequest(
            paths=packages_with_bad_source,
            options=RunOptions(dry_run=True),
            format="json",
        )

        run_workspace(request)

        # Parsing is the assertion: a warning printed to stdout would break it.
        assert json.loads(capsys.readouterr().out)["dry_run"] is True

    def test_a_package_without_coverage_is_not_warned_about(self, tmp_path, capsys):
        pkg = tmp_path / "no-coverage"
        pkg.mkdir()
        (pkg / "pyproject.toml").write_text(
            """[project]
name = "no-coverage"
requires-python = ">=3.11"
version = "0.1.0"

[tool.testudos]
python-versions = ["3.11"]
coverage-source = ["missing"]
"""
        )
        other = tmp_path / "other"
        other.mkdir()
        (other / "pyproject.toml").write_text(
            '[project]\nname = "other"\nrequires-python = ">=3.11"\nversion = "0.1.0"\n'
            '\n[tool.testudos]\npython-versions = ["3.11"]\n'
        )

        assert "not found" not in self._dry_run([pkg, other], capsys)


class TestWorkspaceErrorsStayOffStdout:
    """The workspace path keeps the same promise the single-package one does."""

    def test_an_execution_failure_leaves_json_on_stdout(self, packages, capsys):
        request = WorkspaceRequest(paths=packages, options=RunOptions(), format="json")

        with (
            patch.object(MultiPackageRunner, "run_all", side_effect=RuntimeError("uv exploded")),
            pytest.raises(typer.Exit) as exc,
        ):
            run_workspace(request)

        captured = capsys.readouterr()
        assert exc.value.exit_code == 3
        payload = json.loads(captured.out)
        assert payload["success"] is False
        assert "uv exploded" in payload["error"]
        assert "uv exploded" in strip_ansi(captured.err)


class TestWorkspaceOutputPathFailures:
    """The same failure, on the path a workspace run writes through."""

    def test_a_missing_directory_is_created(self, packages, tmp_path, capsys):
        output = tmp_path / "reports" / "plan.json"
        request = WorkspaceRequest(
            paths=packages, options=RunOptions(dry_run=True), format="json", output=output
        )

        run_workspace(request)

        assert json.loads(output.read_text())["dry_run"] is True

    def test_an_unwritable_output_is_reported_not_raised(self, packages, tmp_path, capsys):
        output = tmp_path / "plan.json"
        output.mkdir()
        request = WorkspaceRequest(
            paths=packages, options=RunOptions(dry_run=True), format="json", output=output
        )

        with pytest.raises(typer.Exit) as exc:
            run_workspace(request)

        assert exc.value.exit_code == 3
        assert "Cannot write --output" in strip_ansi(capsys.readouterr().err)


class TestWorkspaceOutputFileKeepsTheLog:
    """With --output, a workspace run is readable on the terminal too (#207)."""

    def test_results_table_and_file(self, packages, tmp_path, capsys):
        output = tmp_path / "results.json"
        request = WorkspaceRequest(
            paths=packages, options=RunOptions(capture_output=True), format="json", output=output
        )

        # The display path, not the bare run: the terminal shows progress.
        with patch(
            "testudos.multi_cli._run_multi_package_with_display",
            return_value=passing_result(packages),
        ):
            run_workspace(request)

        assert json.loads(output.read_text())["success"] is True
        out = strip_ansi(capsys.readouterr().out)
        assert "pkg-a" in out
        assert "pkg-b" in out


class TestWorkspaceFailures:
    """The failure branches that decide the exit code."""

    def test_an_unreadable_workspace_exits_usage(self, tmp_path):
        request = WorkspaceRequest(paths=[], options=RunOptions())

        with pytest.raises(typer.Exit) as exc:
            run_workspace(request)

        assert exc.value.exit_code == 4

    def test_a_failing_package_exits_one(self, packages):
        request = WorkspaceRequest(paths=packages, options=RunOptions())

        with patch(
            "testudos.multi_cli._run_multi_package_with_display",
            return_value=failing_result(packages),
        ):
            with pytest.raises(typer.Exit) as exc:
                run_workspace(request)

        assert exc.value.exit_code == 1

    def test_versions_the_deadline_kept_from_starting_exit_one(self, packages):
        """Not every version was tested in the run's time, and a retry overruns too."""
        result = passing_result(packages)
        result.package_results["pkg-b"].results["3.11"] = deadline_skipped("3.11")
        request = WorkspaceRequest(paths=packages, options=RunOptions(deadline=60))

        with patch("testudos.multi_cli._run_multi_package_with_display", return_value=result):
            with pytest.raises(typer.Exit) as exc:
                run_workspace(request)

        assert exc.value.exit_code == 1

    def test_failed_output_is_shown_unless_quiet(self, packages, capsys):
        request = WorkspaceRequest(paths=packages, options=RunOptions())

        with patch(
            "testudos.multi_cli._run_multi_package_with_display",
            return_value=failing_result(packages),
        ):
            with pytest.raises(typer.Exit):
                run_workspace(request)

        assert "assert 1 == 2" in strip_ansi(capsys.readouterr().out)

    def test_failed_output_is_printed_as_text_not_markup(self, packages, capsys):
        """Regression: test output went through Rich markup.

        pytest's parametrize ids are bracketed, so `[param1]` vanished as an
        unknown style tag and `[/tmp/x]` raised a MarkupError out of the run.
        """
        output = "FAILED test_a[param1] - assert\nFAILED test_b[/tmp/x] - assert"
        result = WorkspaceResult(
            package_results={
                pkg.name: PackageResult(
                    package=PackageSpec(path=pkg),
                    results={
                        "3.11": TestResult(
                            "3.11", ending=Ending.FAILED, return_code=1, output=output
                        )
                    },
                )
                for pkg in packages
            }
        )
        request = WorkspaceRequest(paths=packages, options=RunOptions())

        with patch("testudos.multi_cli._run_multi_package_with_display", return_value=result):
            with pytest.raises(typer.Exit) as exc:
                run_workspace(request)

        assert exc.value.exit_code == 1
        out = strip_ansi(capsys.readouterr().out)
        assert "test_a[param1]" in out
        assert "test_b[/tmp/x]" in out

    def test_quiet_suppresses_failed_output(self, packages, capsys):
        request = WorkspaceRequest(paths=packages, options=RunOptions(), quiet=True)

        with patch(
            "testudos.multi_cli._run_multi_package_with_display",
            return_value=failing_result(packages),
        ):
            with pytest.raises(typer.Exit):
                run_workspace(request)

        assert "assert 1 == 2" not in strip_ansi(capsys.readouterr().out)

    def test_an_execution_error_is_reported_not_raised(self, packages, capsys):
        request = WorkspaceRequest(paths=packages, options=RunOptions())

        with patch(
            "testudos.multi_cli._run_multi_package_with_display",
            side_effect=RuntimeError("uv exploded"),
        ):
            with pytest.raises(typer.Exit) as exc:
                run_workspace(request)

        assert exc.value.exit_code == 3
        assert "uv exploded" in strip_ansi(capsys.readouterr().err)

    def test_a_passing_workspace_exits_zero(self, packages):
        request = WorkspaceRequest(paths=packages, options=RunOptions())

        with patch(
            "testudos.multi_cli._run_multi_package_with_display",
            return_value=passing_result(packages),
        ):
            run_workspace(request)  # does not raise


class TestRunExitCode:
    """Which code a run that did not pass exits with."""

    @staticmethod
    def _workspace(tmp_path, *results, error=None, cause=None):
        packages = {"a": PackageResult(package=PackageSpec(path=tmp_path / "a"), results={})}
        for result in results:
            packages["a"].results[result.version] = result
        if error is not None:
            packages["b"] = PackageResult(
                package=PackageSpec(path=tmp_path / "b"), error=error, cause=cause
            )
        return WorkspaceResult(package_results=packages)

    def test_a_deadline_skip_alone_is_failed(self, tmp_path):
        workspace = self._workspace(
            tmp_path,
            TestResult("3.12", ending=Ending.PASSED, return_code=0),
            deadline_skipped("3.13"),
        )

        assert multi_cli._run_exit_code(workspace) == 1

    def test_a_deadline_skip_wins_over_a_package_that_could_not_run(self, tmp_path):
        """As a failure does: the code is the run's result, not the outage beside it."""
        workspace = self._workspace(
            tmp_path, deadline_skipped("3.13"), error="boom", cause=RuntimeError("boom")
        )

        assert multi_cli._run_exit_code(workspace) == 1

    def test_a_fail_fast_skip_is_not_a_failure_of_its_own(self, tmp_path):
        """Fail-fast skips always come with the failure that caused them; alone
        they leave the code to what else happened."""
        skipped = TestResult("3.13", ending=Ending.SKIPPED, return_code=-2)
        workspace = self._workspace(tmp_path, skipped, error="boom", cause=RuntimeError("boom"))

        assert multi_cli._run_exit_code(workspace) == 3

    def test_a_uv_too_old_with_a_deadline_skip_is_failed(self, tmp_path):
        outdated = TestResult(
            "3.16", ending=Ending.SETUP_FAILED, cause=Cause.UV_OUTDATED, return_code=2
        )
        workspace = self._workspace(tmp_path, outdated, deadline_skipped("3.13"))

        assert multi_cli._run_exit_code(workspace) == 1

    def test_a_bad_configuration_wins_over_a_uv_too_old(self, tmp_path):
        """A newer uv leaves the configuration broken: it goes to whoever owns it."""
        from testudos.config import ConfigValidationError

        outdated = TestResult(
            "3.16", ending=Ending.SETUP_FAILED, cause=Cause.UV_OUTDATED, return_code=2
        )
        workspace = self._workspace(
            tmp_path, outdated, error="bad", cause=ConfigValidationError("bad")
        )

        assert multi_cli._run_exit_code(workspace) == 4

    def test_a_uv_too_old_beside_a_package_that_could_not_run_is_three(self, tmp_path):
        outdated = TestResult(
            "3.16", ending=Ending.SETUP_FAILED, cause=Cause.UV_OUTDATED, return_code=2
        )
        workspace = self._workspace(tmp_path, outdated, error="boom", cause=RuntimeError("boom"))

        assert multi_cli._run_exit_code(workspace) == 3

    def test_a_uv_too_old_with_a_test_failure_is_failed(self, tmp_path):
        from testudos.config import ConfigValidationError

        outdated = TestResult(
            "3.16", ending=Ending.SETUP_FAILED, cause=Cause.UV_OUTDATED, return_code=2
        )
        failed = TestResult("3.15", ending=Ending.FAILED, return_code=1)
        workspace = self._workspace(
            tmp_path, outdated, failed, error="bad", cause=ConfigValidationError("bad")
        )

        assert multi_cli._run_exit_code(workspace) == 1

    def test_an_allowed_stop_at_the_deadline_leaves_the_code_alone(self, tmp_path):
        from testudos.config import ConfigValidationError

        stopped = TestResult(
            "3.15", ending=Ending.FAILED, cause=Cause.DEADLINE, return_code=-1, allowed_failure=True
        )
        workspace = self._workspace(
            tmp_path, stopped, error="bad", cause=ConfigValidationError("bad")
        )

        assert multi_cli._run_exit_code(workspace) == 4


class TestWorkspaceLiveDisplay:
    """The live display runs the workspace and renders what it reports."""

    @staticmethod
    def _capture_console():
        """A console writing to a buffer, so the Live display is inspectable."""
        buffer = StringIO()
        return buffer, Console(file=buffer, width=200)

    async def test_reports_status_for_every_package(self, packages, monkeypatch):
        """Each package's status callback reaches the rendered table."""
        buffer, console = self._capture_console()
        monkeypatch.setattr(ui, "console", console)

        async def fake_run_all(options, on_status_change=None):
            for pkg in packages:
                result = TestResult(
                    version="3.11", ending=Ending.PASSED, return_code=0, duration=1.0
                )
                on_status_change(pkg.name, "3.11", TestStatus.RUNNING, None)
                on_status_change(pkg.name, "3.11", TestStatus.PASSED, result)
            return passing_result(packages)

        multi_runner = MultiPackageRunner(config=WorkspaceConfig.from_paths(packages))
        monkeypatch.setattr(multi_runner, "run_all_async", fake_run_all)

        results = await _run_multi_package_with_display_async(
            multi_runner, RunOptions(), show_versions=True
        )

        output = strip_ansi(buffer.getvalue())
        assert sorted(results.package_results) == ["pkg-a", "pkg-b"]
        assert "pkg-a" in output
        assert "pkg-b" in output

    async def test_the_display_task_is_stopped_when_the_run_fails(self, packages, monkeypatch):
        """A failing run must not leave the refresh task running."""
        _, console = self._capture_console()
        monkeypatch.setattr(ui, "console", console)

        async def boom(options, on_status_change=None):
            raise RuntimeError("uv exploded")

        multi_runner = MultiPackageRunner(config=WorkspaceConfig.from_paths(packages))
        monkeypatch.setattr(multi_runner, "run_all_async", boom)

        with pytest.raises(RuntimeError, match="uv exploded"):
            await _run_multi_package_with_display_async(multi_runner, RunOptions())

        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    async def test_a_package_that_cannot_be_planned_says_so(self, packages, monkeypatch):
        """It will run nothing: its row says so, not that it is initializing."""
        buffer, console = self._capture_console()
        monkeypatch.setattr(ui, "console", console)
        monkeypatch.setattr(ui, "live_display_supported", lambda: True)

        async def fake_run_all(options, on_status_change=None):
            return passing_result(packages)

        multi_runner = MultiPackageRunner(config=WorkspaceConfig.from_paths(packages))
        monkeypatch.setattr(multi_runner, "run_all_async", fake_run_all)

        await _run_multi_package_with_display_async(
            multi_runner, RunOptions(), not_planned={"pkg-b"}
        )

        output = strip_ansi(buffer.getvalue())
        assert "Initializing" not in output
        assert "Not planned" in next(line for line in output.splitlines() if "pkg-b" in line)

    def test_the_run_tells_it_which_packages_cannot_be_planned(self, packages):
        """Both ways a package ends up with no plan: a configuration that will
        not load, and one that loads with a command no plan can be built from,
        which leaves the package with no error of its own until it runs."""
        unloadable, unplannable = packages[0].parent / "pkg-c", packages[1]
        unloadable.mkdir()
        (unloadable / "pyproject.toml").write_text(
            '[project]\nname = "pkg-c"\nrequires-python = ">=3.11"\n\n'
            '[tool.testudos]\ntimeout = "soon"\n'
        )
        pyproject = unplannable / "pyproject.toml"
        pyproject.write_text(pyproject.read_text() + 'test-command = "pytest \'"\n')
        request = WorkspaceRequest(paths=[*packages, unloadable], options=RunOptions())

        with patch(
            "testudos.multi_cli._run_multi_package_with_display",
            return_value=passing_result(packages[:1]),
        ) as display:
            run_workspace(request)

        assert display.call_args.kwargs["not_planned"] == {"pkg-b", "pkg-c"}


class TestWorkspaceRequestDefaults:
    """The request is the single place a workspace option is declared."""

    def test_defaults_are_the_cli_defaults(self):
        request = WorkspaceRequest(paths=[Path(".")], options=RunOptions())

        assert request.coverage_report is None
        assert request.coverage_fail_under is None
        assert request.verbose is False
        assert request.quiet is False


class TestWorkspaceAnnouncesWhatItResolved:
    """The workspace header reports what will happen, not what was asked.

    Regression: offline came from the CLI request alone, so a workspace
    whose packages configure it was resolved offline in silence, and the
    timeout line read `options.timeout` -- nothing at all for a workspace
    whose packages configure one.
    """

    @staticmethod
    def _package(root, name, section=""):
        pkg = root / name
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
            f'\n[tool.testudos]\npython-versions = ["3.11"]\n{section}\n'
        )
        return pkg

    def _run(self, paths, capsys, **options):
        request = WorkspaceRequest(paths=paths, options=RunOptions(dry_run=True, **options))
        run_workspace(request)
        captured = capsys.readouterr()
        return strip_ansi(captured.out + captured.err).replace("\n", " ")

    def test_a_configured_offline_is_announced(self, tmp_path, capsys, monkeypatch):
        monkeypatch.delenv("TESTUDOS_OFFLINE", raising=False)
        paths = [
            self._package(tmp_path, "a", "offline = true"),
            self._package(tmp_path, "b"),
        ]

        assert "Offline mode: using cached/bundled" in self._run(paths, capsys)

    def test_an_online_workspace_says_nothing(self, tmp_path, capsys, monkeypatch):
        monkeypatch.delenv("TESTUDOS_OFFLINE", raising=False)
        paths = [self._package(tmp_path, "a"), self._package(tmp_path, "b")]

        assert "Offline mode: using cached/bundled" not in self._run(paths, capsys)

    def test_a_configured_timeout_is_reported(self, tmp_path, capsys):
        paths = [
            self._package(tmp_path, "a", "timeout = 120"),
            self._package(tmp_path, "b", "timeout = 120"),
        ]

        assert "120s per version" in self._run(paths, capsys)

    def test_disagreeing_timeouts_are_not_reported_as_one_number(self, tmp_path, capsys):
        paths = [
            self._package(tmp_path, "a", "timeout = 120"),
            self._package(tmp_path, "b", "timeout = 300"),
        ]

        assert "per-package configuration" in self._run(paths, capsys)

    def test_the_flag_still_wins(self, tmp_path, capsys):
        paths = [
            self._package(tmp_path, "a", "timeout = 120"),
            self._package(tmp_path, "b"),
        ]

        assert "45s per version" in self._run(paths, capsys, timeout=45.0)

    def test_no_timeout_says_disabled(self, tmp_path, capsys):
        paths = [
            self._package(tmp_path, "a", "timeout = 120"),
            self._package(tmp_path, "b"),
        ]

        assert "Timeout: disabled" in self._run(paths, capsys, timeout=0)

    def test_configured_parallel_versions_are_reported(self, tmp_path, capsys):
        """Regression: read from the flag, this said "sequential"."""
        paths = [
            self._package(tmp_path, "a", "parallel = true"),
            self._package(tmp_path, "b", "parallel = true"),
        ]

        assert "Version parallelism: parallel" in self._run(paths, capsys)

    def test_disagreeing_parallel_settings_are_not_reported_as_one(self, tmp_path, capsys):
        paths = [
            self._package(tmp_path, "a", "parallel = true"),
            self._package(tmp_path, "b"),
        ]

        assert "Version parallelism: per-package configuration" in self._run(paths, capsys)

    def test_no_parallel_still_wins(self, tmp_path, capsys):
        paths = [
            self._package(tmp_path, "a", "parallel = true"),
            self._package(tmp_path, "b", "parallel = true"),
        ]

        assert "Version parallelism: sequential" in self._run(paths, capsys, parallel=False)


class TestWorkspaceDryRunReportsTheRealCeiling:
    """The one output whose job is to predict the run has to be right.

    Regression: each package's plan carries the `max_concurrency` that
    package would get on its own, which is correct for a standalone run and
    wrong once a shared limiter is passed. The workspace enforces one
    ceiling -- the text dry-run printed it correctly and only the JSON
    disagreed.
    """

    @staticmethod
    def _package(root, name, section=""):
        pkg = root / name
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
            f'\n[tool.testudos]\npython-versions = ["3.11"]\n{section}\n'
        )
        return pkg

    def _payload(self, paths, capsys, **options):
        request = WorkspaceRequest(
            paths=paths, options=RunOptions(dry_run=True, **options), format="json"
        )
        run_workspace(request)
        return json.loads(capsys.readouterr().out)

    def test_a_packages_own_ceiling_is_not_reported(self, tmp_path, capsys):
        paths = [
            self._package(tmp_path, "p1", "max-concurrency = 64"),
            self._package(tmp_path, "p2"),
        ]

        payload = self._payload(paths, capsys, max_concurrency=4)

        assert payload["max_concurrency"] == 4
        for package in payload["packages"].values():
            assert "max_concurrency" not in package

    def test_the_single_package_payload_still_carries_it(self, tmp_path):
        """It is that plan's own ceiling there, and it is enforced."""
        plan = RunPlan(versions=["3.11"], test_command="pytest", test_args=[], max_concurrency=7)

        assert build_dry_run_json(plan)["max_concurrency"] == 7


@pytest.mark.parametrize(
    ("allowed_failure", "gate_passes", "exit_code"),
    [(True, True, 0), (True, False, 1), (False, True, 1)],
)
def test_corrupt_fragments_only_warn_for_an_actual_allowed_failure(
    packages, capsys, allowed_failure, gate_passes, exit_code
):
    pkg = packages[0]
    fragment = ensure_coverage_dir(pkg) / ".coverage.3.12.host.111.AAA"
    fragment.write_text("corrupt")
    get_coverage_data_path(pkg, "3.11").touch()
    results = {
        "3.11": TestResult("3.11", Ending.PASSED, 0),
        "3.12": TestResult(
            "3.12",
            Ending.FAILED if allowed_failure else Ending.PASSED,
            int(allowed_failure),
            allowed_failure=allowed_failure,
        ),
    }
    request = WorkspaceRequest(
        paths=[pkg],
        single=True,
        explicit_versions=list(results),
        format="json",
        options=RunOptions(coverage=True, allow_failure=["3.12"]),
        coverage_fail_under=60,
    )
    with (
        patch("testudos.runner.TestRunner.run", return_value=results),
        patch(
            "testudos.coverage_cli.run_coverage_combine",
            return_value=CoverageResult(success=False, error="unreadable"),
        ),
        patch(
            "testudos.coverage_cli.generate_coverage_report",
            return_value=CoverageResult(success=gate_passes),
        ) as generate,
    ):
        if exit_code:
            with pytest.raises(typer.Exit) as stopped:
                run_workspace(request)
            assert stopped.value.exit_code == exit_code
        else:
            run_workspace(request)

    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert generate.call_args.args[1] == get_coverage_data_path(pkg, "3.11")
    assert payload["coverage"]["passed"] is (exit_code == 0)
    assert ("fragments for 3.12" in output.err) is allowed_failure
    assert fragment.read_text() == "corrupt"


class TestAnUnplannablePackageGetsNoCoverageReport:
    """One failure per package, not two.

    A package that could not be planned never ran, so it has no coverage
    data. Reporting on it would print "No coverage data files found" and fail
    the run's coverage: a second, misleading failure beside the reason
    already recorded.
    """

    @staticmethod
    def _mixed_result(packages):
        """One package that ran and passed, one that could not be planned."""
        ran, unplannable = packages
        return WorkspaceResult(
            package_results={
                ran.name: PackageResult(
                    package=PackageSpec(path=ran),
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)
                    },
                ),
                unplannable.name: PackageResult(
                    package=PackageSpec(path=unplannable),
                    error="No compatible Python versions",
                ),
            }
        )

    def _reported_packages(self, packages, capsys):
        reported = []

        def record(pkg_path, versions, *_args, **_kwargs):
            reported.append(Path(pkg_path).name)
            return CoverageResult(success=True, report_paths={})

        with (
            patch("testudos.multi_cli.check_coverage_source", return_value=True),
            patch("testudos.coverage_cli.handle_coverage_reporting_async", side_effect=record),
            patch(
                "testudos.multi_cli.MultiPackageRunner.run_all_async",
                AsyncMock(return_value=self._mixed_result(packages)),
            ),
        ):
            request = WorkspaceRequest(
                paths=packages, options=RunOptions(coverage=True), quiet=True
            )
            with pytest.raises(typer.Exit):
                run_workspace(request)
        capsys.readouterr()
        return reported

    def test_only_the_package_that_ran_is_reported_on(self, packages, capsys):
        assert self._reported_packages(packages, capsys) == ["pkg-a"]


class TestAnUnreadCoverageConfigIsSaid:
    """A package whose coverage config could not be read is named when reporting."""

    def test_the_package_is_named(self, packages, capsys):
        result = WorkspaceResult(
            package_results={
                pkg.name: PackageResult(
                    package=PackageSpec(path=pkg),
                    results={
                        "3.11": TestResult(version="3.11", ending=Ending.PASSED, return_code=0)
                    },
                )
                for pkg in packages
            }
        )
        with (
            patch("testudos.multi_cli.check_coverage_source", return_value=True),
            patch(
                "testudos.coverage_cli.handle_coverage_reporting_async",
                return_value=CoverageResult(success=True, report_paths={}),
            ),
            patch(
                "testudos.multi_cli.run_config_problem",
                side_effect=lambda path: "no index" if path.name == "pkg-a" else None,
            ),
            patch(
                "testudos.multi_cli.MultiPackageRunner.run_all_async",
                AsyncMock(return_value=result),
            ),
        ):
            request = WorkspaceRequest(
                paths=packages,
                options=RunOptions(coverage=True),
                quiet=True,
            )
            run_workspace(request)
        err = capsys.readouterr().err

        assert "pkg-a: The project's coverage configuration could not be read" in err
        assert "pkg-b: The project's coverage" not in err


@pytest.mark.parametrize("single", [True, False], ids=["standalone", "workspace"])
@pytest.mark.parametrize(
    ("case", "code"),
    [("gate", 1), ("report", 1), ("allowed", 0), ("setup", 1), ("interrupt", 2)],
)
def test_final_verdict_and_version_outcome(packages, capsys, single, case, code):
    paths = packages[:1] if single else packages
    workspace = passing_result(paths)
    results = workspace.package_results["pkg-a"].results
    if case in ("allowed", "setup"):
        ending = Ending.SETUP_FAILED if case == "setup" else Ending.FAILED
        results["3.11"] = TestResult("3.11", ending, 1, allowed_failure=case == "allowed")

    def execute(*args, **kwargs):
        if case == "interrupt":
            raise KeyboardInterrupt
        return results if single else workspace

    async def generate(directory, *args, **kwargs):
        if directory == paths[0] and case in ("gate", "report"):
            # A later configuration change cannot supply a threshold that
            # was never checked, or replace the one actually enforced.
            (directory / "pytest.ini").write_text("[pytest]\naddopts = --cov-fail-under=12\n")
            return CoverageResult(success=False, error=case)
        return CoverageResult(success=True)

    for path in paths:
        ensure_coverage_dir(path)
        get_coverage_data_path(path, "3.11").touch()
    reporting = case in ("gate", "report")
    request = WorkspaceRequest(
        single=single,
        paths=paths,
        options=RunOptions(coverage=reporting),
        coverage_fail_under=100 if case == "gate" else None,
        format="json",
    )
    with (
        patch("testudos.runner.TestRunner.run", side_effect=execute),
        patch("testudos.multi_cli.MultiPackageRunner.run_all", side_effect=execute),
        patch("testudos.coverage_cli.generate_coverage_report", side_effect=generate),
    ):
        if code:
            with pytest.raises(typer.Exit) as stopped:
                run_workspace(request)
            assert stopped.value.exit_code == code
        else:
            run_workspace(request)
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is (code == 0)
    package = payload if single else payload["packages"]["pkg-a"]
    assert package["success"] is (code == 0)
    if reporting:
        assert package["results"]["3.11"]["success"]
        assert package["coverage"]["passed"] is False
        assert package["coverage"].get("fail_under") == request.coverage_fail_under
    if not single:
        failed = 2 if case == "interrupt" else int(bool(code))
        assert payload["summary"]["failed_packages"] == failed
        assert payload["summary"]["passed_packages"] == 2 - failed
        if reporting:
            assert payload["summary"]["passed_versions"] == 2
            assert payload["packages"]["pkg-b"]["success"]


@pytest.mark.parametrize("coverage", [True, False])
def test_interrupted_tests_keep_finished_versions_but_never_pass_an_unchecked_gate(
    packages, capsys, coverage
):
    def interrupt(_options, record):
        record("pkg-b", "3.11", TestStatus.PASSED, TestResult("3.11", Ending.PASSED, 0))
        raise KeyboardInterrupt

    request = WorkspaceRequest(
        paths=packages,
        options=RunOptions(coverage=coverage),
        format="json",
        coverage_fail_under=100 if coverage else None,
    )
    with (
        patch("testudos.multi_cli.MultiPackageRunner.run_all", side_effect=interrupt),
        patch("testudos.multi_cli.report_coverage") as report,
        pytest.raises(typer.Exit) as stopped,
    ):
        run_workspace(request)

    assert stopped.value.exit_code == 2
    report.assert_not_called()
    payload = json.loads(capsys.readouterr().out)
    finished = payload["packages"]["pkg-b"]
    assert finished["results"]["3.11"]["success"]
    assert "coverage" not in finished
    assert finished["success"] is not coverage
    assert payload["summary"]["passed_versions"] == 1
    assert payload["summary"]["passed_packages"] == (0 if coverage else 1)


@pytest.mark.parametrize("single", [True, False], ids=["standalone", "workspace"])
def test_failed_output_precedes_coverage_and_package_verdict_follows(packages, single, monkeypatch):
    paths = packages[:1] if single else packages
    results = failing_result(paths)
    transcript = StringIO()
    monkeypatch.setattr(ui, "console", Console(file=transcript, width=250))

    def report(jobs, *, on_reported, **kwargs):
        transcript.write("COVERAGE STARTED")
        for name in jobs:
            on_reported(name, CoverageResult(success=False))

    request = WorkspaceRequest(paths=paths, single=single, options=RunOptions(coverage=True))
    with (
        patch(
            "testudos.multi_cli._run_sequential_with_display",
            return_value=results.package_results["pkg-a"].results,
        ),
        patch("testudos.multi_cli._run_multi_package_with_display", return_value=results),
        patch("testudos.multi_cli.report_coverage", side_effect=report),
        pytest.raises(typer.Exit) as stopped,
    ):
        run_workspace(request)

    assert stopped.value.exit_code == 1
    text = transcript.getvalue()
    start = text.index("COVERAGE STARTED")
    assert text.index("assert 1 == 2") < start
    if single:
        assert text.index("Test Results") < start
    else:
        assert text.index("0/2 packages passed") > start


class TestAWorkspacesCoverageIsReportedAtOnce:
    """Every package reports at once; the output reads as if they had reported in turn."""

    @staticmethod
    def _with_data(packages):
        """Each package's 3.11 coverage data, so the real reporting path runs."""
        for pkg in packages:
            ensure_coverage_dir(pkg)
            get_coverage_data_path(pkg, "3.11").touch()

    @staticmethod
    def _generate_reports(cancelled=None, interrupt=False):
        """A stand-in for coverage's reports in which pkg-a finishes after pkg-b."""
        pkg_b_done = asyncio.Event()

        async def generate(working_dir, *_args, **_kwargs):
            if working_dir.name == "pkg-a":
                try:
                    await pkg_b_done.wait()
                except asyncio.CancelledError:
                    if cancelled is not None:
                        cancelled.append(working_dir.name)
                    raise
            elif interrupt:
                # pkg-b finishes as Ctrl-C arrives, with pkg-a still reporting.
                signal.raise_signal(signal.SIGINT)
            else:
                pkg_b_done.set()
            return CoverageResult(
                success=True,
                terminal_report=f"TABLE {working_dir.name}\n",
                summary=CoverageSummary(covered_lines=0, total_lines=10, percent_covered=0.0),
            )

        return generate

    def _run(self, packages, request, generate):
        with (
            patch("testudos.multi_cli.check_coverage_source", return_value=True),
            patch("testudos.coverage_cli.generate_coverage_report", side_effect=generate),
            patch("testudos.multi_cli.run_config_problem", return_value="unreadable"),
            patch(
                "testudos.multi_cli.MultiPackageRunner.run_all_async",
                AsyncMock(return_value=passing_result(packages)),
            ),
        ):
            run_workspace(request)

    def test_each_package_is_printed_whole_in_workspace_order(self, packages, monkeypatch):
        self._with_data(packages)
        # Both streams into one, so their interleaving is visible.
        transcript = StringIO()
        monkeypatch.setattr(ui, "console", Console(file=transcript, width=300))
        monkeypatch.setattr(ui, "err_console", Console(file=transcript, width=300))
        request = WorkspaceRequest(paths=packages, options=RunOptions(coverage=True), quiet=True)

        self._run(packages, request, self._generate_reports())

        lines = [line.strip() for line in strip_ansi(transcript.getvalue()).splitlines()]
        section = [
            "{name}:",
            "Warning: {name}: The project's coverage configuration could not be read",
            "Generating coverage report...",
            "Warning: Coverage measured none of the 10 lines",
            "TABLE {name}",
            "Coverage Summary",
        ]
        expected = [line.format(name=pkg.name) for pkg in packages for line in section]
        found = [
            next(start for start in expected if line.startswith(start))
            for line in lines
            if any(line.startswith(start) for start in expected)
        ]
        assert found == expected

    def test_json_on_stdout_stays_one_document(self, packages, capsys):
        self._with_data(packages)
        request = WorkspaceRequest(
            paths=packages, options=RunOptions(coverage=True), quiet=True, format="json"
        )

        self._run(packages, request, self._generate_reports())

        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert set(payload["packages"]) == {"pkg-a", "pkg-b"}
        err = " ".join(strip_ansi(captured.err).split())
        assert err.count("Coverage measured none of the 10 lines") == 2
        assert "pkg-a: The project's coverage configuration could not be read" in err

    def test_the_ceiling_is_the_runs(self, packages):
        with (
            patch("testudos.multi_cli.check_coverage_source", return_value=True),
            patch("testudos.multi_cli.report_coverage") as report,
            patch(
                "testudos.multi_cli.MultiPackageRunner.run_all_async",
                AsyncMock(return_value=passing_result(packages)),
            ),
        ):
            run_workspace(
                WorkspaceRequest(
                    paths=packages, options=RunOptions(coverage=True, max_concurrency=3)
                )
            )

        assert report.call_args.kwargs["limit"] == 3
        assert list(report.call_args.args[0]) == ["pkg-a", "pkg-b"]

    def test_an_interrupt_stops_what_is_reporting_and_keeps_what_finished(
        self, packages, tmp_path, capsys, ctrl_c
    ):
        self._with_data(packages)
        cancelled: list[str] = []
        junit = tmp_path / "junit"
        request = WorkspaceRequest(
            paths=packages,
            options=RunOptions(coverage=True, junit_xml=str(junit)),
            quiet=True,
            format="json",
        )

        with pytest.raises(typer.Exit) as stopped:
            self._run(packages, request, self._generate_reports(cancelled, interrupt=True))

        assert stopped.value.exit_code == 2
        assert cancelled == ["pkg-a"], "the package still reporting was stopped"
        payload = json.loads(capsys.readouterr().out)
        assert payload["interrupted"] is True
        assert payload["success"] is False
        assert payload["packages"]["pkg-a"]["success"] is False
        assert payload["summary"]["failed_packages"] == 1
        assert payload["summary"]["passed_versions"] == 2
        assert "coverage" not in payload["packages"]["pkg-a"]
        assert payload["packages"]["pkg-b"]["coverage"]["passed"] is True, "it had finished"
        assert len(list(junit.rglob("*.xml"))) == 2, "the JUnit reports are still written"

    def test_a_package_that_raises_fails_its_coverage_and_the_run_goes_on(
        self, packages, tmp_path, capsys
    ):
        self._with_data(packages)
        junit = tmp_path / "junit"
        request = WorkspaceRequest(
            paths=packages,
            options=RunOptions(coverage=True, junit_xml=str(junit)),
            quiet=True,
            format="json",
        )

        async def generate(working_dir, *_args, **_kwargs):
            if working_dir.name == "pkg-a":
                raise OSError(24, "Too many open files")
            return CoverageResult(success=True)

        with pytest.raises(typer.Exit) as stopped:
            self._run(packages, request, generate)

        assert stopped.value.exit_code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["packages"]["pkg-a"]["success"] is False
        assert payload["summary"]["failed_packages"] == 1
        assert payload["summary"]["passed_versions"] == 2
        pkg_a = payload["packages"]["pkg-a"]["coverage"]
        assert pkg_a["passed"] is False
        assert pkg_a["error"] == "Failed to report coverage: [Errno 24] Too many open files"
        assert payload["packages"]["pkg-b"]["coverage"]["passed"] is True
        assert len(list(junit.rglob("*.xml"))) == 2, "the JUnit reports are still written"


class TestBothBranchesGetTheSameOptions:
    """One RunOptions, built once, handed to whichever branch runs.

    Regression: `run()` forwarded its options by hand to a 28-parameter
    packer at two call sites and built a third `RunOptions` inline for
    single-package mode. The paths had already drifted -- `capture_output`
    was set in the inline construction only, so it was silently False for
    every workspace run.
    """

    @staticmethod
    def _workspace_options(packages, *args):
        with (
            patch("testudos.cli.run_workspace") as mock_run,
        ):
            runner.invoke(
                app,
                ["run", str(packages[0]), "--package", str(packages[1]), *args],
            )
        return mock_run.call_args.args[0].options

    def test_json_mode_captures_output_in_a_workspace_too(self, packages):
        options = self._workspace_options(packages, "--format", "json", "--dry-run")

        assert options.capture_output is True

    def test_text_mode_does_not(self, packages):
        assert self._workspace_options(packages, "--dry-run").capture_output is False

    def test_an_option_reaches_the_workspace_without_being_re_listed(self, packages):
        """The point of the change: one field, not six forwarding sites."""
        options = self._workspace_options(
            packages, "--resolution", "highest", "--max-concurrency", "3", "--dry-run"
        )

        assert options.resolution == "highest"
        assert options.max_concurrency == 3


class TestAWorkspaceDryRunPlansOnce:
    """Building a plan is not free, and it must not happen twice.

    Regression: the dry-run branch rendered the workspace -- which builds
    every package's plan -- and then called `_package_plans()` a second time
    purely to compute the exit code. `RunPlan.__post_init__` renders and
    validates the argv for every version, so the whole workspace was planned
    twice, and any future side effect in plan construction would have run
    twice with it.
    """

    @staticmethod
    def _dry_run(packages, capsys, **request_kwargs):
        real = multi_cli._package_plans
        calls = []

        def counting(*args, **kwargs):
            calls.append(1)
            return real(*args, **kwargs)

        with patch("testudos.multi_cli._package_plans", counting):
            request = WorkspaceRequest(
                paths=packages, options=RunOptions(dry_run=True), **request_kwargs
            )
            run_workspace(request)
        capsys.readouterr()
        return len(calls)

    def test_the_text_dry_run_builds_each_plan_once(self, packages, capsys):
        assert self._dry_run(packages, capsys) == 1

    def test_the_json_dry_run_builds_each_plan_once(self, packages, capsys):
        assert self._dry_run(packages, capsys, format="json") == 1


class TestWorkspaceUnknownConfigKeys:
    """A package with an unknown key is that package's error; the run exits 4 (#369)."""

    def test_the_package_with_the_typo_stops_the_run_as_a_usage_error(self, packages, capsys):
        pyproject = packages[0] / "pyproject.toml"
        pyproject.write_text(pyproject.read_text() + "strict_versions = true\n")

        with pytest.raises(typer.Exit) as exc_info:
            run_workspace(WorkspaceRequest(paths=packages, options=RunOptions(dry_run=True)))

        assert exc_info.value.exit_code == 4
        out = capsys.readouterr()
        assert "did you mean 'strict-versions'?" in strip_ansi(out.out + out.err).replace("\n", "")


class TestPinnedWorkspaceDoesNotResolveTheMatrix:
    """A workspace whose packages all pin python-versions needs no lookup.

    Regression: it fetched the supported list anyway, so with no network and
    no cache it warned about falling back to the bundled list, and reported
    `"version_source": "fallback"` for a matrix that list played no part in.
    """

    def test_no_lookup_happens(self, packages):
        with patch("testudos.versions.get_supported_versions_with_source") as fetch:
            multi_runner = MultiPackageRunner(WorkspaceConfig.from_paths(packages))
            multi_runner.get_all_versions()

        fetch.assert_not_called()
        assert multi_runner.version_source is None

    def test_the_dry_run_payload_has_no_version_source(self, packages):
        result = runner.invoke(
            app,
            ["run", "--dry-run", "--format", "json"]
            + [arg for pkg in packages for arg in ("--package", str(pkg))],
        )

        assert result.exit_code == 0
        assert "version_source" not in json.loads(result.stdout)

    def test_a_pinned_package_beside_an_auto_detecting_one(self, packages):
        """The fetched list is shared, but the pinned package did not use it."""
        auto = packages[0] / "pyproject.toml"
        auto.write_text(auto.read_text().replace('python-versions = ["3.11"]\n', ""))

        multi_runner = MultiPackageRunner(WorkspaceConfig.from_paths(packages))
        multi_runner.get_all_versions()

        pinned = multi_runner._contexts["pkg-b"].runner
        assert pinned is not None
        assert pinned.version_source is None
        assert pinned._supported_versions is None  # never handed a list it would not read
        assert multi_runner.version_source is not None

    def test_a_runner_given_the_list_with_named_versions_reports_no_source(self, tmp_path):
        """The rule lives in the runner, not only in the workspace that asks it."""
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.11"\n'
        )
        named = TestRunner(
            project_path=tmp_path,
            explicit_versions=["3.12"],
            supported_versions=[SupportedVersion("3.12")],
            version_source=VersionSource.FALLBACK,
        )

        assert named.auto_detects_versions is False
        assert named.version_source is None


class TestCapturedOutputIsNotReflowed:
    """What a suite printed is data: a log is searched and pasted from (#376).

    Rich takes 80 columns when stdout is not a terminal, and a hard wrap
    split paths and assertion lines mid-token in every CI log.
    """

    LINE = "E   assert " + "/a/long/path/segment" * 12 + " == 1"

    @staticmethod
    def _printed(workspace: WorkspaceResult, plan: RunPlan | None) -> list[str]:
        buffer = StringIO()
        with patch.object(ui, "console", Console(file=buffer, force_terminal=False, width=80)):
            _show_failed_output(workspace, plan, RunOptions())
        return buffer.getvalue().splitlines()

    def _workspace(self, tmp_path: Path, **fields: str) -> WorkspaceResult:
        result = TestResult("3.12", ending=Ending.FAILED, return_code=1, **fields)
        return WorkspaceResult(
            package_results={
                "p": PackageResult(package=PackageSpec(path=tmp_path), results={"3.12": result})
            }
        )

    def test_one_packages_failed_output_and_error(self, tmp_path):
        workspace = self._workspace(tmp_path, output=self.LINE, error=f"uv: {self.LINE}")
        plan = RunPlan(versions=["3.12"], working_dir=tmp_path, parallel=True)

        printed = self._printed(workspace, plan)

        assert self.LINE in printed and f"uv: {self.LINE}" in printed

    def test_a_workspaces_failed_output(self, tmp_path):
        assert self.LINE in self._printed(self._workspace(tmp_path, output=self.LINE), None)
