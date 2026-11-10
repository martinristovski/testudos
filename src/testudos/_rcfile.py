"""Write a project's coverage config plus subprocess measurement, as an rcfile.

Not imported by testudos: it runs as a script under the coverage the run
measures with (``uv run --no-project --with coverage==V python -I _rcfile.py
DIR``), because it needs coverage's own config reader and testudos'
interpreter does not carry coverage. Standard library and coverage only.

``--rcfile`` replaces the project's configuration rather than adding to it, so
the project's settings -- omit patterns, exclusions, plugins, path remapping --
are read with coverage's reader, from the files it would read in the project,
and written back out with ``patch`` extended, so pytest-xdist workers and other
subprocesses are measured too. What to measure is written as coverage read it,
and testudos decides from it whether the project's selection applies
(``coverage._measuring()``).
"""

import configparser
import io
import os
import sys
from pathlib import Path

from coverage.config import CoverageConfig, config_files_to_try
from coverage.exceptions import CoverageException


def _ini_value(value: object) -> str:
    """One coverage config value, as its INI reader reads it back.

    coverage expands ``$VAR`` in every value it reads, and the values here
    were expanded already, so a literal ``$`` is written as ``$$``.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list | tuple):
        return "".join(f"\n{str(item).replace('$', '$$')}" for item in value)
    return str(value).replace("$", "$$")


# The comment that says the project's configuration is not in the file, which
# coverage.run_config_problem() looks for: the same text as
# coverage._UNREAD_CONFIG, which this script cannot import. The reason follows
# on the same line, whitespace collapsed: configparser's messages run over
# several lines, and a line after the comment would be read as INI.
UNREAD_CONFIG = "# The project's coverage config was not used: "


def render(working_dir: Path) -> str:
    """The rcfile's text for a project."""
    config = CoverageConfig()
    unreadable = None
    try:
        for name, our_file, specified in config_files_to_try(True):
            path = Path(name) if os.path.isabs(name) else working_dir / name
            if config.from_file(str(path), lambda _msg: None, our_file=our_file):
                break
            if specified:
                unreadable = f"{path} could not be read"
                break
    except (CoverageException, OSError, ValueError) as e:
        unreadable = str(e)
    if unreadable is not None:
        # Still written, with subprocess measurement alone: the command names
        # this file. combine and report read the project's config
        # themselves, and say what is wrong with it in coverage's words.
        config = CoverageConfig()

    defaults = CoverageConfig()
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    for attr, where, *_type in CoverageConfig.CONFIG_FILE_OPTIONS:
        value = getattr(config, attr)
        if attr.startswith("_") or value is None or value == getattr(defaults, attr):
            continue
        section, option = where.split(":")
        if not parser.has_section(section):
            parser.add_section(section)
        parser.set(section, option, _ini_value(value))

    if not parser.has_section("run"):
        parser.add_section("run")
    parser.set("run", "patch", _ini_value([*config.patch, "subprocess"]))
    # The top process of a pytest-xdist run collects nothing -- its workers
    # do -- and coverage warns about that on every run. testudos warns about
    # a run that measured nothing at all, which is the case that matters.
    parser.set(
        "run",
        "disable_warnings",
        _ini_value([*config.disable_warnings, "no-data-collected"]),
    )
    if config.paths:
        parser.add_section("paths")
        for alias, locations in config.paths.items():
            parser.set("paths", alias, _ini_value(locations))
    for plugin, options in config.plugin_options.items():
        if not parser.has_section(plugin):
            parser.add_section(plugin)
        for option, value in options.items():
            parser.set(plugin, option, _ini_value(value))

    buffer = io.StringIO()
    if unreadable is not None:
        buffer.write(f"{UNREAD_CONFIG}{' '.join(unreadable.split())}\n")
    parser.write(buffer)
    return buffer.getvalue()


if __name__ == "__main__":
    sys.stdout.write(render(Path(sys.argv[1])))
