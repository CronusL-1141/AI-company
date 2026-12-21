"""agent → session 这一跳必须活得下来（token 归因 v1 阶段1）。

设计取证时 ``agents.session_id`` 全表 2,568 行只有 2 行非空，于是归因链上
"session → agent" 这一跳在库里等于不存在。根因是**三处同族**的"把身份当状态清"：

1. ``_on_session_end`` 抹 session_id —— 已由 91e07ad 修掉；
2. ``_on_stop`` mode 2 全局兜底 —— 同一次修掉；
3. ``deps._startup_reconciliation`` 每次 API 启动把全库 session_id 置 None ——
   三处里最后一处，也是最狠的一处：前两处按会话生效，这一处一次抹全库，且 API 会被
   活着的 CC 会话反复重启。后来整段启动对账连同状态重置一起删除（任务 b521604d，
   减 3），重启不碰成员行由 tests/integration/test_shared_service_service_lock.py 守住。

生产实证：events 里 2026-07-29 01:54:54 一秒内五行 ``agent.updated``，busy 行的
changes 是 ``["status","current_task","session_id"]``、其余是 ``["session_id"]``，
与该函数的两种写法逐字对上。

另一半是写入面：SubagentStop 顺手按 transcript 路径把 session_id 定回去，这样
即使某一跳漏写，只要 agent 跑完一轮就能自愈。
"""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import TokenSource

SESSION = "80d0cc5e-186a-4948-9e99-39ecfcf17730"
OTHER_SESSION = "abff40af-58a1-4a7e-84ee-a68f07f72ed3"


@pytest_asyncio.fixture()
async def repo(migrated_db_url):
    r = StorageRepository(db_url=migrated_db_url)
    await r.init_db()
    yield r
    await close_db()


@pytest_asyncio.fixture()
async def translator(repo):
    yield HookTranslator(repo=repo, event_bus=EventBus(repo=repo))


def _subagent_transcript(session_id: str, cc_id: str, wf_id: str | None = None) -> str:
    mid = f"workflows/{wf_id}/" if wf_id else ""
    return (
        f"/Users/dev/.claude/projects/-Users-dev-Desktop-AI-team-OS/"
        f"{session_id}/subagents/{mid}agent-{cc_id}.jsonl"
    )


class TestSubagentStopWritesSessionId:
    async def _registered_agent(self, repo, cc_id: str):
        team = await repo.create_team(name="session-80d0cc5e", mode="coordinate")
        agent = await repo.create_agent(
            team_id=team.id, name="worker", role="worker",
            source="hook", cc_tool_use_id=cc_id,
        )
        await repo.update_agent(agent.id, status="busy")
        return agent

    @pytest.mark.asyncio
    async def test_stop_derives_session_from_transcript_path(self, repo, translator):
        agent = await self._registered_agent(repo, "a1b2c3")

        await translator.handle_event({
            "hook_event_name": "SubagentStop",
            "agent_id": "a1b2c3",
            "agent_type": "worker",
            # payload 的 session_id 缺失时，路径仍然定得出来
            "session_id": "",
            "agent_transcript_path": _subagent_transcript(SESSION, "a1b2c3"),
        })

        assert (await repo.get_agent(agent.id)).session_id == SESSION

    @pytest.mark.asyncio
    async def test_workflow_subagent_path_resolves_the_same_session(self, repo, translator):
        agent = await self._registered_agent(repo, "af2d08")

        await translator.handle_event({
            "hook_event_name": "SubagentStop",
            "agent_id": "af2d08",
            "agent_type": "worker",
            "session_id": "",
            "agent_transcript_path": _subagent_transcript(
                SESSION, "af2d08", wf_id="wf_8cd4fced-95a"
            ),
        })

        assert (await repo.get_agent(agent.id)).session_id == SESSION

    @pytest.mark.asyncio
    async def test_file_truth_beats_a_disagreeing_payload(self, repo, translator):
        """路径是文件真相，payload 只是转述——冲突时以路径为准。"""
        agent = await self._registered_agent(repo, "a1b2c3")

        await translator.handle_event({
            "hook_event_name": "SubagentStop",
            "agent_id": "a1b2c3",
            "agent_type": "worker",
            "session_id": OTHER_SESSION,
            "agent_transcript_path": _subagent_transcript(SESSION, "a1b2c3"),
        })

        assert (await repo.get_agent(agent.id)).session_id == SESSION

    @pytest.mark.asyncio
    async def test_payload_session_is_the_fallback_when_path_is_unparseable(
        self, repo, translator
    ):
        agent = await self._registered_agent(repo, "a1b2c3")

        await translator.handle_event({
            "hook_event_name": "SubagentStop",
            "agent_id": "a1b2c3",
            "agent_type": "worker",
            "session_id": SESSION,
            "agent_transcript_path": "/tmp/not-a-transcript.jsonl",
        })

        assert (await repo.get_agent(agent.id)).session_id == SESSION

    @pytest.mark.asyncio
    async def test_no_evidence_means_no_write_never_a_guess(self, repo, translator):
        agent = await self._registered_agent(repo, "a1b2c3")

        await translator.handle_event({
            "hook_event_name": "SubagentStop",
            "agent_id": "a1b2c3",
            "agent_type": "worker",
            "session_id": "",
            "agent_transcript_path": "",
        })

        assert (await repo.get_agent(agent.id)).session_id is None


class TestTokensSourceIsStampedOnTheSamePass:
    """D1 五列写下去的同时必须写清"这数是怎么来的"（阶段0 §2.6）。

    ``tokens_source`` 为 NULL 的语义是**尚未采集**。若采到了数却不盖来源章，读侧
    就分不出"transcript 定真"与"别名兜底推得"，而这两者的可信度差着量级。
    """

    @pytest.mark.asyncio
    async def test_transcript_measured_row_is_stamped_transcript(
        self, repo, translator, tmp_path
    ):
        team = await repo.create_team(name="session-80d0cc5e", mode="coordinate")
        agent = await repo.create_agent(
            team_id=team.id, name="worker", role="worker",
            source="hook", cc_tool_use_id="a1b2c3",
        )
        tpath = tmp_path / "agent-a1b2c3.jsonl"
        tpath.write_text(json.dumps({
            "type": "assistant",
            "requestId": "req_1",
            "message": {
                "model": "claude-opus-5",
                "usage": {
                    "input_tokens": 11,
                    "output_tokens": 22,
                    "cache_creation_input_tokens": 33,
                    "cache_read_input_tokens": 44,
                },
            },
        }) + "\n")

        await translator.handle_event({
            "hook_event_name": "SubagentStop",
            "agent_id": "a1b2c3",
            "agent_type": "worker",
            "session_id": SESSION,
            "agent_transcript_path": str(tpath),
        })
        # 四层数由后台解析落库（stop 响应不等 transcript 解析），读前先等它
        await translator.drain()

        after = await repo.get_agent(agent.id)
        assert after.input_tokens == 11
        assert after.cache_read_tokens == 44
        assert after.tokens_source == TokenSource.TRANSCRIPT

    @pytest.mark.asyncio
    async def test_unmeasured_row_keeps_a_null_source(self, repo, translator):
        """采不到就留空 —— NULL 是"还没采"，不是"来源不明的 0"。"""
        team = await repo.create_team(name="session-80d0cc5e", mode="coordinate")
        agent = await repo.create_agent(
            team_id=team.id, name="worker", role="worker",
            source="hook", cc_tool_use_id="a1b2c3",
        )

        await translator.handle_event({
            "hook_event_name": "SubagentStop",
            "agent_id": "a1b2c3",
            "agent_type": "worker",
            "session_id": SESSION,
            "agent_transcript_path": "/nowhere/agent-a1b2c3.jsonl",
        })

        after = await repo.get_agent(agent.id)
        assert after.tokens_source is None
        assert after.input_tokens is None
