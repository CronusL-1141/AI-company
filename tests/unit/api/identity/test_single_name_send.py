"""A send resolves the complete recipient list before the first message write."""

from datetime import timedelta

from aiteam.api.cc_config_scope import SESSION_HEADER
from aiteam.clock import utc_now
from aiteam.storage.channel_identities import ChannelIdentityStore

from .world import cc_session


async def test_report_all_rejected_mentions_without_persisting_any_part(api):
    session = cc_session("e1ba")
    api.register_cc(session)
    await api.declare(session, name="coordinator")
    base = (await api.identity(session)).base_name
    task = await api.task()
    await api.declare(session, name="builder", add_tasks=[task])
    response = await api.send(["builder", base, "@coordinator", "absent", "leader-cc", "task-" + task, "window:ff"])
    assert response.status_code == 400
    problems = response.json()["rejected"]
    assert [issue["reason"] for issue in problems] == [
        "renamed", "renamed", "unknown_name", "shared_name_retired", "task_not_addressable", "window_handle",
    ]
    assert all("builder" in problems[i]["explain"] for i in (0, 1, 4))
    await api.restart()
    assert not await api.get("/api/channels/team:identity/messages")


async def test_absent_holder_keeps_the_mail_and_the_receipt_reports_last_activity(api):
    session = cc_session("e1ab")
    registry = api.register_cc(session)
    await api.declare(session, name="report-owner")
    registry.unlink()
    leader, = await api.repo.find_session_leaders(session)
    await api.repo.update_agent(leader.id, last_active_at=utc_now() - timedelta(hours=3, minutes=10))
    response = await api.send(["report-owner"])
    assert response.status_code == 201
    [notice] = response.json()["unheld"]
    assert notice["status"] == "holder_absent" and "3 小时" in notice["explain"]
    await api.restart()
    assert (await api.get("/api/channels/unread", reader="report-owner", project_id=api.project_id))["total"] == 1


async def test_default_sender_uses_the_callers_current_name_but_explicit_labels_survive(api):
    session = cc_session("e1ac")
    api.register_cc(session)
    await api.declare(session, name="report-owner")
    for fields in ({}, {"sender": "agent"}, {"sender": "display-only"}):
        sent = await api.client.post("/api/channels/team:send/messages", headers={SESSION_HEADER: session},
                                     json={"content": "status", "project_id": api.project_id, **fields})
        assert sent.status_code == 201
    await api.restart()
    rows = await api.get("/api/channels/team:send/messages")
    assert [row["sender"] for row in rows] == ["report-owner", "report-owner", "display-only"]


async def test_failure_to_verify_names_rejects_the_send_without_a_write(api, monkeypatch):
    async def unavailable(*args, **kwargs):
        raise RuntimeError("identity index unavailable")

    monkeypatch.setattr(ChannelIdentityStore, "by_names", unavailable, raising=False)
    response = await api.send(["somebody"])
    assert response.status_code == 503
    await api.restart()
    assert not await api.get("/api/channels/team:identity/messages")
