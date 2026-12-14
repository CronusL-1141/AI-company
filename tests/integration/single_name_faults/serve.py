"""仅在验收子进程装配停点，启动项目真实 Uvicorn 应用。"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
from pathlib import Path

import uvicorn
from sqlalchemy import event
from sqlalchemy.engine import Engine

from aiteam.api.app import create_app


def pause_after_cursor_write() -> None:
    first_reader = None

    def record_first(reader, last_read_at):
        nonlocal first_reader
        if first_reader is None:
            first_reader = reader
            Path("first-cursor.json").write_text(
                json.dumps({"reader": reader, "last_read_at": last_read_at}), encoding="utf-8",
            )

    def pause_before_next(reader):
        if first_reader is not None and reader != first_reader:
            Path("second-cursor-ready").touch()
            # 第一行已实际写入，第二行尚未执行。若第一行错误地独立提交，
            # 重启后能看到它；否则这时仍在同一个未提交的事务中。
            threading.Event().wait()

    @event.listens_for(Engine, "connect")
    def register(dbapi_connection, _record):
        dbapi_connection.create_function("record_first_cursor_write", 2, record_first)
        dbapi_connection.create_function("pause_before_next_cursor", 1, pause_before_next)


def line_up_first_claims(name: str, participants: int) -> None:
    from aiteam.storage.channel_identities import ChannelIdentityStore

    settle = ChannelIdentityStore.settle
    ready = asyncio.Event()
    waiting = set()

    async def settle_together(self, plan):
        # 走生产查名与判定，再在任何写操作之前让首批都读到「名字可取」。
        if not ready.is_set() and plan.name is not None and plan.name.name == name:
            waiting.add(plan.call.session_id)
            if len(waiting) == participants:
                print(f"抢名同步点达到 {participants} 路", flush=True)
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=20)
        return await settle(self, plan)

    ChannelIdentityStore.settle = settle_together


def main() -> None:
    fd, mode, name, participants = sys.argv[1:]
    if mode == "ack":
        pause_after_cursor_write()
    if mode == "race":
        line_up_first_claims(name, int(participants))
    print(f"加载 API {sys.modules[create_app.__module__].__file__}", flush=True)
    with socket.socket(fileno=int(fd)) as listener:
        server = uvicorn.Server(uvicorn.Config(create_app, factory=True, log_level="warning"))
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()
