"""Configuration loading for testudo.

This module handles loading and validating configuration from pyproject.toml.
Configuration can be specified in [tool.testudo] section.
"""

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class TestudoConfig:
    """Configuration for testudo test execution.

    This configuration can be specified in pyproject.toml under [tool.testudo]:

    [tool.testudo]
    python-versions = ["3.11", "3.12", "3.13"]  # Optional: override auto-detection
    test-command = "pytest"                      # Test command to run (default: pytest)
    test-args = ["-v", "--tb=short"]            # Additional arguments for test command
    parallel = false                             # Run tests in parallel (default: false)
    max-jobs = 4                                 # Max parallel jobs (default: number of versions)
    include-prerelease = false                   # Include pre-release Python versions
    """

    python_versions: list[str] | None = None
    test_command: str = "pytest"
    test_args: list[str] = field(default_factory=list)
    parallel: bool = False
    max_jobs: int | None = None
    include_prerelease: bool = False

    @classmethod
    def from_pyproject(cls, path: Path | str = "pyproject.toml") -> "TestudoConfig":
        """Load configuration from pyproject.toml.

        Args:
            path: Path to pyproject.toml file (default: "pyproject.toml")

        Returns:
            TestudoConfig instance with loaded configuration

        Note:
            If pyproject.toml doesn't exist or doesn't have [tool.testudo],
            returns a config with default values.
        """
        path = Path(path)

        # If file doesn't exist, return defaults
        if not path.exists():
            return cls()

        with open(path, "rb") as f:
            data = tomllib.load(f)

        # Get [tool.testudo] section, or empty dict if not present
        tool_config = data.get("tool", {}).get("testudo", {})

        # Convert kebab-case keys to snake_case for Python
        return cls(
            python_versions=tool_config.get("python-versions"),
            test_command=tool_config.get("test-command", "pytest"),
            test_args=tool_config.get("test-args", []),
            parallel=tool_config.get("parallel", False),
            max_jobs=tool_config.get("max-jobs"),
            include_prerelease=tool_config.get("include-prerelease", False),
        )

    def get_effective_max_jobs(self, num_versions: int) -> int:
        """Get the effective maximum number of parallel jobs.

        Args:
            num_versions: Number of Python versions to test

        Returns:
            Maximum number of parallel jobs (defaults to num_versions if not specified)
        """
        return self.max_jobs if self.max_jobs is not None else num_versions
