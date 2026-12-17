"""Read publisher-only R2 credentials without evaluating or logging file contents."""

import os
import re
import stat
from pathlib import Path

_KEYS = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
_FILE_LIMIT = 4096


class CredentialsError(RuntimeError):
    """Invalid or inaccessible publisher credentials."""


def _private_file() -> dict[str, str]:
    if os.name != "posix":
        raise CredentialsError("请通过三个 R2 环境变量提供上传凭据。")
    path = Path.home() / ".config/cloudflare/ai-team-os-r2.env"
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise CredentialsError("凭据文件必须是当前用户所有的 0600 普通文件。")
            body = source.read(_FILE_LIMIT + 1)
        lines = body.decode("ascii").splitlines()
        if len(body) > _FILE_LIMIT or len(lines) != len(_KEYS):
            raise CredentialsError("凭据文件只收三行 R2 配置。")
        return dict(line.split("=", 1) for line in lines)
    except (OSError, ValueError):
        raise CredentialsError("请检查 R2 凭据文件的位置、权限和三行 KEY=VALUE 配置。") from None


def r2_credentials() -> tuple[str, str, str]:
    values = {name: os.environ[name] for name in _KEYS if name in os.environ}
    if not values:
        values = _private_file()
    if set(values) != set(_KEYS):
        raise CredentialsError("R2 的三个字段必须来自同一个完整的配置来源。")
    account, access, secret = (values[name] for name in _KEYS)
    if not re.fullmatch("[a-fA-F0-9]{32}", account) or not re.fullmatch("[a-zA-Z0-9_-]+", access):
        raise CredentialsError("请检查 R2 账号标识和访问标识。")
    if not re.fullmatch("[a-zA-Z0-9_+/=-]+", secret):
        raise CredentialsError("请检查 R2 密钥格式。")
    return f"https://{account.lower()}.r2.cloudflarestorage.com", access, secret
