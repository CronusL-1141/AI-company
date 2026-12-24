"""Legacy CLI contracts against a real loopback API and a temporary SQLite file."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from aiteam.paths import DEFAULT_API_PORT

SOURCE = Path(__file__).resolve().parents[2] / "src"
TEAM_NAME = "普通团队 ?#%"
OLD_TEAM_NAME = "历史/团队"
EXACT_TASK_ID = "imported-id"
ROLE_WITH_TITLE = "role \N{EM DASH} fixture"

SEED = """
import asyncio
import json
import sqlite3
import sys
from contextlib import closing

from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import TaskStatus

async def seed():
    repo = StorageRepository()
    await repo.init_db()
    own = await repo.create_project("调用目录", root_path=sys.argv[1])
    other = await repo.create_project("另一项目", root_path=sys.argv[2])
    config = {"kind": "workflow"}
    team = await repo.create_team(sys.argv[3], "coordinate", config=config, project_id=other.id)
    alias = await repo.create_team(team.id, "broadcast", config=config, project_id=own.id)
    old = await repo.create_team(sys.argv[4], "coordinate", config=config, project_id=own.id)
    await repo.update_team(old.id, status="archived")
    for i in range(201):
        await repo.create_agent(team.id, f"agent-{i:03}", "worker")
    older = await repo.create_task(team.id, "older-cross-project", project_id=other.id)
    await repo.update_task(older.id, status=TaskStatus.COMPLETED)
    latest = await repo.create_task(team.id, "latest-cross-project", project_id=other.id)
    blocked = await repo.create_task(team.id, "blocked-cross-project", project_id=other.id)
    await repo.update_task(blocked.id, status=TaskStatus.BLOCKED)
    await repo.create_task(alias.id, "only-on-alias", project_id=own.id)
    old_task = await repo.create_task(old.id, "legacy-detail", description="historical description")
    await close_db()
    with closing(sqlite3.connect(sys.argv[5])) as db, db:
        db.execute("UPDATE tasks SET id=? WHERE id=?", (sys.argv[6], old_task.id))
    print(json.dumps({"team": team.id, "alias": alias.id, "own": own.id, "latest": latest.id}))

asyncio.run(seed())
"""

GRAPH_SUBSTITUTE = """
import os
import sys
from types import ModuleType

from aiteam.cli.app import app

class Graph:
    async def ainvoke(self, state, config):
        assert state["current_task"] == "fixture-only work"
        assert config["configurable"]["llm_model"] == "claude-test-fixture"
        return {"final_result": "graph-result", "agent_outputs": {"work-agent": "fixture-output"}}

def compile_graph(*, team, agents, memory_store, llm_model):
    assert team.name == "cli-run"
    assert [agent.name for agent in agents] == ["work-agent"]
    assert memory_store is not None
    assert llm_model == "claude-test-fixture"
    assert os.environ["ANTHROPIC_API_KEY"] == "test-credential"
    return Graph()

module = ModuleType("aiteam.orchestrator.graph_compiler")
module.compile_graph = compile_graph
sys.modules[module.__name__] = module
app(prog_name="aiteam")
"""

UNSUPPORTED_GRAPH_MODE = """
import sys
from types import ModuleType

from aiteam.cli.app import app

def fail_if_built(*args, **kwargs):
    raise AssertionError("an unsupported mode must never build a runnable graph")

for mode in ("broadcast", "coordinate"):
    module = ModuleType(f"aiteam.orchestrator.graphs.{mode}")
    setattr(module, f"build_{mode}_graph", fail_if_built)
    sys.modules[module.__name__] = module
app(prog_name="aiteam")
"""

REPLACED_API = """
import os
from pathlib import Path

from aiteam import runtime
from aiteam.cli.app import app

verified = runtime.inspect(url=os.environ["AITEAM_API_URL"])
assert verified.ok and verified.state == "running"
changed = str(Path(verified.db_path).with_name("changed.db"))
runtime.inspect = lambda **kwargs: verified.model_copy(update={"db_path": changed})
app(prog_name="aiteam")
"""


STATUS_API_VARIANT = """
import os

import httpx

from aiteam.cli.app import app
from aiteam.database_path import DATABASE_HEADER
from aiteam.paths import API_CONTRACT, CONTRACT_HEADER

variant = os.environ["FIXTURE_SUMMARY_VARIANT"]
send = httpx.Client.send

def send_with_status_variant(client, request, **kwargs):
    assert request.headers.get(CONTRACT_HEADER) == str(API_CONTRACT), request.url
    if request.url.path != "/api/teams/dashboard/summary":
        return send(client, request, **kwargs)
    if variant == "missing-route":
        request.url = request.url.copy_with(path="/api/teams/dashboard/missing-summary-fixture")
    elif variant == "db-mismatch":
        request.headers[DATABASE_HEADER] += "-changed"
    response = send(client, request, **kwargs)
    if variant == "missing-field":
        response.raise_for_status()
        payload = response.json()
        for row in payload["data"]:
            del row["total_task_count"]
        return httpx.Response(response.status_code, json=payload, request=request)
    return response

httpx.Client.send = send_with_status_variant
app(prog_name="aiteam")
"""


@dataclass
class CliBox:
    cwd: Path
    data: Path
    db: Path
    env: dict[str, str]
    ids: dict[str, str]
    api: httpx.Client
    log: Path

    def cli(
        self, *args: str, source: str = "", extra_env: dict[str, str] | None = None, stdin: str = "",
    ) -> subprocess.CompletedProcess[str]:
        main = ["-c", source] if source else ["-m", "aiteam"]
        return subprocess.run(
            [sys.executable, *main, *args], cwd=self.cwd, env=self.env | (extra_env or {}),
            input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )

    def sql(self, statement: str, values: tuple = ()) -> list[tuple]:
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(statement, values).fetchall()


@pytest.fixture(scope="module")
def box(tmp_path_factory, request):
    root = tmp_path_factory.mktemp("desktop-cli")
    request.addfinalizer(lambda: shutil.rmtree(root))
    home, data, db_dir, cwd, other, temp, cc, codex = (
        root / part for part in ("home", "data", "separate 库", "cwd", "other", "tmp", "cc", "codex")
    )
    for directory in (home, data, db_dir, cwd, other, temp, cc, codex):
        directory.mkdir()
    db = db_dir / "fixtures.db"
    # Child processes receive no host identity, environment credentials, or API override.
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ}
    env.update(
        HOME=str(home), USERPROFILE=str(home), AITEAM_DATA_DIR=str(data),
        AITEAM_DB_PATH=f"../{db_dir.name}/{db.name}", CLAUDE_CONFIG_DIR=str(cc),
        CODEX_HOME=str(codex), TMPDIR=str(temp), TMP=str(temp), TEMP=str(temp),
        PYTHONPATH=str(SOURCE), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
        PYTHONUNBUFFERED="1", FASTMCP_CHECK_FOR_UPDATES="off", COLUMNS="120",
        CLAUDE_PROJECT_DIR=str(cwd),
    )
    setup = subprocess.run(
        [sys.executable, "-c", SEED, str(cwd), str(other), TEAM_NAME, OLD_TEAM_NAME, str(db), EXACT_TASK_ID],
        cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert setup.returncode == 0, setup.stderr
    log = root / "api.log"
    with log.open("w", encoding="utf-8") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "aiteam", "up", "--api-port", "0"],
            cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT,
        )
        try:
            port_file = data / "api_port.txt"
            deadline = time.monotonic() + 30
            while not port_file.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert port_file.exists(), log.read_text(encoding="utf-8")
            port = int(port_file.read_text(encoding="utf-8"))
            assert port != DEFAULT_API_PORT and port > 0
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as api:
                health = api.get("/api/health").json()
                assert health["pid"] == process.pid
                assert Path(health["db_path"]) == db.resolve()
                yield CliBox(cwd, data, db, env, json.loads(setup.stdout), api, log)
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)


def successful(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def failed(result: subprocess.CompletedProcess[str], detail: str) -> None:
    assert result.returncode == 1, result.stdout + result.stderr
    assert detail in result.stdout, result.stdout


def test_reads_keep_old_lookup_scope_order_and_output(box):
    log_offset = box.log.stat().st_size
    teams = successful(box.cli("team", "list"))
    assert "团队列表" in teams
    assert teams.index(OLD_TEAM_NAME) < teams.index(box.ids["team"][:8]) < teams.index(TEAM_NAME)
    assert TEAM_NAME not in [
        row["name"] for row in box.api.get("/api/teams", headers={"X-Project-Id": box.ids["own"]}).json()["data"]
    ]

    direct = successful(box.cli("team", "show", TEAM_NAME))
    alias = successful(box.cli("team", "show", box.ids["team"]))
    assert "编排模式: coordinate" in direct
    assert "编排模式: broadcast" in alias
    assert OLD_TEAM_NAME in successful(box.cli("team", "show", OLD_TEAM_NAME))
    failed(box.cli("team", "show", "missing-team"), "团队 'missing-team' 不存在")

    agents = successful(box.cli("agent", "list", "--team", TEAM_NAME))
    assert "Agent列表" in agents
    assert agents.index("agent-000") < agents.index("agent-200")
    assert agents.count("agent-") == 201
    assert "暂无Agent" in successful(box.cli("agent", "list", "--team", box.ids["team"]))

    tasks = successful(box.cli("task", "list", "--team", TEAM_NAME))
    assert tasks.index("blocked-cross-project") < tasks.index("latest-cross-project") < tasks.index(
        "older-cross-project"
    )
    assert "only-on-alias" not in tasks
    assert "only-on-alias" in successful(box.cli("task", "list", "--team", box.ids["team"]))
    failed(box.cli("task", "list", "--team", "missing-team"), "团队 'missing-team' 不存在")

    status = successful(box.cli("status", "--team", TEAM_NAME))
    assert "Agent数量: 201" in status
    assert "活跃任务: 1" in status
    assert "已完成任务: 1" in status
    assert "总任务数: 3" in status
    failed(box.cli("status", "--team", "missing-team"), "团队 'missing-team' 不存在")

    with box.log.open("rb") as log:
        log.seek(log_offset)
        requests = log.read().decode()
    team_route = f"/api/teams/{quote(TEAM_NAME, safe='')}"
    assert f"GET {team_route} HTTP" in requests
    assert f"GET {team_route}/agents?limit=200&offset=200 HTTP" in requests
    assert f"GET /api/teams/{box.ids['team']}/tasks HTTP" in requests
    assert f"GET {team_route}/status HTTP" in requests


def assert_status_overview(overview, box):
    assert "全局状态概览" in overview
    rows = [
        tuple(cell.strip() for cell in line.split("│")[1:-1])
        for line in overview.splitlines()
        if line.startswith("│")
    ]
    assert rows == [
        (OLD_TEAM_NAME, "coordinate", "0", "1", "0", "1"),
        (box.ids["team"], "broadcast", "0", "1", "0", "1"),
        (TEAM_NAME, "coordinate", "201", "1", "1", "3"),
    ]


def team_requests_since(box, log_offset):
    with box.log.open("rb") as log:
        log.seek(log_offset)
        return re.findall(r'"GET (/api/teams\S*) HTTP/', log.read().decode())


def test_global_status_keeps_legacy_rows_with_two_team_requests(box):
    log_offset = box.log.stat().st_size
    assert_status_overview(successful(box.cli("status")), box)
    assert team_requests_since(box, log_offset) == ["/api/teams", "/api/teams/dashboard/summary"]


@pytest.mark.parametrize(
    ("variant", "summary_path"),
    [
        ("missing-route", "/api/teams/dashboard/missing-summary-fixture"),
        ("missing-field", "/api/teams/dashboard/summary"),
    ],
    ids=["missing-route", "missing-field"],
)
def test_global_status_keeps_legacy_rows_with_an_older_api(box, variant, summary_path):
    log_offset = box.log.stat().st_size
    result = box.cli("status", source=STATUS_API_VARIANT, extra_env={"FIXTURE_SUMMARY_VARIANT": variant})
    assert_status_overview(successful(result), box)
    assert team_requests_since(box, log_offset) == [
        "/api/teams",
        summary_path,
        f"/api/teams/{box.ids['team']}/status",
        f"/api/teams/{quote(TEAM_NAME, safe='')}/status",
    ]


def test_global_status_reports_database_replacement_during_summary(box):
    log_offset = box.log.stat().st_size
    result = box.cli("status", source=STATUS_API_VARIANT, extra_env={"FIXTURE_SUMMARY_VARIANT": "db-mismatch"})
    failed(result, "获取状态失败: 本机端口已切换数据库")
    assert team_requests_since(box, log_offset) == ["/api/teams", "/api/teams/dashboard/summary"]


def test_task_status_accepts_exact_legacy_ids_and_rejects_prefixes(box):
    task_id = box.ids["latest"]
    assert "latest-cross-project" in successful(box.cli("task", "status", task_id))
    assert "historical description" in successful(box.cli("task", "status", EXACT_TASK_ID))
    failed(box.cli("task", "status", task_id[:8]), f"任务 '{task_id[:8]}' 不存在")
    assert box.api.get(f"/api/tasks/{EXACT_TASK_ID}").status_code == 400
    assert f"GET /api/tasks/{task_id} HTTP" in box.log.read_text(encoding="utf-8")


def test_legacy_writes_keep_roster_and_event_side_effects(box):
    name = "cli-write"
    result = box.cli("team", "create", "--name", name)
    assert "创建成功" in successful(result)
    team_id, project_id, config = box.sql("SELECT id, project_id, config FROM teams WHERE name = ?", (name,))[0]
    assert project_id is None
    assert json.loads(config) == {}
    assert box.api.post("/api/teams", json={"name": "retired"}).status_code == 405
    failed(box.cli("team", "create", "--name", name), "UNIQUE constraint failed: teams.name")

    for role in (ROLE_WITH_TITLE, "other"):
        result = box.cli("agent", "create", "-t", team_id, "-n", "duplicate", "-r", role)
        assert "已添加到团队" in successful(result)
    assert box.sql(
        "SELECT role, model, status, current_task FROM agents WHERE team_id = ? ORDER BY created_at", (team_id,),
    ) == [(ROLE_WITH_TITLE, "", "waiting", None), ("other", "", "waiting", None)]
    assert "已从团队" in successful(box.cli("agent", "remove", "-t", name, "-n", "duplicate"))
    assert box.sql("SELECT role FROM agents WHERE team_id = ?", (team_id,)) == [("other",)]
    failed(box.cli("agent", "remove", "-t", name, "-n", "absent"), "Agent 'absent' 在团队 'cli-write' 中不存在")

    failed(box.cli("team", "set-mode", team_id, "--mode", "invalid"), "'invalid' is not a valid OrchestrationMode")
    assert "编排模式已设为 'route'" in successful(box.cli("team", "set-mode", team_id, "--mode", "route"))
    assert box.api.get(f"/api/teams/{team_id}").json()["data"]["mode"] == "route"
    assert "已取消删除" in successful(box.cli("team", "delete", name, stdin="n\n"))
    assert box.api.get(f"/api/teams/{team_id}").status_code == 200
    assert "已删除" in successful(box.cli("team", "delete", name, "--yes"))
    assert box.api.get(f"/api/teams/{team_id}").status_code == 404
    assert box.sql("SELECT role FROM agents WHERE team_id = ?", (team_id,)) == [("other",)]
    failed(box.cli("team", "delete", name, "--yes"), "团队 'cli-write' 不存在")
    assert box.sql(
        "SELECT type FROM events WHERE json_extract(data, '$.team_id') = ? AND type IN ("
        "'team.created', 'team.mode_changed', 'team.deleted', 'agent.created', 'agent.removed')",
        (team_id,),
    ) == []


def test_task_run_completes_graph_and_commits_result_with_callers_environment(box):
    successful(box.cli("team", "create", "--name", "cli-run"))
    successful(box.cli("agent", "create", "-t", "cli-run", "-n", "work-agent", "-r", "worker",
                       "--model", "claude-test-fixture"))
    run = successful(box.cli(
        "task", "run", "-t", "cli-run", "--task", "fixture-only work",
        source=GRAPH_SUBSTITUTE, extra_env={"ANTHROPIC_API_KEY": "test-credential"},
    ))
    assert "正在执行任务..." in run
    assert "graph-result" in run
    assert "fixture-output" in run
    task_id = box.sql("SELECT id FROM tasks WHERE title='fixture-only work'")[0][0]
    task = box.api.get(f"/api/tasks/{task_id}").json()["data"]
    assert (task["status"], task["result"]) == ("completed", "graph-result")
    assert task["started_at"] and task["completed_at"]
    assert box.sql("SELECT status FROM agents WHERE name = 'work-agent'") == [("waiting",)]
    assert not (box.data / "aiteam.db").exists()


def test_rest_mutations_have_different_roster_and_event_effects(box):
    name = "rest-write"
    successful(box.cli("team", "create", "--name", name))
    team_id = box.api.get(f"/api/teams/{name}").json()["data"]["id"]
    route = f"/api/teams/{team_id}/agents"
    for role in (ROLE_WITH_TITLE, "reassigned"):
        assert box.api.post(route, json={"name": "rest-agent", "role": role}).status_code == 201
    agent_id, role, status, current_task = box.sql(
        "SELECT id, role, status, current_task FROM agents WHERE team_id = ?", (team_id,),
    )[0]
    assert (role, status, current_task) == ("reassigned", "busy", "fixture")
    assert box.sql("SELECT count(*) FROM agents WHERE team_id = ?", (team_id,)) == [(1,)]
    assert box.api.delete(f"/api/agents/{agent_id}").status_code == 200
    assert box.api.put(f"/api/teams/{team_id}", json={"mode": "route"}).status_code == 200
    assert box.api.delete(f"/api/teams/{team_id}").status_code == 200
    assert box.sql(
        "SELECT type FROM events WHERE json_extract(data, '$.team_id') = ? AND type IN ("
        "'team.mode_changed', 'team.deleted', 'agent.created', 'agent.removed') ORDER BY type",
        (team_id,),
    ) == [("agent.created",), ("agent.removed",), ("team.deleted",), ("team.mode_changed",)]


def test_online_command_rejects_replacement_api_for_a_different_database(box):
    override = {"AITEAM_API_URL": str(box.api.base_url)}
    assert TEAM_NAME in successful(box.cli("team", "list", extra_env=override))
    result = box.cli("team", "list", source=REPLACED_API, extra_env=override)
    failed(result, "本机端口已切换数据库")
    assert not box.db.with_name("changed.db").exists()


@pytest.mark.parametrize("mode", ["route", "meet"])
def test_task_run_keeps_the_old_unsupported_mode_outcome(box, mode):
    name = f"unsupported-{mode}"
    successful(box.cli("team", "create", "--name", name, "--mode", mode))
    run = successful(box.cli("task", "run", "-t", name, "--task", name, source=UNSUPPORTED_GRAPH_MODE))
    assert "failed" in run
    task_id = box.sql("SELECT id FROM tasks WHERE title = ?", (name,))[0][0]
    task = box.api.get(f"/api/tasks/{task_id}").json()["data"]
    # The service's patrol puts a failed task back in line, and may have done so before this read.
    assert task["status"] == "failed" or task["config"]["retry_count"] == 1
    assert f"{mode.title()}模式将在M3阶段实现" in task["result"]
