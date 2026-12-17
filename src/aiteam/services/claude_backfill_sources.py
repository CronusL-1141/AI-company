"""Locate original Claude transcripts for one offline usage backfill.

A path still in place is authoritative. A file recovered by name after a
move must be checked against the source's stored usage, one bucket at a time.
This index lives only for the command, never in the API's per-session cache.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from aiteam import paths
from aiteam.api import agent_context, cc_config_scope, session_probe
from aiteam.services.usage_coverage import LEADER_ROLE


@dataclass(frozen=True)
class TranscriptFiles:
    paths: tuple[Path, ...]
    recovered: bool = False


def _project_roots(reported: Iterable[str], stored: Iterable[str | None]) -> list[Path]:
    """The active, default, installed, session-reported and observed local config folders."""
    roots = [session_probe._claude_projects_dir(), Path(paths.CC_DEFAULT_CONFIG_DIR).expanduser() / "projects"]
    installed = (entry.get("config_dir") for entry in paths.install_records() if entry.get("host") == "cc")
    for raw in (*installed, *reported):
        if folder := cc_config_scope.accept(raw):
            roots.append(folder / "projects")
    for name in stored:
        if folder := cc_config_scope.folder_of_transcript(name):
            roots.append(folder / "projects")
    unique: dict[Path, Path] = {}
    for root in dict.fromkeys(roots):
        try:
            if root.is_dir():
                unique.setdefault(root.resolve(), root)
        except (OSError, RuntimeError):
            continue
    return list(unique.values())


class TranscriptIndex:
    """Keep every distinct filename match. The first exact match wins per measured cell."""

    def __init__(self, reported: Iterable[str], stored: Iterable[str | None]) -> None:
        self._files: dict[str, list[Path]] = defaultdict(list)
        self._current: dict[str, Path] = {}
        self._claimed: set[Path] = set()
        current = session_probe._claude_projects_dir()
        for root in _project_roots(reported, stored):
            for path in sorted(root.rglob("*.jsonl")):
                if not path.is_file():
                    continue
                self._files[path.name].append(path)
                if root == current:
                    relative = path.relative_to(root)
                    if len(relative.parts) == 2 or relative.parts[2:3] == ("subagents",):
                        self._current.setdefault(path.name, path)

    def locate(
        self, *, stored: str | None, role: str, session_id: str | None,
        cc_id: str | None, project_root: str | None,
    ) -> TranscriptFiles | None:
        """Prefer the original path. Preserve the ordinary lookup for unregistered sessions."""
        if stored:
            path = Path(stored)
            if path.is_file():
                return TranscriptFiles((path,))
            name = path.name
        elif role == LEADER_ROLE:
            name = f"{session_id}.jsonl"
            if path := self._current.get(name):
                return TranscriptFiles((path,))
        elif cc_id:
            name = f"agent-{cc_id}.jsonl"
            path = agent_context.locate_transcript(
                stored_path=None, cc_tool_use_id=cc_id, session_id=session_id, project_root=project_root,
                index=self._current,
            )
            if path:
                return TranscriptFiles((path,))
        else:
            return None
        matches = self._files.get(name)
        return TranscriptFiles(tuple(matches), recovered=True) if matches else None

    def claim(self, files: TranscriptFiles) -> TranscriptFiles | None:
        """A real file contributes to only one source even through a directory alias."""
        selected = []
        for path in files.paths:
            resolved = path.resolve()
            if resolved not in self._claimed:
                self._claimed.add(resolved)
                selected.append(path)
        return TranscriptFiles(tuple(selected), files.recovered) if selected else None
