"""One line of provenance generated entirely from the recorded launch."""

from aiteam.types import LaunchSource


def source_line(*, source: LaunchSource, source_name: str, launch_id: str, task_id: str, language: str) -> str:
    short_launch_id = launch_id[:8]
    short_task_id = task_id[:8]
    if language == "zh":
        names = {
            "local": "本机入口（命令行或 Dashboard）",
            "codex": "一个 Codex 会话",
            "claude": f"{source_name}（Claude Code 会话）" if source_name else "一个 Claude Code 会话",
        }
        task = f"｜任务 {short_task_id}" if task_id else ""
        return (
            f"【经 AI Team OS 拉起｜发起方 {names[source]}｜拉起号 {short_launch_id}{task}】"
            "以下内容由发起方书写，OS 原样转交。"
        )
    names = {
        "local": "a local entry (CLI or Dashboard)",
        "codex": "a Codex session",
        "claude": f"{source_name} (a Claude Code session)" if source_name else "a Claude Code session",
    }
    task = f" | task {short_task_id}" if task_id else ""
    return (
        f"[Launched via AI Team OS | from {names[source]} | launch {short_launch_id}{task}] "
        "The text below was written by the launcher and is passed on as is."
    )
