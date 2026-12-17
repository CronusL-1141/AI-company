"""Print connection headers once, using the native MCP helper's working directory.

Run this file directly with system Python. The default mode only checks an
existing API; an explicit runtime-script enables on-demand service startup.
The helper imports no OS server, MCP framework, database or model client.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.request
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit

_DATABASE_HEADER = "X-Aiteam-Database"
# A copied helper can run with -I -S. Its wire constants are checked against
# the installed client in test_mcp_http_headers, without importing a project.
_CONTRACT_HEADER = "X-AITeam-Contract"
_CONTRACT = "8"


class _IncompatibleError(Exception):
    """The server answered, so starting another service would not help."""

    def __init__(self, hint: str, *, update_client: bool = False) -> None:
        super().__init__(hint)
        self.update_client = update_client


class FixedAddress(urllib.request.HTTPRedirectHandler):
    """Probe the listener that will actually receive the MCP connection."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def connection_headers(database: str = "") -> dict[str, str]:
    """Scope the host's requests to the same project and verified local service."""
    headers = {"X-Aiteam-Project-Dir": quote(os.getcwd(), safe="/:.-_\\")}
    if database:
        headers[_CONTRACT_HEADER] = _CONTRACT
        headers[_DATABASE_HEADER] = quote(database, safe="")
    return headers


def supports_project_context(readiness: object) -> bool:
    return (isinstance(readiness, dict) and readiness.get("status") == "ok"
            and readiness.get("transport") == "streamable-http"
            and readiness.get("project_context") == "connection-cwd-v1")


def _source_root() -> Path | None:
    entry = Path(__file__).resolve()
    if entry.parts[-4:] == ("src", "aiteam", "mcp", "http_headers.py"):
        return entry.parents[2]
    return None


def _selected_db_path() -> Path | None:
    if override := os.environ.get("AITEAM_DB_PATH"):
        return Path(override).expanduser()
    if __name__ == "__main__" and _source_root() is None:
        # A copied helper without a runtime script cannot infer its installation.
        return None
    from aiteam.database_path import default_db_path

    return default_db_path()


def _same_database(expected: Path, actual: str) -> bool:
    candidate = Path(actual)
    if not candidate.is_absolute():
        return False
    return (expected.resolve() == candidate.resolve()
            or (expected.exists() and candidate.exists() and expected.samefile(candidate)))


def _ready(url: str, deadline: float, database: str = "") -> str:
    """Verify this helper's contract, using the runtime's verified database when supplied."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), FixedAddress())

        def read(path: str, database: str = ""):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            request = urllib.request.Request(url + path)
            request.add_unredirected_header(_CONTRACT_HEADER, _CONTRACT)
            if database:
                request.add_unredirected_header(_DATABASE_HEADER, quote(database, safe=""))
            with opener.open(request, timeout=min(2, remaining)) as response:
                return json.loads(response.read(64 * 1024))

        if not database:
            expected = _selected_db_path()
            if expected is None:
                print("无法确定 HTTP MCP 应连接的数据库，请设置 AITEAM_DB_PATH。", file=sys.stderr)
                return ""
            health = read("/api/health")
            actual = health.get("db_path") if isinstance(health, dict) and health.get("status") == "ok" else None
            if not isinstance(actual, str) or not _same_database(expected, actual):
                print(f"HTTP MCP 数据库核验失败，当前指定的是 {expected.resolve()}。", file=sys.stderr)
                return ""
            database = actual
        return database if supports_project_context(read("/api/mcp/http-readiness", database)) else ""
    except HTTPError as exc:
        with exc:
            if exc.code == 426:
                try:
                    answer = json.loads(exc.read(64 * 1024))
                except (ValueError, OSError, HTTPException):
                    answer = None
                refusal = isinstance(answer, dict) and answer.get("error") == "contract_mismatch"
                hint = answer.get("detail") if refusal else None
                if not isinstance(hint, str) or not hint.strip():
                    hint = "本机服务拒绝了当前接口，请检查客户端和服务安装。"
                raise _IncompatibleError(hint, update_client=refusal and answer.get("update") == "client") from exc
        return ""
    except (ImportError, OSError, ValueError, RuntimeError, HTTPException):
        return ""


def _helper_update(script: Path | None) -> str:
    path = Path(__file__).resolve()
    installed = path.parts[-2:] == ("bin", "aiteam-http-headers.py")
    home = path.parent.parent
    if installed and (home / "config.toml").is_file() and script and script.is_absolute() and (
        script.parts[-2:] == ("scripts", "codex_runtime.py")
    ):
        adapter = script.with_name("codex_adapter.py")
        if adapter.is_file():
            command = shlex.join([sys.executable, str(adapter), "update", "--codex-home", str(home),
                                  "--no-migrate-data"])
            return (f"当前 Codex 的 HTTP MCP helper 位于 {path}。请先更新源码目录 {adapter.parent.parent}，"
                    f"再运行 {command} 并重新连接。")
    return f"请更新当前 Codex 配置使用的 HTTP MCP helper（{path}），再重新连接。"


def mcp_installation_error(interpreter: str | Path, cwd: Path, env: dict[str, str], *, timeout: float = 15) -> str:
    """Check HTTP MCP support in the selected interpreter before launching the service."""
    command = [str(interpreter), "-c", "from aiteam.mcp.server import mcp; "
               "mcp.http_app(transport='streamable-http', path='/')"]
    try:
        probe = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=timeout)
        if not probe.returncode:
            return ""
        detail = f"退出码 {probe.returncode}"
    except subprocess.TimeoutExpired:
        detail = "超时"
    except OSError as error:
        detail = str(error)
    return (f"HTTP MCP 依赖/配置预检失败（{detail}），未启动 API。"
            "请检查所选系统 Python 的项目依赖和 FastMCP 环境配置。")


def _ensure_runtime(script: Path, directory: Path, url: str, deadline: float) -> str:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        print("OS runtime 启动预算已耗尽。", file=sys.stderr)
        return ""
    command = [sys.executable, str(script), "ensure", "--api-url", url, "--runtime-dir", str(directory),
               "--timeout", str(remaining)]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=remaining)
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"OS runtime 启动失败（{type(error).__name__}），请检查服务或运行 aiteam service restart。",
              file=sys.stderr)
        return ""
    if result.stderr:
        print(result.stderr.strip(), file=sys.stderr)
    if result.returncode:
        return ""
    try:
        payload = json.loads(result.stdout)
        actual = payload["db_path"]
        if isinstance(actual, str) and Path(actual).is_absolute():
            return actual
    except (ValueError, TypeError, KeyError):
        pass
    print("OS runtime 未返回已核验的数据库，请更新 Codex 安装配置。", file=sys.stderr)
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Emit project headers for one native HTTP MCP connection")
    parser.add_argument("--api-url", required=True, help="Already running local AI Team OS API base URL")
    parser.add_argument("--runtime-script", type=Path, help="Explicit opt-in to on-demand runtime startup")
    parser.add_argument("--runtime-dir", type=Path)
    parser.add_argument("--timeout", type=float, default=40, help="Total connection budget in seconds")
    # A running Codex parent can retain its original MCP command and pass it to
    # newly spawned children after files on disk have been upgraded. Accept the
    # retired experimental argument as a no-op; never start a proxy or pass it on.
    parser.add_argument("--proxy-state-dir", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        parsed = urlsplit(args.api_url)
        valid = (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
                 and parsed.username is None and parsed.password is None and not parsed.query
                 and not parsed.fragment and parsed.path in {"", "/"} and parsed.port != 0)
    except ValueError:
        valid = False
    if not valid:
        print("AI Team OS HTTP MCP requires a local HTTP API base URL.", file=sys.stderr)
        return 1
    if not 0 < args.timeout <= 60:
        print("timeout 必须大于 0 秒且不超过 60 秒。", file=sys.stderr)
        return 1
    deadline = time.monotonic() + args.timeout
    url = args.api_url.rstrip("/")
    script = args.runtime_script
    runtime = script and script.is_absolute() and script.is_file() and args.runtime_dir is not None
    try:
        if runtime:
            verified_db = _ensure_runtime(script, args.runtime_dir, url, deadline)
            if not verified_db:
                return 1
            # A copied helper can outlive an update of the source runtime.
            database = _ready(url, deadline, verified_db)
            if not database:
                print("HTTP MCP 未能核验当前连接，请检查运行中的服务后重试。", file=sys.stderr)
                return 1
        else:
            database = _ready(url, deadline)
    except _IncompatibleError as exc:
        print(str(exc), file=sys.stderr)
        if exc.update_client:
            print(_helper_update(script), file=sys.stderr)
        return 1
    if not database:
        if script:
            print("OS runtime 安装路径失效或缺少 runtime-dir，请修复 Codex 安装配置。", file=sys.stderr)
        command = shlex.join([
            sys.executable, "scripts/codex_adapter.py", "start", "--api-url", url,
        ])
        print("AI Team OS HTTP API is not ready or lacks project-context support. "
              f"From the AI Team OS repository, start the service before reconnecting:\n{command}", file=sys.stderr)
        return 1
    print(json.dumps(connection_headers(database), ensure_ascii=True))
    return 0


if __name__ == "__main__":
    if source := _source_root():
        sys.path.insert(0, str(source))
    raise SystemExit(main())
