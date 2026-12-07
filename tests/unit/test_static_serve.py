"""AI Team OS — Dashboard静态文件挂载测试.

验证FastAPI正确serve Dashboard静态文件，且不拦截API路由。
"""

from __future__ import annotations

import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from aiteam.api.app import create_app


@asynccontextmanager
async def _noop_lifespan(app):
    yield


def _make_client(app):
    """创建测试客户端，跳过lifespan初始化."""
    app.router.lifespan_context = _noop_lifespan
    return TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False)


@pytest.fixture()
def fake_dist(tmp_path):
    """创建模拟的dashboard/dist目录结构."""
    dist = tmp_path / "dashboard" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text(
        "<html><head><title>AI Team OS Dashboard</title></head>"
        "<body><div id='root'></div></body></html>",
        encoding="utf-8",
    )
    assets = dist / "assets"
    assets.mkdir()
    (assets / "index-abc123.js").write_text("console.log('app');", encoding="utf-8")
    (assets / "index-abc123.css").write_text("body{margin:0}", encoding="utf-8")
    return tmp_path


def test_root_serves_html(fake_dist):
    """dist存在时，/ 返回Dashboard HTML."""
    with patch.object(
        Path, "resolve", lambda self: fake_dist / "src" / "aiteam" / "api" / "app.py"
    ):
        app = create_app()

    client = _make_client(app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "AI Team OS Dashboard" in resp.text


def test_assets_served(fake_dist):
    """dist存在时，/assets/ 下的文件可访问."""
    with patch.object(
        Path, "resolve", lambda self: fake_dist / "src" / "aiteam" / "api" / "app.py"
    ):
        app = create_app()

    client = _make_client(app)
    resp = client.get("/assets/index-abc123.js")
    assert resp.status_code == 200
    assert "javascript" in resp.headers["content-type"]


def test_api_routes_not_intercepted(fake_dist):
    """API路由不被静态文件拦截，/api/teams返回JSON."""
    with patch.object(
        Path, "resolve", lambda self: fake_dist / "src" / "aiteam" / "api" / "app.py"
    ):
        app = create_app()

    client = _make_client(app)
    resp = client.get("/api/teams")
    # API应该响应（可能500因为没有初始化deps，但不应该返回HTML）
    assert resp.headers.get("content-type", "").startswith("application/json")


def test_app_works_without_dist():
    """dist不存在时，应用正常启动，API正常工作."""
    with patch.object(
        Path,
        "resolve",
        lambda self: Path(tempfile.mkdtemp()) / "src" / "aiteam" / "api" / "app.py",
    ):
        app = create_app()

    client = _make_client(app)
    # API应可访问（可能500因为没有deps，但应用本身不崩溃）
    resp = client.get("/api/teams")
    assert resp.headers.get("content-type", "").startswith("application/json")


# ---------------------------------------------------------------------------
# Which build a source checkout serves (task e873e445)
# ---------------------------------------------------------------------------


def _build(path: Path, bundle: str, *, mtime: float | None = None, js: bool = True) -> Path:
    import os

    (path / "assets").mkdir(parents=True)
    (path / "index.html").write_text(f"<html>{bundle}</html>", encoding="utf-8")
    if js:
        (path / "assets" / f"{bundle}.js").write_text("x", encoding="utf-8")
    if mtime is not None:
        os.utime(path / "index.html", (mtime, mtime))
    return path


@pytest.mark.parametrize("newer", ["local", "tracked"])
def test_the_newer_complete_build_is_served(tmp_path, newer):
    """A local dashboard/dist from days ago must not shadow the tracked build a pull just updated."""
    from aiteam.api.app import pick_dashboard_dist

    local = _build(tmp_path / "dashboard" / "dist", "local", mtime=1_000_000 if newer == "tracked" else 2_000_000)
    tracked = _build(tmp_path / "plugin" / "dashboard-dist", "tracked",
                     mtime=2_000_000 if newer == "tracked" else 1_000_000)
    chosen = pick_dashboard_dist(tmp_path, "", cache_base=tmp_path / "no-cache")
    assert chosen == (tracked if newer == "tracked" else local)


def test_an_incomplete_newer_build_is_skipped(tmp_path):
    from aiteam.api.app import pick_dashboard_dist

    _build(tmp_path / "dashboard" / "dist", "local", mtime=2_000_000, js=False)
    tracked = _build(tmp_path / "plugin" / "dashboard-dist", "tracked", mtime=1_000_000)
    assert pick_dashboard_dist(tmp_path, "", cache_base=tmp_path / "no-cache") == tracked


def test_the_plugin_root_still_wins(tmp_path):
    from aiteam.api.app import pick_dashboard_dist

    _build(tmp_path / "plugin" / "dashboard-dist", "tracked", mtime=2_000_000)
    installed = _build(tmp_path / "installed" / "dashboard-dist", "installed", mtime=1_000_000)
    assert pick_dashboard_dist(tmp_path, str(tmp_path / "installed"), cache_base=tmp_path / "x") == installed


def test_the_app_serves_the_newer_build_and_records_it(tmp_path):
    _build(tmp_path / "dashboard" / "dist", "old-local", mtime=1_000_000)
    _build(tmp_path / "plugin" / "dashboard-dist", "new-tracked", mtime=2_000_000)
    with patch.object(Path, "resolve", lambda self: tmp_path / "src" / "aiteam" / "api" / "app.py"):
        app = create_app()
    assert app.state.dashboard_dist == str(tmp_path / "plugin" / "dashboard-dist")
    client = _make_client(app)
    assert "new-tracked" in client.get("/").text
    assert client.get("/assets/new-tracked.js").status_code == 200
