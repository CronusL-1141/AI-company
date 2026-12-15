"""The interface contract between this service and its clients, checked in one place
(docs/shared-local-service-design.md 4.6, 4.8).

Every OS client (hook copies, MCP servers, the CLI) declares the contract it speaks in
a request header: ``aiteam.paths.API_CONTRACT`` in ``CONTRACT_HEADER``, added by the
opener all of them reach the API through. This service speaks ``API_CONTRACT`` and still
serves clients back to ``OLDEST_CLIENT_CONTRACT``. A declared client below that window,
or one that needs a newer service (``CONTRACT_NEEDS_HEADER``, else its own contract), is
refused here with 426 and a line saying which installation to update. The service
process is left alone, and so is every other client.

A request without the header (a release before the contract, a browser, a user's
script) is served as before. The request ledger counts every request's declaration by
caller bucket (``request_ledger.CONTRACTS``): when to stop serving undeclared clients
is decided on those counts.

``CONTROL_PLANE_PATHS`` answer every client whatever it declares: the health answer is
where a client reads the window (a refused probe would read as "no service here" and
start another), and the shutdown is what an explicit restart sends. The interface check
(I44, ``scripts/check_api_contract.py``) keeps both compatible across generations. A
route that builds a plain dict declares what clients read of it (``declared_answer``),
so the check sees it.

A client tells a refusal from an outage with ``aiteam.paths.contract_refusal``.

The check is an integer comparison in memory; nothing here blocks.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

import aiteam
from aiteam.api.request_ledger import RequestLedger, classify_source, request_ledger
from aiteam.paths import API_CONTRACT, CONTRACT_HEADER, CONTRACT_NEEDS_HEADER, CONTRACT_REFUSED_STATUS
from aiteam.types import ContractMismatch, ContractMismatchReason, ContractWindow, RuntimeSource

logger = logging.getLogger(__name__)

# The oldest client generation this service still serves. Raise it when a change of
# the interface leaves clients of that generation unable to work with this service:
# they are then told to update instead of failing on the changed routes.
OLDEST_CLIENT_CONTRACT = 1
CONTRACT_WINDOW = ContractWindow(current=API_CONTRACT, oldest_client=OLDEST_CLIENT_CONTRACT)

# Routes every generation reaches whatever it declares; no change to them may break a client.
CONTROL_PLANE_PATHS = frozenset({"/api/health", "/api/system/shutdown"})

_GENERATION = re.compile(r"[0-9]{1,9}")
# A declaration quoted back in a refusal is cut to this many characters.
_QUOTED = 40
# Kinds of refusal logged one by one in a process; the ledger counts every refusal.
_LOGGED_KINDS = 32
_UPDATE_CLIENT = "请按本会话的安装方式更新客户端，再重开会话。"
_LEFT_ALONE = "本机服务没有改动，其他会话照常使用。"
_SOURCE_LABELS = {"source": "源码安装", "package": "Python 包", "desktop": "桌面版"}


def source_description(source: RuntimeSource | None) -> str:
    """Describe the reported kind and location without probing the filesystem."""
    if source is None:
        return "来源未知"
    label = _SOURCE_LABELS.get(source.kind, "来源类型未知")
    return f"{label} {source.code_root}" if source.code_root else label


def installation_update(source: RuntimeSource | None) -> str:
    """How to update an identified installation using only its reported provenance."""
    if source is None:
        return "请确认提供本机服务的安装，并按其原安装方式更新。"
    if source.kind == "desktop":
        return "请在该桌面应用中完成更新。"
    code = Path(source.code_root)
    if source.kind == "source" and code.is_absolute() and code.name == "src":
        checkout = str(code.parent)
        if Path(source.python).is_absolute():
            args = [source.python, "-m", "pip", "install", "-e", checkout]
            if os.name == "nt":
                command = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
            else:
                command = shlex.join(args)
            return f"请先将源码目录 {checkout} 更新到所需版本，再运行 {command} 更新该安装的依赖。"
        return f"请更新源码目录 {checkout}，并按该安装的原有方式更新。"
    if source.kind == "package" and source.python:
        return f"请通过原安装渠道更新 {source.python} 中的 AI Team OS 包。"
    return "请按这份安装的原有渠道更新。"


def declared_answer(model: type[BaseModel]) -> dict[str, Any]:
    """Route arguments declaring *model* as the answer of a route that builds a plain
    dict: OpenAPI, and so I44, sees its fields; the answer itself is not validated
    against it, so the route cannot fail on its own model (tests hold it to the model)."""
    return {"response_model": None, "responses": {200: {"model": model}}}


def _generation(value: str) -> int | None:
    text = value.strip()
    return int(text) if _GENERATION.fullmatch(text) else None


def refusal(declared: str | None, needs: str | None,
            window: ContractWindow = CONTRACT_WINDOW, *, service_version: str | None = None,
            provider: RuntimeSource | None = None) -> ContractMismatch | None:
    """Why a request declaring *declared* and *needs* (header values, None when absent)
    is refused by a service of *window*; None when it is served.

    The client's own generation must be in the window; the service generation it
    needs, by default its own, must not be above the service's. A request that declares
    nothing is served.
    """
    client = None if declared is None else _generation(declared)
    wanted = client if needs is None else _generation(needs)
    version = service_version or aiteam.__version__
    service = f"本机服务（{version}，{source_description(provider)}）"
    if (declared is not None and client is None) or (needs is not None and wanted is None):
        reason, update = ContractMismatchReason.UNREADABLE, "client"
        detail = (f"本会话声明的接口代号读不懂（{_quoted(declared)}，要求 {_quoted(needs)}），"
                  f"{service}接受第 {window.oldest_client} 到 {window.current} 代的客户端。"
                  f"{_UPDATE_CLIENT}{_LEFT_ALONE}")
    elif client is not None and client < window.oldest_client:
        reason, update = ContractMismatchReason.CLIENT_TOO_OLD, "client"
        detail = (f"本会话的客户端过旧，使用第 {client} 代接口。"
                  f"{service}只接受第 {window.oldest_client} 到 {window.current} 代的客户端。"
                  f"{_UPDATE_CLIENT}{_LEFT_ALONE}")
    elif wanted is not None and wanted > window.current:
        reason, update = ContractMismatchReason.SERVICE_TOO_OLD, "service"
        detail = (f"本机服务过旧，本会话需要第 {wanted} 代或更新的服务。"
                  f"{service}提供第 {window.current} 代接口。{installation_update(provider)}"
                  f"更新后按原管理方式重启，或改由支持所需接口的安装提供服务。{_LEFT_ALONE}")
    else:
        return None
    return ContractMismatch(reason=reason, update=update, detail=detail, declared=_cut(declared),
                            needs=_cut(needs), service_version=version, contract=window, provider=provider)


def _cut(value: str | None) -> str | None:
    return None if value is None else value[:_QUOTED]


def _quoted(value: str | None) -> str:
    return "无" if value is None else repr(value[:_QUOTED])


def _tally_name(declared: str | None, refused: ContractMismatch | None, source: str) -> str:
    """The request ledger's name for one declaration: generation (or undeclared,
    unreadable), refused or not, and the caller bucket."""
    if declared is None:
        generation = "undeclared"
    else:
        number = _generation(declared)
        generation = "unreadable" if number is None else str(number)
    return f"{generation}{' refused' if refused else ''}|{source}"


class ContractMiddleware:
    """Refuses, before anything else runs for it, an API or HTTP MCP request whose declared
    contract this service does not serve; counts every declaration in the request ledger.

    A refusal is logged once per kind of declaration in this process (up to
    _LOGGED_KINDS kinds); the ledger counts every one.
    """

    def __init__(self, app: ASGIApp, ledger: RequestLedger | None = None) -> None:
        self.app = app
        self._ledger = ledger or request_ledger
        self._logged: set[tuple[str, str | None, str | None]] = set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path.startswith(("/api/", "/mcp/")) or path == "/mcp"):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        declared, needs = headers.get(CONTRACT_HEADER), headers.get(CONTRACT_NEEDS_HEADER)
        state = getattr(scope.get("app"), "state", None)
        refused = None if path in CONTROL_PLANE_PATHS else refusal(
            declared, needs, provider=getattr(state, "runtime_provider", None),
        )
        self._ledger.note_contract(
            _tally_name(declared, refused, classify_source(headers, headers.get("user-agent", ""))))
        if refused is None:
            await self.app(scope, receive, send)
            return
        self._log_once(refused, scope)
        await JSONResponse(refused.model_dump(mode="json"), status_code=CONTRACT_REFUSED_STATUS)(
            scope, receive, send)

    def _log_once(self, refused: ContractMismatch, scope: Scope) -> None:
        key = (refused.reason.value, refused.declared, refused.needs)
        if key not in self._logged and len(self._logged) < _LOGGED_KINDS:
            self._logged.add(key)
            logger.warning("Interface contract refused (%s; declared %r, needs %r, window %s-%s): %s %s",
                           refused.reason.value, refused.declared, refused.needs, refused.contract.oldest_client,
                           refused.contract.current, scope.get("method"), scope.get("path"))
