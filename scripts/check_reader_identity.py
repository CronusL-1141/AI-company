#!/usr/bin/env python3
"""I21 —— 两侧的信道共享名必须互斥，且与身份规则里的共享名表一致。

信道未读按 (reader, channel, project_id) 记已读水位，reader 是被点名的名字。每个会话
有自己的名字（基础名、声明名、task-<任务前 8 位>），未读提示按这些名字取；此外各宿主
的未读入口仍写死一个**共享名**作兼容：CC 侧由服务端答复提问，cc_turns.py 的 LEADER_READER 写
leader-cc，Codex 侧 surface.py 的 CODEX_HOOK_SURFACE 写 leader-codex。

把这件事变成机检，是因为配错的后果既严重又完全无声：两侧若共用同一个 reader，
任意一侧读完消息推进水位，**另一侧的徽章会一起消失**——发给它的消息它永远不会被
提示，而两侧各自的测试全都照常通过。这正是这个功能反复要防的形状：全绿，用户那边
什么都不发生。

四条断言：
1. 两侧各自注册的 reader 集合不相交。
2. 同一侧内部不出现两个不同的 reader（一个入口只有一个身份）。
3. reader 非空且形如名字——空串会让 hook 静默退出，等于这个功能没装。
4. 旧消息使用的共享名表（src/aiteam/types.py 的 SHARED_NAMES，语法解析
   读取，不导入）与两侧注册的 reader 逐个对上，宿主也对上。表没跟上注册面时，新的共享
   名会被当成普通名字（谁都能声明它），声明过名字的会话对它不再只报数。

Codex 侧尚未落地该 hook 时跳过对比而非报错：适配器分批交付是既定节奏，缺席不是
违规；但只要两侧都出现了，就必须互斥。
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CC_ANSWERS = ROOT / "src" / "aiteam" / "api" / "cc_turns.py"
IDENTITY_RULES = ROOT / "src" / "aiteam" / "types.py"
# HarnessId members of the shared-name table, as the two sides are named here.
_SIDE_OF_HARNESS = {"CLAUDE_CODE": "cc", "CODEX": "codex"}

# 本机检只关心承载 reader 身份的入口。别的 hook 的 argv 是事件名，不参与。
READER_CARRYING_SCRIPTS = ("channel_unread_codex.py",)

# 角色标识的形状：字母数字连字符下划线，不含空格与路径分隔符。
_READER_RE = re.compile(r"^[a-zA-Z0-9_\-]{1,100}$")


def _load(path: Path, name: str):
    """按文件路径加载纯数据模块。"""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法为 {path} 建立 spec")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cc_readers(errors: list[str]) -> set[str]:
    """CC 侧的 reader：服务端答复 Claude Code 提问时用的 LEADER_READER（语法解析读取，不导入）。"""
    try:
        tree = ast.parse(CC_ANSWERS.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        errors.append(f"{CC_ANSWERS.name} 读不出（{type(exc).__name__}: {exc}）")
        return set()
    readers = {node.value.value for node in tree.body
               if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
               and [getattr(target, "id", "") for target in node.targets] == ["LEADER_READER"]}
    if not readers:
        errors.append(f"{CC_ANSWERS.name} 里没有 LEADER_READER，CC 侧的 reader 无从核对")
    return readers


def _codex_readers(errors: list[str]) -> set[str]:
    """从 surface.py 的 CODEX_HOOK_SURFACE 收集 Codex 侧的 reader。

    条目形状：(event, matcher, kind, [(script, arg, timeout, extra), ...])
    """
    surface_path = ROOT / "plugin" / "harness" / "codex" / "surface.py"
    if not surface_path.exists():
        return set()
    try:
        surface = _load(surface_path, "_i21_surface")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"surface.py 无法导入（{type(exc).__name__}: {exc}）")
        return set()

    readers: set[str] = set()
    for entry in getattr(surface, "CODEX_HOOK_SURFACE", []):
        handlers = entry[-1]
        for handler in handlers:
            script = handler[0]
            arg = handler[1] if len(handler) > 1 else ""
            if script in READER_CARRYING_SCRIPTS:
                readers.add((arg or "").strip())
    return readers


def _shared_names(errors: list[str], path: Path = IDENTITY_RULES) -> dict[str, str]:
    """共享名表：名字 -> 宿主（cc / codex），从 SHARED_NAMES 的字典字面量里解析。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        errors.append(f"{path.name} 无法解析（{type(exc).__name__}: {exc}）")
        return {}
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else (
            node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else None)
        if isinstance(target, ast.Name) and target.id == "SHARED_NAMES":
            table = _name_to_side(node.value)
            if not table:
                errors.append(f"{path.name} 的 SHARED_NAMES 不是「名字: HarnessId.成员」的字典字面量，机检读不出")
            return table
    errors.append(f"{path.name} 里没有 SHARED_NAMES —— 共享名表缺失")
    return {}


def _name_to_side(value: ast.expr | None) -> dict[str, str]:
    """``{"leader-cc": HarnessId.CLAUDE_CODE, ...}`` as name -> side; {} for any other shape."""
    if not isinstance(value, ast.Dict):
        return {}
    table: dict[str, str] = {}
    for key, member in zip(value.keys, value.values, strict=True):
        side = _SIDE_OF_HARNESS.get(member.attr) if isinstance(member, ast.Attribute) else None
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)) or side is None:
            return {}
        table[key.value] = side
    return table


def evaluate_shared(cc: set[str], codex: set[str], table: dict[str, str]) -> list[str]:
    """两侧注册的 reader 与共享名表逐个对上（只比已落地的一侧）。"""
    errors: list[str] = []
    for side, readers in (("cc", cc), ("codex", codex)):
        if not readers:
            continue
        expected = {name for name, host in table.items() if host == side}
        for reader in sorted(readers - expected):
            errors.append(
                f"{side} 侧注册的 reader {reader!r} 不在共享名表（types.SHARED_NAMES）里或宿主不对 —— "
                "它会被当成普通名字，谁都能声明"
            )
        for name in sorted(expected - readers):
            errors.append(
                f"共享名表把 {name!r} 记在 {side} 侧，但 {side} 侧注册面没有这个 reader —— "
                "声明过名字的会话对它只报数，却没有会话按它取数"
            )
    return errors


def _check_shape(side: str, readers: set[str], errors: list[str]) -> None:
    for reader in readers:
        if not reader:
            errors.append(
                f"{side} 注册了空的 reader —— hook 拿不到身份会静默退出，等于没装"
            )
        elif not _READER_RE.match(reader):
            errors.append(f"{side} 的 reader {reader!r} 不是合法角色标识")
    if len(readers) > 1:
        errors.append(
            f"{side} 出现 {len(readers)} 个不同 reader（{sorted(readers)}）—— "
            "一个入口只应有一个身份，多身份会让水位记在谁头上变得不可预期"
        )


def evaluate(cc: set[str], codex: set[str]) -> list[str]:
    """给定两侧的 reader 集合，返回问题列表（空列表 = 通过）。

    与文件读取分离，好让单测直接构造场景——一个从未被证明能变红的机检等于没有。
    """
    errors: list[str] = []
    _check_shape("CC 侧", cc, errors)
    _check_shape("Codex 侧", codex, errors)

    overlap = cc & codex
    if overlap:
        errors.append(
            f"两侧共用 reader {sorted(overlap)} —— 一侧读完推进水位会连带清掉另一侧的"
            "徽章，发给它的消息永远不会被提示，而两侧测试都照常通过"
        )
    return errors


def main() -> int:
    errors: list[str] = []
    cc = _cc_readers(errors)
    codex = _codex_readers(errors)
    errors.extend(evaluate(cc, codex))
    errors.extend(evaluate_shared(cc, codex, _shared_names(errors)))

    if errors:
        print(f"[FAIL] I21: {len(errors)} 处读者身份问题")
        for error in errors:
            print(f"  - {error}")
        return 1

    if not cc and not codex:
        print("[OK] I21: 两侧均未注册信道读者入口（该能力尚未落地，无可比对）")
        return 0
    if not codex:
        print(f"[OK] I21: CC 侧 reader={sorted(cc)}；Codex 侧尚未落地该入口，暂无可比对")
        return 0
    if not cc:
        print(f"[OK] I21: Codex 侧 reader={sorted(codex)}；CC 侧尚未落地该入口，暂无可比对")
        return 0

    print(f"[OK] I21: 共享名互斥且与共享名表一致（CC {sorted(cc)} ∩ Codex {sorted(codex)} = ∅）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
