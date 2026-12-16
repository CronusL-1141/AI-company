"""本机用量文件的下载与导入。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import ValidationError
from sqlalchemy.engine import make_url
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

import aiteam
from aiteam.api.deps import get_repository
from aiteam.api.schemas import APIListResponse, APIResponse
from aiteam.services import usage_transfer
from aiteam.storage.repository import StorageRepository
from aiteam.types import RouteSurface, UsageImportChange, UsageImportItem, UsageImportResult

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/usage", tags=["usage"])
ROUTE_SURFACE = RouteSurface.local()
_UPLOAD_LIMIT = 256 * 1024 * 1024


def _transfer_error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _database_path(repo: StorageRepository) -> str:
    url = make_url(repo.db_url)
    database = url.database
    if (
        url.get_backend_name() != "sqlite" or database in (None, "", ":memory:")
        or database.startswith("file:") or "uri" in url.query
    ):
        raise _transfer_error(500, "db_error", "当前数据库无法通过用量文件传输。")
    return str(Path(database).absolute())


async def _invoke_usage_cli(*args: str) -> dict[str, object]:
    # Use the API's own installation even when its executable or cwd belongs to another tree.
    package_root = Path(aiteam.__file__).absolute().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(package_root), env.get("PYTHONPATH"))))
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-X", "utf8", "-P", "-m", "aiteam", "usage", *args, "--json",
            env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:
        logger.warning("Could not start usage %s subprocess", args[0])
        raise _transfer_error(500, "operation_failed", "无法启动用量文件操作。") from exc
    try:
        stdout, _ = await process.communicate()
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            process.kill()
        with anyio.CancelScope(shield=True):
            await process.communicate()
        raise
    try:
        payload = json.loads(stdout)
    except ValueError:
        payload = None
    if process.returncode != 0:
        if process.returncode == 1 and isinstance(payload, dict):
            code, message = payload.get("code"), payload.get("message")
            if isinstance(code, str) and isinstance(message, str):
                raise _transfer_error(400, code, message)
        logger.warning("Usage %s subprocess exited with code %s", args[0], process.returncode)
        raise _transfer_error(500, "operation_failed", "用量文件操作未完成。")
    if not isinstance(payload, dict):
        logger.warning("Usage %s subprocess returned an invalid result", args[0])
        raise _transfer_error(500, "operation_failed", "无法读取用量文件操作的结果。")
    return payload


async def _wait_for_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _run_usage_cli(request: Request, *args: str) -> dict[str, object]:
    # A disconnect after the request body has been read does not cancel the ASGI handler.
    worker = asyncio.create_task(_invoke_usage_cli(*args))
    disconnected = asyncio.create_task(_wait_for_disconnect(request))
    try:
        await asyncio.wait((worker, disconnected), return_when=asyncio.FIRST_COMPLETED)
        if worker.done():
            return worker.result()
        disconnected.result()
        raise _transfer_error(400, "interrupted", "用量文件传输已中断。")
    finally:
        worker.cancel()
        disconnected.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(worker, disconnected, return_exceptions=True)


async def _cleanup(directory: TemporaryDirectory[str]) -> None:
    with anyio.CancelScope(shield=True):
        await anyio.to_thread.run_sync(directory.cleanup)


def _check_upload_size(size: int) -> None:
    if size > _UPLOAD_LIMIT:
        raise _transfer_error(413, "too_large", "用量文件超过 256 MiB 上限。")


async def _save_upload(request: Request, output: Path) -> None:
    file = await anyio.open_file(output, "wb")
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            _check_upload_size(size)
            await file.write(chunk)
    except ClientDisconnect as exc:
        raise _transfer_error(400, "interrupted", "用量文件上传中断。") from exc
    finally:
        with anyio.CancelScope(shield=True):
            await file.aclose()


class _TransferDownload(FileResponse):
    """Keep the output available until the response is sent, even on cancellation."""

    def __init__(self, path: Path, filename: str, directory: TemporaryDirectory[str]) -> None:
        super().__init__(path, filename=filename, media_type="application/gzip", headers={"Cache-Control": "no-store"})
        self._directory = directory

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await _cleanup(self._directory)


@router.get(
    "/export",
    response_class=FileResponse,
    responses={200: {"content": {"application/gzip": {"schema": {"type": "string", "format": "binary"}}}}},
)
async def export_usage(request: Request, repo: StorageRepository = Depends(get_repository)) -> FileResponse:
    """下载本机全部使用记录的 gzip 文件。"""
    database = _database_path(repo)
    directory = await anyio.to_thread.run_sync(TemporaryDirectory)
    try:
        output = Path(directory.name) / "usage.jsonl.gz"
        result = await _run_usage_cli(request, "export", "--db", database, "--output", str(output))
        filename = result.get("filename")
        if not isinstance(filename, str) or "/" in filename or "\\" in filename or not filename.endswith(".jsonl.gz"):
            logger.warning("Usage export subprocess returned an invalid filename")
            raise _transfer_error(500, "operation_failed", "无法读取用量文件操作的结果。")
        omitted = result.get("omitted_requests", 0)
        if type(omitted) is not int or omitted < 0:
            raise _transfer_error(500, "operation_failed", "无法读取未导出的请求数。")
        response = _TransferDownload(output, filename, directory)
        response.headers["X-Aiteam-Omitted-Requests"] = str(omitted)
        response.headers["Access-Control-Expose-Headers"] = "Content-Disposition, X-Aiteam-Omitted-Requests"
        return response
    except BaseException:
        await _cleanup(directory)
        raise


@router.post(
    "/imports",
    response_model=APIResponse[UsageImportResult],
    openapi_extra={"requestBody": {
        "required": True,
        "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
    }},
)
async def import_usage(
    request: Request,
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[UsageImportResult]:
    """导入请求体中的用量文件，返回新增及已有请求数。"""
    database = _database_path(repo)
    try:
        declared_size = int(request.headers.get("content-length", "0"))
    except ValueError as exc:
        raise _transfer_error(400, "invalid", "无法识别用量文件的请求长度。") from exc
    _check_upload_size(declared_size)
    directory = await anyio.to_thread.run_sync(TemporaryDirectory)
    try:
        upload = Path(directory.name) / "usage.upload"
        await _save_upload(request, upload)
        result = await _run_usage_cli(request, "import", str(upload), "--db", database)
        try:
            return APIResponse(data=UsageImportResult.model_validate(result))
        except ValidationError as exc:
            logger.warning("Usage import subprocess returned an invalid result")
            raise _transfer_error(500, "operation_failed", "无法读取用量文件操作的结果。") from exc
    finally:
        await _cleanup(directory)


@router.get("/imports", response_model=APIListResponse[UsageImportItem])
async def list_usage_imports(
    limit: int = Query(100, ge=1, le=1000, description="每页最多返回的电脑数。"),
    offset: int = Query(0, ge=0, description="跳过的电脑数。"),
    repo: StorageRepository = Depends(get_repository),
) -> APIListResponse[UsageImportItem]:
    """列出本机账本中来自其他电脑的用量。"""
    imports = await usage_transfer.list_imports(repo.db_url)
    return APIListResponse(data=imports[offset:offset + limit], total=len(imports))


@contextmanager
def _import_record_errors() -> Iterator[None]:
    try:
        yield
    except KeyError as exc:
        raise _transfer_error(404, "not_found", "未找到这台电脑的导入记录。") from exc
    except ValueError as exc:
        raise _transfer_error(400, getattr(exc, "reason", "invalid"), str(exc)) from exc


@router.patch("/imports/{computer_id}", response_model=APIResponse[UsageImportItem])
async def update_usage_import(
    computer_id: str,
    change: UsageImportChange,
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[UsageImportItem]:
    """更改导入电脑的显示名或它的项目归属。"""
    with _import_record_errors():
        updated = await usage_transfer.update_import(repo.db_url, computer_id, change)
    return APIResponse(data=updated)


@router.delete("/imports/{computer_id}", response_model=APIResponse[UsageImportItem])
async def remove_usage_import(
    computer_id: str,
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[UsageImportItem]:
    """撤掉这台电脑导入的用量，返回撤掉前的记录。"""
    with _import_record_errors():
        removed = await usage_transfer.remove_import(repo.db_url, computer_id)
    return APIResponse(data=removed)
