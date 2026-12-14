"""The address used for new mail and the historical keys used when reading."""

import pytest

from aiteam.types import ChannelSessionIdentity, HarnessId


@pytest.mark.parametrize(("harness", "legacy"), [
    (HarnessId.CLAUDE_CODE, "leader-cc"), (HarnessId.CODEX, "leader-codex"),
])
def test_one_current_name_collects_old_mail_for_its_own_host(harness, legacy):
    # A session has changed names twice and holds two tasks.
    session = ChannelSessionIdentity(
        session_id="active", project_id="here", harness=harness,
        base_name="default", declared_name="worker", old_names=("blue", "red"),
        task_ids=("abcd1234-1111", "9876abcd-2222"),
    )
    # Only the current name is an address. The old keys remain readable.
    assert session.name == "worker"
    assert set(session.inbox_names) == {
        "default", "worker", "blue", "red", "task-abcd1234", "task-9876abcd", legacy,
    }


def test_a_cleared_name_and_colliding_legacy_task_prefixes_are_read_once():
    session = ChannelSessionIdentity(
        session_id="active", project_id="here", harness=HarnessId.CODEX, base_name="default",
        old_names=("worker",), task_ids=("12345678-1111", "12345678-2222"),
    )
    assert session.name == "default"
    assert sorted(session.inbox_names) == ["default", "leader-codex", "task-12345678", "worker"]
