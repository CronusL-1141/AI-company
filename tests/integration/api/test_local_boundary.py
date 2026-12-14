"""The local API's boundary on the real app: Host names this machine, browser requests come from it.

Every refusal is checked against the database: a refused request leaves nothing behind
when read back through a request the boundary lets in.
"""

from __future__ import annotations

import asyncio
from urllib.parse import quote

import pytest
from starlette.websockets import WebSocketDisconnect

from aiteam.api import deps
from aiteam.api.routes import system
from aiteam.local_access import ALLOWED_HOSTS_ENV

LOCAL = {"host": "127.0.0.1:8000"}
FOREIGN_ORIGIN = "https://evil.example"
CROSS_SITE = {"sec-fetch-site": "cross-site"}


def _project_names(client) -> list[str]:
    response = client.get("/api/projects", headers=LOCAL)
    assert response.status_code == 200, response.text
    return [project["name"] for project in response.json()["data"]]


def _create(client, name: str, **headers: str):
    return client.post("/api/projects", json={"name": name, "root_path": f"/tmp/{name}"},
                       headers={**LOCAL, **headers})


def test_client_of_the_previous_database_cannot_write_to_a_reused_port(integration_client, tmp_path):
    headers = {"X-Aiteam-Database": quote(str(tmp_path / "原来.db"), safe="")}
    refused = _create(integration_client, "misdirected", **headers)
    assert refused.status_code == 421, refused.text
    assert refused.json()["code"] == "db_mismatch"
    assert "misdirected" not in _project_names(integration_client)


def test_health_describes_the_running_installation_and_its_database(integration_client):
    health = integration_client.get("/api/health", headers=LOCAL).json()
    assert health["pid"] > 0
    assert health["provider"]["code_root"] and health["provider"]["python"]
    assert health["manager"] in {"external", "foreground", "on_demand", "center", "resident"}
    if health["db_path"]:
        headers = {"X-Aiteam-Database": quote(health["db_path"], safe="")}
        assert _create(integration_client, "same-db", **headers).status_code == 201
        assert "same-db" in _project_names(integration_client)


@pytest.mark.parametrize("host", [
    pytest.param("evil.example", id="rebound-name"),
    pytest.param("evil.example:8000", id="rebound-name-with-port"),
    pytest.param("127.0.0.1.evil.example", id="loopback-lookalike"),
    pytest.param("evil.example@127.0.0.1", id="userinfo-trick"),
    pytest.param("127.0.0.1:80x", id="bad-port"),
    pytest.param("127.0.0.1:99999", id="port-out-of-range"),
    pytest.param("[::1", id="unclosed-bracket"),
    pytest.param("::1", id="bare-ipv6"),
    pytest.param("", id="empty"),
])
def test_foreign_or_malformed_host_is_refused_for_reads_and_writes(integration_client, host):
    assert integration_client.get("/api/health", headers={"host": host}).status_code == 400
    refused = integration_client.post("/api/projects", json={"name": "rebound", "root_path": "/tmp/r"},
                                      headers={"host": host})
    assert refused.status_code == 400
    assert refused.json()["success"] is False
    assert "rebound" not in _project_names(integration_client)


@pytest.mark.parametrize("host", [
    pytest.param("127.0.0.1:8000", id="ipv4"),
    pytest.param("localhost:8000", id="localhost"),
    pytest.param("[::1]:8000", id="ipv6"),
    pytest.param("[::1]", id="ipv6-no-port"),
    pytest.param("LOCALHOST.", id="localhost-fqdn-upper"),
    pytest.param("127.0.0.1:18000", id="sync-tunnel-port"),
])
def test_loopback_hosts_are_answered(integration_client, host):
    assert integration_client.get("/api/health", headers={"host": host}).status_code == 200


@pytest.mark.parametrize("origin", [
    pytest.param(FOREIGN_ORIGIN, id="other-site"),
    pytest.param("null", id="opaque-origin"),
    pytest.param("http://localhost:5174.evil.example", id="dev-origin-lookalike"),
    pytest.param("https://127.0.0.1:8000", id="other-scheme"),
    pytest.param("http://127.0.0.1.:8000", id="trailing-dot-is-another-origin"),
    pytest.param("http://[::1", id="unparsable"),
    pytest.param("http://", id="empty-authority"),
])
def test_cross_site_or_malformed_origin_write_is_refused_and_leaves_nothing(integration_client, origin):
    refused = _create(integration_client, "cross-site", origin=origin)
    assert refused.status_code == 403, refused.text
    assert "cross-site" not in _project_names(integration_client)


def test_cross_site_update_and_delete_are_refused(integration_client):
    created = _create(integration_client, "kept")
    assert created.status_code == 201, created.text
    project_id = created.json()["data"]["id"]
    put = integration_client.put(f"/api/projects/{project_id}", json={"name": "renamed"},
                                 headers={**LOCAL, "origin": FOREIGN_ORIGIN})
    delete = integration_client.delete(f"/api/projects/{project_id}",
                                       headers={**LOCAL, "origin": FOREIGN_ORIGIN})
    assert (put.status_code, delete.status_code) == (403, 403)
    assert _project_names(integration_client) == ["kept"]


def test_cross_site_get_that_writes_is_refused_and_the_row_is_not_made(integration_client):
    """GET /api/ecosystem/projects/{id}/settings creates the row it reads: an <img> on another
    site must not get it made. The same GET from this machine still makes and returns it."""
    project_id = _create(integration_client, "settings").json()["data"]["id"]
    path = f"/api/ecosystem/projects/{project_id}/settings"

    def stored():
        return asyncio.get_event_loop().run_until_complete(
            deps._repository.get_ecosystem_project_settings(project_id))

    refused = integration_client.get(path, headers={**LOCAL, **CROSS_SITE})
    assert refused.status_code == 403, refused.text
    assert stored() is None
    for site in ("same-origin", "none", "same-site", None):
        headers = {**LOCAL} if site is None else {**LOCAL, "sec-fetch-site": site}
        assert integration_client.get(path, headers=headers).status_code == 200, site
    assert stored() is not None


def test_cross_site_post_without_origin_is_refused(integration_client):
    refused = _create(integration_client, "no-origin-cross-site", **CROSS_SITE)
    assert refused.status_code == 403, refused.text
    assert "no-origin-cross-site" not in _project_names(integration_client)


def test_same_site_from_a_configured_name_is_refused(request, monkeypatch):
    """Same site on a non-loopback name may be another machine of that domain."""
    monkeypatch.setenv(ALLOWED_HOSTS_ENV, "mybox.lan")
    client = request.getfixturevalue("integration_client")
    response = client.get("/api/health", headers={"host": "mybox.lan:8000", "sec-fetch-site": "same-site"})
    assert response.status_code == 403
    assert client.get("/api/health", headers={"host": "mybox.lan:8000"}).status_code == 200


def test_cross_site_read_without_the_header_is_left_to_cors(integration_client):
    # A browser that sends no Sec-Fetch-Site: the read runs, the page gets no permission to read it.
    response = integration_client.get("/api/projects", headers={**LOCAL, "origin": FOREIGN_ORIGIN})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize("headers", [
    pytest.param({}, id="no-origin-hook-mcp-script"),
    pytest.param({"origin": "http://127.0.0.1:8000", "sec-fetch-site": "same-origin"}, id="dashboard-same-origin"),
    pytest.param({"host": "localhost:8000", "origin": "http://localhost:8000"}, id="dashboard-via-localhost"),
    pytest.param({"host": "localhost", "origin": "http://localhost:80"}, id="explicit-default-port"),
    pytest.param({"origin": "http://localhost:5174", "sec-fetch-site": "same-site"}, id="vite-dev-server"),
    pytest.param({"origin": "http://127.0.0.1:5175"}, id="vite-on-another-port"),
    pytest.param({"origin": "http://[::1]:3000"}, id="dev-server-on-ipv6"),
])
def test_local_writes_pass(integration_client, headers):
    created = _create(integration_client, "local", **headers)
    assert created.status_code == 201, created.text
    assert _project_names(integration_client) == ["local"]


@pytest.mark.parametrize("origin", ["http://localhost:5174", "http://127.0.0.1:5199", "http://[::1]:3000"])
def test_loopback_dev_origins_get_cors_permission(integration_client, origin):
    response = integration_client.get("/api/projects", headers={**LOCAL, "origin": origin})
    assert response.headers.get("access-control-allow-origin") == origin


def test_shutdown_from_another_site_never_runs(integration_client, monkeypatch):
    """POST /api/system/shutdown takes no body: a form on any page could send it. Its exit is
    replaced by a recorder, so the route runs for real without stopping anything."""
    exits: list[str] = []

    async def recorded_exit() -> None:
        exits.append("exit")

    monkeypatch.setattr(system, "_delayed_exit", recorded_exit)
    for headers in ({"origin": FOREIGN_ORIGIN}, CROSS_SITE, {"origin": "null"}):
        assert integration_client.post("/api/system/shutdown", headers={**LOCAL, **headers}).status_code == 403
    assert exits == []
    answered = integration_client.post("/api/system/shutdown", headers=LOCAL)  # os_restart_api's call
    assert answered.status_code == 200 and answered.json()["success"] is True
    assert exits == ["exit"]


@pytest.mark.parametrize("headers", [
    pytest.param({**LOCAL, "origin": FOREIGN_ORIGIN}, id="cross-site-origin"),
    pytest.param({**LOCAL, **CROSS_SITE}, id="cross-site-fetch-metadata"),
    pytest.param({"host": "evil.example:8000"}, id="foreign-host"),
])
def test_websocket_handshake_is_refused(integration_client, headers):
    with pytest.raises(WebSocketDisconnect) as refused:
        with integration_client.websocket_connect("/ws/events", headers=headers) as ws:
            ws.send_json({"type": "subscribe", "channel": "team.*"})
            ws.receive_json()
    assert refused.value.code == 1008


@pytest.mark.parametrize("headers", [
    pytest.param(LOCAL, id="no-origin"),
    pytest.param({**LOCAL, "origin": "http://127.0.0.1:8000"}, id="dashboard-same-origin"),
])
def test_websocket_handshake_from_this_machine_is_accepted(integration_client, headers):
    with integration_client.websocket_connect("/ws/events", headers=headers) as ws:
        ws.send_json({"type": "subscribe", "channel": "team.*"})
        assert ws.receive_json()["type"] == "ack"


def test_configured_hosts_are_answered(request, monkeypatch):
    monkeypatch.setenv(ALLOWED_HOSTS_ENV, " MyBox.lan , 192.168.1.5,[fe80::1]")
    client = request.getfixturevalue("integration_client")
    for host in ("mybox.lan:8000", "192.168.1.5:8000", "[fe80::1]:8000", "127.0.0.1:8000"):
        assert client.get("/api/health", headers={"host": host}).status_code == 200, host
    assert client.get("/api/health", headers={"host": "otherbox.lan:8000"}).status_code == 400
    # The Dashboard served under a configured name writes as its own origin.
    created = client.post("/api/projects", json={"name": "lan", "root_path": "/tmp/lan"},
                          headers={"host": "mybox.lan:8000", "origin": "http://mybox.lan:8000"})
    assert created.status_code == 201, created.text
    assert _project_names(client) == ["lan"]
