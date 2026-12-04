"""Agent template config routes — list and update agent .md files."""

from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from aiteam.services import managed_paths
from aiteam.services.agent_template_registry import shipped, template_dirs, writable_user_agents_dir
from aiteam.types import RouteSurface

router = APIRouter(prefix="/api/agents-config", tags=["agents-config"])
# Sync face of these routes (aiteam.sync.surface): Agent template files in this machine's config folder.
ROUTE_SURFACE = RouteSurface.local()


def _parse_frontmatter(content: str) -> tuple[dict, str]:
    """Parse YAML frontmatter from markdown content.

    Returns (meta_dict, body) tuple. No external YAML dep — simple string splitting.
    Supports scalar values, list values (- item), and skips block scalars (> |).
    """
    if not content.startswith("---"):
        return {}, content

    parts = content.split("---", 2)
    if len(parts) < 3:
        return {}, content

    frontmatter_str = parts[1]
    body = parts[2].lstrip("\n")

    meta: dict = {}
    current_key: str | None = None
    current_is_list = False
    skip_block_scalar = False

    for line in frontmatter_str.splitlines():
        # List item under current key
        stripped = line.strip()
        if stripped.startswith("- ") and current_key is not None and current_is_list:
            meta[current_key].append(stripped[2:].strip())
            continue

        if ":" in line and not line.startswith(" ") and not line.startswith("\t"):
            key, _, value = line.partition(":")
            key = key.strip()
            value = value.strip()

            # Block scalar: skip multi-line value, store empty string
            if value in (">", "|", ">-", "|-", ">+", "|+"):
                meta[key] = ""
                current_key = key
                current_is_list = False
                skip_block_scalar = True
                continue

            skip_block_scalar = False

            if value == "":
                # Possibly a list follows
                meta[key] = []
                current_key = key
                current_is_list = True
            else:
                meta[key] = value
                current_key = key
                current_is_list = False
        elif skip_block_scalar:
            # Accumulate block scalar lines into the value
            if current_key is not None:
                sep = " " if meta[current_key] else ""
                meta[current_key] = meta[current_key] + sep + stripped

    return meta, body


def _build_content(original_meta: dict, updates: dict, prompt: str) -> str:
    """Rebuild markdown file content preserving all original fields.

    Merges updates into original_meta so unknown fields (skills, tools, etc.) are retained.
    description is sanitised: newlines replaced with spaces to avoid breaking frontmatter.
    """
    # Sanitise description: strip newlines so frontmatter stays valid
    if "description" in updates and updates["description"]:
        updates = {**updates, "description": updates["description"].replace("\n", " ").replace("\r", "").strip()}

    # Merge: updates override original, but only for non-empty update values
    merged = dict(original_meta)
    for k, v in updates.items():
        if v or k in original_meta:
            merged[k] = v

    lines = ["---"]
    for key, value in merged.items():
        if isinstance(value, list):
            lines.append(f"{key}:")
            for item in value:
                lines.append(f"  - {item}")
        else:
            lines.append(f"{key}: {value}")
    lines.append("---")
    lines.append("")
    lines.append(prompt)
    return "\n".join(lines)


def _scan_templates() -> list[dict[str, Any]]:
    """Scan both directories; the user's agents/ takes priority over plugin/agents/."""
    user_dir, plugin_dir = template_dirs()
    # Collect plugin templates first
    plugin_files: dict[str, Path] = {}
    if plugin_dir.exists():
        for f in sorted(plugin_dir.glob("*.md")):
            plugin_files[f.name] = f

    # The user's dir overrides plugin dir
    home_files: dict[str, Path] = {}
    if user_dir.exists():
        for f in sorted(user_dir.glob("*.md")):
            home_files[f.name] = f

    # Merge: home takes priority
    all_files: dict[str, Path] = {**plugin_files, **home_files}

    results: list[dict[str, Any]] = []
    for filename, path in sorted(all_files.items()):
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            continue
        meta, body = _parse_frontmatter(content)
        results.append(
            {
                "filename": filename,
                "name": meta.get("name", path.stem),
                "description": meta.get("description", ""),
                "model": meta.get("model", ""),
                "color": meta.get("color", ""),
                "prompt": body,
            }
        )

    return results


class AgentTemplateUpdate(BaseModel):
    name: str
    description: str = ""
    model: str = ""
    color: str = ""
    prompt: str = ""


@router.get("")
async def list_agent_templates() -> dict[str, Any]:
    """List all agent templates from the user's agents/ and the shipped ones.

    ``problem``: the template lookup's sentence when the shipped tree is incomplete
    (design §10.4 A, every reader reports it), "" otherwise.
    """
    return {"data": _scan_templates(), "problem": shipped().problem}


def _refusal(target: Path, seen: managed_paths.Seen, content: str) -> HTTPException:
    """Why an edit is not written (design §10.4 B: a write never follows a link), with the content to save by hand."""
    if seen.link is not None:
        reason = (f"{target} 在你自己的符号链接处或其下（{managed_paths.describe_link(seen.link)}），"
                  "OS 不往里写；要保存这份修改，请把下面的内容手动写进链接指向的文件")
    else:
        reason = f"{target} 无法判定（读不出或不是普通文件），OS 不写；修好它后重试，或手动保存下面的内容"
    return HTTPException(status_code=409, detail={"message": reason, "path": str(target), "content": content})


@router.put("/{filename}")
async def update_agent_template(filename: str, body: AgentTemplateUpdate) -> dict[str, Any]:
    """Update an agent template file."""
    # Validate filename — only allow safe names
    if not re.match(r"^[\w\-]+\.md$", filename):
        raise HTTPException(status_code=400, detail="Invalid filename")
    # Off the event loop: on Windows a replace whose target another process holds is
    # retried for seconds (managed_paths.REPLACE_WAIT).
    return await asyncio.to_thread(_save_template, filename, body)


# One save per template at a time: each reads the whole file, edits it and writes it back.
_TEMPLATE_LOCKS: dict[str, threading.Lock] = {}


def _template_lock(filename: str) -> threading.Lock:
    # casefold: on a case-insensitive disk two spellings are one file.
    return _TEMPLATE_LOCKS.setdefault(filename.casefold(), threading.Lock())


def _save_template(filename: str, body: AgentTemplateUpdate) -> dict[str, Any]:
    """Save one template in the user's agents/ folder, after any save of it already under way."""
    with _template_lock(filename):
        return _edit_template(filename, body)


def _edit_template(filename: str, body: AgentTemplateUpdate) -> dict[str, Any]:
    """Read, edit and write one template in the user's agents/ folder."""
    # The edit lands in the API's own config folder, never one a request named. Read the
    # existing file (through a link: reads may follow) to keep unknown frontmatter fields.
    user_dir = writable_user_agents_dir()
    home_path = user_dir / filename
    plugin_path = template_dirs()[1] / filename
    seen = managed_paths.inspect(user_dir.parent, home_path, follow=True)

    original_meta: dict = {}
    if seen.data:
        original_meta, _ = _parse_frontmatter(seen.data.decode("utf-8", errors="replace"))
    elif not seen.present and plugin_path.exists():
        original_meta, _ = _parse_frontmatter(plugin_path.read_text(encoding="utf-8"))

    updates = {
        "name": body.name,
        "description": body.description,
        "model": body.model,
        "color": body.color,
    }
    new_content = _build_content(original_meta, updates, body.prompt)

    # Write only to the user's agents/ (the shipped templates are read-only defaults), and
    # never through a link or over what cannot be judged.
    if seen.link is not None or seen.kind in ("unknown", "other"):
        raise _refusal(home_path, seen, new_content)
    try:
        managed_paths.write_bytes(user_dir.parent, home_path, new_content.encode("utf-8"))
    except managed_paths.LinkedPathError as exc:  # a link appeared after the look above
        raise _refusal(home_path, managed_paths.Seen("linked", exc.link), new_content) from None

    return {
        "data": {
            "filename": filename,
            "name": body.name,
            "description": body.description,
            "model": body.model,
            "color": body.color,
            "prompt": body.prompt,
        },
        "written_to": [str(home_path)],
    }
