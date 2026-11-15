"""Tests for tools/changelog_section.py."""

import importlib.util
import sys
from pathlib import Path

import pytest

TOOL_PATH = Path(__file__).resolve().parent.parent / "tools" / "changelog_section.py"


def load_tool():
    """Import the tool script as a module."""
    spec = importlib.util.spec_from_file_location("changelog_section", TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = load_tool()

CHANGELOG = """\
# Changelog

Intro text.

## [Unreleased]

### Added

- Upcoming thing

## [1.2.0] - 2026-11-01

### Added

- Feature A
- Feature B

### Fixed

- Bug C

## [1.1.0] - 2026-10-01

- Old entry

## 1.0.0

- First

## [0.9.0] - 2026-01-01

[Unreleased]: https://example.com/compare/v1.2.0...HEAD
[1.2.0]: https://example.com/releases/tag/v1.2.0
"""


def test_extracts_middle_section():
    """The section stops at the next version heading."""
    section = tool.extract_section(CHANGELOG, "1.2.0")
    assert section == (
        "### Added\n\n- Feature A\n- Feature B\n\n### Fixed\n\n- Bug C\n"
    )


def test_accepts_tag_name():
    """A leading "v" (as in git tags) is ignored."""
    assert tool.extract_section(CHANGELOG, "v1.1.0") == "- Old entry\n"


def test_heading_without_brackets():
    """Headings without brackets and date are recognized."""
    assert tool.extract_section(CHANGELOG, "1.0.0") == "- First\n"


def test_unreleased_section():
    """The Unreleased section can be extracted as well."""
    assert tool.extract_section(CHANGELOG, "Unreleased") == (
        "### Added\n\n- Upcoming thing\n"
    )


def test_version_prefix_does_not_match():
    """Versions must match exactly, not by prefix."""
    with pytest.raises(tool.SectionNotFound):
        tool.extract_section(CHANGELOG, "1.2")


def test_missing_version():
    """A missing version raises SectionNotFound."""
    with pytest.raises(tool.SectionNotFound, match="no changelog section"):
        tool.extract_section(CHANGELOG, "3.0.0")


def test_empty_section_stops_at_link_refs():
    """Link reference definitions end the last section; empty is an error."""
    with pytest.raises(tool.SectionNotFound, match="empty"):
        tool.extract_section(CHANGELOG, "0.9.0")


def test_main_prints_section(tmp_path, capsys):
    """The CLI prints the section and exits with 0."""
    path = tmp_path / "CHANGELOG.md"
    path.write_text(CHANGELOG, encoding="utf-8")
    assert tool.main(["v1.1.0", str(path)]) == 0
    assert capsys.readouterr().out == "- Old entry\n"


def test_main_missing_version(tmp_path, capsys):
    """The CLI exits with 1 and an error message for unknown versions."""
    path = tmp_path / "CHANGELOG.md"
    path.write_text(CHANGELOG, encoding="utf-8")
    assert tool.main(["9.9.9", str(path)]) == 1
    assert "no changelog section" in capsys.readouterr().err


def test_main_usage(capsys):
    """Wrong argument counts print usage and exit with 2."""
    assert tool.main([]) == 2
    assert "usage" in capsys.readouterr().err


def test_project_changelog_has_current_version():
    """The project changelog has a section for the pyproject version."""
    import tomllib

    root = TOOL_PATH.parent.parent
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert tool.extract_section(changelog, version).strip()
