#!/usr/bin/env python3
"""AI Team OS — Session startup bootstrap script.

Executed when SessionStart hook fires:
1. Without a data directory, during a data directory migration, or with a removed
   or disabled plugin that left its global hook chain: one notice (E25, E29, E06) and stop
2. Put the start on the session record (user_notice.begin_start) before any
   request, so a start the host kills is still owed
3. Detect if OS API is reachable. If reachable, output the session brief (two
   protocol lines, the task-wall counts, the direction memories), plus the user
   notices the ledger picks for this start. A resume whose context already holds
   the brief gets only the memory section if it changed, often nothing; what went
   out goes on the record once written (docs/session-brief-slim-design.md §10.3)
4. If not reachable, show one local notice: install in progress, "service
   starting" or "service not running"; the start stays owed and the next prompt
   that reaches the API delivers it (channel_unread uses this module's brief helpers)

All stdout goes through user_notice.emit (one JSON document).
Usage: python -m aiteam.hooks.session_bootstrap [resume-tick]
Runs standalone with the standard library. A desktop launcher can also supply
the installed CLI location for the briefing.

``resume-tick`` is a second SessionStart registration, for resume and fork
only. On those starts Claude Code compares the new SessionStart output with the
copies already in the transcript and, when nothing in the batch is new, drops
the whole batch, the notice line included (CC 2.1.281). A resume often adds
nothing new, so the tick adds one short model note that differs on every start:
the batch is always new and the line survives. It must stay cheap, so it runs
before the heavy imports below.
"""

import importlib.util
import json
import os
import sys
import time


def _user_notice():
    """Load the shared notice module next to this file; None if it cannot load."""
    module = sys.modules.get("user_notice")
    if module is not None:
        return module
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user_notice.py")
        spec = importlib.util.spec_from_file_location("user_notice", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["user_notice"] = module
        spec.loader.exec_module(module)
        return module
    except Exception:
        sys.modules.pop("user_notice", None)
        return None


_RESUME_TICK = {
    ("zh", "resume"): "[AI Team OS] 会话于 {at} 恢复（UTC）",
    ("zh", "fork"): "[AI Team OS] 会话于 {at} 从原会话分叉（UTC）",
    ("en", "resume"): "[AI Team OS] Session resumed at {at} UTC",
    ("en", "fork"): "[AI Team OS] Session forked at {at} UTC",
}


def _stamp() -> str:
    """A millisecond UTC time: two notes stamped with it are never the same text."""
    now = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03d}Z"


def resume_tick(payload: dict) -> str:
    """The one-line model note for a resume or fork start ("" for any other start).

    Millisecond UTC time, so no two starts ever produce the same text. No API
    call: the note only has to be new, not informative.
    """
    source = str(payload.get("source") or "")
    if source not in ("resume", "fork"):
        return ""
    notice = _user_notice()
    language = "en"
    if notice is not None:
        try:
            language = notice.resolve_language_local("cc", str(payload.get("cwd") or os.getcwd()))
        except Exception:
            pass
    return _RESUME_TICK[(language if language in ("zh", "en") else "en", source)].format(at=_stamp())


def _resume_tick_main() -> None:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
    except Exception:
        payload = {}
    tick = resume_tick(payload if isinstance(payload, dict) else {})
    notice = _user_notice()
    if tick and notice is not None:
        notice.emit("cc", "SessionStart", model_text=tick)


def _main_chain_commands() -> list[str]:
    """The commands this session's main chain runs this script with, when this is the plugin's copy.

    With AI Team OS both a marketplace plugin and a source install, CC fires two
    byte-identical copies of every hook; only the plugin copy defers (CLAUDE_PLUGIN_ROOT
    is set for plugin hooks only, and __file__ lives under it). The main chain is what
    the settings.json of this session's config folder registers under hooks/ai-team-os/;
    the folder comes from hook_core's cc_config_dir, the only name taken from it. Any
    error means no commands, so the hook runs (fail-safe).
    """
    import importlib.util
    import json
    import os
    import sys
    from pathlib import Path
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if not plugin_root:
        return []
    try:
        if Path(plugin_root).resolve() not in Path(__file__).resolve().parents:
            return []
        _core = sys.modules.get("hook_core")
        if _core is None:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_core.py")
            spec = importlib.util.spec_from_file_location("hook_core", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _core = sys.modules["hook_core"] = module
        settings = _core.cc_config_dir() / "settings.json"
        registered = json.loads(settings.read_text(encoding="utf-8")).get("hooks", {})
        commands = [str(hook.get("command", "")) for groups in registered.values() for group in groups
                    for hook in group.get("hooks", [])]
    except Exception:
        return []
    name = os.path.basename(__file__)
    return [command for command in commands if "ai-team-os" in command and name in command]


def _yield_if_superseded() -> None:
    """Exit 0 when the main chain covers this hook; a hook it does not register keeps running here."""
    if _main_chain_commands():
        raise SystemExit(0)


def _tick_superseded() -> bool:
    """The plugin copy's tick stands down only for a main chain that ticks itself.

    The shared sentinel (_yield_if_superseded) yields by script name, and a main chain has run
    session_bootstrap.py since before the tick existed: until that chain is
    rebuilt with the tick (the plugin self-heal, or install.py --update for a
    source install), yielding by name would drop the tick. Two ticks, when both
    chains carry it, are harmless: each one is new.
    """
    return any("resume-tick" in command for command in _main_chain_commands())


if __name__ == "__main__" and sys.argv[1:2] == ["resume-tick"]:
    if not _tick_superseded():
        _resume_tick_main()
    raise SystemExit(0)

# The imports the briefing needs; the resume tick above exits before paying for them.
import re  # noqa: E402
import shlex  # noqa: E402
import shutil  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import NamedTuple  # noqa: E402


def _hook_core():
    """Load the shared hook core next to this file; None if it cannot load."""
    module = sys.modules.get("hook_core")
    if module is not None:
        return module
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_core.py")
        spec = importlib.util.spec_from_file_location("hook_core", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:
        return None
    return sys.modules.setdefault("hook_core", module)


def _get_api_url() -> str:
    """Return current API URL: AITEAM_API_URL, then the port file in the data directory, then 8000."""
    core = _hook_core()
    if core is not None:
        return core._get_api_url()
    # Without hook_core nothing can be located, the API included: only an explicit
    # AITEAM_API_URL is used, and "" makes every call fail like an unreachable API.
    return os.environ.get("AITEAM_API_URL", "")


def _open_api(request, timeout: float):
    """Open a request to the API through hook_core; without the core, plain urlopen (AITEAM_API_URL only)."""
    core = _hook_core()
    return urllib.request.urlopen(request, timeout=timeout) if core is None else core.open_api(request, timeout)


API_URL = _get_api_url()


def _local_api_listening() -> bool:
    """Confirm the target has a live API listener, without relying on its HTTP loop.

    Only literal loopback targets count. The listener PID, owner and exact API
    entry point must agree; a live stale PID or another service on this port
    is insufficient. Unsupported platforms/tools and inspection failures are
    unknown, never evidence of a live API. Each subprocess has a small timeout.
    """
    import subprocess
    import urllib.parse

    try:
        target = urllib.parse.urlsplit(API_URL)
        if target.scheme not in ("http", "https") or target.hostname not in (
            "localhost", "127.0.0.1", "::1",
        ) or os.name != "posix":
            return False
        port = target.port or (443 if target.scheme == "https" else 80)
        addresses = {f"127.0.0.1:{port}", f"[::1]:{port}", f"*:{port}"}
        if target.hostname == "127.0.0.1":
            addresses.discard(f"[::1]:{port}")
        elif target.hostname == "::1":
            addresses.discard(f"127.0.0.1:{port}")
        lsof = "/usr/sbin/lsof" if sys.platform == "darwin" else "lsof"

        def listeners() -> set[int]:
            result = subprocess.run(
                [lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpn"],
                capture_output=True, text=True, timeout=0.5, check=False,
            )
            if result.returncode:
                return set()
            found, pid = set(), None
            for line in result.stdout.splitlines():
                if line.startswith("p"):
                    pid = int(line[1:])
                elif line.startswith("n") and pid and line[1:] in addresses:
                    found.add(pid)
            return found

        def identity(pid: int) -> str:
            result = subprocess.run(
                ["/bin/ps", "-ww", "-p", str(pid), "-o", "uid=,stat=,lstart=,command="],
                capture_output=True, text=True, timeout=0.5, check=False,
                env={**os.environ, "LC_ALL": "C"},
            )
            fields = result.stdout.strip().split(None, 7)
            if result.returncode or len(fields) != 8 or int(fields[0]) != os.getuid():
                return ""
            if fields[1].startswith(("Z", "X")):
                return ""
            args = shlex.split(fields[7])
            app = "aiteam.api.app:create_app"
            matched = (
                args[1:3] == ["-m", "aiteam.runtime.serve"]
                or (args[1:3] == ["-m", "uvicorn"] and app in args[3:])
                or args[1:4] in (["-m", "aiteam", "up"], ["-m", "aiteam.cli.app", "up"])
            )
            for index in (0, 1):
                if index < len(args):
                    program = os.path.basename(args[index])
                    matched |= (program == "uvicorn" and app in args[index + 1:]) or (
                        program == "aiteam" and args[index + 1:index + 2] == ["up"]
                    )
            # Keep birth time and command for a second read, excluding the
            # mutable process state (R/S). Never accept a reused listener PID.
            return " ".join(fields[:1] + fields[2:]) if matched else ""

        pids = listeners()
        if len(pids) != 1:
            return False
        pid = next(iter(pids))
        stamp = identity(pid)
        return bool(stamp and listeners() == pids and identity(pid) == stamp)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _api_get(url: str, timeout: float = 2.0):
    """GET ``url``; the JSON answer, or None on any failure."""
    try:
        req = urllib.request.Request(url, method="GET")
        with _open_api(req, timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


# Upper bound for one quoted field (a name, a title, a label) after cleaning, so
# one oversized row cannot flood every injection it appears in.
_QUOTE_CHARS = 200

# The task-wall counts are rendered by the API (three lines, every field cleaned
# there); the hook cleans each line again and stops at this fuse, so a wrong or
# hostile server cannot flood the brief either.
_DIGEST_FUSE = 1600
_DIGEST_UNAVAILABLE = "任务墙摘要取不到，用 task_list_project 查看"


def _drop_quoted(text: str) -> str:
    """Stand-in when the core cannot load: quoted text is left out, never injected raw."""
    return ""


def _load_sanitizer():
    """The shared cleaner; the stand-in plus one stderr line when the core is missing."""
    cleaner = getattr(_hook_core(), "_sanitize_inline", None)
    if cleaner is None:
        sys.stderr.write("[aiteam-hook] hook_core.py unavailable: quoted text omitted\n")
        return _drop_quoted
    return cleaner


# Quoted text goes through the one shared cleaner in hook_core (I24).
_sanitize_inline = _load_sanitizer()

# The brief's direction-memory section; hook_core fetches and renders it for every injection.
MEMORY_HEADER = "=== 方向记忆（团队共享·所有派出 agent 继承） ==="


def _render_task_wall_digest(text) -> list:
    """The digest block, line by line: each line cleaned, its indent kept, the total fused.

    Server lines use single spaces and a two-space indent, so a clean line comes
    out byte for byte. Nothing usable (unreachable, timeout, an API without the
    endpoint, a body without text) becomes the one fallback line.
    """
    lines = []
    used = 0
    for raw in (text if isinstance(text, str) else "").split("\n"):
        body = _sanitize_inline(raw)[:_QUOTE_CHARS]
        if not body:
            continue
        line = " " * min(len(raw) - len(raw.lstrip(" ")), 4) + body
        if used + len(line) > _DIGEST_FUSE:
            break
        lines.append(line)
        used += len(line) + 1
    return lines or [_DIGEST_UNAVAILABLE]


def _dismissed_projects_file() -> Path:
    """dismissed_projects.json in the data directory (FileNotFoundError when there is none)."""
    core = _hook_core()
    if core is None:
        raise FileNotFoundError("hook_core.py could not be loaded")
    return core.os_data_dir() / "dismissed_projects.json"


def _normalize_cwd(cwd: str) -> str:
    """Normalize a path for comparison: resolve, lowercase, forward slashes."""
    return str(Path(cwd).resolve()).replace("\\", "/").lower()


def _load_dismissed_projects() -> list[str]:
    """Load the list of dismissed cwd paths from the dismissed_projects.json file."""
    try:
        path = _dismissed_projects_file()
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data.get("dismissed", [])
    except Exception:
        pass
    return []


class _Place(NamedTuple):
    """Where a start runs: its project ("" for a directory that is not one) and the registration prompt state."""

    cwd: str
    project_id: str
    project_name: str
    dismissed: bool


def _post_json(url: str, body: dict, timeout: float = 2.0) -> tuple[object, BaseException | None]:
    """POST ``body`` to ``url``: (document, None), or (None, the exception) on any failure."""
    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with _open_api(req, timeout) as resp:
            return json.loads(resp.read().decode("utf-8")), None
    except Exception as exc:
        return None, exc


def locate(notice, cwd: str) -> tuple[_Place | None, str]:
    """Locate the project for a prompt's parallel brief fetch."""
    place, outcome = _locate(notice, cwd)
    return place, notice.NOT_TRIED if isinstance(outcome, notice.ContractRefusal) else outcome


def _locate(notice, cwd: str):
    """Where this session runs, as the API answers it (None when it could not say), and R's result.

    This is also the start's reachability probe: /api/context/resolve takes the
    same database lane as the brief's other requests, so an API whose lane is
    full counts as not ready (its /api/health is exempt and would answer). An
    unanswered resolve is never "not registered". One retry after a refusal, as
    a restarting API refuses for a moment. The brief's requests go where the
    ledger's go (notice.api_url): one service answers for the whole record.
    """
    url = f"{notice.api_url()}/api/context/resolve"
    answer, error = _post_json(url, {"cwd": cwd, "auto_create": False})
    if error is not None and notice.failure_reason(error) == "unreachable":
        time.sleep(0.3)
        answer, error = _post_json(url, {"cwd": cwd, "auto_create": False})
    refused = notice.read_contract_refusal(error)
    if refused is not None:
        return None, refused
    project_id = answer.get("project_id") if isinstance(answer, dict) else None
    if not isinstance(project_id, str):
        return None, notice.outcome(notice.failure_reason(error) if error is not None else "error")
    dismissed = _normalize_cwd(cwd) in _load_dismissed_projects()
    return _Place(cwd, project_id, str(answer.get("project_name") or ""), dismissed), notice.FETCHED


def fetch_memories(notice, place: _Place, *, timeout: float = 2.0) -> tuple[list | None, str]:
    """The direction-memory section as it renders now (None: not fetched) and M's result.

    A registered project reads its own bucket; a directory that is not one reads
    the global and user buckets plus its own, never another project's. Asked once
    the API placed this session, a 404 is an API without memories: an empty section.
    """
    core = _hook_core()
    if core is None:
        return None, notice.ERROR
    items, error = core.fetch_direction_memories(
        notice.api_url(), project_id=place.project_id, project_dir="" if place.project_id else place.cwd,
        timeout=timeout,
    )
    if error is not None:
        result = notice.outcome(notice.failure_reason(error), not_found_ok=True)
        if result != notice.FETCHED:
            return None, result
    return core.render_direction_memories(items or [], header=MEMORY_HEADER), notice.FETCHED


def fetch_counts(notice, place: _Place):
    """The task-wall counts of a registered project (T); None for a directory that is not one, or on failure."""
    if not place.project_id:
        return None
    return _api_get(f"{notice.api_url()}/api/projects/{place.project_id}/task-wall/digest")


def _build_unregistered_briefing(cwd: str, is_dismissed: bool, memory_lines: list) -> str:
    """未注册目录的极简简报（2026-07-21 串线事故根治）。

    只输出：① 身份说明 + 注册/忽略引导 + 必要的桌面命令路径；② 合法全局纪律（global/user 桶）+ 本目录
    指纹临时桶记忆（``memory_lines``，API 按 X-Project-Dir 推导，绝不含其他项目的
    project 记忆）。**刻意不输出** 协议与任务墙：那些是注册项目工作台内容，对无关
    目录是噪音（事故实录：未注册目录的会话被灌入其他项目的框架文字）。"""
    lines = []
    lines.append("[AI Team OS] 当前目录未注册为 OS 项目 — 极简简报")
    lines.append("")
    if not is_dismissed:
        dir_name = Path(cwd).name or cwd
        lines.append("⚠️ 当前目录未注册到 AI Team OS 项目系统：")
        lines.append(f"   {cwd}")
        lines.append("")
        lines.append("注册后可用任务墙/会议/报告/Dashboard 与项目隔离；不注册则本会话")
        lines.append("仅继承全局纪律 + 本目录的临时记忆，不参与任何团队工作台。")
        lines.append("")
        lines.append(f"→ 用户说\"注册\"/\"是\"/\"好\" → 执行: project_create(name='{dir_name}', root_path='{cwd}')")
        lines.append("→ 用户说\"不用\"/\"不注册\"/\"不要\" → 执行: dismiss_project_registration(cwd='" + cwd + "')")
        lines.append("")
    if hint := _desktop_cli_hint():
        lines.extend([hint, ""])
    lines.extend(memory_lines)
    return "\n".join(lines)


# The brief's first two lines: what every session does with OS, whatever its role
# (the Leader rules that hold for any session; the ones about dispatching come
# with the first dispatch, workflow_reminder.py).
_PROTOCOL = (
    "协议：有可交接进展用 task_memo_add 回写任务；研究、设计、分析产出用 report_save 留存；"
    "同一方法失败 3 次换思路或上报；战术自己定，项目方向与重大架构请示用户。"
)
_ON_DEMAND = "任务墙与团队按需查：task_list_project（开头是全墙摘要）、/os-status；工具面见 /os-help。"
# An API from before counts_text sends the whole digest; its first three lines are
# the counts, under a header that announces rows the brief does not carry.
_OPEN_TOTAL_RE = re.compile(r"未关 (\d+) 条")


def _desktop_cli_hint() -> str:
    """Point this desktop session to its fixed CLI when the host cannot find it on PATH."""
    if not os.environ.get("AITEAM_DESKTOP_ROOT") or shutil.which("aiteam"):
        return ""
    try:
        from aiteam.desktop import layout

        version = layout.running_version()
        if version is None:
            return ""
        launcher = layout.executable(version.parents[1], "aiteam")
        # Git Bash accepts a drive-qualified path with forward slashes.
        path = launcher.as_posix()
        if path.isprintable() and launcher.is_file() and os.access(launcher, os.X_OK):
            return f"命令里的 `aiteam` 在本机是 {shlex.quote(path)}"
    except (ImportError, OSError, ValueError, RuntimeError):
        pass  # A missing or stale desktop installation cannot supply a usable command.
    return ""


def _protocol_lines(project_name: str) -> list[str]:
    name = _sanitize_inline(project_name)[:_QUOTE_CHARS]
    first = f"[AI Team OS] 项目「{name}」。{_PROTOCOL}" if name else f"[AI Team OS] {_PROTOCOL}"
    lines = [first, _ON_DEMAND]
    if hint := _desktop_cli_hint():
        lines.append(hint)
    return [*lines, ""]


def _counts_header(open_total: str) -> str:
    """The counts block header (aiteam.loop.task_wall_engine.render_digest_counts says the same)."""
    return f"=== 任务墙：未关 {open_total} 条（明细、最近动静与最优先 5 条用 task_list_project） ==="


def _task_wall_lines(digest) -> list:
    """The task-wall counts the API rendered (``counts_text``), cleaned line by line, then a blank line.

    An API from before the counts sends only the whole digest: its two count
    lines, under the counts header.
    """
    text = digest.get("counts_text") if isinstance(digest, dict) else None
    if not isinstance(text, str) and isinstance(digest, dict) and isinstance(digest.get("text"), str):
        head, *rest = digest["text"].split("\n")
        found = _OPEN_TOTAL_RE.search(head)
        text = "\n".join([_counts_header(found.group(1)) if found else head, *rest[:2]])
    return _render_task_wall_digest(text) + [""]


def _whole_brief(place: _Place, memory_lines: list, digest) -> str:
    """The brief of a context that holds none of it yet: the same for every session of a project."""
    if not place.project_id:
        return _build_unregistered_briefing(place.cwd, place.dismissed, memory_lines)
    return "\n".join(_protocol_lines(place.project_name) + _task_wall_lines(digest) + memory_lines)


def brief_text(notice, place: _Place | None, send: str, memory_lines: list | None, digest, *,
               source: str = "") -> str:
    """The text of what ``decide`` sends of the brief ("" for nothing).

    The whole brief (head and memories), or the memory section alone
    (hook_core.render_memory_resend). A whole brief on resume and fork carries the
    time: the host compares those starts with the transcript's copies.
    """
    if place is None or not send:
        return ""
    if send == notice.WHOLE:
        text = _whole_brief(place, memory_lines or [], digest)
        return text + f"\n（本份生成于 {_stamp()}）" if source in ("resume", "fork") else text
    return "\n".join(_hook_core().render_memory_resend(memory_lines, header=MEMORY_HEADER,
                                                       changed=send == notice.CHANGED))


def with_notices(context: str, pending) -> tuple:
    """An output (user lines, model context, delivery ids): the ledger notices' notes follow the context.

    The ledger decides which user lines show; its model notes ride along so the
    model knows what the user saw.
    """
    if pending is None:
        return "", context, None
    context = "\n".join(part for part in (context, pending.model_text) if part)
    return pending.user_text, context, pending.delivery_ids


# Every OS-owned global hook lives under this runtime directory, whether the
# command spells it as an absolute path or as ${CLAUDE_CONFIG_DIR:-...}/hooks/ai-team-os/.
_MAIN_CHAIN_MARKER = "hooks/ai-team-os/"


def _settings(config: Path) -> dict:
    """A config folder's settings.json as an object; {} when missing or unreadable."""
    core = _hook_core()
    return (core._json_object(config / "settings.json") if core is not None else None) or {}


def _main_chain_registered(settings: dict) -> bool:
    """Does this config folder's settings.json register the OS main chain?"""
    hooks = settings.get("hooks")
    return isinstance(hooks, dict) and any(
        _MAIN_CHAIN_MARKER in str(hook.get("command", "")).replace("\\", "/")
        for groups in hooks.values() if isinstance(groups, list)
        for group in groups if isinstance(group, dict)
        for hook in group.get("hooks", []) if isinstance(hook, dict)
    )


def _orphan_main_chain(notice) -> bool:
    """The plugin installed this config folder's hook chain, and the plugin is now removed or disabled.

    Only an owner record saying "plugin" counts as evidence: a source owner is
    never an orphan, and no record is unknown, not "plugin" (a source install
    whose data directory had moved away was reported as orphaned, task
    b7d973fd). With no data directory there is nothing to judge;
    data_dir_missing speaks instead (docs/config-dir-compat-design.md §4.3).
    Standard library and file reads only, independent of API reachability.
    """
    try:
        cc_dir = notice.cc_config_dir()
        data_dir = notice.os_data_dir()
    except OSError:
        return False  # no data directory (data_dir_missing speaks), or no hook_core to find it
    if not _main_chain_registered(_settings(cc_dir)):
        return False
    # The owner record, or for a chain installed before records existed the older
    # machine-wide rule (hook_core.main_chain_owner).
    core = _hook_core()
    if core.main_chain_owner(data_dir).get("installed_by") != "plugin":
        return False
    # The chain has an owner while any one ai-team-os@* plugin is installed and not
    # disabled (hook_core.enabled_plugin_installs).
    return not core.enabled_plugin_installs(cc_dir)


def _data_dir_resolution(notice):
    """hook_core's view of the data directory; None under the test seam or without hook_core."""
    core = _hook_core()
    if core is None or getattr(notice, "STATE_DIR_OVERRIDE", ""):
        return None
    try:
        return core.resolve_data_dir()
    except Exception:
        return None


def _data_dir_missing_notice(notice, resolution, session_info: dict, source: str) -> tuple | None:
    """data_dir_missing when this config folder runs the OS chain but no data directory exists.

    It replaces every other line of the start: without the data directory the
    service cannot start and nothing else can be right. Nothing is created and
    nothing is recorded (there is nowhere to record it), so it shows on every start.
    """
    if resolution is None or resolution.mode != "missing":
        return None
    if not _main_chain_registered(_settings(_hook_core().cc_config_dir())):
        return None
    found = next((c for c in resolution.evidence if c.state == "database"), None)
    params = {"target": str(resolution.path),
              "found": os.path.join(found.path, "aiteam.db") if found else ""}
    got = notice.claim_local(
        "data_dir_missing", params, host="cc", session_id=str(session_info.get("session_id") or ""),
        cwd=str(session_info.get("cwd") or os.getcwd()), event=f"SessionStart:{source}",
        key="data_dir_missing", variant="found" if found else "", reliable=source == "startup",
    )
    return got or ("", "")


def _data_dir_migrating_notice(notice, session_info: dict, source: str) -> tuple | None:
    """data_dir_migrating: a migration holds the data directory, so this start makes no API call.

    The service is stopped on purpose meanwhile; the start's first write leaves it
    owed (without taking ``busy``), so the first prompt after the migration brings
    the briefing (docs/config-dir-compat-design.md §4.1 gate 2).
    """
    core = _hook_core()
    lock = core.migration_lock() if core is not None else None
    if lock is None:
        return None
    session_id = str(session_info.get("session_id") or "")
    notice.begin_start("cc", session_id, source, take_busy=False)
    got = notice.claim_local(
        "data_dir_migrating", core.migration_notice_params(lock), host="cc", session_id=session_id,
        cwd=str(session_info.get("cwd") or os.getcwd()), event=f"SessionStart:{source}",
        key="data_dir_migrating", reliable=source == "startup",
    )
    return got or ("", "")


def _describe(candidate) -> str:
    """One database for a notice: path, size, modification time and user_version."""
    at = time.strftime("%Y-%m-%d %H:%M", time.localtime(candidate.db_mtime or 0))
    return (f"{os.path.join(candidate.path, 'aiteam.db')}, {candidate.db_size or 0} bytes, "
            f"modified {at}, user_version {candidate.user_version}")


def _data_dir_conflict_notice(notice, resolution, session_info: dict, source: str) -> tuple | None:
    """data_dir_conflict: two databases, or an override directory without one while another place has one."""
    if resolution is None:
        return None
    by_role = {c.role: c for c in resolution.evidence}
    used = by_role.get("env") if resolution.mode == "env" else by_role.get("canonical")
    others = [c for c in resolution.evidence if c is not used and c.state == "database"]
    if resolution.mode == "conflict":
        variant = ""
    elif resolution.mode == "env" and used is not None and used.state != "database" and others:
        variant = "env"
    else:
        return None
    other = others[0]
    params = {"used": str(resolution.path), "other": other.path,
              "detail": "; ".join(_describe(c) for c in (used, other) if c is not None and c.state == "database")}
    key = "data_dir_conflict:" + notice.sha8(f"{resolution.path}|{other.path}")
    return notice.prepare_local(
        "data_dir_conflict", params, host="cc", session_id=str(session_info.get("session_id") or ""),
        cwd=str(session_info.get("cwd") or os.getcwd()), event=f"SessionStart:{source}",
        key=key, variant=variant, reliable=source == "startup",
    )


def _data_dir_split_notice(notice, resolution, session_info: dict, source: str) -> tuple | None:
    """data_dir_split: the running API reports a data directory other than the one this session resolves."""
    if resolution is None or resolution.mode == "missing":
        return None
    health = _api_get(f"{API_URL}/api/health")
    api_dir = health.get("data_dir") if isinstance(health, dict) else None
    if not isinstance(api_dir, str) or not api_dir:
        return None  # an older API does not say; no data is not a split
    if os.path.realpath(api_dir) == os.path.realpath(str(resolution.path)):
        return None
    key = "data_dir_split:" + notice.sha8(f"{resolution.path}|{api_dir}")
    return notice.prepare_local(
        "data_dir_split", {"hook": str(resolution.path), "api": api_dir}, host="cc",
        session_id=str(session_info.get("session_id") or ""), cwd=str(session_info.get("cwd") or os.getcwd()),
        event=f"SessionStart:{source}", key=key, reliable=source == "startup",
    )


def _orphan_notice(notice, session_info: dict, source: str, *, event: str = "SessionStart") -> tuple | None:
    """E06 before any API call; None means this chain still has an owner.

    An installation still in progress keeps its existing E02 priority. A
    removed/disabled plugin cannot use the API's surviving process as evidence
    that its MCP tools exist. Cancel any start owed before removal as well.
    A silent, already-seen E06 still stops briefing/ledger delivery.
    """
    if notice.install_in_progress(notice.read_install_state()) or not _orphan_main_chain(notice):
        return None
    session_id = str(session_info.get("session_id") or "")
    notice.cancel_start("cc", session_id)
    prompt = event == "UserPromptSubmit"
    got = notice.claim_local(
        "orphan_main_chain", {}, host="cc", session_id=session_id,
        cwd=str(session_info.get("cwd") or os.getcwd()),
        event=event if prompt else f"SessionStart:{source}", key="orphan_main_chain",
        events=("UserPromptSubmit", "SessionStart:startup") if prompt else None,
        reliable=prompt or source == "startup",
    )
    return got or ("", "")


def _api_down_notice(notice, session_info: dict, source: str, *, slow_local: bool) -> tuple:
    """Pick the one local line for a session start without the API: E02, else E24 or E01.

    E24 (the service is starting) when this start launched Claude Code, whose
    MCP server brings the API up seconds later; also use its bounded grace on
    /clear and compaction when the target's API process is still listening
    (``slow_local``). Either way the start stays owed to the next prompt. Each
    line is shown once per session. Returns (user line, model note), both empty
    when the line was already shown.
    """
    session_id = str(session_info.get("session_id") or "")
    cwd = str(session_info.get("cwd") or os.getcwd())
    event = f"SessionStart:{source}"
    reliable = source == "startup"
    state = notice.read_install_state()
    if notice.install_in_progress(state):
        attempt = str(state.get("attempt") or 1)
        key = f"install_in_progress:{state.get('plugin_version') or ''}:{attempt}"
        got = notice.claim_local("install_in_progress", {"attempt": attempt}, host="cc",
                                 session_id=session_id, cwd=cwd, event=event, key=key,
                                 reliable=reliable)
    elif source in notice.STARTING_SOURCES or slow_local:
        got = notice.claim_local("api_starting", {}, host="cc", session_id=session_id, cwd=cwd,
                                 event=event, key="api_starting", reliable=reliable)
    else:
        got = notice.claim_local("api_down", {}, host="cc", session_id=session_id, cwd=cwd,
                                 event=event, key="api_down", reliable=reliable)
        notice.mark_api_down("cc")
    return got or ("", "")


def _ledger(notice, session_info: dict, source: str) -> tuple:
    """This start's notices from the ledger, and why they could not be fetched ("" when they were)."""
    return notice.fetch_ledger("cc", "SessionStart", source, session_info, timeout=2.0)


def _gate(notice, resolution, session_info: dict, source: str) -> tuple | None:
    """The one output of a start that stops before any request (E25, E29, E06); None to go on."""
    for check in (lambda: _data_dir_missing_notice(notice, resolution, session_info, source),
                  lambda: _data_dir_migrating_notice(notice, session_info, source),
                  lambda: _orphan_notice(notice, session_info, source)):
        got = check()
        if got is not None:
            return got
    return None


def main() -> None:
    # Force UTF-8 output on Windows (default is gbk, causes garbled Chinese)
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[union-attr]

    # Read session info from stdin
    try:
        raw = sys.stdin.buffer.read().decode("utf-8")
        session_info = json.loads(raw) if raw.strip() else {}
    except Exception:
        session_info = {}
    if not isinstance(session_info, dict):
        session_info = {}
    source = str(session_info.get("source") or "startup")
    session_id = str(session_info.get("session_id") or "")
    notice = _user_notice()
    if notice is None:
        sys.stderr.write("[aiteam-bootstrap] user_notice.py unavailable: no brief\n")
        return

    resolution = _data_dir_resolution(notice)
    gated = _gate(notice, resolution, session_info, source)
    if gated is not None:
        notice.emit("cc", "SessionStart", user_text=gated[0], model_text=gated[1])
        return
    conflict = _data_dir_conflict_notice(notice, resolution, session_info, source)

    # On record before any request: what this start owes, should the host kill it.
    opening = notice.begin_start("cc", session_id, source)
    # Where is this session? Answering that is the reachability probe too.
    place, located = _locate(notice, os.getcwd().replace("\\", "/"))
    if isinstance(located, notice.ContractRefusal):
        pending, split = located, None
    elif place is None:
        # API not reachable. Never point at a manually started uvicorn: it would
        # run next to the MCP auto-started instance (duplicate reapers and wake-ups).
        listening = source in ("clear", "compact") and _local_api_listening()
        line, note = _api_down_notice(notice, session_info, source, slow_local=listening)
        if note and (hint := _desktop_cli_hint()):
            note = f"{note}\n{hint}"
        emitted = notice.emit("cc", "SessionStart", user_text=line, model_text=note, local_notices=(conflict,))
        fetched = notice.Fetched(brief=located, listening=listening)
        plan = notice.decide("cc", source, opening, fetched)
        notice.finish("cc", session_id, notice.settle("cc", source, opening, fetched, plan,
                                                      delivered=emitted.delivered))
        sys.stderr.write(f"[aiteam-bootstrap] AI Team OS API not reachable at {API_URL}\n")
        return

    else:
        with ThreadPoolExecutor(max_workers=4) as pool:
            memories = pool.submit(fetch_memories, notice, place)
            digest = (pool.submit(fetch_counts, notice, place)
                      if notice.head_owed(source, opening.record, place.project_id) else None)
            ledger = pool.submit(_ledger, notice, session_info, source)
            split_check = pool.submit(_data_dir_split_notice, notice, resolution, session_info, source)
            pending, ledger_reason = ledger.result()
            split = split_check.result()
    local_notices = (conflict, split)
    if isinstance(pending, notice.ContractRefusal):
        notice.emit_contract_refusal("cc", "SessionStart", session_info, opening, pending,
                                     source=source, local_notices=local_notices)
        return
    memory_lines, memory_result = memories.result()
    fetched = notice.Fetched.of(ledger_reason, start_source=source, located=located, memories=memory_result,
                                memory_lines=memory_lines, project=place.project_id)
    plan = notice.decide("cc", source, opening, fetched,
                         gen_same=notice.same_context("cc", session_id, opening))
    context = brief_text(notice, place, plan.send, memory_lines,
                         digest.result() if digest is not None else None, source=source)
    user_text, model_text, delivery_ids = with_notices(context, pending)
    emitted = notice.emit("cc", "SessionStart", user_text=user_text, model_text=model_text,
                          delivery_ids=delivery_ids, local_notices=local_notices)
    notice.finish("cc", session_id, notice.settle("cc", source, opening, fetched, plan,
                                                  delivered=emitted.delivered))
    sys.stderr.write(
        f"[aiteam-bootstrap] AI Team OS API reachable at {API_URL}\n"
        f"[aiteam-bootstrap] session_id={session_info.get('session_id', 'unknown')}\n"
        f"[aiteam-bootstrap] briefing injected ({len(context)} chars)\n"
    )


if __name__ == "__main__":
    _yield_if_superseded()
    main()
