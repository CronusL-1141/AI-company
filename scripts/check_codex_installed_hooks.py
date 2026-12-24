#!/usr/bin/env python3
"""只读比对：Codex 侧已安装的 hook 副本 vs 仓内源码。

这些副本是手工 copy 或安装器放下的，之后再没有更新路径：仓里改了源码，装侧不会跟着动；
装侧被就地改过，仓里也看不见。漂移不会报错、不会崩，只会让 Codex 会话在一份没人记得
的旧规则下干活，事后无法分辨当时跑的是哪一版 —— 唯一的解法是先把漂移看见。

Orca 账号目录默认检查它共享的 Codex 安装源。安装面不止一个目录（`--installed` 可重复给，默认下面这两个）：
- `<codex-home>/hooks/ai-team-os/`：2026-09-25 已退役的早期手工镜像，保留扫描以发现
  它被重新装回；与源码或适配器任一逐字节相等都算同源，不表示仍应安装；
- `<codex-home>/hooks/ai-team-os-observer/`：Codex 适配器的安装位，**只认适配器当基准** ——
  碰巧等于 `src/aiteam/hooks/` 里的同名文件不能算对上了（`hook_core.py` 两处都有且内容不同，
  放宽成"任一相等"就会把真漂移洗成同源）。它是版本化布局（docs/atomic-install-design.md
  §3.2）：`versions/<版本>-<摘要>/` 放整套文件，`CURRENT` 指当前那一套，根上每个注册入口是
  同一份入口桩。所以分两块比（设计 §3.10，判据替换 S8 已上墙）：
  - Hook 链：当前版本目录对它的清单、对仓库。判定只有一处，`hook_versions.current`（哪个
    版本、目录是否与清单一致、每个入口有没有桩）；本脚本只拿它的结论跟仓库算出的版本名
    （`hook_versions.Release`，文件集与适配器 `_hook_files` 同一份，版本号取 pyproject.toml）
    比一次，输出当前版本、仓库版本、是否完整。平铺布局（从没切过版本）、名字不等、不完整
    都算不一致；仓库版本算不出也算，宁可报多。
  - 根上的文件：入口名对仓库的 `entry_stub.py`（与 E13 同一口径：回执记的与桩账本里的都是
    OS 的，在发的桩才算当前；表只有四值，旧版桩与用户改动同列漂移，由 E13 细分）；不是入口
    的文件按来路不明（仅装侧）处理，只有某个版本目录清单记着的平铺旧件例外（随那个版本
    目录清理），不进表，单列一行。

被比对的两处仓内源 + 一份清单：
- 源码：  `<repo>/src/aiteam/hooks/`
- 适配器：`<repo>/plugin/harness/codex/hooks/`（`--repo-root` 可覆盖，默认本脚本所在仓）
- 注册清单：`<codex-home>/hooks.json`，用来回答"这个副本到底有没有人在调它"。清单里的
  command 写的是绝对路径，按路径对到具体某个安装目录 —— 同名文件装在两个目录里各算各
  的注册，不会互相顶替。

状态四值：`同源`（与该目录的基准逐字节相等）/ `漂移`（基准侧有对应文件但不等）/
`仅装侧`（基准侧没有，来路不明）/ `仅源侧`（仓里有、所有安装目录都没有）。
`装了没人调` 只数**装侧存在、清单里没有调用者、且不是已登记配套模块**的行，三个限定各有
各的虚报要挡：仅源侧的行天然没有注册，算进来会把"该装没装"和"装了没人调"混成一个数；
配套模块（`hook_core.py` 这种被入口 import 的实现件）本来就不该出现在清单里，把它们算
成漏注册会让这个数常年不为零，人看两次就不看了。登记从仓里读，不在本脚本里另立一份名单：
- `plugin/harness/codex/surface.py` 的 `CODEX_SUPPORT_MODULES` —— 适配器入口的伴生模块
  （I20 与 `scripts/check_codex_isolation.py` 读的是同一份）；
- `scripts/check_codex_isolation.py` 的 `VERBATIM_COPIES` —— 两个 harness 共用核心的逐字节
  副本。`hook_core.py` 不在 surface.py 里是对的：它不是适配器私有件，是 I1 三方对钉的共用核心。
两处登记各自独立降级：读不到就当空 tuple，头部打一行说明，这一轮的计数会偏大 —— 宁可报多
也不能因为读不到登记就悄悄少报。
表里的 mtime 一律 UTC（本库只有一个时钟，I11 红线），列头已标注，别按本地墙钟读。
mtime 只是线索不是判据：git checkout / worktree 新建会把源码侧 mtime 全刷成签出时刻，
看着像"今天刚改"其实没动过 —— 判漂移只认 sha8，mtime 用来推谁比谁旧。
退出码：`漂移` 或 `仅装侧` ≥1 → 1；否则 0（`未注册` 不判红，它是待人裁决的线索）。
这个退出码是严格版：总机检 check_invariants.sh 的 I28 只把它当警告（用户 2026-10-16 裁定，
任务 00a77472：提交前工作区必然领先于安装），漂移即红的把关在 os-release 的用户生命周期
验收（安装后、打 tag 前）与 /os-doctor，两处都直接跑本脚本看退出码。
所有安装目录都不存在 → 打 [WARN] 跳过说明后退出 0（没有可比副本，不算红也不算绿）。
清单缺失或坏 JSON → 注册列全标 `清单不可读`，不中断。
`--strict` 用于安装验收，要求显式指定配置根并核实安装回执、Hook 链和预期注册。
桌面安装用回执指向的程序所选构建的分发材料对账，严格模式要求注册使用固定程序入口。

I28 是开发期库存对账：以当前仓库为基准，发现现存副本的字节差异、未知脚本，以及适配器
Hook 链是否就是仓库这一版、是否完整。E13 是运行期安装诊断：以回执里的安装仓库为基准，
区分原样旧版与用户修改（modified），并按分发名单和回执判断 missing / source_missing /
retired。I28 的漂移包含旧版和修改，仅装侧可能是退役残件或未知文件；它不推断哪个入口该
注册、该不该还在，也不替代 E13 的判断。所以“同源”只表示现存文件字节相等，不能用于清除
E13 的 missing / retired 提示。

本脚本只读，不写盘，尤其不会"顺手同步"装侧文件，三条理由：
1. 2026-09-07 裁定：OS 是观测层，不写用户 harness 自己的配置目录 —— 机检的职责是报告
   漂移，不是掩盖漂移；
2. 这批脚本是按 CC 的 payload 形状写的，在 Codex 下并未逐项验证，照搬覆盖等于把未验的
   行为静默推上生产；
3. `ai-team-os/` 这个镜像已随 `plugin/harness/codex/` 适配器接管而退役，
   给一条注定要拆的路修自动同步是负资产。

同步动作要不要做、什么时候做，由人看完这张表再定。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

# 唯一时钟（I11 红线）：mtime 一律按 UTC 呈现，绝不贴宿主本地偏移。回执能不能用只由
# codex_receipt 一处判定（设计 §10.4 B，适配器与 E13 用的同一条规则）。两个模块都只依赖标准库，
# 从 ROOT 取而不是 --repo-root，被比对的那个仓换成谁都不影响本脚本自己的时钟与回执规则。
# 只读到底：连解释器的 .pyc 副产物都不许落盘，导入完就把开关还回去，不留全局副作用。
_PRIOR_BYTECODE_FLAG = sys.dont_write_bytecode
sys.dont_write_bytecode = True
try:
    from aiteam import paths  # noqa: E402
    from aiteam.clock import from_timestamp  # noqa: E402  — 必须在 sys.path 就位之后
    from aiteam.desktop import layout  # noqa: E402
    from aiteam.hooks import hook_versions  # noqa: E402
    from aiteam.mcp import codex_hooks  # noqa: E402
    from aiteam.services import codex_orca, codex_receipt, codex_release  # noqa: E402
finally:
    sys.dont_write_bytecode = _PRIOR_BYTECODE_FLAG

# 默认扫两个安装目录。顺序即表里同名文件的呈现顺序，别随手调。
INSTALLED_RELPATHS = (
    ("hooks", "ai-team-os"),
    ("hooks", "ai-team-os-observer"),
)
MANIFEST_RELPATH = ("hooks.json",)
# Codex 角色文件（任务 0daeae48 第 4 批）：只看安装回执登记过的那几份，agents/ 里用户自己的角色不归这里管。
AGENTS_RELPATH = ("agents",)
AGENT_SOURCE_RELPATH = ("plugin", "harness", "codex", "agents")
RECEIPT_RELPATH = ("hooks", "ai-team-os-observer", ".aiteam-codex-install.json")
SOURCE_RELPATH = ("src", "aiteam", "hooks")
ADAPTER_RELPATH = ("plugin", "harness", "codex", "hooks")
STUB_RELPATH = ("src", "aiteam", "hooks", hook_versions.STUB_SOURCE)

# 配套模块登记的两处出处。写成 (相对路径, 常量名)，头部提示直接引用，人一眼知道去哪补。
SURFACE_RELPATH = ("plugin", "harness", "codex", "surface.py")
SURFACE_ATTR = "CODEX_SUPPORT_MODULES"
ISOLATION_RELPATH = ("scripts", "check_codex_isolation.py")
ISOLATION_ATTR = "VERBATIM_COPIES"

# 只有这两类后缀算可执行 hook 脚本；`.bak-*` 之类的历史残片与 __pycache__ 不入表。
SCRIPT_SUFFIXES = (".py", ".sh")

SIDE_SOURCE = "source"
SIDE_ADAPTER = "adapter"

# 哪些安装目录只认适配器当基准（按目录名认，`--installed` 给别的路径同样按名判）。
ADAPTER_ONLY_DIR_NAMES = frozenset({"ai-team-os-observer"})
DEFAULT_BASELINES = (SIDE_SOURCE, SIDE_ADAPTER)
ADAPTER_ONLY_BASELINES = (SIDE_ADAPTER,)

BASELINE_LABELS = {
    DEFAULT_BASELINES: "源码或适配器",
    ADAPTER_ONLY_BASELINES: "仅适配器：根上入口对入口桩，Hook 链对仓库版本",
}

STATUS_SAME = "同源"
STATUS_DRIFT = "漂移"
STATUS_INSTALLED_ONLY = "仅装侧"
STATUS_SOURCE_ONLY = "仅源侧"

REG_NONE = "未注册"
REG_UNREADABLE = "清单不可读"
REG_COMPANION = "配套模块"
REG_REPLACED = "已由 Codex 直接调用服务代替"  # 入口文件留着，升级前就开着的会话还要用
REG_PREFIX = "已注册: "

MISSING = "-"


@dataclass(frozen=True)
class Companions:
    """从仓里读回来的配套模块登记，外加读的过程中出了什么问题。"""

    names: frozenset[str]
    sources: tuple[str, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class Row:
    """表里的一行 —— 一个文件名在某个安装目录与两处仓内源的状态。

    `install_label` 为 MISSING 表示这是仅源侧的行，没有落在任何安装目录里。
    """

    name: str
    install_label: str
    installed_sha: str
    source_sha: str
    adapter_sha: str
    installed_mtime: str
    source_mtime: str
    status: str
    registration: str

    @property
    def is_installed(self) -> bool:
        return self.install_label != MISSING


def baselines_for(directory: Path) -> tuple[str, ...]:
    """这个安装目录该拿哪一侧当基准。"""
    if directory.name in ADAPTER_ONLY_DIR_NAMES:
        return ADAPTER_ONLY_BASELINES
    return DEFAULT_BASELINES


def _import_module(path: Path, alias: str) -> ModuleType | None:
    """把仓里的一个 .py 当模块加载，只为读它的常量。读不动一律返回 None 让调用方降级。

    `dont_write_bytecode` 必须关掉再开回来：本脚本对外承诺只读，往被比对的仓里落一个
    `__pycache__` 也是写盘，单测的"跑完文件集合一个没变"会当场抓住。
    """
    if not path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location(alias, path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
    except (OSError, ValueError, ImportError):
        return None
    prior = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001 — 别人的脚本怎么炸都不该带塌一个只读报告
        return None
    finally:
        sys.dont_write_bytecode = prior
    return module


def _valid_companion_names(raw: list[str]) -> list[str]:
    """只收同目录下的裸脚本名 —— 带路径或别的后缀说明登记写法变了，宁可不收也不瞎猜。"""
    return [
        name
        for name in raw
        if isinstance(name, str) and Path(name).name == name and Path(name).suffix in SCRIPT_SUFFIXES
    ]


def _names_from_surface(module: ModuleType) -> list[str]:
    raw = getattr(module, SURFACE_ATTR, ())
    if not isinstance(raw, tuple):
        return []
    return _valid_companion_names(list(raw))


def _names_from_isolation(module: ModuleType) -> list[str]:
    """VERBATIM_COPIES 的键是相对适配器目录的路径，只取落在 hooks/ 下的那些。"""
    raw = getattr(module, ISOLATION_ATTR, {})
    if not isinstance(raw, dict):
        return []
    hooks_dirname = ADAPTER_RELPATH[-1]
    candidates = [
        Path(key).name
        for key in raw
        if isinstance(key, (str, Path)) and Path(key).parent == Path(hooks_dirname)
    ]
    return _valid_companion_names(candidates)


def load_companions(repo_root: Path) -> Companions:
    """读两处配套模块登记。任一读不到就当空，并留一条告警说明这轮的计数会偏大。"""
    names: set[str] = set()
    sources: list[str] = []
    warnings: list[str] = []
    plan = (
        (SURFACE_RELPATH, SURFACE_ATTR, "surface", _names_from_surface),
        (ISOLATION_RELPATH, ISOLATION_ATTR, "isolation", _names_from_isolation),
    )
    for relpath, attr, alias, extract in plan:
        path = repo_root.joinpath(*relpath)
        module = _import_module(path, f"_codex_registry_{alias}")
        if module is None:
            warnings.append(f"读不到 {path} 的 {attr}，其登记的配套模块这轮会被当成未注册")
            continue
        found = extract(module)
        names.update(found)
        sources.append(f"{Path(*relpath).as_posix()}:{attr} {len(found)}")
    return Companions(frozenset(names), tuple(sources), tuple(warnings))


@dataclass(frozen=True)
class RepoRelease:
    """仓库里适配器这一版：入口名、一个版本目录的文件集、版本目录名、入口桩字节；算不出时写明原因。"""

    entries: frozenset[str]
    files: frozenset[str]
    name: str
    stub: bytes | None
    problem: str


def _project_version(repo_root: Path) -> str:
    """适配器给版本目录起名用的版本号（codex_release.project_version）；读不出或没有就是 ""。"""
    try:
        return codex_release.project_version((repo_root / codex_release.PROJECT).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return ""


def load_release(repo_root: Path) -> RepoRelease:
    """与适配器 `_release` 同一份文件集与命名（hook_versions.Release）；只读，surface 照常按模块加载。"""
    surface = _import_module(repo_root.joinpath(*SURFACE_RELPATH), "_codex_release_surface")
    entries, companions = getattr(surface, "CODEX_HOOK_SCRIPTS", None), getattr(surface, SURFACE_ATTR, None)
    stub = read_bytes(repo_root.joinpath(*STUB_RELPATH))
    if not (isinstance(entries, tuple) and isinstance(companions, tuple)):
        return RepoRelease(frozenset(), frozenset(), "", stub,
                           f"读不到 {Path(*SURFACE_RELPATH).as_posix()} 的 CODEX_HOOK_SCRIPTS 与 {SURFACE_ATTR}")
    files = codex_release.hook_files(entries, companions)
    try:
        release = hook_versions.Release.from_folder(repo_root.joinpath(*ADAPTER_RELPATH), files, entries,
                                                    _project_version(repo_root) or "unknown")
    except OSError as exc:
        return RepoRelease(frozenset(entries), frozenset(files), "", stub, f"仓库缺适配器文件 {exc.filename}")
    problem = "" if stub is not None else f"仓库缺入口桩 {Path(*STUB_RELPATH).as_posix()}"
    return RepoRelease(frozenset(entries), frozenset(files), release.name, stub, problem)


_LAYOUT_TEXT = {"flat": "平铺（从没切到版本目录，update 会迁移）", "absent": "未安装（目录里没有 Hook 链）"}


@dataclass(frozen=True)
class Chain:
    """一个适配器安装目录的 Hook 链：hook_versions.current 的结论，与仓库版本名比一次。"""

    directory: Path
    status: hook_versions.Status
    release: RepoRelease
    leftovers: frozenset[str]  # 根上某个版本目录清单记着的平铺旧件：随那个版本目录清理，不进表

    @property
    def judged(self) -> bool:
        """没装（目录里什么都没有）或在用户自己的链接处，就不比，照实印出来。"""
        return self.status.layout not in ("absent", "linked")

    @property
    def consistent(self) -> bool:
        if not self.judged:
            return True
        return bool(self.release.name) and not self.release.problem and self.status.whole \
            and self.status.name == self.release.name

    def describe(self) -> str:
        if self.status.layout == "linked":
            current = f"在你的链接处（{hook_versions.managed_paths.describe_link(self.status.link)}），不比对"
        else:
            current = self.status.name or _LAYOUT_TEXT.get(self.status.layout, "CURRENT 读不出")
        expected = self.release.name or "算不出"
        line = f"Hook 链: {self.directory}  当前版本 {current}；仓库版本 {expected}"
        if self.release.problem:
            line += f"（{self.release.problem}）"
        if self.status.layout == "versioned":
            line += "；完整" if self.status.whole else "；不完整：" + "；".join(map(str, self.status.problems))
        if self.leftovers:
            line += f"\n  平铺旧件（版本目录清单记着，随它清理，不进表）: {', '.join(sorted(self.leftovers))}"
        return line


def judge_chain(directory: Path, codex_home: Path, release: RepoRelease) -> Chain:
    """`hook_versions.current` 判这个目录的 Hook 链；根上的平铺旧件按各版本目录清单认出来。"""
    root = codex_home if codex_home in directory.parents else directory.parent
    scripts = collect_scripts(directory)
    status = hook_versions.current(root, directory, known=release.files | set(scripts))
    recorded = set()
    if status.layout == "versioned":
        for name in hook_versions.version_names(root, directory):
            manifest = hook_versions.read_manifest(root, directory, name)
            recorded |= set(manifest.files.items()) if manifest else set()
    leftovers = {name for name, path in scripts.items() if name not in release.entries
                 and (data := read_bytes(path)) is not None and (name, hashlib.sha256(data).hexdigest()) in recorded}
    return Chain(directory, status, release, frozenset(leftovers))


def read_bytes(path: Path | None) -> bytes | None:
    """读整个文件；不存在或读不动都返回 None（读不动等同于没有，报告里照样看得出来）。"""
    if path is None:
        return None
    try:
        return path.read_bytes()
    except OSError:
        return None


def sha8(data: bytes | None) -> str:
    return MISSING if data is None else hashlib.sha256(data).hexdigest()[:8]


def mtime_text(path: Path | None) -> str:
    """文件 mtime，按 UTC 呈现（表头已标注）—— 本库只有一个时钟。"""
    if path is None:
        return MISSING
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return MISSING
    return from_timestamp(stamp).strftime("%Y-%m-%d %H:%M")


def collect_scripts(directory: Path) -> dict[str, Path]:
    """目录下的一层 hook 脚本，按文件名索引。子目录（含 __pycache__）一律不进。"""
    found: dict[str, Path] = {}
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return found
    for entry in entries:
        if entry.is_file() and entry.suffix in SCRIPT_SUFFIXES:
            found[entry.name] = entry
    return found


def dedupe_dirs(directories: list[Path]) -> list[Path]:
    """按解析后的真实路径去重，保留首次出现的写法与顺序。"""
    seen: set[Path] = set()
    kept: list[Path] = []
    for directory in directories:
        key = directory.resolve()
        if key in seen:
            continue
        seen.add(key)
        kept.append(directory)
    return kept


def label_dirs(directories: list[Path]) -> dict[Path, str]:
    """给每个安装目录取表里用的短名。basename 撞名时全体退回完整路径，不然两行长得一样。"""
    names = [d.name for d in directories]
    unique = len(set(names)) == len(names)
    return {d: (d.name if unique else str(d)) for d in directories}


def parse_manifest(
    manifest: Path, installed_dirs: list[Path]
) -> tuple[dict[tuple[Path, str], list[str]], bool, list[str]]:
    """从 hooks.json 里刨出"哪个已安装脚本被哪些事件调用"。

    清单结构：``{"hooks": {"<事件名>": [{"hooks": [{"command": "<shell 串>"}]}]}}``。
    解释器可由用户自选，按命令中出现的安装路径归属。同名文件装在两个目录里各记各的
    注册。一个脚本注册多个事件时全部收集，按清单顺序去重。由 Codex 直接调用服务的条目没有脚本，
    以工具名记在适配器的安装目录下。严格模式另核实桌面固定入口。

    返回 ((安装目录解析路径, 文件名) -> 事件名列表, 清单是否可读, 解析告警)。
    """
    registry: dict[tuple[Path, str], list[str]] = {}
    notes: list[str] = []
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, False, notes

    hooks = raw.get("hooks") if isinstance(raw, dict) else None
    if not isinstance(hooks, dict):
        return {}, False, notes

    target_dirs = {d.resolve() for d in installed_dirs}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            notes.append(f"事件 {event} 的取值不是数组，已跳过")
            continue
        for group in groups:
            entries = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if codex_hooks.owns(entry):
                    for directory in target_dirs:
                        if directory.name in ADAPTER_ONLY_DIR_NAMES:
                            registry.setdefault((directory, codex_hooks.TOOL), []).append(str(event))
                    continue
                command = codex_release.handler_command(entry) if isinstance(entry, dict) else None
                if not isinstance(command, str):
                    continue
                try:
                    tokens = hook_versions.command_args(command)
                except ValueError:
                    notes.append(f"事件 {event} 有一条命令引号不配对或无法拆解，已跳过")
                    continue
                for token in tokens:
                    candidate = Path(token)
                    if candidate.suffix not in SCRIPT_SUFFIXES:
                        continue
                    parent = candidate.resolve().parent
                    if parent not in target_dirs:
                        continue
                    events = registry.setdefault((parent, candidate.name), [])
                    if str(event) not in events:
                        events.append(str(event))
    return registry, True, notes


def classify(
    installed: bytes | None,
    source: bytes | None,
    adapter: bytes | None,
    baselines: tuple[str, ...] = DEFAULT_BASELINES,
) -> str:
    """定状态。`baselines` 决定哪几侧算权威副本 —— 只跟这几侧比，别的相等不算数。"""
    if installed is None:
        return STATUS_SOURCE_ONLY
    candidates = [
        data
        for side, data in ((SIDE_SOURCE, source), (SIDE_ADAPTER, adapter))
        if side in baselines and data is not None
    ]
    if not candidates:
        return STATUS_INSTALLED_ONLY
    if any(installed == candidate for candidate in candidates):
        return STATUS_SAME
    return STATUS_DRIFT


def build_rows(
    installed_dirs: list[Path],
    source_dir: Path,
    adapter_dir: Path,
    registry: dict[tuple[Path, str], list[str]],
    manifest_ok: bool,
    labels: dict[Path, str],
    companions: frozenset[str] = frozenset(),
    chains: dict[Path, Chain] | None = None,
) -> list[Row]:
    """表里每一行。适配器安装目录只列根上的文件：切到版本目录后，入口名的基准是入口桩（适配列印桩的
    sha8），不是入口的文件没有基准（仅装侧），版本目录清单记着的平铺旧件不进表，版本目录本身由
    Hook 链那一行说；还没切过的平铺目录照旧逐个对适配器文件。"""
    chains = chains or {}
    source = collect_scripts(source_dir)
    adapter = collect_scripts(adapter_dir)
    per_dir = [(directory, collect_scripts(directory)) for directory in installed_dirs]
    installed_names = {name for _, files in per_dir for name in files}
    for chain in chains.values():  # what the version folders hold is installed, not source-only
        installed_names |= set(chain.status.manifest.files) if chain.status.manifest else set()

    def registration_for(directory: Path | None, name: str) -> str:
        if directory is None:
            # 仅源侧的行没有装侧文件可谈注册，标 N/A 而不是"未注册"，免得虚报。
            return MISSING
        if not manifest_ok:
            return REG_UNREADABLE
        events = registry.get((directory.resolve(), name))
        if events:
            # 清单里真有人调它，就照实印 —— 实际调用面永远盖过按名分类的推断。
            return REG_PREFIX + ",".join(events)
        if name in companions:
            return REG_COMPANION
        if directory in chains and name in chains[directory].release.entries \
                and registry.get((directory.resolve(), codex_hooks.TOOL)):
            return REG_REPLACED
        return REG_NONE

    def make_row(
        name: str,
        directory: Path | None,
        installed_path: Path | None,
        baselines: tuple[str, ...],
        adapter_data: bytes | None,
    ) -> Row:
        source_path = source.get(name)
        installed_data = read_bytes(installed_path)
        source_data = read_bytes(source_path)
        return Row(
            name=name,
            install_label=MISSING if directory is None else labels[directory],
            installed_sha=sha8(installed_data),
            source_sha=sha8(source_data),
            adapter_sha=sha8(adapter_data),
            installed_mtime=mtime_text(installed_path),
            source_mtime=mtime_text(source_path),
            status=classify(installed_data, source_data, adapter_data, baselines),
            registration=registration_for(directory, name),
        )

    rows: list[Row] = []
    for directory, files in per_dir:
        baselines = baselines_for(directory)
        chain = chains.get(directory)
        for name in sorted(files):
            if chain is None or chain.status.layout == "flat":  # copies of the adapter's files, as installed before
                rows.append(make_row(name, directory, files[name], baselines, read_bytes(adapter.get(name))))
            elif name not in chain.leftovers:
                stub = chain.release.stub if name in chain.release.entries else None
                rows.append(make_row(name, directory, files[name], baselines, stub))
    # 仅源侧只对"所有安装目录都没有"的文件名成立，否则每多一个安装目录就多一行假的仅源侧。
    for name in sorted((set(source) | set(adapter)) - installed_names):
        rows.append(make_row(name, None, None, DEFAULT_BASELINES, read_bytes(adapter.get(name))))

    rows.sort(key=lambda r: (r.name, r.install_label))
    return rows


def display_width(text: str) -> int:
    """中文按两格宽算，否则表格会错位到没法读。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def render(rows: list[Row]) -> list[str]:
    header = (
        "文件",
        "安装位",
        "装 sha8",
        "源 sha8",
        "适配 sha8",
        "装 mtime(UTC)",
        "源 mtime(UTC)",
        "状态",
        "注册",
    )
    cells = [header] + [
        (
            r.name,
            r.install_label,
            r.installed_sha,
            r.source_sha,
            r.adapter_sha,
            r.installed_mtime,
            r.source_mtime,
            r.status,
            r.registration,
        )
        for r in rows
    ]
    widths = [max(display_width(row[i]) for row in cells) for i in range(len(header))]

    lines = [
        "  ".join(pad(cell, widths[i]) for i, cell in enumerate(header)).rstrip(),
        "  ".join("-" * widths[i] for i in range(len(header))),
    ]
    for row in cells[1:]:
        lines.append("  ".join(pad(cell, widths[i]) for i, cell in enumerate(row)).rstrip())
    return lines


def count_unregistered(rows: list[Row]) -> int:
    """只数装侧存在、清单无调用者、且不是已登记配套模块的行。

    仅源侧的行天然无注册，配套模块本来就不进清单 —— 两类都不算"装了没人调"。
    """
    return sum(1 for r in rows if r.is_installed and r.registration == REG_NONE)


def summarize(rows: list[Row]) -> str:
    def count(status: str) -> int:
        return sum(1 for r in rows if r.status == status)

    return (
        f"汇总: {len(rows)} 行 / 同源 {count(STATUS_SAME)} / 漂移 {count(STATUS_DRIFT)}"
        f" / 仅装侧 {count(STATUS_INSTALLED_ONLY)} / 仅源侧 {count(STATUS_SOURCE_ONLY)}"
        f" / 装了没人调 {count_unregistered(rows)}"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="只读比对 Codex 侧已安装 hook 副本与仓内源码的漂移（不修改任何文件）",
    )
    parser.add_argument(
        "--codex-home",
        type=Path,
        default=paths.codex_home(),
        help="Codex 配置根目录，默认 CODEX_HOME，未设置时用 ~/.codex",
    )
    parser.add_argument(
        "--installed",
        type=Path,
        action="append",
        default=None,
        metavar="DIR",
        help=(
            "已安装 hook 目录，可重复给。默认 <codex-home>/hooks/ai-team-os 与 "
            "<codex-home>/hooks/ai-team-os-observer"
        ),
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=ROOT,
        help="仓库根目录，默认本脚本所在仓",
    )
    parser.add_argument(
        "--strict", action="store_true",
        help="安装验收：要求显式配置根、完整的 observer Hook 链及所有注册，缺失视为失败",
    )
    return parser


def _receipt(receipt: Path) -> tuple[dict, str]:
    """读同一份已验证的 Codex 回执，供来源和角色对账使用。"""
    try:
        with receipt.open("rb") as handle:
            raw = handle.read(codex_receipt.MAX_BYTES + 1)
    except FileNotFoundError:
        return {}, ""
    except OSError as exc:
        return {}, f"读不出（{exc}）"
    return codex_receipt.parse(raw)


def agent_rows(recorded: dict[str, str], codex_home: Path, repo_root: Path) -> list[tuple[str, str]]:
    """(文件名, 状态)：回执登记过的角色文件对仓内生成物；仓里有、回执没登记的记为仅源侧。"""
    source_dir, installed_dir = repo_root.joinpath(*AGENT_SOURCE_RELPATH), codex_home.joinpath(*AGENTS_RELPATH)
    rows = []
    for source in sorted(source_dir.glob("*.toml")) if source_dir.is_dir() else []:
        installed = installed_dir / source.name
        if source.name not in recorded:
            rows.append((source.name, STATUS_SOURCE_ONLY))
        elif not installed.is_file():
            rows.append((source.name, MISSING))
        else:
            same = read_bytes(installed) == read_bytes(source)
            rows.append((source.name, STATUS_SAME if same else STATUS_DRIFT))
    return rows


def _whole_call(event: str, handler: dict) -> bool:
    """由 Codex 直接调用服务的条目，该事件要带的字段是否一个不少（用户另加的字段不管）。"""
    given = handler.get("input")
    return (event in codex_hooks.EVENTS and isinstance(given, dict)
            and {**given, **codex_hooks.handler(event)["input"]} == given)


def _registered(manifest: Path, observer: Path, launcher: Path | None) -> list[tuple]:
    """清单里每条 OS 的注册：命令是 (事件, 脚本, 参数…)，由 Codex 直接调用服务的是 (事件, 工具名)。"""
    found: list[tuple] = []
    for event, groups in json.loads(manifest.read_text(encoding="utf-8"))["hooks"].items():
        for group in groups if isinstance(groups, list) else []:
            for handler in group.get("hooks", []) if isinstance(group, dict) else []:
                if codex_hooks.owns(handler):
                    found.append((event, codex_hooks.TOOL) if _whole_call(event, handler)
                                 else (event, codex_hooks.TOOL, "字段不全"))
                    continue
                command = codex_release.handler_command(handler) if isinstance(handler, dict) else None
                try:
                    args = hook_versions.command_args(command) if isinstance(command, str) else []
                except ValueError:
                    continue
                if launcher is not None and args[1:3] == ["hook", "codex"] and Path(args[0]) == launcher:
                    args = [args[0], *args[3:]]
                elif launcher is not None:
                    continue
                for index, token in enumerate(args):
                    path = Path(token)
                    if path.suffix in SCRIPT_SUFFIXES and path.is_absolute() and path.parent.resolve() == observer:
                        found.append((event, path.name, *args[index + 1:]))
                        break
    return found


def _strict_problems(manifest: Path, observers: list[Path], chains: dict[Path, Chain],
                     manifest_ok: bool, launcher: Path | None, repo_root: Path) -> list[str]:
    """每个事件的 OS 注册必须齐全：命令形态的那几条，或由 Codex 直接调用服务的那一条。

    换不换新写法由安装器按本机情况决定，所以两种都算对；桌面固定入口的参数与条数要恰好相符。
    """
    if not manifest_ok or len(observers) != 1 or not chains[observers[0]].judged:
        return ["缺少可验证的 Codex observer Hook 链或注册文件"]
    surface = _import_module(repo_root.joinpath(*SURFACE_RELPATH), "_codex_strict_surface")
    if surface is None or not hasattr(surface, "CODEX_HOOK_SURFACE"):
        return ["无法读取应安装的 Codex Hook 注册"]
    try:
        registered = _registered(manifest, observers[0].resolve(), launcher)
    except (OSError, ValueError):
        return ["验收期间 Codex 注册文件已变化，请重新检查"]
    for event, _matcher, _kind, entries in surface.CODEX_HOOK_SURFACE:
        commands = [(event, script, argument) if argument else (event, script)
                    for script, argument, _timeout, _limit in entries]
        called = [(event, codex_hooks.TOOL)] if event in codex_hooks.EVENTS else [
            row for row in commands if row[1] == getattr(surface, "CODEX_PROCESS_SCRIPT", row[1])]
        here = [row for row in registered if row[0] == event]
        if launcher is not None:
            if sorted(here) not in (sorted(commands), sorted(called)):
                return ["缺少预期的 Codex 桌面固定入口注册，或注册重复"]
        elif not (set(called) <= set(here) or {row[:2] for row in commands} <= {row[:2] for row in here}):
            return ["缺少预期的 Codex observer Hook 注册"]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    command = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(command)
    if args.strict and not any(arg == "--codex-home" or arg.startswith("--codex-home=") for arg in command):
        parser.error("--strict 需要显式 --codex-home")
    codex_home = args.codex_home.expanduser().absolute()
    if not args.installed:
        mirrors = codex_orca.Mirrors(hook_versions.managed_paths)
        codex_home = mirrors.source_home(codex_home, Path(paths.CODEX_DEFAULT_HOME).expanduser().absolute())
    repo_root: Path = args.repo_root
    receipt_path = codex_home.joinpath(*RECEIPT_RELPATH)
    package_problem = ""
    receipt, receipt_problem = _receipt(receipt_path)
    package_launcher = None
    if receipt.get("provider") == "package":
        program = Path(receipt["program_root"])
        package_launcher = layout.executable(program, "aiteam-host")
        try:
            version = layout.selected_version(program)
            build = layout.read_object(version / "build.json")
            package_repo = version / "materials"
            if args.strict and (repo_root != ROOT and repo_root.resolve() != package_repo.resolve()
                                or not package_launcher.is_file()
                                or build.get("hook_releases", {}).get("codex") != receipt.get("hook_version")):
                raise layout.PackageError("codex_build", "桌面启动器、选中构建的 Hook 或验收材料与回执不符")
            repo_root = package_repo
        except (layout.PackageError, AttributeError) as exc:
            package_problem = f"无法核实 Codex 桌面构建：{exc}"
    if args.installed:
        configured = list(args.installed)
    else:
        configured = [codex_home.joinpath(*rel) for rel in INSTALLED_RELPATHS]
    configured = dedupe_dirs(configured)

    manifest = codex_home.joinpath(*MANIFEST_RELPATH)
    source_dir = repo_root.joinpath(*SOURCE_RELPATH)
    adapter_dir = repo_root.joinpath(*ADAPTER_RELPATH)

    installed_dirs = [d for d in configured if d.is_dir()]
    if not installed_dirs:
        print("[WARN] 本机没有 Codex 侧已安装副本，跳过字节对账（未验证安装完整性）")
        for directory in configured:
            print(f"ℹ️  {directory} 不存在")
        if args.strict:
            print(summarize([]))
            return 1
        return 0

    labels = label_dirs(installed_dirs)
    companions = load_companions(repo_root)
    observers = [d for d in installed_dirs if d.name in ADAPTER_ONLY_DIR_NAMES]
    release = load_release(repo_root) if observers else None
    chains = {d: judge_chain(d, codex_home, release) for d in observers}
    registry, manifest_ok, notes = parse_manifest(manifest, installed_dirs)
    rows = build_rows(
        installed_dirs, source_dir, adapter_dir, registry, manifest_ok, labels, companions.names, chains
    )

    for directory in configured:
        if directory in installed_dirs:
            baseline = BASELINE_LABELS[baselines_for(directory)]
            print(f"已安装: {directory}  (基准: {baseline})")
        else:
            print(f"已安装: {directory}  ⚠️ 不存在，已跳过")
    print(f"源码:   {source_dir}")
    print(f"适配器: {adapter_dir}")
    print(f"清单:   {manifest}" + ("" if manifest_ok else "  ⚠️ 缺失或无法解析，注册列不可判"))
    detail = "、".join(companions.sources) if companions.sources else "无"
    print(f"配套登记: {len(companions.names)} 项（{detail}）")
    for warning in companions.warnings:
        print(f"⚠️  配套登记: {warning}")
    for chain in chains.values():
        print(("" if chain.consistent else "⚠️  ") + chain.describe())
    print()

    if rows:
        for line in render(rows):
            print(line)
    else:
        print("（装侧与仓内都没有 .py/.sh 脚本）")
    print()

    for note in notes:
        print(f"⚠️  清单解析: {note}")

    if receipt_problem:
        print(f"⚠️  安装回执{receipt_problem}；按没有回执处理（角色文件都不算适配器的）: {receipt_path}")
    roles = agent_rows(receipt.get("agents", {}), codex_home, repo_root)
    if roles:
        print("角色文件（回执登记的 <codex-home>/agents/*.toml 对仓内生成物）: "
              + "，".join(f"{name} {status}" for name, status in roles))
    print(summarize(rows))

    bad = sum(1 for r in rows if r.status in (STATUS_DRIFT, STATUS_INSTALLED_ONLY))
    bad += sum(1 for _name, status in roles if status == STATUS_DRIFT)
    stale_chains = sum(1 for chain in chains.values() if not chain.consistent)
    if bad:
        print(f"❌ {bad} 个已安装副本与仓内基准不一致（漂移或来路不明）—— 先看清楚再决定怎么同步，本脚本不代劳")
    if stale_chains:
        print(f"❌ {stale_chains} 条 Hook 链不是仓库这一版或不完整 —— 看上面的 Hook 链一行，"
              "用 python3 scripts/codex_adapter.py update 更新，本脚本不代劳")
    if package_problem:
        print(f"❌ {package_problem}")
    strict_problems = (_strict_problems(manifest, observers, chains, manifest_ok, package_launcher, repo_root)
                       if args.strict else [])
    if args.strict and not receipt:
        strict_problems.append("缺少可验证的 Codex 安装回执")
    for problem in strict_problems:
        print(f"❌ {problem}")
    if bad or stale_chains or package_problem or strict_problems:
        return 1
    if any(chain.judged for chain in chains.values()):
        print("✅ 现存副本与仓内基准字节一致，Hook 链是仓库这一版且完整（入口注册、missing / retired 由 E13 判断）")
    else:
        print("✅ 现存副本与仓内基准字节一致（安装完整性、missing / retired 由 E13 判断）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
