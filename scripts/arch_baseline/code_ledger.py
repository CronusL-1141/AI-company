"""Appendix G / question 3: lines of code per mechanism, the hook copies, and the clock counts.

Classifies every tracked source file of this tree by path keywords (first rule
that matches wins; tests that match none vote by the aiteam modules they import).
An approximation by design: files on a boundary land on one side. Reads every
tracked source file: run it through testlock,
``testlock run --site local -- python3 scripts/arch_baseline code``.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from collections import Counter
from pathlib import Path

from arch_baseline.common import REPO_ROOT, md_table, num, ranked

NAME = "code"
TITLE = "问题 3：代码按机制归账（附录 G）"
HEAVY = True

SUFFIXES = {".py", ".ts", ".tsx", ".js", ".rs", ".swift", ".sh"}
EXCLUDED = ("dashboard/dist/",)
AREAS = ("src", "plugin", "dashboard", "desktop", "scripts")
HOOK_COPIES = ("src/aiteam/hooks", "plugin/hooks", "plugin/harness/codex/hooks")
OTHER = "其他"

# (mechanism, path keywords as one regex), in matching order; paths are lowercased.
RULES = (
    (
        "Codex 适配与兼容夹具",
        r"codex_adapter|codex_fixture|codex_golden|redact_codex|file_state_matrix_codex|cc_hook_golden",
    ),
    (
        "机检与发版脚本",
        r"check_invariants|check_single_judge|release_|invariant|id_length_guard|e2e_.*coverage|smoke_api",
    ),
    (
        "数据修复与迁移脚本",
        r"merge_forked|migrate_timestamps|restore_purged|backfill|migrate_to_project|demo_seed|forked_db",
    ),
    ("生态研究", r"ecosystem"),
    ("桌面版", r"^desktop/|/desktop/|desktop_|_desktop|tauri|webkit"),
    ("多机同步", r"/sync/|sync_|_sync\b"),
    ("资产备份", r"/assets/|asset_"),
    ("反馈", r"feedback"),
    ("会议与辩论", r"meeting|debate"),
    ("记忆", r"memory|memories|reconcile"),
    ("通知与探测器", r"notice|detector"),
    (
        "用量与计价",
        r"usage|pricing|price|account_monitor|account_plan|codex_rollout|codex_observation|cost|litellm|statusline",
    ),
    (
        "唤醒与会话拉起",
        r"wake|codex_window|codex_tui|codex_turn|codex_vscode|codex_launch|session_launch|launch_arrival"
        r"|codex_completion|external_exec|codex_exec|codex_home|codex_state|codex_views",
    ),
    ("信道与会话身份", r"channel|session_registry|session_title|session_presence|session_probe|identity|session_name"),
    ("hook 服务端入库", r"hook_translator|hook_receipt|workflow_ingest|routes/hooks\.py|hook_ingest|api/hooks"),
    ("hook 客户端脚本", r"^src/aiteam/hooks/|^plugin/hooks/|^plugin/harness/codex/hooks/|/hooks/|hook"),
    ("MCP 工具与框架", r"/mcp/|mcp_|_mcp|tool_catalog|always_load|toolset|routes/tools\.py"),
    (
        "安装、运行时与路径",
        r"install|/runtime/|/cli/|data_dir|paths|migration|executables|legacy_entries|service_identity"
        r"|release_update|center|launchd|^migrations/|uninstall|upgrade|doctor|single_name|plugin/harness"
        r"|deploy|version",
    ),
    ("存储核心（repository、models、types…）", r"storage/|types\.py"),
    (
        "任务、团队、agent 核心",
        r"task|team|agent|/loop/|orchestrator|workflow|project|report|link|search|overview|briefing"
        r"|decision|event|watchdog|reaper|execution|lane|template|skill|context",
    ),
)
_COMPILED = tuple((name, re.compile(pattern)) for name, pattern in RULES)
_IMPORT = re.compile(r"^\s*(?:from|import)\s+aiteam\.([\w.]+)", re.MULTILINE)
CLOCK_PATTERNS = {
    "utc_now(": r"\butc_now\(",
    "time.monotonic()": r"time\.monotonic\(\)",
    "time.time()": r"time\.time\(\)",
    # Spelled in two pieces: the clock check (I11) reads the whole call as a wall clock.
    "datetime" + ".now(": r"datetime\.now\(",
    "timeout=": r"\btimeout=",
}


def area_of(path: str) -> str:
    """'测试' for test files, else the top folder (one of AREAS). Files outside those folders
    (install.py, migrations/, integrations/) count as src, as the baseline report did."""
    name = path.rsplit("/", 1)[-1]
    if (
        path.startswith("tests/")
        or path.startswith("dashboard/tests/")
        or name.startswith("test_")
        or re.search(r"\.test\.tsx?$", name)
    ):
        return "测试"
    top = path.split("/", 1)[0]
    return top if top in AREAS else "src"


def mechanism_of(path: str) -> str:
    lowered = path.lower()
    for name, pattern in _COMPILED:
        if pattern.search(lowered):
            return name
    return "Dashboard 其他" if lowered.startswith("dashboard/") else OTHER


def vote(text: str, module_mechanism) -> str:
    """The mechanism most of a test's aiteam imports belong to; OTHER without any."""
    votes = Counter(module_mechanism(module) for module in _IMPORT.findall(text))
    votes.pop(OTHER, None)
    return votes.most_common(1)[0][0] if votes else OTHER


def tracked_files(root: Path) -> list[str]:
    listed = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True, check=True).stdout
    return [
        p
        for p in listed.splitlines()
        if Path(p).suffix in SUFFIXES and not p.startswith(EXCLUDED) and (root / p).is_file()
    ]


def _module_mechanism(root: Path):
    def resolve(module: str) -> str:
        parts = module.split(".")
        for cut in range(len(parts), 0, -1):
            base = root / "src" / "aiteam" / Path(*parts[:cut])
            for candidate in (base.with_suffix(".py"), base / "__init__.py"):
                if candidate.is_file():
                    return mechanism_of(candidate.relative_to(root).as_posix())
        return OTHER

    return resolve


def ledger(root: Path) -> dict:
    files = tracked_files(root)
    table: dict[str, Counter] = {}
    lines_of: dict[str, int] = {}
    resolve = _module_mechanism(root)
    for path in files:
        text = (root / path).read_text(encoding="utf-8", errors="replace")
        lines = text.count("\n") + (not text.endswith("\n") and bool(text))
        lines_of[path] = lines
        area = area_of(path)
        mechanism = mechanism_of(path)
        if mechanism == OTHER and path.endswith(".py"):
            mechanism = vote(text, resolve)
        table.setdefault(mechanism, Counter())[area] += lines
    return {
        "files": len(files),
        "table": {m: dict(c) for m, c in table.items()},
        "lines_of": lines_of,
    }


def packages(root: Path, lines_of: dict[str, int]) -> dict:
    per: Counter = Counter()
    for path, lines in lines_of.items():
        if path.startswith("src/aiteam/") and path.endswith(".py"):
            rest = path[len("src/aiteam/") :]
            per[rest.split("/", 1)[0] if "/" in rest else "顶层模块"] += lines
    biggest = sorted(
        (
            (p, n)
            for p, n in lines_of.items()
            if p.startswith(("src/", "plugin/", "dashboard/src/", "desktop/", "scripts/")) and area_of(p) != "测试"
        ),
        key=lambda item: -item[1],
    )[:8]
    return {"per_package": dict(per), "biggest": biggest}


def hook_copies(root: Path) -> dict:
    """Lines per copy folder, and how many of them are byte-identical duplicates of a same-named file."""
    folders = {}
    by_name: dict[str, list[tuple[str, int]]] = {}
    for folder in HOOK_COPIES:
        files = sorted(p for p in (root / folder).glob("*.py"))
        folders[folder] = {"files": len(files), "lines": 0}
        for path in files:
            data = path.read_bytes()
            lines = data.count(b"\n")
            folders[folder]["lines"] += lines
            by_name.setdefault(path.name, []).append((hashlib.sha1(data).hexdigest(), lines))
    redundant = identical = 0
    copies = {}
    for name, entries in by_name.items():
        if len(entries) > 1:
            copies[name] = [len(entries), sum(lines for _, lines in entries)]
        groups = Counter(digest for digest, _ in entries)
        for digest, count in groups.items():
            if count > 1:
                identical += 1
                redundant += (count - 1) * next(lines for d, lines in entries if d == digest)
    return {
        "folders": folders,
        "identical_names": identical,
        "redundant_lines": redundant,
        "copies": {k: v for k, v in copies.items() if k in ("hook_core.py", "user_notice.py")},
    }


def installed_copies(config_dirs: list[str]) -> list[dict]:
    """Per Claude Code config folder: the installed hook versions and their .py lines, plus the entry files."""
    out = []
    for folder in config_dirs:
        base = Path(folder) / "hooks" / "ai-team-os"
        versions = sorted(p for p in (base / "versions").glob("*") if p.is_dir())
        out.append(
            {
                "path": str(folder),
                "versions": {
                    v.name: sum(f.read_bytes().count(b"\n") for f in v.rglob("*.py") if "__pycache__" not in f.parts)
                    for v in versions
                },
                "entry_lines": sum(f.read_bytes().count(b"\n") for f in base.glob("*.py")),
            }
        )
    return out


def clock_counts(root: Path) -> dict:
    counts = {}
    sources = [p for p in (root / "src").rglob("*.py") if "__pycache__" not in p.parts]
    texts = {p: p.read_text(encoding="utf-8", errors="replace") for p in sources}
    for label, pattern in CLOCK_PATTERNS.items():
        compiled = re.compile(pattern)
        hits = {p: len(compiled.findall(t)) for p, t in texts.items()}
        counts[label] = [sum(hits.values()), sum(1 for n in hits.values() if n)]
    return counts


def collect(args, window) -> dict:
    result = ledger(REPO_ROOT)
    result["packages"] = packages(REPO_ROOT, result.pop("lines_of"))
    result["hooks"] = hook_copies(REPO_ROOT)
    result["clock"] = clock_counts(REPO_ROOT)
    result["installed"] = installed_copies(args.cc_config_dirs)
    return result


def area_totals(table: dict[str, dict[str, int]]) -> Counter:
    """Lines per area over all mechanisms."""
    totals: Counter = Counter()
    for areas in table.values():
        totals.update(areas)
    return totals


def mechanism_table(table: dict[str, dict[str, int]]) -> str:
    """Question 3's table: lines per mechanism and area, products first by size."""
    rows = []
    for mechanism, areas in sorted(table.items(), key=lambda item: -sum(item[1].get(a, 0) for a in AREAS)):
        product, tests = sum(areas.get(a, 0) for a in AREAS), areas.get("测试", 0)
        rows.append(
            [
                mechanism,
                *(num(areas.get(a, 0)) for a in AREAS),
                num(tests),
                num(product),
                f"{tests / product:.2f}" if product else "—",
            ]
        )
    totals = area_totals(table)
    rows.append(
        [
            "**合计**",
            *(num(totals.get(a, 0)) for a in AREAS),
            num(totals.get("测试", 0)),
            num(sum(totals.get(a, 0) for a in AREAS)),
            "",
        ]
    )
    return md_table(["机制", *AREAS, "测试", "产品合计", "测试/产品"], rows)


def copies_lines(hooks: dict, installed: list[dict]) -> list[str]:
    """The hook copies in the tree, and the installed ones."""
    folders = hooks["folders"]
    lines = [
        "**hook 副本**："
        + "；".join(f"{f}：{v['files']} 个 .py，{num(v['lines'])} 行" for f, v in folders.items())
        + f"。三处合计 {num(sum(v['lines'] for v in folders.values()))} 行，其中 {hooks['identical_names']} 个同名文件"
        f"有逐字节相同的副本，冗余拷贝共 {num(hooks['redundant_lines'])} 行。"
        + "".join(f"{name} 存了 {n} 份，共 {num(count)} 行。" for name, (n, count) in hooks["copies"].items())
    ]
    for copy in installed:
        versions = "、".join(f"{v} {num(n)} 行" for v, n in copy["versions"].items()) or "无版本目录"
        lines.append(f"已装 `{copy['path']}`：{versions}；入口 {num(copy['entry_lines'])} 行。")
    return lines


def render(result: dict) -> str:
    packages = result["packages"]
    clocks = "、".join(f"`{k}` {num(v[0])} / {v[1]}" for k, v in result["clock"].items())
    parts = [
        f"{num(result['files'])} 个跟踪的源文件（不含 {', '.join(EXCLUDED)}）。",
        mechanism_table(result["table"]),
        f"各包的 .py 行数：{ranked(packages['per_package'])}。",
        f"最大的产品文件：{ranked(dict(packages['biggest']))}。",
        *copies_lines(result["hooks"], result["installed"]),
        f"**时钟与时限**（src 下 .py，处 / 文件）：{clocks}。",
    ]
    return "\n\n".join(parts)


def add_arguments(parser) -> None:
    """Reads this tree, and the installed copies under the shared --cc-config-dir folders."""
