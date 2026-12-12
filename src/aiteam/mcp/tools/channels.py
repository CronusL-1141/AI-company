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
    async def channel_wait(
        channel: str,
        reader: str,
        sender: str,
        since: str = "",
        project_id: str = "",
        cursor: str = "",
        timeout_seconds: float = 45,
        limit: int = 50,
        io_timeout_seconds: float = 10,
    ) -> dict[str, Any]:
        """等待指定对端的新消息：先补读，随后以 WebSocket 等待，不轮询模型。

        纯读、不自动 ACK。返回正文后，等待此工具的当前回合可继续；不能唤醒已经结束
        的 Desktop 回合。超时不自动重开等待。取消或连接故障会结束本次订阅。
        调用方应让 MCP 请求超时大于 timeout_seconds + 4 * io_timeout_seconds + 5 秒。
        客户端若提前超时，须发送 MCP cancel 或关闭连接；仅本地超时服务端无法感知。

        返回 status=messages 或 timeout，附正文列表、has_more、next_cursor 与
        delivery_source（replay=初始补读，event=WS 事件后补读，timeout_read=到期
        后的末次补读，可为空）。游标失效直接报错，不静默跳页。

        Args:
            channel: 专线频道名，如 team:aiteam-os-bridge。
            reader: 你被点名的名字：基础名、声明名或 task-<任务 id 前 8 位>（channel_who 可查）；
                共享名 leader-cc / leader-codex 只作兼容。
            sender: 对端发信用的 sender，如 codex-review；不能与 reader 相同。
            since: 首次调用的 ISO 8601 时间下界；与 cursor 至少传一个，续读使用 cursor。
            project_id: 项目 id；留空按既有 cwd 规则解析，解析不到则拒绝。
            cursor: 上次实际处理页的 next_cursor；按数据库插入序续读，不用时间戳替代。
            timeout_seconds: 等待新消息的秒数，范围 (0, 7200]，默认 45；不含连接与补读开销。
                空闲长挂前确认客户端工具超时足够（Codex 为 tool_timeout_sec）。
            limit: 最多返回的消息数，范围 1-200，默认 50。
            io_timeout_seconds: 连接、订阅确认和单次 HTTP 读取各自的秒数预算，范围 (0, 60]，默认 10。

        Returns:
            status=messages 或 timeout，正文列表、has_more 和 next_cursor。
            delivery_source 标明返回分支：replay=初始补读，event=候选 WS 事件后补读，
            timeout_read=等待到期后的末次补读（可有消息或为空）。event 不保证页内每条
            消息都收到对应推送帧；错误响应不提供交付来源。
            游标失效明确报错，不静默跳页；读取不改变旧徽章的 timestamp ACK。
        """
        from aiteam.mcp._base import _get_api_url
        from aiteam.mcp.channel_wait import wait_for_channel

        return await wait_for_channel(
            api_url=_get_api_url(), channel=channel, reader=reader, sender=sender,
            since=since, project_id=_resolve_project_id(project_id), cursor=cursor,
            timeout_seconds=timeout_seconds, limit=limit,
            io_timeout_seconds=io_timeout_seconds,
        )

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

        Returns:
            List of channel messages sorted oldest-first.
        """
        import urllib.parse

        params: dict[str, Any] = {"limit": limit}
        if since:
            params["since"] = since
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
    ) -> dict[str, Any]:
        """List the sessions of this project and their channel names, present ones first.

        Each row: base_name, declared_name, task (id, mention, title), harness, cwd
        relative to the project root, the Claude Code session name (display only),
        presence ("present", "unknown": cannot be told right now, "absent"),
        last_active_at, and is_you (Claude Code callers only). Mention any
        of a session's names, or its task's mention, to reach it.

        Args:
            project_id: Project; empty resolves from the working directory.
            limit: Rows to return, 1-200 (default 50).
        """
        import urllib.parse

        query = urllib.parse.urlencode({"project_id": _resolve_project_id(project_id), "limit": limit})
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
