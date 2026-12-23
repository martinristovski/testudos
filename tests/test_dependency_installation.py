"""Dependencies must really be installed in the isolated environment.

These are the only tests that exercise the real `uv` boundary, which is worth
having: it is the same boundary whose absence let the timeout hang ship. They
are also the only tests that are not hermetic -- `uv run --isolated` resolves
hatchling, httpx, packaging and pytest from PyPI, in a subprocess no in-process
stub can see, so a cold cache means a real download.

That cost is declared rather than hidden. They carry the `network` marker and
are deselected by default (`addopts = -m 'not network'` in pyproject.toml); CI
runs them as their own step, so a PyPI outage fails a step that names the
cause. Every run here has a timeout: without one, a slow or unreachable index
hangs the job until CI's own limit kills it, with nothing said about why.

Run them with: `pytest -m network`
"""

import asyncio
import os
import shutil
import subprocess
import sys

import pytest

from testudos.plan import RunPlan

# Generous: these builds are slow on a cold cache, and the timeout is here to
# turn a hang into a failure, not to police how long a resolve may take.
NETWORK_TIMEOUT = 300.0

pytestmark = [
    pytest.mark.network,
    pytest.mark.skipif(shutil.which("uv") is None, reason="uv not available"),
]

# Source each Python reads and the one before it cannot.
NEW_SYNTAX = {
    12: "type Number = int\n",
    13: "def first[T = int](items: list[T]) -> T:\n    return items[0]\n",
    14: "try:\n    pass\nexcept ValueError, TypeError:\n    pass\n",
    15: "def flatten(rows):\n    return [*row for row in rows]\n",
}


def test_the_preflight_reads_the_real_uv():
    """The suite's stub steps aside here, where the real uv runs."""
    from testudos import tools

    real = subprocess.run(
        ["uv", "--version"], capture_output=True, text=True, timeout=NETWORK_TIMEOUT, check=True
    )

    assert tools.uv_version_output() == real.stdout


@pytest.fixture
def package_with_dependencies(tmp_path):
    """Create a sample Python package with real dependencies.

    This package has actual dependencies that must be installed
    for its tests to pass.
    """
    pkg_dir = tmp_path / "pkg_with_deps"
    pkg_dir.mkdir()

    # Create pyproject.toml with real dependencies
    pyproject = pkg_dir / "pyproject.toml"
    pyproject.write_text(
        """[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "package-with-deps"
version = "0.1.0"
requires-python = ">=3.10"
# This package has httpx as a dependency - tests must be able to import it
dependencies = ["httpx>=0.20.0"]

[tool.hatch.build.targets.wheel]
packages = ["src/pkg_with_deps"]

[tool.testudos]
test-command = "pytest"
test-args = ["-v"]
"""
    )

    # Create source directory
    src_dir = pkg_dir / "src" / "pkg_with_deps"
    src_dir.mkdir(parents=True)

    # Create __init__.py
    init_file = src_dir / "__init__.py"
    init_file.write_text('"""Package that uses httpx."""\n\n__version__ = "0.1.0"\n')

    # Create a module that uses the dependency
    module_file = src_dir / "client.py"
    module_file.write_text(
        '''"""HTTP client module using httpx."""

import httpx


def get_client() -> httpx.Client:
    """Return a configured httpx client."""
    return httpx.Client(timeout=10.0)


def get_async_client() -> httpx.AsyncClient:
    """Return a configured async httpx client."""
    return httpx.AsyncClient(timeout=10.0)


def check_httpx_version() -> str:
    """Return the httpx version."""
    return httpx.__version__
'''
    )

    # Create tests directory
    tests_dir = pkg_dir / "tests"
    tests_dir.mkdir()

    # Create test file that imports and uses the dependency
    test_file = tests_dir / "test_dependency_import.py"
    test_file.write_text(
        '''"""Tests that verify dependencies can be imported and used.

These tests will FAIL if dependencies are not properly installed.
"""


def test_httpx_can_be_imported():
    """Test that httpx can be imported.

    This test will fail with ImportError if httpx is not installed.
    """
    import httpx
    assert httpx is not None


def test_httpx_client_can_be_created():
    """Test that httpx Client can be instantiated.

    This verifies the dependency is not just importable but functional.
    """
    import httpx
    client = httpx.Client(timeout=5.0)
    assert client is not None
    client.close()


def test_httpx_version_accessible():
    """Test that httpx version is accessible."""
    import httpx
    version = httpx.__version__
    assert version is not None
    assert isinstance(version, str)
    assert len(version) > 0


def test_package_module_uses_dependency():
    """Test that our package module can use the dependency.

    This imports from our own package which itself imports httpx.
    """
    from pkg_with_deps.client import check_httpx_version, get_client

    # Test that we can get the version through our module
    version = check_httpx_version()
    assert version is not None

    # Test that we can create a client through our module
    client = get_client()
    assert client is not None
    client.close()
'''
    )

    return pkg_dir


@pytest.fixture
def package_with_multiple_dependencies(tmp_path):
    """Create a package with multiple dependencies to verify all are installed."""
    pkg_dir = tmp_path / "multi_deps_pkg"
    pkg_dir.mkdir()

    # Create pyproject.toml with multiple dependencies
    pyproject = pkg_dir / "pyproject.toml"
    pyproject.write_text(
        """[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "multi-deps-package"
version = "0.1.0"
requires-python = ">=3.10"
dependencies = [
    "httpx>=0.20.0",
    "packaging>=21.0",
]

[tool.hatch.build.targets.wheel]
packages = ["src/multi_deps"]

[tool.testudos]
test-command = "pytest"
test-args = ["-v"]
"""
    )

    # Create source directory
    src_dir = pkg_dir / "src" / "multi_deps"
    src_dir.mkdir(parents=True)
    (src_dir / "__init__.py").write_text('"""Multi-dependency package."""\n')

    # Create tests directory
    tests_dir = pkg_dir / "tests"
    tests_dir.mkdir()

    # Create test that uses multiple dependencies
    test_file = tests_dir / "test_multi_deps.py"
    test_file.write_text(
        '''"""Tests for multiple dependencies."""


def test_httpx_available():
    """Verify httpx is installed."""
    import httpx
    assert httpx.__version__


def test_packaging_available():
    """Verify packaging is installed."""
    from packaging.version import Version
    v = Version("1.2.3")
    assert v.major == 1
    assert v.minor == 2
    assert v.micro == 3


def test_both_dependencies_work_together():
    """Test that both dependencies can be used together."""
    import httpx
    from packaging.version import Version

    # Parse the httpx version using packaging
    httpx_version = Version(httpx.__version__)
    assert httpx_version.major >= 0
'''
    )

    return pkg_dir


class TestDependencyInstallation:
    """Tests verifying that uv properly installs dependencies for subject projects."""

    def test_single_dependency_installed(self, package_with_dependencies):
        """Test that a single dependency (httpx) is properly installed.

        This is the core test - if this fails, dependency installation is broken.
        """
        from testudos.executor import run_single_test

        result = run_single_test(
            RunPlan(
                test_command="pytest",
                test_args=["-v"],
                working_dir=package_with_dependencies,
                timeout=NETWORK_TIMEOUT,
            ),
            f"3.{sys.version_info.minor}",
            capture_output=True,
        )

        # Print output for debugging if test fails
        if not result.success:
            print(f"STDOUT:\n{result.output}")
            print(f"STDERR:\n{result.error}")

        assert result.success is True, (
            f"Tests failed - dependencies may not be installed correctly.\n"
            f"Return code: {result.return_code}\n"
            f"Error: {result.error}"
        )

    def test_multiple_dependencies_installed(self, package_with_multiple_dependencies):
        """Test that multiple dependencies are properly installed."""
        from testudos.executor import run_single_test

        result = run_single_test(
            RunPlan(
                test_command="pytest",
                test_args=["-v"],
                working_dir=package_with_multiple_dependencies,
                timeout=NETWORK_TIMEOUT,
            ),
            f"3.{sys.version_info.minor}",
            capture_output=True,
        )

        if not result.success:
            print(f"STDOUT:\n{result.output}")
            print(f"STDERR:\n{result.error}")

        assert result.success is True, (
            f"Tests failed - multiple dependencies may not be installed correctly.\n"
            f"Error: {result.error}"
        )

    def test_package_itself_is_importable(self, package_with_dependencies):
        """Test that the package itself is installed and importable.

        The subject package should be installed so tests can import from it.
        """
        from testudos.executor import run_single_test

        result = run_single_test(
            RunPlan(
                test_command="pytest",
                test_args=["-v", "-k", "test_package_module_uses_dependency"],
                working_dir=package_with_dependencies,
                timeout=NETWORK_TIMEOUT,
            ),
            f"3.{sys.version_info.minor}",
            capture_output=True,
        )

        if not result.success:
            print(f"STDOUT:\n{result.output}")
            print(f"STDERR:\n{result.error}")

        assert result.success is True, (
            f"Package import test failed - package may not be installed.\nError: {result.error}"
        )

    def test_runner_handles_dependencies(self, package_with_dependencies):
        """Test that the full TestRunner properly handles dependencies."""
        from testudos.plan import RunOptions
        from testudos.runner import TestRunner

        runner = TestRunner(
            project_path=package_with_dependencies,
            explicit_versions=[f"3.{sys.version_info.minor}"],
        )

        results = runner.run(RunOptions(verbose=True, timeout=NETWORK_TIMEOUT))

        assert len(results) == 1
        for version, result in results.items():
            assert result.success is True, (
                f"TestRunner failed for Python {version}.\nError: {result.error}"
            )


class TestDependencyInstallationEdgeCases:
    """Tests for edge cases in dependency installation."""

    @pytest.fixture
    def package_with_transitive_dependencies(self, tmp_path):
        """Create a package where we need transitive dependencies."""
        pkg_dir = tmp_path / "transitive_pkg"
        pkg_dir.mkdir()

        pyproject = pkg_dir / "pyproject.toml"
        pyproject.write_text(
            """[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "transitive-pkg"
version = "0.1.0"
requires-python = ">=3.10"
# httpx depends on httpcore, certifi, etc. - these should be installed too
dependencies = ["httpx>=0.20.0"]

[tool.hatch.build.targets.wheel]
packages = ["src/transitive_pkg"]
"""
        )

        src_dir = pkg_dir / "src" / "transitive_pkg"
        src_dir.mkdir(parents=True)
        (src_dir / "__init__.py").write_text("")

        tests_dir = pkg_dir / "tests"
        tests_dir.mkdir()

        test_file = tests_dir / "test_transitive.py"
        test_file.write_text(
            '''"""Test transitive dependencies are available."""


def test_httpcore_available():
    """httpcore is a transitive dependency of httpx."""
    import httpcore
    assert httpcore is not None


def test_certifi_available():
    """certifi is a transitive dependency of httpx."""
    import certifi
    assert certifi.where() is not None
'''
        )

        return pkg_dir

    def test_transitive_dependencies_installed(self, package_with_transitive_dependencies):
        """Test that transitive dependencies (dependencies of dependencies) are installed."""
        from testudos.executor import run_single_test

        result = run_single_test(
            RunPlan(
                test_command="pytest",
                test_args=["-v"],
                working_dir=package_with_transitive_dependencies,
                timeout=NETWORK_TIMEOUT,
            ),
            f"3.{sys.version_info.minor}",
            capture_output=True,
        )

        if not result.success:
            print(f"STDOUT:\n{result.output}")
            print(f"STDERR:\n{result.error}")

        assert result.success is True, f"Transitive dependency test failed.\nError: {result.error}"


class TestCoverageMeasuresSubprocesses:
    """Tests run in pytest-xdist workers are measured (#212).

    `coverage run` measures only its own process, so this reported 0% with a
    passing run before testudos handed coverage `patch = ["subprocess"]`.
    """

    def test_xdist_workers_are_measured(self, tmp_path):
        from testudos.coverage_cli import Output, handle_coverage_reporting_async
        from testudos.executor import run_tests_sequential

        project = tmp_path / "xdistproj"
        (project / "src" / "xdistproj").mkdir(parents=True)
        (project / "tests").mkdir()
        (project / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["hatchling"]\n'
            'build-backend = "hatchling.build"\n'
            "[project]\n"
            'name = "xdistproj"\n'
            'version = "0.1.0"\n'
            'requires-python = ">=3.11"\n'
        )
        (project / "src" / "xdistproj" / "__init__.py").write_text(
            "def pick(flag):\n    if flag:\n        return 1\n    return 2\n"
        )
        (project / "tests" / "test_pick.py").write_text(
            "from xdistproj import pick\n\n"
            "def test_true():\n    assert pick(True) == 1\n\n"
            "def test_false():\n    assert pick(False) == 2\n"
        )
        version = f"3.{sys.version_info.minor}"

        results = run_tests_sequential(
            RunPlan(
                versions=[version],
                working_dir=project,
                test_args=["-n", "2"],
                test_dependencies=["pytest-xdist"],
                coverage=True,
                coverage_source=["src"],
                timeout=NETWORK_TIMEOUT,
            ),
            capture_output=True,
        )
        assert results[version].success, results[version].error

        report = asyncio.run(
            handle_coverage_reporting_async(
                project, [version], ["json"], None, quiet=True, output=Output()
            )
        )

        assert report.summary is not None, report.error
        assert report.summary.percent_covered == 100.0


class TestAProjectWithACoveragePlugin:
    """Combine and report import the project's coverage plugins (#372).

    They are installed in the project's environments, so the host's commands
    run in one: beside a coverage of its own, combine failed with
    ModuleNotFoundError after every version had passed.
    """

    def test_the_host_reports_inside_the_projects_environment(self, tmp_path):
        from testudos.coverage_cli import Output, handle_coverage_reporting_async
        from testudos.executor import run_tests_sequential

        project = tmp_path / "plugged"
        (project / "src" / "plugged").mkdir(parents=True)
        (project / "tests").mkdir()
        (project / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["hatchling"]\n'
            'build-backend = "hatchling.build"\n'
            "[project]\n"
            'name = "plugged"\n'
            'version = "0.1.0"\n'
            'requires-python = ">=3.11"\n'
            "[tool.coverage.run]\n"
            'plugins = ["covdefaults"]\n'
            "[tool.coverage.report]\n"
            "fail_under = 0\n"
        )
        (project / "src" / "plugged" / "__init__.py").write_text("def one():\n    return 1\n")
        (project / "tests" / "test_one.py").write_text(
            "from plugged import one\n\ndef test_one():\n    assert one() == 1\n"
        )
        version = f"3.{sys.version_info.minor}"
        plan = RunPlan(
            versions=[version],
            working_dir=project,
            test_dependencies=["covdefaults"],
            coverage=True,
            timeout=NETWORK_TIMEOUT,
        )

        results = run_tests_sequential(plan, capture_output=True)
        assert results[version].success, results[version].error

        def report(**kwargs):
            return asyncio.run(
                handle_coverage_reporting_async(
                    project, [version], ["json"], None, quiet=True, output=Output(), **kwargs
                )
            )

        inside = report(plan=plan)
        assert inside.summary is not None, inside.error
        assert inside.summary.percent_covered == 100.0


class TestWhatTheProjectChoosesIsMeasured:
    """The project's own coverage config chooses what is measured, installed or not."""

    @pytest.mark.parametrize("editable", [True, False], ids=["editable", "installed"])
    @pytest.mark.parametrize(
        ("coverage_run", "measured"),
        [
            ("", ["src/choosy/__init__.py", "src/choosy/core.py", "src/choosy/extra.py"]),
            ('source_pkgs = ["choosy.core"]', ["src/choosy/core.py"]),
            ('include = ["src/choosy/extra.py"]', ["src/choosy/extra.py"]),
        ],
        ids=["the layout", "source_pkgs", "include"],
    )
    def test_the_reported_files(self, tmp_path, editable, coverage_run, measured):
        import json

        from testudos.coverage_cli import Output, handle_coverage_reporting_async
        from testudos.executor import run_tests_sequential

        project = tmp_path / "choosy"
        (project / "src" / "choosy").mkdir(parents=True)
        (project / "tests").mkdir()
        (project / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["hatchling"]\n'
            'build-backend = "hatchling.build"\n'
            "[project]\n"
            'name = "choosy"\n'
            'version = "0.1.0"\n'
            'requires-python = ">=3.11"\n'
            f"[tool.coverage.run]\n{coverage_run}\n"
        )
        (project / "src" / "choosy" / "__init__.py").write_text("")
        (project / "src" / "choosy" / "core.py").write_text("def f():\n    return 1\n")
        (project / "src" / "choosy" / "extra.py").write_text("def g():\n    return 2\n")
        (project / "tests" / "test_choosy.py").write_text(
            "from choosy.core import f\nfrom choosy.extra import g\n\n"
            "def test_both():\n    assert f() + g() == 3\n"
        )
        version = f"3.{sys.version_info.minor}"

        results = run_tests_sequential(
            RunPlan(
                versions=[version],
                working_dir=project,
                test_dependencies=["pytest"],
                coverage=True,
                editable=editable,
                timeout=NETWORK_TIMEOUT,
            ),
            capture_output=True,
        )
        assert results[version].success, results[version].error

        report = asyncio.run(
            handle_coverage_reporting_async(
                project, [version], ["json"], None, quiet=True, output=Output()
            )
        )

        assert report.success, report.error
        files = json.loads(report.report_paths["json"].read_text())["files"]
        assert sorted(files) == measured

    @pytest.mark.parametrize("namespace", [False, True], ids=["module", "namespace"])
    def test_the_wheel_maps_back_to_the_code_it_ran(self, tmp_path, namespace):
        import json

        from typer.testing import CliRunner

        from testudos.cli import app

        (tmp_path / "src").mkdir()
        if namespace:
            name, source = "ns.probe", "ns/probe/__init__.py"
            (tmp_path / "ns/probe").mkdir(parents=True)
            (tmp_path / "src/generate.py").write_text("other = 1\n")
            build = (
                '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
                '[tool.hatch.build.targets.wheel]\nonly-include = ["ns"]\n'
            )
        else:
            name, source = "probe", "src/probe.py"
            (tmp_path / "probe.py").write_text("value = 99\n")
            build = (
                '[build-system]\nrequires = ["setuptools>=68"]\n'
                'build-backend = "setuptools.build_meta"\n'
                '[tool.setuptools]\npy-modules = ["probe"]\npackage-dir = {"" = "src"}\n'
            )
        (tmp_path / "pyproject.toml").write_text(
            f'{build}[project]\nname = "{name}"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
        )
        (tmp_path / source).write_text("value = 1\ndef unused():\n    return 2\n")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests/test_import.py").write_text(
            f"import {name} as probe\n"
            "def test_installed():\n"
            "    assert probe.value == 1\n"
            "    assert 'site-packages' in probe.__file__\n"
        )
        version = f"3.{sys.version_info.minor}"
        result = CliRunner().invoke(
            app,
            [
                "run",
                str(tmp_path),
                "-p",
                version,
                "--coverage",
                "--no-editable",
                "--coverage-fail-under",
                "40" if namespace else "90",
                "--format",
                "json",
                "--timeout",
                str(NETWORK_TIMEOUT),
                "--setup-timeout",
                str(NETWORK_TIMEOUT),
            ],
        )

        payload = json.loads(result.stdout)
        assert payload["results"][version]["success"], payload
        assert result.exit_code == (0 if namespace else 1), payload
        coverage = payload["coverage"]
        assert coverage["covered_lines"] == 2
        assert coverage["total_lines"] == (4 if namespace else 3)
        assert coverage["missing_lines"][source] == [3]


class TestCoverageThroughUv:
    """The host's coverage is uv's, at the run's version (#254)."""

    def test_the_host_command_runs_the_pinned_coverage(self):
        from testudos.coverage import coverage_command, coverage_version

        result = subprocess.run(
            [*coverage_command(), "--version"],
            capture_output=True,
            text=True,
            timeout=NETWORK_TIMEOUT,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert f"version {coverage_version()}" in result.stdout

    @pytest.mark.parametrize("member", [False, True], ids=["project", "workspace-member"])
    def test_the_host_command_uses_the_projects_index(self, tmp_path, monkeypatch, member):
        """uv's tool commands ignore [[tool.uv.index]]; the environment builds do not.

        A dead default index makes the command fail naming that index, so it
        was asked, rather than PyPI. A workspace member picks up the root's.
        """
        from testudos.coverage import coverage_command

        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "root"\nversion = "0"\n'
            '[tool.uv.workspace]\nmembers = ["member"]\n'
            '[[tool.uv.index]]\nname = "internal"\nurl = "http://127.0.0.1:9/simple"\n'
            "default = true\n"
        )
        (tmp_path / "member").mkdir()
        (tmp_path / "member" / "pyproject.toml").write_text(
            '[project]\nname = "member"\nversion = "0"\n'
        )
        # Resolution has to reach the index. Nothing from outside may name an
        # index or turn the network off: not uv's variables, nor a user or XDG
        # system uv.toml (UV_NO_CONFIG would drop the project's too). The
        # cache is empty, and uv skips resolving when the base environment --
        # an active one, or the interpreter's -- satisfies --with, so the pin
        # is a coverage that was never released. No retries: nothing listens.
        monkeypatch.setenv("TESTUDOS_COVERAGE_VERSION", "0.0.0")
        no_config = tmp_path / "no-config"
        no_config.mkdir()
        env = {
            k: v for k, v in os.environ.items() if not k.startswith("UV_") and k != "VIRTUAL_ENV"
        }
        env |= {
            "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
            "UV_HTTP_RETRIES": "0",
            "XDG_CONFIG_HOME": str(no_config),
            "XDG_CONFIG_DIRS": str(no_config),
        }

        result = subprocess.run(
            [*coverage_command(), "--version"],
            cwd=tmp_path / "member" if member else tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=NETWORK_TIMEOUT,
            check=False,
        )

        assert result.returncode != 0, result.stdout
        assert "http://127.0.0.1:9/simple" in result.stderr

    def test_the_host_ignores_the_projects_python_version(self, tmp_path):
        """A `.python-version` coverage does not support would leave nothing to resolve."""
        from testudos.coverage import coverage_python

        (tmp_path / ".python-version").write_text("3.9\n")

        result = subprocess.run(
            [*coverage_python(), "-c", "import coverage, sys; print(sys.version_info[:2])"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=NETWORK_TIMEOUT,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(sys.version_info[:2])

    def test_a_run_ignores_a_cutoff_older_than_the_pin(self, tmp_path):
        """`[tool.uv] exclude-newer` before coverage==V's upload: setup, combine and
        report still find the pin, and --locked still accepts the lock."""
        import json

        from typer.testing import CliRunner

        from testudos.cli import app

        project = tmp_path / "cutoff"
        (project / "src" / "cutoff").mkdir(parents=True)
        (project / "tests").mkdir()
        (project / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["hatchling"]\n'
            'build-backend = "hatchling.build"\n'
            "[project]\n"
            'name = "cutoff"\n'
            'version = "0.1.0"\n'
            'requires-python = ">=3.11"\n'
            "[tool.uv]\n"
            'exclude-newer = "2026-06-01T00:00:00Z"\n'
        )
        (project / "src" / "cutoff" / "__init__.py").write_text("VALUE = 1\n")
        (project / "tests" / "test_value.py").write_text(
            "from cutoff import VALUE\n\ndef test_value():\n    assert VALUE == 1\n"
        )
        locked = subprocess.run(
            ["uv", "lock"],
            cwd=project,
            capture_output=True,
            text=True,
            timeout=NETWORK_TIMEOUT,
            check=False,
        )
        assert locked.returncode == 0, locked.stderr

        result = CliRunner().invoke(
            app,
            [
                "run",
                str(project),
                "--python",
                f"3.{sys.version_info.minor}",
                "--coverage",
                "--locked",
                "--format",
                "json",
                "--timeout",
                str(NETWORK_TIMEOUT),
                "--setup-timeout",
                str(NETWORK_TIMEOUT),
            ],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["coverage"]["percent_covered"] == 100.0, payload["coverage"]

    def test_reports_parse_syntax_newer_than_testudos_python(self, tmp_path):
        """Rendering parses the source, so on testudos' own Python a report of
        newer syntax fails after the whole suite has run."""
        import json

        from typer.testing import CliRunner

        from testudos.cli import app

        newer = sys.version_info.minor + 1
        if newer not in NEW_SYNTAX:
            pytest.skip(f"no syntax new in 3.{newer} to measure")
        project = tmp_path / "newer"
        (project / "src" / "newer").mkdir(parents=True)
        (project / "tests").mkdir()
        (project / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["hatchling"]\n'
            'build-backend = "hatchling.build"\n'
            "[project]\n"
            'name = "newer"\n'
            'version = "0.1.0"\n'
            f'requires-python = ">=3.{newer}"\n'
        )
        (project / "src" / "newer" / "__init__.py").write_text(f"VALUE = 1\n{NEW_SYNTAX[newer]}")
        (project / "tests" / "test_value.py").write_text(
            "from newer import VALUE\n\ndef test_value():\n    assert VALUE == 1\n"
        )

        result = CliRunner().invoke(
            app,
            [
                "run",
                str(project),
                "--python",
                f"3.{newer}",
                "--coverage",
                "--format",
                "json",
                "--timeout",
                str(NETWORK_TIMEOUT),
                "--setup-timeout",
                str(NETWORK_TIMEOUT),
            ],
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["coverage"]["percent_covered"] > 0

    async def test_the_rcfile_is_written_with_the_projects_config(self, tmp_path):
        from testudos.coverage import write_run_config_async

        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\n[tool.coverage.run]\nomit = ["*/generated/*"]\n'
        )

        text = (await write_run_config_async(tmp_path)).read_text()

        assert "*/generated/*" in text
        assert "subprocess" in text


class TestTheThresholdOfThePytestThatRan:
    """`--no-cov` replaces pytest-cov's check with the one the environment's pytest makes (#486)."""

    @pytest.mark.parametrize(
        ("pytest_version", "arguments", "fail_under"),
        [
            ("8.3.5", [], 100.0),
            ("8.3.5", [], None),
            ("9.2.0", ["-c", "pytest.ini"], 100.0),
            ("9.2.0", [], 40.0),
        ],
        ids=["pytest 8", "pytest 8 without pytest-cov", "pytest 9 with -c", "pytest 9"],
    )
    def test_with_two_configurations(self, tmp_path, pytest_version, arguments, fail_under):
        """The suite covers 75%. Only pytest 9 reads the 40% threshold in pytest.toml."""
        import json

        from typer.testing import CliRunner

        from testudos.cli import app

        (tmp_path / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["hatchling"]\n'
            'build-backend = "hatchling.build"\n'
            "[project]\n"
            'name = "foo"\n'
            'version = "0.1.0"\n'
            "[tool.testudos]\n"
            f"test-args = {json.dumps(arguments)}\n"
        )
        (tmp_path / "foo").mkdir()
        (tmp_path / "foo" / "__init__.py").write_text(
            "def one():\n    return 1\n\n\ndef two():\n    return 2\n"
        )
        (tmp_path / "test_foo.py").write_text(
            "from foo import one\n\n\ndef test_one():\n    assert one() == 1\n"
        )
        (tmp_path / "pytest.toml").write_text(
            '[pytest]\naddopts = ["--cov=foo", "--cov-fail-under=40"]\n'
        )
        ini_options = "-q" if fail_under is None else "--cov=foo --cov-fail-under=100"
        (tmp_path / "pytest.ini").write_text(f"[pytest]\naddopts = {ini_options}\n")
        plugins = [] if fail_under is None else ["--with", "pytest-cov==7.1.0"]

        result = CliRunner().invoke(
            app,
            [
                "run",
                str(tmp_path),
                "--python",
                f"3.{sys.version_info.minor}",
                "--coverage",
                "--coverage-source",
                "foo",
                "--with",
                f"pytest=={pytest_version}",
                *plugins,
                "--format",
                "json",
                "--timeout",
                str(NETWORK_TIMEOUT),
                "--setup-timeout",
                str(NETWORK_TIMEOUT),
            ],
        )

        coverage = json.loads(result.stdout)["coverage"]
        assert coverage["percent_covered"] == 75.0, coverage
        assert coverage.get("fail_under") == fail_under
        assert coverage["passed"] is (fail_under != 100.0)
        assert result.exit_code == (1 if fail_under == 100.0 else 0), result.output


class TestAPythonUvCannotDownload:
    """uv's hint, and its own list of Pythons, mark a uv too old for the Python asked for.

    Nothing is downloaded: uv refuses from the list of downloads it embeds.
    """

    @pytest.mark.parametrize(
        ("version", "downloads", "outdated"),
        [
            ("3.99", "automatic", True),
            # With downloads off, a newer uv would not help: no hint, not marked.
            ("3.99", "never", False),
            # uv hints at an update, but its list has later cycles than this.
            ("3.12.99", "automatic", False),
        ],
    )
    def test_only_a_python_past_uvs_downloads_is_marked(
        self, tmp_path, monkeypatch, version, downloads, outdated
    ):
        from testudos.executor import run_tests_sequential

        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.11"\n'
        )
        # Settings from the machine running the suite would stop the hint.
        monkeypatch.setenv("UV_NO_CONFIG", "1")
        for name in (
            "UV_OFFLINE",
            "UV_PYTHON_PREFERENCE",
            "UV_MANAGED_PYTHON",
            "UV_NO_MANAGED_PYTHON",
            "UV_PYTHON_DOWNLOADS_JSON_URL",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("UV_PYTHON_DOWNLOADS", downloads)

        result = run_tests_sequential(
            RunPlan(
                versions=[version],
                working_dir=tmp_path,
                setup=True,
                setup_timeout=NETWORK_TIMEOUT,
                timeout=NETWORK_TIMEOUT,
            )
        )[version]

        assert result.setup_failed, result.error
        assert result.uv_outdated is outdated, result.error


class TestResolutionModes:
    """`lowest-direct` installs the declared floor, `highest` the newest (#303)."""

    @pytest.fixture
    def project(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "floor"\nversion = "0"\nrequires-python = ">=3.11"\n'
            'dependencies = ["packaging>=22,<24"]\n'
            '[dependency-groups]\ndev = ["pytest>=8"]\n'
            '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        )
        (tmp_path / "src" / "floor").mkdir(parents=True)
        (tmp_path / "src" / "floor" / "__init__.py").write_text("")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_floor.py").write_text(
            "import os\nimport packaging\n\n\n"
            "def test_version():\n"
            "    assert packaging.__version__ == os.environ['EXPECTED']\n"
        )
        return tmp_path

    @pytest.mark.parametrize(
        ("resolution", "expected"), [("lowest-direct", "22.0"), ("highest", "23.2")]
    )
    def test_the_resolution_decides_the_version(self, project, monkeypatch, resolution, expected):
        from testudos.executor import run_single_test

        monkeypatch.setenv("EXPECTED", expected)
        result = run_single_test(
            RunPlan(working_dir=project, timeout=NETWORK_TIMEOUT, resolution=resolution),
            f"3.{sys.version_info.minor}",
            capture_output=True,
        )

        assert result.success, f"{result.output}\n{result.error}"


class TestTheInstalledPackage:
    """--no-editable tests the built wheel, so what it leaves out fails (#304)."""

    @pytest.fixture
    def project(self, tmp_path):
        # The wheel excludes data.txt; the source tree, which an editable
        # install imports from, still has it.
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "packed"\nversion = "0"\nrequires-python = ">=3.11"\n'
            '[dependency-groups]\ndev = ["pytest>=8"]\n'
            '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
            '[tool.hatch.build.targets.wheel]\nexclude = ["*.txt"]\n'
        )
        package = tmp_path / "src" / "packed"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "data.txt").write_text("payload")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_data.py").write_text(
            "from importlib.resources import files\n\n\n"
            "def test_the_data_ships():\n"
            "    assert (files('packed') / 'data.txt').read_text() == 'payload'\n"
        )
        return tmp_path

    @pytest.mark.parametrize(("editable", "passes"), [(True, True), (False, False)])
    def test_a_file_the_wheel_leaves_out(self, project, editable, passes):
        from testudos.executor import run_single_test

        result = run_single_test(
            RunPlan(working_dir=project, timeout=NETWORK_TIMEOUT, editable=editable),
            f"3.{sys.version_info.minor}",
            capture_output=True,
        )

        assert result.success is passes, f"{result.output}\n{result.error}"

    @pytest.mark.parametrize("coverage", [False, True])
    @pytest.mark.parametrize(
        ("command", "imported"),
        [("python check.py", "installed"), ("python tools/check.py", "installed with its helper")],
    )
    def test_a_script_imports_the_installed_package(
        self, tmp_path, monkeypatch, command, imported, coverage
    ):
        """A root-level script puts a flat layout's source first on its path (#488).

        One in a subdirectory does not, and keeps the modules beside it.
        """
        from testudos.executor import run_single_test

        monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "packed"\nversion = "0"\nrequires-python = ">=3.11"\n'
            '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        )
        check = (
            "import packed\n"
            "assert 'site-packages' in packed.__file__, packed.__file__\n"
            "print('installed', end='')\n"
        )
        for name, text in {
            "packed/__init__.py": "",
            "check.py": check,
            "tools/check.py": f"{check}import helper\n",
            "tools/helper.py": "print(' with its helper')\n",
        }.items():
            (tmp_path / name).parent.mkdir(exist_ok=True)
            (tmp_path / name).write_text(text)

        result = run_single_test(
            RunPlan(
                working_dir=tmp_path,
                timeout=NETWORK_TIMEOUT,
                editable=False,
                test_command=command,
                coverage=coverage,
            ),
            f"3.{sys.version_info.minor}",
            capture_output=True,
        )

        assert result.success, f"{result.output}\n{result.error}"
        assert imported in result.output

    @pytest.mark.parametrize(
        ("files", "expected"),
        [
            ({"example/__init__.py": "", "src/foo.c": ""}, "installed"),
            (
                {"src/example/__init__.py": "", "helper.py": "print('with its helper')\n"},
                "with its helper",
            ),
        ],
        ids=["flat, with C sources in src/", "src layout"],
    )
    def test_a_root_script_beside_a_src_directory(self, tmp_path, monkeypatch, files, expected):
        """Only a src/ that holds the package lets a root script keep its directory (#488)."""
        from testudos.executor import run_single_test

        monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "example"\nversion = "0"\nrequires-python = ">=3.11"\n'
            '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        )
        for name, text in files.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(text)
        (tmp_path / "check.py").write_text(
            "import example\n"
            "assert 'site-packages' in example.__file__, example.__file__\n"
            "print('installed')\n" + ("import helper\n" if "helper.py" in files else "")
        )

        result = run_single_test(
            RunPlan(
                working_dir=tmp_path,
                timeout=NETWORK_TIMEOUT,
                editable=False,
                test_command="python check.py",
            ),
            f"3.{sys.version_info.minor}",
            capture_output=True,
        )

        assert result.success, f"{result.output}\n{result.error}"
        assert expected in result.output
