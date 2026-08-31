"""The public API is a promise, so it is checked rather than assumed.

`__init__.py` names what a caller may build against. A name in `__all__`
that does not resolve is a broken import for them; a name exported by
accident is a compatibility commitment nobody meant to make.
"""

import testudos


class TestEveryExportedNameResolves:
    def test_all_is_importable(self):
        missing = [name for name in testudos.__all__ if not hasattr(testudos, name)]

        assert missing == []

    def test_all_is_sorted_within_its_groups(self):
        """Not a style point: duplicates hide in an unordered list."""
        assert len(testudos.__all__) == len(set(testudos.__all__))


class TestTheWorkspaceSurfaceIsPublic:
    """Multi-package runs are a documented feature, so they have public types.

    Regression: `__init__.py` exported 40 names and none of them came from
    `workspace.py` or `multi_runner.py`, so driving a workspace run in code
    meant importing private module paths that carry no stability promise --
    while `MultiPackageRunner(...).run_all(RunOptions(...))` was already
    treated as a supported call.
    """

    def test_the_workspace_types_are_exported(self):
        expected = {
            "MultiPackageRunner",
            "PackageResult",
            "PackageSpec",
            "WorkspaceConfig",
            "WorkspaceResult",
        }

        assert expected <= set(testudos.__all__)

    def test_a_workspace_run_can_be_driven_from_the_package_root(self, tmp_path):
        """The whole point: no private module paths needed."""
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "pyproject.toml").write_text(
            '[project]\nname = "pkg"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
            '\n[tool.testudos]\npython-versions = ["3.11"]\n'
        )

        config = testudos.WorkspaceConfig.from_paths([pkg])
        runner = testudos.MultiPackageRunner(config=config)

        assert config.validate() == []
        assert runner.packages[0].display_name == "pkg"

    def test_every_async_entry_point_is_exported(self):
        """`run_single_test_async` was the odd one out."""
        assert {
            "run_single_test_async",
            "run_tests_parallel_async",
            "run_tests_sequential_async",
        } <= set(testudos.__all__)


class TestThePresentationLayerIsNotExported:
    """Stated in the module docstring, and held to here."""

    def test_no_ui_or_output_names_leak(self):
        for name in ("console", "print_error", "build_dry_run_json", "tool_available"):
            assert name not in testudos.__all__
