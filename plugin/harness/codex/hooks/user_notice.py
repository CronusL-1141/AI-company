#!/usr/bin/env python3
"""AI Team OS - the one place hook scripts write user-visible lines.

Every line a hook shows the user (a ``systemMessage``) leaves through ``emit``
in this file, so the rules that make those lines readable are enforced once:
the ``[AI Team OS] `` prefix, at most 160 display columns, no Markdown or URL,
colour only on the CLI, one JSON document per hook process, and the host's
field whitelist (Codex rejects the whole document when it meets a field it
does not know). ``scripts/check_user_notice_exit.py`` (I22) fails the build
when another hook writes ``systemMessage`` or user-facing wording itself.

The notice sources are:

* ``fetch_pending`` asks the OS API (``POST /api/notices/pending``) which
  ledger notices this exit should show. The API renders them; this file only
  validates and writes. It also carries this host's local records (lines this
  file rendered on its own, delivery ids already written) so the ledger and the
  Dashboard see them.
* ``LOCAL_CATALOG`` holds the notices a hook must render without the API:
  blocks (the hook exits 2 before any HTTP), install progress, and "the API is
  down" or still starting. Its texts are a verbatim copy of the API catalog's
  local entries; ``tests/unit/hooks/test_user_notice_catalog_parity.py``
  compares the two.
* A service can refuse the interface before a notice fetch reaches the ledger.
  Its repair guidance is rendered and deduplicated here as well.

Blocks follow what Claude Code 2.1.281 shows. A PreToolUse block always appears
as one red "PreToolUse:<tool> hook error: <reason>" line, whatever the output
form, so ``emit_block`` makes the reason the user line and sends no
systemMessage. A Stop block shows the red line as a systemMessage and hands the
model its reason as additionalContext, which the host shows as "Stop hook
feedback" (a decision:block reason shows as "Stop hook error").

Shared core, like ``hook_core.py``: the copies in ``plugin/hooks``,
``src/aiteam/hooks`` and ``plugin/harness/codex/hooks`` are byte-identical (I1).
It is not a Codex support module.

Standard library only, and importable on old interpreters: ``auto_install``
loads it to explain that the interpreter is too old.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import sys
import time
import unicodedata
import uuid
from pathlib import Path
from typing import NamedTuple

try:
    import fcntl
except ImportError:  # Windows: no flock, the session record is written without the folder lock
    fcntl = None

PREFIX = "[AI Team OS] "
MAX_COLUMNS = 160
CONTRACT_REFUSED = "contract_refused"

# Test seam: a non-empty value replaces the OS data directory. Hooks never set it.
STATE_DIR_OVERRIDE = ""

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ELLIPSIS = "…"
_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")
# "{n?one|other}": same count agreement as aiteam.services.notices.render.
_PLURAL_RE = re.compile(r"\{([a-z_]+)\?([^|{}]*)\|([^|{}]*)\}")
_FG_RESET = "\x1b[39m"
_KIND_COLOR = {
    "action": "\x1b[33m",
    "decision": "\x1b[33m",
    "blocked": "\x1b[31m",
    "done": "\x1b[32m",
}
_FORBIDDEN = ("**", "`", "](", "http")
_URL_SCHEME_RE = re.compile(r"(?i)https?://")
_STARS_RE = re.compile(r"\*{2,}")
_ASSISTANT = {"cc": "Claude", "codex": "Codex"}
_HOST_APP = {"cc": "Claude Code", "codex": "Codex"}

# Per host and event, the output fields a hook may send. PreToolUse carries a
# model-only context as well, so a warning and a user line fit one document; a
# block adds the deny decision and its reason (emit_block). Stop carries its
# reason for the model as additionalContext, never decision:block. PostToolUse
# carries a foreground sub-agent's watermark (agent_watermark.py) both ways.
_CC_FIELDS = {
    "SessionStart": frozenset({"systemMessage", "additionalContext"}),
    "UserPromptSubmit": frozenset({"systemMessage", "additionalContext"}),
    "PreToolUse": frozenset({"systemMessage", "additionalContext", "permissionDecision",
                             "permissionDecisionReason"}),
    "PostToolUse": frozenset({"systemMessage", "additionalContext"}),
    "Stop": frozenset({"systemMessage", "additionalContext"}),
}
# The fields above that live inside hookSpecificOutput rather than at the top level.
_CC_SPECIFIC = frozenset({"additionalContext", "permissionDecision", "permissionDecisionReason"})
_CODEX_TOP_LEVEL = frozenset({"continue", "stopReason", "suppressOutput", "systemMessage"})

# Local record file: one JSON object per line, appended with O_APPEND.
_RECORD_MAX_BYTES = 1024
_DEDUP_SCAN_BYTES = 64 * 1024
_ROTATE_BYTES = 1024 * 1024
_IMPORT_MAX_RECORDS = 200
_IMPORT_MAX_BYTES = 256 * 1024
_IMPORTED_KINDS = frozenset({"emitted", "local_notice", "consent", "notice_dismiss"})
# Immediate lines (branch switched): one per key per session, and at most this
# many per session; beyond it they are recorded but not shown. A PreToolUse block
# reason is not one of them: the host shows a reason with every block, so
# emit_block states it every time.
_IMMEDIATE_IDS = frozenset({"branch_switched"})
IMMEDIATE_SESSION_CAP = 5
# Install state older than this is a killed attempt, not one in progress.
INSTALL_STALE_S = 300

# Model-note frames, same sentences as aiteam.services.notices.render. {line} is
# the plain user line (prefix included).
MODEL_HEADER = {
    ("zh", True): "AI Team OS 刚在界面上向用户显示了以下提示（systemMessage 不进你的上下文，这里是原文）：{line}",
    ("zh", False): "AI Team OS 尝试向用户显示以下提示，界面可能没有显示：{line}",
    ("en", True): (
        "AI Team OS just showed the user this notice "
        "(systemMessage does not reach your context; this is the original text): {line}"
    ),
    ("en", False): "AI Team OS tried to show the user this notice; the interface may not have displayed it: {line}",
}
MODEL_CLOSING = {
    "zh": "用户问起或说出动作句时再处理，不必主动复述。",
    "en": "Act on it when the user asks or says the action phrase; do not repeat it unprompted.",
}

# Entries a hook renders without the API: a verbatim copy of the local entries
# of aiteam.services.notices.catalog (the parity test renders both and compares).
# params: name -> maximum characters; tail_params keep the end of a long value.
# frame: "notice" = header + note + closing, "raw" = note alone.
LOCAL_CATALOG = {
    "api_down": {
        "kind": "action",
        "frame": "notice",
        "params": {},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": (
                        "服务未启动，任务墙与记忆暂不可用。重启 {host_app}，或对 {assistant} "
                        "说「重启 OS 服务」"
                    ),
                    "en": (
                        "Service is not running, so tasks and memory are unavailable. Restart "
                        "{host_app} or tell {assistant} \"restart OS service\""
                    ),
                },
                "model": {
                    "zh": (
                        "OS 的 MCP 工具可用时调用 os_restart_api；不可用时请用户重启 {host_app}。"
                        "不要手动再起一个 uvicorn 实例：它会和自动拉起的实例并存，造成重复唤醒。"
                    ),
                    "en": (
                        "If the OS MCP tools are available, call os_restart_api; otherwise ask the "
                        "user to restart {host_app}. Do not start another uvicorn instance by hand: "
                        "it would run next to the auto-started one and cause duplicate wakes."
                    ),
                },
            },
        },
    },
    "install_in_progress": {
        "kind": "status",
        "frame": "notice",
        "params": {"attempt": 4},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "正在安装依赖（第 {attempt} 次），装好之前 OS 工具不可用",
                    "en": (
                        "Installing dependencies (attempt {attempt}). OS tools are unavailable until "
                        "it finishes"
                    ),
                },
                "model": {
                    "zh": (
                        "依赖安装在后台进行，OS 的 MCP 工具暂不可用；不要自己去跑 pip。次数大于 1 "
                        "说明上一次安装被宿主超时中断。"
                    ),
                    "en": (
                        "Dependencies are installing in the background and the OS MCP tools are "
                        "unavailable meanwhile; do not run pip yourself. An attempt above 1 means "
                        "the previous run was cut off by the host timeout."
                    ),
                },
            },
        },
    },
    "install_done": {
        "kind": "done",
        "frame": "notice",
        "params": {"ver": 12, "dir": 40},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "{ver} 已装好，重启 Claude Code 后生效",
                    "en": "{ver} installed. Restart Claude Code to load it",
                },
                "model": {
                    "zh": (
                        "重启之前 OS 工具不在工具列表里，属正常；重启后可以用 /os-help 看 OS "
                        "能做什么。"
                    ),
                    "en": (
                        "Until the restart the OS tools are missing from the tool list, which is "
                        "expected; after it, /os-help shows what OS can do."
                    ),
                },
            },
            "user": {
                "user": {
                    "zh": "{ver} 已装进你的用户目录 {dir}，重启 Claude Code 后生效",
                    "en": (
                        "{ver} installed in your user directory, {dir}. Restart Claude Code to "
                        "load it"
                    ),
                },
                "model": {
                    "zh": (
                        "系统 Python 不接受 pip 装包（PEP 668），所以装在用户目录，没有改动系统 Python "
                        "的文件。aiteam 命令在 {dir}/bin 里，不一定在 PATH 上。重启之前 OS "
                        "工具不在工具列表里，属正常；重启后可以用 /os-help 看 OS 能做什么。"
                    ),
                    "en": (
                        "The system Python takes no packages from pip (PEP 668), so they went into "
                        "the user's own directory and nothing of that Python's was changed. The "
                        "aiteam command is in {dir}/bin, which may not be on PATH. Until the "
                        "restart the OS tools are missing from the tool list, which is expected; "
                        "after it, /os-help shows what OS can do."
                    ),
                },
            },
        },
    },
    "install_upgraded": {
        "kind": "done",
        "frame": "notice",
        "params": {"ver": 12, "old": 12},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "已升级到 {ver}（原 {old}），重启 Claude Code 后生效",
                    "en": "Upgraded to {ver} (was {old}). Restart Claude Code to apply",
                },
                "model": {
                    "zh": (
                        "磁盘上的包已是新版；运行中的服务可能还是旧版，"
                        "重启后若仍落后会再出服务版本提示。"
                    ),
                    "en": (
                        "The package on disk is the new version; the running service may still be "
                        "the old one, and a service-version notice follows after the restart if it "
                        "still lags."
                    ),
                },
            },
        },
    },
    "install_failed": {
        "kind": "action",
        "frame": "notice",
        "params": {"py": 12},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "依赖安装失败：原因未识别。对 {assistant} 说「诊断 OS 安装」",
                    "en": (
                        "Dependency install failed: unrecognized error. Tell {assistant} \"diagnose "
                        "OS install\""
                    ),
                },
                "model": {
                    "zh": (
                        "查看 auto_install 的输出与 hook 日志找出原因，再给出修复步骤。诊断本身只读，"
                        "任何修复都要用户确认。"
                    ),
                    "en": (
                        "Read the auto_install output and hook log to find the cause, then propose "
                        "fix steps. Diagnosis is read-only; any fix needs the user's confirmation."
                    ),
                },
            },
            "unknown": {
                "user": {
                    "zh": "依赖安装失败：原因未识别。对 {assistant} 说「诊断 OS 安装」",
                    "en": (
                        "Dependency install failed: unrecognized error. Tell {assistant} \"diagnose "
                        "OS install\""
                    ),
                },
                "model": {
                    "zh": (
                        "查看 auto_install 的输出与 hook 日志找出原因，再给出修复步骤。诊断本身只读，"
                        "任何修复都要用户确认。"
                    ),
                    "en": (
                        "Read the auto_install output and hook log to find the cause, then propose "
                        "fix steps. Diagnosis is read-only; any fix needs the user's confirmation."
                    ),
                },
            },
            "pep668": {
                "user": {
                    "zh": (
                        "依赖安装失败：系统 Python 禁止 pip 安装（PEP 668）。对 {assistant} 说「诊断 "
                        "OS 安装」"
                    ),
                    "en": (
                        "Dependency install failed: system Python blocks pip (PEP 668). Tell "
                        "{assistant} \"diagnose OS install\""
                    ),
                },
                "model": {
                    "zh": (
                        "换一个允许安装的 Python 解释器；只有在用户明确同意、并讲清风险之后，"
                        "才可以用 --break-system-packages。诊断本身只读，任何修复都要用户确认。"
                    ),
                    "en": (
                        "Switch to a Python interpreter that allows installs; use "
                        "--break-system-packages only after the user explicitly agrees and the risk "
                        "is explained. Diagnosis is read-only; any fix needs the user's confirmation."
                    ),
                },
            },
            "python_old": {
                "user": {
                    "zh": (
                        "依赖安装失败：Python 版本低于 3.11（当前 {py}）。对 {assistant} 说「诊断 OS "
                        "安装」"
                    ),
                    "en": (
                        "Dependency install failed: Python {py} is older than 3.11. Tell {assistant} "
                        "\"diagnose OS install\""
                    ),
                },
                "model": {
                    "zh": (
                        "安装 Python 3.11 及以上版本后重启 Claude Code。诊断本身只读，"
                        "任何修复都要用户确认。"
                    ),
                    "en": (
                        "Install Python 3.11 or newer, then restart Claude Code. Diagnosis is "
                        "read-only; any fix needs the user's confirmation."
                    ),
                },
            },
            "no_git": {
                "user": {
                    "zh": "依赖安装失败：未找到 git。对 {assistant} 说「诊断 OS 安装」",
                    "en": (
                        "Dependency install failed: git not found. Tell {assistant} \"diagnose OS "
                        "install\""
                    ),
                },
                "model": {
                    "zh": (
                        "macOS 上运行 xcode-select --install，或用系统包管理器安装 git。"
                        "诊断本身只读，任何修复都要用户确认。"
                    ),
                    "en": (
                        "On macOS run xcode-select --install, or install git with the system package "
                        "manager. Diagnosis is read-only; any fix needs the user's confirmation."
                    ),
                },
            },
            "network": {
                "user": {
                    "zh": "依赖安装失败：网络不通。对 {assistant} 说「诊断 OS 安装」",
                    "en": (
                        "Dependency install failed: network unreachable. Tell {assistant} \"diagnose "
                        "OS install\""
                    ),
                },
                "model": {
                    "zh": "检查网络或代理后稍后重试。诊断本身只读，任何修复都要用户确认。",
                    "en": (
                        "Check the network or proxy and retry later. Diagnosis is read-only; any fix "
                        "needs the user's confirmation."
                    ),
                },
            },
        },
    },
    "orphan_main_chain": {
        "kind": "action",
        "frame": "notice",
        "params": {},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "插件已卸载或停用，但全局 hook 仍在运行。对 {assistant} 说「清理 OS 残留」",
                    "en": (
                        "The plugin is removed or disabled, but its global hooks still run. Tell "
                        "{assistant} \"clean up OS leftovers\""
                    ),
                },
                "model": {
                    "zh": (
                        "运行 Claude Code 配置目录（默认 ~/.claude）下的 "
                        "hooks/ai-team-os/uninstall_main_chain.py：先不带参数预览，"
                        "把将要删除的条目原样给用户看；用户确认后，再带 --apply <token> --user-quote "
                        "\"<用户原话>\" 执行。如果插件只是停用，先问用户要不要重新启用。"
                    ),
                    "en": (
                        "Run hooks/ai-team-os/uninstall_main_chain.py under the Claude Code config "
                        "folder (default ~/.claude): first without arguments to preview, show the "
                        "user exactly what would be removed, and only after they confirm run it with "
                        "--apply <token> --user-quote \"<the user's words>\". If the plugin is only "
                        "disabled, first ask whether to enable it again."
                    ),
                },
            },
        },
    },
    "installed_copy_synced": {
        "kind": "done",
        "frame": "notice",
        "params": {"n": 4},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "已自动同步 {n} 个落后的 hook 副本，即刻生效",
                    "en": "Synced {n} outdated hook {n?copy. It takes|copies. They take} effect now",
                },
                "model": {
                    "zh": "hook 在下一次调用时就读新文件，无需任何操作。",
                    "en": "Hooks read the new files on their next run; nothing to do.",
                },
            },
        },
    },
    "branch_switched": {
        "kind": "action",
        "frame": "notice",
        "params": {"repo": 16, "ob": 20, "nb": 20},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": (
                        "{repo} 的分支已从 {ob} 换成 {nb}，可能有别的会话在用这个目录。对 "
                        "{assistant} 说「查分支变更」"
                    ),
                    "en": (
                        "{repo} switched from {ob} to {nb}; another session may be using it. Tell "
                        "{assistant} \"check branch change\""
                    ),
                },
                "model": {
                    "zh": (
                        "运行 git -C <仓库> reflog -n 10 和 git worktree list 查清是谁换的；"
                        "不要自动切回；建议按多会话纪律另开独立的 worktree。"
                    ),
                    "en": (
                        "Run git -C <repo> reflog -n 10 and git worktree list to find who switched "
                        "it; do not switch back automatically; suggest a separate worktree per the "
                        "multi-session rule."
                    ),
                },
            },
        },
    },
    "blocked_secret_add": {
        "kind": "blocked",
        "frame": "raw",
        "params": {"file": 32},
        "tail_params": ("file",),
        "variants": {
            "": {
                "user": {
                    "zh": "已拦截这条 git add：含敏感文件 {file}，命令未执行",
                    "en": (
                        "Blocked this git add: it includes a sensitive file ({file}). The command "
                        "did not run"
                    ),
                },
                "model": {
                    "zh": "拦截理由随工具结果送达，完整原因与下一步见同时送达的 [OS BLOCK] 说明。",
                    "en": (
                        "The block reason arrives with the tool result; the [OS BLOCK] note delivered "
                        "with it gives the full cause and the next step."
                    ),
                },
            },
        },
    },
    "blocked_teardown": {
        "kind": "blocked",
        "frame": "raw",
        "params": {"target": 32},
        "tail_params": ("target",),
        "variants": {
            "": {
                "user": {
                    "zh": "已拦截删除：{target} 有未保存的工作，删了找不回，命令未执行",
                    "en": (
                        "Blocked a deletion: {target} has unsaved work that would be lost. The "
                        "command did not run"
                    ),
                },
                "model": {
                    "zh": "拦截理由随工具结果送达，完整原因与下一步见同时送达的 [OS BLOCK] 说明。",
                    "en": (
                        "The block reason arrives with the tool result; the [OS BLOCK] note delivered "
                        "with it gives the full cause and the next step."
                    ),
                },
            },
            "unsaved": {
                "user": {
                    "zh": "已拦截删除：{target} 有未保存的工作，删了找不回，命令未执行",
                    "en": (
                        "Blocked a deletion: {target} has unsaved work that would be lost. The "
                        "command did not run"
                    ),
                },
                "model": {
                    "zh": "拦截理由随工具结果送达，完整原因与下一步见同时送达的 [OS BLOCK] 说明。",
                    "en": (
                        "The block reason arrives with the tool result; the [OS BLOCK] note delivered "
                        "with it gives the full cause and the next step."
                    ),
                },
            },
            "timeout": {
                "user": {
                    "zh": "已拦截删除：安全检查超时，没能确认 {target} 可以安全删除，命令未执行",
                    "en": (
                        "Blocked a deletion: the safety check timed out before {target} was "
                        "confirmed safe. The command did not run"
                    ),
                },
                "model": {
                    "zh": "拦截理由随工具结果送达，完整原因与下一步见同时送达的 [OS BLOCK] 说明。",
                    "en": (
                        "The block reason arrives with the tool result; the [OS BLOCK] note delivered "
                        "with it gives the full cause and the next step."
                    ),
                },
            },
            "unverified": {
                "user": {
                    "zh": "已拦截删除：没能确认 {target} 可以安全删除，命令未执行",
                    "en": (
                        "Blocked a deletion: {target} could not be confirmed safe to delete. The "
                        "command did not run"
                    ),
                },
                "model": {
                    "zh": "拦截理由随工具结果送达，完整原因与下一步见同时送达的 [OS BLOCK] 说明。",
                    "en": (
                        "The block reason arrives with the tool result; the [OS BLOCK] note delivered "
                        "with it gives the full cause and the next step."
                    ),
                },
            },
        },
    },
    "blocked_foreign_branch": {
        "kind": "blocked",
        "frame": "raw",
        "params": {"branch": 20},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "已拦截提交：分支 {branch} 正被另一个会话使用，命令未执行",
                    "en": (
                        "Blocked a commit: branch {branch} is in use by another session. The command "
                        "did not run"
                    ),
                },
                "model": {
                    "zh": "拦截理由随工具结果送达，完整原因与下一步见同时送达的 [OS BLOCK] 说明。",
                    "en": (
                        "The block reason arrives with the tool result; the [OS BLOCK] note delivered "
                        "with it gives the full cause and the next step."
                    ),
                },
            },
            "unresolved": {
                "user": {
                    "zh": "已拦截提交：没能确定提交会落在哪个仓库或分支，命令未执行",
                    "en": (
                        "Blocked a commit: could not tell which repository or branch it would land on. "
                        "The command did not run"
                    ),
                },
                "model": {
                    "zh": "拦截理由随工具结果送达，完整原因与下一步见同时送达的 [OS BLOCK] 说明。",
                    "en": (
                        "The block reason arrives with the tool result; the [OS BLOCK] note delivered "
                        "with it gives the full cause and the next step."
                    ),
                },
            },
        },
    },
    # Retired 2026-12-06 (E21): no hook emits it since the dispatch-model gate was removed.
    # Kept verbatim with the API catalog entry, which still renders rows recorded before.
    "blocked_dispatch_model": {
        "kind": "blocked",
        "frame": "raw",
        "params": {},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "已拦截派工：没有写明模型档位，{assistant} 需补上后重派",
                    "en": (
                        "Blocked a dispatch: no model tier was given. {assistant} must add it and "
                        "dispatch again"
                    ),
                },
                "model": {
                    "zh": "拦截理由随工具结果送达，完整原因与下一步见同时送达的 [OS BLOCK] 说明。",
                    "en": (
                        "The block reason arrives with the tool result; the [OS BLOCK] note delivered "
                        "with it gives the full cause and the next step."
                    ),
                },
            },
            "no_reason": {
                "user": {
                    "zh": "已拦截派工：用 fable 或 fork 派工没有写理由，{assistant} 需补上后重派",
                    "en": (
                        "Blocked a dispatch: a fable or fork dispatch gave no reason. {assistant} "
                        "must add it and dispatch again"
                    ),
                },
                "model": {
                    "zh": "拦截理由随工具结果送达，完整原因与下一步见同时送达的 [OS BLOCK] 说明。",
                    "en": (
                        "The block reason arrives with the tool result; the [OS BLOCK] note delivered "
                        "with it gives the full cause and the next step."
                    ),
                },
            },
        },
    },
    # Retired in v1.19.0 (E22) with the Stop guard: nothing emits it. Kept verbatim with
    # the API catalog entry, which still renders rows recorded before.
    "blocked_turn_end": {
        "kind": "blocked",
        "frame": "raw",
        "params": {"n": 4},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "还有 {n} 项在后台运行，已拦下收工让 {assistant} 继续等；说「停」即可结束",
                    "en": (
                        "{n} {n?task is|tasks are} still running in the background, so {assistant} keeps "
                        "waiting. Say \"stop\" to end"
                    ),
                },
                "model": {
                    "zh": "后台还有 {n} 项在运行，{assistant} 继续等待；用户说「停」即结束。",
                    "en": (
                        "{n} background {n?task is|tasks are} still running, so {assistant} keeps waiting. "
                        "The user can say \"stop\" to end."
                    ),
                },
            },
        },
    },
    "api_starting": {
        "kind": "status",
        "frame": "notice",
        "params": {},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "OS 服务正在启动（MCP 会自动拉起，通常几秒）",
                    "en": "OS service is starting (MCP launches it automatically, usually within seconds)",
                },
                "model": {
                    "zh": (
                        "服务由 MCP 自动拉起，通常几秒内就绪，不要马上调用 os_restart_api。用户发下一条消息时 "
                        "OS 会再检查：已就绪就补上本次启动没能注入的内容，仍连不上才提示重启。"
                    ),
                    "en": (
                        "MCP launches the service automatically and it is usually up within seconds, so do not "
                        "call os_restart_api right away. OS checks again at the user's next message: once the "
                        "service is up it adds what this start could not inject, and only if it is still "
                        "unreachable does a restart notice follow."
                    ),
                },
            },
        },
    },
    "data_dir_missing": {
        "kind": "action",
        "frame": "notice",
        "params": {"target": 300, "found": 300},
        "tail_params": ("found", "target"),
        "variants": {
            "": {
                "user": {
                    "zh": "找不到 OS 数据目录，服务无法启动；没有新建空库。对 {assistant} 说「查找 OS 数据」",
                    "en": (
                        "OS data folder not found, so the service cannot start; no empty database was created. Tell "
                        '{assistant} "find OS data"'
                    ),
                },
                "model": {
                    "zh": (
                        "默认位置（{target}）与旧位置都没有 OS 数据目录。按约定运行期不新建空库："
                        "空库会被当成「没有数据」。运行 aiteam paths --locate（或 python3 -m aiteam.paths --locate）"
                        "，把检查过的位置与结果原样给用户看。数据若在别处，经用户同意把那个目录移到 {target}，"
                        "再请用户重启 {host_app}；不要新建空库，也不要重装覆盖。"
                    ),
                    "en": (
                        "There is no OS data folder at the default location ({target}) or the old one. By design "
                        'nothing creates an empty database at run time: an empty one would read as "no data". Run '
                        "aiteam paths --locate (or python3 -m aiteam.paths --locate) and show the user the places "
                        "checked and what was found, as printed. If the data is elsewhere, move that folder to "
                        "{target} once the user agrees, then ask them to restart {host_app}. Do not create an empty "
                        "database or reinstall over it."
                    ),
                },
            },
            "found": {
                "user": {
                    "zh": "OS 数据目录不在原处，服务无法启动；没有新建空库。对 {assistant} 说「查找 OS 数据」",
                    "en": (
                        "The OS data folder is not where it was, so the service cannot start; no empty database was "
                        'created. Tell {assistant} "find OS data"'
                    ),
                },
                "model": {
                    "zh": (
                        "数据库在 {found}，多半是 Claude Code 配置目录被整体搬走时一起带走的。运行 aiteam paths "
                        "--locate（或 python3 -m aiteam.paths --locate），把结果原样给用户看；经用户同意，把 {found} "
                        "所在的目录移到 {target}，再请用户重启 {host_app}。不要新建空库，也不要重装覆盖。"
                    ),
                    "en": (
                        "The database is at {found}, most likely carried along when the Claude Code config folder "
                        "was moved as a whole. Run aiteam paths --locate (or python3 -m aiteam.paths --locate) and "
                        "show the user the result as printed; once they agree, move the folder holding {found} to "
                        "{target}, then ask them to restart {host_app}. Do not create an empty database or reinstall "
                        "over it."
                    ),
                },
            },
        },
    },
    "data_dir_conflict": {
        "kind": "action",
        "frame": "notice",
        "params": {"used": 300, "other": 300, "detail": 600},
        "tail_params": ("other", "used"),
        "variants": {
            "": {
                "user": {
                    "zh": "OS 数据有两份，只有一份在用。对 {assistant} 说「核对 OS 数据」",
                    "en": (
                        'There are two copies of the OS data and only one is in use. Tell {assistant} "check OS data"'
                    ),
                },
                "model": {
                    "zh": (
                        "两处都有 OS 数据库：在用的是 {used}，另一份在 {other}（{detail}）。运行 aiteam paths，"
                        "把两处的大小、修改时间与 user_version 原样给用户看，由用户决定保留哪一份；不要删除、"
                        "覆盖或合并任何一份。"
                    ),
                    "en": (
                        "Two places hold an OS database: {used} is in use, the other is {other} ({detail}). Run "
                        "aiteam paths and show the user both places' size, modification time and user_version as "
                        "printed; let the user decide which one to keep. Do not delete, overwrite or merge either."
                    ),
                },
            },
            "env": {
                "user": {
                    "zh": "AITEAM_DATA_DIR 指向的目录里没有数据库，OS 数据在别处。对 {assistant} 说「核对 OS 数据」",
                    "en": (
                        "AITEAM_DATA_DIR points to a folder without a database while the OS data is elsewhere. Tell "
                        '{assistant} "check OS data"'
                    ),
                },
                "model": {
                    "zh": (
                        "环境变量 AITEAM_DATA_DIR 指向 {used}，那里没有数据库；数据库在 {other}（{detail}）。"
                        "服务会在 {used} 新建一个空库。把情况原样告诉用户：这个变量多半是测试或临时工具留下的，"
                        "用户确认后去掉它，再请用户重启 {host_app}。"
                    ),
                    "en": (
                        "AITEAM_DATA_DIR points to {used}, which holds no database; the database is at {other} "
                        "({detail}). The service would start a new, empty one at {used}. Tell the user as it is: the "
                        "variable is most likely left over from a test or a tool; once they confirm, unset it and "
                        "ask them to restart {host_app}."
                    ),
                },
            },
        },
    },
    "data_dir_split": {
        "kind": "action",
        "frame": "notice",
        "params": {"hook": 300, "api": 300},
        "tail_params": ("api", "hook"),
        "variants": {
            "": {
                "user": {
                    "zh": "本会话与正在运行的 OS 服务用的不是同一个数据目录。对 {assistant} 说「重启 OS 服务」",
                    "en": (
                        "This session and the running OS service use different data folders. Tell {assistant} "
                        '"restart OS service"'
                    ),
                },
                "model": {
                    "zh": (
                        "本会话解析到的数据目录是 {hook}，正在运行的 OS 服务用的是 {api}，两边会读写不同的库。OS 的 "
                        "MCP 工具可用时调用 os_restart_api，让服务按本会话的环境重新解析；之后仍不一致就运行 aiteam "
                        "paths，把输出原样给用户看。"
                    ),
                    "en": (
                        "This session resolves the data folder {hook}, but the running OS service uses {api}, so the "
                        "two read and write different databases. If the OS MCP tools are available, call "
                        "os_restart_api so the service resolves it again under this session's environment; if they "
                        "still differ, run aiteam paths and show the user the output as printed."
                    ),
                },
            },
        },
    },

    "data_dir_migrating": {
        "kind": "status",
        "frame": "notice",
        "params": {"started": 8, "pid": 10},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "OS 数据目录正在迁移（{started} 开始，进程 {pid}），完成前本会话暂不连 OS 服务",
                    "en": (
                        "OS data is being moved (started {started}, process {pid}); this session stays off the OS "
                        "service until it finishes"
                    ),
                },
                "model": {
                    "zh": (
                        "用户触发的更新或手动命令正在迁移 OS 数据目录，期间 OS 服务短暂停止，通常一分钟内结束。"
                        "不要调用 os_restart_api，也不要手动启动服务：迁移最后会自己把服务拉起来。用户下一条消息时 "
                        "OS 会再检查。"
                    ),
                    "en": (
                        "An update or a manual command the user started is moving the OS data folder; the OS service "
                        "is stopped meanwhile, usually for less than a minute. Do not call os_restart_api or start "
                        "the service by hand: the migration starts it again at the end. OS checks again at the "
                        "user's next message."
                    ),
                },
            },
        },
    },
    "notices_delayed": {
        "kind": "status",
        "frame": "notice",
        "params": {},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "OS 提示暂时取不到，会在后续消息里补发",
                    "en": "OS notices cannot be fetched right now; they will be added with a later message",
                },
                "model": {
                    "zh": (
                        "OS 的提示账本连续取不到（超时、连接重置或出错）。欠下的启动提示与本条消息的提示会随之后的"
                        "消息补发，不必马上重启服务；反复出现时可调用 os_health_check，或请用户运行 /os-doctor 查原因。"
                    ),
                    "en": (
                        "The OS notice ledger failed repeatedly (timeouts, connection resets or errors). The start "
                        "notices still owed and this message's notices follow with later messages, so there is no "
                        "need to restart the service right away. If it keeps happening, call os_health_check or ask "
                        "the user to run /os-doctor."
                    ),
                },
            },
        },
    },
    "context_delayed": {
        "kind": "status",
        "frame": "notice",
        "params": {},
        "tail_params": (),
        "variants": {
            "": {
                "user": {
                    "zh": "方向记忆等启动简报内容暂时没送到，会在后续消息里继续补发",
                    "en": (
                        "Team direction memories and other start brief content have not arrived yet; later "
                        "messages keep adding them"
                    ),
                },
                "model": {
                    "zh": (
                        "OS 的方向记忆连续取不到，当前上下文可能缺这些约束；系统会继续补发。补到之前，做涉及团队约定的"
                        "决定前先用 memory_search 或 memory_list 核对。"
                    ),
                    "en": (
                        "The OS direction memories failed repeatedly, so this context may lack those rules; delivery "
                        "keeps retrying. Until they arrive, check with memory_search or memory_list before a decision "
                        "that depends on team conventions."
                    ),
                },
            },
        },
    },

}

_LAST_FAILURE = ""
_WROTE_DOCUMENT = False


# ---------------------------------------------------------------------------
# Paths and API address
# ---------------------------------------------------------------------------


def _core():
    """``hook_core`` next to this file, where the path section lives; None if it cannot load.

    Loaded on first use, not at import: this module must stay importable on
    interpreters too old for hook_core (``auto_install`` explains them).
    Cache only a completed load so parallel notice and briefing requests see no partial module.
    """
    module = sys.modules.get("hook_core")
    if module is not None:
        return module
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_core.py")
        spec = importlib.util.spec_from_file_location("hook_core", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:
        return None
    return sys.modules.setdefault("hook_core", module)


def _path_core():
    core = _core()
    if core is None:
        raise FileNotFoundError("hook_core.py could not be loaded, so no path can be resolved")
    return core


def os_data_dir() -> Path:
    """The OS data directory, from the path section of ``hook_core`` like every hook.

    With no data directory this raises ``hook_core.DataDirMissing``, a
    FileNotFoundError: callers treat it as a missing file, and nothing here ever
    creates the directory (docs/config-dir-compat-design.md §2).
    """
    if STATE_DIR_OVERRIDE:
        return Path(STATE_DIR_OVERRIDE)
    return _path_core().os_data_dir()


def cc_config_dir() -> Path:
    """Claude Code's config folder (``hook_core.cc_config_dir``)."""
    return _path_core().cc_config_dir()


def _reported_config_dir() -> str:
    """This session's config folder for the API, which serves sessions of every folder
    (aiteam.api.cc_config_scope); "" without hook_core, and the notices still go out."""
    try:
        return str(cc_config_dir())
    except OSError:
        return ""


def _reported_codex_home() -> str:
    """Use the same home as this invocation's Codex observation, even after a resume."""
    try:
        home = _path_core().codex_home(self_locate=True).absolute()
    except (AttributeError, OSError, RuntimeError, ValueError):
        return ""
    value = str(home)
    return value if len(value) <= 4096 else ""


# The notices go out without hook_core too (E01 included), so this module keeps one
# copy of hook_core's default API URL, pinned to it by value (test_hook_core_equivalence).
_API_URL_WITHOUT_CORE = "http://127.0.0.1:8000"


def api_url() -> str:
    """AITEAM_API_URL wins, then the port the API bound to, then the default port (hook_core)."""
    env_url = os.environ.get("AITEAM_API_URL")
    if env_url:
        return env_url.rstrip("/")
    core = _core()
    if core is None:
        return _API_URL_WITHOUT_CORE
    try:
        port = int((os_data_dir() / "api_port.txt").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        port = core.DEFAULT_API_PORT
    return core.api_url_for(port)


def open_api(request, timeout: float):
    """Open a request to the API through hook_core; without the core, plain urlopen."""
    core = _core()
    if core is None:
        import urllib.request

        return urllib.request.urlopen(request, timeout=timeout)
    return core.open_api(request, timeout)


def sha8(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8", "replace")).hexdigest()[:8]


def _diag(message: str) -> None:
    try:
        sys.stderr.write(f"[aiteam-notice] {message}\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Language (same rules as aiteam.api.language, read straight from the files)
# ---------------------------------------------------------------------------


def _normalize_language(value: str) -> str:
    value = value.strip().lower()
    return "zh" if value.startswith("zh") or "chinese" in value or "中文" in value else "en"


def _cc_settings_language(cwd: str) -> str | None:
    paths = []
    if cwd:
        project = Path(cwd).expanduser()
        paths.extend((project / ".claude/settings.local.json", project / ".claude/settings.json"))
    try:
        paths.append(cc_config_dir() / "settings.json")
    except OSError:
        pass
    for path in paths:
        try:
            if path.stat().st_size > 65536:
                continue
            config = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        value = config.get("language") if isinstance(config, dict) else None
        if isinstance(value, str) and value.strip():
            return _normalize_language(value)
    return None


def system_language() -> str | None:
    """The user's preferred UI language: AppleLanguages, then the locale variables."""
    if sys.platform == "darwin":
        try:
            import plistlib

            path = Path.home() / "Library/Preferences/.GlobalPreferences.plist"
            languages = plistlib.loads(path.read_bytes()).get("AppleLanguages", [])
            if isinstance(languages, list):
                for value in languages:
                    if isinstance(value, str) and value.strip():
                        return _normalize_language(value)
        except Exception:
            pass
    for key in ("LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG"):
        value = os.environ.get(key, "").strip()
        if value:
            return _normalize_language(value)
    try:
        import locale

        value = locale.getlocale()[0]
    except (ValueError, TypeError):
        value = None
    return _normalize_language(value) if value else None


def resolve_language_local(host: str, cwd: str) -> str:
    """Dashboard choice, then (cc only) Claude Code's language setting, then the system."""
    try:
        config = json.loads((os_data_dir() / "wake_config.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        config = None
    mode = config.get("language_mode", "follow") if isinstance(config, dict) else "follow"
    if mode in ("zh", "en"):
        return mode
    if host == "cc":
        language = _cc_settings_language(cwd)
        if language:
            return language
    return system_language() or "en"


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def display_width(text: str) -> int:
    """Terminal columns: East Asian wide/fullwidth count 2, ANSI sequences 0."""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in strip_ansi(text))


# Unassigned code points kept in one line: the emoji and symbol blocks, where newer
# Unicode versions add pictographs this Python's data does not know yet. Same table as
# aiteam.text_safety.clean_text; a parity test holds the two equal.
_SYMBOL_BLOCKS = ((0x2600, 0x27BF), (0x2B00, 0x2BFF), (0x1F000, 0x1FBFF))


def _unsafe_char(ch: str) -> bool:
    kind = unicodedata.category(ch)
    if kind[0] != "C":
        return False
    return kind != "Cn" or not any(low <= ord(ch) <= high for low, high in _SYMBOL_BLOCKS)


def clean_text(value: object) -> str:
    """One safe line: control and format characters (ESC included) to spaces, whitespace folded."""
    text = "" if value is None else str(value)
    text = "".join(" " if _unsafe_char(ch) else ch for ch in text)
    return " ".join(text.split())


def line_safe(text: str) -> str:
    """Neutralise, inside one parameter, the tokens ``emit`` refuses in a user line.

    Same rule as aiteam.services.notices.render.line_safe: without it a branch
    named feat/http2 or a title with a backtick would make the whole line vanish.
    """
    text = _URL_SCHEME_RE.sub("", text)
    text = text.replace("http", "HTTP").replace("`", "'").replace("](", "] (")
    return _STARS_RE.sub("*", text)


def truncate(text: str, limit: int, tail: bool = False) -> str:
    """Cut to ``limit`` characters including the ellipsis; ``tail`` keeps the end."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return _ELLIPSIS
    return _ELLIPSIS + text[-(limit - 1):] if tail else text[: limit - 1] + _ELLIPSIS


def _fill(template: str, values: dict) -> str:
    template = _PLURAL_RE.sub(
        lambda m: m.group(2) if str(values.get(m.group(1), "")).strip() == "1" else m.group(3), template,
    )
    return _PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1), ""), template)


def _fit_line(template: str, base: dict, params: dict, limits: dict, tails) -> str:
    """PREFIX + template within MAX_COLUMNS: parameters shrink, static text never does."""
    lengths = {name: min(len(value), limits.get(name, len(value))) for name, value in params.items()}
    used = set(_PLACEHOLDER_RE.findall(template))
    while True:
        values = {name: truncate(value, lengths[name], name in tails) for name, value in params.items()}
        line = PREFIX + _fill(template, dict(base, **values))
        if display_width(line) <= MAX_COLUMNS:
            return line
        shrinkable = [name for name in sorted(used) if name in values and lengths[name] > 1]
        if not shrinkable:
            return line
        widest = max(shrinkable, key=lambda name: display_width(values[name]))
        lengths[widest] -= 1


def render_local(catalog_id: str, params: dict, *, host: str, language: str,
                 variant: str = "", entrypoint: str = "", reliable: bool = True) -> tuple[str, str]:
    """Render a local entry: (user line, coloured on the CC CLI only; model note)."""
    entry = LOCAL_CATALOG[catalog_id]
    texts = entry["variants"].get(variant) or entry["variants"][""]
    language = language if language in ("zh", "en") else "en"
    tails = frozenset(entry["tail_params"])
    base = {"assistant": _ASSISTANT.get(host, "Claude"), "host_app": _HOST_APP.get(host, "Claude Code")}
    cleaned = {name: clean_text((params or {}).get(name, "")) for name in entry["params"]}
    safe = {name: line_safe(value) for name, value in cleaned.items()}
    plain = _fit_line(texts["user"][language], base, safe, dict(entry["params"]), tails)
    body = plain[len(PREFIX):]
    color = _KIND_COLOR.get(entry["kind"], "")
    line = PREFIX + color + body + _FG_RESET if color and host == "cc" and entrypoint == "cli" else plain
    shown = {name: truncate(value, entry["params"][name], name in tails) for name, value in cleaned.items()}
    note = _fill(texts["model"][language], dict(base, line=plain, **shown))
    if entry["frame"] != "raw":
        note = MODEL_HEADER[(language, bool(reliable))].replace("{line}", plain) + "\n" + note
        if entry["frame"] == "notice":
            note += "\n" + MODEL_CLOSING[language]
    return line, note


def valid_line(line: str) -> str:
    """Why a user line must be dropped, or "" when it is fine."""
    if not line.startswith(PREFIX):
        return "missing prefix"
    if display_width(line) > MAX_COLUMNS:
        return "wider than 160 columns"
    plain = _ANSI_RE.sub("", line)
    if any(token in plain for token in _FORBIDDEN):
        return "Markdown or URL"
    if any(unicodedata.category(ch)[0] == "C" for ch in plain):
        return "control character"
    return ""


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def as_unsure(model_text: str) -> str:
    """The model's notes once a user line was dropped: the user may not have seen what they quote."""
    for language in ("zh", "en"):
        model_text = model_text.replace(MODEL_HEADER[(language, True)].split("{line}")[0],
                                        MODEL_HEADER[(language, False)].split("{line}")[0])
    return model_text


class Emitted(int):
    """What ``emit`` did: the stdout characters written (an int, for the invocation audits) and
    ``state``: "written", "empty" (nothing to write: no field survived, which is no failure) or
    "failed" (the document could not be written)."""

    state: str
    user_lines: tuple[str, ...]

    def __new__(cls, chars: int, state: str, user_lines: tuple[str, ...] = ()) -> Emitted:
        value = super().__new__(cls, chars)
        value.state = state
        value.user_lines = user_lines
        return value

    @property
    def delivered(self) -> bool:
        """The output reached the host, or there was nothing to put out."""
        return self.state != "failed"


def emit(host: str, event: str, *, user_text: str = "", model_text: str = "",
         extra: dict | None = None, delivery_ids: list | tuple | None = None,
         local_notices: tuple[LocalNotice | None, ...] = ()) -> Emitted:
    """Write this hook's one stdout JSON document. Nothing at all when there is nothing to say.

    Invalid user lines are dropped (with a stderr diagnostic), never raised. When
    every line survived, ``delivery_ids`` are recorded as written so the next
    fetch reports them to the ledger. Returns the number of stdout characters
    actually written (zero on silence or failure) with what became of the document.
    """
    global _WROTE_DOCUMENT
    try:
        # A parallel startup may have displayed this line while this one was fetching.
        local = [item for item in local_notices if item is not None and not item.seen(host)]
        kept = []
        dropped = 0
        for line in [*(item.line for item in local), *(user_text or "").split("\n")]:
            if not line:
                continue
            if host == "codex":
                line = strip_ansi(line)  # Colour is unverified in the Codex TUI.
            why = valid_line(line)
            if why:
                dropped += 1
                _diag(f"dropped a user line ({why}): {_ANSI_RE.sub('', line)[:80]!r}")
            else:
                kept.append(line)
        doc: dict = {}
        if host == "codex":
            # The ledger supplies one line and at most one delivery for Codex.
            # Fail conservatively if an older/incompatible API violates that
            # contract: never report a hidden second notice as emitted.
            if len(kept) > 1:
                dropped += len(kept) - 1
                kept = kept[:1]
                _diag("codex output accepts one user line; remaining lines dropped")
            if dropped and isinstance(model_text, str):
                model_text = as_unsure(model_text)
            if kept:
                doc["systemMessage"] = "\n".join(kept)
            if isinstance(model_text, str) and model_text:
                doc["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": model_text}
            for key, value in (extra or {}).items():
                if key in _CODEX_TOP_LEVEL and key != "systemMessage":
                    expected_type = str if key == "stopReason" else bool
                    if type(value) is expected_type:
                        doc[key] = value
                    else:
                        _diag(f"codex field {key!r} has an invalid type; dropped")
                else:
                    _diag(f"codex output does not accept field {key!r}; dropped")
        else:
            allowed = _CC_FIELDS.get(event, frozenset())
            specific: dict = {}
            if kept:
                if "systemMessage" in allowed:
                    doc["systemMessage"] = "\n".join(kept)
                    notes = [item.note for item in local if item.line in kept]
                    model_text = "\n".join(filter(None, [*notes, model_text]))
                else:
                    _diag(f"{event} shows no user lines; dropped {len(kept)}")
            if model_text:
                if "additionalContext" in allowed:
                    specific["additionalContext"] = model_text
                else:
                    _diag(f"{event} carries no model context; dropped")
            for key, value in (extra or {}).items():
                if key not in allowed or key in ("systemMessage", "additionalContext"):
                    _diag(f"{event} output does not accept field {key!r}; dropped")
                    continue
                if key == "permissionDecision" and value != "deny":
                    # Only a block speaks for the permission; allow or ask would
                    # override the user's permission mode (2026-07-27 ruling).
                    _diag(f"{event} permissionDecision {value!r} refused; only deny is sent")
                    continue
                if key == "permissionDecisionReason":
                    # The host shows it to the user as the block's line, colouring it itself.
                    value = strip_ansi(value) if isinstance(value, str) else ""
                    why = valid_line(value)
                    if why:
                        dropped += 1
                        _diag(f"dropped a block reason ({why}): {value[:80]!r}")
                        continue
                (specific if key in _CC_SPECIFIC else doc)[key] = value
            if "permissionDecisionReason" in specific and "permissionDecision" not in specific:
                _diag(f"{event} block reason without a deny decision; dropped")
                del specific["permissionDecisionReason"]
            if specific:
                doc["hookSpecificOutput"] = {"hookEventName": event, **specific}
        if not doc:
            return Emitted(0, "empty")
        if _WROTE_DOCUMENT:
            _diag("a second output document in one hook run was dropped")
            return Emitted(0, "failed")
        data = json.dumps(doc, ensure_ascii=False)
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except Exception:
            pass
        if sys.stdout.write(data) != len(data):
            raise OSError("incomplete hook output")
        sys.stdout.flush()
        _WROTE_DOCUMENT = True
        written = tuple(doc.get("systemMessage", "").splitlines())
        for item in local:
            if item.line in written:
                item.record(host, displayed=True)
        delivered = bool(kept) and not dropped
        if host == "codex" and delivery_ids and len(delivery_ids) > 1:
            delivered = False
            _diag("codex multiple delivery ids are ambiguous; not recorded as emitted")
        if delivery_ids and delivered:
            record_local(host, "emitted", delivery_ids=[str(i) for i in delivery_ids][:50], event=event)
        return Emitted(len(data), "written", written)
    except Exception as exc:  # a notice must never break its hook
        _diag(f"emit failed: {exc}")
        return Emitted(0, "failed")


# ---------------------------------------------------------------------------
# Local records
# ---------------------------------------------------------------------------


def records_path(host: str) -> Path:
    """The host's local record file in the data directory (the next fetch imports it)."""
    return os_data_dir() / f"notice-local.{host}.jsonl"


def _record(kind: str, source: str, fields: dict) -> dict:
    """The envelope every local record and every consent record shares."""
    return {
        "uuid": uuid.uuid4().hex,
        "kind": kind,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ts": round(time.time(), 3),
        "source": source,
        **fields,
    }


def consent_record(source: str, **fields) -> dict:
    """A consent record (decision.user_config_write) in its one shape.

    The writers of a conversation-authorised change (os_config_change, the data
    directory migration, uninstall_main_chain.py) send it to POST
    /api/notices/consent, or append it with :func:`append_record_line` when the
    API is down; the importer reads both the same way.
    """
    return _record("consent", source, fields)


def append_record_line(path: Path, record: dict) -> bool:
    """Append *record* to the local record file *path*: one line, at most 1KB, append-only.

    False when the line is too long or cannot be written; never raises.
    """
    data = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > _RECORD_MAX_BYTES + 1:
        return False
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


def record_local(host: str, kind: str, **fields) -> None:
    """Append one record (append-only, one line of at most 1KB). Never raises."""
    try:
        record = _record(kind, os.path.basename(sys.argv[0] or "") if sys.argv else "", fields)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        if len(line.encode("utf-8")) > _RECORD_MAX_BYTES and "params" in record:
            record["params"] = {}
            record["params_dropped"] = True
        if not append_record_line(records_path(host), record):
            _diag(f"local record not written ({kind})")
    except Exception as exc:
        _diag(f"local record not written: {exc}")


def _tail_records(host: str, limit: int = _DEDUP_SCAN_BYTES) -> list:
    """Records in the last ``limit`` bytes, oldest first (the rotated file makes up the rest)."""
    chunks = []
    remaining = limit
    try:
        current = records_path(host)
    except OSError:
        return []
    for path in (current, current.with_name(current.name + ".1")):
        if remaining <= 0:
            break
        try:
            with open(path, "rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                start = max(0, size - remaining)
                handle.seek(start)
                data = handle.read()
        except OSError:
            continue
        if start:
            data = data.split(b"\n", 1)[1] if b"\n" in data else b""
        chunks.insert(0, data)
        remaining -= size
    records = []
    for raw in b"".join(chunks).split(b"\n"):
        if not raw.strip():
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def seen_local(host: str, session_id: str, key: str, *, events=None) -> bool:
    """Was ``key`` already recorded for this session since its last local clear?

    ``events`` narrows the match to records made at those exits (for example
    only the reliable ones).
    """
    seen = False
    for record in _tail_records(host):
        if record.get("key") != key:
            continue
        if record.get("kind") == "local_clear":
            seen = False
        elif record.get("kind") == "local_notice" and record.get("session_id") == session_id:
            if events is None or record.get("event") in events:
                seen = True
    return seen


def immediate_shown(host: str, session_id: str) -> int:
    """How many immediate lines this session was shown (at most IMMEDIATE_SESSION_CAP)."""
    return sum(
        1 for record in _tail_records(host)
        if record.get("kind") == "local_notice" and record.get("session_id") == session_id
        and record.get("catalog_id") in _IMMEDIATE_IDS and record.get("displayed")
    )


def _local_params(catalog_id: str, params: dict) -> dict:
    """A local entry's declared parameters, cleaned and cut to their limits."""
    entry = LOCAL_CATALOG[catalog_id]
    tails = frozenset(entry["tail_params"])
    return {
        name: truncate(clean_text((params or {}).get(name, "")), limit, name in tails)
        for name, limit in entry["params"].items()
    }


class LocalNotice(NamedTuple):
    """A rendered line and its receipt, still pending until the user line is written."""

    line: str
    note: str
    fields: dict

    def seen(self, host: str) -> bool:
        return seen_local(host, self.fields["session_id"], self.fields["key"])

    def record(self, host: str, *, displayed: bool) -> None:
        record_local(host, "local_notice", displayed=displayed, **self.fields)


def prepare_local(catalog_id: str, params: dict, *, host: str, session_id: str, cwd: str,
                  event: str, key: str, variant: str = "", reliable: bool = True) -> LocalNotice | None:
    """Render without claiming. The output that chooses the line handles deduplication."""
    try:
        clean = _local_params(catalog_id, params)
        language = resolve_language_local(host, cwd)
        entrypoint = os.environ.get("CLAUDE_CODE_ENTRYPOINT", "") if host == "cc" else ""
        line, note = render_local(catalog_id, clean, host=host, language=language, variant=variant,
                                  entrypoint=entrypoint, reliable=reliable)
        return LocalNotice(line, note, {
            "catalog_id": catalog_id, "key": key, "variant": variant, "params": clean,
            "session_id": session_id, "event": event, "language": language,
        })
    except Exception as exc:
        _diag(f"local notice {catalog_id} not rendered: {exc}")
        return None


def claim_local(catalog_id: str, params: dict, *, host: str, session_id: str, cwd: str,
                event: str, key: str, variant: str = "", events=None,
                immediate: bool = False, reliable: bool = True) -> tuple[str, str] | None:
    """Claim a local entry immediately, including the existing cap for immediate actions."""
    try:
        if seen_local(host, session_id, key, events=events):
            return None
        displayed = not immediate or immediate_shown(host, session_id) < IMMEDIATE_SESSION_CAP
    except Exception as exc:
        _diag(f"local notice {catalog_id} not claimed: {exc}")
        return None
    item = prepare_local(catalog_id, params, host=host, session_id=session_id, cwd=cwd, event=event,
                         key=key, variant=variant, reliable=reliable)
    if item is None:
        return None
    item.record(host, displayed=displayed)
    return (item.line, item.note) if displayed else None


def clear_local(host: str, key: str) -> None:
    """Forget per-session dedup for ``key`` (a later occurrence shows again)."""
    record_local(host, "local_clear", key=key)


def block_key(catalog_id: str, params: dict, session_id: str, variant: str = "") -> str:
    params = params or {}
    if catalog_id == "blocked_secret_add":
        return f"blocked_secret_add:{session_id}:{sha8(params.get('file', ''))}"
    if catalog_id == "blocked_teardown":
        return f"blocked_teardown:{session_id}:{sha8(params.get('target', ''))}"
    if catalog_id == "blocked_foreign_branch":
        return f"blocked_foreign_branch:{session_id}:{params.get('branch', '')}"
    return f"{catalog_id}:{session_id}:{variant}"


def emit_block(catalog_id: str, params: dict, *, session_id: str, cwd: str,
               variant: str = "", key: str = "", model_text: str = "") -> bool:
    """Refuse a PreToolUse call: deny with the entry's user line as the reason.

    Claude Code shows the reason to the user as the block's one red line and
    hands the same text to the model, so the line goes out plain (the host
    colours it) and without a systemMessage, which would only repeat it.
    ``model_text``, the hook's own explanation, rides as additionalContext,
    which only the model sees. Every block states its reason; the local record
    that brings it to the Dashboard is written once per key and session.

    Call it right before ``sys.exit(2)`` with the same explanation on stderr:
    Claude Code falls back to stderr only when this document is unusable. Makes
    no HTTP call. Returns whether the document was written.
    """
    try:
        key = key or block_key(catalog_id, params, session_id, variant)
        clean = _local_params(catalog_id, params)
        language = resolve_language_local("cc", cwd)
        reason = render_local(catalog_id, clean, host="cc", language=language, variant=variant)[0]
        if not seen_local("cc", session_id, key):
            record_local("cc", "local_notice", catalog_id=catalog_id, key=key, variant=variant,
                         params=clean, session_id=session_id, event="PreToolUse", displayed=True,
                         language=language)
    except Exception as exc:
        _diag(f"block reason {catalog_id} not rendered: {exc}")
        return False
    return emit("cc", "PreToolUse", model_text=model_text,
                extra={"permissionDecision": "deny", "permissionDecisionReason": reason}) > 0


# ---------------------------------------------------------------------------
# API down marker (E01 shows again after the API was reachable in between)
# ---------------------------------------------------------------------------


def _api_down_flag(host: str) -> Path:
    return os_data_dir() / f"notice-api-down.{host}"


def mark_api_down(host: str) -> None:
    try:
        flag = _api_down_flag(host)
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
    except OSError:
        pass


def api_up(host: str) -> None:
    """The service answers again: the next outage is said once more. Never raises."""
    try:
        flag = _api_down_flag(host)
        if not flag.exists():
            return
        flag.unlink()
    except OSError:
        return
    clear_local(host, "api_down")


# ---------------------------------------------------------------------------
# Session record: what this session's current context holds, and what it is still owed
# ---------------------------------------------------------------------------

# A start owes its context two things (docs/session-brief-slim-design.md §10.3): N, the
# ledger notices of that start, and B, the brief (Claude Code: the brief head and the
# direction memories; Codex: the direction memories). Nothing records what is owed; it
# follows from what the record says reached the context. One record per session and
# host folder:
#   {"v", "session_id", "gen", "at", "project", "memories", "recheck", "start",
#    "compacting", "misses": {"ledger", "brief"}, "hold_until", "busy"}
# ``gen`` and ``at`` name the context (context_gen); opening one empties what the brief
# put in it and keeps what is owed and counted. ``start`` is a start still owed its
# notices ({"source", "at", "starting"}); ``busy`` the hook delivering what is owed
# ({"by", "at"}, void after BUSY_S). Every write goes through _change_brief, a
# compare-and-swap that decides again on the record it replaces, so generations only
# move forward (docs/user-notice-design.md §17.8). A record of another version or
# session is no record, and no record owes B: sending twice costs characters, never
# sending loses rules. Files not written for _BRIEF_MAX_AGE_S are dropped by the next write.
BRIEF_RECORD_VERSION = 2
_BRIEF_FOLDER = "brief-state"
_BRIEF_MAX_AGE_S = 7 * 24 * 3600
# Reads of a record that keeps changing under a writer before it gives up.
_BRIEF_WRITE_ATTEMPTS = 5

# Starts that launch the host process. Its MCP server brings the API up a few
# seconds after the start hook runs, so an unreachable API is most likely still
# starting. /clear and compaction count as starting only with a live API listener.
STARTING_SOURCES = frozenset({"startup", "resume", "fork"})
# How long after such a start an unreachable API still counts as starting. The
# MCP server's longest path to a running API (aiteam.mcp._autostart): its own
# import (1.6s on the 09-29 boot, more on a busy machine), up to 20s waiting for
# another session's startup, up to 15s waiting on the API a stale PID file
# names, then up to 10s for the one it spawns: about 47s, 60s with margin.
# The cost: when the API really is down, E01 waits this long after the start.
STARTING_GRACE_S = 60.0
# Starts whose context holds nothing of the brief yet. A resume keeps its context.
NEW_CONTEXT_SOURCES = frozenset({"startup", "clear", "compact", "fork"})
# A start's notices include those of every lower-ranked source: entries shown on some
# sources only are shown on startup and clear (unregistered_dir) or startup alone
# (feedback_intro). A test pins this table to the catalog's start_sources.
SOURCE_RANK = {"startup": 2, "clear": 1, "resume": 0, "compact": 0, "fork": 0}
# A hook delivering what is owed holds ``busy`` this long at most; past it the next
# prompt delivers. The host kills a start hook at 15s and a prompt hook at 5s or 3s.
BUSY_S = 20.0
# From the second failed brief delivery on, prompts stop trying it for this long.
BRIEF_HOLD_S = 120.0
# Failures, counted across prompts, before E34 or E35 tells the user.
MISSES_TO_SAY = 2

# What became of one item this hook asked for (§10.3.3).
FETCHED, ERROR, REFUSED, NOT_TRIED = "fetched", "error", "refused", "not_tried"
# The event of a prompt hook in decide; a start passes its source.
PROMPT = "prompt"
# The events of the compaction hooks (Claude Code): they move the record and send nothing.
PRE_COMPACT, POST_COMPACT = "PreCompact", "PostCompact"
COMPACTION_EVENTS = frozenset({PRE_COMPACT, POST_COMPACT})
# What a hook sends of B.
WHOLE, MISSING, CHANGED = "whole", "missing", "changed"


def _session_key(host: str, session_id: str) -> str:
    """What names a session's files: for Claude Code its config folder and id, as two config folders
    can share one data directory and a copied transcript keeps its id. Codex keeps the id alone."""
    if host != "cc":
        return session_id
    try:
        return f"{cc_config_dir()}\n{session_id}"
    except Exception:
        return f"\n{session_id}"


def _session_file(folder: str, host: str, session_id: str) -> Path:
    """One small file per session in a folder of the data directory, named by its key's hash."""
    digest = hashlib.sha256(_session_key(host, session_id).encode("utf-8", "replace")).hexdigest()[:24]
    return os_data_dir() / folder / f"{host}.{digest}.json"


def _open_session_folder(path: Path, max_age_s: float, now: float) -> None:
    """Create the session file's folder, never the data directory itself, and drop its stale files.

    The drop is done by each write, so no timer and no background sweep is needed.
    Raises OSError (FileNotFoundError when the data directory does not exist).
    """
    path.parent.mkdir(exist_ok=True)
    for old in path.parent.iterdir():
        try:
            if now - old.stat().st_mtime > max_age_s:
                old.unlink()
        except OSError:
            pass


def _file_identity(stat: os.stat_result) -> tuple[int, int, int]:
    return (stat.st_ino, stat.st_mtime_ns, stat.st_size)


@contextlib.contextmanager
def _folder_locked(folder: Path):
    """Hold the kernel lock of ``folder`` itself: no lock file, and the kernel drops it when the process ends."""
    if fcntl is None:
        yield
        return
    handle = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)  # closing the descriptor releases the lock


def _replace_if_unchanged(path: Path, data: dict, expect: tuple[int, int, int] | None) -> bool:
    """Write ``data`` atomically, only while the file at ``path`` is still ``expect`` (None: still absent).

    The temporary file is written first; the identity compare and the rename onto
    ``path`` then run under the folder's lock, so no other writer lands between
    them (unlocked, a rename takes tens of microseconds and concurrent writers lost
    a third of their writes). Without flock (Windows) the two run unlocked. Raises OSError.
    """
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")  # one per writer, threads too
    temporary.write_text(json.dumps(data), encoding="utf-8")
    try:
        with _folder_locked(path.parent):
            try:
                current = _file_identity(os.stat(path))
            except FileNotFoundError:
                current = None
            if current != expect:
                return False
            os.replace(temporary, path)
            return True
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass  # renamed onto path


class Record(NamedTuple):
    """A session record as read. ``usable`` False: no record (``gen`` is what was read, for the next one)."""

    usable: bool
    gen: int
    at: float | None = None
    project: str | None = None
    memories: str | None = None
    recheck: bool = False
    start: dict | None = None
    compacting: int | None = None
    ledger_misses: int = 0
    brief_misses: int = 0
    hold_until: float | None = None
    busy: dict | None = None
    contract_notices: dict[str, str] | None = None

    def refused(self, installation: str, key: str) -> bool:
        return (self.contract_notices or {}).get(installation) == key

    def with_refusal(self, installation: str, key: str | None) -> Record:
        notices = dict(self.contract_notices or {})
        if key:
            notices[installation] = key
        else:
            notices.pop(installation, None)
        return self._replace(contract_notices=notices or None)


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _integer(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _start_entry(value: object) -> dict | None:
    if not isinstance(value, dict) or value.get("source") not in SOURCE_RANK:
        return None
    at = _number(value.get("at"))
    return None if at is None else {"source": value["source"], "at": at, "starting": value.get("starting") is True}


def _busy_entry(value: object) -> dict | None:
    if not isinstance(value, dict) or not isinstance(value.get("by"), str):
        return None
    at = _number(value.get("at"))
    return None if at is None else {"by": value["by"], "at": at}


def _parse_record(data: object, session_id: str) -> Record:
    """The record in a file's JSON; unusable unless version 2, this session's and with a generation."""
    gen = _integer(data.get("gen")) if isinstance(data, dict) else None
    if gen is None or data.get("v") != BRIEF_RECORD_VERSION or data.get("session_id") != session_id:
        return Record(False, gen or 0)
    misses = data.get("misses") if isinstance(data.get("misses"), dict) else {}
    notices = data.get("contract_notices")
    return Record(
        True, gen, _number(data.get("at")), _text_or_none(data.get("project")),
        _text_or_none(data.get("memories")), data.get("recheck") is True, _start_entry(data.get("start")),
        _integer(data.get("compacting")), max(_integer(misses.get("ledger")) or 0, 0),
        max(_integer(misses.get("brief")) or 0, 0), _number(data.get("hold_until")), _busy_entry(data.get("busy")),
        {k: v for k, v in notices.items() if isinstance(v, str)} if isinstance(notices, dict) else None,
    )


def _record_json(record: Record, session_id: str) -> dict:
    data = {
        "v": BRIEF_RECORD_VERSION, "session_id": session_id, "gen": record.gen, "at": record.at,
        "project": record.project, "memories": record.memories, "recheck": record.recheck,
        "start": record.start, "compacting": record.compacting,
        "misses": {"ledger": record.ledger_misses, "brief": record.brief_misses},
        "hold_until": record.hold_until, "busy": record.busy,
    }
    if record.contract_notices:
        data["contract_notices"] = record.contract_notices
    return data


def _opened(record: Record, now: float) -> Record:
    """A generation opened now: nothing of the brief in it yet, no compaction of it; what is owed and counted stays."""
    return record._replace(usable=True, gen=record.gen + 1, at=now, project=None, memories=None, recheck=False,
                           compacting=None)


def _usable(record: Record, now: float) -> Record:
    """The record a write leaves: written over no record, it opens a generation (§10.3.2)."""
    return record if record.usable else _opened(record, now)


def _merged_start(held: dict | None, source: str, at: float, starting: bool) -> dict:
    """The start owed once a start of ``source`` at ``at`` joins: the higher rank stays, at equal rank the later."""
    if held is not None and (SOURCE_RANK[held["source"]], held["at"]) > (SOURCE_RANK[source], at):
        return held
    return {"source": source, "at": at, "starting": starting}


def _free_for(record: Record, me: str, now: float) -> bool:
    """Is ``busy`` free for this hook: nobody's, its own, or void (either side of its time)?"""
    busy = record.busy
    return busy is None or busy["by"] == me or abs(now - busy["at"]) >= BUSY_S


def owes_brief(host: str, record: Record, now: float, *, prompt: bool) -> bool:
    """Is B owed: no record, no brief head (Claude Code), no memories, or memories to compare again?

    A prompt does not owe it while the brief is on hold after failures.
    """
    if prompt and record.hold_until is not None and now < record.hold_until:
        return False
    return (not record.usable or (host == "cc" and record.project is None) or record.memories is None
            or record.recheck)


def still_starting(start: dict | None, now: float | None = None) -> bool:
    """Does an unreachable API still count as starting for this owed start?

    Either side of the start: a clock set back after a boot does not hold E01 off for longer.
    """
    if start is None or start.get("starting") is not True:
        return False
    return abs((time.time() if now is None else now) - start["at"]) < STARTING_GRACE_S


def _brief_path(host: str, session_id: str) -> Path:
    return _session_file(_BRIEF_FOLDER, host, session_id)


def _read_brief(path: Path) -> tuple[object, tuple[int, int, int] | None]:
    """The JSON in ``path`` (None when unreadable) and the identity of the file read (None: no file).

    Raises OSError other than a missing file.
    """
    try:
        handle = open(path, "rb")
    except FileNotFoundError:
        return None, None
    with handle:
        identity = _file_identity(os.fstat(handle.fileno()))
        raw = handle.read()
    try:
        return json.loads(raw.decode("utf-8")), identity
    except (UnicodeError, ValueError):
        return None, identity


def _change_brief(host: str, session_id: str, change) -> bool:
    """The one writer of the record: compare-and-swap (docs/user-notice-design.md §17.8). True once written.

    ``change`` gets the record as just read and answers the record to write, or None
    to write nothing. The file is replaced only while it is still the one read;
    otherwise it is read again and ``change`` decides again, so a decision always
    rests on the record it replaces. Gives up after _BRIEF_WRITE_ATTEMPTS reads.
    Raises OSError (FileNotFoundError without a data directory).
    """
    path = _brief_path(host, session_id)
    _open_session_folder(path, _BRIEF_MAX_AGE_S, time.time())
    for _attempt in range(_BRIEF_WRITE_ATTEMPTS):
        data, identity = _read_brief(path)
        record = change(_parse_record(data, session_id))
        if record is None:
            return False
        if _replace_if_unchanged(path, _record_json(record, session_id), identity):
            return True
    _diag(f"session record not written: it changed under this hook {_BRIEF_WRITE_ATTEMPTS} times")
    return False


def _write_record(host: str, session_id: str, change) -> bool:
    """``_change_brief`` that never raises; nothing is written without a data directory."""
    if not session_id:
        return False
    try:
        return _change_brief(host, session_id, change)
    except FileNotFoundError:
        return False
    except OSError as exc:
        _diag(f"session record not written: {exc}")
        return False


def _read_record(host: str, session_id: str) -> Record:
    """This session's record as stored (unusable without one). Never raises."""
    try:
        data = _read_brief(_brief_path(host, session_id))[0] if session_id else None
    except OSError:
        data = None
    return _parse_record(data, session_id)


# A start that v1.17.1 could not deliver, the one file of that version read here
# (§10.3.7): start-owed/<host>.<sha256 of the session id, first 24 hex>.json holding
# {session_id, source, at, grace?, attempts?}. Reading it in stands for a start of
# that source at that time that delivered nothing; the write that reads it in deletes it.
_F1_FOLDER = "start-owed"


class _F1(NamedTuple):
    path: Path
    identity: tuple[int, int, int]
    source: str
    at: float
    starting: bool


def _f1_path(host: str, session_id: str) -> Path:
    digest = hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest()[:24]
    return os_data_dir() / _F1_FOLDER / f"{host}.{digest}.json"


def _read_f1(host: str, session_id: str) -> _F1 | None:
    """The v1.17.1 owed start of this session; None without one (an unreleased build's ``fill`` file is none)."""
    if not session_id:
        return None
    try:
        path = _f1_path(host, session_id)
        with open(path, "rb") as handle:
            identity = _file_identity(os.fstat(handle.fileno()))
            data = json.loads(handle.read().decode("utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("session_id") != session_id or data.get("fill") is True:
        return None
    at = _number(data.get("at"))
    if data.get("source") not in SOURCE_RANK or at is None:
        return None
    source = data["source"]
    return _F1(path, identity, source, at, source in STARTING_SOURCES or data.get("grace") is True)


def _read_in(record: Record, f1: _F1, now: float) -> Record:
    """``record`` once the v1.17.1 start joins it: its notices are owed, and its context holds no brief."""
    record = record._replace(start=_merged_start(record.start, f1.source, f1.at, f1.starting))
    if not record.usable:
        return _opened(record, now)
    if record.at is None or f1.at > record.at:
        if f1.source in NEW_CONTEXT_SOURCES:
            return _opened(record, now)
        return record._replace(recheck=True)
    return record


def _drop_f1(f1: _F1) -> None:
    """Delete the v1.17.1 start just read in, unless it was written again since."""
    try:
        if _file_identity(os.stat(f1.path)) == f1.identity:
            f1.path.unlink()
    except OSError:
        pass


_ME = ""


def _me() -> str:
    """This hook run, as ``busy`` names it."""
    global _ME
    if not _ME:
        _ME = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
    return _ME


class Opening(NamedTuple):
    """What a hook holds after its first look at the record (§10.3.4)."""

    record: Record  # as this hook wrote it, or read it when it wrote nothing
    t0: float
    me: str
    owner: bool  # this hook holds ``busy``: it delivers what is owed
    fresh: bool  # the context holds nothing of the brief: its generation was opened by this hook
    kept: bool = False  # the record is on disk (False without a data directory): same_context can compare


def _begin(host: str, session_id: str, now: float, change) -> tuple[Opening, bool]:
    """Run a first write: the Opening it leaves (also when nothing could be written), and whether it landed."""
    seen: dict = {}

    def wrapped(current: Record) -> Record | None:
        record, owner = change(current)
        seen.update(record=record if record is not None else current, owner=owner,
                    fresh=record is not None and (not current.usable or record.gen != current.gen))
        return record

    written = _write_record(host, session_id, wrapped)
    if not seen:  # no data directory or no session: the same decision, kept in memory
        wrapped(_read_record(host, session_id))
    return Opening(seen["record"], now, _me(), seen["owner"], seen["fresh"], written), written


def begin_start(host: str, session_id: str, source: str, *, take_busy: bool = True) -> Opening:
    """A start's first write, before any request, so what it owes is on record if it is killed.

    A new context, or a resume without a usable record, opens a generation; the
    start joins ``start``; ``busy`` is taken when free (``take_busy``); a v1.17.1
    owed start is read in and its file deleted once this write lands.
    """
    now = time.time()
    me = _me()
    f1 = _read_f1(host, session_id)

    def change(current: Record):
        record = _opened(current, now) if source in NEW_CONTEXT_SOURCES or not current.usable else current
        record = record._replace(start=_merged_start(record.start, source, now, source in STARTING_SOURCES))
        owner = take_busy and _free_for(record, me, now)
        if owner:
            record = record._replace(busy={"by": me, "at": now})
        return (_read_in(record, f1, now) if f1 is not None else record), owner

    opening, written = _begin(host, session_id, now, change)
    if f1 is not None and written:
        _drop_f1(f1)
    return opening


def begin_prompt(host: str, session_id: str) -> Opening:
    """A prompt's first look: when N or B is owed and ``busy`` is free, take it (and read in v1.17.1's start).

    A prompt that owes nothing, or finds another hook delivering, writes nothing
    and is an ordinary prompt (``owner`` False).
    """
    now = time.time()
    me = _me()
    if not session_id:  # nothing to keep a record under: an ordinary prompt
        return Opening(Record(False, 0), now, me, False, False)
    f1 = _read_f1(host, session_id)

    def change(current: Record):
        record = _usable(_read_in(current, f1, now) if f1 is not None else current, now)
        owed = record.start is not None or owes_brief(host, record, now, prompt=True)
        if not owed or not _free_for(current, me, now):
            return None, False
        return record._replace(busy={"by": me, "at": now}), True

    view = _read_record(host, session_id)
    if f1 is not None:
        view = _read_in(view, f1, now)
    if view.start is None and not owes_brief(host, view, now, prompt=True):
        return Opening(view, now, me, False, False, view.usable)
    opening, written = _begin(host, session_id, now, change)
    if f1 is not None and written:
        _drop_f1(f1)
    return opening if opening.owner else opening._replace(record=view)


class Fetched(NamedTuple):
    """What this hook's requests came to (§10.3.3)."""

    ledger: str = NOT_TRIED
    ledger_start: str = ""  # x when the ledger was asked as SessionStart:x; "" for a prompt's own notices
    brief: str = NOT_TRIED
    project: str | None = None  # Claude Code: the project the brief is for (None: not located)
    memories: str | None = None  # digest of the memory section as rendered now (None: not fetched)
    ledger_lines: bool = False  # Codex: the ledger's answer carries a user line
    located: bool = False  # the API placed this session
    listening: bool = False  # Claude Code: a live API process listens on the target

    @classmethod
    def of(cls, ledger_reason: str, *, start_source: str = "", pending=None, located: str = NOT_TRIED,
           memories: str = NOT_TRIED, memory_lines: list | None = None, project: str | None = None) -> Fetched:
        """From a hook's raw results: the ledger's failure reason ("" when fetched), R and M, the lines rendered."""
        return cls(
            ledger=outcome(ledger_reason, not_found_ok=True), ledger_start=start_source,
            brief=brief_result(located, memories), project=project,
            memories=None if memory_lines is None else brief_digest(memory_lines),
            ledger_lines=bool(pending is not None and pending.user_text), located=located == FETCHED,
        )


# A prompt that brought an owed start's notices while the context already holds the
# brief: the start said what it could not inject comes once the service is up, so this closes it.
OWED_NOTHING_NEW = "[AI Team OS] 服务已就绪；本会话已有启动内容，无新增。"


class Plan(NamedTuple):
    send: str  # "", WHOLE, MISSING or CHANGED
    nothing_new: bool  # a prompt brought the start's notices and B adds nothing: say so
    lines: tuple  # local entries due, in order: notices_delayed, context_delayed (Codex shows the first unsaid)


def head_owed(event: str, record: Record, project: str) -> bool:
    """Claude Code: does an output for ``project`` owe the whole brief, head included?

    Yes when the context holds no head; a start also when the head is another project's.
    """
    return record.project is None or (event != PROMPT and record.project != project)


def brief_result(located: str, memories: str) -> str:
    """B's result from those of its requests, R (locate) and M (memories): §10.3.3."""
    if located == NOT_TRIED:
        return NOT_TRIED
    if located == memories == FETCHED:
        return FETCHED
    return ERROR if ERROR in (located, memories) else REFUSED


def _brief_to_send(host: str, event: str, record: Record, fetched: Fetched, fresh: bool) -> str:
    if host == "cc":
        if fetched.project is None:
            return ""
        if head_owed(event, record, fetched.project):
            return WHOLE
    elif fresh:
        return WHOLE if fetched.memories not in (None, EMPTY_MEMORIES) else ""
    if fetched.memories is None:
        return ""
    if record.memories is None:  # nothing to add while there are no entries; the record still notes the compare
        return MISSING if fetched.memories != EMPTY_MEMORIES else ""
    return CHANGED if fetched.memories != record.memories else ""


def _brief_owed_here(host: str, event: str, opening: Opening) -> bool:
    """A start always answers for B; a prompt only when it owes B and holds ``busy``."""
    if event != PROMPT:
        return True
    return opening.owner and owes_brief(host, opening.record, opening.t0, prompt=True)


def decide(host: str, event: str, opening: Opening, fetched: Fetched, *, gen_same: bool = True) -> Plan:
    """What this output sends of B and which local lines are due (§10.3.4, §10.3.5). Pure.

    ``event`` is the start's source, or PROMPT. ``gen_same``: the record is still at
    the generation this hook began with (read again just before rendering). A
    prompt sends B only with everything B needs fetched; a start sends what it has.
    Codex shows one user line per output: none of these when the ledger gave one,
    else the first of them not yet said this session (claimed in order at render).
    A compaction hook sends nothing (PostCompact output is shown to the user as is).
    """
    if event in COMPACTION_EVENTS:
        return Plan("", False, ())
    record = opening.record
    prompt = event == PROMPT
    owed = _brief_owed_here(host, event, opening)
    send = ""
    if owed and gen_same and (not prompt or fetched.brief == FETCHED):
        send = _brief_to_send(host, event, record, fetched, opening.fresh and not prompt)
    nothing_new = (prompt and fetched.ledger == FETCHED and bool(fetched.ledger_start) and not send
                   and (not owed or (gen_same and fetched.brief == FETCHED)))
    lines: list = []
    if prompt:
        if fetched.ledger == ERROR and record.ledger_misses + 1 >= MISSES_TO_SAY:
            lines.append("notices_delayed")
        brief_misses = record.brief_misses + (fetched.brief == ERROR)
        if (fetched.ledger != REFUSED and owed and fetched.brief != FETCHED
                and brief_misses >= MISSES_TO_SAY):
            lines.append("context_delayed")
        if host == "codex" and fetched.ledger_lines:  # its one line per output is the ledger's
            lines = []
    return Plan(send, nothing_new, tuple(lines))


def settle(host: str, event: str, opening: Opening, fetched: Fetched, plan: Plan, *,
           delivered: bool, now: float | None = None):
    """The change this hook makes once its output is written (``delivered``) or not (§10.3.4). Pure.

    Returns a ``change`` for _change_brief: None when nothing moved.
    """
    now = time.time() if now is None else now
    if event in COMPACTION_EVENTS:
        return _compaction_change(event, now)
    prompt = event == PROMPT
    owed = _brief_owed_here(host, event, opening)

    def start_part(record: Record) -> Record:
        start = record.start
        if start is None:
            return record
        if fetched.ledger == FETCHED and fetched.ledger_start:
            if SOURCE_RANK[fetched.ledger_start] >= SOURCE_RANK[start["source"]] and start["at"] <= opening.t0:
                return record._replace(start=None)
            return record
        if not prompt and start["source"] == event and start["at"] == opening.t0:
            starting = fetched.ledger != CONTRACT_REFUSED and not fetched.located and (event in STARTING_SOURCES or (
                host == "cc" and event in ("clear", "compact") and fetched.listening))
            return record._replace(start=dict(start, starting=starting))
        return record

    def brief_part(current: Record, record: Record) -> Record:
        if not (current.usable and current.gen == opening.record.gen):
            return record  # another context by now: what went out is not in it
        whole = plan.send == WHOLE
        if delivered and owed and whole:  # the parts that went out, the head (Claude Code) and memories
            record = record._replace(memories=fetched.memories, recheck=False,
                                     project=fetched.project if host == "cc" else record.project)
        elif delivered and owed and fetched.memories is not None:
            record = record._replace(memories=fetched.memories, recheck=False)
        if event == "resume" and not opening.fresh and fetched.memories is None and not (delivered and whole):
            record = record._replace(recheck=True)  # memories not compared with the context's copy
        return record

    def misses_part(record: Record) -> Record:
        if fetched.ledger == FETCHED:
            record = record._replace(ledger_misses=0)
            if record.contract_notices:
                record = record.with_refusal(_contract_installation(host), None)
        elif prompt and fetched.ledger == ERROR:
            record = record._replace(ledger_misses=record.ledger_misses + 1)
        if fetched.brief == FETCHED:
            record = record._replace(brief_misses=0, hold_until=None)
        elif prompt and fetched.brief == ERROR:
            misses = record.brief_misses + 1
            hold = now + BRIEF_HOLD_S if misses >= MISSES_TO_SAY else record.hold_until
            record = record._replace(brief_misses=misses, hold_until=hold)
        return record

    def change(current: Record) -> Record | None:
        record = current
        if record.busy is not None and record.busy["by"] == opening.me:
            record = record._replace(busy=None)
        record = misses_part(brief_part(current, start_part(record)))
        return None if record == current else _usable(record, now)

    return change


def _compaction_change(event: str, now: float):
    """PreCompact notes the generation being compacted, and opens none: the compaction may be cancelled.

    PostCompact opens one only while the record is still at that generation: a
    compact start that finished first has opened it already (§10.3.4).
    """
    if event == PRE_COMPACT:
        return lambda current: (current._replace(compacting=current.gen)
                                if current.usable and current.compacting != current.gen else None)
    return lambda current: (_opened(current, now)
                            if current.usable and current.compacting == current.gen else None)


def finish(host: str, session_id: str, change) -> bool:
    """Write what ``settle`` decided. Never raises."""
    return _write_record(host, session_id, change)


def compaction(host: str, session_id: str, event: str) -> bool:
    """A compaction hook's whole turn (PRE_COMPACT or POST_COMPACT): decide, settle, write. Never raises."""
    opening = Opening(_read_record(host, session_id), time.time(), _me(), False, False)
    plan = decide(host, event, opening, Fetched())
    return finish(host, session_id, settle(host, event, opening, Fetched(), plan, delivered=True))


def same_context(host: str, session_id: str, opening: Opening) -> bool:
    """Is the record still at the generation this hook began with? Read again just before rendering.

    True when there is no record on disk to compare (no data directory): nothing can have moved it.
    """
    if not opening.kept:
        return True
    record = _read_record(host, session_id)
    return record.usable and record.gen == opening.record.gen


def current_start(host: str, session_id: str) -> dict | None:
    """The start this session is owed as of now, a v1.17.1 one included (a same-turn start may have just written)."""
    record = _read_record(host, session_id)
    f1 = _read_f1(host, session_id)
    if f1 is not None:
        record = _read_in(record, f1, time.time())
    return record.start


def cancel_start(host: str, session_id: str) -> None:
    """Owe no start any more (the plugin is gone: its notices assume tools it no longer has). Never raises."""
    f1 = _read_f1(host, session_id)
    _write_record(host, session_id, lambda current: current._replace(start=None)
           if current.usable and current.start is not None else None)
    if f1 is not None:
        _drop_f1(f1)


def brief_digest(lines: list) -> str:
    """What the record keeps of a brief section: a digest of its rendered lines."""
    return hashlib.sha256("\n".join(lines).encode("utf-8", "replace")).hexdigest()[:16]


# The digest of a memory section without entries (rendered as no lines at all).
EMPTY_MEMORIES = brief_digest([])


def context_gen(host: str, session_id: str) -> str:
    """This session's current context as the ledger knows it: "<gen>:<at ms>", "" without a record.

    Never reused within a session: the generation only grows, and a record swept
    and rebuilt opens at another time. Stable within a generation: its writes keep
    ``at``. Never raises: an unreadable record is "" (per-context notices then go
    per session), never a failed fetch.
    """
    try:
        record = _read_record(host, session_id)
        if not record.usable:
            return ""
        return f"{record.gen}" if record.at is None else f"{record.gen}:{int(record.at * 1000)}"
    except Exception as exc:  # the ledger request matters more than its generation
        _diag(f"context generation not read: {exc}")
        return ""


def claim_dispatch_hint(host: str, session_id: str) -> Path | None:
    """Take this context's dispatch hint: a marker for exactly one caller per context, else None.

    Owed once a registered project's brief head is in the context. Give the
    marker back (release_dispatch_hint) when the hint could not be written.
    Never raises.
    """
    record = _read_record(host, session_id)
    if not record.usable or not record.project:
        return None
    try:
        marker = _brief_path(host, session_id).with_suffix(f".g{record.gen}.hint")
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return marker
    except OSError:
        return None


def release_dispatch_hint(marker: Path) -> None:
    try:
        marker.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Fetch from the ledger
# ---------------------------------------------------------------------------


class Pending:
    """What the ledger wants this exit to show."""

    __slots__ = ("language", "user_text", "model_text", "delivery_ids", "project_id", "codex_skip_wake_id")

    def __init__(self, language: str, user_text: str, model_text: str, delivery_ids: list,
                 project_id: str = "") -> None:
        self.language = language
        self.user_text = user_text
        self.model_text = model_text
        self.delivery_ids = delivery_ids
        self.project_id = project_id
        self.codex_skip_wake_id = ""


class ContractRefusal(NamedTuple):
    """Repair guidance from a service that refused before running the route."""

    update: str
    detail: str
    version: str
    provider: str
    generation: int | None


def read_contract_refusal(error: BaseException | None) -> ContractRefusal | None:
    """Read the existing contract refusal without consuming other HTTP errors."""
    import http.client
    import urllib.error

    if not isinstance(error, urllib.error.HTTPError):
        return None
    core = _core()
    if core is None or error.code != core.CONTRACT_REFUSED_STATUS:
        return None
    try:
        with error:
            raw = error.read(65_537)
    except (OSError, http.client.HTTPException) as exc:
        _diag(f"contract refusal not read: {exc}")
        return None
    detail = core.contract_refusal(error.code, raw) if len(raw) <= 65_536 else None
    if detail is None:
        return None
    document = json.loads(raw)
    update = document.get("update")
    if update not in ("client", "service"):
        reason = document.get("reason")
        update = "service" if reason == "service_too_old" else ""
        if reason in ("client_too_old", "unreadable"):
            update = "client"
    guidance = ""
    original = document.get("detail")
    if isinstance(original, str) and original.strip():
        # Preserve the spaces inside a quoted path or update command.
        guidance = "".join(" " if _unsafe_char(char) else char for char in strip_ansi(detail)).strip()
    provider = document.get("provider")
    kind = _text_or_none(provider.get("kind")) if isinstance(provider, dict) else None
    window = document.get("contract")
    generation = _integer(window.get("current")) if isinstance(window, dict) else None
    return ContractRefusal(update, guidance, _text_or_none(document.get("service_version")) or "",
                           kind or "", generation)


_CONTRACT_REPAIR = {
    ("zh", "client"): "更新本会话的 AI Team OS 安装，再重开会话。",
    ("zh", "service"): "更新提供本机服务的{installation}，再重启服务。",
    ("zh", ""): "运行 aiteam service status 确认应更新哪一侧。",
    ("en", "client"): "Update this session's AI Team OS install and reopen the session.",
    ("en", "service"): "Update the service's {installation}, then restart the service.",
    ("en", ""): "Check aiteam service status to identify which install to update.",
}
_CONTRACT_SOURCE = {
    "zh": {"desktop": "桌面应用", "source": "源码安装", "package": "Python 包"},
    "en": {"desktop": "desktop app", "source": "source install", "package": "Python package"},
}
_CONTRACT_LINE = {
    "zh": "本机服务（版本 {version}，{provider}，接口 {generation}）因接口不兼容拒绝请求。{repair}",
    "en": "Incompatible local service (version {version}, {provider}, API {generation}). {repair}",
}


def _render_contract_refusal(refusal: ContractRefusal, language: str, reliable: bool) -> tuple[str, str]:
    zh = language == "zh"
    kind = _CONTRACT_SOURCE[language].get(refusal.provider)
    installation = kind or ("安装" if zh else "installation")
    repair = _CONTRACT_REPAIR[(language, refusal.update)].format(installation=installation)
    unknown = "未知" if zh else "unknown"
    version = line_safe(clean_text(refusal.version)) or unknown
    current = refusal.generation
    generation = str(current) if current is not None and 0 <= current <= 999_999_999 else unknown
    line = _fit_line(
        _CONTRACT_LINE[language],
        {"provider": kind or ("来源未知" if zh else "unknown source"), "generation": generation, "repair": repair},
        {"version": version}, {"version": 28}, (),
    )
    parts = [MODEL_HEADER[(language, reliable)].replace("{line}", line)]
    if refusal.detail:
        label = "服务返回的原始指引" if zh else "Server guidance (original)"
        parts.append(f"{label}: {refusal.detail}")
    parts.append(MODEL_CLOSING[language])
    return line, "\n".join(parts)


def _contract_installation(host: str) -> str:
    """Codex can resume one thread in several homes. Claude's session file already includes its folder."""
    if host != "codex":
        return host
    home = _reported_codex_home()
    identity = os.path.realpath(home) if home else ""
    return hashlib.sha256(identity.encode("utf-8", "replace")).hexdigest()[:16]


def emit_contract_refusal(host: str, event: str, payload: dict, opening: Opening, refusal: ContractRefusal,
                          *, source: str = "", model_text: str = "",
                          local_notices: tuple[LocalNotice | None, ...] = ()) -> Emitted:
    """Show an actionable refusal once per session and keep the skipped notices owed."""
    api_up(host)
    session_id = str(payload.get("session_id") or "")
    cwd = str(payload.get("cwd") or os.getcwd())
    language = resolve_language_local(host, cwd)
    reliable = event != "SessionStart" or source == "startup"
    installation, key = _contract_installation(host), sha8(repr(refusal))
    line = note = ""
    # Serialize competing refusal outputs without a persistent claim before stdout.
    # The brief writer uses its own subfolder lock. No request runs under either lock.
    with contextlib.ExitStack() as locks:
        try:
            locks.enter_context(_folder_locked(os_data_dir()))
        except OSError as exc:
            _diag(f"cannot serialize refusal output: {exc}")
        if not _read_record(host, session_id).refused(installation, key):
            line, note = _render_contract_refusal(refusal, language, reliable)
        emitted = emit(host, event, user_text=line, model_text="\n".join(filter(None, (model_text, note))),
                       local_notices=local_notices)
        if reliable and line in emitted.user_lines:
            _write_record(host, session_id, lambda record: _usable(record, time.time()).with_refusal(installation, key))
    fetched = Fetched(ledger=CONTRACT_REFUSED)
    finish(host, session_id, settle(host, source or PROMPT, opening, fetched, Plan("", False, ()),
                                    delivered=emitted.delivered))
    return emitted


def last_failure() -> str:
    """Why the last ``fetch_pending`` returned None: unreachable, timeout, reset, unsupported or error."""
    return _LAST_FAILURE


def fetch_ledger(host: str, event: str, source: str, payload: dict, *, timeout: float = 2.0,
                 deadline: float | None = None, **options) -> tuple[Pending | ContractRefusal | None, str]:
    """Fetch notices, actionable interface guidance or the reason the fetch failed.

    A restarting API can refuse a connection for a moment; only a second connection refusal counts (§10.3.3).
    With ``deadline`` (a ``time.monotonic()`` instant) no request or pause runs past it,
    and time run out is a timeout. Known interface refusals are terminal for
    this request. A ledger 404 is an older service without one.
    """
    def ask() -> tuple[Pending | ContractRefusal | None, str]:
        left = timeout if deadline is None else min(timeout, deadline - time.monotonic())
        if left <= 0:
            return None, "timeout"
        pending = fetch_pending(host, event, source, payload, timeout=left, **options)
        if isinstance(pending, ContractRefusal):
            return pending, CONTRACT_REFUSED
        return pending, "" if pending is not None else last_failure() or "error"

    pending, reason = ask()
    if reason == "unreachable":
        time.sleep(0.3 if deadline is None else min(0.3, max(0.0, deadline - time.monotonic())))
        pending, reason = ask()
    return pending, reason


def failure_reason(exc: BaseException) -> str:
    """Why a request to the API failed: "unreachable", "timeout", "reset", "unsupported" or "error".

    Only a refusal or no route means nothing listens there. A reset or a timeout came
    from something that took the connection, so it is never "the service is not
    running" (docs/session-brief-slim-design.md §10.3.3). "unsupported": 404 or 405.
    """
    import errno
    import http.client
    import socket
    import urllib.error

    if isinstance(exc, urllib.error.HTTPError):
        return "unsupported" if exc.code in (404, 405) else "error"
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
        exc = exc.reason
    if isinstance(exc, TimeoutError) or "timed out" in str(exc):
        return "timeout"
    if isinstance(exc, (ConnectionRefusedError, socket.gaierror)) or (
            isinstance(exc, OSError) and exc.errno in (errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH)):
        return "unreachable"
    if isinstance(exc, (ConnectionError, http.client.HTTPException)):
        return "reset"
    return "error"


def outcome(reason: str, *, not_found_ok: bool = False) -> str:
    """The item result (§10.3.3) of a request that ended with ``reason`` ("" when it answered).

    ``not_found_ok``: a 404 there means the API has nothing of the kind (the ledger of an
    older service, the memories once the API placed the session), which is an answer.
    """
    if not reason or (reason == "unsupported" and not_found_ok):
        return FETCHED
    return REFUSED if reason == "unreachable" else ERROR


def _offset_path(host: str) -> Path:
    return records_path(host).with_name(records_path(host).name + ".offset")


def _read_offset(host: str) -> tuple[int, int]:
    """(inode, byte offset) of the last import. The inode ties the offset to one file generation."""
    try:
        inode, offset = _offset_path(host).read_text(encoding="utf-8").split()
        return int(inode), max(0, int(offset))
    except (OSError, ValueError):
        return 0, 0


def write_offset(host: str, inode: int, value: int) -> None:
    """Keep the larger offset of the same file; a new file generation starts over."""
    try:
        path = _offset_path(host)
    except OSError:
        return
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        stored_inode, stored = _read_offset(host)
        if stored_inode == inode and stored >= value:
            return
        temporary.write_text(f"{inode} {value}", encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass


def unimported(host: str) -> tuple[list, int, int]:
    """Records appended since the last import, the file's inode and the offset they end at."""
    try:
        path = records_path(host)
        with open(path, "rb") as handle:
            stat = os.fstat(handle.fileno())
            stored_inode, offset = _read_offset(host)
            if stored_inode != stat.st_ino or offset > stat.st_size:
                offset = 0
            handle.seek(offset)
            data = handle.read(_IMPORT_MAX_BYTES)
    except OSError:
        return [], 0, 0
    end = data.rfind(b"\n")
    if end < 0:
        return [], stat.st_ino, offset
    records = []
    consumed = 0
    for raw in data[: end + 1].split(b"\n")[:-1]:
        if len(records) >= _IMPORT_MAX_RECORDS:
            break
        consumed += len(raw) + 1
        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(record, dict) and record.get("kind") in _IMPORTED_KINDS:
            records.append(record)
    return records, stat.st_ino, offset + consumed


def rotate(host: str) -> None:
    """Keep one old generation once everything in the current file was imported.

    The old generation holds only imported records, so losing it loses nothing
    that is not already in the ledger.
    """
    try:
        path = records_path(host)
        stat = path.stat()
        inode, offset = _read_offset(host)
        if stat.st_size <= _ROTATE_BYTES or inode != stat.st_ino or offset < stat.st_size:
            return
        if path.stat().st_ino != stat.st_ino:
            return  # another hook rotated it first
        old = path.with_name(path.name + ".1")
        os.replace(path, old)
        # A record appended between the size check and the rename moved with the
        # file; carry it into the new generation so it is still imported.
        with open(old, "rb") as handle:
            handle.seek(stat.st_size)
            late = handle.read()
        if late:
            fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, late)
            finally:
                os.close(fd)
    except OSError:
        pass


def _failure(reason: str) -> None:
    global _LAST_FAILURE
    _LAST_FAILURE = reason


def _env_flag(name: str) -> bool | None:
    value = os.environ.get(name, "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return None


# Claude Code's global config (not a settings file, see hook_core.cc_global_config).
# Read only for the fullscreen crash latch; a larger file is treated as
# unreadable rather than parsed on a prompt.
_GLOBAL_CONFIG_MAX_BYTES = 16 * 1024 * 1024


def _cc_global_config() -> Path:
    return _path_core().cc_global_config()


def _fullscreen_crash_latched() -> bool:
    """Did Claude Code switch fullscreen off after crashing in it? Unreadable counts as yes."""
    try:
        path = _cc_global_config()
        if path.stat().st_size > _GLOBAL_CONFIG_MAX_BYTES:
            return True
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return True
    return not isinstance(config, dict) or bool(config.get("fullscreenAutoDisabled"))


def tui_env() -> str:
    """What this session's side forces on the renderer, "" when the ``tui`` setting decides.

    The API reads the settings but sees neither this environment nor Claude
    Code's global config, so the exits report them, in Claude Code's own order:
    screen-reader mode (CLAUDE_AX_SCREEN_READER) keeps the classic renderer;
    CLAUDE_CODE_NO_FLICKER=0 or CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN turns
    fullscreen off and CLAUDE_CODE_NO_FLICKER=1 on; after that, a fullscreen
    session that crashed leaves ``fullscreenAutoDisabled`` in the global config
    and the classic renderer is used until the user turns fullscreen back on.
    "default" whenever that config cannot be read: a /clear line then counts as
    unconfirmed, and an action-level line is shown once more rather than lost.
    """
    if _env_flag("CLAUDE_AX_SCREEN_READER"):
        return "default"
    no_flicker = _env_flag("CLAUDE_CODE_NO_FLICKER")
    if _env_flag("CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN") or no_flicker is False:
        return "default"
    if no_flicker:
        return "fullscreen"
    return "default" if _fullscreen_crash_latched() else ""


def fetch_pending(host: str, event: str, source: str, payload: dict, *, reader: str = "",
                  project_id: str = "", timeout: float, codex_launch: dict | None = None,
                  codex_wake_id: str | None = None) -> Pending | ContractRefusal | None:
    """POST this host's local records. Return notices, interface guidance or None on other failures."""
    import urllib.error
    import urllib.parse
    import urllib.request

    _failure("")
    payload = payload if isinstance(payload, dict) else {}
    try:
        records, inode, end = unimported(host)
        emitted = []
        for record in records:
            if record.get("kind") == "emitted":
                emitted.extend(str(i) for i in record.get("delivery_ids") or [] if i)
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
        session_id = str(payload.get("session_id") or "")[:256]
        body = {
            "host": host,
            "event": event,
            "source": source or "",
            "session_id": session_id,
            "cwd": cwd or os.getcwd(),
            "project_id": project_id or "",
            "reader": reader or "",
            "transcript_path": str(payload.get("transcript_path") or "")[:4096],
            "context_gen": context_gen(host, session_id)[:64],
            "facts": {
                "entrypoint": os.environ.get("CLAUDE_CODE_ENTRYPOINT", "") if host == "cc" else "",
                "config_dir": _reported_config_dir() if host == "cc" else "",
                "tui_env": tui_env() if host == "cc" else "",
                "fallback_language": system_language() or "",
                "local_records": records,
                "emitted": emitted[:500],
            },
        }
        if host == "codex" and codex_launch is not None:
            body["codex_launch"] = codex_launch
        url = api_url()
        if host == "codex":
            core = _core()
            if core is not None and core.is_loopback_host(urllib.parse.urlsplit(url).hostname):
                body["facts"]["codex_home_dir"] = _reported_codex_home()
                if codex_wake_id is not None:
                    body["codex_wake_id"] = codex_wake_id
                    # Only the local API can match this digest to the native turn
                    # and the exact pointer. Neither the prompt nor turn ID leaves the hook.
                    turn, prompt = payload.get("turn_id"), payload.get("prompt")
                    if isinstance(turn, str) and isinstance(prompt, str):
                        body["codex_wake_proof"] = hashlib.sha256(f"{turn}\n{prompt}".encode()).hexdigest()
        request = urllib.request.Request(
            f"{url}/api/notices/pending",
            # ASCII escapes, not raw UTF-8: a lone surrogate (from a path, say) has no
            # UTF-8 form and would stop the request here; escaped, it reaches the API,
            # which replaces it with U+FFFD for this route.
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with open_api(request, timeout) as response:
            raw = response.read(65_537)
        if len(raw) > 65_536:
            _failure("error")
            return None
        document = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        refused = read_contract_refusal(exc)
        if refused is not None:
            return refused
        _failure(failure_reason(exc))
        return None
    if isinstance(document, dict) and document.get("success") is False:
        _failure("error")
        return None
    if isinstance(document, dict) and isinstance(document.get("data"), dict):
        document = document["data"]
    if not isinstance(document, dict):
        _failure("error")
        return None
    user_text = document.get("user_text")
    model_text = document.get("model_text")
    ids = document.get("delivery_ids")
    language = document.get("language")
    resolved_project_id = document.get("project_id", "")
    # An old API may answer 200 with an unrelated object. Treat that as a
    # failed fetch so callers retain their channel fallback, without advancing
    # the local import offset or clearing a service-down marker.
    if (language not in ("zh", "en") or not isinstance(user_text, str)
            or not isinstance(model_text, str) or not isinstance(ids, list)
            or not isinstance(resolved_project_id, str)
            or any(not isinstance(item, str) or not item for item in ids)):
        _failure("error")
        return None
    if (codex_wake_id and body.get("codex_wake_proof") and document.get("codex_skip_wake_id") == codex_wake_id
            and resolved_project_id and not (ids or user_text or model_text)):
        # No local records were imported or notices claimed for a stopped prompt.
        skipped = Pending(language, "", "", [], resolved_project_id)
        skipped.codex_skip_wake_id = codex_wake_id
        return skipped
    if inode:
        write_offset(host, inode, end)
        rotate(host)
    api_up(host)
    return Pending(
        language if language in ("zh", "en") else "en",
        user_text if isinstance(user_text, str) else "",
        model_text if isinstance(model_text, str) else "",
        [str(i) for i in ids if isinstance(i, (str, int))] if isinstance(ids, list) else [],
        resolved_project_id,
    )


# ---------------------------------------------------------------------------
# Install state (written by auto_install, read by session_bootstrap)
# ---------------------------------------------------------------------------


def install_state_path() -> Path:
    return os_data_dir() / "install-state.json"


def read_install_state() -> dict:
    try:
        state = json.loads(install_state_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def install_in_progress(state: dict, now: float | None = None) -> bool:
    """An install that started less than INSTALL_STALE_S ago and has not finished."""
    if state.get("phase") != "installing":
        return False
    try:
        started = float(state.get("started_at") or 0)
    except (TypeError, ValueError):
        return False
    return 0 <= (time.time() if now is None else now) - started < INSTALL_STALE_S
