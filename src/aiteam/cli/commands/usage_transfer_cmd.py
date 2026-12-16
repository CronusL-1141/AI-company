"""File and console boundaries of the offline `usage` commands."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

import typer


def _open_database(db: Path | None, *, write: bool) -> tuple[Path, str]:
    from sqlalchemy import URL

    from aiteam.database_path import default_db_path, resolve_database
    from aiteam.storage.schema_generation import checked_reader
    from aiteam.sync.node import run_as_stored_node

    target = resolve_database((db or default_db_path()).expanduser())
    if not target.is_file():
        raise ValueError("数据库不存在，请先用新版本启动一次 AI Team OS")
    with checked_reader(target) as reader:
        tables = {r[0] for r in reader.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"usage_imports", "usage_time_buckets", "pricing_usage_buckets"} <= tables:
            raise ValueError("用量表尚未就绪，请先用新版本启动一次 AI Team OS")
    run_as_stored_node(target)
    url = URL.create("sqlite+aiosqlite", database=target.as_uri(),
                     query={"mode": "rw" if write else "ro", "uri": "true"})
    return target, str(url)


def _print(payload: dict, message: str, *, as_json: bool) -> None:
    typer.echo(json.dumps(payload, ensure_ascii=False) if as_json else message)


def _report_error(message: str, code: str, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps({"code": code, "message": message}, ensure_ascii=False))
    typer.echo(message, err=True)
    raise typer.Exit(1)


def _run(db: Path | None, operation: Callable, *, write: bool, as_json: bool) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    from aiteam.paths import DataDirMissing
    from aiteam.storage.engine_pool import engine_pool
    from aiteam.storage.schema_generation import SchemaTooNew

    async def invoke(target: Path, url: str):
        try:
            return await operation(target, url)
        finally:
            await engine_pool.get_engine(url).dispose()

    try:
        payload, message = asyncio.run(invoke(*_open_database(db, write=write)))
    except (ValueError, SchemaTooNew, DataDirMissing) as exc:
        _report_error(str(exc), getattr(exc, "reason", "invalid"), as_json)
    except (sqlite3.Error, SQLAlchemyError):
        _report_error("数据库操作未完成，请检查数据库或重新导入同一文件", "db_error", as_json)
    except OSError:
        _report_error("无法读写用量文件，请检查路径和可用空间", "file_error", as_json)
    else:
        _print(payload, message, as_json=as_json)


def export_file(
    output: Path | None = typer.Option(None, "--output", help="输出文件，默认写入当前目录"),
    db: Path | None = typer.Option(None, "--db", help="数据库路径，默认与 API 相同"),
    as_json: bool = typer.Option(False, "--json", hidden=True),
) -> None:
    """导出这台电脑实测的全部用量和入账金额。不会转出导入和同步来的记录。"""
    from aiteam.database_path import same_database
    from aiteam.services.usage_transfer import export_usage

    async def run(target: Path, url: str):
        if output is not None and any(
            same_database(output.expanduser(), target.with_name(target.name + suffix))
            for suffix in ("", "-wal", "-shm", "-journal")
        ):
            raise ValueError("输出文件不能覆盖正在使用的数据库")
        result = await export_usage(url, output)
        message = f"已导出 {result['requests']:,} 次请求"
        if omitted := result["omitted_requests"]:
            message += f"。另有 {omitted:,} 次请求无法确认来源电脑或会话编号，未导出。"
        return result, f"{message}\n{result['path']}"

    _run(db, run, write=False, as_json=as_json)


def import_file(
    path: Path = typer.Argument(..., help="另一台电脑导出的用量文件"),
    name: str | None = typer.Option(None, "--name", help="为来源电脑取一个名称"),
    db: Path | None = typer.Option(None, "--db", help="数据库路径，默认与 API 相同"),
    as_json: bool = typer.Option(False, "--json", hidden=True),
) -> None:
    """合并另一台电脑的用量。中途停止后，可再次导入同一文件。"""
    from aiteam.services.usage_transfer import import_usage

    async def run(_target: Path, url: str):
        result = await import_usage(url, path.expanduser(), name=name)
        message = (f"已导入「{result.name}」：新增 {result.added_requests:,} 次请求；"
                   f"另有 {result.existing_requests:,} 次这台电脑已经有了，没有重复计")
        return result.model_dump(mode="json"), message

    _run(db, run, write=True, as_json=as_json)


def imports(
    remove: str | None = typer.Option(None, "--remove", help="按电脑名撤掉这台电脑导入的全部用量"),
    db: Path | None = typer.Option(None, "--db", help="数据库路径，默认与 API 相同"),
    as_json: bool = typer.Option(False, "--json", hidden=True),
) -> None:
    """列出导入过的电脑，或撤掉一台电脑的导入。"""
    from aiteam.services.usage_transfer import list_imports, remove_import

    async def run(_target: Path, url: str):
        machines = await list_imports(url)
        if remove is not None:
            matches = [m for m in machines if m.name.casefold() == remove.strip().casefold()]
            if len(matches) != 1:
                raise ValueError("请指定列表中唯一的电脑名称")
            try:
                item = await remove_import(url, matches[0].computer_id)
            except KeyError:
                raise ValueError("未找到这台电脑的导入记录") from None
            return item.model_dump(mode="json"), f"已撤掉「{item.name}」的用量。重新导入那份文件即可恢复。"
        lines = []
        for item in machines:
            period = (f"{item.first_bucket.astimezone():%Y-%m-%d} 至 {item.last_bucket.astimezone():%Y-%m-%d}"
                      if item.first_bucket and item.last_bucket else "没有独有的请求")
            status = "" if item.complete else " · 没导完，重新导入同一个文件即可"
            lines.append(
                f"{item.name}  {period} · {item.requests:,} 次 · 导出于 {item.exported_at.astimezone():%m-%d %H:%M}"
                f" · 导入于 {item.imported_at.astimezone():%m-%d %H:%M}{status}"
            )
        return {"items": [m.model_dump(mode="json") for m in machines]}, "\n".join(lines) or "尚未导入其他电脑的用量"

    _run(db, run, write=remove is not None, as_json=as_json)
