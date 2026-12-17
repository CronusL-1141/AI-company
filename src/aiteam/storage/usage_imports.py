"""The computers installed here, their progress and their reversible project assignments."""

from __future__ import annotations

import hashlib
from collections import defaultdict

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.clock import from_timestamp, utc_now
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import PricingUsageBucketModel, ProjectModel, UsageImportModel, UsageTimeBucketModel
from aiteam.storage.partition import import_origin, imported
from aiteam.storage.usage_import_cells import batches, install_cells
from aiteam.sync.changelog import suppressed
from aiteam.types import (
    HarnessId,
    PricingUsageTransferFile,
    UsageImportChange,
    UsageImportItem,
    UsageImportProject,
    UsageImportResult,
)

_Usage, _Computer = UsageTimeBucketModel, UsageImportModel


class OlderExportError(ValueError):
    """An earlier snapshot can be installed only after removing the newer one."""

    reason = "older"


class DuplicateNameError(ValueError):
    reason = "duplicate_name"


class UnknownProjectError(ValueError):
    reason = "unknown_project"


def available_name(preferred: str, used: set[str]) -> str:
    """Make an automatic label distinct from the case-folded names already in the list."""
    if preferred.casefold() not in used:
        return preferred
    i = 2
    while (candidate := f"{preferred[:248]} ({i})").casefold() in used:
        i += 1
    return candidate


def _project_choice(computer_id: str, remote: str, name: str, local: str | None, *, manual: bool) -> dict:
    # A cloned project can have the same original ID on any number of computers.
    scope = local or hashlib.sha256(f"{computer_id}\0{remote}".encode()).hexdigest()
    return {"name": name, "project_id": local, "manual": manual, "scope_id": scope}


async def _projects(session: AsyncSession, record: UsageImportModel, incoming: list[dict]) -> dict:
    """Keep the original project ID on the fact. Mapping it at read time makes a link reversible."""
    local: dict[str, list[str]] = defaultdict(list)
    for project_id, name in await session.execute(select(ProjectModel.id, ProjectModel.name)):
        local[name.casefold()].append(project_id)
    projects = dict(record.projects or {})
    for project in incoming:
        key, name = project["id"], project["name"]
        previous = projects.get(key, {})
        matches = local.get(name.casefold(), [])
        if previous.get("manual"):
            projects[key] = {**previous, "name": name}
        else:
            assigned = matches[0] if len(matches) == 1 else None
            projects[key] = _project_choice(record.computer_id, key, name, assigned, manual=False)
    return projects


async def _name(session: AsyncSession, computer_id: str, preferred: str, *, automatic: bool) -> str:
    other = await session.scalars(select(_Computer.name).where(_Computer.computer_id != computer_id))
    used = {name.casefold() for name in other}
    if not automatic and preferred.casefold() in used:
        raise DuplicateNameError("已有同名电脑，请换一个名称")
    return available_name(preferred, used)


def _catalog_history(archive: PricingUsageTransferFile) -> dict | None:
    """A nonempty history must still expose a version and date to older installations sharing the database."""
    codex, claude = archive.first_catalog, archive.claude_first_catalog
    if claude is None:
        return codex
    if codex is None:
        return {**claude, "harness": HarnessId.CLAUDE_CODE.value}
    return {**codex, "claude": claude}


def first_catalogs(computer: UsageImportModel) -> dict[str, dict[str, str]]:
    """First price list by host. The original untagged list always belonged to Codex."""
    history = computer.first_catalog
    if not history:
        return {}
    first = {key: history[key] for key in ("version", "in_use_from")}
    catalogs = {history.get("harness", HarnessId.CODEX.value): first}
    if "claude" in history:
        catalogs[HarnessId.CLAUDE_CODE.value] = history["claude"]
    return catalogs


async def _start(session: AsyncSession, archive: PricingUsageTransferFile, name: str | None) -> UsageImportModel:
    computer = archive.computer
    key, moment = computer["id"], archive.exported_at
    record = await session.get(_Computer, key)
    if record is None:
        record = _Computer(computer_id=key)
    elif moment < record.exported_at:
        raise OlderExportError("比已经导入的那份旧，没有改动")
    elif moment == record.exported_at and archive.digest != record.file_sha256:
        raise ValueError("导出时间相同但内容不同，请在来源电脑上重新导出")
    record.name = await _name(session, key, name or record.name or computer["name"], automatic=name is None)
    record.exported_at = moment
    record.imported_at = utc_now()
    record.file_sha256 = archive.digest
    record.first_catalog = _catalog_history(archive)
    record.projects = await _projects(session, record, archive.projects)
    record.complete = False
    session.add(record)
    await session.flush()
    return record


def _stats():
    return func.sum(_Usage.requests), func.min(_Usage.bucket_epoch), func.max(_Usage.bucket_epoch)


async def _counts(session: AsyncSession, origin: str):
    row = (await session.execute(select(*_stats()).where(_Usage.origin_node == origin))).one()
    return row[0] or 0, row[1], row[2]


async def install(db_url: str, archive: PricingUsageTransferFile, name: str | None) -> UsageImportResult:
    """An interrupted file may be replayed from its first quarter. No open transaction spans batches."""
    computer_id = archive.computer["id"]
    origin = import_origin(computer_id)
    project_ids = [p["id"] for p in archive.projects]
    added = existing = processed = 0
    for cells in batches(archive.rows):
        async with get_session(db_url) as session:
            await begin_write(session)
            if processed == 0:
                record = await _start(session, archive, name)
                attempt = record.imported_at
            else:
                record = await session.get(_Computer, computer_id)
                if not record or record.imported_at != attempt or record.file_sha256 != archive.digest:
                    raise ValueError("导入已被撤掉或由其他导入接手")
            connection = await session.connection()
            new, overlap = await connection.run_sync(install_cells, cells, project_ids, origin)
            added += new
            existing += overlap
            processed += sum(map(len, cells.values()))
            if processed == len(archive.rows):
                record.requests, record.first_bucket, record.last_bucket = await _counts(session, origin)
                record.complete = True
                display = record.name
    return UsageImportResult(computer_id=computer_id, name=display, added_requests=added, existing_requests=existing)


def _item(record: UsageImportModel, counts: tuple) -> UsageImportItem:
    requests, first, last = counts
    return UsageImportItem(
        computer_id=record.computer_id, name=record.name, requests=requests,
        first_bucket=from_timestamp(first) if first is not None else None,
        last_bucket=from_timestamp(last) if last is not None else None,
        exported_at=record.exported_at, imported_at=record.imported_at, complete=record.complete,
        projects=[UsageImportProject(id=k, name=v["name"], project_id=v["project_id"], scope_id=v["scope_id"])
                  for k, v in record.projects.items()],
    )


async def list_imports(db_url: str) -> list[UsageImportItem]:
    """Use the rows still attributed to each machine, including while importing or after displacement."""
    async with get_session(db_url) as session:
        machines = (await session.scalars(select(_Computer).order_by(_Computer.name, _Computer.computer_id))).all()
        if not machines:
            return []
        counts = await session.execute(select(_Usage.origin_node, *_stats()).where(
            imported(_Usage.origin_node)).group_by(_Usage.origin_node))
        totals = {origin: (requests, first, last) for origin, requests, first, last in counts}
        return [_item(m, totals.get(import_origin(m.computer_id), (0, None, None))) for m in machines]


async def remove_import(db_url: str, computer_id: str) -> UsageImportItem:
    """Remove only the rows still owned by this import, with its metadata, in one local transaction."""
    async with get_session(db_url) as session:
        await begin_write(session)
        record = await session.get(_Computer, computer_id)
        if not record:
            raise KeyError(computer_id)
        origin = import_origin(computer_id)
        result = _item(record, await _counts(session, origin))

        def remove(conn):
            with suppressed(conn):
                for table in (PricingUsageBucketModel, UsageTimeBucketModel):
                    conn.execute(delete(table).where(table.origin_node == origin))

        await (await session.connection()).run_sync(remove)
        await session.delete(record)
        return result


async def update_import(db_url: str, computer_id: str, change: UsageImportChange) -> UsageImportItem:
    """Edit labels and assignments only. The imported facts retain their machine and project of origin."""
    async with get_session(db_url) as session:
        await begin_write(session)
        record = await session.get(_Computer, computer_id)
        if not record:
            raise KeyError(computer_id)
        if change.name is not None:
            record.name = await _name(session, computer_id, change.name, automatic=False)
        if change.projects:
            projects = dict(record.projects)
            local = set(await session.scalars(select(ProjectModel.id)))
            for remote, target in change.projects.items():
                if remote not in projects or (target is not None and target not in local):
                    raise UnknownProjectError("项目不存在，请刷新后重新选择")
                projects[remote] = _project_choice(computer_id, remote, projects[remote]["name"], target, manual=True)
            record.projects = projects
        return _item(record, await _counts(session, import_origin(computer_id)))
