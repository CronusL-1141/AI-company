"""Resolve the entry files referenced by a Dashboard build, without loading FastAPI."""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts: list[str] = []
        self.styles: list[str] = []
        self.icons: list[str] = []

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "script" and fields.get("src"):
            self.scripts.append(fields["src"])
        elif tag == "link" and fields.get("href"):
            if fields.get("rel") == "stylesheet":
                self.styles.append(fields["href"])
            if fields.get("rel") == "icon":
                self.icons.append(fields["href"])


def page_assets(html: str, *, include_icons: bool = True) -> dict[str, str]:
    """Return local file paths and their kinds. Refuse incomplete and external entry points."""
    page = _Page()
    page.feed(html)
    page.close()
    if not page.scripts:
        return {}
    assets = {}
    for kind, references in (("script", page.scripts), ("style", page.styles),
                             ("icon", page.icons if include_icons else [])):
        for reference in references:
            url = urlsplit(reference)
            path = PurePosixPath(url.path.removeprefix("/"))
            if (url.scheme or url.netloc or path.parts[:1] != ("assets",) or ".." in path.parts
                    or "\\" in reference or reference.startswith("//")):
                return {}
            assets[path.as_posix()] = kind
    return assets


def dashboard_ready(directory: Path) -> bool:
    """Check the files that the page requests. Full hashes are a release check."""
    try:
        html = (directory / "index.html").read_text(encoding="utf-8")
        assets = page_assets(html)
        root = (directory / "assets").resolve()
        return bool(assets) and all(
            (directory / name).is_file() and (directory / name).resolve().is_relative_to(root) for name in assets
        )
    except (OSError, ValueError, RuntimeError):
        return False
