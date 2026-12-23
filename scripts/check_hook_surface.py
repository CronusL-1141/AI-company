#!/usr/bin/env python3
"""I8 — hook registration surface machine check.

Two entry points install AI Team OS and each one carries its own hook table:

  * plugin mode  → plugin/hooks/hooks.json          (read by CC, and by
                   auto_install._sync_main_chain when it converges the chain)
  * source mode  → install.py PROCESS_HOOKS         (written into ~/.claude/settings.json)

The events that are only recorded run no process: both paths register them from one
table, http_hooks.HTTP_HOOKS (install.py and auto_install render it with the machine's
service address, and never into the static hooks.json). They count as covered events
here, and an event Claude Code posts must not also be forwarded by the script it replaced.

When they disagree the project ships two different operating systems depending on
how the user installed it — the 2026-07-27 audit found the source path missing
four whole events (TaskCreated / UserPromptSubmit / PermissionDenied / PreCompact)
and registering PreToolUse hooks under the wrong matcher. This check pins them
together on (event, matcher, script, arg, timeout) and additionally pins the
hook counts of the bilingual READMEs and guides to the manifest. Retirement is part of the surface
too: both install paths carry a retired-script list, and the two must agree.

Every Python file in each hook directory must also be accounted for by that
directory's own registration source or an explicit, reasoned exception below.
Codex uses its independent surface.py, never the CC registration table.

Document coverage is deliberately exhaustive: the first version of this check only
pinned the "Hook System (N scripts across M Lifecycle Events)" section heading,
so the same event count restated in the feature list and in the directory tree
drifted unnoticed (v1.10.3 shipped with three stale "12 lifecycle events" copies
while the heading said 11). Every numbered lifecycle-event claim in either README
is now pinned to the manifest, and so is the plugin.json description, which
states the same two counts to every marketplace user.

Usage: python3 scripts/check_hook_surface.py    (from the repo root)
Exit code: 0 = aligned, 1 = drift.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# auto_install.py is the plugin's self-heal entry: it bootstraps the chain from
# outside, so it is registered in hooks.json but must never be in the installed
# chain. It is the only legitimate plugin-side-only hook.
PLUGIN_ONLY_SCRIPTS = {"auto_install.py"}

# These are reviewed exceptions, not an import-graph heuristic: importing an
# orphan must never make it silently pass. Keep the installer support tables
# pinned to the library exceptions so a new module needs a written reason too.
CC_LIBRARY_FILES = {
    "hook_core.py": "共享事件处理与上下文清洗库，不是生命周期入口",
    "hook_delivery.py": "CC 事件分类投递与本机账本库，由入口调用",
    "user_notice.py": "用户提示单出口库，由入口调用",
    "branch_claim.py": "分支认领（S5）的状态与存活判定库，由 workflow_reminder 调用；"
                       "另带手动释放命令行，不注册为生命周期 hook",
    "teardown_guard.py": "worktree/分支拆除评估（S4）库，由 workflow_reminder 调用，不注册为生命周期 hook",
    "shell_lexer.py": "Bash 命令行的词法与归哪个守卫的判断（S3–S5 与看门狗共用），"
                      "由 workflow_reminder 在武装看门狗前载入",
    "managed_paths.py": "受管目录写删的唯一链接规则库（D8 搬进 hook 目录），由版本库模块、插件自愈与主链清理调用",
    "hook_versions.py": "受管 hook 目录的版本目录、CURRENT 指针、入口桩与注册合并库（安装原子切换），由安装器调用",
    "http_hooks.py": "由 Claude Code 直接投递的 hook 的登记表与「为什么送不到」的判定，由安装器、插件自愈与"
                     "会话启动提示调用",
    "brief_text.py": "会话简报的文字，由 session_bootstrap 与服务端（turns/brief）共用",
    "chain_orphan.py": "插件已移除、注册还在的判定，由 session_bootstrap 与服务端（cc_turns）共用",
    "session_facts.py": "会话进程才知道的事实（入口、语言、窗口大小等）的存取，session_bootstrap 写、服务端读",
    # 已不注册：Claude Code 直接投递这些事件。更新前打开的会话重启前仍按旧注册运行它们，所以继续随包分发。
    "deep_review_link.py": "已不注册；服务端 cc_tool_followups 用它的解析",
    "agent_watermark.py": "已不注册；服务端 cc_tool_followups 与 cc_turns 用它的判定",
    "context_tracker.py": "已不注册；服务端 cc_turns 用它的读取与文案",
    "inject_subagent_context.py": "已不注册；服务端 turns/subagent 用它的渲染与派单解析",
    "channel_unread.py": "已不注册；提问改由服务端 turns/prompt 答复",
    "permission_denied_recovery.py": "已不注册；改由服务端 turns/denial 判断",
    "pre_compact_save.py": "已不注册；服务端 cc_turns 用它的记录函数",
}
# The entry stub is the bytes every registered name at a chain root holds; the installers
# write it there, it never goes into a version folder and is never registered itself.
CC_STUB_FILES = {
    "entry_stub.py": "入口桩源文件：安装器把它写到链根目录每个入口名下，自身不注册、不进版本目录",
}
CC_MANUAL_FILES = {
    "uninstall_main_chain.py": "卸载后遗留主链的手动预览/确认入口，不能注册为生命周期 hook",
}
SOURCE_PACKAGE_FILES = {
    "__init__.py": "Python 包声明，不是生命周期入口",
}
CODEX_LIBRARY_FILES = {
    "codex_observation.py": "Codex 线程元信息观测库，由适配器入口调用",
    "codex_completion_delivery.py": "Codex 完成事件投递库，由适配器入口调用",
    "tool_catalog_codex.py": "Codex 工具提示目录库，由适配器入口调用",
}
# Every observer version folder carries these shared modules besides surface.py's entries and
# CODEX_SUPPORT_MODULES (src/aiteam/services/codex_release.py SHARED_MODULES); I1 pins their bytes.
CODEX_SHARED_FILES = {
    "hook_core.py": "两宿主共用的事件处理核心库，适配器显式分发",
    "user_notice.py": "两宿主共用的用户提示库，适配器显式分发",
}

# `<anything> ".../hooks/<script>.py"[ <arg>]` — same shape both manifests use.
_CMD_RE = re.compile(r'/hooks/([\w-]+\.py)"?(?:\s+(\S+))?\s*$')


def _load_manifest() -> tuple[set[tuple], set[str], list[str], list[str]]:
    """Parse plugin/hooks/hooks.json.

    Returns (comparable_surface, every_registered_script, events, errors). The
    comparable surface excludes PLUGIN_ONLY_SCRIPTS; the script set keeps them
    (they are still part of "how many hooks does this OS ship").
    """
    errors: list[str] = []
    path = ROOT / "plugin" / "hooks" / "hooks.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    surface: set[tuple] = set()
    scripts: set[str] = set()

    for event, groups in data.get("hooks", {}).items():
        for group in groups:
            matcher = group.get("matcher", "")
            for hook in group.get("hooks", []):
                command = hook.get("command", "")
                # The self-heal entry ships as a cross-platform `case ... esac`
                # launcher, which no "<interpreter> <script> [arg]" regex can parse.
                plugin_only = next(
                    (name for name in PLUGIN_ONLY_SCRIPTS if name in command), None
                )
                if plugin_only:
                    scripts.add(plugin_only)
                    continue
                match = _CMD_RE.search(command)
                if not match:
                    errors.append(
                        f"hooks.json:{event}: 无法解析 hook 命令 → {command[:80]!r}"
                    )
                    continue
                script, arg = match.group(1), match.group(2) or ""
                scripts.add(script)
                surface.add((event, matcher, script, arg, hook.get("timeout")))
    return surface, scripts, list(data.get("hooks", {})), errors


def _load_installer_surface() -> set[tuple]:
    """Read PROCESS_HOOKS out of the root install.py without running it."""
    spec = importlib.util.spec_from_file_location("install_surface", ROOT / "install.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {
        (event, matcher, script, arg, timeout)
        for event, matcher, entries in module.PROCESS_HOOKS
        for script, arg, timeout in entries
    }


def scan_forwarded_twice(surface: set[tuple], posted: tuple[tuple, ...], script: str) -> list[str]:
    """An event Claude Code posts to the service itself must not also be forwarded by ``script``."""
    events = {event for event, _matcher, _timeout in posted}
    return [f"{_describe(entry)}: 该事件已由 http 项投递，不能再由脚本转发一次"
            for entry in sorted(surface) if entry[0] in events and entry[2] == script]


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def scan_hook_directory(
    directory: Path, registered: set[str], exceptions: dict[str, str], label: str,
) -> list[str]:
    """Account for all Python files, and reject stale or ambiguous exceptions."""
    if not directory.is_dir():
        return [f"{label}: hook 目录不存在"]

    failures = []
    files = {path.relative_to(directory).as_posix() for path in directory.rglob("*.py") if path.is_file()}
    for name, reason in sorted(exceptions.items()):
        if Path(name).name != name or not name.endswith(".py"):
            failures.append(f"{label}: 白名单必须是目录内的 Python 文件名: {name!r}")
        if not isinstance(reason, str) or not reason.strip():
            failures.append(f"{label}/{name}: 白名单缺少理由")
        if name not in files:
            failures.append(f"{label}/{name}: 白名单文件不存在")
        if name in registered:
            failures.append(f"{label}/{name}: 同时注册为 hook 和白名单例外，须明确用途")
    for name in sorted(registered - files):
        failures.append(f"{label}/{name}: 注册了不存在的脚本")
    for name in sorted(files - registered - exceptions.keys()):
        failures.append(f"{label}/{name}: 孤儿 Python 文件，未注册且不在带理由的库/手动入口白名单")
    return failures


def scan_support_modules(declared: tuple[str, ...], expected: dict[str, str], label: str) -> list[str]:
    """A support declaration alone cannot grant an unreviewed exception."""
    failures = []
    for name in sorted(set(declared) - expected.keys()):
        failures.append(f"{label}: {name} 缺少带理由的库模块白名单")
    for name in sorted(expected.keys() - set(declared)):
        failures.append(f"{label}: 缺少白名单库模块 {name}，安装时会漏分发")
    if len(declared) != len(set(declared)):
        failures.append(f"{label}: 库模块重复登记")
    return failures


def _directory_coverage(manifest_scripts: set[str], installer_surface: set[tuple]) -> list[str]:
    installer = _load_module(ROOT / "install.py", "install_directory_coverage")
    codex = _load_module(ROOT / "plugin/harness/codex/surface.py", "codex_directory_coverage")
    failures = scan_support_modules(
        installer.HOOK_SUPPORT_MODULES, CC_LIBRARY_FILES, "install.py HOOK_SUPPORT_MODULES",
    )
    failures.extend(scan_support_modules(
        codex.CODEX_SUPPORT_MODULES, CODEX_LIBRARY_FILES, "surface.py CODEX_SUPPORT_MODULES",
    ))
    directories = (
        ("plugin/hooks", manifest_scripts, CC_LIBRARY_FILES | CC_MANUAL_FILES | CC_STUB_FILES),
        ("src/aiteam/hooks", {entry[2] for entry in installer_surface},
         CC_LIBRARY_FILES | CC_MANUAL_FILES | CC_STUB_FILES | SOURCE_PACKAGE_FILES),
        ("plugin/harness/codex/hooks", set(codex.CODEX_HOOK_SCRIPTS),
         CODEX_LIBRARY_FILES | CODEX_SHARED_FILES),
    )
    for label, registered, exceptions in directories:
        failures.extend(scan_hook_directory(ROOT / label, registered, exceptions, label))
    return failures


def scan_retired_parity(installer: tuple, plugin: tuple) -> list[str]:
    """Both install paths must retire the same hooks.

    The source update (install.py) and the plugin self-heal (auto_install) each
    carry the retired-script list, because auto_install is stdlib-only and runs
    from the plugin cache where install.py does not exist. A name missing on one
    side means that side keeps registering and running a hook the other retired.
    Pure over the two lists so the drift behaviour is unit-testable.
    """
    failures = []
    for name in sorted(set(installer) - set(plugin)):
        failures.append(
            f"plugin/hooks/auto_install.py RETIRED_HOOK_SCRIPTS 缺少 {name}"
            "（install.py 已退役）：插件用户会一直留着它的注册和副本"
        )
    for name in sorted(set(plugin) - set(installer)):
        failures.append(
            f"install.py RETIRED_HOOK_SCRIPTS 缺少 {name}"
            "（auto_install 已退役）：源码安装会一直留着它的注册和副本"
        )
    return failures


def _retired_parity(manifest_scripts: set[str]) -> list[str]:
    installer = tuple(_load_module(ROOT / "install.py", "install_retired").RETIRED_HOOK_SCRIPTS)
    plugin = tuple(
        getattr(
            _load_module(ROOT / "plugin" / "hooks" / "auto_install.py", "auto_install_retired"),
            "RETIRED_HOOK_SCRIPTS",
            (),
        )
    )
    failures = scan_retired_parity(installer, plugin)
    for name in sorted(set(installer) & manifest_scripts):
        failures.append(f"hooks.json 仍注册已退役的 {name}")
    return failures


def _describe(entry: tuple) -> str:
    event, matcher, script, arg, timeout = entry
    shown_matcher = matcher or "(无 matcher)"
    shown_arg = f" {arg}" if arg else ""
    return f"{event} [{shown_matcher}] → {script}{shown_arg} (timeout={timeout})"


# The hook section lives in the technical reference; every other guide and both READMEs may restate a count.
_HEADLINE_RE = {
    "docs/technical-reference.md": re.compile(r"Hook System \((\d+) scripts? across (\d+) Lifecycle Events"),
    "docs/technical-reference.zh-CN.md": re.compile(r"Hook 系统（(\d+) 个脚本 / (\d+) 个生命周期事件"),
}

_COUNTED_DOCS = ("README.md", "README.zh-CN.md", "plugin/README.md", "docs/features.md", "docs/features.zh-CN.md",
                 *_HEADLINE_RE)

# Every other place these documents state a lifecycle-event count. A bare
# "lifecycle event" with no number in front (e.g. "Record sub-Agent lifecycle
# event") is prose, not a claim, and must not be matched.
_EVENT_ANCHOR_RE = (
    re.compile(r"(\d+)\s+(?:CC\s+)?[Ll]ifecycle\s+[Ee]vents?"),
    re.compile(r"(\d+)\s*个\s*(?:CC\s*)?生命周期事件"),
)


def scan_event_anchors(text: str, event_count: int, name: str) -> list[str]:
    """Report every numbered lifecycle-event claim in ``text`` that isn't ``event_count``.

    Pure over the text so the drift behaviour is unit-testable without touching
    the real READMEs.
    """
    failures = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for regex in _EVENT_ANCHOR_RE:
            for match in regex.finditer(line):
                if int(match.group(1)) != event_count:
                    failures.append(
                        f"{name}:{lineno}: 生命周期事件数声明 \"{match.group(0).strip()}\" "
                        f"≠ 清单实测 {event_count}（plugin/hooks/hooks.json）"
                    )
    return failures


def _readme_counts(script_count: int, event_count: int) -> list[str]:
    """Pin every hook count in the bilingual READMEs and guides to the manifest."""
    failures: list[str] = []
    for name in _COUNTED_DOCS:
        failures.extend(scan_event_anchors((ROOT / name).read_text(encoding="utf-8"), event_count, name))
    for name, pattern in _HEADLINE_RE.items():
        match = pattern.search((ROOT / name).read_text(encoding="utf-8"))
        if not match:
            failures.append(f"{name}: 找不到 Hook 系统标题行——无法核对脚本/事件数")
        else:
            scripts, events = int(match.group(1)), int(match.group(2))
            if scripts != script_count or events != event_count:
                failures.append(
                    f"{name}: 声明 {scripts} 脚本 / {events} 事件 ≠ 清单实测 "
                    f"{script_count} 脚本 / {event_count} 事件（plugin/hooks/hooks.json）"
                )
    return failures


_PLUGIN_COUNTS_RE = re.compile(r"(\d+) hook(?:s| scripts?)? across (\d+) lifecycle events?")


def scan_plugin_description(description: str, script_count: int, event_count: int) -> list[str]:
    """Pin the plugin.json description's hook and event counts to the manifest.

    Pure over the text so the drift behaviour is unit-testable. A description that
    no longer states the counts is reported too: the claim moved, it did not vanish.
    """
    match = _PLUGIN_COUNTS_RE.search(description)
    if not match:
        return ["plugin.json: description 里找不到「N hooks across M lifecycle events」——无法核对 hook 数"]
    hooks, events = int(match.group(1)), int(match.group(2))
    if hooks != script_count or events != event_count:
        return [
            f"plugin.json: 声明 {hooks} hooks / {events} 事件 ≠ 清单实测 "
            f"{script_count} 脚本 / {event_count} 事件（plugin/hooks/hooks.json）"
        ]
    return []


def _plugin_counts(script_count: int, event_count: int) -> list[str]:
    path = ROOT / "plugin" / ".claude-plugin" / "plugin.json"
    description = json.loads(path.read_text(encoding="utf-8")).get("description", "")
    return scan_plugin_description(description, script_count, event_count)


def _posted_hooks():
    """The table of the hooks Claude Code posts itself (aiteam.hooks.http_hooks)."""
    return _load_module(ROOT / "src/aiteam/hooks/http_hooks.py", "http_hooks_surface")


def _covered_events(manifest_events: list[str]) -> list[str]:
    """Every event the hooks cover: those the manifest registers and those Claude Code posts."""
    return sorted({*manifest_events, *(event for event, _matcher, _timeout in _posted_hooks().HTTP_HOOKS)})


def main() -> int:
    manifest, scripts, manifest_events, failures = _load_manifest()
    installer = _load_installer_surface()

    for entry in sorted(manifest - installer):
        failures.append(f"install.py 缺少（hooks.json 有）: {_describe(entry)}")
    for entry in sorted(installer - manifest):
        failures.append(f"hooks.json 缺少（install.py 有）: {_describe(entry)}")

    http_hooks = _posted_hooks()
    failures.extend(scan_forwarded_twice(installer, http_hooks.HTTP_HOOKS, http_hooks.REPLACED_SCRIPT))
    events = _covered_events(manifest_events)

    # Hook counts: scripts include the plugin-only self-heal entry.
    failures.extend(_readme_counts(len(scripts), len(events)))
    failures.extend(_plugin_counts(len(scripts), len(events)))

    # Both install paths retire the same hooks, and nothing retired is still registered.
    failures.extend(_retired_parity(scripts))

    failures.extend(_directory_coverage(scripts, installer))

    # Every registered script must exist on disk in both distribution copies.
    for script in sorted(scripts):
        if not (ROOT / "plugin" / "hooks" / script).is_file():
            failures.append(f"hooks.json 注册了不存在的脚本: plugin/hooks/{script}")
        elif script not in PLUGIN_ONLY_SCRIPTS and not (
            ROOT / "src" / "aiteam" / "hooks" / script
        ).is_file():
            failures.append(f"注册的 hook 缺少包内孪生副本: src/aiteam/hooks/{script}")

    if failures:
        for failure in failures:
            print(f"❌ {failure}")
        print(f"\n结论: ❌ hook 注册面漂移 {len(failures)} 处")
        return 1

    print(
        f"✅ hook 注册面一致: {len(events)} 事件（其中 {len(http_hooks.HTTP_HOOKS)} 项由宿主直接投递）/ "
        f"{len(scripts)} 脚本 · "
        f"install.py 与 hooks.json 逐条对齐（事件/matcher/参数/timeout）· 两条安装路径退役清单一致 · "
        f"双语 README、指南与 plugin.json 数字相符 · CC/Codex 三处目录无孤儿 Python 文件"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
