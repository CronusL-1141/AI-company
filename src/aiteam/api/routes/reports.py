"""AI Team OS — Research reports routes (database-backed)."""

from __future__ import annotations

import re
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from aiteam.api.deps import get_repository
from aiteam.api.task_ids import resolve_id_reference
from aiteam.ids import new_id
from aiteam.storage.repository import StorageRepository
from aiteam.sync.surface import route_surface
from aiteam.types import LongText, Report, RouteSurface, SingleLineText

router = APIRouter(prefix="/api/reports", tags=["reports"])
# Sync face of these routes (aiteam.sync.surface): Reports are append-only; deletion is online only.
ROUTE_SURFACE = RouteSurface.shared(offline_ok=True)


class ReportMeta(BaseModel):
    id: str
    filename: str
    author: str
    topic: str
    # The heading the report opens with, for people; empty when it opens with anything else.
    title: str = ""
    report_type: str
    date: str
    size_bytes: int
    project_id: str = ""
    task_id: str = ""
    team_id: str = ""


class ReportDetail(ReportMeta):
    content: str


class ReportCreate(BaseModel):
    author: SingleLineText
    topic: SingleLineText
    content: LongText
    report_type: str = "research"
    task_id: str = ""
    team_id: str = ""


_HEADING = re.compile(r"#{1,6}\s+(.+?)\s*#*\s*$")


def _title_of(content: str) -> str:
    """The text of the ATX heading on the first non-blank line, else ''."""
    match = _HEADING.fullmatch(content.lstrip().partition("\n")[0].strip())
    return match.group(1)[:200] if match else ""


def _meta_fields(r: Report) -> dict:
    return {
        "id": r.id,
        "filename": f"{r.author}_{r.topic}_{r.date}.md",
        "author": r.author,
        "topic": r.topic,
        "title": _title_of(r.content),
        "report_type": r.report_type,
        "date": r.date,
        "size_bytes": len(r.content.encode("utf-8")),
        "project_id": r.project_id,
        "task_id": r.task_id,
        "team_id": r.team_id,
    }


def _to_meta(r: Report) -> ReportMeta:
    return ReportMeta(**_meta_fields(r))


def _to_detail(r: Report) -> ReportDetail:
    return ReportDetail(**_meta_fields(r), content=r.content)


def _get_project_id(request: Request) -> str:
    return request.headers.get("X-Project-Id", "")


@router.get("", response_model=list[ReportMeta])
async def list_reports(
    request: Request,
    project_id: str = Query("", description="Filter by project ID (empty = all projects)"),
    report_type: str = Query("", description="Filter by report type"),
    author: str = Query("", description="Filter by author"),
    topic: str = Query("", description="Filter by topic keyword"),
    limit: int = Query(50, ge=1, le=200),
    repo: StorageRepository = Depends(get_repository),
) -> list[ReportMeta]:
    """List reports with optional filtering. When project_id is empty, returns all projects' reports."""
    # Query param takes priority; fall back to X-Project-Id header (for MCP calls)
    pid = project_id or _get_project_id(request)
    reports = await repo.list_reports(
        project_id=pid,
        report_type=report_type,
        author=author,
        topic=topic,
        limit=limit,
    )
    return [_to_meta(r) for r in reports]


@router.get("/{report_id}", response_model=ReportDetail)
async def get_report(
    report_id: str,
    repo: StorageRepository = Depends(get_repository),
) -> ReportDetail:
    """Read a report by its full ID or a unique prefix of at least 8 characters."""
    resolved = await resolve_id_reference(
        report_id, repo.find_report_prefix_candidates, kind="report",
        malformed="报告 ID 须为完整 UUID 或至少 8 位的 UUID 前缀",
        not_found=f"不存在以 {report_id} 开头的报告：需要完整 UUID 或至少 8 位前缀，可用 report_list 查",
    )
    report = await repo.get_report(resolved)
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")
    return _to_detail(report)


@router.post("", response_model=ReportDetail, status_code=201)
async def create_report(
    body: ReportCreate,
    request: Request,
    repo: StorageRepository = Depends(get_repository),
) -> ReportDetail:
    """Create a new report."""
    project_id = _get_project_id(request)
    report = Report(
        id=new_id(),
        project_id=project_id,
        author=body.author,
        topic=body.topic,
        report_type=body.report_type,
        date=date.today().isoformat(),
        content=body.content,
        task_id=body.task_id,
        team_id=body.team_id,
    )
    await repo.create_report(report)

    # 知识层 P1a：报告正文抽取跨域引用建边（best-effort，见 task_memo 同款）
    try:
        from aiteam.api.link_extract import extract_refs
        from aiteam.types import KnowledgeLink

        refs = extract_refs(body.content)
        if refs:
            await repo.insert_knowledge_links([
                KnowledgeLink(
                    from_kind="report",
                    from_id=report.id,
                    to_kind=r.to_kind,
                    to_id=r.to_id,
                    link_type=r.link_type,
                    context=r.context,
                    link_source="regex-report",
                    project_id=project_id or "",
                )
                for r in refs
            ])
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).warning(
            "report link extraction failed", exc_info=True
        )

    # 归因 v1 §2.4：报告显式关联了 task 时，顺手记 agent→task 边。
    if body.task_id:
        from aiteam.api.task_edge import try_record_worked_on

        await try_record_worked_on(
            repo,
            task_id=body.task_id,
            author=body.author,
            request=request,
            project_id=project_id or "",
            origin="report_save",
        )

    return _to_detail(report)


@router.delete("/{report_id}")
@route_surface(RouteSurface.shared(offline_ok=False))
async def delete_report(
    report_id: str,
    repo: StorageRepository = Depends(get_repository),
) -> dict:
    """Delete a report."""
    ok = await repo.delete_report(report_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")
    return {"success": True, "message": "Report deleted"}
