"""Hook exits against a real OS API process: what the user saw is what the ledger holds.

A real uvicorn API runs on a free port with its own HOME, database and release
cache (pre-seeded, so nothing goes to the network); ``AITEAM_API_URL`` points
every hook at it. The distributed hook scripts run as subprocesses the way
Claude Code runs them. State is read back through a separate HTTP client after
the hooks exited, and the central scenario restarts the API process on the same
database before reading, so the assertions cross the persistence boundary:

* session start shows ledger lines within budget plus one summary line; the
  next prompt shows what start had to defer; each exit reports the previous
  one's lines as written, and the delivery rows say so after a restart;
* a resume line Claude Code dropped is shown again at the next prompt, once,
  and that second showing starts the 24-hour cool-down; a resume line the
  transcript proves was shown is confirmed instead;
* with the API down, a start that launched Claude Code shows "service is
  starting" and a compaction "service is not running", locally; the next
  reachable prompt brings the briefing the start owed and imports the lines
  into the ledger, including when the start races the API's own startup;
* the prompt exit passes its reader, so a channel mention shows up;
* a block the service rendered into the local notice log reaches the ledger on the next fetch;
* a pending decision is said once per context (startup, compaction, /clear), an
  earlier context's display does not settle a later one, and a resume saving its
  brief record never takes back a compaction that opened between its read and write;
* rolled back to the code before the delivery rework (git archive of BASELINE), the
  old API and hooks read what this code wrote without holding anything back.

Nothing reaches port 8000 or the real HOME: HOME, the database, the cache and
the API address are all per test.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from aiteam.api.session_launch import settings as launch_settings
from aiteam.api.wake_push import switches
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from tests.integration.service_machine import other_install

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "plugin" / "hooks"
RELEASE_API = "https://api.github.com/repos/CronusL-1141/AI-company/releases/latest"
ANSI = re.compile(r"\x1b\[[0-9;]*m")
HEADER_ZH = "AI Team OS 刚在界面上向用户显示了以下提示"
# In a registered project the brief opens with the project and this protocol.
BRIEF = "协议：有可交接进展用 task_memo_add 回写任务"


class LiveAPI:
    """One isolated API process that can be stopped and started on the same database."""

    def __init__(self, tmp_path: Path, *, launch_intro: bool = False) -> None:
        self.tmp_path = tmp_path
        self.home = tmp_path / "home"
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".aiteam").mkdir()  # an installed machine: the API never starts without it
        # The budget scenarios need the same candidates on every platform.
        # E37 depends on installed hosts and E39 on macOS. Exercise E39 separately
        # with the default setting, leaving the other scenarios' counts exact.
        switched_off = dict.fromkeys(switches.KEYS.values(), False)
        if not launch_intro:
            switched_off[launch_settings.KEY] = False
        (self.home / ".aiteam" / "wake_config.json").write_text(json.dumps(switched_off))
        cache = tmp_path / "cache" / "ai-team-os"
        cache.mkdir(parents=True)
        now = time.time()
        (cache / "release-check.json").write_text(json.dumps({
            "source": RELEASE_API, "version": "99.0.0", "tag": "v99.0.0", "checked_at": now, "attempted_at": now,
        }))
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        env = {key: value for key, value in os.environ.items()
               if key not in ("CLAUDE_PLUGIN_ROOT", "CLAUDE_CONFIG_DIR", "LANG", "LANGUAGE", "LC_MESSAGES",
                              "CLAUDECODE", "CLAUDE_PROJECT_DIR")}
        env.update({
            "HOME": str(self.home), "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1",
            "AITEAM_DB_PATH": str(tmp_path / "core.db"), "AITEAM_API_URL": self.base,
            "XDG_CACHE_HOME": str(tmp_path / "cache"), "TMPDIR": str(tmp_path),
            "NO_PROXY": "127.0.0.1,localhost", "LC_ALL": "zh_CN.UTF-8", "CLAUDE_CODE_ENTRYPOINT": "cli",
            # The scenarios below count start candidates. The once-per-host feedback
            # introduction (E32, tests/unit/notices/test_feedback_intro.py) is said only
            # where this process registers the feedback tools: pinned off here, so the
            # counts do not follow the developer's own AITEAM_TOOLSETS.
            "AITEAM_TOOLSETS": "default",
        })
        env.pop("AITEAM_READONLY", None)
        self.env = env
        self.hooks = HOOKS
        self.process: subprocess.Popen | None = None
        self.client = httpx.Client(base_url=self.base, timeout=10, trust_env=False)

    def use_code(self, tree: Path) -> None:
        """Run the API and the hooks from another checkout from now on (the next start)."""
        self.env["PYTHONPATH"] = str(tree / "src")
        self.hooks = tree / "plugin" / "hooks"

    def start(self) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--factory",
             "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=self.tmp_path, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                pytest.fail("isolated API exited: " + self.process.stderr.read().decode(errors="replace")[-2000:])
            try:
                if self.client.get("/api/health").json().get("status") == "ok":
                    return
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(0.05)
        pytest.fail("isolated API health timeout")

    def stop(self) -> None:
        if self.process is None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
        self.process = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:  # the port refuses before the next step runs
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    pass
            except OSError:
                return
            time.sleep(0.05)

    def restart(self) -> None:
        self.stop()
        self.start()

    def hook(self, script: str, payload: dict, *args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(self.hooks / script), *args], input=json.dumps(payload), text=True,
                              capture_output=True, env=self.env, cwd=str(cwd), timeout=60)

    def start_hook(self, session: str, source: str, cwd: Path, **extra) -> dict:
        result = self.hook("session_bootstrap.py", {"session_id": session, "source": source, "cwd": str(cwd),
                                                    "hook_event_name": "SessionStart", **extra}, cwd=cwd)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def prompt_hook(self, session: str, cwd: Path, **extra) -> dict:
        result = self.hook("channel_unread.py", {"session_id": session, "cwd": str(cwd), "prompt": "hi",
                                                 "hook_event_name": "UserPromptSubmit", **extra},
                           "leader-cc", cwd=cwd)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def notices(self) -> dict[str, dict]:
        rows = self.client.get("/api/notices", params={"status": "all", "limit": 100, "language": "zh"}).json()
        return {row["key"]: row for row in rows["items"]}

    def deliveries(self, key: str, session: str) -> list[dict]:
        detail = self.client.get(f"/api/notices/{key}").json()
        return [row for row in detail["deliveries"] if row["session_id"] == session]


@pytest.fixture()
def live(tmp_path, request):
    api = LiveAPI(tmp_path, launch_intro=getattr(request, "param", None) == "launch_intro")
    # Start candidates include the newer release in the cache, which a beta checkout would not offer.
    api.use_code(other_install(tmp_path / "install", "1.18.2").parent)
    api.start()
    try:
        yield api
    finally:
        api.stop()
        api.client.close()


def _project(api: LiveAPI, name: str = "project") -> Path:
    project = api.tmp_path / name
    project.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=project, check=True, capture_output=True)
    return project


def _lines(document: dict) -> list[str]:
    text = document.get("systemMessage", "")
    return text.split("\n") if text else []


def _plain(line: str) -> str:
    return ANSI.sub("", line)


def _context(document: dict) -> str:
    return document.get("hookSpecificOutput", {}).get("additionalContext", "")


def _one_key(notices: dict[str, dict], catalog_id: str) -> str:
    keys = [key for key, row in notices.items() if row["catalog_id"] == catalog_id]
    assert len(keys) == 1, (catalog_id, sorted(notices))
    return keys[0]


@pytest.mark.skipif(sys.platform != "darwin", reason="The agent launch introduction targets macOS")
@pytest.mark.parametrize("live", ["launch_intro"], indirect=True)
def test_launch_intro_is_shown_once_across_a_live_api_restart(live):
    project = _project(live)
    registration = live.client.post("/api/projects", json={"name": "registered", "root_path": str(project)})
    assert registration.status_code == 201, registration.text
    first = live.start_hook("launch-intro-first", "startup", project)
    assert any("Orca 或终端" in line for line in _lines(first)), first
    live.prompt_hook("launch-intro-first", project)
    key = _one_key(live.notices(), "session_launch_intro")
    (receipt,) = live.deliveries(key, "launch-intro-first")
    assert receipt["confirmed_at"]

    live.restart()
    second = live.start_hook("launch-intro-next", "startup", project)
    assert not any("Orca 或终端" in line for line in _lines(second))
    assert not live.deliveries(key, "launch-intro-next")


def test_start_block_and_prompt_round_trip_through_the_ledger(live):
    project = _project(live)
    session = "live-session-1"

    document = live.start_hook(session, "startup", project)
    lines = _lines(document)
    assert all(line.startswith("[AI Team OS] ") for line in lines)
    release = [line for line in lines if "v99.0.0" in line]
    assert release, lines
    assert "新版 v99.0.0 可用" in release[0], "the ledger rendered in the hook's language"
    assert HEADER_ZH in _context(document)

    block = live.hook("workflow_reminder.py", {
        "session_id": session, "cwd": str(project), "tool_name": "Bash",
        "tool_input": {"command": "git add .env"}, "hook_event_name": "PreToolUse",
    }, "PreToolUse", cwd=project)
    assert block.returncode == 2
    denied = json.loads(block.stdout)["hookSpecificOutput"]
    assert denied["permissionDecision"] == "deny"
    assert denied["permissionDecisionReason"] == "[AI Team OS] 已拦截这条 git add：含敏感文件 .env，命令未执行"
    assert block.stderr == denied["additionalContext"] and block.stderr.startswith("[OS BLOCK]")

    live.prompt_hook(session, project)

    notices = live.notices()
    blocked = [key for key in notices if key.startswith(f"blocked_secret_add:{session}:")]
    assert len(blocked) == 1, sorted(notices)
    assert [d["event"] for d in live.deliveries(blocked[0], session)] == ["local:PreToolUse"]
    released = _one_key(notices, "release_available")
    mine = live.deliveries(released, session)
    assert len(mine) == 1 and mine[0]["emitted_at"], "the prompt exit reported the start line as written"

    # A second start in the same session does not repeat the release line.
    again = live.start_hook(session, "resume", project)
    assert "v99.0.0" not in again.get("systemMessage", "")


def test_start_budget_carry_and_delivery_states_survive_an_api_restart(live):
    """Three start candidates: two lines plus a summary at start, the third at the first prompt."""
    project = _project(live)
    session = "live-budget"
    # A plugin install. The hook process has no CLAUDE_PLUGIN_ROOT (a main-chain
    # copy serves plugin users), and the API still gives the plugin command.
    plugins = live.home / ".claude" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "installed_plugins.json").write_text(json.dumps(
        {"version": 2, "plugins": {"ai-team-os@local": [{"version": "1.0.0", "installPath": str(ROOT / "plugin")}]}}))
    created = live.client.post("/api/leader-briefings", json={"title": "选 A 还是 B"})
    assert created.status_code == 200, created.text

    start = live.start_hook(session, "startup", project)
    lines = _lines(start)
    assert len(lines) == 3, lines
    assert lines[2] == "[AI Team OS] 另有 1 项待处理，对 Claude 说「列出 OS 提示」或打开 Dashboard 查看"
    assert {_plain(line) for line in lines[:2]} == {
        "[AI Team OS] 此目录未登记为项目，任务与记忆不会归档。对 Claude 说「注册」或「不用」",
        "[AI Team OS] 有 1 项等你决定，最新：选 A 还是 B。对 Claude 说「列出待决事项」",
    }
    assert all(line.startswith("[AI Team OS] \x1b[33m") and line.endswith("\x1b[39m") for line in lines[:2])
    start_context = _context(start)
    assert start_context.count(HEADER_ZH) == 3, "one model note per user line, the summary included"
    assert "notice_list" in start_context

    prompt = live.prompt_hook(session, project)
    assert _lines(prompt) == [
        "[AI Team OS] 新版 v99.0.0 可用（当前 v" + live.client.get("/api/health").json()["version"]
        + "）。对 Claude 说「更新 OS」",
    ]
    assert "claude plugin marketplace update ai-team-os" in _context(prompt)

    # The user is here: a decision parked now gets told to ask directly.
    parked = live.client.post("/api/leader-briefings", json={"title": "顺手问一句"}).json()
    assert parked.get("user_present") is True and "用户在场，请直接问" in parked["hint"]
    live.client.put(f"/api/leader-briefings/{parked['id']}/dismiss")

    # A new API process on the same database: nothing below comes from memory.
    live.restart()
    notices = live.notices()
    shown = {_plain(line) for line in lines[:2]} | {_plain(line) for line in _lines(prompt)}
    ledger_lines = {row["user_line"] for row in notices.values()
                    if row["catalog_id"] in ("unregistered_dir", "decisions_pending", "release_available")}
    assert shown == ledger_lines, "the ledger renders exactly what the user saw"

    for catalog_id in ("unregistered_dir", "decisions_pending"):
        key = _one_key(notices, catalog_id)
        detail = live.client.get(f"/api/notices/{key}").json()
        assert detail["rendered"]["zh"]["model_note"] in start_context
        (row,) = live.deliveries(key, session)
        assert row["event"] == "SessionStart:startup" and row["channel_reliable"] is True
        assert row["emitted_at"] and row["confirmed_at"], "the prompt exit reported them as written"
    release_key = _one_key(notices, "release_available")
    (row,) = live.deliveries(release_key, session)
    assert row["event"] == "UserPromptSubmit" and row["emitted_at"] is None, "not reported yet"

    # The next prompt reports it; the restarted API records it; nothing is shown twice.
    again = live.prompt_hook(session, project)
    assert "systemMessage" not in again
    (row,) = live.deliveries(release_key, session)
    assert row["emitted_at"] and row["confirmed_at"]


def _transcript(api: LiveAPI, name: str, records: list[dict]) -> Path:
    folder = api.home / ".claude" / "projects" / "-tmp-project"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


def _utc_stamp(at: float | None = None) -> str:
    """A transcript timestamp as Claude Code writes it: UTC with milliseconds."""
    at = time.time() if at is None else at
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + f".{int(at * 1000) % 1000:03d}Z"


def _start_record(document: dict, source: str, at: float | None = None) -> dict:
    """The transcript record of a session start's line that Claude Code displayed."""
    return {"type": "attachment", "timestamp": _utc_stamp(at),
            "attachment": {"type": "hook_system_message", "hookEvent": "SessionStart",
                           "hookName": f"SessionStart:{source}", "content": document["systemMessage"]}}


def _user_record() -> dict:
    return {"type": "user", "timestamp": _utc_stamp(), "message": {"role": "user", "content": "hi"}}


DECISION = "[AI Team OS] 有 1 项等你决定，最新：选库。对 Claude 说「列出待决事项」"


def _pending_decision(live: LiveAPI) -> None:
    created = live.client.post("/api/leader-briefings", json={"title": "选库"})
    assert created.status_code == 200, created.text


def _says(document: dict, line: str) -> bool:
    return line in {_plain(item) for item in _lines(document)}


def _pre_compact(live: LiveAPI, session: str, project: Path) -> None:
    pre = live.hook("pre_compact_save.py", {"session_id": session, "cwd": str(project), "trigger": "auto",
                                            "hook_event_name": "PreCompact"}, cwd=project)
    assert pre.returncode == 0, pre.stderr


def test_resume_line_the_transcript_shows_is_confirmed_not_repeated(live):
    project = _project(live)
    session = "live-resume-shown"
    resume = live.start_hook(session, "resume", project)
    (line,) = _lines(resume)
    assert "v99.0.0" in line
    assert "AI Team OS 尝试向用户显示以下提示，界面可能没有显示" in _context(resume)
    transcript = _transcript(live, session, [_start_record(resume, "resume")])

    prompt = live.prompt_hook(session, project, transcript_path=str(transcript))
    assert "v99.0.0" not in prompt.get("systemMessage", "")
    (row,) = live.deliveries(_one_key(live.notices(), "release_available"), session)
    assert row["channel_reliable"] is False and row["confirmed_at"] and row["refired_at"] is None


def test_lost_resume_line_is_shown_again_once_and_then_cools_down(live):
    project = _project(live)
    session = "live-resume-lost"
    resume = live.start_hook(session, "resume", project)
    (line,) = _lines(resume)
    transcript = _transcript(live, session, [_user_record()])

    prompt = live.prompt_hook(session, project, transcript_path=str(transcript))
    assert _lines(prompt) == [line], "the prompt exit shows the lost start line again"
    assert HEADER_ZH in _context(prompt)
    key = _one_key(live.notices(), "release_available")
    (row,) = live.deliveries(key, session)
    assert row["refired_at"] and row["confirmed_at"] is None

    # Reported as written through a reliable exit: the cool-down starts, no third showing.
    assert "systemMessage" not in live.prompt_hook(session, project, transcript_path=str(transcript))
    (row,) = live.deliveries(key, session)
    assert row["confirmed_at"], "the refired line was confirmed once reported"
    other = live.start_hook("live-resume-next", "startup", project)
    assert "v99.0.0" not in other.get("systemMessage", ""), "24-hour cool-down across sessions"


def test_a_pending_decision_is_said_again_in_each_new_context_of_one_session(live):
    """Injected acceptance (docs/user-notice-design.md §17.9 E08): real hooks, real API, one session.

    The start hooks open a context generation and every ledger request carries it;
    the pending decision is said once per context: at startup, again after the
    compaction (its line recorded as shown, so the next prompt does not repeat
    it), and not on the resume that keeps that context.
    """
    project = _project(live)
    session = "live-contexts"
    _pending_decision(live)
    assert _says(live.start_hook(session, "startup", project), DECISION)
    assert not _says(live.prompt_hook(session, project), DECISION)
    _pre_compact(live, session, project)
    compacted = live.start_hook(session, "compact", project)
    post = live.hook("pre_compact_save.py", {"session_id": session, "cwd": str(project), "trigger": "auto",
                                             "hook_event_name": "PostCompact"}, "PostCompact", cwd=project)
    assert post.returncode == 0 and post.stdout == "", post.stderr  # after the compact start: no new context
    assert _says(compacted, DECISION), "the compacted context gets the pending decision again"
    assert "briefing_list" in _context(compacted)
    transcript = _transcript(live, session, [_start_record(compacted, "compact")])
    assert not _says(live.prompt_hook(session, project, transcript_path=str(transcript)), DECISION)
    assert not _says(live.start_hook(session, "resume", project), DECISION), "a resume keeps the context"

    live.restart()  # read back from a new API process
    rows = live.deliveries(_one_key(live.notices(), "decisions_pending"), session)
    assert len(rows) == 2 and len({row["context_gen"] for row in rows}) == 2
    assert all(row["context_gen"] and row["confirmed_at"] and row["refired_at"] is None for row in rows)


@pytest.mark.parametrize("cleared_into", ["new-session", "same-session"])
def test_a_pending_decision_is_said_again_after_clear(live, cleared_into):
    """Injected acceptance of /clear (§17.9 E08) with the real start and prompt hooks, nothing filled in.

    Claude Code 2.x opens a new session id and transcript at /clear (seen in local
    transcripts: the clear start's line opens a new file); the same-session case has
    the hook itself open the next generation. The default renderer does not paint a
    /clear line, so the first prompt after it says the decision again, once.
    """
    project = _project(live)
    _pending_decision(live)
    first = f"live-clear-from-{cleared_into}"
    session = first if cleared_into == "same-session" else f"live-clear-into-{cleared_into}"
    assert _says(live.start_hook(first, "startup", project), DECISION)
    assert not _says(live.prompt_hook(first, project), DECISION)
    cleared = live.start_hook(session, "clear", project)
    assert _says(cleared, DECISION), "the cleared context gets the pending decision again"
    transcript = _transcript(live, session, [_start_record(cleared, "clear")])
    assert _says(live.prompt_hook(session, project, transcript_path=str(transcript)), DECISION), (
        "recorded but not painted on the default renderer: said again at the first prompt")
    assert not _says(live.prompt_hook(session, project, transcript_path=str(transcript)), DECISION)
    assert not _says(live.start_hook(session, "resume", project), DECISION), "a resume keeps the context"

    live.restart()  # read back from a new API process
    rows = live.deliveries(_one_key(live.notices(), "decisions_pending"), session)
    gens = sorted(row["context_gen"] for row in rows)
    assert all(re.fullmatch(r"\d+:\d{13}", gen) for gen in gens), "the hook's own generations"
    assert len(gens) == (2 if cleared_into == "same-session" else 1)
    after = max(rows, key=lambda row: row["context_gen"])
    assert after["event"] == "UserPromptSubmit" and after["confirmed_at"], "delivered by the prompt that repeated it"


def test_a_display_in_the_previous_context_does_not_settle_the_next_one(live):
    """Evidence belongs to one giving (docs/user-notice-design.md §17.1, invariant one).

    Two compactions close together: the decision was displayed in the first compacted
    context, and that transcript record is seconds old when the second compaction says
    it again. The record is older than the second giving, so it settles nothing: the
    line the second compaction wrote (and Claude Code did not record) is said again at
    the first prompt.
    """
    project = _project(live)
    session = "live-two-compactions"
    _pending_decision(live)
    assert _says(live.start_hook(session, "startup", project), DECISION)
    assert not _says(live.prompt_hook(session, project), DECISION)
    _pre_compact(live, session, project)
    first = live.start_hook(session, "compact", project)
    assert _says(first, DECISION)
    shown_at = time.time()  # displayed before the next compaction began
    _pre_compact(live, session, project)
    second = live.start_hook(session, "compact", project)
    assert _says(second, DECISION), "a new context: said again"
    transcript = _transcript(live, session, [_start_record(first, "compact", shown_at), _user_record()])
    prompt = live.prompt_hook(session, project, transcript_path=str(transcript))
    assert _says(prompt, DECISION), "the earlier context's display is not this context's"
    assert not _says(live.prompt_hook(session, project, transcript_path=str(transcript)), DECISION)

    live.restart()  # read back from a new API process
    rows = live.deliveries(_one_key(live.notices(), "decisions_pending"), session)
    assert len(rows) == 3 and len({row["context_gen"] for row in rows}) == 3
    latest = max(rows, key=lambda row: row["claimed_at"])
    assert latest["event"] == "UserPromptSubmit" and latest["confirmed_at"] and latest["refired_at"]


_INTERLEAVED = """
import json, pathlib, runpy, subprocess, sys

hook, other = sys.argv[1], json.loads(sys.argv[2])
original = pathlib.Path.write_text
fired = []


def write_text(self, *args, **kwargs):
    # The brief record is being written: the other hook runs to its end right here.
    if not fired and self.parent.name == "brief-state":
        fired.append(True)
        done = subprocess.run([sys.executable, other["script"]], input=json.dumps(other["payload"]), text=True,
                              capture_output=True, cwd=other["cwd"], timeout=60)
        pathlib.Path(other["out"]).write_bytes(done.stdout.encode("utf-8"))
    return original(self, *args, **kwargs)


pathlib.Path.write_text = write_text
sys.argv = [hook]
runpy.run_path(hook, run_name="__main__")
"""


def test_a_resume_saving_its_brief_never_takes_back_a_compaction(live):
    """The brief record has one writer, compare-and-swap, generations only forward (§17.8, invariant two).

    Two Claude Code processes on one session: a resume start saves its brief record
    while a compaction start opens the next context in between its read and its write.
    The resume's write is of the older generation and gives way, so the prompt carries
    the compacted context and the decision that compaction wrote (not displayed) is said
    again there.
    """
    project = _project(live)
    session = "live-interleaved"
    _pending_decision(live)
    assert _says(live.start_hook(session, "startup", project), DECISION)
    assert not _says(live.prompt_hook(session, project), DECISION)

    compacted = live.tmp_path / "compact-output.json"
    other = {"script": str(live.hooks / "session_bootstrap.py"), "cwd": str(project), "out": str(compacted),
             "payload": {"session_id": session, "source": "compact", "cwd": str(project),
                         "hook_event_name": "SessionStart"}}
    resume = subprocess.run(
        [sys.executable, "-c", _INTERLEAVED, str(live.hooks / "session_bootstrap.py"), json.dumps(other)],
        input=json.dumps({"session_id": session, "source": "resume", "cwd": str(project),
                          "hook_event_name": "SessionStart"}),
        text=True, capture_output=True, env=live.env, cwd=str(project), timeout=120,
    )
    assert resume.returncode == 0, resume.stderr
    assert _says(json.loads(compacted.read_text(encoding="utf-8")), DECISION), "the compaction said it"

    transcript = _transcript(live, session, [_user_record()])
    assert _says(live.prompt_hook(session, project, transcript_path=str(transcript)), DECISION), (
        "the prompt is in the compacted context, where the line was not displayed")
    assert not _says(live.prompt_hook(session, project, transcript_path=str(transcript)), DECISION)

    live.restart()  # read back from a new API process
    rows = live.deliveries(_one_key(live.notices(), "decisions_pending"), session)
    assert len({row["context_gen"] for row in rows}) == 2 and all(row["confirmed_at"] for row in rows)


@pytest.mark.parametrize("latched", [False, True], ids=["fullscreen", "crash-latched"])
def test_a_clear_line_counts_as_shown_only_while_fullscreen_really_paints_it(live, latched):
    """/clear lines are recorded either way; only the fullscreen renderer paints them.

    The user's setting says fullscreen. After a fullscreen crash Claude Code
    latches fullscreenAutoDisabled in ~/.claude.json and falls back to the
    classic renderer, so the recorded line proves nothing and the
    action-level unregistered-folder line is shown again at the next prompt.
    """
    (live.home / ".claude" / "settings.json").write_text(json.dumps({"tui": "fullscreen"}))
    config = {"numStartups": 9}
    if latched:
        config["fullscreenAutoDisabled"] = {"version": "2.1.281", "at": 1}
    (live.home / ".claude.json").write_text(json.dumps(config))
    project = _project(live)
    session = f"live-clear-{latched}"
    start = live.start_hook(session, "clear", project)
    asked = [line for line in _lines(start) if "此目录未登记为项目" in line]
    assert asked, _lines(start)
    transcript = _transcript(live, session, [_start_record(start, "clear")])
    prompt = live.prompt_hook(session, project, transcript_path=str(transcript))
    (row,) = live.deliveries(_one_key(live.notices(), "unregistered_dir"), session)
    if latched:
        assert _lines(prompt) == asked, "shown again: the transcript record proves nothing"
        assert row["refired_at"] and row["confirmed_at"] is None
    else:
        assert "此目录未登记为项目" not in prompt.get("systemMessage", "")
        assert row["confirmed_at"] and row["refired_at"] is None


def test_api_down_line_is_local_and_reaches_the_ledger_later(live):
    project = _project(live)
    session = "live-down"
    expected = "[AI Team OS] 服务未启动，任务墙与记忆暂不可用。重启 Claude Code，或对 Claude 说「重启 OS 服务」"
    starting = "[AI Team OS] OS 服务正在启动（MCP 会自动拉起，通常几秒）"
    live.stop()

    start = live.start_hook(session, "startup", project)
    assert _lines(start) == [starting], "a start that launched Claude Code: the service is starting"
    assert "不要马上调用 os_restart_api" in _context(start)
    assert live.prompt_hook(session, project) == {}, "within the starting grace the prompt stays quiet"

    live.start()
    owed = live.prompt_hook(session, project)
    assert "当前目录未注册为 OS 项目" in _context(owed), "the first prompt that reaches the API brings the start"
    notices = live.notices()
    assert notices["api_starting"]["status"] == "cleared" and notices["api_starting"]["user_line"] == starting
    (row,) = live.deliveries("api_starting", session)
    assert row["event"] == "local:SessionStart:startup" and row["emitted_at"] and row["confirmed_at"]

    # Inside a running Claude Code nothing is starting the API: a compaction says it is down.
    live.stop()
    compacted = live.start_hook("live-down-2", "compact", project)
    assert _lines(compacted) == ["[AI Team OS] \x1b[33m" + expected[len("[AI Team OS] "):] + "\x1b[39m"]
    assert "os_restart_api" in _context(compacted)
    # A compaction or /clear line may not have shown: the model is told so, the prompt
    # repeats it once, and the ledger does not call the start line confirmed.
    assert "界面可能没有显示" in _context(compacted)
    assert _lines(live.prompt_hook("live-down-2", project)) == _lines(compacted)
    live.start()
    live.prompt_hook("live-down-2", project)
    notices = live.notices()
    assert notices["api_down"]["status"] == "cleared" and notices["api_down"]["user_line"] == expected
    (row,) = live.deliveries("api_down", "live-down-2")
    assert row["event"] == "local:SessionStart:compact"
    assert row["channel_reliable"] is False and row["confirmed_at"] is None


def test_cold_start_race_the_first_prompt_brings_the_briefing_and_direction_memories(live):
    """The reboot race: the start hook runs while the API process is still coming up.

    2026-09-29: the start said "service not running" about 4s before the API was up,
    and the whole session went without its briefing and direction memories.
    """
    project = _project(live)
    created = live.client.post("/api/projects", json={"name": "cold-start", "root_path": str(project)})
    assert created.status_code == 201, created.text
    memory = live.client.post("/api/memories", json={"scope": "global", "kind": "constraint",
                                                      "content": "COLD-START-DIRECTION-MEMORY 冷启动回归用"})
    assert memory.json().get("success"), memory.text
    warm = live.start_hook("live-warm", "startup", project)
    assert BRIEF in _context(warm) and "COLD-START-DIRECTION-MEMORY" in _context(warm)
    live.stop()

    booting = threading.Thread(target=live.start)
    booting.start()  # the API process and the start hook race, as after a reboot
    start = live.start_hook("live-cold", "startup", project)
    booting.join()
    assert _lines(start) == ["[AI Team OS] OS 服务正在启动（MCP 会自动拉起，通常几秒）"]
    assert BRIEF not in _context(start)

    began = time.monotonic()
    first = live.prompt_hook("live-cold", project)
    elapsed = time.monotonic() - began
    assert BRIEF in _context(first) and "COLD-START-DIRECTION-MEMORY" in _context(first)
    # The ledger's model notes follow the brief; each opens with "AI Team OS " (no bracket).
    assert _context(first).split("\nAI Team OS ")[0] == _context(warm).split("\nAI Team OS ")[0], (
        "the same briefing a start that reached the API gives")
    assert elapsed < 5, f"the prompt hook's registered timeout is 5s; took {elapsed:.2f}s"
    second = live.prompt_hook("live-cold", project)
    assert BRIEF not in _context(second), "delivered once"


async def test_prompt_exit_passes_its_reader_and_shows_a_legacy_mention(live):
    project = _project(live)
    session = "live-mention"
    created = live.client.post("/api/projects", json={"name": "notice-e2e", "root_path": str(project)})
    assert created.status_code == 201, created.text
    project_id = created.json()["data"]["id"]
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{live.env['AITEAM_DB_PATH']}")
    try:
        await repo.create_channel_message(channel=f"project:{project_id}", sender="reviewer",
                                          content="please look", mentions=["leader-cc"], project_id=project_id)
    finally:
        await close_db()

    prompt = live.prompt_hook(session, project)
    channel = f"project:{project_id}"
    shown_channel = channel if len(channel) <= 20 else channel[:19] + "…"  # E10: channel up to 20 chars
    assert _lines(prompt) == [f"[AI Team OS] reviewer 在 {shown_channel} 点名你（1 条新消息），已交给 Claude 处理"]
    context = _context(prompt)
    assert "channel_read_ack(" in context and 'reader="leader-cc"' in context
    key = _one_key(live.notices(), "channel_mention")
    assert key.startswith(f"channel_mention_legacy:leader-cc:{project_id}:")
    (row,) = live.deliveries(key, session)
    assert row["event"] == "UserPromptSubmit"


# ---------------------------------------------------------------------------
# Rollback: the code before the delivery rework reads what this code wrote
# (docs/user-notice-design.md §17.10, invariant three)
# ---------------------------------------------------------------------------

BASELINE = "78882565"


@pytest.fixture(scope="module")
def baseline_tree(tmp_path_factory) -> Path:
    """The API and hooks as of BASELINE (git archive); skipped where the checkout lacks that commit."""
    probe = subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", f"{BASELINE}^{{commit}}"], capture_output=True)
    if probe.returncode != 0:
        pytest.skip(f"{BASELINE} is not in this checkout (a shallow clone)")
    tree = tmp_path_factory.mktemp("baseline")
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", BASELINE, "src", "plugin", "pyproject.toml"],
                             capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(tree)], input=archive.stdout, check=True)
    return tree


def _roll_back(live: LiveAPI, tree: Path) -> None:
    live.stop()
    live.use_code(tree)
    live.start()


def _age_deliveries(live: LiveAPI, seconds: float) -> None:
    """Every delivery row given ``seconds`` earlier: the minute in flight has passed, without a sleep."""
    import sqlite3
    from datetime import datetime, timedelta

    with sqlite3.connect(live.tmp_path / "core.db") as db:
        for row_id, claimed in db.execute("SELECT id, claimed_at FROM notice_deliveries").fetchall():
            earlier = datetime.fromisoformat(claimed) - timedelta(seconds=seconds)
            db.execute("UPDATE notice_deliveries SET claimed_at = ? WHERE id = ?",
                       (earlier.strftime("%Y-%m-%d %H:%M:%S.%f"), row_id))


def _drop_unimported_receipts(live: LiveAPI) -> None:
    """The hook died after writing its lines and before its receipt reached the ledger."""
    (records,) = live.home.rglob("notice-local.cc.jsonl")
    marker = Path(f"{records}.offset")  # "<inode> <offset>" once something was imported
    offset = marker.read_text(encoding="utf-8").split()[1] if marker.exists() else 0
    data = records.read_bytes()
    kept, rest = data[: int(offset)], data[int(offset):]
    kept += b"".join(line + b"\n" for line in rest.split(b"\n") if line and json.loads(line)["kind"] != "emitted")
    records.write_bytes(kept)


def test_after_a_rollback_the_old_code_still_repeats_a_line_it_never_saw_shown(live, baseline_tree):
    """A line given again after a lost write is not a repeat of a shown one (§17.3 ``refired_at``).

    This code gives an unwritten line again at a resume (an exit that may not paint
    it). Rolled back before any prompt checked it, the old code repeats such a line
    once at the next prompt unless it was repeated already, which it reads from
    ``refired_at``; so that mark is only set when a written line is given again.
    """
    project = _project(live)
    session = "live-rollback-refire"
    asked = "[AI Team OS] 此目录未登记为项目，任务与记忆不会归档。对 Claude 说「注册」或「不用」"
    assert _says(live.start_hook(session, "startup", project), asked)
    _drop_unimported_receipts(live)
    _age_deliveries(live, 120)
    assert _says(live.start_hook(session, "resume", project), asked), "given again: never written"
    assert not _says(live.start_hook(session, "resume", project), asked), "written: waits for a prompt's check"

    _roll_back(live, baseline_tree)
    transcript = _transcript(live, session, [_user_record()])
    assert _says(live.prompt_hook(session, project, transcript_path=str(transcript)), asked), (
        "the old code repeats the resume line it finds not shown")


def test_after_a_rollback_a_receipt_the_old_code_cannot_read_costs_one_repeat(live, baseline_tree):
    """A giving id handed out by this code and reported after the rollback settles nothing for the old code.

    The old code takes the line as never written and gives it again once the minute in
    flight is over: one more showing, then its own receipt settles it.
    """
    project = _project(live)
    session = "live-rollback-receipt"
    _pending_decision(live)
    assert _says(live.start_hook(session, "startup", project), DECISION)

    _roll_back(live, baseline_tree)
    assert not _says(live.prompt_hook(session, project), DECISION), "still within its minute in flight"
    _age_deliveries(live, 120)
    assert _says(live.prompt_hook(session, project), DECISION), "one more showing"
    assert not _says(live.prompt_hook(session, project), DECISION)
    assert not _says(live.prompt_hook(session, project), DECISION)


def test_after_a_rollback_what_a_used_up_session_holds_comes_in_the_next_session(live, baseline_tree):
    """The old code counts its budget per session (§17.11 residual 16): never held past that session.

    This code says the pending decision in every context, so a session that crossed
    the rollback may have used the old per-session budget up; a mention that comes
    then is shown by the next session at the latest.
    """
    project = _project(live)
    created = live.client.post("/api/projects", json={"name": "rollback", "root_path": str(project)})
    assert created.status_code == 201, created.text
    project_id = created.json()["data"]["id"]
    _pending_decision(live)
    session = "live-rollback-budget"
    assert _says(live.start_hook(session, "startup", project), DECISION)
    live.prompt_hook(session, project)
    for _ in range(2):
        _pre_compact(live, session, project)
        assert _says(live.start_hook(session, "compact", project), DECISION)
        live.prompt_hook(session, project)

    _roll_back(live, baseline_tree)
    sent = live.client.post(f"/api/channels/project:{project_id}/messages", json={
        "sender": "reviewer", "content": "please look", "mentions": ["leader-cc"], "project_id": project_id,
    })
    assert sent.status_code == 201, sent.text
    mention = "点名你（1 条新消息）"
    live.prompt_hook(session, project)  # the used-up session may hold it (residual 16)
    next_session = live.prompt_hook("live-rollback-next", project)
    assert any(mention in line for line in _lines(next_session)), _lines(next_session)


# ---------------------------------------------------------------------------
# D1: "skip" on an unregistered folder closes its notice (design §14)
# ---------------------------------------------------------------------------


def _dismiss_tool(live: LiveAPI, monkeypatch):
    """The MCP tool, run in this process against the live API with the test HOME."""
    from aiteam.mcp.tools import project as project_tools

    monkeypatch.setenv("HOME", str(live.home))
    monkeypatch.setenv("AITEAM_API_URL", live.base)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "live-skip")
    collected = {}

    class _Collector:
        def tool(self, *args, **kwargs):
            def decorate(fn):
                collected[fn.__name__] = fn
                return fn
            return decorate

    project_tools.register(_Collector())
    return collected["dismiss_project_registration"]


def _asked(live: LiveAPI, folder: Path) -> str:
    assert "此目录未登记为项目" in live.start_hook("live-skip", "startup", folder).get("systemMessage", "")
    return _one_key(live.notices(), "unregistered_dir")


def _waiting_keys(live: LiveAPI) -> set[str]:
    """What the Dashboard's pending page lists (the summary counts the same rows)."""
    return {row["key"] for row in live.client.get("/api/notices", params={"status": "waiting"}).json()["items"]}


def test_skip_through_the_tool_closes_the_folder_notice(live, monkeypatch):
    folder = live.tmp_path / "scratch-folder"
    folder.mkdir()
    key = _asked(live, folder)
    # Asked and answered in the session: open in the ledger, never on the Dashboard (12-09 ruling).
    assert live.notices()[key]["status"] == "active"
    assert key not in _waiting_keys(live)
    assert live.client.get("/api/notices/summary").json()["notices"] == 0
    assert _dismiss_tool(live, monkeypatch)(cwd=str(folder))["notice"] == "dismissed"
    live.restart()
    assert live.notices()[key]["status"] == "dismissed"


def test_skip_while_the_api_is_down_arrives_with_the_next_prompt(live, monkeypatch):
    folder = live.tmp_path / "scratch-folder"
    folder.mkdir()
    key = _asked(live, folder)
    live.stop()
    assert _dismiss_tool(live, monkeypatch)(cwd=str(folder))["notice"] == "queued"
    live.start()
    live.prompt_hook("live-skip", folder)
    assert live.notices()[key]["status"] == "dismissed"


def test_registering_the_folder_closes_the_notice(live):
    folder = live.tmp_path / "scratch-folder"
    (folder / "inner").mkdir(parents=True)
    key = _asked(live, folder)
    created = live.client.post("/api/projects", json={"name": "scratch", "root_path": str(folder)})
    assert created.status_code == 201, created.text
    live.restart()
    assert live.notices()[key]["status"] == "cleared"
    assert "此目录未登记" not in live.start_hook("live-skip-2", "startup", folder / "inner").get("systemMessage", "")
