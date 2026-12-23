"""Sensitive files in `git add` (S3): keys and local configuration do not enter a repository."""

from __future__ import annotations

import logging
import re

from aiteam.services.tool_guard import shell_lexer as lx
from aiteam.services.tool_guard.places import git_invocations
from aiteam.services.tool_guard.verdicts import Refusal, RefusedError

logger = logging.getLogger(__name__)

# Only the path operands of a real `git add` are judged, read with the same
# lexer and executor table (lx.reads) S4 and S5 use. The old check matched
# substrings of the whole command line, so `.env` in a commit message, in an
# echo or grep pattern, or in `.env.example` blocked just as hard as the real
# file (measured: 27 blocks over two months, none of them a real secret; one
# of them made the agent throw away a legitimate template edit).
_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")
# `.env`, `.env.local`, and globs such as `.env*`; not `.environment.ts`.
_ENV_NAME_RE = re.compile(r"^\.env(?:$|[.*?\[])")
# Default ssh-keygen private key names; the `.pub` half of the pair is public.
_SSH_KEY_RE = re.compile(r"^id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?")
# `git stage` is git's built-in synonym for `git add`.
_ADD_VERBS = frozenset({"add", "stage"})
# A backslash in front of a path character is a Windows separator, not a shell
# escape: nobody escapes a plain letter on purpose, and Git Bash would drop the
# backslash, which turns `.\config\.env` into an operand that names no secret.
_BACKSLASH_SEPARATOR_RE = re.compile(r"\\(?=[\w.-])")


def _basename(operand: str) -> str:
    return operand.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()


def _sensitive_kind(operand: str) -> str | None:
    """Which sensitive pattern a `git add` path operand hits, judged on its basename."""
    base = _basename(operand)
    if not base or base.endswith(_TEMPLATE_SUFFIXES):
        return None
    if _ENV_NAME_RE.match(base):
        return ".env"
    key = _SSH_KEY_RE.match(base)
    if key and not base.endswith(".pub"):
        return key.group(0)
    for suffix in (".pem", ".key"):
        if base.endswith(suffix):
            return suffix
    return None


def _is_unseen(operand: str) -> bool:
    """True when the file a `git add` operand names only exists at runtime.

    Judged on the basename, like the sensitive check: `$DIR/app.py` still shows
    which file it is, `$F`, `$(cat list)` and `find`'s `{}` do not. A runtime
    name with a template suffix is a template whatever the variable holds.
    """
    if operand == _LIST_OPERAND:
        return True
    base = _basename(operand)
    if base.endswith(_TEMPLATE_SUFFIXES):
        return False
    return lx.is_indeterminate_token(base) or base.endswith(")")


# Stands for the paths a `git add` reads from stdin (`xargs git add`) or from a
# list file (`--pathspec-from-file`): real operands, just not on the command line.
_LIST_OPERAND = "xargs 或 --pathspec-from-file 传入的路径"


def _git_add_operands(cmd: str, base_cwd: str) -> list[str]:
    """Path operands of every `git add` the line runs, shell lines handed over included (lx.reads).

    Paths that arrive through xargs or `--pathspec-from-file` are represented
    by one `_LIST_OPERAND`. A parser defect ends the reading where it stands,
    keeping what was read so far.
    """
    operands: list[str] = []
    try:
        for words, runs in lx.reads(_BACKSLASH_SEPARATOR_RE.sub("/", cmd)):
            via_xargs = any("xargs" in run.via for run in runs)
            for call in git_invocations(words, base_cwd, runs):
                if not call.args or call.args[0] not in _ADD_VERBS:
                    continue
                flags, paths = lx.split_flags_operands(call.args[1:])
                operands.extend(paths)
                if via_xargs or any(f.startswith("--pathspec-from-file") for f in flags):
                    operands.append(_LIST_OPERAND)
    except Exception:  # noqa: BLE001 - S4 and S5 after it must still run
        logger.exception("secret file check: the line was read only in part")
    return operands


def check(cmd: str, base_cwd: str) -> list[str]:
    """S3: refuse a `git add` of secret-bearing files (RefusedError); returns advisories otherwise.

    Operands that only exist at runtime (`$FILE`, `xargs git add`, `find -exec
    git add {}`) are never refused on a guess; they get one advisory, since the
    file names this check exists for cannot be seen. A command S3 cannot see as
    a `git add` at all (`eval "$CMD"`) gets nothing: a reminder on every eval
    would be noise.
    """
    warnings: list[str] = []
    unseen: list[str] = []
    for operand in _git_add_operands(cmd, base_cwd):
        kind = _sensitive_kind(operand)
        if kind:
            raise RefusedError(Refusal(
                f"[OS BLOCK] 拒绝 git add 敏感文件 {operand}（命中 {kind}）："
                "密钥与本地配置不进版本库。模板文件请用 .example/.sample/.template/.dist 后缀；"
                "确需提交请由用户本人手动执行，不要重放这条被拦的命令。",
                "blocked_secret_add", {"file": operand}))
        if _is_unseen(operand):
            if operand not in unseen:
                unseen.append(operand)
            continue
        if "credentials" in operand.lower():
            # A name, not proof of a secret: warn, never block.
            warnings.append(
                f"[安全] 安全：git add 的目标 {operand} 像凭据文件，"
                "请确认它不含密钥且已在 .gitignore 中"
            )
    if unseen:
        warnings.append(
            f"[安全] 注意：git add 的目标要到运行时才确定（{'、'.join(unseen)}），"
            "敏感文件拦截看不到真实文件名，请确认其中没有 .env、私钥或 .pem/.key 文件"
        )
    return warnings
