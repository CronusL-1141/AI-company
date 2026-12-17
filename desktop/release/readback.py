"""Verify delivery through the user-facing site, independently of the bucket's API."""

import hashlib
import http.client
import re
from urllib.parse import quote

_ORIGIN = "https://os.aiteamos.org"
_HEADERS = {
    # The site's edge may refuse a client without a name. This one says nothing about the operator.
    "User-Agent": "desktop-release/1",
    "Accept-Encoding": "identity",
    "Cache-Control": "no-cache",
}


class ReadbackError(RuntimeError):
    """Site delivery did not match the approved artifact."""


class Website:
    def __init__(self, invite: str, *, origin: str = _ORIGIN) -> None:
        if not invite or invite in {".", ".."} or "/" in invite or not invite.isprintable() or invite.strip() != invite:
            raise ValueError("请通过 AITEAM_DESKTOP_INVITE 提供有效的邀请码。")
        if origin != _ORIGIN and not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", origin):
            raise ValueError("Invalid desktop download origin")
        self._origin = origin
        self._invite = quote(invite, safe="")

    def artifact(self, key: str, entry: dict) -> None:
        prefix = f"/i/{self._invite}/" if key.startswith("installers/") else "/update/"
        self._check(prefix + entry["file"], entry["bytes"], entry["sha256"])

    def channel(self, key: str, raw: bytes) -> None:
        self._check("/" + key, len(raw), hashlib.sha256(raw).hexdigest(), manifest=True)

    def _check(self, path: str, size: int, expected: str, *, manifest: bool = False) -> None:
        # Never include the full path or a library exception in a diagnostic: it can contain the invitation.
        scheme, host = self._origin.split("://")
        client = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        connection = client(host, timeout=60)
        try:
            connection.request("GET", path, headers=_HEADERS)
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ReadbackError(f"站点回读失败（HTTP {response.status}），不跟随重定向。")
                if manifest and "no-store" not in {
                    part.strip().lower() for part in response.headers.get("Cache-Control", "").split(",")
                }:
                    raise ReadbackError("站点清单缺少 Cache-Control: no-store。")
                if response.length is not None and response.length != size:
                    raise ReadbackError("站点回读大小不符。")
                digest = hashlib.sha256()
                received = 0
                while chunk := response.read(1024 * 1024):
                    received += len(chunk)
                    if received > size:
                        raise ReadbackError("站点回读内容过大。")
                    digest.update(chunk)
                if received != size or digest.hexdigest() != expected:
                    raise ReadbackError("站点回读字节数或 SHA-256 不符。")
        except (OSError, http.client.HTTPException) as error:
            raise ReadbackError(f"站点回读失败（{type(error).__name__}）。") from None
        finally:
            connection.close()
