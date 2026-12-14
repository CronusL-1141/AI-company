"""Subprocess tests for scripts/os-watch.sh (唤醒体系 v2 §7.4).

用 curl 桩（PATH 前置）+ HOME 覆盖，验证退出码语义与 armed 文件生命周期。
不依赖真实 API/网络。bash 不可用时跳过。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "os-watch.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or not SCRIPT.is_file(),
    reason="bash 或 os-watch.sh 不可用",
)


def _make_curl_stub(bindir: Path, body: str, exit_code: int = 0) -> None:
    """在 bindir 放一个 curl 桩，忽略参数、输出 body、按 exit_code 退出。"""
    stub = bindir / "curl"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f"cat <<'JSON'\n{body}\nJSON\n"
        f"exit {exit_code}\n"
    )
    stub.chmod(0o755)


def _make_routing_stub(bindir: Path, capture: Path, wake_body: str | list[str],
                       resolve_body: str = '{"project_id":"p-cwd","project_name":"p",'
                                           '"root_path":"/p","created":false}') -> None:
    """curl stub answering /api/context/resolve with resolve_body and the wake polls in turn.

    A list of wake bodies answers the n-th poll with the n-th body, the last one repeating.
    Every call's arguments go to capture; the resolve request body goes to capture.body.
    """
    bodies = [wake_body] if isinstance(wake_body, str) else wake_body
    arms = "".join(f"  {i}) cat <<'JSON'\n{body}\nJSON\n  ;;\n" for i, body in enumerate(bodies[:-1]))
    arms += f"  *) cat <<'JSON'\n{bodies[-1]}\nJSON\n  ;;\n"
    stub = bindir / "curl"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> {capture}\n'
        'prev=""\n'
        'for a in "$@"; do\n'
        f'  [ "$prev" = "--data-binary" ] && printf "%s" "$a" > {capture}.body\n'
        '  prev="$a"\n'
        'done\n'
        'case "$*" in\n'
        f"  */api/context/resolve*) cat <<'JSON'\n{resolve_body}\nJSON\n  exit 0 ;;\n"
        "esac\n"
        f"n=$(cat {capture}.n 2>/dev/null || echo 0)\n"
        f"echo $((n + 1)) > {capture}.n\n"
        f'case "$n" in\n{arms}esac\n'
    )
    stub.chmod(0o755)


def _run(bindir: Path, home: Path, env_extra: dict | None = None, timeout: int = 15, *,
         cwd: Path | None = None, args: tuple[str, ...] = ("sess-1", "team-1")):
    (home / ".aiteam").mkdir(parents=True, exist_ok=True)  # an installed machine's data directory
    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["HOME"] = str(home)
    env.pop("OS_WATCH_PROJECT", None)
    env.update(env_extra or {})
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True, text=True, env=env, cwd=cwd, timeout=timeout,
    )


def test_actionable_exits_zero(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    _make_curl_stub(bindir, '{"actionable":true,"busy_agents":1,"watermark":"2026-07-14T12:00:00"}')
    r = _run(bindir, home, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "30"})
    assert r.returncode == 0
    assert "ACTIONABLE" in r.stdout


def test_api_unreachable_exits_two(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    _make_curl_stub(bindir, "", exit_code=7)  # curl 连接失败码
    r = _run(bindir, home, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "30"})
    assert r.returncode == 2
    assert "WATCHER_API_UNREACHABLE" in r.stdout


# 这两条只数轮次、不掐时间：寿命按整秒计，旧写法拿 1 秒上限去等"至少一轮良性"，机器
# 一忙，首轮之前跨过一个秒边界就直接超时，一轮都没有。


def test_benign_rounds_are_absorbed(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    benign = '{"actionable":false,"watermark":"2026-07-14T12:00:00"}'
    _make_routing_stub(bindir, tmp_path / "args.txt", [benign, benign, '{"actionable":true}'])
    r = _run(bindir, home, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "60"})
    assert r.returncode == 0, r.stdout
    assert r.stdout.count("STATUS benign") == 2, r.stdout


def test_hard_timeout_exits_three(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    _make_curl_stub(bindir, '{"actionable":false,"watermark":"2026-07-14T12:00:00"}')
    r = _run(bindir, home, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "0"})
    assert r.returncode == 3
    assert "WATCHER_TIMEOUT" in r.stdout


def test_armed_file_lifecycle(tmp_path):
    """运行期写 armed 心跳文件；退出(trap)后清除。"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    _make_curl_stub(bindir, '{"actionable":false,"watermark":"2026-07-14T12:00:00"}')
    (home / ".aiteam").mkdir()
    armed = home / ".aiteam" / "wake-state" / "sess-1.armed"

    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["HOME"] = str(home)
    env["OS_WATCH_POLL"] = "1"
    env["OS_WATCH_MAX"] = "30"
    proc = subprocess.Popen(["bash", str(SCRIPT), "sess-1", "team-1"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        # 等它武装
        deadline = time.time() + 6
        while time.time() < deadline and not armed.exists():
            time.sleep(0.2)
        assert armed.exists(), "运行期应写 armed 心跳文件"
        armed_until = float(armed.read_text().strip())
        assert armed_until > time.time()  # 未过期
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    # trap 清理：退出后 armed 文件应被移除
    assert not armed.exists(), "退出后 trap 应清除 armed 文件"


# ── 忙 vs 死：curl 退出码语义（2026-09-08）────────────────────────────
#
# 实测三次同型故障：本机一有负载（跑全量测试、gh 上传发布正文），3 秒的 curl 预算就
# 够不着一次正常响应，watcher 当场判"API 不可达"退出。守望者因为对方忙就走人，正是
# 它最不该做的事——而高负载恰恰是最需要它守着的时候。
#
# curl 把这两种情况用不同退出码分开了，脚本必须跟着分开：
#   7  = Failed to connect  → 服务真的没了，快报
#   28 = Operation timeout  → 服务在忙，继续守
#
# 判据用"因寿命到期退出(3)"而不是"因失败退出(2)"来区分，比数轮次更稳。


def test_timeout_does_not_count_as_a_dead_service(tmp_path):
    """curl 超时（28）必须被当成"忙"：撑到寿命上限，以 3 退出而不是 2。"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    _make_curl_stub(bindir, "", exit_code=28)
    r = _run(bindir, home, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "5"}, timeout=30)
    assert r.returncode == 3, (
        f"超时被当成服务已死而提前退出（rc={r.returncode}）："
        f"高负载下守望者会离岗\n{r.stdout}"
    )
    assert "WATCHER_TIMEOUT" in r.stdout


def test_connection_refused_still_exits_fast(tmp_path):
    """curl 连接被拒（7）是服务真没了：仍要快退，不能被上面的宽容拖住。"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    _make_curl_stub(bindir, "", exit_code=7)
    start = time.monotonic()
    r = _run(bindir, home, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "60"}, timeout=30)
    elapsed = time.monotonic() - start
    assert r.returncode == 2, f"连接被拒应快退 2，实得 {r.returncode}\n{r.stdout}"
    assert elapsed < 20, f"连接被拒退出太慢（{elapsed:.1f}s），故障暴露被延迟"
    assert "WATCHER_API_UNREACHABLE" in r.stdout


def test_timeout_run_reports_the_hiccups(tmp_path):
    """超时期间要留痕，否则"它到底在不在守"无从判断。"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    _make_curl_stub(bindir, "", exit_code=28)
    r = _run(bindir, home, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "4"}, timeout=30)
    assert "api_hiccup" in r.stdout or "api_busy" in r.stdout


# ── 信号选择：只等对端回话时别被别人的 memo 轰下岗 ──────────────


def test_signals_env_is_passed_through(tmp_path):
    """OS_WATCH_SIGNALS 要真的进到查询串里。

    这一项之所以值得单测：整条链上任何一处漏传都不会报错，只会表现为"过滤没生效"
    ——而没生效恰好就是过滤前的正常表现，肉眼分不出来。
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    capture = tmp_path / "args.txt"
    _make_routing_stub(bindir, capture, '{"actionable":true}')
    _run(bindir, home, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "5",
                        "OS_WATCH_SIGNALS": "mentions"})
    assert "signals=mentions" in capture.read_text()


def test_signals_absent_by_default(tmp_path):
    """不设就完全不传该参数，让服务端走它自己的缺省（全集）。"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    capture = tmp_path / "args.txt"
    _make_routing_stub(bindir, capture, '{"actionable":true}')
    _run(bindir, home, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "5"})
    assert "signals=" not in capture.read_text()


def test_missing_data_directory_exits_two_and_creates_nothing(tmp_path):
    """No data directory: the watcher reports the service unreachable and writes nowhere."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    _make_curl_stub(bindir, '{"actionable":true}')
    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["HOME"] = str(home)
    env.pop("AITEAM_DATA_DIR", None)
    r = subprocess.run(["bash", str(SCRIPT), "sess-1"], capture_output=True, text=True, env=env, timeout=15)
    assert r.returncode == 2 and "data directory not found" in r.stdout
    assert list(home.iterdir()) == []


# ── 项目归属：按 cwd 自动带 project_id，也可显式指定（任务 20e574a2）──────────
#
# 收件箱实录：watcher 从不传 project_id，服务端只会从 team 反查项目；没给 team 时点名、
# memo、简报三类按项目统计的信号静默为 0，对端点名了 25 分钟，watcher 一直报 benign。


def _run_in(bindir: Path, home: Path, cwd: Path, env_extra: dict):
    """Armed the way a session waits for a peer: no team, a reader."""
    return _run(bindir, home, env_extra, cwd=cwd, args=("sess-1", "", "cc-project-abc1"))


def _wake_queries(capture: Path) -> list[str]:
    return [line for line in capture.read_text().splitlines() if "/api/wake/actionable" in line]


@pytest.fixture()
def watch_dirs(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "proj dir 项目"
    cwd.mkdir()
    return bindir, home, cwd, tmp_path / "args.txt"


def test_project_resolved_from_cwd_goes_into_every_query(watch_dirs):
    bindir, home, cwd, capture = watch_dirs
    _make_routing_stub(bindir, capture, '{"actionable":true}')
    r = _run_in(bindir, home, cwd, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "5"})
    assert r.returncode == 0, r.stdout
    assert json.loads(Path(f"{capture}.body").read_text())["cwd"] == str(cwd)
    queries = _wake_queries(capture)
    assert queries and all("project_id=p-cwd" in q and "reader=cc-project-abc1" in q for q in queries)


def test_explicit_project_wins_and_skips_resolution(watch_dirs):
    bindir, home, cwd, capture = watch_dirs
    _make_routing_stub(bindir, capture, '{"actionable":true}')
    r = _run_in(bindir, home, cwd, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "5",
                                     "OS_WATCH_PROJECT": "p-env"})
    assert r.returncode == 0, r.stdout
    assert "/api/context/resolve" not in capture.read_text()
    assert all("project_id=p-env" in q for q in _wake_queries(capture))


def test_unregistered_cwd_sends_no_project(watch_dirs):
    """cwd outside every project: leave it to the server's team/session fallback."""
    bindir, home, cwd, capture = watch_dirs
    _make_routing_stub(bindir, capture, '{"actionable":true}',
                       resolve_body='{"project_id":"","project_name":"","root_path":"","created":false}')
    _run_in(bindir, home, cwd, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "5"})
    assert all("project_id=" not in q for q in _wake_queries(capture))


_WARNING = "项目未解析：mentions 恒报 0"


def test_warning_is_printed_once_and_polls_are_not_benign(watch_dirs):
    bindir, home, cwd, capture = watch_dirs
    degraded = ('{"actionable":false,"deaf":false,'
                f'"warning":"{_WARNING}","watermark":"2026-07-14T12:00:00"}}')
    _make_routing_stub(bindir, capture, [degraded, degraded, '{"actionable":true}'])
    r = _run_in(bindir, home, cwd, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "60"})
    assert r.returncode == 0, r.stdout
    assert r.stdout.count("STATUS degraded") == 2, r.stdout
    assert r.stdout.count(f"WARNING {_WARNING}") == 1, r.stdout
    assert "STATUS benign" not in r.stdout


def test_deaf_watcher_exits_at_once_with_the_reason(watch_dirs):
    """Every requested signal needs the missing project: waiting could never end."""
    bindir, home, cwd, capture = watch_dirs
    _make_routing_stub(bindir, capture, '{"actionable":false,"deaf":true,'
                       f'"warning":"{_WARNING}","watermark":"2026-07-14T12:00:00"}}')
    r = _run_in(bindir, home, cwd, {"OS_WATCH_POLL": "1", "OS_WATCH_MAX": "30"})
    assert r.returncode == 5, r.stdout
    assert "WATCHER_DEAF" in r.stdout and _WARNING in r.stdout
    assert "OS_WATCH_PROJECT" in r.stdout, "the exit line must say how to fix it"
    assert len(_wake_queries(capture)) == 1
