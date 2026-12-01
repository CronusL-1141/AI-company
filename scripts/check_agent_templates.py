#!/usr/bin/env python3
"""I35 / I36 - the shipped agent templates come from their template sources, and the ledger knows them.

``plugin/agent-templates/<name>.md`` (template sources with slot markers) are the
truth; ``plugin/agents/<name>.md`` is their composition with no project fill
(``aiteam.services.agent_compose``). Projects fill the slots in their own repos,
so slot ids are an interface: they may be added, and renamed only through an
alias, never silently dropped.

``dist`` (I35):
1. Every template source composes, and ``plugin/agents/<name>.md`` and the Codex
   role file ``plugin/harness/codex/agents/<name>.toml`` are byte-equal to its
   default composition, line endings included; the Codex folder holds no other role (a hand edit of the shipped
   copy is lost on the next generation, and a source edit nobody regenerated
   never ships).
2. ``plugin/agents`` holds templates at its top level only. CC also reads
   subdirectories, but the installer, the ledger and the README count do not, so a
   nested file could shadow a shipped template unseen.
3. The shared sections are byte-identical across the templates that carry them
   (builder and reviewer judge code health by the same text). A section runs
   from its heading to the next heading of the default composition (the
   composer's own CommonMark heading rule: "#text" is not a heading), so a
   comment, marker or hash line inside it cannot hide a difference.
4. Slot freeze: every id in ``slots.json`` ``frozen`` still exists in its
   template source or has an alias to an existing id; every slot a source
   declares is registered there; and the committed ``slots.json`` (git HEAD) is a
   lower bound, so dropping a slot together with its registration is red too.
   While HEAD has no ``slots.json`` yet, the working copy is the first batch and
   has no lower bound.

``ledger`` (I36), ``plugin/config/agent-template-ledger.json`` lists every
version of every file ``plugin/agents`` ever shipped, the installer's evidence
that an installed copy is the OS's own bytes:
1. Its ``active`` names are exactly ``plugin/agents/*.md``, and each current
   sha256 is listed.
2. ``retired`` names are not shipped, and the two groups share no name.
3. Hashes are 64 hex digits, sorted and unique (the generator's own output).
4. Every version in the committed ledger (git HEAD) is still listed: the ledger
   only grows. Every ``plugin/agents/*.md`` a release tag (``v<digit>...``)
   shipped is listed under its name too: those are the bytes on users'
   machines, and the only lower bound for the first ledger (HEAD has none yet).
5. Every retired file has a canonical name in ``agent-template-aliases.json``
   (how recorded history is attributed), every file that table names is still in
   the ledger (a lower bound that needs no git), and its alias families name
   retired templates only.
6. The same table's ``successors`` names, for every retired file, the shipped
   template that took over its work, or null (the task matcher and the cleanup of
   old Codex roles read it): its keys are files the ledger knows, a shipped
   template takes over itself, and every successor is shipped.

Without this repo's own git (a source archive) the committed and released
lower bounds are skipped; a clone without tags skips the released one (the
summary line says how many tags were checked). A tag that exists but cannot be
read is red: the evidence of that release is missing, not absent.
``assets`` (I36b), ``plugin/config/asset-ledger.json`` does the same for the skills,
commands and loop.md the installer copies to fixed paths (design D6 of
docs/atomic-install-design.md), keyed by the path under the config folder: every
shipped file's current sha256 is in ``active``, ``active`` names only shipped files,
``retired`` none of them.

Fix: ``python3 scripts/gen_agent_templates.py`` regenerates the shipped templates and both ledgers.
Usage: python3 scripts/check_agent_templates.py dist|ledger|assets
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from aiteam.services import agent_template_ledger as ledgers  # noqa: E402
from aiteam.services.agent_compose import (  # noqa: E402
    CODEX_SHIPPED_DIR,
    ComposeError,
    SlotRegistry,
    TemplateSource,
    compose,
    distribution,
    heading_lines,
    load_templates,
)

SOURCES = ROOT / "plugin" / "agent-templates"
SHIPPED = ROOT / "plugin" / "agents"
LEDGER = ROOT / ledgers.LEDGER_RELATIVE
ALIASES = ROOT / "plugin" / "config" / "agent-template-aliases.json"
SHIPPED_PREFIX = "plugin/agents/"
ASSET_LEDGER = ROOT / ledgers.ASSET_LEDGER_RELATIVE
# The skills, commands and loop.md the installer copies to fixed paths (design D6), as git paths.
ASSET_PREFIXES = ("plugin/skills/", "plugin/commands/", "plugin/loop.md")
RELEASE_TAGS = "v[0-9]*"
# Sections whose text must not drift between templates: (heading, templates).
SHARED_SECTIONS = (
    ("### 代码健康", ("builder", "reviewer")),
    # The handoff memo every role writes when its context reaches the hand-off line
    # (the hook's hint names the same five items; docs/agent-reuse-watermark-design.md §7).
    ("### 交接", ("builder", "reviewer", "researcher", "architect")),
)
FIX = "运行 python3 scripts/gen_agent_templates.py"


def in_own_git(root: Path) -> bool:
    """True when ``root`` is the top of its own git work tree.

    A source archive extracted inside someone else's repository sits in a git tree
    whose history is not ours: it counts as having no git at all.
    """
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, check=False)
    except OSError:
        return False
    return out.returncode == 0 and Path(out.stdout.strip()).resolve() == root.resolve()


def committed_text(root: Path, path: Path) -> str | None:
    """``path`` as committed at git HEAD of ``root``'s own repository, or None (no such commit or file)."""
    if not in_own_git(root):
        return None
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
        out = subprocess.run(["git", "-C", str(root), "show", f"HEAD:{rel}"],
                             capture_output=True, check=False)
    except (OSError, ValueError):
        return None
    return out.stdout.decode("utf-8") if out.returncode == 0 else None


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], input=data, capture_output=True, check=True).stdout


def shipped_blobs(root: Path, revision: str) -> dict[str, str]:
    """{file name: blob id} of the top-level ``plugin/agents/*.md`` at ``revision``."""
    blobs: dict[str, str] = {}
    for entry in git(root, "ls-tree", revision, SHIPPED_PREFIX).decode("utf-8").splitlines():
        meta, path = entry.split("\t", 1)
        _mode, kind, blob = meta.split()
        name = path[len(SHIPPED_PREFIX):]
        if kind == "blob" and name.endswith(".md") and "/" not in name:
            blobs[name] = blob
    return blobs


def asset_blobs(root: Path, revision: str) -> dict[str, str]:
    """{path under the config folder: blob id} of the skills, commands and loop.md at ``revision``."""
    blobs: dict[str, str] = {}
    listing = git(root, "ls-tree", "-r", revision, "--", *(prefix.rstrip("/") for prefix in ASSET_PREFIXES))
    for entry in listing.decode("utf-8").splitlines():
        meta, path = entry.split("\t", 1)
        _mode, kind, blob = meta.split()
        relative = path.removeprefix("plugin/")
        if kind == "blob" and "__pycache__" not in relative.split("/") and (
                relative.startswith("skills/") or relative == ledgers.LOOP
                or (relative.startswith("commands/") and relative.endswith(".md") and relative.count("/") == 1)):
            blobs[relative] = blob
    return blobs


def blob_digests(root: Path, blobs: Iterable[str]) -> dict[str, str]:
    """sha256 of each blob's content, read in one ``git cat-file --batch`` call."""
    unique = sorted(set(blobs))
    out = git(root, "cat-file", "--batch", data="".join(f"{b}\n" for b in unique).encode("ascii"))
    digests: dict[str, str] = {}
    position = 0
    for blob in unique:
        header_end = out.index(b"\n", position)
        size = int(out[position:header_end].split()[2])
        digests[blob] = ledgers.content_sha256(out[header_end + 1: header_end + 1 + size])
        position = header_end + 1 + size + 1
    return digests


def release_tags(root: Path) -> list[str]:
    """Release tags of ``root``'s own repository, oldest first."""
    return git(root, "tag", "--list", "--sort=v:refname", RELEASE_TAGS).decode("utf-8").split()


class Releases(NamedTuple):
    """What the release tags shipped in ``plugin/agents``, and the tags that could not be read.

    A NamedTuple, not a dataclass: the tests load this script by path, outside sys.modules.
    """

    shipped: dict[tuple[str, str], list[str]]  # (file name, sha256) -> the tags that shipped it
    unreadable: dict[str, str]                 # tag (or "*" for the tag list itself) -> why

    @property
    def tags(self) -> int:
        return len({tag for found in self.shipped.values() for tag in found} | set(self.unreadable) - {"*"})


def _why(exc: Exception) -> str:
    detail = getattr(exc, "stderr", b"") or b""
    text = detail.decode("utf-8", "replace") if isinstance(detail, bytes) else str(detail)
    return (text.strip().splitlines() or [str(exc)])[-1][:160]


def released_versions(root: Path) -> Releases | None:
    """The template versions every release tag shipped; None without ``root``'s own git.

    A clone without tags gives an empty record; a tag that exists but cannot be read
    is listed in ``unreadable``, never dropped together with the others.
    """
    if not in_own_git(root):
        return None
    try:
        tags = release_tags(root)
    except (OSError, subprocess.CalledProcessError) as exc:
        return Releases({}, {"*": _why(exc)})
    trees: dict[str, dict[str, str]] = {}
    unreadable: dict[str, str] = {}
    for tag in tags:
        try:
            trees[tag] = shipped_blobs(root, tag)
        except (OSError, subprocess.CalledProcessError) as exc:
            unreadable[tag] = _why(exc)
    try:
        digests = blob_digests(root, (blob for tree in trees.values() for blob in tree.values()))
    except (OSError, subprocess.CalledProcessError) as exc:
        return Releases({}, {**unreadable, **{tag: _why(exc) for tag in trees}})
    shipped: dict[tuple[str, str], list[str]] = {}
    for tag, tree in trees.items():
        for name, blob in tree.items():
            shipped.setdefault((name, digests[blob]), []).append(tag)
    return Releases(shipped, unreadable)


def shared_section(text: str, heading: str) -> list[str] | None:
    """Lines from ``heading`` up to the next heading, or None if the heading is absent or repeated.

    Headings are found the composer's way (``heading_lines``): outside code fences only.
    """
    lines = text.splitlines()
    marks = [i for i, _match in heading_lines(lines)]
    starts = [i for i in marks if lines[i] == heading]
    if len(starts) != 1:
        return None
    end = next((i for i in marks if i > starts[0]), len(lines))
    block = lines[starts[0]:end]
    while block and not block[-1].strip():
        block.pop()
    return block


def check_dist() -> list[str]:
    try:
        sources, registry = load_templates(SOURCES)
    except ComposeError as exc:
        return exc.problems
    problems: list[str] = []
    defaults = {name: compose(source) for name, source in sources.items()}
    plugin_dir = SHIPPED.parent
    for shipped, text in distribution(sources, plugin_dir).items():
        rel = f"plugin/{shipped.relative_to(plugin_dir).as_posix()}"
        if not shipped.is_file():
            problems.append(f"{rel} 缺失（{FIX}）")
        elif shipped.read_bytes() != text.encode("utf-8"):
            problems.append(f"{rel} 不等于模板源的默认合成"
                            f"（改模板源 plugin/agent-templates/{shipped.stem}.md 后{FIX}）")
    codex_dir = plugin_dir / CODEX_SHIPPED_DIR
    extra = sorted(p.name for p in codex_dir.glob("*.toml") if p.stem not in sources) if codex_dir.is_dir() else []
    problems += [f"plugin/{CODEX_SHIPPED_DIR.as_posix()}/{name}: 没有对应的模板源（Codex 适配器会把它装出去）"
                 for name in extra]
    nested = sorted(p for p in SHIPPED.rglob("*.md") if p.parent != SHIPPED)
    problems += [f"{p.relative_to(SHIPPED.parent.parent).as_posix()}: plugin/agents 的子目录里不许放模板"
                 for p in nested]
    for heading, names in SHARED_SECTIONS:
        blocks = {}
        for name in names:
            block = shared_section(defaults[name], heading) if name in defaults else None
            if block is None:
                problems.append(f"plugin/agent-templates/{name}.md: `{heading}` 须恰好出现一次")
            blocks[name] = block
        if len({tuple(b) for b in blocks.values() if b is not None}) > 1:
            problems.append(f"`{heading}` 在 {' / '.join(names)} 里不逐字相同（两处必须同改）")
    return problems + check_slot_freeze(sources, registry)


def check_slot_freeze(sources: dict[str, TemplateSource], registry: SlotRegistry) -> list[str]:
    problems: list[str] = []
    for template, frozen in registry.frozen.items():
        source = sources.get(template)
        if source is None:
            problems.append(f"slots.json: 冻结清单里的模板 `{template}` 没有模板源（删模板是减法）")
            continue
        current = set(source.slot_ids)
        for slot_id in frozen:
            renamed = registry.renamed_to(template, slot_id)
            if slot_id not in current and renamed not in current:
                problems.append(f"{template}: 冻结槽位 `{slot_id}` 不见了，也没有登记别名"
                                "（槽位只增不删；改名在 aliases 里登记旧名到新名）")
        unregistered = [s for s in source.slot_ids if s not in frozen]
        if unregistered:
            listed = "、".join(f"`{s}`" for s in unregistered)
            problems.append(f"{template}: 槽位 {listed} 没登记进 slots.json 的 frozen（新增槽位要同批登记）")
    for template in sources:
        if template not in registry.frozen:
            problems.append(f"slots.json: 模板 `{template}` 没有冻结清单")
    committed = committed_text(ROOT, SOURCES / "slots.json")
    if committed is not None:  # None: not committed yet, this is the first batch
        for template, ids in (json.loads(committed).get("frozen") or {}).items():
            dropped = [i for i in ids if i not in registry.frozen.get(template, ())]
            if dropped:
                listed = "、".join(f"`{i}`" for i in dropped)
                problems.append(f"slots.json: 已提交的冻结槽位 {template} {listed} 被删掉了（冻结清单只增不删）")
    return problems


def check_ledger() -> list[str]:
    try:
        ledger = ledgers.load(LEDGER)
    except ledgers.LedgerError as exc:
        return [f"{LEDGER.relative_to(ROOT)}: {exc}（{FIX}）"]
    problems: list[str] = []
    current = {p.name: ledgers.file_sha256(p) for p in sorted(SHIPPED.glob("*.md"))}
    active, retired = ledger.active, ledger.retired
    for name, digest in current.items():
        if name not in active:
            problems.append(f"plugin/agents/{name} 不在账本 active 里（{FIX}）")
        elif digest not in active[name]:
            problems.append(f"plugin/agents/{name} 的当前字节没进账本（{FIX}）")
    problems += [f"账本 active 里的 {n} 已不在 plugin/agents（{FIX}）" for n in sorted(set(active) - set(current))]
    problems += [f"账本 retired 里的 {n} 仍在 plugin/agents" for n in sorted(set(retired) & set(current))]
    problems += [f"账本 {n} 同时在 active 与 retired" for n in sorted(set(active) & set(retired))]
    return (problems + _ledger_lower_bound(ledger) + release_lower_bound(ledger, released_versions(ROOT))
            + _alias_coverage(retired, active))


def check_asset_ledger() -> list[str]:
    """The asset ledger has the current bytes of every shipped skill file, command and loop.md (I36b)."""
    try:
        ledger = ledgers.load(ASSET_LEDGER)
    except ledgers.LedgerError as exc:
        return [f"{ASSET_LEDGER.relative_to(ROOT)}: {exc}（{FIX}）"]
    current = {name: ledgers.file_sha256(path) for name, path in ledgers.shipped_assets(ROOT / "plugin").items()}
    active, retired = ledger.active, ledger.retired
    problems = [f"plugin/{name} 不在资产账本 active 里或当前字节没进账本（{FIX}）"
                for name, digest in current.items() if digest not in active.get(name, ())]
    problems += [f"资产账本 active 里的 {n} 已不在 plugin/（{FIX}）" for n in sorted(set(active) - set(current))]
    problems += [f"资产账本 retired 里的 {n} 仍在 plugin/" for n in sorted(set(retired) & set(current))]
    return problems


def _alias_coverage(retired: dict, active: dict) -> list[str]:
    """Every retired file has a canonical name in the alias table, and families name known templates."""
    try:
        aliases = json.loads(ALIASES.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{ALIASES.name}: 读不了（{exc}）"]
    names = aliases.get("retired") if isinstance(aliases, dict) else None
    if not isinstance(names, dict) or not all(isinstance(v, str) and v for v in names.values()):
        return [f"{ALIASES.name}: retired 须是 文件名 -> 规范名 的表"]
    problems = [f"账本退役的 {n} 在别名表 {ALIASES.name} 里没有规范名（历史统计会认不出它）"
                for n in sorted(Path(f).stem for f in retired) if n not in names]
    # The alias table is a second record of every retired file: a ledger that lost one
    # (its retired group emptied before any ledger was committed) is red here too.
    problems += [f"别名表里的退役模板 {stem}.md 不在账本里（账本的退役组被删过？{FIX}）"
                 for stem in sorted(names) if f"{stem}.md" not in retired and f"{stem}.md" not in active]
    known = set(names.values())
    for group in aliases.get("families") or []:
        unknown = [n for n in group if n not in known]
        if unknown:
            problems.append(f"{ALIASES.name}: families 里的 {unknown} 不是退役模板的规范名")
    return problems + _successor_coverage(aliases.get("successors"), retired, active)


def _successor_coverage(successors: object, retired: dict, active: dict) -> list[str]:
    """Every retired file names the shipped template that took over its work (or null), and only those."""
    if not isinstance(successors, dict) or not all(
            isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in successors.items()):
        return [f"{ALIASES.name}: successors 须是 文件名 -> 接手的在发模板（或 null）的表"]
    shipped = {Path(f).stem for f in active}
    problems = [f"账本退役的 {stem} 在 {ALIASES.name} 的 successors 里没有接手模板（任务匹配与旧角色清理会漏掉它）"
                for stem in sorted(Path(f).stem for f in retired) if stem not in successors]
    for stem, successor in sorted(successors.items()):
        if stem not in shipped and f"{stem}.md" not in retired:
            problems.append(f"successors 里的 {stem} 不是账本里的模板")
        elif stem in shipped and successor != stem:
            problems.append(f"successors 里在发的 {stem} 须由它自己接手，写的是 {successor}")
        elif successor is not None and successor not in shipped:
            problems.append(f"successors 里 {stem} 的接手模板 {successor} 不在 plugin/agents")
    return problems


def _ledger_lower_bound(ledger: ledgers.Ledger) -> list[str]:
    committed = committed_text(ROOT, LEDGER)
    if committed is None:
        return []
    listed = ledger.all_versions()
    problems = []
    for name, hashes in sorted(ledgers.parse(committed).all_versions().items()):
        missing = sorted(hashes - listed.get(name, set()))
        if missing:
            problems.append(f"账本丢了已提交的 {name} 版本 {len(missing)} 个"
                            f"（{', '.join(h[:12] for h in missing)}；账本只增不删，{FIX}）")
    return problems


def release_lower_bound(ledger: ledgers.Ledger, released: Releases | None) -> list[str]:
    """Every template version a release shipped is in the ledger under its file name; every tag is readable."""
    if released is None:
        return []
    listed = ledger.all_versions()
    problems = [f"发布 tag {'列表' if tag == '*' else tag} 读不出 plugin/agents（{why}）：这个发布版的证据缺失，"
                "不能当作没有发布过（修好 git 对象或在完整克隆里再跑）"
                for tag, why in sorted(released.unreadable.items())]
    for (name, digest), tags in sorted(released.shipped.items()):
        if digest not in listed.get(name, set()):
            shipped_by = tags[0] if len(tags) == 1 else f"{tags[0]} 等 {len(tags)} 个发布版"
            problems.append(f"{shipped_by}发布的 {name}（{digest[:12]}）不在账本里：用户机器上就是这份字节，"
                            f"漏登会让更新认不出它（{FIX}）")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("dist", "ledger", "assets"):
        print(__doc__.strip().splitlines()[-1])
        return 2
    problems = {"dist": check_dist, "ledger": check_ledger, "assets": check_asset_ledger}[argv[1]]()
    if problems:
        print("\n".join(problems))
        return 1
    if argv[1] == "assets":
        ledger = ledgers.load(ASSET_LEDGER)
        versions = sum(len(v) for v in ledger.all_versions().values())
        print(f"资产账本覆盖在发 {len(ledger.active)} 个文件、退役 {len(ledger.retired)} 个，共 {versions} 个版本")
    elif argv[1] == "dist":
        count = len(list(SOURCES.glob("*.md")))
        print(f"{count} 份模板源与分发版逐字节一致，共用段一致，冻结槽位齐全")
    else:
        ledger = ledgers.load(LEDGER)
        versions = sum(len(v) for v in ledger.all_versions().values())
        released = released_versions(ROOT)
        tags = released.tags if released else 0
        checked = f"对照 {tags} 个发布 tag" if tags else "未对照发布 tag（无本仓库 git 或没有 tag）"
        print(f"账本覆盖在发 {len(ledger.active)} 份、退役 {len(ledger.retired)} 份，共 {versions} 个版本；{checked}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
