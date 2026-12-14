"""Reads and ACKs follow the caller inside its project. A reader can still be given explicitly."""

from aiteam.api.cc_config_scope import SESSION_HEADER

from .world import cc_session


async def test_caller_reads_the_whole_inbox_and_acks_only_the_selected_channel(api):
    session = cc_session("ae49")
    api.register_cc(session)
    await api.touch(session)
    default = (await api.identity(session)).base_name
    await api.send([default], channel="team:first")
    await api.declare(session, name="named")
    result = (await api.send(["@named"], channel="team:first")).json()["data"]
    await api.send(["named"], channel="team:other")
    await api.restart()
    params = {"project_id": api.project_id}
    headers = {SESSION_HEADER: session}
    inbox = await api.get("/api/channels/unread", headers=headers, **params)
    assert (inbox["total"], inbox["reader"]) == (3, "named")
    response = await api.client.post("/api/channels/team:first/read-cursor", headers=headers,
                                     json={**params, "last_read_at": result["created_at"]})
    assert response.status_code == 200 and response.json()["data"]["advanced"]
    await api.restart()
    assert api.cursor_readers() == {default, "named"}
    for reader in (default, "named"):
        remaining = await api.get("/api/channels/unread", reader=reader, **params)
        assert remaining["total"] == 1 and remaining["channels"][0]["channel"] == "team:other"


async def test_an_unknown_session_cannot_get_an_implicit_reader_or_touch_another_project(api):
    session = cc_session("ae48")
    api.register_cc(session)
    await api.touch(session)
    for header, project in (({}, api.project_id), ({SESSION_HEADER: session}, "unrelated")):
        params = {"project_id": project}
        query = await api.client.get("/api/channels/unread", params=params, headers=header)
        ack = await api.client.post("/api/channels/team:first/read-cursor", headers=header,
                                    json={**params, "last_read_at": "2026-12-12T13:11:47Z"})
        assert query.status_code == ack.status_code == 400
    assert not api.cursor_readers()
