"""On-demand public Release checks. No Git, installation or background workers."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import anyio
import httpx

from aiteam.clock import from_timestamp
from aiteam.desktop import downloads
from aiteam.services.notices import install_kind
from aiteam.types import ReleaseUpdateStatus

RELEASE_API = "https://api.github.com/repos/CronusL-1141/AI-company/releases/latest"
RELEASE_BASE = downloads.RELEASE_ROOT + "tag/"
SUCCESS_TTL = 6 * 3600
FAILURE_TTL = 15 * 60
_MAX_CACHE_BYTES = 8192
_RESULT_KEYS = ("version", "tag", "checked_at")  # what a successful check records besides its source
_VERSION = re.compile(r"v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z")


class UnusableReleaseError(ValueError):
    """GitHub answered, but not with a stable release this check can use."""


# What the cache keeps of a failure is one of these codes (plus the status number of an HTTP
# error), and os_health_check shows the text beside it. Exception messages are never kept:
# httpx puts the environment's proxy URL in them, credentials and query included.
_FAILURE_TEXTS: dict[str, str] = {
    "timeout": "1 秒内没有拿到 GitHub 的应答",
    "proxy": "代理连不上或拒绝了请求",
    "connect": "连不上 GitHub（网络或 DNS）",
    "http_status": "GitHub 返回了错误状态码",
    "http": "与 GitHub 通信出错",
    "unusable_release": "GitHub 的应答不是可用的稳定版发布信息",
    "socks_without_socksio": "代理是 SOCKS，但没装 socksio：重新运行安装或更新补齐依赖，或 pip install 'httpx[socks]'",
    "missing_package": "缺少依赖包：重新运行安装或更新补齐",
    "proxy_config": "请求没能发出：多为环境里的代理设置无效（如协议不受支持）",
    "os": "网络或系统调用出错",
    "other": "未归类的失败",
}
_UNKNOWN_FAILURE = "原因未知（记录早于本版本或格式不认识）"
# Exception type -> code; first match wins.
_FAILURE_CODES: tuple[tuple[type[BaseException] | tuple[type[BaseException], ...], str], ...] = (
    ((TimeoutError, httpx.TimeoutException), "timeout"),
    (httpx.ProxyError, "proxy"),
    (httpx.ConnectError, "connect"),
    (httpx.HTTPStatusError, "http_status"),
    (httpx.HTTPError, "http"),
    ((json.JSONDecodeError, UnusableReleaseError), "unusable_release"),
    (ImportError, "missing_package"),
    (ValueError, "proxy_config"),
    (OSError, "os"),
)


def _version(value: object) -> tuple[int, ...] | None:
    match = _VERSION.fullmatch(value) if isinstance(value, str) and len(value) < 64 else None
    return tuple(map(int, match.groups())) if match else None


def _failure_record(error: Exception) -> dict[str, str | int]:
    """What the cache keeps of a failure: its code, and the status of an HTTP error."""
    if isinstance(error, ImportError) and "socksio" in str(error):
        return {"error_code": "socks_without_socksio"}
    code = next((code for kinds, code in _FAILURE_CODES if isinstance(error, kinds)), "other")
    if isinstance(error, httpx.HTTPStatusError):
        return {"error_code": code, "http_status": error.response.status_code}
    return {"error_code": code}


def _failure_text(state: dict) -> tuple[str, str]:
    """(code, text) of a cached failure, from _FAILURE_TEXTS only: anything else reads as unknown."""
    code = state.get("error_code")
    if not isinstance(code, str) or code not in _FAILURE_TEXTS:
        return "unknown", _UNKNOWN_FAILURE
    status = state.get("http_status")
    if code == "http_status" and type(status) is int and 100 <= status <= 599:
        return code, f"{_FAILURE_TEXTS[code]}（HTTP {status}）"
    return code, _FAILURE_TEXTS[code]


def _parse_state(raw: str) -> dict:
    """The cached check if it is this source's and well formed, else {}."""
    state = json.loads(raw)
    if not isinstance(state, dict) or state.get("source") != RELEASE_API:
        return {}
    for key in ("attempted_at", "checked_at"):
        value = state.get(key, 0)
        if not isinstance(value, (int, float)) or not 0 <= value <= time.time() + 60:
            return {}
    return state if state.get("version") is None or _version(state["version"]) else {}


def notice_language(language: str | None = None, accept_language: str | None = None) -> str:
    """Resolve explicit locale first, then weighted supported HTTP languages."""
    if language:
        return "zh" if language.lower().replace("_", "-").split("-")[0] == "zh" else "en"
    candidates = []
    for item in (accept_language or "").split(","):
        parts = item.strip().split(";")
        tag = parts[0].lower().replace("_", "-").split("-")[0]
        quality = 1.0
        try:
            for parameter in parts[1:]:
                if parameter.strip().startswith("q="):
                    quality = float(parameter.strip()[2:])
        except ValueError:
            continue
        if tag in {"zh", "en"} and 0 < quality <= 1:
            candidates.append((quality, tag))
    return max(candidates, key=lambda item: item[0])[1] if candidates else "en"


class ReleaseChecker:
    """Share one check across callers and persist metadata across API restarts."""

    def __init__(self, cache: Path, *, transport: httpx.AsyncBaseTransport | None = None):
        self.cache = cache
        self.transport = transport
        self.lock = asyncio.Lock()
        self.state: dict | None = None

    async def _load(self) -> dict:
        try:
            path = anyio.Path(self.cache)
            if (await path.stat()).st_size > _MAX_CACHE_BYTES:
                return {}
            return _parse_state(await path.read_text())
        except (OSError, ValueError):
            return {}

    async def _save(self) -> None:
        path = anyio.Path(self.cache)
        temporary = anyio.Path(self.cache.with_suffix(f".{os.getpid()}.tmp"))
        try:
            await path.parent.mkdir(parents=True, exist_ok=True)
            await temporary.write_text(json.dumps(self.state))
            await temporary.replace(path)
        except OSError:
            pass  # An unwritable cache must not prevent a session from starting.

    async def _fetch(self) -> dict:
        # Bound the whole request (not just time between response chunks).
        with anyio.fail_after(1.0):
            async with httpx.AsyncClient(transport=self.transport, timeout=0.8) as client:
                async with client.stream("GET", RELEASE_API, headers={
                    "Accept": "application/vnd.github+json", "User-Agent": "AI-Team-OS-release-check",
                }) as response:
                    response.raise_for_status()
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 262144:
                            raise UnusableReleaseError("release response too large")
        release = json.loads(raw)
        if (not isinstance(release, dict) or release.get("draft") is not False
                or release.get("prerelease") is not False or not _version(release.get("tag_name"))):
            raise UnusableReleaseError("not a stable release")
        return release

    async def check(
        self, current_version: str, language: str = "en",
        installation: str | install_kind.InstallKind = "cc-source",
    ) -> ReleaseUpdateStatus:
        async with self.lock:
            if self.state is None:
                self.state = await self._load()
            now = time.time()
            ttl = FAILURE_TTL if self.state.get("failed") else SUCCESS_TTL
            age = now - self.state.get("attempted_at", 0)
            if not self.state or age < 0 or age >= ttl:
                try:
                    release = await self._fetch()
                    self.state = {"source": RELEASE_API, "version": release["tag_name"].lstrip("v"),
                                  "tag": release["tag_name"], "checked_at": now}
                    if downloads.complete(release):
                        self.state["desktop_tag"] = release["tag_name"]
                except Exception as error:
                    # Fail open on anything the fetch raises: the client is built from the
                    # process environment (proxy variables pull in optional packages, e.g. a
                    # SOCKS proxy without socksio raises ImportError), so the failure set cannot
                    # be enumerated. Cancellation is a BaseException and still propagates.
                    # The last good result stays, and only that; os_health_check shows why.
                    kept = {key: self.state[key] for key in _RESULT_KEYS if key in self.state}
                    self.state = {**kept, "failed": True, **_failure_record(error)}
                self.state.update(source=RELEASE_API, attempted_at=now)
                await self._save()
            state = dict(self.state)

        latest = state.get("version")
        result = ReleaseUpdateStatus(current_version=current_version, latest_version=latest,
                                     checked_at=state.get("checked_at"), stale=bool(state.get("failed")),
                                     language=notice_language(language))
        current, remote = _version(current_version), _version(latest)
        if current is None or remote is None:
            return result
        # Construct the URL locally; never inject release body/name/remote links into a prompt.
        tag = state.get("tag", "v" + latest)
        if _version(tag) != remote:
            tag = "v" + latest
        result.release_url = RELEASE_BASE + tag
        if not state.get("failed") and state.get("desktop_tag") == tag == "v" + latest and latest.isascii():
            result.desktop_downloads = downloads.links(latest)
        result.status = "update_available" if remote > current else "up_to_date" if remote == current else "ahead"
        if state.get("failed") and result.status == "up_to_date":
            result.status = "unknown"
        if result.status == "update_available":
            if installation == "codex":
                # The legacy endpoint only sends a host label for Codex.
                installation = await install_kind.detect("codex")
            elif isinstance(installation, str):
                installation = install_kind.InstallKind(installation)
            _render_notice(result, installation)
        return result


def _render_notice(result: ReleaseUpdateStatus, installation: install_kind.InstallKind) -> None:
    """Fill the legacy ``notice`` / ``additional_context`` fields from catalog entry E09.

    Hook copies that predate the notice ledger still read these two fields, so
    they keep working with the unified wording (plain text: E09 is uncoloured).
    """
    from aiteam.services.notices.catalog import CATALOG, render_entry

    rendered = render_entry(
        CATALOG["release_available"],
        variant=installation.variant,
        language=result.language,
        host=installation.host,
        params={
            "ver": f"v{result.latest_version}",
            "old": f"v{result.current_version}",
            "url": result.release_url or "",
        },
    )
    result.notice = rendered.plain
    stale = ""
    if result.stale:
        stale = (
            "\n上次检查的结果，当前暂无法联网核验。" if result.language == "zh"
            else "\nCached check; online verification is currently unavailable."
        )
    result.additional_context = rendered.model + stale


release_checker = ReleaseChecker(
    Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "ai-team-os" / "release-check.json"
)

_FAILED_HINT = (
    "检查失败时按上次成功检查的结果判断：其中的版本比当前新时仍出新版提示（E09），"
    "从没成功过或不比当前新时不出。按 error 排查；失败后 15 分钟内不再重试"
)


def check_summary() -> dict[str, Any]:
    """The last release check as its cache records it, for os_health_check; no network.

    Read from the file the API writes, so it answers with the API down. status: ok
    (the last attempt fetched a release), failed (it did not, with the reason; the
    update notice then rests on the last successful check, if any) or never (no
    usable record).
    """
    try:
        cache = release_checker.cache
        state = {} if cache.stat().st_size > _MAX_CACHE_BYTES else _parse_state(cache.read_text())
    except (OSError, ValueError):
        state = {}
    if not state:
        return {"status": "never"}
    summary = {
        "status": "failed" if state.get("failed") else "ok",
        "latest_version": state.get("version"),
        **{key: from_timestamp(state[key]).isoformat(timespec="seconds")
           for key in ("attempted_at", "checked_at") if key in state},
    }
    if state.get("failed"):
        code, text = _failure_text(state)
        summary.update(error_code=code, error=text, hint=_FAILED_HINT)
    return summary
