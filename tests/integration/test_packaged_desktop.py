"""Run a completed desktop payload in a disposable home, without a host installation."""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import shlex
import socket
import sqlite3
import subprocess
import sys
import time
import tomllib
from contextlib import closing, nullcontext
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from urllib.parse import unquote

import httpx
import psutil
import pytest
from testlib import home_env

from aiteam import ids, paths
from aiteam.desktop import layout
from aiteam.hooks import http_hooks
from aiteam.mcp import codex_hooks
from desktop.build import verify_resources
from tests.mcp_wire import McpWire

from .desktop_resident_probe import check_loopback_listener
from .service_machine import wait_until
from .test_mcp_http_sharing import _call, _connect

PAYLOAD = os.environ.get("AITEAM_TEST_DESKTOP_PAYLOAD", "")
pytestmark = pytest.mark.skipif(not PAYLOAD, reason="set AITEAM_TEST_DESKTOP_PAYLOAD to the payload root or DMG")


def _macos_sandbox(folder, port, *sources):
    import pwd

    account = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    project = Path(__file__).resolve().parents[2]
    python = Path(sys.executable).resolve()
    python_process = Path(psutil.Process().exe()).resolve()
    quote = json.dumps
    roots = (folder, *sources)
    allowed = " ".join(f"(subpath {quote(str(root))})" for root in roots)
    # The launcher resolves its own path, which looks up every directory above it. A CI
    # runner unpacks the build inside the account's home.
    above = " ".join(f"(literal {quote(str(path))})" for path in sorted({p for root in roots for p in root.parents}))
    # The real account is unreadable apart from the checkout and the supplied build.
    # Only the fixture, the interpreter and process inspection helpers can execute.
    profile = (
        "(version 1) (allow default) (deny file-write*) (deny process-exec) "
        '(deny network-outbound (remote ip "*:*")) '
        f'(allow network-outbound (remote ip "localhost:{port}")) '
        f'(deny network-bind (require-not (local ip "localhost:{port}"))) '
        f'(deny network-bind (local ip "*:{paths.DEFAULT_API_PORT}")) '
        f'(deny file-read* (subpath {quote(str(account))})) '
        f'(allow file-read* {allowed} (subpath {quote(str(project))})) '
        f'(allow file-read-metadata {above}) '
        f'(allow file-write* (subpath {quote(str(folder))}) (literal "/dev/null")) '
        f'(allow process-exec {allowed} (literal {quote(str(python))}) (literal {quote(str(python_process))}) '
        '(literal "/bin/sh") (literal "/bin/bash") (literal "/bin/ps") (literal "/usr/sbin/lsof"))'
    )
    return ["/usr/bin/sandbox-exec", "-p", profile]


@pytest.fixture(scope="module")
def payload(tmp_path_factory):
    candidate = Path(PAYLOAD).resolve(strict=True)
    if candidate.is_dir():
        yield candidate
        return
    assert candidate.suffix == ".dmg" and sys.platform == "darwin"
    mount = tmp_path_factory.mktemp("desktop-dmg").resolve()
    tool = "/usr/bin/hdiutil"
    subprocess.run([tool, "verify", str(candidate)], check=True, timeout=120)
    try:
        subprocess.run([tool, "attach", "-readonly", "-nobrowse", "-noautoopen", "-mountpoint", str(mount),
                        str(candidate)], check=True, timeout=90)
        assert mount.is_mount() and os.statvfs(mount).f_flag & os.ST_RDONLY
        app = mount / "AI Team OS.app"
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], check=True, timeout=120)
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        assert info["CFBundleIdentifier"] == "io.aiteamos.desktop"
        shell = app / "Contents/MacOS" / info["CFBundleExecutable"]
        assert os.access(shell, os.X_OK)
        root = app / "Contents/Resources/payload"
        metadata = layout.check_version(layout.selected_version(root))
        assert info["CFBundleShortVersionString"] == metadata["version"]
        print("Read-only DMG verified", metadata["build_id"], metadata["target"])
        yield root
    finally:
        if mount.is_mount():
            subprocess.run([tool, "detach", str(mount)], check=True, timeout=90)
        assert not mount.is_mount()


class Program:
    """User's installed commands in a machine with no development tools on PATH."""

    def __init__(self, folder, monkeypatch, payload):
        self.born = time.time()
        self.work = folder / "工作 目录#1"
        self.home = folder / "本机 用户"
        self.data = self.home / "原数据"
        self.db = self.data / "desktop.db"
        self.payload = payload
        update = os.environ.get("AITEAM_TEST_DESKTOP_UPDATE")
        self.update = Path(update).resolve(strict=True) if update else None
        self.shell = folder / "application"
        self.shell.touch()
        for directory in (self.work, self.data, self.home / "bin", self.home / "cc", self.home / "codex"):
            directory.mkdir(parents=True)
        self.env = {
            **{key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC") if key in os.environ},
            **home_env(self.home), "LOCALAPPDATA": str(self.home), "APPDATA": str(self.home),
            "XDG_DATA_HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_STATE_HOME": str(self.home / "state"), "PYTHONUTF8": "1",
            "TMPDIR": str(folder), "TMP": str(folder), "TEMP": str(folder),
            "AITEAM_DATA_DIR": str(self.data), "AITEAM_DB_PATH": str(self.db),
            "CODEX_HOME": str(self.home / "codex"), "CLAUDE_CONFIG_DIR": str(self.home / "cc"),
            "FASTMCP_CHECK_FOR_UPDATES": "off", "PATH": str(self.home / "bin"), "COLUMNS": "170",
        }
        for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME", "AITEAM_DATA_DIR"):
            monkeypatch.setenv(key, self.env[key])
        self.root = layout.user_root()
        assert self.root.is_relative_to(self.home)
        with socket.socket() as listener:
            listener.bind((paths.API_HOST, 0))
            self.port = listener.getsockname()[1]
        assert self.port != paths.DEFAULT_API_PORT
        self.url = paths.api_url_for(self.port)
        paths.api_port_file().write_text(str(self.port), encoding="utf-8")
        sources = (payload, self.update) if self.update else (payload,)
        self.prefix = self.sandbox_prefix(folder, *sources)

    def sandbox_prefix(self, folder, *sources):
        return _macos_sandbox(folder, self.port, *sources) if sys.platform == "darwin" else []

    def command(self, name, *args, seed=False):
        entry = layout.executable(self.payload if seed else self.root, name)
        return [*self.prefix, str(entry), *args]

    def _service_log_tail(self):
        path = self.data / "api-stderr.log"
        try:
            with path.open("rb") as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 8192))
                return stream.read(8192).decode("utf-8", errors="replace")
        except OSError as exc:
            return f"Cannot read {path.name} ({type(exc).__name__})"

    def run(self, name, *args, seed=False, success=True):
        # Like setup and update, removal from installation media walks the entire
        # bundled interpreter. Verifying and deleting 12k files exceeded 100s on Intel CI.
        media_removal = args[:2] == ("desktop", "uninstall") and "--installer" in args
        timeout = 300 if media_removal or "--install" in args or "setup" in args or "update" in args else 100
        result = subprocess.run(self.command(name, *args, seed=seed), env=self.env, cwd=self.work,
                                capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
                                text=True, encoding="utf-8")
        if (result.returncode == 0) != success:
            raise AssertionError(
                f"{result.args!r} exited {result.returncode}\n{result.stdout}\n{result.stderr}\n"
                f"api-stderr.log (tail)\n{self._service_log_tail()}"
            )
        return result.stdout

    def window(self, *args, success=True):
        return json.loads(self.run("aiteam-host", "desktop-window", "--executable", str(self.shell),
                                   *args, seed=True, success=success))

    def read_service_record(self):
        active = layout.selected_version(self.root)
        script = ("import sys; from pathlib import Path; from aiteam.runtime.registry import load; "
                  "print(load(Path(sys.argv[1])).model_dump_json())")
        return json.loads(subprocess.check_output(
            [*self.prefix, str(layout.interpreter(active)), "-I", "-B", "-X", "utf8", "-c", script, str(self.db)],
            cwd=self.work, env=self.env, stdin=subprocess.DEVNULL, timeout=30, text=True, encoding="utf-8",
        ))

    def registered_hook(self, host, document, script, event, payload="", *, names_event=True):
        """Validate the selected registration and run it the way the host expands it."""
        from aiteam.hooks import hook_versions

        profile = script.parents[2]
        assert profile.resolve().is_relative_to(self.home)
        prefix = [str(layout.executable(self.root, "aiteam-host")), "hook", host]
        found = [slot["command"] for group in document["hooks"][event] for slot in group["hooks"]
                 if slot.get("type") == "command" and script.name in slot.get("command", "")]
        assert len(found) == 1, found
        command = found[0]
        if host == "codex" and os.name == "nt":
            argv = hook_versions.command_args(command, windows=True)
            assert argv[:3] == prefix and argv[4:] == [event], argv
            # The registered script can use either Windows directory separator.
            assert str(PureWindowsPath(argv[3])) == str(script), argv
        else:
            arguments = [event] if names_event else []
            argv = [*prefix, str(script), *arguments]
            expected = (hook_versions.cc_command_line(prefix, script, arguments) if host == "cc"
                        else hook_versions.command_line(argv))
            assert command == expected
        env = self.env | {"CLAUDE_CONFIG_DIR" if host == "cc" else "CODEX_HOME": str(profile)}
        if host == "cc" and os.name == "posix":
            argv = ["/bin/sh", "-c", command]
        result = subprocess.run([*self.prefix, *argv], env=env, cwd=self.work, input=payload,
                                capture_output=True, timeout=20, text=True, encoding="utf-8")
        return command, result

    def _owns_process(self, proc):
        if proc.pid == os.getpid() or proc.create_time() < self.born:
            return False
        directory = Path(proc.cwd()).resolve()
        if directory != self.work and not directory.is_relative_to(self.home):
            return False
        executable = Path(proc.exe()).resolve()
        args = proc.cmdline()
        if not args:
            return False
        python = Path(args[0]).resolve()
        versions = self.root / "versions"
        package_python = next((parent for parent in python.parents
                               if parent.name == "python" and parent.parent.parent == versions), None)
        if package_python is not None:
            if not executable.is_relative_to(package_python):
                return False
            if args[1:] == ["-I", "-B", "-X", "utf8", "-m", "aiteam.desktop.host", "resident"]:
                return directory == self.work
            owned_root = directory.is_relative_to(package_python) and (directory / "aiteam").is_dir()
        else:
            framework = Path(psutil.Process().exe())
            owned_root = (directory == self.home / "source copy" / "src"
                          and (python.samefile(sys.executable) or python.samefile(framework))
                          and executable.samefile(framework))
        return (owned_root and args[1:3] == ["-m", "aiteam.runtime.serve"] and "--port" in args
                and args[args.index("--port") + 1:][:1] == [str(self.port)])

    def close(self):
        """Clean only listeners whose executable and working directory belong to this fixture."""
        for proc in psutil.process_iter():
            try:
                if not self._owns_process(proc):
                    continue
            except (psutil.NoSuchProcess, psutil.AccessDenied, FileNotFoundError, PermissionError):
                continue
            # psutil checks creation time again before signalling to protect against PID reuse.
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=12)
                except psutil.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
            except psutil.NoSuchProcess:
                pass


def program_workspace(tmp_path, *, nested=False):
    # A pytest node name above the simulated account can push native DLLs past
    # MAX_PATH. Keep the Unicode account name and isolate every Windows case.
    if sys.platform == "win32":
        return TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP"))
    return TemporaryDirectory(dir=tmp_path) if nested else nullcontext(tmp_path)


@pytest.fixture
def program(tmp_path, monkeypatch, payload):
    with program_workspace(tmp_path) as folder:
        runner = Program(Path(folder).resolve(), monkeypatch, payload)
        try:
            yield runner
        finally:
            runner.close()


async def _stdio_read(program, task_id):
    client = await asyncio.create_subprocess_exec(
        *program.command("aiteam-app", "mcp"), env=program.env, cwd=program.work,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )

    async def send(method, params, request_id=None):
        request = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id:
            request["id"] = request_id
        client.stdin.write(json.dumps(request).encode() + b"\n")
        await client.stdin.drain()
        if request_id:
            while response := await asyncio.wait_for(client.stdout.readline(), timeout=60):
                answer = json.loads(response)
                if answer.get("id") == request_id:
                    return answer["result"]
            raise AssertionError("stdio ended before answering")
        return None

    try:
        await send("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                  "clientInfo": {"name": "desktop-test", "version": "1"}}, 1)
        await send("notifications/initialized", {})
        reply = await send("tools/call", {"name": "task_status", "arguments": {"task_id": task_id}}, 2)
        return reply["structuredContent"]["data"]["title"]
    finally:
        client.stdin.close()
        try:
            await asyncio.wait_for(client.wait(), timeout=20)
        except TimeoutError:
            client.kill()
            await client.wait()
            raise


async def _update_from_http(program, headers, project_id, task_id):
    async with httpx.AsyncClient(base_url=program.url, trust_env=False, headers=headers, timeout=30) as client:
        await _connect(client, None)
        try:
            context = await _call(client, 2, "context_resolve")
            assert context["result"]["structuredContent"]["project"]["id"] == project_id
            updated = await _call(client, 3, "task_update", {"task_id": task_id, "title": "same-task-updated"})
            assert updated["result"]["structuredContent"]["success"]
        finally:
            await client.delete("/mcp/")


def _from_web(program, project):
    path = f"/api/projects/{project}/tasks"
    browser = os.environ.get("AITEAM_TEST_DESKTOP_BROWSER")
    if not browser:
        with httpx.Client(base_url=program.url, trust_env=False) as client:
            response = client.post(path, json={"title": "same-task"}, headers={"Origin": program.url})
            response.raise_for_status()
            return response.json()["data"]["id"]
    from playwright.sync_api import sync_playwright

    with sync_playwright() as api:
        chrome = api.chromium.launch(executable_path=browser, headless=True, args=["--disable-background-networking"])
        try:
            page = chrome.new_page()
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(program.url + "/")
                       else route.abort())
            page.goto(program.url + "/tasks")
            page.locator("#root > *").first.wait_for()
            ack = page.evaluate("""() => new Promise((resolve, reject) => {
                const ws = new WebSocket("ws://" + location.host + "/ws/events");
                ws.onopen = () => ws.send(JSON.stringify({type:"subscribe",channel:"system"}));
                ws.onmessage = e => { ws.close(); resolve(JSON.parse(e.data)); };
                ws.onerror = reject;
                setTimeout(() => reject("socket timeout"), 10000);
            })""")
            assert ack["action"] == "subscribe"
            created = page.evaluate("""async path => (await fetch(path, {
                method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({title:"same-task"})
            })).json()""", path)
            page.reload()
            page.get_by_text("same-task", exact=True).first.wait_for(timeout=30000)
            print("Chromium reloaded the created task and received the WebSocket subscribe acknowledgement")
            return created["data"]["id"]
        finally:
            chrome.close()


def _check_installed_cli(program, active):
    from typer.main import get_command

    from aiteam.cli.app import app
    from scripts import check_desktop_baseline as baseline

    command = [*program.prefix, str(layout.interpreter(active)), "-I", "-B", "-X", "utf8",
               str(Path(baseline.__file__).resolve()), "--installed"]
    probe = subprocess.run(command, cwd=program.work, env=program.env, capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=60, text=True, encoding="utf-8")
    assert probe.returncode == 0, (probe.stdout, probe.stderr)
    report = json.loads(probe.stdout)
    assert Path(report["application"]).resolve().is_relative_to(active.resolve())
    version = layout.check_version(active)["version"]
    assert report["version"] == version
    assert report["entry_points"] == baseline.project_scripts()
    assert report["commands"] == baseline.inventory(get_command(app))
    top_level = {name for name in report["commands"] if " " not in name}
    assert program.run("aiteam-app", "--version").strip() == f"AI Team OS v{version}"
    help_page = program.run("aiteam", "--help")
    assert top_level <= set(help_page.split())
    assert "--manual" in program.run("aiteam-app", "launch", "--help")
    assert {"on", "off", "status"} <= set(program.run("aiteam", "service", "resident", "--help").split())
    print("Installed CLI", version, len(top_level), "top-level commands,", len(report["commands"]), "paths")


def test_four_entry_points_share_one_persistent_task(program):
    seed = layout.selected_version(program.payload)
    verify_resources(seed)
    assert program.window(success=False)["reason"] == "setup_required"
    assert not program.root.exists() and not program.db.exists()
    ready = program.window("--install")
    assert ready["ok"] and ready["url"] == program.url + "/tasks" and ready["message"] == ""
    active = layout.selected_version(program.root)
    verify_resources(active)
    assert active.name == seed.name
    _check_installed_cli(program, active)
    interpreter = layout.interpreter(active)
    probe = subprocess.run([*program.prefix, str(interpreter), "-I", "-B", "-X", "utf8", "-c",
                            "import ssl, sqlite3, _ssl, _sqlite3; "
                            "print(_ssl.__spec__.origin, _sqlite3.__spec__.origin, ssl.OPENSSL_VERSION)"],
                           stdin=subprocess.DEVNULL, capture_output=True, check=True, cwd=program.work,
                           env=program.env, timeout=30, text=True, encoding="utf-8")
    print("Installed CPython modules", probe.stdout.strip())
    pid = _read_health(program, active)
    with httpx.Client(base_url=program.url, trust_env=False, timeout=30) as api:
        assert api.get("/tasks").content == (seed / "dashboard/index.html").read_bytes()
        project = api.post("/api/projects", json={"name": "Packaged test", "root_path": str(program.work)})
        project_id = project.raise_for_status().json()["data"]["id"]
        assert api.get(f"/api/projects/{project_id}").json()["data"]["root_path"] == str(program.work)
        task_id = _from_web(program, project_id)
        assert "same-task" in program.run("aiteam", "task", "status", task_id)
        headers = json.loads(program.run("aiteam-host", "http-headers", "--api-url", program.url))
        assert unquote(headers["X-Aiteam-Project-Dir"]) == str(program.work)
        asyncio.run(_update_from_http(program, headers, project_id, task_id))
        assert asyncio.run(_stdio_read(program, task_id)) == "same-task-updated"
        assert program.window()["url"] == ready["url"]
        assert api.get("/api/health").json()["pid"] == pid
    doctor = json.loads(program.run("aiteam-app", "desktop", "doctor", "--json"))
    assert doctor["program"]["build_id"] == doctor["service"]["build_id"] == seed.name
    assert json.loads(program.run("aiteam", "service", "stop", "--json"))["paused"]
    _assert_paused_service(program, "on_demand")
    with closing(sqlite3.connect(program.db.as_uri() + "?mode=ro", uri=True)) as con:
        assert con.execute("SELECT title FROM tasks WHERE id=?", (task_id,)).fetchone() == ("same-task-updated",)


@pytest.mark.skipif(not os.environ.get("AITEAM_TEST_DESKTOP_BROWSER"), reason="requires headless Chromium")
def test_installed_wall_delivers_each_change_to_both_views(program):
    from . import desktop_views

    assert program.window("--install")["ok"]
    key = desktop_views.exercise(program, os.environ["AITEAM_TEST_DESKTOP_BROWSER"])
    assert "cross-view-renamed" in program.run("aiteam", "task", "status", key)
    assert json.loads(program.run("aiteam", "service", "stop", "--json"))["paused"]
    with closing(sqlite3.connect(program.db.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT title, status FROM tasks WHERE id=?", (key,)).fetchone() == (
            desktop_views.RENAMED, "completed",
        )


def _run_resident_probe(program, action, *args, seed=False):
    root = program.payload if seed else program.root
    active = layout.selected_version(root)
    probe = Path(__file__).resolve().with_name("desktop_resident_probe.py")
    command = [*program.prefix, str(layout.interpreter(active)), "-I", "-B", "-X", "utf8", str(probe),
               action, str(program.root), str(program.port), *map(str, args)]
    env = {**program.env, "AITEAM_DESKTOP_ROOT": str(root), "AITEAM_DESKTOP_VERSION_DIR": str(active),
           "AITEAM_BUILD_ID": active.name}
    subprocess.run(command, cwd=program.work, env=env, stdin=subprocess.DEVNULL, check=True, timeout=600)


def _assert_paused_service(program, manager):
    assert program.window("--resident", success=False)["reason"] == "paused"
    paused = program.read_service_record()
    assert paused["paused"] and paused["state"] == "paused" and paused["manager"] == manager, paused
    assert paused["db_path"] == str(program.db) and paused["url"] == program.url and paused["port"] == program.port
    live = json.loads(program.run("aiteam", "service", "status", "--json"))
    assert live["paused"] and live["pid"] is None and live["provider"] == paused["provider"], live


def _assert_paused_resident(program):
    _assert_paused_service(program, "resident")
    saved = json.loads(program.run("aiteam", "service", "resident", "status", "--json"))
    assert saved["enabled"] and saved["paused"] and not saved["registered"] and not saved["running"], saved


def _assert_resident_off(program):
    off = json.loads(program.run("aiteam", "service", "resident", "status", "--json"))
    assert off["ok"] and off["reason"] == "off" and not off["enabled"] and not off["registered"], off


@pytest.mark.skipif(os.name == "nt", reason="Windows Task Scheduler controls a process tree, not a POSIX child")
def test_clean_package_setup_defaults_to_resident_once(program):
    _run_resident_probe(program, "first-setup", program.shell, seed=True)
    _assert_paused_resident(program)


@pytest.mark.skipif(os.name == "nt", reason="Windows Task Scheduler controls a process tree, not a POSIX child")
def test_resident_foreground_uses_installed_database_through_restart_and_pause(program):
    setup = program.run("aiteam-app", "desktop", "setup", "--no-resident", "--application",
                        str(program.shell), "--json", seed=True)
    assert json.loads(setup)["ok"]
    _assert_resident_off(program)
    args = [program.update] if program.update else []
    _run_resident_probe(program, "restart", *args)
    _assert_paused_resident(program)
    with closing(sqlite3.connect(program.db.as_uri() + "?mode=ro", uri=True)) as con:
        assert con.execute("SELECT title FROM tasks WHERE title='keep-me'").fetchall() == [("keep-me",)]


def _registered_hook(program, host, registration, event, script, body):
    document = json.loads(registration.read_text(encoding="utf-8"))
    chain = "ai-team-os" if host == "cc" else "ai-team-os-observer"
    path = registration.parent / "hooks" / chain / script
    _, result = program.registered_hook(host, document, path, event, json.dumps(body))
    assert not result.returncode and not result.stdout, (result.returncode, result.stdout, result.stderr)
    expected = ["[aiteam-codex-hook] invoked", "[aiteam-codex-hook] inert_dropped"] if host == "codex" else []
    assert result.stderr.splitlines() == expected


def _posted_hook(program, registration, event, body):
    """Deliver an event Claude Code starts no process for: post the raw payload to the registered address."""
    registered = json.loads(registration.read_text(encoding="utf-8"))["hooks"][event]
    [handler] = [slot for group in registered for slot in group["hooks"] if http_hooks.is_ours(slot)]
    assert handler["url"] == program.url + http_hooks.PATH
    with httpx.Client(trust_env=False, timeout=handler["timeout"]) as host:
        answer = host.post(handler["url"], json={**body, "hook_event_name": event})
    assert (answer.status_code, answer.json()) == (200, {}), answer.text


def _calls_on_record(program, session):
    """(row id, tool, status) of the session's calls. The service answers after some seconds, recorded or not."""
    def handled():
        with closing(sqlite3.connect(program.db.as_uri() + "?mode=ro", uri=True)) as db:
            calls = db.execute("SELECT id, tool_name, status, tool_events IS NOT NULL FROM agent_activities "
                               "WHERE session_id=?", (session,)).fetchall()
        return [call[:3] for call in calls] if calls and all(call[3] for call in calls) else None

    return wait_until(handled, 30, f"the tool call of {session} to be on record")


def _claude_session_starts_a_read(program, settings, activity, file):
    """Open a session in a registered project and start one Read, each event delivered as it is registered."""
    _registered_hook(program, "cc", settings, "SessionStart", "send_event.py", {**activity, "source": "startup"})
    _posted_hook(program, settings, "PreToolUse", {
        **activity, "tool_name": "Read", "tool_input": {"file_path": str(file)}, "tool_use_id": "synthetic-read",
    })
    session = activity["session_id"]
    with closing(sqlite3.connect(program.db.as_uri() + "?mode=ro", uri=True)) as db:
        starts = db.execute("SELECT count(*) FROM events WHERE type='cc.session_start' AND source=?",
                            (f"session:{session}",))
        assert starts.fetchone() == (1,)
    # The service keeps no receipt of an event Claude Code posts itself. The call's own row is the record.
    call = ids.cc_tool_activity_id(session, "synthetic-read")
    assert _calls_on_record(program, session) == [(call, "Read", "running")]


def _called_hook(program, profile, body):
    """Deliver an event Codex starts no process for: call OS as registered, over the connection registered with it."""
    hooks = json.loads((profile / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    [handler] = [slot for group in hooks[body["hook_event_name"]] for slot in group["hooks"]]
    assert handler == codex_hooks.handler(body["hook_event_name"])
    config = tomllib.loads((profile / "config.toml").read_text(encoding="utf-8"))
    server = config["mcp_servers"][handler["server"]]
    assert server["url"] == program.url + "/mcp/"
    launcher, *arguments = shlex.split(server["http_headers_helper"])
    assert launcher == str(layout.executable(program.root, "aiteam-host"))
    connection = McpWire(program.port, json.loads(program.run("aiteam-host", *arguments)))
    answer = connection.call(handler["tool"], {field: body[field] for field in handler["input"]},
                             {"threadId": body["session_id"]})
    assert answer["content"] == [{"type": "text", "text": ""}] and not answer.get("isError"), answer


def _codex_session_starts_a_command(program, profile):
    """Open a session in a registered project, update its plan and start one command, each event as registered."""
    session = "01a2a000-0000-7000-8000-00000000a001"
    common = {"session_id": session, "turn_id": "turn-1", "transcript_path": None, "cwd": str(program.work),
              "model": "fixture", "permission_mode": "default"}
    with closing(sqlite3.connect(profile / "state_5.sqlite")) as state, state:  # Codex's own list of its sessions
        state.execute("CREATE TABLE threads (id, rollout_path, source, agent_nickname, agent_role, agent_path, model, "
                      "cli_version)")
        state.execute("INSERT INTO threads (id, source) VALUES (?, 'cli')", (session,))
    script = profile / "hooks/ai-team-os-observer/session_bootstrap_codex.py"
    _, start = program.registered_hook(
        "codex", json.loads((profile / "hooks.json").read_text(encoding="utf-8")), script, "SessionStart",
        json.dumps({**common, "hook_event_name": "SessionStart", "source": "startup"}), names_event=False)
    # The simulated account has no ps on its PATH to look for the Codex process with.
    assert (start.returncode, start.stderr) == (
        0, "[aiteam-codex-bootstrap] host process not found: FileNotFoundError\n")
    assert "OS API 可达" in json.loads(start.stdout)["hookSpecificOutput"]["additionalContext"]
    for number, (tool, arguments) in enumerate([("update_plan", {"plan": []}), ("Bash", {"command": "true"})]):
        _called_hook(program, profile, {**common, "hook_event_name": "PreToolUse", "tool_name": tool,
                                        "tool_input": arguments, "tool_use_id": f"exec-{number}"})
    recorded = [(tool, status) for _, tool, status in _calls_on_record(program, session)]
    assert recorded == [("Bash", "running")], "a plan is no work to record"


def test_both_adapters_use_the_installed_commands_and_preserve_unselected_accounts(program):
    cc = program.home / "另一个 Claude"
    codex = program.home / "另一个 Codex"
    for root in (cc, codex):
        root.mkdir()
    untouched = program.home / "cc" / "settings.json"
    untouched.write_bytes(b'{"user":"unchanged"}\n')
    cc_config = cc / "settings.json"
    cc_config.write_bytes(b'{"theme":"dark"}\n')
    codex_config = codex / "config.toml"
    original = b'# keep this line\nmodel = "existing"\n'
    codex_config.write_bytes(original)
    state = program.home / "state"
    program.env["XDG_STATE_HOME"] = str(state)
    assert program.window("--install")["ok"]
    selected = layout.selected_version(program.root)
    releases = layout.read_object(selected / "build.json")["hook_releases"]
    endpoint = "/api/settings/desktop"
    with httpx.Client(base_url=program.url, trust_env=False, timeout=30, headers={"Origin": program.url}) as api:
        overview = api.get(endpoint).raise_for_status().json()["data"]
        assert overview["installed"] and overview["build_id"] == selected.name
        body = {"host": "cc", "root": str(cc), "action": "connect"}
        preview = api.post(endpoint + "/adapter", json={**body, "dry_run": True})
        assert preview.status_code == 200, preview.text
        assert preview.json()["data"]["changed"] and not (cc / "hooks").exists()
        applied = api.post(endpoint + "/adapter", json=body)
        assert applied.status_code == 200, applied.text
        server = layout.read_object(paths.cc_global_config_for(cc))["mcpServers"]["ai-team-os"]
        assert server == {"command": str(layout.executable(program.root, "aiteam")), "args": ["mcp"]}
        args = ("--host", "codex", "--root", str(codex), "--json")
        mode = ["--hooks-only"] if os.name == "nt" else []
        codex_result = json.loads(program.run("aiteam-app", "adapter", "connect", *args, *mode))
        assert codex_result["ok"] and codex_result["needs_reload"]
        profiles = api.get(endpoint).raise_for_status().json()["data"]["hosts"]
        connected = {item["host"]: item for item in profiles if item["root"] in {str(cc), str(codex)}}
        assert set(connected) == {"cc", "codex"}
        for name, item in connected.items():
            assert item["ok"] and item["provider"] == "package", item
            assert item["hook_version"] == releases[name]
        project = api.post("/api/projects", json={"name": "Adapters", "root_path": str(program.work)})
        project.raise_for_status()
        activity = {"session_id": "isolated-cc-session", "cwd": str(program.work)}
        _claude_session_starts_a_read(program, cc_config, activity, untouched)
        _posted_hook(program, cc_config, "SessionEnd", {**activity, "reason": "exit"})
        if mode:  # Without a connection of its own to call, Codex starts the registered command for every event.
            _registered_hook(program, "codex", codex / "hooks.json", "PreToolUse", "send_event_codex.py", {
                "tool_name": "update_plan", "session_id": "isolated-codex-session", "cwd": str(program.work),
            })
            counts = state / "ai-team-os/codex/hook-counts.sqlite3"
            with closing(sqlite3.connect(counts.as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("SELECT event, session_id, status FROM invocations").fetchall() == [
                    ("PreToolUse", "isolated-codex-session", "inert_dropped"),
                ]
        else:
            _codex_session_starts_a_command(program, codex)
        print("Both hosts' registered Hooks processed isolated fixtures in their selected releases")
        assert json.loads(program.run("aiteam", "adapter", "disconnect", *args))["ok"]
        assert codex_config.read_bytes() == original
        disconnected = api.post(endpoint + "/adapter", json={**body, "action": "disconnect"})
        assert disconnected.status_code == 200, disconnected.text
        assert json.loads(cc_config.read_bytes()) == {"theme": "dark"}
        assert untouched.read_bytes() == b'{"user":"unchanged"}\n'
    stop = ["aiteam", "service", "stop", "--json"]
    if not mode:  # Codex reports no end of a session, so the one that started a command still counts as working.
        assert json.loads(program.run(*stop, success=False))["reason"] == "busy_agents"
        stop.append("--force")
    assert json.loads(program.run(*stop))["paused"]


def _read_health(program, expected, previous_pid=None):
    with httpx.Client(base_url=program.url, trust_env=False, timeout=25) as client:
        info = client.get("/api/health").raise_for_status().json()
        assert info["build_id"] == expected.name and Path(info["db_path"]) == program.db
        assert info["pid"] != previous_pid
        assert info["manager"] == "on_demand"
        provider = info["provider"]
        assert provider["kind"] == "desktop" and Path(provider["python"]).samefile(layout.interpreter(expected))
        code = Path(provider["code_root"]).resolve()
        assert code.is_relative_to((expected / "python").resolve()) and (code / "aiteam").is_dir()
        process = psutil.Process(info["pid"])
        assert Path(process.exe()).resolve().is_relative_to((expected / "python").resolve())
        assert Path(process.cwd()).resolve() == code
        assert program._owns_process(process)
        assert client.get("/tasks").content == (expected / "dashboard/index.html").read_bytes()
    _assert_running_record(program, info, process)
    return info["pid"]


def _assert_running_record(program, health, process):
    saved = program.read_service_record()
    assert saved["pid"] == health["pid"] == process.pid and saved["created_at"] == process.create_time()
    assert saved["db_path"] == str(program.db) and saved["url"] == program.url and saved["port"] == program.port
    assert saved["manager"] == "on_demand" and saved["state"] == "running"
    provider = health["provider"]
    assert {key: saved["provider"][key] for key in provider} == provider
    check_loopback_listener(process.pid, program.url)



def _check_connections(program, expected, *, offline=None):
    status = json.loads(program.run("aiteam", "adapter", "status", "--json"))
    releases = layout.read_object(expected / "build.json")["hook_releases"]
    connected = [item for item in status["hosts"] if not item["skipped"]]
    unavailable = [item["root"] for item in status["hosts"] if item["skipped"]]
    assert unavailable == ([str(offline)] if offline else [])
    for item in connected:
        assert item["ok"] and item["provider"] == "package", item
        assert item["hook_version"] == releases[item["host"]]
    assert {item["host"] for item in connected} == {"cc", "codex"}


def _move_profile_offline(program, host):
    root = program.home / f"offline {host}"
    root.mkdir()
    args = ["--host", host, "--root", str(root), "--json"]
    mode = ["--hooks-only"] if host == "codex" else []
    assert json.loads(program.run("aiteam-app", "adapter", "connect", *args, *mode))["ok"]
    moved = root.rename(root.with_name(f"移动 {host}"))
    skipped = json.loads(program.run("aiteam-app", "adapter", "disconnect", *args))
    assert skipped["skipped"] and not root.exists() and str(root) in skipped["message"]
    return root, moved


def _exercise_moved_hook(program, moved):
    profile = moved / "settings.json"
    activity = {"session_id": "moved-cc-session", "cwd": str(program.work)}
    _claude_session_starts_a_read(program, profile, activity, program.work / "sample")
    busy = program.run("aiteam-app", "desktop", "uninstall", "--dry-run", "--json", success=False)
    assert json.loads(busy)["reason"] == "busy"
    _posted_hook(program, profile, "SessionEnd", {**activity, "reason": "exit"})
    print("Moved Claude profile delivered the tool event. Busy protection held until its session ended.")


@pytest.mark.skipif(not os.environ.get("AITEAM_TEST_DESKTOP_UPDATE"), reason="requires a second candidate payload")
def test_update_and_restore_real_programs_with_one_service_and_two_registered_roots(program):
    second = program.update
    destination = layout.selected_version(second)
    assert program.window("--install")["ok"]
    original = layout.selected_version(program.root)
    assert original.name != destination.name
    pid = _read_health(program, original)
    with httpx.Client(base_url=program.url, trust_env=False, timeout=25) as client:
        project = client.post("/api/projects", json={"name": "Upgrade", "root_path": str(program.work)})
        project_id = project.raise_for_status().json()["data"]["id"]
        created = client.post(f"/api/projects/{project_id}/tasks", json={"title": "before-upgrade"})
        task_id = created.raise_for_status().json()["data"]["id"]
    for host in ("cc", "codex"):
        mode = ["--hooks-only"] if host == "codex" and os.name == "nt" else []
        result = program.run("aiteam-app", "adapter", "connect", "--host", host, "--root", str(program.home / host),
                             "--json", *mode)
        assert json.loads(result)["ok"]
    _check_connections(program, original)
    offline, moved = _move_profile_offline(program, "cc")
    offline_settings = (moved / "settings.json").read_bytes()
    registered = [program.home / "cc/settings.json", program.home / "codex/hooks.json"]
    commands = {path: path.read_bytes() for path in registered}
    for action, args, build in (
        ("update", ["--payload", str(second)], destination.name),
        ("rollback", [], original.name),
    ):
        preview = json.loads(program.run("aiteam-app", "desktop", action, *args, "--dry-run", "--json"))
        assert preview["ok"] and len(preview["profiles"]) == 2 and preview["build_id"] == build
        changed = json.loads(program.run("aiteam-app", "desktop", action, *args, "--json"))
        assert changed["ok"] and changed["build_id"] == build
        for outcome in (preview, changed):
            assert [item["root"] for item in outcome["skipped"]] == [str(offline)]
            assert str(offline) in outcome["message"]
        selected = layout.selected_version(program.root)
        assert selected.name == build
        pid = _read_health(program, selected, pid)
        _check_connections(program, selected, offline=offline)
        assert {path: path.read_bytes() for path in registered} == commands
        assert "before-upgrade" in program.run("aiteam", "task", "status", task_id)
        assert asyncio.run(_stdio_read(program, task_id)) == "before-upgrade"
        print(action, "verified", build, "at original URL with the same project, task and fixed registrations")
    repaired = json.loads(program.run("aiteam-app", "desktop", "repair", "--json"))
    assert [item["root"] for item in repaired["skipped"]] == [str(offline)]
    assert not offline.exists() and (moved / "settings.json").read_bytes() == offline_settings
    if os.name == "posix":
        _exercise_moved_hook(program, moved)
    moved.rename(offline)
    assert json.loads(program.run("aiteam-app", "adapter", "disconnect", "--host", "cc",
                                  "--root", str(offline), "--json"))["changed"]
    print("Offline profile skipped during update, rollback and repair. Reconnected original removed safely.")
    detached = json.loads(program.run("aiteam-app", "desktop", "uninstall", "--json"))
    assert detached["ok"] and detached["pending"]
    assert program.window(success=False)["reason"] == "setup_required"
    with closing(sqlite3.connect(program.db.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT title FROM tasks WHERE id=?", (task_id,)).fetchone() == ("before-upgrade",)


@pytest.mark.skipif(not PAYLOAD.lower().endswith(".dmg") and not os.environ.get("AITEAM_TEST_DESKTOP_FORMAT"),
                    reason="requires a verified installation medium")
def test_installation_medium_finishes_program_removal_and_can_reinstall(program):
    assert program.window("--install")["ok"]
    offline, moved = _move_profile_offline(program, "codex")
    original = (moved / "hooks.json").read_bytes()
    saved = program.root / "user note.txt"
    saved.write_text("preserve")
    with httpx.Client(base_url=program.url, trust_env=False, timeout=25) as client:
        project = client.post("/api/projects", json={"name": "After reinstall", "root_path": str(program.work)})
        project_id = project.raise_for_status().json()["data"]["id"]
    result = json.loads(program.run("aiteam-app", "desktop", "uninstall", "--installer", "--json", seed=True))
    assert result["ok"] and not result["pending"], result
    assert [item["root"] for item in result["skipped"]] == [str(offline)]
    assert result["removed"] > 100 and not (program.root / "CURRENT").exists(), result
    assert not any(layout.executable(program.root, name).exists() for name in layout.ENTRIES)
    assert program.db.exists() and saved.read_text() == "preserve"
    assert program.window(success=False)["reason"] == "setup_required"
    assert program.window("--install")["ok"]
    assert saved.read_text() == "preserve"
    forget = json.loads(program.run("aiteam-app", "adapter", "forget", "--host", "codex",
                                    "--root", str(offline), "--json"))
    assert forget["changed"] and not offline.exists()
    assert (moved / "hooks.json").read_bytes() == original
    with httpx.Client(base_url=program.url, trust_env=False, timeout=25) as client:
        stored = client.get(f"/api/projects/{project_id}").raise_for_status().json()["data"]
        assert stored["name"] == "After reinstall"
    assert json.loads(program.run("aiteam-app", "service", "stop", "--json"))["paused"]
    print("Verified release removal and reinstall, preserving the database and a user file")


def _temporary_source(program, version):
    import shutil

    from aiteam import __version__

    checkout = program.home / "source copy"
    project = Path(__file__).resolve().parents[2]
    for name in ("src/aiteam", "plugin", "scripts"):
        shutil.copytree(project / name, checkout / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("install.py", "pyproject.toml"):
        shutil.copyfile(project / name, checkout / name)
    if version != __version__:
        # Release candidates can be built from an unstamped checkout. Match that candidate's
        # version in this disposable source installation, including the editable metadata.
        for name, field in (("src/aiteam/__init__.py", "__version__"), ("pyproject.toml", "version")):
            path = checkout / name
            original = path.read_text(encoding="utf-8")
            old = f'{field} = "{__version__}"'
            assert original.count(old) == 1
            path.write_text(original.replace(old, f'{field} = "{version}"'), encoding="utf-8")
    python = Path(sys.executable).resolve()
    probe = subprocess.run([*program.prefix, str(python), "-m", "site", "--user-site"], env=program.env,
                           cwd=program.work, check=True, timeout=20, encoding="utf-8", capture_output=True)
    site = Path(probe.stdout.strip()).resolve()
    assert site.is_relative_to(program.home)
    metadata = site / f"ai_team_os-{version}.dist-info/METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(f"Name: ai-team-os\nVersion: {version}\n")
    (site / "_editable_impl_ai_team_os.pth").write_text(str(checkout / "src") + "\n", encoding="utf-8")
    return checkout, python


def _read_source_health(program, checkout, python, version, previous_pid):
    with httpx.Client(base_url=program.url, timeout=25, trust_env=False) as client:
        response = client.get("/api/health").raise_for_status().json()
    assert response["pid"] != previous_pid and Path(response["db_path"]) == program.db
    assert response["build_id"] == version and response["manager"] == "on_demand"
    assert response["provider"]["kind"] == "source"
    assert Path(response["provider"]["code_root"]) == checkout / "src"
    assert Path(response["provider"]["python"]).samefile(python)
    # A macOS framework Python re-execs its app binary, which is distinct from bin/python3.
    process = psutil.Process(response["pid"])
    assert python.samefile(sys.executable)
    assert Path(process.exe()).samefile(psutil.Process().exe())
    assert Path(process.cwd()) == checkout / "src"
    assert program._owns_process(process)
    _assert_running_record(program, response, process)
    return process.pid


def _switch_to_source(program, checkout, python):
    selection = ("--to", "source", "--root", str(checkout), "--python", str(python))
    result = json.loads(program.run("aiteam-app", "desktop", "switch", *selection, "--json"))
    assert result["ok"] and result["provider"] == "source", result
    return result


def _setup_over_running_source(program):
    seed = layout.selected_version(program.payload)
    version = layout.check_version(seed)["version"]
    checkout, python = _temporary_source(program, version)
    started = json.loads(subprocess.check_output(
        [*program.prefix, str(python), "-B", "-m", "aiteam.cli.app", "service", "start", "--json"],
        cwd=program.work, env=program.env, stdin=subprocess.DEVNULL, timeout=75, text=True, encoding="utf-8",
    ))
    assert started["ok"] and started["started"] and started["state"] == "running", started
    assert started["url"] == program.url and started["provider"]["code_root"] == str(checkout / "src")
    assert not program.root.exists()

    setup = json.loads(program.run("aiteam-app", "desktop", "setup", "--application", str(program.shell),
                                   "--json", seed=True))
    assert setup["ok"] and setup["build_id"] == seed.name, setup
    assert setup["resident"]["reason"] == "different_provider" and not setup["resident"]["registered"], setup
    assert program.window("--resident")["url"] == program.url + "/tasks"
    live_pid = _read_source_health(program, checkout, python, version, None)
    assert live_pid == started["pid"]
    return checkout, python, version, live_pid


def _assert_source_controls_service(program):
    resident = json.loads(program.run("aiteam", "service", "resident", "status", "--json"))
    assert resident["reason"] == "different_provider", resident
    assert not any(resident[key] for key in ("enabled", "registered", "running")), resident


def test_default_setup_reuses_the_source_services_existing_pid(program):
    _setup_over_running_source(program)
    _assert_source_controls_service(program)
    assert json.loads(program.run("aiteam", "service", "stop", "--json"))["paused"]


def test_program_switches_to_the_verified_source_interpreter_and_back(program):
    setup = program.run("aiteam-app", "desktop", "setup", "--no-resident", "--application",
                        str(program.shell), "--json", seed=True)
    assert json.loads(setup)["ok"] and program.window()["ok"]
    original = layout.selected_version(program.root)
    first = _read_health(program, original)
    version = layout.check_version(original)["version"]
    checkout, python = _temporary_source(program, version)
    for host in ("cc", "codex"):
        mode = ["--hooks-only"] if host == "codex" else []
        assert json.loads(program.run("aiteam", "adapter", "connect", "--host", host, "--root",
                                      str(program.home / host), "--json", *mode))["ok"]
    assert len(_switch_to_source(program, checkout, python)["profiles"]) == 2
    source_pid = _read_source_health(program, checkout, python, version, first)
    info = json.loads(program.run("aiteam-app", "adapter", "status", "--json"))
    assert {host["host"]: host["provider"] for host in info["hosts"]} == {"cc": "source", "codex": "source"}
    assert json.loads(program.run("aiteam-app", "desktop", "switch", "--to", "package", "--json"))["ok"]
    _read_health(program, original, source_pid)
    _assert_resident_off(program)
    _check_connections(program, original)
    assert json.loads(program.run("aiteam-app", "service", "stop", "--json"))["paused"]
    print("Verified a source and package round trip with two profiles at the original address")


@pytest.mark.skipif(os.name == "nt", reason="Windows Task Scheduler controls a process tree, not a POSIX child")
def test_first_switch_to_package_starts_resident_and_switching_away_withdraws_it(program):
    checkout, python, version, source_pid = _setup_over_running_source(program)
    _run_resident_probe(program, "switch", checkout, python)
    _read_source_health(program, checkout, python, version, source_pid)
    _assert_source_controls_service(program)
    assert json.loads(program.run("aiteam", "service", "stop", "--json"))["paused"]
