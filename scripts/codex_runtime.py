#!/usr/bin/env python3
"""Explicit on-demand OS runtime, independent of the invoking Codex terminal."""
from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time
import tomllib
import types
import urllib.request
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import psutil

ROOT = Path(__file__).resolve().parent.parent


def _load_tree_module(relative: str, name: str) -> types.ModuleType:
    """A standard-library module from this script's own tree, not from an installed aiteam.

    The interpreter's installed aiteam may be another checkout or version; what a
    launched API must not inherit, and where the homes are, is decided by the tree
    the script belongs to. Compiled from source, so loading it leaves no
    __pycache__ in the tree.
    """
    path = ROOT / relative
    module = types.ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    return module


def _load_session_env() -> types.ModuleType:
    return _load_tree_module("src/aiteam/session_env.py", "aiteam_session_env")


scrub_session_env = _load_session_env().scrub_session_env
# The path section shared with every hook (CODEX_HOME blank means unset, I30).
_paths = _load_tree_module("src/aiteam/hooks/hook_core.py", "aiteam_runtime_hook_core")
# Every write and delete under the Codex home or the runtime folder goes through this:
# the managed root may be a link, nothing at or under a link below it is touched.
_managed = _load_tree_module("src/aiteam/hooks/managed_paths.py", "aiteam_runtime_managed_paths")
# The one clock (I11), as the adapter stamps its backups.
_clock = _load_tree_module("src/aiteam/clock.py", "aiteam_runtime_clock")
_orca = _load_tree_module("scripts/codex_orca.py", "aiteam_codex_orca").Mirrors(_managed)

RUNTIME_FILES = ("runtime.lock", "api.json", "api.log")
_BATCH = "MCP helper 与所选配置是一个事务"


class Pinned(NamedTuple):
    """A physical path and the physical managed root it is written under, the root resolved once.

    Every write and delete goes through managed_paths under ``root``, so a level below
    it that turned into a link after it was judged is refused at the write too.
    """

    root: Path
    path: Path

    def __truediv__(self, name: str) -> Pinned:
        return Pinned(self.root, self.path / name)


def source_fingerprint(root: Path = ROOT) -> str:
    """Identify the Python source snapshot; never inspect credentials or DB data."""
    source = root / "src" / "aiteam"
    if not (source / "api" / "app.py").is_file():
        raise ValueError("OS 源码路径缺失，无法核对运行版本")
    digest = hashlib.sha256()
    for path in sorted(source.rglob("*.py")):
        digest.update(path.relative_to(source).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def runtime_status(runtime: Pinned, url: str) -> dict:
    record = runtime / "api.json"
    process = owned(record, strict=False)
    changed = None
    if process:
        previous = (_load(record) or {}).get("source_fingerprint")
        if previous:
            changed = previous != source_fingerprint()
    return {"api_ready": ready(url), "api_owned": bool(process),
            "source_changed": changed, "restart_required": changed}


def local_url(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in {"", "/"} or not parsed.port):
        raise ValueError("API 地址必须为显式端口的本机 HTTP 根地址")
    return value.rstrip("/")


def _absolute(path: Path) -> Path:
    if ".." in path.parts:
        raise ValueError(f"路径不允许包含上级路径 ..: {path}")
    return path.absolute()


def _pin(root: Path, missing: str) -> Path:
    """The folder ``root`` resolves to, once: a root that is a link is where the user keeps it."""
    physical = _managed.physical_root(root)
    if physical is None:
        raise ValueError(f"{missing}: {root}")
    return Path(physical[0])


def _refusal(path: Path, link: Path) -> str:
    """How a path at or under the user's link is named; the Codex adapter's wording (its ``_refusal``)."""
    return f"在符号链接处或其下（用户自己的安排，{_managed.describe_link(link)}），OS 不往里写也不删: {path}"


def _make_root(root: Path, folder: Path) -> None:
    """Create the managed root when nothing is there; one that is a link (dangling too) is left as it is."""
    if root != folder:
        _managed.make_root(root)
    elif _managed.inspect(folder.parent, folder).kind == "absent":
        _managed.make_dir(folder.parent, folder, mode=0o700)


def directory(path: Path, home: Path, *, create: bool = False) -> Pinned:
    """The runtime folder, judged and pinned (docs/atomic-install-design.md D9).

    Its managed root is the Codex home when the folder is inside it, else the folder
    itself (the user's explicit choice). That root may be a link: it is resolved once
    here, and the lock, the process record and the log are then read and written in
    that physical folder. A link at a level below the root, down to the folder and those
    files, is refused, naming the level and where it points.
    """
    path, home = _absolute(path), _absolute(home)
    logical = home if path.is_relative_to(home) else path
    if create:
        _make_root(logical, path)
    root = _pin(logical, "运行目录不存在")
    folder = Pinned(root, root / path.relative_to(logical))
    for target in (folder, *(folder / name for name in RUNTIME_FILES)):
        link = _managed.inspect(root, target.path).link
        if link is not None:
            named = logical / target.path.relative_to(root)
            raise ValueError(f"运行目录{_refusal(named, logical / link.relative_to(root))}")
    if create:
        _managed.make_dir(root, folder.path, mode=0o700)
    if not folder.path.is_dir():
        raise ValueError(f"运行目录不存在: {path}")
    return folder


@contextlib.contextmanager
def lock(runtime: Pinned, deadline: float):
    import fcntl

    with _managed.open_append(runtime.root, runtime.path / "runtime.lock") as stream:
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("启动锁等待超时") from None
                time.sleep(.05)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def save(record: Pinned, data: dict) -> None:
    """Atomically write a process record, private to its owner."""
    _managed.write_bytes(record.root, record.path, json.dumps(data).encode(), mode=0o600)


def _load(record: Pinned) -> dict | None:
    """A process record's content; None when there is none."""
    try:
        return json.loads(record.path.read_text())
    except FileNotFoundError:
        return None


def ready(url: str) -> bool:
    try:
        handlers = [urllib.request.ProxyHandler({})]
        opener = urllib.request.build_opener(*handlers)
        with opener.open(url + "/api/mcp/http-readiness", timeout=1) as response:
            data = json.load(response)
        return (data.get("status") == "ok" and data.get("transport") == "streamable-http"
                and data.get("project_context") == "connection-cwd-v1")
    except (OSError, ValueError):
        return False


def identity(pid: int, target: str) -> dict:
    process = psutil.Process(pid)
    return {"pid": pid, "created": process.create_time(), "command": process.cmdline(),
            "uid": process.uids().real, "target": target}


def owned(record: Pinned, *, strict: bool = True) -> psutil.Process | None:
    data = _load(record)
    if data is None:
        return None
    try:
        process = psutil.Process(data["pid"])
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
        if (process.pid == os.getpid() or process.uids().real != os.getuid()
                or process.uids().real != data["uid"]
                or process.create_time() != data["created"]
                or process.cmdline() not in [data["command"], data.get("launch_command")]):
            if not strict:
                return None  # Stale PID reuse cannot authorize signals or block a fresh bind.
            raise RuntimeError(f"进程身份不匹配，拒绝接管或停止: {record.path.name}")
        return process
    except psutil.NoSuchProcess:
        return None


def stop_owned(record: Pinned) -> None:
    process = owned(record)
    if process:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except psutil.TimeoutExpired:
            raise RuntimeError(f"所属进程未正常退出，未强杀: {process.pid}") from None
    _managed.unlink(record.root, record.path, missing_ok=True)


def wait_ready(process: subprocess.Popen, url: str, deadline: float) -> None:
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"启动进程退出，code={process.returncode}")
        if ready(url):
            return
        time.sleep(.05)
    raise RuntimeError("服务启动超过预算")


def spawn(command: list[str], env: dict, runtime: Pinned, kind: str, target: str,
          deadline: float, *, pass_fds: tuple[int, ...] = ()) -> None:
    if time.monotonic() >= deadline:
        raise RuntimeError("启动预算已耗尽，未创建新进程")
    record = runtime / f"{kind}.json"
    # The final PID registers itself before exec. Killing the invoking helper
    # cannot strand a live service between Popen and parent-side bookkeeping.
    launch = [sys.executable, str(Path(__file__).resolve()), "_child", str(record.path), target,
              json.dumps(command), json.dumps(pass_fds)]
    with _managed.open_append(runtime.root, runtime.path / f"{kind}.log", binary=True) as log:
        process = subprocess.Popen(launch, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=log, start_new_session=True,
                                   close_fds=True, pass_fds=pass_fds)
    try:
        wait_ready(process, target, deadline)
    except Exception:
        # Only this exact Popen child may be cleaned up; never a port occupant.
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                raise RuntimeError(f"启动失败且所属进程未退出；检查 {record.path}") from None
        _managed.unlink(record.root, record.path, missing_ok=True)
        raise


def child_main() -> int:
    path, target = Path(sys.argv[2]), sys.argv[3]
    # The launcher judged the folder and handed over the record's physical path:
    # the child writes that one file, so only the file itself is judged here.
    record = Pinned(path.parent, path)
    command, descriptors = json.loads(sys.argv[4]), json.loads(sys.argv[5])
    data = identity(os.getpid(), target)
    data["source_fingerprint"] = source_fingerprint()
    data["launch_command"] = data["command"]
    data["command"] = list(command)
    if command[0] == sys.executable:
        # macOS framework Python rewrites argv[0] to its app executable.
        data["command"][0] = data["launch_command"][0]
    save(record, data)
    for descriptor in descriptors:
        os.set_inheritable(descriptor, True)
    os.execve(command[0], command, os.environ)
    return 0


def ensure_api(runtime: Pinned, url: str, deadline: float) -> str:
    record = runtime / "api.json"
    if ready(url):
        return "owned" if owned(record, strict=False) else "reused"
    process = owned(record, strict=False)
    if process:
        # The prior helper may have been interrupted after recording the PID.
        while time.monotonic() < deadline and process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
            if ready(url):
                return "owned"
            time.sleep(.05)
        if owned(record, strict=False):
            raise RuntimeError("已登记的 API 仍在运行但未就绪；保留实例，请检查 api.log")
    if not (ROOT / "src/aiteam/api/app.py").is_file():
        raise ValueError("OS 源码路径缺失，请更新 Codex runtime 安装路径")
    parsed = urlsplit(url)
    family = socket.AF_INET6 if parsed.hostname == "::1" else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((parsed.hostname, parsed.port))
            listener.listen(socket.SOMAXCONN)
        except OSError as error:
            raise RuntimeError("API 端口已被占用且未通过就绪检查；未停止现有进程") from error
        # The API must not carry the invoking session's inbox token or identity.
        env = scrub_session_env(dict(os.environ, PYTHONPATH=str(ROOT / "src"), AITEAM_API_URL=url,
                                     FASTMCP_CHECK_FOR_UPDATES="off"))
        command = [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--factory",
                   "--fd", str(listener.fileno()), "--log-level", "warning", "--no-access-log",
                   "--timeout-graceful-shutdown", "5"]
        spawn(command, env=env, runtime=runtime, kind="api", target=url, deadline=deadline,
              pass_fds=(listener.fileno(),))
    return "started"


def _opt_in(path: Path, text: str, url: str, helper_command: str) -> tuple[str, str]:
    """(``text`` with the OS server's helper command and startup budget set, those settings as lines).

    Only the [mcp_servers.ai-team-os] table may change; anything else, or a shape this
    cannot edit safely, stops the batch. The lines are what a user sets by hand in a
    configuration the runtime does not write (one at or under their link).
    """
    before = tomllib.loads(text)
    server = before.get("mcp_servers", {}).get("ai-team-os", {})
    if local_url(server.get("url", "").rstrip("/").removesuffix("/mcp")) != url:
        raise ValueError(f"MCP URL 与目标 API 不符，未改动: {path}")
    if "startup_timeout_ms" in server:
        raise ValueError("请先明确迁移旧 startup_timeout_ms，避免产生两个启动预算")
    values = {"http_headers_helper": helper_command,
              "startup_timeout_sec": max(45, server.get("startup_timeout_sec", 0))}
    match = re.search(r"(?m)^\[mcp_servers\.ai-team-os\][ \t]*(?:#.*)?\r?\n", text)
    if not match:
        raise ValueError("仅支持独立 [mcp_servers.ai-team-os] 表；其它 TOML 形态需人工核对")
    end_match = re.search(r"(?m)^\[", text[match.end():])
    end = match.end() + end_match.start() if end_match else len(text)
    block = text[match.end():end]
    lines = {key: f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in values.items()}
    for key, line in lines.items():
        pattern = rf"(?m)^{key}[ \t]*=.*$"
        if re.search(pattern, block):
            block = re.sub(pattern, lambda _, line=line: line, block)
        else:
            block = block.rstrip() + "\n" + line + "\n\n"
    rendered = text[:match.end()] + block + text[end:]
    expected = copy.deepcopy(before)
    expected["mcp_servers"]["ai-team-os"].update(values)
    if tomllib.loads(rendered) != expected:
        raise ValueError("配置变更超出允许字段，已中止")
    return rendered, "\n".join(lines.values())


def _read(root: Path, target: Path, path: Path) -> Any:
    """What is at ``target`` now (``managed_paths.inspect``; a read follows a link).

    One that cannot be read or is not a file stops the batch, named as ``path``.
    """
    seen = _managed.inspect(root, target, follow=True)
    if seen.kind in ("unknown", "other"):
        raise ValueError(f"{_BATCH}，其中 {path} 读不出或不是普通文件；整批未写入")
    return seen


def _restore(root: Path, originals: dict[Path, bytes | None], error: BaseException) -> None:
    """Put back each file a failed batch wrote (its bytes before, None when it was absent).

    One that cannot be put back (an I/O error, or now at or under a link) does not stop
    the others; it is noted on ``error`` and printed.
    """
    for target, content in originals.items():
        try:
            if content is None:
                _managed.unlink(root, target, missing_ok=True)
            else:
                _managed.write_bytes(root, target, content)
        except OSError as exc:
            note = f"回滚未能恢复 {target}: {exc}"
            error.add_note(note)
            print(note, file=sys.stderr)


def _require_direct_config(home: Path, configs: list[Path]) -> None:
    default = Path(_paths.CODEX_DEFAULT_HOME).expanduser()
    _orca.require_direct_home(home, default)
    for config in configs:
        _orca.require_direct_home(config.absolute().parent, default)


def configure(home: Path, configs: list[Path], runtime: Path, url: str) -> dict:
    """Opt in selected existing Codex configurations, preserving unrelated settings.

    One batch under the Codex home, which may be a link (resolved once). Every file is
    read through managed_paths, following a link; the ones that change are written only
    when none of them is at or under a link below the home (a write never follows one).
    Else nothing is written, and the error names the link and, for a configuration, the
    settings to make there by hand. Each changed file is backed up next to itself first,
    and a failed write puts back what the batch had written.
    """
    home = _absolute(home)
    _require_direct_config(home, configs)
    root = _pin(home, "Codex home 不存在")

    def at(path: Path) -> Path:
        return root / path.relative_to(home)

    helper = home / "bin/aiteam-http-headers.py"
    command = shlex.join([sys.executable, str(helper), "--api-url", url, "--runtime-script",
                          str(Path(__file__).resolve()), "--runtime-dir", str(runtime)])
    wanted = {helper: (ROOT / "src/aiteam/mcp/http_headers.py").read_bytes()}
    seen = {helper: _read(root, at(helper), helper)}
    by_hand = {helper: "请把它换回普通文件，或手动同步后重新运行"}
    for path in map(_absolute, configs or [home / "config.toml"]):
        if not path.is_relative_to(home):
            raise ValueError(f"仅修改所选 Codex home 内的配置: {path}")
        seen[path] = _read(root, at(path), path)
        if not seen[path].present:
            raise ValueError(f"所选配置不存在: {path}")
        rendered, settings = _opt_in(path, seen[path].data.decode(), url, command)
        wanted[path] = rendered.encode()
        by_hand[path] = ("要用这次的配置，请在链接指向的文件的 [mcp_servers.ai-team-os] 表里"
                         f"手动设置下面这些键，再重新运行：\n{settings}")
    before = {path: state.data if state.present else None for path, state in seen.items()}
    changes = {path: content for path, content in wanted.items() if before[path] != content}
    for path in changes:
        if (link := seen[path].link) is not None:
            raise ValueError(f"{_BATCH}，要写的{path.name}{_refusal(path, home / link.relative_to(root))}；"
                             f"整批未写入。{by_hand[path]}")
    suffix = _clock.utc_now().strftime(".bak-aiteam-%Y%m%dT%H%M%S%fZ")
    backups = [_managed.backup(root, at(path), suffix) for path in changes if before[path] is not None]
    written: dict[Path, bytes | None] = {}
    try:
        for path, content in changes.items():
            _managed.write_bytes(root, at(path), content)
            written[at(path)] = before[path]
    except BaseException as error:
        _restore(root, written, error)
        raise
    return {"backups": [str(home / backup.relative_to(root)) for backup in backups],
            "configs": sum(path != helper for path in changes), "helper": str(helper)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["configure", "ensure", "status", "stop"])
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--runtime-dir", type=Path, required=True)
    parser.add_argument("--codex-home", type=Path, default=_paths.codex_home())
    parser.add_argument("--config-file", type=Path, action="append", default=[])
    parser.add_argument("--timeout", type=float, default=25)
    args = parser.parse_args()
    try:
        if os.name != "posix":
            raise ValueError("本运行模式暂只支持 POSIX")
        if not 1 <= args.timeout <= 60:
            raise ValueError("timeout 必须为 1..60 秒")
        url = local_url(args.api_url)
        home = args.codex_home
        default = Path(_paths.CODEX_DEFAULT_HOME).expanduser()
        if args.command == "configure":
            _require_direct_config(home, args.config_file)
        elif _orca.managed_path(home) and args.runtime_dir.absolute().is_relative_to(default):
            # Orca mirrors the default helper command, including its runtime path.
            # Judge links below the default home just as a default Codex session would.
            home = default
        runtime = directory(args.runtime_dir, home, create=args.command in {"ensure", "configure"})
        deadline = time.monotonic() + args.timeout
        with lock(runtime, deadline):
            record = _load(runtime / "api.json")
            if record is not None and record.get("target") != url:
                raise ValueError("运行目录已绑定不同 API 地址，拒绝改用或停止")
            if args.command == "configure":
                result = configure(args.codex_home, args.config_file, args.runtime_dir.absolute(), url)
            elif args.command == "stop":
                stop_owned(runtime / "api.json")
                result = {"status": "stopped", "scope": "owned-processes-only"}
            elif args.command == "status":
                result = runtime_status(runtime, url)
            else:
                result = {"api": ensure_api(runtime, url, deadline)}
            print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, RuntimeError, KeyError, psutil.Error) as error:
        print(f"OS runtime: {error}\n日志目录: {args.runtime_dir}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(child_main() if len(sys.argv) > 1 and sys.argv[1] == "_child" else main())
