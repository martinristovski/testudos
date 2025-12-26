"""Tests for Justfile generation."""

from pathlib import Path
from unittest.mock import patch

import pytest

from testudo.justfile import (
    JustfileGenerationError,
    generate_justfile,
    generate_justfile_for_project,
    init_project,
    write_justfile,
)


class TestGenerateJustfile:
    """Tests for generate_justfile function."""

    def test_basic_generation(self):
        """Test basic Justfile generation."""
        content = generate_justfile(versions=["3.11", "3.12"])

        assert "test-311" in content
        assert "test-312" in content
        assert "test-all" in content
        assert "uv run --isolated --python=3.11" in content
        assert "uv run --isolated --python=3.12" in content

    def test_sequential_test_all(self):
        """Test that test-all is sequential by default."""
        content = generate_justfile(versions=["3.11", "3.12"], parallel=False)

        # Should not have [parallel] attribute
        assert "[parallel]" not in content
        # Should have dependencies listed
        assert "test-all:" in content

    def test_parallel_test_all(self):
        """Test that test-all has [parallel] when enabled."""
        content = generate_justfile(versions=["3.11", "3.12"], parallel=True)

        # Should have [parallel] attribute
        assert "[parallel]" in content
        assert "test-all:" in content

    def test_custom_test_command(self):
        """Test with custom test command."""
        content = generate_justfile(
            versions=["3.11"],
            test_command="python -m unittest",
        )

        assert "python -m unittest" in content

    def test_test_args(self):
        """Test with test arguments."""
        content = generate_justfile(
            versions=["3.11"],
            test_args=["-v", "--tb=short"],
        )

        assert "-v --tb=short" in content

    def test_version_recipes(self):
        """Test that all version recipes are generated."""
        content = generate_justfile(versions=["3.11", "3.12", "3.13"])

        assert "test-311:" in content
        assert "test-312:" in content
        assert "test-313:" in content

    def test_versions_recipe(self):
        """Test that versions info recipe is generated."""
        content = generate_justfile(versions=["3.11", "3.12"])

        assert "versions:" in content
        assert "3.11, 3.12" in content

    def test_default_recipe(self):
        """Test that default recipe calls test-all."""
        content = generate_justfile(versions=["3.11"])

        assert "default: test-all" in content

    def test_single_version(self):
        """Test generation with single version."""
        content = generate_justfile(versions=["3.12"])

        assert "test-312:" in content
        assert "test-all: test-312" in content

    def test_empty_test_args(self):
        """Test with empty test args."""
        content = generate_justfile(
            versions=["3.11"],
            test_args=[],
        )

        # Should not have trailing args
        assert "pytest\n" in content or "pytest\r\n" in content


class TestGenerateJustfileForProject:
    """Tests for generate_justfile_for_project function."""

    @pytest.fixture
    def temp_project(self, tmp_path):
        """Create a temporary project directory."""

        def _create(requires_python=">=3.11", testudo_config=""):
            pyproject = tmp_path / "pyproject.toml"
            content = f"""[project]
name = "test-package"
requires-python = "{requires_python}"
"""
            if testudo_config:
                content += f"\n[tool.testudo]\n{testudo_config}"
            pyproject.write_text(content)
            return tmp_path

        return _create

    def test_generate_from_project(self, temp_project):
        """Test generating Justfile from project."""
        project = temp_project()

        with patch("testudo.justfile.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11", "3.12"]

            content = generate_justfile_for_project(project)

            assert "test-311" in content
            assert "test-312" in content

    def test_uses_config_test_command(self, temp_project):
        """Test that project config is used."""
        project = temp_project(testudo_config='test-command = "python -m unittest"')

        with patch("testudo.justfile.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11"]

            content = generate_justfile_for_project(project)

            assert "python -m unittest" in content

    def test_uses_config_parallel(self, temp_project):
        """Test that parallel config is respected."""
        project = temp_project(testudo_config="parallel = true")

        with patch("testudo.justfile.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11", "3.12"]

            content = generate_justfile_for_project(project)

            assert "[parallel]" in content

    def test_parallel_override(self, temp_project):
        """Test that parallel can be overridden."""
        project = temp_project(testudo_config="parallel = false")

        with patch("testudo.justfile.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11", "3.12"]

            # Override to parallel
            content = generate_justfile_for_project(project, parallel=True)

            assert "[parallel]" in content

    def test_version_resolution_error(self, temp_project):
        """Test error when version resolution fails."""
        project = temp_project()

        with patch("testudo.justfile.resolve_test_versions") as mock_resolve:
            mock_resolve.side_effect = Exception("Version resolution failed")

            with pytest.raises(JustfileGenerationError) as exc_info:
                generate_justfile_for_project(project)

            assert "Failed to resolve versions" in str(exc_info.value)

    def test_config_load_error(self, tmp_path):
        """Test error when config loading fails."""
        # Create invalid pyproject.toml
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("invalid toml content {{{")

        with pytest.raises(JustfileGenerationError) as exc_info:
            generate_justfile_for_project(tmp_path)

        assert "Failed to load config" in str(exc_info.value)


class TestWriteJustfile:
    """Tests for write_justfile function."""

    def test_write_new_file(self, tmp_path):
        """Test writing a new Justfile."""
        output_path = tmp_path / "justfile"
        content = "test content"

        result = write_justfile(output_path, content)

        assert result == output_path
        assert output_path.read_text() == content

    def test_overwrite_existing(self, tmp_path):
        """Test overwriting existing Justfile with force."""
        output_path = tmp_path / "justfile"
        output_path.write_text("old content")

        write_justfile(output_path, "new content", overwrite=True)

        assert output_path.read_text() == "new content"

    def test_error_existing_no_force(self, tmp_path):
        """Test error when file exists without force."""
        output_path = tmp_path / "justfile"
        output_path.write_text("existing content")

        with pytest.raises(JustfileGenerationError) as exc_info:
            write_justfile(output_path, "new content", overwrite=False)

        assert "already exists" in str(exc_info.value)
        assert "--force" in str(exc_info.value)

    def test_returns_path(self, tmp_path):
        """Test that written path is returned."""
        output_path = tmp_path / "justfile"

        result = write_justfile(output_path, "content")

        assert isinstance(result, Path)
        assert result == output_path


class TestInitProject:
    """Tests for init_project function."""

    @pytest.fixture
    def temp_project(self, tmp_path):
        """Create a temporary project directory."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("""[project]
name = "test-package"
requires-python = ">=3.11"
""")
        return tmp_path

    def test_init_creates_justfile(self, temp_project):
        """Test that init creates a Justfile."""
        with patch("testudo.justfile.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11", "3.12"]

            result = init_project(temp_project)

            assert result.exists()
            assert result.name == "justfile"
            content = result.read_text()
            assert "test-311" in content

    def test_init_force_overwrites(self, temp_project):
        """Test that init with force overwrites existing."""
        justfile = temp_project / "justfile"
        justfile.write_text("old content")

        with patch("testudo.justfile.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11"]

            result = init_project(temp_project, force=True)

            assert "test-311" in result.read_text()

    def test_init_error_existing(self, temp_project):
        """Test that init errors if Justfile exists without force."""
        justfile = temp_project / "justfile"
        justfile.write_text("existing")

        with patch("testudo.justfile.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11"]

            with pytest.raises(JustfileGenerationError):
                init_project(temp_project, force=False)

    def test_init_with_parallel(self, temp_project):
        """Test init with parallel option."""
        with patch("testudo.justfile.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11", "3.12"]

            result = init_project(temp_project, parallel=True)

            content = result.read_text()
            assert "[parallel]" in content

    def test_init_without_parallel(self, temp_project):
        """Test init without parallel option."""
        with patch("testudo.justfile.resolve_test_versions") as mock_resolve:
            mock_resolve.return_value = ["3.11", "3.12"]

            result = init_project(temp_project, parallel=False)

            content = result.read_text()
            assert "[parallel]" not in content
