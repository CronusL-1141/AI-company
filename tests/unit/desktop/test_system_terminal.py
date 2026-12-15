"""System terminal contracts exercised without creating native processes or connections."""

from __future__ import annotations

import ctypes
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from aiteam.api.session_launch import system_terminal
from aiteam.paths import api_url_for
from aiteam.session_env import is_session_env_name

LAUNCH_ID = "8197d536-4b4d-48a1-977c-6cc605be1184"


@pytest.fixture
def terminal_environment(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("test reached a real process or network boundary")

    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    for key in tuple(os.environ):
        if is_session_env_name(key) or key.startswith(("AITEAM_", "XDG_")) or key in {
            "DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY",
        }:
            monkeypatch.delenv(key)
    for key in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "AITEAM_DATA_DIR",
                "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        path = tmp_path / key
        path.mkdir()
        monkeypatch.setenv(key, str(path))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "isolated.db"))
    monkeypatch.setenv("AITEAM_API_URL", api_url_for(port))
    monkeypatch.setattr(subprocess, "Popen", unexpected)
    monkeypatch.setattr(subprocess, "run", unexpected)

    def select(platform: str):
        monkeypatch.setattr(system_terminal, "sys", SimpleNamespace(platform=platform))

    return select


@pytest.mark.parametrize("entry, launch_id", [
    pytest.param("relative-aiteam-host", LAUNCH_ID, id="relative"),
    pytest.param("/test/bad\0path", LAUNCH_ID, id="nul"),
    pytest.param("/test/aiteam-host", LAUNCH_ID.upper(), id="noncanonical"),
    pytest.param("/test/aiteam-host", LAUNCH_ID + " secret prompt", id="payload"),
])
async def test_invalid_input_never_reaches_a_platform(terminal_environment, monkeypatch, entry, launch_id):
    def no_lookup(*args, **kwargs):
        pytest.fail("input reached platform lookup")

    terminal_environment("linux")
    monkeypatch.setattr(system_terminal, "_adapter", no_lookup)
    assert await system_terminal.dispatch(
        Path(entry), launch_id, focus=False, deadline=time.monotonic() + 10,
    ) == "unavailable"


async def test_unsupported_system_has_no_automatic_terminal(terminal_environment, tmp_path):
    terminal_environment("darwin")
    assert not await system_terminal.available()
    assert await system_terminal.dispatch(
        tmp_path / "aiteam-host", LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == "unavailable"


@pytest.fixture
def linux_terminal(terminal_environment, monkeypatch, tmp_path):
    from aiteam.api.session_launch import system_terminal_linux as linux

    terminal_environment("linux")
    fake = SimpleNamespace(
        manager={}, addresses=set(), programs={}, calls=[], creations=[], result=0,
        xdg_id="org.gnome.Terminal.desktop",
    )

    def install(*names: str):
        for name in names:
            path = tmp_path / "bin" / name
            path.write_text('#!/bin/sh\ncase "$1" in --print-id) ;; esac\n', encoding="utf-8")
            fake.programs[name] = str(path)

    def which(name, *, path):
        assert path and all(os.path.isabs(entry) for entry in path.split(os.pathsep))
        return fake.programs.get(name)

    def run(argv, *, env, stdin, stdout, stderr, timeout, check):
        assert isinstance(argv, tuple)
        assert 0 < timeout <= 20
        assert stdin == stderr == subprocess.DEVNULL
        assert check is False
        assert "CODEX_THREAD_ID" not in env and "CLAUDE_CODE_MESSAGING_TOKEN" not in env
        assert "AITEAM_DB_PATH" not in env and "CLAUDE_CONFIG_DIR" not in env
        name = Path(argv[0]).name
        fake.calls.append(name)
        if name == "busctl":
            assert argv[1:] == ("--user", "--json=short", "get-property",
                                "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                                "org.freedesktop.systemd1.Manager", "Environment")
            assert stdout == subprocess.PIPE
            if fake.manager is None:
                return subprocess.CompletedProcess(argv, 1, stdout=b"")
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({
                "type": "as", "data": [f"{key}={value}" for key, value in fake.manager.items()],
            }).encode())
        if name == "xdg-terminal-exec":
            assert argv[1:] == ("--print-id",)
            assert stdout == subprocess.PIPE
            return subprocess.CompletedProcess(argv, 0, stdout=fake.xdg_id.encode())
        if name in ("xdpyinfo", "wayland-info"):
            assert len(argv) == 1 and stdout == subprocess.PIPE and timeout <= 3
            if name == "xdpyinfo":
                address = "/tmp/.X11-unix/X" + env["DISPLAY"].split(":")[1].split(".")[0]
            else:
                address = str(Path(env.get("XDG_RUNTIME_DIR", "")) / env["WAYLAND_DISPLAY"])
            return subprocess.CompletedProcess(argv, int(address not in fake.addresses), stdout=b"display")
        assert name == "systemd-run" and stdout == subprocess.DEVNULL
        assert argv[1:7] == ("--user", "--collect", "--service-type=exec",
                             f"--unit=aiteam-terminal-{LAUNCH_ID}", "--", fake.programs["env"])
        assert argv[7:9] == ("-i", "--")
        fake.creations.append(argv[9:])
        if isinstance(fake.result, BaseException):
            raise fake.result
        return subprocess.CompletedProcess(argv, fake.result)

    fake.install = install
    install("busctl", "systemd-run", "env", "xdpyinfo", "wayland-info")
    monkeypatch.setattr(linux.shutil, "which", which)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(linux.tempfile, "tempdir", str(tmp_path / "TMPDIR"))
    return fake


@pytest.mark.parametrize(("client", "display"), [("xdpyinfo", "DISPLAY"), ("wayland-info", "WAYLAND_DISPLAY")])
async def test_linux_requires_display_protocol_confirmation(linux_terminal, client, display, tmp_path):
    fake = linux_terminal
    fake.install("gnome-terminal")
    fake.manager[display] = ":7" if display == "DISPLAY" else str(tmp_path / "wayland-7")
    assert not await system_terminal.available()
    assert client in fake.calls
    fake.addresses.add("/tmp/.X11-unix/X7" if display == "DISPLAY" else fake.manager[display])
    assert await system_terminal.available()
    assert not fake.creations
    fake.programs.pop(client)
    assert await system_terminal.dispatch(
        tmp_path / "aiteam-host", LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == "unavailable"
    assert not fake.creations


_TERMINALS = [
    ("xdg-terminal-exec", ("--",)),
    ("x-terminal-emulator", ("-e",)),
    ("gnome-terminal", ("--window", "--")),
    ("konsole", ("--separate", "-e")),
    ("xfce4-terminal", ("--window", "--execute")),
    ("ptyxis", ("--new-window", "--")),
    ("xterm", ("-e",)),
]


@pytest.mark.parametrize(("name", "flags"), _TERMINALS)
async def test_linux_preserves_priority_and_literal_argument_boundaries(linux_terminal, tmp_path, name, flags):
    fake = linux_terminal
    order = [terminal for terminal, _ in _TERMINALS]
    fake.install(*order[order.index(name):])
    fake.manager = {
        "DISPLAY": ":7", "XAUTHORITY": "/home/路径 $HOME/authority",
        "CLAUDE_CODE_MESSAGING_TOKEN": "identity of unrelated session",
        "PATH": str(tmp_path / "manager-bin"),
    }
    fake.addresses.add("/tmp/.X11-unix/X7")
    entry = tmp_path / "用户 $HOME" / "aiteam-host"

    assert await system_terminal.available()
    assert not fake.creations
    assert await system_terminal.dispatch(
        entry, LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == "sent"
    assert len(fake.creations) == 1
    command = fake.creations[0]
    assert command[-(len(flags) + 4):] == (
        fake.programs[name], *flags, str(entry).replace("$", "$$"), "open-session", LAUNCH_ID,
    )
    assert "DISPLAY=:7" in command
    assert "XAUTHORITY=/home/路径 $$HOME/authority" in command
    assert not any("unrelated session" in arg or "AITEAM_DB_PATH=" in arg for arg in command)
    assert next(arg for arg in command if arg.startswith("PATH=")).startswith(f"PATH={tmp_path / 'manager-bin'}")


async def test_linux_late_graphical_login_and_api_display_fallback(linux_terminal, tmp_path, monkeypatch):
    fake = linux_terminal
    fake.install("x-terminal-emulator", "xterm")
    entry = tmp_path / "aiteam-host"

    assert not await system_terminal.available()
    assert not fake.creations
    assert await system_terminal.dispatch(
        entry, LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == "unavailable"
    assert not fake.creations

    fake.manager["WAYLAND_DISPLAY"] = str(tmp_path / "wayland-7")
    fake.addresses.add(str(tmp_path / "wayland-7"))
    monkeypatch.setenv("DISPLAY", ":7")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/fake/api-bus")
    fake.manager["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/fake/manager-bus"
    monkeypatch.setenv("XAUTHORITY", "/fake/api x authority")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "original private identity")
    fake.addresses.add("/tmp/.X11-unix/X7")
    assert await system_terminal.dispatch(
        entry, LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == "sent"
    assert f"WAYLAND_DISPLAY={tmp_path}/wayland-7" in fake.creations[0]
    assert "DISPLAY=:7" not in fake.creations[0]
    assert "DBUS_SESSION_BUS_ADDRESS=unix:path=/fake/manager-bus" in fake.creations[0]

    fake.manager.pop("WAYLAND_DISPLAY")
    assert await system_terminal.dispatch(
        entry, LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == "sent"
    assert "DISPLAY=:7" in fake.creations[1]
    assert "DBUS_SESSION_BUS_ADDRESS=unix:path=/fake/api-bus" in fake.creations[1]
    assert "XAUTHORITY=/fake/api x authority" in fake.creations[1]
    assert all("original private identity" not in arg for arg in fake.creations[1])


@pytest.mark.parametrize("condition", ["manager-unreachable", "runner-missing", "xterm-without-x11", "stale-x11"])
async def test_linux_does_not_create_without_independent_graphical_terminal(
    linux_terminal, tmp_path, monkeypatch, condition,
):
    fake = linux_terminal
    fake.install("xterm")
    if condition == "xterm-without-x11":
        fake.manager["WAYLAND_DISPLAY"] = str(tmp_path / "wayland")
        fake.addresses.add(str(tmp_path / "wayland"))
    else:
        fake.manager["DISPLAY"] = ":7"
        if condition != "stale-x11":
            fake.addresses.add("/tmp/.X11-unix/X7")
        if condition == "runner-missing":
            fake.programs.pop("systemd-run")
        if condition == "manager-unreachable":
            fake.manager = None
            monkeypatch.setenv("DISPLAY", ":7")

    assert not await system_terminal.available()
    assert await system_terminal.dispatch(
        tmp_path / "aiteam-host", LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == "unavailable"
    assert not fake.creations


@pytest.mark.parametrize("supported", [False, True])
async def test_linux_skips_unproven_xdg_default_without_opening_it(linux_terminal, tmp_path, supported):
    fake = linux_terminal
    fake.install("xdg-terminal-exec", "x-terminal-emulator")
    fake.xdg_id = ""
    if not supported:
        Path(fake.programs["xdg-terminal-exec"]).write_text("#!/bin/sh\n", encoding="utf-8")
    fake.manager["DISPLAY"] = ":7"
    fake.addresses.add("/tmp/.X11-unix/X7")

    assert await system_terminal.dispatch(
        tmp_path / "aiteam-host", LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == "sent"
    assert fake.calls.count("xdg-terminal-exec") == int(supported)
    assert fake.creations[0][-5] == fake.programs["x-terminal-emulator"]


@pytest.mark.parametrize(("result", "expected"), [
    pytest.param(1, "unknown", id="manager-rejected-or-lost-receipt"),
    pytest.param(subprocess.TimeoutExpired("systemd-run", 1), "unknown", id="client-timeout"),
    pytest.param(FileNotFoundError(), "unavailable", id="client-absent-before-creation"),
])
async def test_linux_never_repeats_a_creation_command(linux_terminal, tmp_path, result, expected):
    fake = linux_terminal
    fake.install("x-terminal-emulator", "gnome-terminal")
    fake.manager["DISPLAY"] = ":7"
    fake.addresses.add("/tmp/.X11-unix/X7")
    fake.result = result

    assert await system_terminal.dispatch(
        tmp_path / "aiteam-host", LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == expected
    assert len(fake.creations) == 1


@pytest.fixture
def windows_terminal(terminal_environment, monkeypatch, tmp_path):
    from aiteam.api.session_launch import system_terminal_windows as windows

    terminal_environment("win32")
    fake = SimpleNamespace(job=False, session=7, active=0, on_desktop=True,
                           creates=[], handles=[], errors=[])
    state = ctypes.c_int()

    def in_job(process, job, output):
        assert (process, job) == (1, None)
        output._obj.value = fake.job
        return True

    def session_id(process, output):
        assert process == 17
        output._obj.value = fake.session
        return True

    def session_information(server, session, info, ptr, size):
        assert server is None and session.value == fake.session and info == 8
        state.value = fake.active
        ptr._obj.value = ctypes.addressof(state)
        size._obj.value = ctypes.sizeof(state)
        return True

    def open_desktop(flags, inherit, access):
        assert (flags, inherit, access) == (0, False, 1)
        return 31

    def desktop_name(handle, index, buffer, size, needed):
        assert index == 2 and handle in (31, 33) and size == ctypes.sizeof(buffer)
        buffer.value = "Default" if handle == 31 or fake.on_desktop else "Different"
        return True

    dll = {
        "kernel32": SimpleNamespace(
            GetCurrentProcess=lambda: 1, IsProcessInJob=in_job,
            GetCurrentProcessId=lambda: 17, ProcessIdToSessionId=session_id,
            GetCurrentThreadId=lambda: 19,
        ),
        "wtsapi32": SimpleNamespace(
            WTSQuerySessionInformationW=session_information, WTSFreeMemory=lambda _: None,
        ),
        "user32": SimpleNamespace(
            OpenInputDesktop=open_desktop, CloseDesktop=lambda _: True,
            GetThreadDesktop=lambda _: 33, GetUserObjectInformationW=desktop_name,
        ),
    }

    def dll_lookup(name, *, use_last_error):
        assert use_last_error
        return dll[name]

    def create(application, command, proc_attr, thread_attr, inherit, flags, env, cwd, startup):
        assert proc_attr is None and thread_attr is None and cwd is None and inherit is False
        assert startup is startup_info
        assert "CODEX_SESSION_ID" not in env and "CLAUDE_CODE_MESSAGING_TOKEN" not in env
        assert "CLAUDE_CONFIG_DIR" not in env and "CODEX_HOME" not in env
        fake.creates.append((application, command, flags))
        if fake.errors:
            raise fake.errors.pop(0)
        return 111, 222, 49, 59

    startup_info = object()
    monkeypatch.setattr(windows.ctypes, "WinDLL", dll_lookup, raising=False)
    monkeypatch.setitem(sys.modules, "_winapi",
                        SimpleNamespace(CreateProcess=create, CloseHandle=fake.handles.append))
    monkeypatch.setattr(subprocess, "STARTUPINFO", lambda: startup_info, raising=False)

    alias = tmp_path / "应用 路径" / "Microsoft" / "WindowsApps" / "wt.exe"
    monkeypatch.setenv("LOCALAPPDATA", str(alias.parents[2]))
    monkeypatch.setattr(windows.executables, "search_path", lambda: os.environ["PATH"])
    original_lstat = Path.lstat
    reparse_tag = 0x8000001B

    def lstat(path, *args, **kwargs):
        if path == alias:
            return SimpleNamespace(st_reparse_tag=reparse_tag)
        return original_lstat(path, *args, **kwargs)

    def install_alias():
        monkeypatch.setattr(Path, "lstat", lstat)
        return str(alias)

    fake.install_alias = install_alias
    return fake


_WIN_ENTRY = PureWindowsPath(r"C:\应用 程序\aiteam-host.exe")


@pytest.mark.parametrize(("mode", "expected", "count"), [
    ("alias", "sent", 1),
    ("no-alias", "sent", 1),
    ("disabled-alias-create-failed", "sent", 2),
    ("ambiguous-create-failed", "unknown", 1),
    ("both-creations-denied", "unavailable", 2),
])
async def test_windows_only_falls_back_on_confirmed_creation_failure(
    windows_terminal, monkeypatch, mode, expected, count,
):
    fake = windows_terminal
    alias = "" if mode == "no-alias" else fake.install_alias()
    monkeypatch.setenv("CODEX_SESSION_ID", "private session")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "private inbox")
    if mode not in {"alias", "no-alias"}:
        error = OSError("fake CreateProcessW error")
        if mode == "ambiguous-create-failed":
            error.winerror = 1117
        else:
            error.winerror = 2
        fake.errors.append(error)
        if mode == "both-creations-denied":
            fake.errors.append(error)

    assert await system_terminal.available()
    assert not fake.creates
    assert await system_terminal.dispatch(
        _WIN_ENTRY, LAUNCH_ID, focus=True, deadline=time.monotonic() + 10,
    ) == expected

    console = f'"{_WIN_ENTRY}" open-session {LAUNCH_ID}'
    assert len(fake.creates) == count
    if alias:
        assert fake.creates[0] == (alias, f'"{alias}" -w new new-tab {console}', 0)
    if not alias or count == 2:
        assert fake.creates[-1] == (str(_WIN_ENTRY), console, 0x10)
    assert fake.handles == ([222, 111] if expected == "sent" else [])


@pytest.mark.parametrize(("field", "value"), [
    ("job", True), ("session", 0), ("active", 4), ("on_desktop", False),
])
async def test_windows_declines_job_and_noninteractive_sessions_before_create(windows_terminal, field, value):
    fake = windows_terminal
    fake.install_alias()
    setattr(fake, field, value)

    assert not await system_terminal.available()
    assert await system_terminal.dispatch(
        _WIN_ENTRY, LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == "unavailable"
    assert not fake.creates


async def test_windows_wrapper_path_never_reaches_create(windows_terminal):
    fake = windows_terminal
    fake.install_alias()

    assert await system_terminal.dispatch(
        _WIN_ENTRY.with_suffix(".cmd"), LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == "unavailable"
    assert not fake.creates


async def test_linux_budget_expires_between_query_and_creation(linux_terminal, tmp_path, monkeypatch):
    from aiteam.api.session_launch import system_terminal_linux as linux

    fake = linux_terminal
    fake.install("x-terminal-emulator")
    fake.manager["DISPLAY"] = ":7"
    fake.addresses.add("/tmp/.X11-unix/X7")
    original_run = subprocess.run
    now = time.monotonic()
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(system_terminal, "time", clock)
    monkeypatch.setattr(linux, "time", clock)

    def run(*args, **kwargs):
        nonlocal now
        result = original_run(*args, **kwargs)
        now += 10
        return result

    monkeypatch.setattr(subprocess, "run", run)
    assert await system_terminal.dispatch(
        tmp_path / "aiteam-host", LAUNCH_ID, focus=False, deadline=now + 10,
    ) == "unavailable"
    assert fake.calls == ["busctl"]
    assert not fake.creations


@pytest.mark.parametrize(("runtime_mode", "expected"), [
    (0o700, "sent"),
    (0o755, "unavailable"),
])
async def test_linux_relative_wayland_requires_a_private_runtime_directory(
    linux_terminal, monkeypatch, tmp_path, runtime_mode, expected,
):
    from aiteam.api.session_launch import system_terminal_linux as linux

    fake = linux_terminal
    fake.install("ptyxis")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    original_stat = Path.stat

    def stat_path(path, *args, **kwargs):
        if path == runtime:
            return SimpleNamespace(st_uid=7, st_mode=0o040000 | runtime_mode)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(linux.os, "getuid", lambda: 7, raising=False)
    monkeypatch.setattr(Path, "stat", stat_path)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    fake.manager = {"WAYLAND_DISPLAY": "wayland-7"}
    fake.addresses.add(str(runtime / "wayland-7"))

    assert await system_terminal.dispatch(
        tmp_path / "aiteam-host", LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == expected
    assert len(fake.creations) == int(expected == "sent")


async def test_linux_does_not_forward_a_remote_session_bus(linux_terminal, monkeypatch, tmp_path):
    fake = linux_terminal
    fake.install("x-terminal-emulator")
    fake.manager = {"DISPLAY": ":7", "DBUS_SESSION_BUS_ADDRESS": "tcp:host=example.invalid"}
    fake.addresses.add("/tmp/.X11-unix/X7")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/fake/local;tcp:host=example.invalid")

    assert await system_terminal.dispatch(
        tmp_path / "aiteam-host", LAUNCH_ID, focus=False, deadline=time.monotonic() + 10,
    ) == "sent"
    assert not any(arg.startswith("DBUS_SESSION_BUS_ADDRESS=") for arg in fake.creations[0])
