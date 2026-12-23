"""Reminders about a command (S1) or a written file (S2). They never refuse."""

from __future__ import annotations

import os
import re

from aiteam.paths import os_data_dir
from aiteam.services.tool_guard import shell_lexer as lx

_DELETES_WILDCARD_RE = re.compile(r"rm\s+-[^\s]*[rR][^\s]*\s+\*")
_DESTROYS_DATABASE_RE = re.compile(r"\b(DROP\s+TABLE|DROP\s+DATABASE|TRUNCATE)\b", re.IGNORECASE)
_HARDCODED_SECRET_RE = re.compile(r"(password|secret|api_key|token)\s*=\s*['\"][^'\"]+['\"]", re.IGNORECASE)


def on_command(cmd: str) -> list[str]:
    """S1, on the text of the command line.

    Heredoc bodies (a commit message, a file being written) are not part of it. The
    recursive delete of the root or home directory itself is left to the host's own
    dangerous-removal check: the regex that used to refuse it here fired on home
    subdirectories and on quoted text instead (measured: 9 blocks, all false). One
    spelling neither covers: a bare `$HOME` operand with no trailing slash. Left open on
    purpose: a reminder is only read after the deletion has run, and a refusal would
    fire on sandbox scripts that point HOME at a temp directory first.
    """
    text = lx.strip_heredocs(cmd)
    lowered = text.lower()
    said = []
    if _DELETES_WILDCARD_RE.search(text):
        said.append("[安全] 危险：检测到递归删除通配符命令，请确认操作目标")
    if _DESTROYS_DATABASE_RE.search(text):
        said.append("[安全] 危险：检测到数据库破坏性操作（DROP/TRUNCATE），请确认")
    if "push" in lowered and "--force" in lowered:
        said.append("[安全] 注意：检测到force push，可能覆盖远程历史")
    if "chmod 777" in text:
        said.append("[安全] 安全：过度开放的文件权限（chmod 777），建议使用更严格的权限")
    return said


def on_write(file_path: str, content: str) -> list[str]:
    """S2, on a file about to be written with `content` (the new part of it, for an edit)."""
    said = []
    if _HARDCODED_SECRET_RE.search(content):
        said.append("[安全] 安全：检测到可能的硬编码密钥，建议使用环境变量")
    if file_path.endswith(".env") or "/.env" in file_path or "\\.env" in file_path:
        said.append("[安全] 注意：.env文件不应提交到版本库，请确认.gitignore包含.env")
    if file_path.endswith(".md") and _is_report_data_file(file_path):
        said.append(
            "[OS提醒] 报告应通过 report_save 工具保存到数据库（直接写文件不会被系统追踪）。"
            "→ report_save(author=你的名字, topic=主题, content=markdown内容,"
            " report_type=research/design/analysis/meeting-minutes)"
        )
    return said


def _is_report_data_file(file_path: str) -> bool:
    """Is it under the data directory's reports/ (or projects/<id>/reports/)? Any other .md is left alone."""
    try:
        data_dir = os.path.realpath(os_data_dir()).replace("\\", "/").rstrip("/") + "/"
        target = os.path.realpath(os.path.expanduser(file_path)).replace("\\", "/")
    except (OSError, ValueError):
        return False
    if not target.startswith(data_dir):
        return False
    rest = target[len(data_dir):]
    return rest.startswith("reports/") or (rest.startswith("projects/") and "/reports/" in rest)
