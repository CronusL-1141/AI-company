"""Command line: ``python3 scripts/arch_baseline <section> [options]`` (see the package docstring)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import time
from datetime import date
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent


def _load_package() -> None:
    """Import this folder as the ``arch_baseline`` package without putting scripts/ on sys.path."""
    if "arch_baseline" in sys.modules:
        return
    spec = importlib.util.spec_from_file_location(
        "arch_baseline", PACKAGE_DIR / "__init__.py", submodule_search_locations=[str(PACKAGE_DIR)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["arch_baseline"] = module
    spec.loader.exec_module(module)


_load_package()

from aiteam import paths  # noqa: E402
from arch_baseline import (  # noqa: E402 - the package is importable only after _load_package()
    code_ledger,
    cpu,
    db_size,
    db_usage,
    hook_bench,
    hook_registry,
    procs,
    routes,
    summary,
    testlock_history,
    transcripts,
)
from arch_baseline.common import TESTLOCK_HINT, Window, write_json  # noqa: E402

SECTIONS = (
    procs,
    hook_registry,
    hook_bench,
    transcripts,
    db_size,
    db_usage,
    routes,
    code_ledger,
    testlock_history,
    cpu,
    summary,
)
LIGHT = tuple(s for s in SECTIONS if not s.HEAVY and s is not summary)


def _shared(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="输出 JSON 而不是 Markdown 表")
    parser.add_argument("--out", default="", help="另把结果写成 DIR/<节名>.json，供 summary --from 读")
    parser.add_argument("--days", type=int, default=30, help="窗口天数（本机整天），默认 30")
    parser.add_argument(
        "--until", type=date.fromisoformat, default=None, help="窗口终点（本机日期，不含当天），默认今天 00:00"
    )
    parser.add_argument("--db", default="", help="数据库路径，默认本机 API 用的那份（只读打开）")
    parser.add_argument(
        "--cc-config-dir",
        dest="cc_config_dirs",
        action="append",
        default=None,
        help="Claude Code 配置目录，可重复；默认当前解析到的那一个",
    )
    parser.add_argument(
        "--codex-home",
        dest="codex_homes",
        action="append",
        default=None,
        help="Codex home，可重复；默认当前解析到的那一个",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 scripts/arch_baseline", description=__doc__)
    sub = parser.add_subparsers(dest="section", required=True, metavar="<节名>")
    for section in SECTIONS:
        hint = f"重：经 testlock 跑，{TESTLOCK_HINT.format(section=section.NAME)}" if section.HEAVY else "轻"
        child = sub.add_parser(
            section.NAME,
            help=f"{section.TITLE}（{hint}）",
            description=f"{section.TITLE}。{hint}。",
            epilog=section.__doc__,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        _shared(child)
        section.add_arguments(child)
    every = sub.add_parser("all", help="依次跑轻的几节：" + "、".join(s.NAME for s in LIGHT))
    _shared(every)
    for section in LIGHT:
        section.add_arguments(every)
    return parser


def run(section, args, window: Window) -> dict:
    started = time.monotonic()
    result = section.collect(args, window)
    elapsed = time.monotonic() - started
    print(f"[{section.NAME}] 耗时 {elapsed:.1f} 秒", file=sys.stderr)
    payload = {
        "section": section.NAME,
        "title": section.TITLE,
        "window": window.as_dict(),
        "elapsed_s": round(elapsed, 1),
        "result": result,
    }
    if args.out:
        write_json(Path(args.out) / f"{section.NAME}.json", payload)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=1, default=str))
    else:
        print(f"## {section.TITLE}\n\n窗口：{window.label()}\n\n{section.render(result)}\n")
    return payload


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.cc_config_dirs = args.cc_config_dirs or [str(paths.cc_config_dir())]
    args.codex_homes = args.codex_homes or [str(paths.codex_home())]
    window = Window.ending(args.until, args.days)
    chosen = LIGHT if args.section == "all" else [s for s in SECTIONS if s.NAME == args.section]
    for section in chosen:
        run(section, args, window)
    return 0


if __name__ == "__main__":
    sys.exit(main())
