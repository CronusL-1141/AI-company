"""Show a recorded launch without inferring that an opened window has checked in."""

from __future__ import annotations

from aiteam.clock import utc_now
from aiteam.types import SessionLaunch

from .requests import SessionLaunchView

_FAILURES = {
    "host_cli_missing": ("未找到宿主命令行程序。", "The host CLI was not found."),
    "orca_missing": ("未安装 Orca。", "Orca was not found."),
    "orca_not_running": ("Orca 未运行。", "Orca is not running."),
    "orca_probe_timeout": (
        "检查 Orca 超时。尚未开窗，请稍后重试或选择终端。",
        "The Orca check timed out. No window was opened. Try again or choose Terminal.",
    ),
    "orca_repo_unavailable": ("无法读取 Orca 的项目列表。", "The Orca project list is unavailable."),
    "shell_unsupported": ("Orca 开窗需要 zsh 或 bash。", "Orca requires zsh or bash."),
    "path_unquotable": ("Orca 无法在这个路径开窗。", "Orca cannot open a window at this path."),
    "terminal_unavailable": ("终端不可用。", "Terminal is unavailable."),
    "platform_unsupported": ("本平台不支持这种开窗方式。", "This method is unavailable on this platform."),
    "open_failed": ("开窗命令失败。", "The window command failed."),
    "files_unavailable": ("无法写入启动文件。", "Could not write the launch files."),
}


def _notice(row: SessionLaunch, zh: bool) -> str:
    if row.status == "unknown":
        return ("开窗结果未知。请先查看窗口和拉起记录，以免重复开窗。" if zh else
                "The result is unknown. Check the windows and launch history before trying again.")
    if row.status == "failed":
        if row.reason == "orca_dir_unregistered":
            return (f"目录 {row.cwd} 不在 Orca 的项目里。先在 Orca 里添加它，或改用终端。" if zh else
                    f"{row.cwd} is outside Orca projects. Add it in Orca or choose Terminal.")
        return _FAILURES.get(row.reason, (row.reason, row.reason))[0 if zh else 1]
    if row.status == "manual":
        return ("请在自己的终端执行下方命令。启动文件保留 24 小时。" if zh else
                "Run the command in your terminal. The launch files are kept for 24 hours.")
    lines = []
    if row.actual_where == "terminal" and row.detail.get("fallback_reason") == "orca_dir_unregistered":
        lines.append(f"Orca 在运行，但目录 {row.cwd} 不在 Orca 的项目里，已改在终端打开。" if zh else
                     f"Orca is running, but {row.cwd} is outside its projects. Opened in Terminal.")
    if row.status == "opened" and row.opened_at:
        minutes = max(0, int((utc_now() - row.opened_at).total_seconds() / 60))
        if minutes:
            lines.append(f"已开窗 {minutes} 分钟，会话还没报到。" if zh else
                         f"The window opened {minutes} min ago. The session has not checked in yet.")
        lines.append("如果窗口停在宿主的信任确认，请在窗口里确认。" if zh else
                     "If the host asks you to trust the folder, confirm in the window.")
    return " ".join(lines)


def view(row: SessionLaunch, language: str) -> SessionLaunchView:
    command = row.detail.get("command", "") if row.status == "manual" else ""
    return SessionLaunchView(**row.model_dump(), manual_command=command, notice=_notice(row, language == "zh"))
