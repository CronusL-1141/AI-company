"""New mentions have exactly one address even while the old mail remains readable."""

import pytest

from aiteam.types import ChannelSessionIdentity, HarnessId


@pytest.mark.parametrize(("spelling", "problem"), [
    ("assigned", None), ("@assigned", None), ("base", "renamed"), ("@past", "renamed"),
    ("leader-codex", "shared_name_retired"), ("@leader-cc", "shared_name_retired"),
    ("task-12345678", "task_not_addressable"), ("@task-not-a-task", "task_not_addressable"),
    ("window:bb340", "window_handle"), ("@@assigned", "unknown_name"), ("Assigned", "unknown_name"),
])
def test_only_the_current_name_can_be_mentioned(spelling, problem):
    from aiteam.api.channel_recipients import resolve_mention

    holder = ChannelSessionIdentity(
        session_id="a", project_id="here", harness=HarnessId.CODEX,
        base_name="base", declared_name="assigned", old_names=("past",),
    )
    result = resolve_mention(spelling, "here", holder)
    assert result.reason == problem
    assert result.mention == spelling
    assert result.holder == (holder if problem in (None, "renamed") else None)


def test_only_unrecognized_valid_names_may_be_remote():
    from aiteam.api.channel_recipients import resolve_mention

    assert resolve_mention("peer", None, None, synced=True).reason == "no_project"
    assert resolve_mention("peer", "here", None).reason == "unknown_name"
    result = resolve_mention("@peer", "here", None, synced=True)
    assert result.reason is None and result.unverified
    assert resolve_mention("task-12345678", "here", None, synced=True).reason == "task_not_addressable"
    assert resolve_mention("leader-cc", "here", None, synced=True).reason == "shared_name_retired"
    assert resolve_mention("@@peer", "here", None, synced=True).reason == "unknown_name"
