"""What an installer of the Codex hooks looks at around hooks.json: Codex's record of sessions, and the service."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from aiteam.hooks import hook_core
from aiteam.mcp import codex_hooks
from aiteam.services.codex_hook_readiness import READINESS_FIELD

# What v1.19.0 answers on /api/mcp/http-readiness, and what a service does that knows the hook tool.
OLD_SERVICE = {"status": "ok", "transport": "streamable-http", "project_context": "connection-cwd-v1",
               "session_context": "unavailable"}
NEW_SERVICE = {**OLD_SERVICE, READINESS_FIELD: codex_hooks.TOOL}


def codex_sessions(home: Path, *sessions: tuple[str, float]) -> Path:
    """Codex's state database under ``home`` with a session per (version, seconds since the epoch)."""
    path = hook_core.codex_state_db_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as state, state:
        state.execute("CREATE TABLE IF NOT EXISTS threads (id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL,"
                      " cli_version TEXT NOT NULL DEFAULT '')")
        state.executemany("INSERT INTO threads (cli_version, created_at) VALUES (?, ?)",
                          [(version, int(opened)) for version, opened in sessions])
    return path


@contextlib.contextmanager
def service(answer: object, *, status: int = 200) -> Iterator[str]:
    """The address of a service whose readiness endpoint gives ``answer``."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            known = self.path == "/api/mcp/http-readiness"
            body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
            self.send_response(status if known else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def handlers(document: dict) -> dict[tuple[str, int, int], dict]:
    """Every handler of a hooks.json by the position Codex keys the user's approval on."""
    return {(event, group, index): handler for event, groups in document.get("hooks", {}).items()
            for group, entry in enumerate(groups) for index, handler in enumerate(entry["hooks"])}
