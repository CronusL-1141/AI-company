"""7.2 cases of docs/shared-local-service-design.md on clients of the shared service:
installations of other versions, an upgrade of the same installation, v1.18.2 sessions,
a launchd-kept service, and the interface contract.

Batch 3 brings the contract (request headers, the server's check, the health fields),
batch 4 the unified runtime (a client of another installation only connects; the same
installation upgraded replaces its idle service; a launch command v1.18.2 does not
recognize and its PID file where v1.18.2 looks). Until then the cases fail and are
marked strict xfail; the batch that makes one pass drops its mark. Batch 6 cases belong
to the desktop line and are recorded here as skipped placeholders.

Another installation is a copy of this checkout's package reporting its own version
(service_machine.other_install). A v1.18.2 session is this tree's stdio MCP server
running the frozen v1.18.2 autostart (tests/fixtures/release-v1.18.2), the code that
decides what such a session does to a running service.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import uuid

import pytest

import aiteam
from tests.integration.service_machine import (
    API_BOOT_GUARD_S,
    FROZEN_V1_18_2_AUTOSTART,
    StdioMCP,
    autostart,
    channel_messages,
    eventually,
    http,
    other_install,
    set_version,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")

BATCH_3 = pytest.mark.xfail(strict=True, raises=AssertionError,
                            reason="批 3：接口代号（请求头、服务端检查、健康响应字段）")
BATCH_4 = pytest.mark.xfail(strict=True, raises=AssertionError,
                            reason="批 4：统一运行时（跨安装只连接、同一安装升级空闲才换、旧客户端认不出的启动命令）")
NEXT_VERSION = f"{aiteam.__version__}.post1"


def _send_and_read(sender: StdioMCP, reader: StdioMCP, port: int, text: str) -> None:
    """A tool call of each session succeeds, and the reader sees what the sender wrote."""
    channel = "team:shared-service"
    sent = sender.call_tool("channel_send", {"channel": channel, "message": text, "sender": "a",
                                             "project_id": "shared-service"})
    assert sent.get("success", True) is not False, sent
    read = reader.call_tool("channel_read", {"channel": channel})
    assert text in str(read), read
    assert text in channel_messages(port, channel)


@BATCH_3
def test_client_outside_the_contract_window_is_refused_with_guidance(machine):
    """两种装法、接口不兼容: the service keeps running; the client outside the window is
    told so on every call; other clients are served."""
    api = machine.start_api()
    health = machine.wait_answering()
    assert "contract" in health, "the health response declares the contract window"
    current, oldest = health["contract"]["current"], health["contract"]["oldest_client"]
    for headers in ({"X-AITeam-Contract": str(oldest - 1)},
                    {"X-AITeam-Contract": str(current), "X-AITeam-Contract-Needs": str(current + 1)}):
        for _ in range(2):
            status, body = http(machine.port, "/api/teams", headers)
            assert status == 426, (headers, status, body)
            assert "contract_mismatch" in str(body), body
    assert http(machine.port, "/api/teams")[0] == 200  # an undeclared client
    assert http(machine.port, "/api/teams", {"X-AITeam-Contract": str(current)})[0] == 200
    assert machine.api_processes() == {api.pid}


@BATCH_4
def test_installs_of_different_versions_share_the_service_without_replacing_it(machine, tmp_path):
    """两种装法、不同版本: the later session connects; nothing is terminated."""
    other = other_install(tmp_path / "other-install", NEXT_VERSION)
    first = StdioMCP(machine, "tmp-first")
    second = None
    try:
        first.initialize()
        machine.wait_answering()
        service = machine.api_processes()
        assert len(service) == 1, service
        second = StdioMCP(machine, "tmp-second", source=other)
        second.initialize()
        assert machine.api_processes() == service
        assert machine.events("api.termination.requested") == []
        _send_and_read(first, second, machine.port, "seen by both installs")
    finally:
        first.close()
        if second is not None:
            second.close()


def test_upgraded_install_replaces_its_idle_service(machine, tmp_path):
    """同一份安装升级残留, idle: the next session of the upgraded install runs the new code."""
    install = other_install(tmp_path / "install", aiteam.__version__)
    assert autostart(machine, "tmp-first", source=install).returncode == 0
    machine.wait_answering()
    before = machine.api_processes()
    set_version(install, NEXT_VERSION)
    assert autostart(machine, "tmp-next", source=install).returncode == 0
    assert eventually(lambda: (machine.wait_answering().get("version") == NEXT_VERSION), API_BOOT_GUARD_S)
    assert not machine.api_processes() & before


@BATCH_4
def test_upgraded_install_with_members_at_work_keeps_its_service(machine, tmp_path):
    """同一份安装升级残留, busy: the service stays, and the session says why."""
    install = other_install(tmp_path / "install", aiteam.__version__)
    assert autostart(machine, "tmp-first", source=install).returncode == 0
    machine.wait_answering()
    before = machine.api_processes()
    member = machine.seed_busy_member()
    set_version(install, NEXT_VERSION)
    autostart(machine, "tmp-next", source=install)
    assert machine.api_processes() == before
    assert machine.events("api.termination.requested") == []
    assert machine.member(member) == ("busy", "T-at-work")
    assert "没有重启" in machine.debug_log()


@BATCH_4
@pytest.mark.parametrize("tmpdir", ["same_tmpdir", "other_tmpdir"])
def test_v1_18_2_session_leaves_the_new_service_running(machine, tmp_path, tmpdir):
    """v1.18.2 客户端遇到新服务: it neither stops the service nor keeps a second one
    listening, and its tool calls reach the service. In another TMPDIR it may still run
    its startup once before failing to listen: the remaining risk the design accepts."""
    new = other_install(tmp_path / "new-install", NEXT_VERSION)
    assert autostart(machine, "tmp-new", source=new).returncode == 0
    assert machine.wait_answering()["version"] == NEXT_VERSION
    service = machine.api_processes()
    assert len(service) == 1, service
    old = StdioMCP(machine, "tmp-new" if tmpdir == "same_tmpdir" else "tmp-old",
                   autostart_file=FROZEN_V1_18_2_AUTOSTART)
    try:
        old.initialize()
        assert service <= machine.api_processes(), "the v1.18.2 session stopped the service"
        assert machine.events("api.termination.requested") == []
        # A start of its own in another TMPDIR fails to listen and exits.
        assert eventually(lambda: machine.api_processes() == service, API_BOOT_GUARD_S), machine.api_processes()
        sent = old.call_tool("channel_send", {"channel": "team:old-client", "message": "from v1.18.2",
                                              "sender": "old", "project_id": "shared-service"})
        assert sent.get("success", True) is not False, sent
    finally:
        old.close()
    assert "from v1.18.2" in channel_messages(machine.port, "team:old-client")


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, timeout=30)


@pytest.mark.skipif(sys.platform != "darwin" or os.environ.get("AITEAM_TEST_LAUNCHD") != "1",
                    reason="installs a real LaunchAgent in this user's launchd domain: AITEAM_TEST_LAUNCHD=1")
@BATCH_4
def test_launchd_kept_service_is_neither_stopped_nor_duplicated_by_clients(machine, tmp_path):
    """launchd 常驻: a KeepAlive LaunchAgent with a temporary label and data directory runs
    the service (another install's version); a current session and a v1.18.2 session
    start, then launchd restarts the job. No client stops it or starts its own."""
    new = other_install(tmp_path / "new-install", NEXT_VERSION)
    label = f"com.aiteam.test.{uuid.uuid4().hex[:12]}"
    plist = tmp_path / f"{label}.plist"
    env = machine.env("tmp-launchd", pythonpath=new)
    plist.write_bytes(plistlib.dumps({
        "Label": label, "KeepAlive": True, "RunAtLoad": True, "EnvironmentVariables": env,
        "ProgramArguments": [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--factory",
                             "--host", "127.0.0.1", "--port", str(machine.port)],
        "WorkingDirectory": str(machine.root),
        "StandardErrorPath": str(machine.root / "api-stderr.log"),
    }))
    domain = f"gui/{os.getuid()}"
    assert _launchctl("bootstrap", domain, str(plist)).returncode == 0
    try:
        machine.wait_answering()
        service = machine.api_processes()
        assert autostart(machine, "tmp-current").returncode == 0
        old = StdioMCP(machine, "tmp-old", autostart_file=FROZEN_V1_18_2_AUTOSTART)
        try:
            old.initialize()
        finally:
            old.close()
        assert machine.api_processes() == service
        assert _launchctl("kickstart", "-k", f"{domain}/{label}").returncode == 0
        autostart(machine, "tmp-during-restart")
        machine.wait_answering()
        assert len(machine.api_processes()) == 1
        assert machine.events("api.termination.requested") == []
        assert machine.events("api.autostart.spawn_attempt") == []
    finally:
        _launchctl("bootout", f"{domain}/{label}")


@pytest.mark.skip(reason="批 6：桌面线的登录保活入口不在主干，随桌面线补写")
def test_login_keepalive_service_is_neither_stopped_nor_duplicated_and_stays_paused():
    """登录保活: as the launchd case, through the desktop line's resident entry; after an
    explicit pause no client connection brings it back."""


@pytest.mark.skip(reason="批 6：M3 演练（任务 e04d7355 memo 7df86114）在桌面线重跑")
def test_desktop_m3_drill_reruns_clean():
    """M3 重跑: drill 1 unchanged; drill 2 no longer leaves two services on one database;
    drill 3 no longer has the on-demand package service stopped by a v1.18.2 entry."""
