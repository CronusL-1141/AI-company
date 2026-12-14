"""Channel communication MCP tools (v1.0 P1-6).

Provides cross-team channel messaging with @mention semantics.
Channel formats: "team:<name>" / "project:<id>" / "global"

未读徽章（2026-09-08）：channel_unread 查计数，channel_read_ack 推进水位。
channel_read 保持**纯读无副作用**——把水位推进塞进读取里会同时踩两个坑：只读会话
拿不到清零的办法，而它又确实在写库却不在 WRITE_TOOLS 里。
"""

from __future__ import annotations

import json
from typing import Any

from aiteam.mcp._base import _api_call, _current_cwd, _resolve_project_id
from aiteam.types import LaunchHost, LaunchWhere


def _launch_error(result: dict[str, Any]) -> dict[str, Any]:
    # A lost receipt can follow a successful window open. The generic HTTP
    # client's retry advice is unsuitable for this request.
    result.pop("_recovery", None)
    try:
        body = json.loads(result.get("detail", ""))
    except (TypeError, ValueError):
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict) and "reason" in detail and "message" in detail:
        result.update(reason=detail["reason"], error=detail["message"], detail=detail)
    else:
        result["_recovery"] = "请查看拉起记录确认窗口状态。"
    return result


def register(mcp):
    """Register channel and session launch MCP tools."""

    @mcp.tool()
    def session_launch(
        host: LaunchHost,
        prompt: str,
        cwd: str | None = None,
        where: LaunchWhere = "auto",
        account_dir: str = "",
        model: str = "",
        task_id: str = "",
    ) -> dict[str, Any]:
        """Open a new interactive session with a first message in a project directory.

        If the selected account has not trusted the directory, its host displays
        a trust prompt in the new window.

        Args:
            host: Target host, codex or claude_code.
            prompt: First message, up to 8000 characters.
            cwd: Absolute working directory in a registered project. Omit to
                use this session's directory.
            where: Window destination, auto, orca, or terminal.
            account_dir: Absolute path to the account configuration directory.
                Omit to use the destination's default.
            model: Model name or alias for the new session.
            task_id: ID of a task in the target project.
        """
        result = _api_call("POST", "/api/session-launches", {
            "host": host,
            "cwd": _current_cwd() if cwd is None else cwd,
            "prompt": prompt,
            "where": where,
            "account_dir": account_dir,
            "model": model,
            "task_id": task_id,
        }, extra_headers={"X-Aiteam-Launch-Caller": "mcp"})
        return _launch_error(result) if result.get("success") is False else result

    @mcp.tool()
    def channel_send(
        channel: str,
        message: str,
        sender: str = "agent",
        mentions: list[str] | None = None,
        project_id: str = "",
    ) -> dict[str, Any]:
        """Send a message to a channel.

        Supports cross-team broadcasting and @mention semantics.

        Channel formats:
        - "team:<name>"    — send to a specific team channel
        - "project:<id>"   — send to a project-wide channel
        - "global"         — broadcast to all teams

        收件人写法：mentions 里裸名与 "@名" 都算数，未读判定两种都认。点名一个任务写
        "task-<任务 id 或至少 8 位前缀>"，存成 "task-<前 8 位>"；本项目没有这个任务或
        前缀不唯一时拒收。回执的 unheld 列出现在没有在场会话对应的点名（消息照存）。
        wake_skipped 列出未尝试推送的点名和原因。codex_home_unknown 表示目标未上报目录，
        codex_home_invalid 表示目录不可用。wake_pending 为真时还有判定未完成。
        codex_wakes 显示当前进度。把 wake_lookup 传给 channel_who 可复查本条消息，
        合并的唤醒可用 merged_wake_lookup 查首条。turn_started 表示根会话提示钩子已确认
        匹配的唤醒，正文仍在信道，已读和模型采样须分别确认。

        Args:
            channel: Target channel (e.g. "team:backend", "project:abc123", "global").
            message: Message content.
            sender: Your name (base or declared, as channel_who shows it), so a reply can mention you;
                default "agent".
            mentions: Names to mention: a session's base or declared name, e.g. ["codex-review"], or a
                task as ["task-0897e062"] (channel_who lists them). The shared names "leader-cc" and
                "leader-codex" are kept for compatibility and reach only sessions that declared nothing.
            project_id: 归属项目；留空按当前工作目录自动归属（与 task_memo / report
                同一套模式）。归属为空的消息照发照存，但**不进任何项目的未读**——
                收件人不会被提示，只能主动读到。

        Returns:
            Created channel message info.
        """
        payload: dict[str, Any] = {
            "sender": sender,
            "content": message,
            "mentions": mentions or [],
        }
        resolved = _resolve_project_id(project_id)
        if resolved:
            payload["project_id"] = resolved
        return _api_call("POST", f"/api/channels/{channel}/messages", payload)

    @mcp.tool()
    def channel_read(
        channel: str,
        since: str | None = None,
        limit: int = 50,
        wake_id: str = "",
        wake_offset: int = 0,
    ) -> dict[str, Any]:
        """Read messages from a channel.

        Supports incremental pull via 'since' parameter to fetch only new messages.

        **纯读，不清未读**。读完要消掉徽章须显式调 channel_read_ack，并把本次实际
        读到的最后一条的 created_at 传进去。

        Args:
            channel: Target channel (e.g. "team:backend", "global").
            since: ISO 8601 timestamp — only return messages after this time.
                   Example: "2026-04-04T10:00:00". Leave empty to get all recent messages.
            limit: Maximum number of messages to return (default 50, max 200).
            wake_id: Codex 提示末尾的完整唤醒编号。仅查当前项目本次合并的各频道未读，
                channel 传提示中的起始频道。与 since 互斥。每条的 wake_reader 是本次投递实际使用的收件名。
            wake_offset: 本次唤醒跳过已取回的条数。翻完后按 channel 和 wake_reader 分别确认，
                不得跳过更早的未读消息。

        Returns:
            List of channel messages sorted oldest-first.
        """
        import urllib.parse

        params: dict[str, Any] = {"limit": limit}
        if since:
            params["since"] = since
        if wake_id or wake_offset:
            params.update(wake_id=wake_id, wake_offset=wake_offset, project_id=_resolve_project_id(""))
        query = urllib.parse.urlencode(params)
        return _api_call("GET", f"/api/channels/{channel}/messages?{query}")

    @mcp.tool()
    def channel_identity(
        name: str | None = None,
        task_id: str | None = None,
        project_id: str = "",
    ) -> dict[str, Any]:
        """Declare this session's channel name and the task it works on.

        Every session already has a base name (host, project folder and part of its
        session id, e.g. "cc-ai-team-os-3ca3"). A declared name ("pe2-review") has one
        holder in the project: while a present session holds it, or one that cannot be
        confirmed gone, the declaration does not take effect; a name whose holder is
        gone passes to you, with its read position. A task is mentioned as
        "task-<first 8 characters of its id>"; several sessions may declare one.

        This call only checks the request: "verdict" is "invalid" when it cannot take
        effect as written, "pending" otherwise. The declaration takes effect when the
        hook observes this call; your next prompt brings the outcome. It needs the OS
        hooks of your host installed and trusted. Called with no arguments, it changes
        nothing and your next prompt repeats your names.

        Args:
            name: Name to declare: letters, digits, "-" and "_", up to 64; not
                "leader-cc" / "leader-codex", not starting with "task-". Omit to keep
                the current one, "" to clear it.
            task_id: Task of this project's task wall (full id or 8+ character
                prefix). Omit to keep the current one, "" to clear it.
            project_id: Project; empty means this session's own.

        Returns:
            {"verdict", "effect", "name": {valid, action, holder|problem}, "task":
            {valid, action, mention, title|problem}, "project", "you"}.
        """
        import urllib.parse

        params: dict[str, Any] = {"project_id": _resolve_project_id(project_id),
                                  "explicit_project": "true" if project_id else "false"}
        if name is not None:
            params["name"] = name
        if task_id is not None:
            params["task_id"] = task_id
        return _api_call("GET", f"/api/channels/identity/check?{urllib.parse.urlencode(params)}")

    @mcp.tool()
    def channel_who(
        project_id: str = "",
        limit: int = 50,
        message_id: str = "",
        session_id: str = "",
        wake_offset: int = 0,
        include_history: bool = False,
        include_unknown_windows: bool = False,
        include_wakes: bool = False,
    ) -> dict[str, Any]:
        """Find present sessions to mention. Each identity has names, task, harness,
        presence, and is_you (when the caller's CC session is known). A confirmed
        Codex window appears in that identity's codex_window. Use a session or task
        name for mentions. A window_id or tab_thread_id is a display handle.

        history_count counts identities not shown by default. codex_windows counts
        visible interfaces, including unknown_threads that cannot be mentioned.
        An incomplete native scan may undercount windows. my_pending_wakes, when
        available, gives the caller's own pending count and oldest age in seconds.

        Window reasons: thread_unknown and current-thread-unverified mean the
        current thread could not be read. current-thread-and-workspace-unverified
        also lacks a workspace. codex_window_unknown means the thread lacks a
        confirmed, addressable window. thread-cwd-unverified means the directory
        is not verified for the thread. vscode_thread_uri is an editor binding
        that can outlive a thread switch. vscode_unbound_editor lacks a binding.
        project_mismatch means the known thread belongs to another project.

        每行的 pending_wakes 是收件会话待确认的 Codex 唤醒组数，oldest_pending_seconds 是最久等待秒数。
        按单条消息查询时，target_turn 可显示目标回合状态和时长，与本条等待秒数 age_seconds 分开。
        sleep_requested_ms 仅表示请求时长，不代表剩余时间。
        Codex 唤醒的 codex_route 中，pending 等待传输确认，queue_only 只确认排队。
        独立 Orca 窗口还能在工具完成时收到未读指引。指引不确认排队输入进入回合，也不清未读。
        queue 是 OS 共享窗口空闲时入队，resume 从最早的队首恢复，steer 是向当前回合追加。
        queued 表示已入队，accepted 表示追加已受理，overdue 表示超时未获提示钩子确认。
        turn_started 表示根会话提示钩子已确认匹配的唤醒。channel_acknowledged 表示信道已读，
        window_closed 表示确认送达前窗口已关。合并项用 merged_wake_lookup 复查首条。

        codex_protocol_unsupported 表示协议不受支持，codex_target_unavailable 表示目标不可用，
        codex_write_rejected 表示提交遭拒，codex_write_uncertain 表示提交结果待核实，
        codex_queue_start_uncertain 表示已入队但恢复结果待核实。transport_pending 等待提交结果，
        transport_unconfirmed 表示提交结果未返回，no_correlated_receipt 表示旧记录缺少逐条回执。

        Args:
            project_id: Project; empty resolves from the working directory.
            limit: Rows per list, 1-200 (default 50). Counts precede the limit.
            message_id: Look up this message's Codex receipts, including closed outcomes.
            session_id: Limit Codex receipts to one thread and include receipt details.
            wake_offset: Skip this many receipts when requesting receipt details.
            include_history: Include unknown and absent identities and extended identity fields.
            include_unknown_windows: List windows without a confirmed current thread.
            include_wakes: Include the project's pending Codex receipts, oldest first.
        """
        import urllib.parse

        params: dict[str, Any] = {"project_id": _resolve_project_id(project_id), "limit": limit}
        if message_id:
            params["message_id"] = message_id
        if session_id:
            params["session_id"] = session_id
        if wake_offset:
            params["wake_offset"] = wake_offset
        for flag, enabled in {
            "include_history": include_history,
            "include_unknown_windows": include_unknown_windows,
            "include_wakes": include_wakes,
        }.items():
            if enabled:
                params[flag] = "true"
        query = urllib.parse.urlencode(params)
        return _api_call("GET", f"/api/channels/identities?{query}")

    @mcp.tool()
    def channel_unread(
        reader: str,
        project_id: str = "",
    ) -> dict[str, Any]:
        """一个名字在某项目下的逐频道未读计数（谁在叫你、有几条、最新一条讲什么）。

        纯读：查询不会清掉未读，也不会在库里留下水位行。要清零调 channel_read_ack。

        未读 = mentions 整值命中 reader，且消息归属该项目，且晚于该频道的已读水位。
        没有水位时按"全部未读"算。

        返回 total 与逐频道的 count / latest_sender / latest_excerpt / latest_at。
        truncated=true 表示命中扫描上限、计数偏少，不是"就这么多"。

        Args:
            reader: 你的一个名字：基础名、声明名或 task-<任务 id 前 8 位>（channel_who 可查），
                每个名字查一次。共享名 leader-cc / leader-codex 只作兼容，属于同宿主没声明过的会话。
            project_id: 归属项目；留空按当前工作目录自动归属。

        Returns:
            {"reader", "project_id", "total", "channels": [{channel, count,
            latest_sender, latest_excerpt, latest_at}], "truncated"}。
            truncated=true 表示命中扫描上限、计数偏少，不是"就这么多"。
        """
        import urllib.parse

        query = urllib.parse.urlencode(
            {"reader": reader, "project_id": _resolve_project_id(project_id)}
        )
        return _api_call("GET", f"/api/channels/unread?{query}")

    @mcp.tool()
    def channel_read_ack(
        channel: str,
        reader: str,
        last_read_at: str,
        project_id: str = "",
    ) -> dict[str, Any]:
        """把某频道的已读水位推进到你**实际读到**的那一条，清掉对应未读。

        幂等且单调：传入时间早于或等于现有水位时不动，返回 advanced=false。水位按名字记：
        持有这个名字的会话一起看不到这些消息了，所以只清归你处理的点名；共享名与几个会话
        一起声明的任务是共用的水位。

        Args:
            channel: 频道名，与你刚才 channel_read 用的那个一致。
            reader: 被点名的那个名字，照抄未读提示里拼好的 reader（基础名、声明名、task-<前 8 位>
                或共享名）。
            last_read_at: ISO 8601 时间戳，取**本次实际读到的最后一条消息的 created_at**。
                别传当前时间：分页只拿了前 N 条时按 now 推进会把没读到的那些一起标成
                已读，之后再也不会提示，且没有任何机检抓得到。
            project_id: 归属项目；留空按当前工作目录自动归属。

        Returns:
            {"reader", "channel", "project_id", "last_read_at", "advanced"}。
        """
        return _api_call(
            "POST",
            f"/api/channels/{channel}/read-cursor",
            {
                "reader": reader,
                "project_id": _resolve_project_id(project_id),
                "last_read_at": last_read_at,
            },
        )

    @mcp.tool()
    def channel_mentions(
        agent_name: str,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Get channel messages that mention a specific agent.

        裸名与 "@名" 两种书写都能查到。

        Args:
            agent_name: 要查的名字：基础名、声明名、task-<前 8 位> 或共享名。带不带 "@" 前缀都可以。
            limit: Maximum number of messages to return (default 50).

        Returns:
            List of channel messages that mention the agent, newest-first.
        """
        import urllib.parse

        params = urllib.parse.urlencode({"limit": limit})
        return _api_call("GET", f"/api/channels/mentions/{agent_name}?{params}")
