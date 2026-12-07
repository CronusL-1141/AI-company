"""MCP tool modules — each module exposes a register(mcp) function."""

from __future__ import annotations

import inspect
import logging
import os
from functools import partial, wraps
from typing import get_type_hints

import anyio

from aiteam.mcp import _base
from aiteam.mcp.tools import (
    agent,
    analytics,
    assets,
    briefing,
    channels,
    ecosystem,
    external_exec,
    feedback,
    infra,
    links,
    meeting,
    memory,
    notices,
    project,
    reports,
    task,
    task_analysis,
    team,
    watchdog,
    workflows,
)
from aiteam.mcp.tools.surface import ToolSurfaceCheck
from aiteam.mcp.tools.toolsets import (
    DEFAULT_TOOLSETS,
    WRITE_TOOLS,
    module_enabled,
    resolve_readonly,
    resolve_toolsets,
    tool_annotations,
)

logger = logging.getLogger(__name__)

# 对外暴露供单测/文档引用
__all__ = ["register_all", "DEFAULT_TOOLSETS", "WRITE_TOOLS"]

_MODULES = [
    team,
    agent,
    meeting,
    task,
    project,
    analytics,
    links,
    reports,
    briefing,
    task_analysis,
    memory,
    infra,
    channels,
    notices,
    watchdog,
    ecosystem,
    workflows,
    external_exec,
    assets,
    feedback,
]


class _HTTPToolRegistration:
    """Use separate thread capacity for tools calling this same HTTP API.

    FastMCP's default sync-tool pool is also used by FastAPI sync dependencies.
    HTTP tools must not occupy that pool while waiting for those dependencies.
    Stdio retains FastMCP's AnyIO pool and async tools remain unchanged.
    """

    def __init__(self, mcp):
        self._mcp = mcp

    def tool(self, *args, **kwargs):
        def decorate(fn):
            if not inspect.iscoroutinefunction(fn):
                original = fn

                @wraps(original)
                async def isolated(*tool_args, **tool_kwargs):
                    if _base._http_request_context.get() is None:
                        return await anyio.to_thread.run_sync(partial(original, *tool_args, **tool_kwargs))
                    # AnyIO propagates the verified request context; only the
                    # capacity limiter differs from the normal FastMCP path.
                    return await _base._run_http_sync(original, *tool_args, **tool_kwargs)

                # Resolve annotations in the original module, not this adapter's
                # globals. FastMCP/Pydantic must see exactly the original schema.
                isolated.__signature__ = inspect.signature(original, eval_str=True)
                isolated.__annotations__ = get_type_hints(original, include_extras=True)
                fn = isolated
            return self._mcp.tool(*args, **kwargs)(fn)

        return decorate


class _AnnotatedToolRegistration:
    """Declare every tool's read/write hints (MCP ToolAnnotations) as it registers.

    The one place annotations are filled, from toolsets.tool_annotations: modules
    never spell them (the surface check refuses any decorator option but name and
    meta), so the hints cannot drift from WRITE_TOOLS.
    """

    def __init__(self, registration):
        self._registration = registration

    def tool(self, *args, **kwargs):
        def decorate(fn):
            hints = tool_annotations(kwargs.get("name") or fn.__name__)
            return self._registration.tool(*args, annotations=hints, **kwargs)(fn)

        return decorate


def _remove_write_tools(mcp) -> list[str]:
    """AITEAM_READONLY 档：注册后剔除写类工具，返回实际剔除名单。

    写工具用 WRITE_TOOLS 显式清单判定（不靠命名模式猜）。工具装饰器是函数级
    注册，无法在模块 register 时按工具选择，故统一注册完再按名移除。

    只用公开的 ``local_provider.remove_tool``（FastMCP 顶层同名方法在 3.4.5
    已弃用，官方指向 provider）。因为要剔除的名字来自我们自己的 WRITE_TOOLS
    清单，不需要先枚举组件表——旧实现为此读私有 ``provider._components`` 并从
    ``fastmcp.tools.base`` 导入 Tool，两者都是 fastmcp 4.0 移除 3.x 兼容 shim
    时的必炸点。未注册的名字（分组开关裁掉的）会抛异常，跳过即等价于「只剔除
    真的在册的」，语义与旧实现一致。任一异常静默跳过，不阻断启动。
    """
    removed: list[str] = []
    provider = getattr(mcp, "local_provider", None)
    if provider is None:
        return removed
    for name in sorted(WRITE_TOOLS):
        try:
            provider.remove_tool(name)
        except Exception:
            logger.debug("readonly: 写工具 %s 未在册或移除失败，跳过", name)
            continue
        removed.append(name)
    return removed


def register_all(mcp, *, isolate_http_threads: bool = False) -> None:
    """Register tool modules on the given FastMCP instance.

    分组开关（AITEAM_TOOLSETS）+ 只读档（AITEAM_READONLY）在此注册期生效：
      - 缺省无 env → 全部工具注册（向后兼容）；
      - AITEAM_TOOLSETS 选组 → 只注册命中组名的模块；
      - AITEAM_READONLY=1 → 注册后按 WRITE_TOOLS 剔除写工具，只留读工具。
    未注册的工具天然不可调，构成双保险。
    Every tool registers with its read/write hints (_AnnotatedToolRegistration).
    """
    enabled = resolve_toolsets(os.environ.get("AITEAM_TOOLSETS"))
    readonly = resolve_readonly(os.environ.get("AITEAM_READONLY"))
    surface = ToolSurfaceCheck(mcp, enabled, readonly)
    registration = _AnnotatedToolRegistration(_HTTPToolRegistration(mcp) if isolate_http_threads else mcp)
    for module in _MODULES:
        shortname = module.__name__.rsplit(".", 1)[-1]
        if module_enabled(shortname, enabled):
            if module is infra:
                module.register(registration, tool_surface=surface)
            else:
                module.register(registration)

    if readonly:
        removed = _remove_write_tools(mcp)
        if removed:
            logger.info("AITEAM_READONLY: 剔除 %d 个写工具", len(removed))
