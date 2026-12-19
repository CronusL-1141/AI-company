#!/usr/bin/env python3
"""从 CHANGELOG.md 准备 GitHub Release 条目的正文与标题 —— 只准备，不发布。

事故背景：v1.10.3 / v1.11.0 / v1.11.1 三个 tag 早已推到公开仓，Release 条目却一直
没建，访客主页侧边栏两周显示 "Latest v1.10.2"（2026-07-30 手工补齐）。上一轮完全
同型：v1.10.0/1/2 的 tag 是 07-14 打的，条目 07-21 才批量补。病因不是疏忽——凡是
进了 scripts/check_invariants.sh 的红线都没烂，没进机检的全烂，而"发版那天还要建
Release 条目"只存在于人的记忆里。本脚本把其中**可以离线确定性完成**的那部分（正文
从哪来、版本对不对、命令怎么写）固化成一条命令。2026-12 起建条目这一步也不再靠人
记：公开仓收到 v* tag 后，.github/workflows/release.yml 用本脚本的 --workflow-output
模式校验、落正文、查线上条目，再由 workflow 自己执行 ``gh release create``；发版清单
里人要做的只剩事后 --check 核对。

三个刻意选择：

1. **正文是 CHANGELOG 段落的原样切片，不做任何 strip。** 切片范围 = 版本标题行之后
   到下一个 ``## [`` 之前；标题行本身不含在内，因为 Release 页面已经显示 tag 与日期。
   不 strip 是实测结论：线上 v1.11.1 的 body 就是这样一段原样切片（含前导换行与尾部
   空行，15597 字符），去掉空白就再也对不上——而"新生成的正文与线上现有条目逐字节
   可比"是这个脚本唯一的验收指标，可比性一破，--check 就沦为摆设。workflow 模式与
   人用模式走同一个切片、同一个写文件函数，两边落出的正文逐字节相同。
2. **脚本不发布；发布由人推 tag 触发，在 workflow 里执行。** 本仓库纪律：发布流水线
   必须可中断，commit / push / publish 的按钮都在人手里。推 tag 就是那个按钮：不推
   tag，workflow 不会跑，条目就不会建；workflow 也只在公开仓（不含 fork）跑，私有仓
   从来没有 Release 条目。脚本自己从不调用 ``gh release create``：人用模式打印可直接
   粘贴的 create 与 edit 两条命令（离线判断不了条目在不在），--workflow-output 模式把
   action/title/notes_file 交给 workflow 的下一步去建。
   --check 拿不到网络时警告而非失败，因为它的职责是报告，不是把关；--workflow-output
   相反，查不到线上状态就失败——它的结论直接决定建不建，分不清"没建"与"查不到"，
   猜错就是漏建或撞上已有条目。
3. **校验只做离线能做的那些。** 段落存在、版本与 I2 锁步的五处一致、正文非空——都不
   需要联网，所以无条件跑。查条目在不在、正文对不对必须联网，所以只放进 --check 与
   --workflow-output。这也正是"给 Release 条目加一条机检"目前做不到的地方：
   check_invariants.sh 必须离线确定性可跑。

标题：人用模式默认 "v<版本>"，用 --title 显式给；--title-from-tag 与 workflow 同源，
取 annotated tag 说明的第一行，须形如 "v1.18.0 - <英文副标>"。不是 annotated tag、
说明为空、说明里有 em dash、第一行不以 tag 名开头，都直接失败，不拿默认标题凑合。
公开仓的 v* tag 推上去就不许删改，所以发版清单「打 tag」之后、「推送」之前，先在本机跑
一次 --title-from-tag，等于预演 workflow 会用的标题。

workflow 跑失败时的兜底：在本机冻结的发版提交上执行本脚本（--title-from-tag，tag 说明
不合格就改用 --title），由人执行它打印的 create 或 edit，再用 --check 核对。各种情形与
谁执行什么只在发版清单（os-release）「Release 条目」定义一次；runner 上的两步（--workflow-output
与带 --in-workflow 的 --check）失败时只报差异并指向那一步，不打印引用 runner 文件的命令。
workflow 第一次真正端到端运行要等 v1.18.0 的 tag 推上去，届时用 --check 1.18.0 核对。

用法::

    python3 scripts/release_notes.py 1.11.1                    # 抽段 → 落文件 → 打印 gh 命令
    python3 scripts/release_notes.py 1.13.0 --title "v1.13.0 - Leaner Instructions, Honest Registration"
    python3 scripts/release_notes.py 1.18.0 --title-from-tag   # 标题取 tag 说明第一行（推 tag 前预演）
    python3 scripts/release_notes.py --check 1.11.1             # 与线上 Release 正文逐字节比对
    python3 scripts/release_notes.py 1.10.3 --backfill          # 为历史 tag 补条目
    python3 scripts/release_notes.py v1.18.0 --repo owner/name --workflow-output "$GITHUB_OUTPUT"  # 仅供 workflow
    python3 scripts/release_notes.py --check v1.18.0 --repo owner/name --in-workflow          # 仅供 workflow 末尾核对

退出码：0=通过（--check 含联网失败降级跳过），1=离线校验失败 / tag 说明不合格 / 线上缺条目
/ 正文不一致 / workflow 模式查不到线上状态，2=参数错误。
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHANGELOG = ROOT / "CHANGELOG.md"
# build/ 已在 .gitignore 内，落在这里不污染工作树，同时路径稳定到可以直接复制进命令。
DEFAULT_OUT_DIR = ROOT / "build" / "release-notes"
VSIX_BUILDER = ROOT / "integrations" / "vscode-codex-windows" / "build_vsix.py"
# 公开仓的 remote 名。origin 是私有仓，Release 条目只建在公开仓。
PUBLIC_REMOTE = "public"

# 版本标题行的破折号有两种写法（1.10.0 及以后 ASCII "-"，1.9.0 及以前中文 "—"），
# 所以标题行尾部一律用 [^\n]* 吞掉，不去匹配日期分隔符本身。
_HEADING_TMPL = r"^## \[{ver}\][^\n]*\n"
_NEXT_HEADING = re.compile(r"^## \[", re.M)
_ANY_HEADING = re.compile(r"^## \[([^\]]+)\]", re.M)
_SEMVER = re.compile(r"\d+\.\d+\.\d+")
# 对外英文禁用 em dash；tag 说明的第一行会成为公开仓的 Release 标题。
_EM_DASH = "\u2014"

# gh 失败分两类。**认不出来的一律按降级处理**：一个只负责报告的脚本不该为未知错误崩，
# 更不该把"我没查到"渲染成"线上有问题"。
_DEGRADE = re.compile(
    r"dial tcp|no such host|timed? ?out|connection refused|network is unreachable"
    r"|could not resolve|certificate|tls|proxy|unexpected eof|未安装"
    r"|not logged in|authentication|bad credentials|gh auth",
    re.I,
)
_MISSING = re.compile(r"release not found|not found|404", re.I)


class OnlineUnavailableError(Exception):
    """联网/鉴权/工具缺失导致查不到线上状态——查不到不等于有问题，降级跳过。"""


# 三个等级全部走 stdout，与 scripts/ 下其余检查脚本一致。分流到 stderr 会在管道里
# 与 stdout 交错错序——而这些输出的第一读者是会话里捕获输出的 Leader，顺序即因果。
def ok(msg: str) -> None:
    print(f"✅ {msg}")


def warn(msg: str) -> None:
    print(f"⚠️  {msg}")


def fail(msg: str) -> None:
    print(f"❌ {msg}")


# ── CHANGELOG 抽段 ────────────────────────────────────────────────


def extract_section(text: str, version: str) -> str | None:
    """取版本段落原样切片；找不到该版本返回 None。"""
    head = re.search(_HEADING_TMPL.format(ver=re.escape(version)), text, re.M)
    if head is None:
        return None
    rest = text[head.end() :]
    nxt = _NEXT_HEADING.search(rest)
    return rest if nxt is None else rest[: nxt.start()]


def known_versions(text: str) -> list[str]:
    """CHANGELOG 里出现过的版本号，按文件顺序（即从新到旧）。"""
    return _ANY_HEADING.findall(text)


# ── I2 五处版本锁步 ──────────────────────────────────────────────


def read_version_sites() -> dict[str, str]:
    """读 I2 机检的五处版本真相源。这个集合必须与 check_invariants.sh 里那份保持一致。"""
    sites: dict[str, str] = {}

    m = re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M)
    sites["pyproject.toml"] = m.group(1) if m else "?"

    m = re.search(r'__version__ = "([^"]+)"', (ROOT / "src/aiteam/__init__.py").read_text(encoding="utf-8"))
    sites["src/aiteam/__init__.py"] = m.group(1) if m else "?"

    plugin_json = json.loads((ROOT / "plugin/.claude-plugin/plugin.json").read_text(encoding="utf-8"))
    sites["plugin/.claude-plugin/plugin.json"] = plugin_json.get("version") or "?"

    for rel in ("plugin/.claude-plugin/marketplace.json", ".claude-plugin/marketplace.json"):
        data = json.loads((ROOT / rel).read_text(encoding="utf-8"))
        plugins = data.get("plugins") or []
        sites[rel] = (plugins[0].get("version") if plugins else data.get("version")) or "?"

    return sites


# ── 外部命令 ──────────────────────────────────────────────────────


def _run(argv: list[str], timeout: int = 60) -> tuple[int, str, str]:
    """跑外部命令，永不抛异常。cwd 固定在 ROOT —— 本仓库要求并行会话用 git worktree
    隔离，不锚定工作目录就会去读另一个 checkout 的 remote 与 tag。git 的 tag 说明与 gh
    的 JSON 都是 UTF-8，按 UTF-8 解码：随区域编码解码在 Windows 上会把正文与 em dash
    解成乱码，逐字节比对与 em dash 检查随之失真。"""
    try:
        proc = subprocess.run(
            argv, cwd=ROOT, capture_output=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: 未安装"
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]}: 超时 {timeout}s"
    return proc.returncode, proc.stdout, proc.stderr


def public_repo_slug() -> str | None:
    code, out, _ = _run(["git", "remote", "get-url", PUBLIC_REMOTE], timeout=15)
    if code != 0:
        return None
    url = out.strip().removesuffix(".git")
    m = re.search(r"[:/]([^/:]+/[^/]+)$", url)
    return m.group(1) if m else None


def tag_exists_locally(tag: str) -> bool:
    code, _, _ = _run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"], timeout=15)
    return code == 0


def gh_json(args: list[str]) -> object | None:
    """跑 gh 并解析 JSON。返回 None = 线上明确没有该对象；抛 OnlineUnavailableError = 查不到。"""
    code, out, err = _run(["gh", *args])
    if code == 0:
        return json.loads(out)
    msg = (err or out).strip() or f"gh 退出码 {code}"
    if code in (124, 127) or _DEGRADE.search(msg):
        raise OnlineUnavailableError(msg)
    if _MISSING.search(msg):
        return None
    raise OnlineUnavailableError(msg)


# ── 标题：取自 annotated tag 的说明 ───────────────────────────────


class TagTitleError(Exception):
    """tag 说明取不出合格的标题；异常消息就是给人看的失败原因。"""


def read_tag_title(tag: str) -> str:
    """Release 标题 = annotated tag 说明的第一行，须形如 "v1.18.0 - <英文副标>"。

    不是 annotated、说明为空、说明里有 em dash、第一行不以 tag 名开头，一律抛
    TagTitleError，不拿默认标题凑合：条目一建就对外可见，而公开仓的 v* tag 推上去
    就不许删改，说明写错了只能走人工兜底。"""
    ref = f"refs/tags/{tag}"
    code, kind, _ = _run(["git", "cat-file", "-t", ref], timeout=15)
    if code != 0:
        raise TagTitleError(f"本地没有 tag {tag}")
    if kind.strip() != "tag":
        raise TagTitleError(
            f"{tag} 是 lightweight tag（直接指向 {kind.strip()}），没有说明可取标题。"
            "在 workflow 里多半是 actions/checkout 只取到了指向提交的引用，先用 "
            f'git fetch --force origin "{ref}:{ref}" 取回 tag 对象；本机打 tag 一律用 git tag -a'
        )
    _, raw, _ = _run(["git", "cat-file", "tag", ref], timeout=15)
    message = raw.partition("\n\n")[2]  # 头部（object/type/tag/tagger）与说明之间隔一个空行
    if not message.strip():
        raise TagTitleError(f"{tag} 的说明是空的 —— 标题取自说明第一行，不拿默认标题凑合")
    if _EM_DASH in message:
        raise TagTitleError(f'{tag} 的说明里有 em dash（U+2014）—— 对外英文一律用 ASCII 连字符 "-"')
    title = message.split("\n", 1)[0].strip()
    if not re.fullmatch(rf"{re.escape(tag)} - \S.*", title):
        raise TagTitleError(
            f'{tag} 说明的第一行 {title!r} 不合 Release 标题惯例 "{tag} - <英文副标>"'
        )
    return title


# ── --check：与线上正文逐字节比对 ─────────────────────────────────


def _first_diff(a: str, b: str) -> int:
    for i, (x, y) in enumerate(zip(a, b, strict=False)):
        if x != y:
            return i
    return min(len(a), len(b))


def _report_body_diff(local: str, online: str) -> None:
    i = _first_diff(local, online)
    lo, hi = max(0, i - 40), i + 40
    fail(
        f"正文与线上不一致：本地 {len(local)} 字符 / 线上 {len(online)} 字符，"
        f"首个差异在第 {i} 字符"
    )
    print(f"   本地: {local[lo:hi]!r}")
    print(f"   线上: {online[lo:hi]!r}")
    same_normalized = local.replace("\r\n", "\n").strip() == online.replace("\r\n", "\n").strip()
    print(
        "   规范化（去 CRLF 与首尾空白）后"
        + (
            "相等 —— 差异只在换行/空白，GitHub 渲染结果不变"
            "（v1.10.0/1/2 那批条目是用 strip 过的切片建的，属历史差异）"
            if same_normalized
            else "仍不相等 —— 正文实质不同，多半是条目建好后 CHANGELOG 又被改过"
        )
    )


def _report_latest_flag(version: str, slug: str, is_newest: bool, fixes: bool) -> int:
    """核对 latest 徽章。只有当该版本是 CHANGELOG 里最新的那个时，不是 latest 才算失败
    ——访客主页侧边栏显示的就是这个徽章，2026-07-30 之前它卡在 v1.10.2 两周。"""
    try:
        rels = gh_json(["release", "list", "--repo", slug, "--limit", "30", "--json", "tagName,isLatest"])
    except OnlineUnavailableError as exc:
        warn(f"latest 徽章未能核对（{exc}）")
        return 0
    if not rels:
        warn("latest 徽章未能核对：该仓库没有任何 Release 条目")
        return 0

    latest = next((r["tagName"] for r in rels if r.get("isLatest")), None)
    tag = f"v{version}"
    if latest == tag:
        ok(f"latest 徽章 = {tag}")
        return 0
    if is_newest:
        fail(
            f"latest 徽章指向 {latest or '（无）'}，而 CHANGELOG 里最新的版本是 {tag} "
            "—— 访客主页侧边栏正显示着旧版本"
        )
        if fixes:
            print(f"   修正（由人执行，只改徽章，不要重建条目）: gh release edit {tag} --repo {slug} --latest")
        return 1
    print(f"ℹ️  latest 徽章 = {latest or '（无）'}（{tag} 不是最新版本，符合预期）")
    return 0


def check_online(version: str, generated: str, slug: str, out_path: Path, is_newest: bool, fixes: bool) -> int:
    """Compare the entry online with the slice. ``fixes``: print the commands that fix a
    difference; off on the runner, where they would name its own files."""
    tag = f"v{version}"
    try:
        data = gh_json(["release", "view", tag, "--repo", slug, "--json", "body,name,publishedAt"])
    except OnlineUnavailableError as exc:
        warn(f"--check 跳过：拿不到线上 Release（{exc}）。脚本只报告不把关，不算失败。")
        return 0

    if data is None:
        fail(
            f"{slug} 上没有 {tag} 的 Release 条目 —— tag 推了但条目没建，"
            "正是 2026-07-30 手工补齐的那类漏项"
        )
        return 1

    assert isinstance(data, dict)
    status = 0
    online_body: str = data.get("body") or ""
    if online_body == generated:
        ok(f"正文与线上逐字节一致（{len(generated)} 字符）")
    else:
        _report_body_diff(generated, online_body)
        if fixes:
            print(
                f"   修正线上正文（由人执行）: gh release edit {tag} --repo {slug} "
                f"--notes-file {shlex.quote(str(out_path))}"
            )
        status = 1

    print(f"ℹ️  线上标题: {data.get('name')!r} · 发布时间 {data.get('publishedAt')}")
    return status or _report_latest_flag(version, slug, is_newest, fixes)


# ── --workflow-output：给 release workflow 的严格模式 ────────────────


def publication_action(version: str, notes: str, slug: str) -> str | None:
    """查线上条目，决定 workflow 下一步：没有条目 → "create"；已有且正文与切片逐字节一致
    → "exists"（重跑幂等）；正文不同、是草稿、查不到时打印原因并返回 None。

    与 --check 相反，查不到不降级：这里的结论直接决定建不建，查不到就分不清是该新建
    还是已经建过。"""
    tag = f"v{version}"
    try:
        data = gh_json(["release", "view", tag, "--repo", slug, "--json", "body,isDraft"])
    except OnlineUnavailableError as exc:
        fail(f"查不到 {slug} 上 {tag} 的条目状态（{exc}）—— 分不清该新建还是已建过，workflow 不降级")
        return None
    if data is None:
        ok(f"{slug} 上还没有 {tag} 的条目，交给下一步新建")
        return "create"
    assert isinstance(data, dict)
    if data.get("isDraft"):
        fail(f"{slug} 上 {tag} 的条目是草稿，访客看不到 —— 由人核对后处理")
        return None
    online_body: str = data.get("body") or ""
    if online_body != notes:
        _report_body_diff(notes, online_body)
        return None
    ok(f"{slug} 上 {tag} 的条目已存在，正文与切片逐字节一致（{len(notes)} 字符），不再新建")
    return "exists"


def write_workflow_output(path: Path, **values: str) -> None:
    """按 $GITHUB_OUTPUT 的 key=value 格式追加；值都是单行（标题只取说明第一行）。"""
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        for key, value in values.items():
            fh.write(f"{key}={value}\n")


def print_runner_fallback(version: str) -> None:
    """Where every failure on the runner points. The cases and who runs each fix are the
    release checklist's (os-release step "Release 条目"), defined there once; this runner's files are
    gone with it, so nothing here names one."""
    print(f"""   修正见发版清单（os-release）「Release 条目」：在本机冻结的发版提交上运行
     python3 scripts/release_notes.py {version} --title-from-tag
   生成本机的正文文件与命令，按那一步的情形处理，写操作由用户执行。""")


# ── 发布命令（打印，不执行）───────────────────────────────────────


def print_publish_commands(version: str, slug: str, out_path: Path, title: str, backfill: bool) -> None:
    """Both writes, for the user to run: the script is offline and cannot tell whether the
    entry exists, so create is for a missing entry and edit for one whose title or body is wrong."""
    tag = f"v{version}"
    # 仓库路径可能带空格（本机 checkout 就在 "AI team OS" 下），不 quote 的命令粘贴即错。
    notes = shlex.quote(str(out_path))
    print()
    print("发布命令 —— 由人执行，本脚本不发布:")
    asset = ""
    if not backfill and VSIX_BUILDER.is_file():
        vsix = shlex.quote(str(out_path.with_name("codex-windows.vsix")))
        print(f"  python3 {shlex.quote(str(VSIX_BUILDER))} {vsix} && \\")
        asset = f" {vsix}"
    print(f"  gh release create {tag}{asset} \\")
    print(f"    --repo {slug} \\")
    print("    --verify-tag \\")
    print(f"    --title {shlex.quote(title)} \\")
    print(f"    --notes-file {notes}")
    print()
    print("条目已在、标题或正文不符时改用（同样由人执行）:")
    print(f"  gh release edit {tag} \\")
    print(f"    --repo {slug} \\")
    print(f"    --title {shlex.quote(title)} \\")
    print(f"    --notes-file {notes}")
    print()
    print(f"  · --verify-tag 校验的是**远端**有没有 {tag}；本地有 tag ≠ 远端有，"
          f"必要时先 git push {PUBLIC_REMOTE} {tag}（同样由人执行）")
    print('  · 标题惯例是 "v1.13.0 - <英文副标>"：v1.12.4 起用 ASCII 连字符（对外英文禁 em dash），'
          '更早的条目是 "—"，不回改；副标要人写，脚本不编造，用 --title 传，'
          "或用 --title-from-tag 取 tag 说明第一行（与 release workflow 同源）")
    if backfill:
        print("  · 补建多个条目时**按版本升序逐个 create**：GitHub 的 latest 徽章看发布时间，"
              "倒序建会把旧版本顶成 latest")
    print(f"  · 建完立刻核对: python3 scripts/release_notes.py --check {version}")


# ── 主流程 ────────────────────────────────────────────────────────


def _resolve_version(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    raw = args.check or args.version
    if raw is None:
        parser.error("需要版本号: release_notes.py 1.11.1 或 release_notes.py --check 1.11.1")
    if args.check and args.version and args.check.lstrip("v") != args.version.lstrip("v"):
        parser.error("--check 与位置参数给了两个不同的版本")
    version = raw.lstrip("v")
    if not _SEMVER.fullmatch(version):
        parser.error(f"版本号格式不对: {raw!r}（期望 1.11.1 或 v1.11.1）")
    return version


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="从 CHANGELOG.md 准备 GitHub Release 条目的正文与标题（只准备，不发布）"
    )
    parser.add_argument("version", nargs="?", help="版本号，1.11.1 或 v1.11.1")
    parser.add_argument("--check", metavar="VERSION", help="与线上 Release 正文逐字节比对（联网失败则降级跳过）")
    parser.add_argument("--out", type=Path, help=f"正文输出路径（默认 {DEFAULT_OUT_DIR}/v<版本>.md）")
    title = parser.add_mutually_exclusive_group()
    title.add_argument("--title", help='Release 标题（默认 "v<版本>"）')
    title.add_argument(
        "--title-from-tag",
        action="store_true",
        help='标题取 annotated tag 说明的第一行（须形如 "v1.18.0 - <英文副标>"），与 release workflow 同源',
    )
    parser.add_argument("--repo", help=f"目标仓库 owner/name（默认取 git remote {PUBLIC_REMOTE}）")
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="为历史版本补条目：显式声明版本号与当前树的版本不一致是有意的",
    )
    parser.add_argument(
        "--in-workflow",
        action="store_true",
        help="release workflow 专用，只与 --check 合用：在 runner 上只报差异，不给引用 runner 文件的"
        "修正命令，失败时指向发版清单「Release 条目」",
    )
    parser.add_argument(
        "--workflow-output",
        type=Path,
        metavar="PATH",
        help="release workflow 专用：校验一律从严、标题取自 tag、查线上条目定下一步，"
        "把 action/title/notes_file 追加写进 PATH（即 $GITHUB_OUTPUT），不打印人用命令",
    )
    return parser


def _reject_workflow_conflicts(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """workflow 模式只发当前树的版本、只用 tag 说明作标题、要的是建不建的结论；
    --in-workflow 只用于 workflow 末尾的 --check。"""
    if args.in_workflow and not args.check:
        parser.error("--in-workflow 只与 --check 合用（release workflow 末尾的核对）")
    if not args.workflow_output:
        return
    for flag, given in (("--check", args.check), ("--backfill", args.backfill), ("--title", args.title)):
        if given:
            parser.error(f"--workflow-output 是 workflow 专用模式，不能与 {flag} 合用")


def _validated_section(text: str, version: str, args: argparse.Namespace) -> str | None:
    """离线校验 ①②③，过了返回该版本的原样切片；不过就打印原因并返回 None。"""
    # ① 该版本在 CHANGELOG 里存在
    section = extract_section(text, version)
    if section is None:
        versions = known_versions(text)
        fail(f"CHANGELOG.md 里没有 {version} 段 —— 先补 CHANGELOG，再建 Release 条目")
        print(f"   现有版本（最近 8 个）: {', '.join(versions[:8])}")
        return None

    # ② 正文非空
    if not section.strip():
        fail(f"{version} 段是空的 —— 空正文的 Release 条目等于没建")
        return None

    # ③ 版本与 I2 锁步的五处一致
    sites = read_version_sites()
    distinct = set(sites.values())
    if len(distinct) != 1:
        fail("I2 版本五处漂移，发版前必须先收敛:")
        for k, v in sites.items():
            print(f"   {k} = {v}")
        return None
    tree_version = distinct.pop()
    if tree_version != version:
        detail = f"当前树的版本是 {tree_version}，要生成的是 {version}"
        if args.check:
            warn(f"{detail} —— --check 在核对历史条目，继续")
        elif args.backfill:
            warn(f"{detail} —— --backfill 已显式声明，继续")
        else:
            fail(f"{detail} —— 发版日这通常是打错了版本号；确实在补历史条目请加 --backfill")
            return None
    return section


def _write_notes(out_path: Path, section: str, tag: str) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # newline="\n" 是硬要求：Windows 上默认换行翻译会把 \n 写成 \r\n，正文一进 GitHub
    # 就与 CHANGELOG 不再逐字节可比，--check 从此永远报不一致。
    out_path.write_text(section, encoding="utf-8", newline="\n")
    ok(
        f"{tag} 正文已生成: {out_path}"
        f"（{len(section)} 字符 / {len(section.splitlines())} 行，取自 CHANGELOG.md 原样切片）"
    )


def _resolved_title(args: argparse.Namespace, tag: str) -> str | None:
    """④ tag 与标题。标题取自 tag 时，tag 必须在本地且说明合格，不合格打印原因并返回
    None；否则只查本地在不在，远端有没有离线查不了，所以只警告。"""
    if not (args.title_from_tag or args.workflow_output):
        if not tag_exists_locally(tag):
            warn(f"本地没有 tag {tag} —— gh release create --verify-tag 会失败，先打 tag 并推到远端")
        return args.title or tag
    try:
        title = read_tag_title(tag)
    except TagTitleError as exc:
        fail(str(exc))
        return None
    ok(f"标题取自 tag 说明第一行: {title!r}")
    return title


def _release_notes(args: argparse.Namespace, version: str) -> int:
    if not CHANGELOG.exists():
        fail(f"找不到 {CHANGELOG}")
        return 1
    text = CHANGELOG.read_text(encoding="utf-8")
    section = _validated_section(text, version, args)
    if section is None:
        return 1

    tag = f"v{version}"
    title = _resolved_title(args, tag)
    if title is None:
        return 1

    slug = args.repo or public_repo_slug()
    if slug is None:
        fail(f"取不到公开仓地址（git remote {PUBLIC_REMOTE} 不存在）—— 用 --repo owner/name 显式指定")
        return 1

    out_path = args.out or DEFAULT_OUT_DIR / f"{tag}.md"
    _write_notes(out_path, section, tag)

    if args.check:
        is_newest = known_versions(text)[:1] == [version]
        return check_online(version, section, slug, out_path, is_newest, fixes=not args.in_workflow)

    if args.workflow_output:
        action = publication_action(version, section, slug)
        if action is None:
            return 1
        write_workflow_output(args.workflow_output, action=action, title=title, notes_file=str(out_path))
        return 0

    print_publish_commands(version, slug, out_path, title, args.backfill)
    return 0


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    _reject_workflow_conflicts(parser, args)
    version = _resolve_version(parser, args)
    status = _release_notes(args, version)
    if status and (args.workflow_output or args.in_workflow):
        print_runner_fallback(version)
    return status


if __name__ == "__main__":
    sys.exit(main())
