"""Justfile generation for testudo.

This module handles generating Justfiles with per-version test recipes
using Jinja2 templates.
"""

from functools import lru_cache
from pathlib import Path

from jinja2 import Environment, PackageLoader, select_autoescape

from testudo.config import TestudoConfig
from testudo.versions import resolve_test_versions


class JustfileGenerationError(Exception):
    """Raised when Justfile generation fails."""

    pass


@lru_cache(maxsize=1)
def _get_template_env() -> Environment:
    """Get the Jinja2 template environment (cached).

    The environment is cached since it's expensive to create and
    doesn't change during runtime.

    Returns:
        Jinja2 Environment configured for testudo templates
    """
    return Environment(
        loader=PackageLoader("testudo", "templates"),
        autoescape=select_autoescape(),
        keep_trailing_newline=True,
    )


def generate_justfile(
    versions: list[str],
    test_command: str = "pytest",
    test_args: list[str] | None = None,
    parallel: bool = False,
) -> str:
    """Generate a Justfile for multi-Python version testing.

    Args:
        versions: List of Python versions to include (e.g., ["3.11", "3.12"])
        test_command: Test command to run (default: pytest)
        test_args: Additional arguments for test command
        parallel: Whether to use parallel execution for test-all recipe

    Returns:
        Generated Justfile content as a string
    """
    env = _get_template_env()
    template = env.get_template("justfile.j2")

    # Generate version recipe names for dependencies
    version_recipes = [f"test-{v.replace('.', '')}" for v in versions]

    content = template.render(
        versions=versions,
        version_recipes=version_recipes,
        test_command=test_command,
        test_args=test_args or [],
        parallel=parallel,
    )

    return content


def generate_justfile_for_project(
    project_path: Path | str = ".",
    parallel: bool | None = None,
) -> str:
    """Generate a Justfile for a specific project.

    Uses the project's pyproject.toml to determine versions and configuration.

    Args:
        project_path: Path to the project directory
        parallel: Override parallel setting (None uses config value)

    Returns:
        Generated Justfile content as a string

    Raises:
        JustfileGenerationError: If generation fails
    """
    project_path = Path(project_path)
    pyproject_path = project_path / "pyproject.toml"

    # Load config
    try:
        config = TestudoConfig.from_pyproject(pyproject_path)
    except Exception as e:
        raise JustfileGenerationError(f"Failed to load config: {e}") from e

    # Resolve versions
    try:
        versions = resolve_test_versions(
            pyproject_path=pyproject_path,
            explicit_versions=config.python_versions,
        )
    except Exception as e:
        raise JustfileGenerationError(f"Failed to resolve versions: {e}") from e

    # Use override or config value for parallel
    use_parallel = parallel if parallel is not None else config.parallel

    return generate_justfile(
        versions=versions,
        test_command=config.test_command,
        test_args=config.test_args,
        parallel=use_parallel,
    )


def write_justfile(
    output_path: Path | str,
    content: str,
    overwrite: bool = False,
) -> Path:
    """Write Justfile content to a file.

    Args:
        output_path: Path where to write the Justfile
        content: Justfile content to write
        overwrite: Whether to overwrite existing file

    Returns:
        Path to the written file

    Raises:
        JustfileGenerationError: If file exists and overwrite is False
    """
    output_path = Path(output_path)

    if output_path.exists() and not overwrite:
        raise JustfileGenerationError(
            f"Justfile already exists at {output_path}. Use --force to overwrite."
        )

    output_path.write_text(content)
    return output_path


def init_project(
    project_path: Path | str = ".",
    parallel: bool | None = None,
    force: bool = False,
) -> Path:
    """Initialize a project with a generated Justfile.

    Args:
        project_path: Path to the project directory
        parallel: Override parallel setting (None uses config value)
        force: Whether to overwrite existing Justfile

    Returns:
        Path to the written Justfile

    Raises:
        JustfileGenerationError: If initialization fails
    """
    project_path = Path(project_path)
    justfile_path = project_path / "justfile"

    content = generate_justfile_for_project(
        project_path=project_path,
        parallel=parallel,
    )

    return write_justfile(
        output_path=justfile_path,
        content=content,
        overwrite=force,
    )
