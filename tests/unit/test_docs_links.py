"""Relative links and heading anchors of the user-facing documents resolve.

The README keeps the first screen and hands everything else to the guides in docs/ (task
d8fe3f0b), so a renamed heading or a moved file breaks the way to the detail. Older release
notes link to sections the README used to have; it keeps an anchor for each of them.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GUIDES = ("installation", "features", "dashboard", "usage", "mcp-tools", "technical-reference")
DOCUMENTS = (
    "README.md", "README.zh-CN.md", "INSTALL.md", "INSTALL.zh-CN.md", "plugin/README.md",
    "desktop/install.md", "desktop/install.zh-CN.md",
    *(f"docs/{name}{ext}" for name in GUIDES for ext in (".md", ".zh-CN.md")),
)
_LINK = re.compile(r"""(?:\]\(|\b(?:src|href)=")([^)"\s]+)""")
_HEADING = re.compile(r"^#{1,6} +(.+?) *$")
_EXTERNAL = re.compile(r"[a-z]+:")


def _prose(path: Path) -> list[str]:
    """The document's lines outside code fences."""
    lines, fenced = [], False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced:
            lines.append(line)
    return lines


def _anchors(path: Path) -> set[str]:
    """Anchors GitHub gives the headings, plus the explicit ones."""
    found: set[str] = set()
    for line in _prose(path):
        found.update(re.findall(r'<a id="([^"]+)"', line))
        if heading := _HEADING.match(line):
            text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading.group(1)).lower()
            slug = re.sub(r"[^\w\- ]", "", text).replace(" ", "-")
            count = sum(1 for known in found if re.fullmatch(re.escape(slug) + r"(-\d+)?", known))
            found.add(f"{slug}-{count}" if count else slug)
    return found


def _broken(document: str, targets: list[str]) -> list[str]:
    source, broken = ROOT / document, []
    for target in targets:
        if _EXTERNAL.match(target):
            continue
        name, _, anchor = target.partition("#")
        path = (source.parent / name).resolve() if name else source
        if not path.exists():
            broken.append(f"{target}: no such file")
        elif anchor and path.suffix == ".md" and anchor not in _anchors(path):
            broken.append(f"{target}: no such heading")
    return broken


@pytest.mark.parametrize("document", DOCUMENTS)
def test_relative_links_resolve(document: str):
    targets = [target for line in _prose(ROOT / document) for target in _LINK.findall(line)]
    assert targets, f"{document}: no links found, the scan stopped working"
    assert _broken(document, targets) == []


@pytest.mark.parametrize("changelog", ["CHANGELOG.md", "CHANGELOG.zh-CN.md"])
def test_readme_sections_named_by_published_release_notes_still_have_an_anchor(changelog: str):
    text = (ROOT / changelog).read_text(encoding="utf-8")
    targets = re.findall(r"\]\((README(?:\.zh-CN)?\.md#[^)\s]+)\)", text)
    assert targets
    assert _broken(changelog, targets) == []
