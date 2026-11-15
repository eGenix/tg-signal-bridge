#!/usr/bin/env python3
# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Print the section of a Keep a Changelog file for a given version.

Used by the release workflow to turn the changelog entry of a release into
the GitHub release notes.

Usage:

    python tools/changelog_section.py 0.1.0 [CHANGELOG.md]
    python tools/changelog_section.py v0.1.0

A leading "v" in the version is ignored. The heading line itself and link
reference definitions at the end of the file are not included. Exits with
status 1 if the version has no section or the section is empty.
"""

import re
import sys
from pathlib import Path

# Matches "## [1.2.3] - 2026-01-01", "## 1.2.3", "## [1.2.3]" etc.
HEADING_RE = re.compile(r"^##\s+\[?(?P<version>[^\]\s]+)\]?(?:\s.*)?$")
# Link reference definitions, e.g. "[1.2.3]: https://..."
LINK_REF_RE = re.compile(r"^\[[^\]]+\]:\s+\S+")


class SectionNotFound(Exception):
    """Raised when the changelog has no (non-empty) section for a version."""


def normalize_version(version: str) -> str:
    """Strip whitespace and a leading "v" from a version or tag name."""
    version = version.strip()
    return version.removeprefix("v")


def extract_section(text: str, version: str) -> str:
    """Return the body of the section for `version` in changelog `text`.

    The body is stripped of leading and trailing blank lines. Raises
    `SectionNotFound` if the section is missing or empty.
    """
    version = normalize_version(version)
    lines = text.splitlines()
    body: list[str] | None = None
    for line in lines:
        match = HEADING_RE.match(line)
        if match:
            if body is not None:
                break
            if normalize_version(match["version"]) == version:
                body = []
            continue
        if body is not None:
            if LINK_REF_RE.match(line):
                break
            body.append(line)
    if body is None:
        raise SectionNotFound(f"no changelog section for version {version}")
    section = "\n".join(body).strip("\n")
    if not section.strip():
        raise SectionNotFound(f"changelog section for version {version} is empty")
    return section + "\n"


def main(argv: list[str] | None = None) -> int:
    """Command line entry point."""
    args = sys.argv[1:] if argv is None else argv
    if not 1 <= len(args) <= 2:
        print(
            "usage: changelog_section.py VERSION [CHANGELOG]",
            file=sys.stderr,
        )
        return 2
    path = Path(args[1] if len(args) == 2 else "CHANGELOG.md")
    try:
        section = extract_section(path.read_text(encoding="utf-8"), args[0])
    except (OSError, SectionNotFound) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(section)
    return 0


if __name__ == "__main__":
    sys.exit(main())
