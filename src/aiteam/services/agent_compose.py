"""Agent template composition: a template source plus a project's slot fill.

A template source (``plugin/agent-templates/<name>.md``) is an agent definition whose
body marks the passages every project fills differently::

    <!-- slot:worktree -->
    - default text, used when the project does not fill the slot
    <!-- /slot -->

A slot whose marker carries ``title="..."`` is rendered under a ``### <title>``
heading, and only when it has content. ``brief`` is an implicit slot of every
template: its text is appended to the frontmatter description.

A project fills slots in ``.claude/agent-slots/<name>.md`` (frontmatter
``template: <name>``, one ``## <slot id>`` heading per filled slot) and
``aiteam agents compose`` writes ``.claude/agents/<name>.md``. The shipped
``plugin/agents/<name>.md`` is the same composition with no fill.

One module, every caller: the shipped templates, project composition and the
repository's own checks all go through ``compose``. Output is deterministic (same
inputs, same bytes), no model is called, and anything ambiguous is an error
rather than a guess. Composition reads files and writes nothing; writing a
project's plan is ``write_project_plan``, run only when the user asks.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from aiteam.services import agent_frontmatter, agent_template_ledger, managed_paths
from aiteam.services.agent_template_registry import parse_template

DESCRIPTION_SLOT = "brief"
# Frontmatter fields a project may change. name and the tool restrictions stay
# fixed: the project version keeps the shipped name so it replaces the shipped
# template in that project, and least privilege is not a project choice.
OVERRIDABLE_FIELDS = ("model", "effort", "color")
SLOT_REGISTRY_FILE = "slots.json"
FILL_DIR = Path(".claude") / "agent-slots"
AGENTS_DIR = Path(".claude") / "agents"
CODEX_DIR = Path(".codex")
CODEX_AGENTS_DIR = CODEX_DIR / "agents"

_SLOT_ID = r"[a-z][a-z0-9-]*"
_SLOT_OPEN = re.compile(rf'^<!-- slot:({_SLOT_ID})(?: title="([^"]+)")? -->$')
_SLOT_CLOSE = "<!-- /slot -->"
_ANY_MARKER = re.compile(r"<!--\s*/?slot\b")
# Markdown structure follows CommonMark: an ATX heading is 1-6 ``#`` followed by a
# space or the end of the line ("#text" is a paragraph); a fence is three or more
# backticks or tildes indented at most three spaces (four spaces is a code block).
HEADING = re.compile(r"^(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_INDENTED_HEADING = re.compile(r"^ {1,3}#{1,6}(?:[ \t]|$)")
_FIELD_VALUE = re.compile(r"^[A-Za-z0-9._\[\]-]+$")
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")
# The two comment lines opening a composed project file, right after the opening
# fence: lines 2 and 3 of the file, inside the frontmatter. That fixed position is
# how compose recognises a file it wrote (and may overwrite or remove); the same
# text anywhere else, such as a body line after a short frontmatter, does not
# count, and a file without it is the user's own and is never touched.
_HUMAN_HEADER = "# 生成文件，勿手改：改 {fill} 后运行 aiteam agents compose。"
_HUMAN_HEADER_RE = re.compile(r"^# 生成文件，勿手改：改 \S+ 后运行 aiteam agents compose。$")
_MACHINE_HEADER = "# aiteam-compose template={template} slots={fill}"
_MACHINE_HEADER_RE = re.compile(r"^# aiteam-compose template=[0-9a-f]{64} slots=[0-9a-f]{64}$")
_CJK_END = tuple("。！？；：）」』")


class ComposeError(Exception):
    """Composition refused; ``problems`` lists every reason, one line each."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Slot:
    id: str
    title: str | None
    default: tuple[str, ...]


@dataclass(frozen=True)
class TemplateSource:
    name: str
    frontmatter: tuple[str, ...]
    body: tuple[str | Slot, ...]
    sha256: str

    @property
    def slots(self) -> dict[str, Slot]:
        return {seg.id: seg for seg in self.body if isinstance(seg, Slot)}

    @property
    def slot_ids(self) -> list[str]:
        """Every slot id in source order, the implicit description slot first."""
        return [DESCRIPTION_SLOT, *self.slots]


@dataclass(frozen=True)
class SlotFill:
    template: str
    fields: Mapping[str, str]
    slots: Mapping[str, tuple[str, ...]]
    sha256: str
    origin: str


@dataclass(frozen=True)
class SlotRegistry:
    """Slot ids are the interface projects write against: frozen, renamed only via an alias."""

    frozen: Mapping[str, tuple[str, ...]]
    aliases: Mapping[str, Mapping[str, str]]

    def renamed_to(self, template: str, slot_id: str) -> str | None:
        return self.aliases.get(template, {}).get(slot_id)


@dataclass
class ProjectPlan:
    """What ``compose`` would write in a project: target path -> bytes, plus orphans to remove."""

    root: Path
    codex: bool = False  # also the Codex role files under .codex/agents
    outputs: dict[Path, str] = field(default_factory=dict)
    orphans: list[Path] = field(default_factory=list)
    # fill path -> (its text when planned, the text with renamed slot headings)
    renames: dict[Path, tuple[str, str]] = field(default_factory=dict)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_text(path: Path) -> str:
    """File text exactly as stored: no newline translation, so CRLF stays visible."""
    return path.read_bytes().decode("utf-8")


def normalize_newlines(text: str) -> str:
    """CRLF as LF: a checkout that turned the line endings into CRLF (Windows, core.autocrlf) holds the
    same template or fill, with the same hashes, so composing and checking agree across platforms."""
    return text.replace("\r\n", "\n")


def _in_newlines_of(target: Path, text: str) -> str:
    """``text`` (LF) in the line endings ``target`` already uses: CRLF if it has any, else LF (new files too)."""
    try:
        existing = target.read_bytes()
    except OSError:
        return text
    return text.replace("\n", "\r\n") if b"\r\n" in existing else text


def _split_frontmatter(text: str, origin: str) -> tuple[list[str], list[str]]:
    if "\r" in text:  # the callers normalized CRLF: a lone CR is neither line ending
        raise ComposeError([f"{origin}: 只接受 LF 或 CRLF 换行"])
    try:
        return agent_frontmatter.split(text)
    except agent_frontmatter.FrontmatterError as exc:
        raise ComposeError([f"{origin}: {exc}"]) from None


def _load_yaml(lines: list[str] | tuple[str, ...], origin: str) -> dict:
    try:
        return agent_frontmatter.load(lines)
    except agent_frontmatter.FrontmatterError as exc:
        raise ComposeError([f"{origin}: {exc}"]) from None


def _slot_segments(lines: list[str], first_line: int, origin: str, problems: list[str]) -> list[str | Slot]:
    """The body as literal lines and ``Slot`` segments; ``first_line`` is the file line of ``lines[0]``."""
    body: list[str | Slot] = []
    open_slot: tuple[str, str | None, int] | None = None
    collected: list[str] = []
    seen: set[str] = {DESCRIPTION_SLOT}
    for number, line in enumerate(lines, first_line):
        opened = _SLOT_OPEN.match(line)
        if opened and open_slot is not None:
            problems.append(f"{origin}:{number}: 槽位不能嵌套（`{open_slot[0]}` 还没闭合）")
        elif opened:
            slot_id = opened.group(1)
            if slot_id in seen:
                problems.append(f"{origin}:{number}: 槽位 `{slot_id}` 重复")
            seen.add(slot_id)
            open_slot, collected = (slot_id, opened.group(2), number), []
        elif line == _SLOT_CLOSE and open_slot is None:
            problems.append(f"{origin}:{number}: 多出的 {_SLOT_CLOSE}")
        elif line == _SLOT_CLOSE:
            body.append(Slot(open_slot[0], open_slot[1], tuple(collected)))
            open_slot = None
        elif _ANY_MARKER.search(line):
            problems.append(f"{origin}:{number}: 认不出的槽位标记 `{line.strip()}`")
        else:
            (collected if open_slot is not None else body).append(line)
    if open_slot is not None:
        problems.append(f"{origin}:{open_slot[2]}: 槽位 `{open_slot[0]}` 没有闭合")
    return body


def parse_template_source(text: str, *, origin: str, expected_name: str | None = None) -> TemplateSource:
    """Parse a template source (LF or CRLF); slot markers become ``Slot`` segments of the body."""
    text = normalize_newlines(text)
    fm, body_lines = _split_frontmatter(text, origin)
    meta = _load_yaml(fm, origin)
    problems: list[str] = []
    name = meta.get("name")
    if not isinstance(name, str) or not name:
        problems.append(f"{origin}: frontmatter 缺 name")
    elif expected_name is not None and name != expected_name:
        problems.append(f"{origin}: name `{name}` 与文件名 `{expected_name}` 不一致")
    description_lines = [line for line in fm if line.startswith("description:")]
    if len(description_lines) != 1 or meta.get("description") != description_lines[0][len("description:"):].strip():
        problems.append(f"{origin}: description 须是单行纯文本")
    body = _slot_segments(body_lines, len(fm) + 3, origin, problems)
    if problems:
        raise ComposeError(problems)
    return TemplateSource(str(name), tuple(fm), tuple(body), sha256_text(text))


def heading_lines(lines: list[str], offset: int = 0, origin: str = "",
                  problems: list[str] | None = None) -> list[tuple[int, re.Match[str]]]:
    """(index, match) of every Markdown heading outside fenced code blocks (CommonMark rules above).

    An indented heading or a fence that never closes is reported into ``problems``:
    either would silently turn what looks like a slot heading into the previous
    slot's content. ``offset`` turns an index into a file line number for messages.
    """
    problems = [] if problems is None else problems
    headings: list[tuple[int, re.Match[str]]] = []
    fence: tuple[str, int, int] | None = None  # (char, length, index of the opening line)
    for index, line in enumerate(lines):
        if fence is not None:
            char, length, _start = fence
            if re.fullmatch(rf" {{0,3}}{re.escape(char)}{{{length},}}[ \t]*", line):
                fence = None
            continue
        opened = _FENCE_OPEN.match(line)
        if opened:
            fence = (opened.group(1)[0], len(opened.group(1)), index)
        elif _INDENTED_HEADING.match(line):
            problems.append(f"{origin}:{index + offset}: 标题不能缩进（代码请放进 ``` 围栏）")
        elif heading := HEADING.match(line):
            headings.append((index, heading))
    if fence is not None:
        problems.append(f"{origin}:{fence[2] + offset}: 代码围栏没有闭合")
    return headings


def _trim_blank(lines: list[str]) -> tuple[str, ...]:
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return tuple(lines[start:end])


def _fill_fields(meta: dict, origin: str, problems: list[str]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for key, value in meta.items():
        if key not in OVERRIDABLE_FIELDS:
            problems.append(f"{origin}: frontmatter 只能改 {'、'.join(OVERRIDABLE_FIELDS)}，不能写 `{key}`")
        elif not isinstance(value, str) or not _FIELD_VALUE.match(value):
            problems.append(f"{origin}: `{key}` 的值须是单个词（字母、数字、. _ - [ ]）")
        else:
            fields[key] = value
    return fields


def _fill_slots(body: list[str], offset: int, origin: str, problems: list[str]) -> dict[str, tuple[str, ...]]:
    """One entry per ``## <slot id>`` section; ``offset`` turns a body index into a file line number."""
    headings = heading_lines(body, offset, origin, problems)
    if any(line.strip() for line in body[: headings[0][0] if headings else len(body)]):
        problems.append(f"{origin}: 第一个 `## 槽位` 标题之前不能有内容")
    slots: dict[str, tuple[str, ...]] = {}
    ends = [index for index, _heading in headings[1:]] + [len(body)]
    for (index, heading), end in zip(headings, ends, strict=True):
        where, marks, title = f"{origin}:{index + offset}", heading.group(1), heading.group(2) or ""
        content = _trim_blank(body[index + 1:end])
        if len(marks) != 2:
            problems.append(f"{where}: 槽位内容里不能有 {marks} 标题，槽位用二级标题，内容用列表或段落")
        elif not re.fullmatch(_SLOT_ID, title):
            problems.append(f"{where}: 二级标题须是槽位 id（小写字母、数字、-），实为 `{title}`")
        elif title in slots:
            problems.append(f"{where}: 槽位 `{title}` 写了两次")
        elif not content:
            problems.append(f"{where}: 槽位 `{title}` 是空的（不填就删掉这个标题）")
        elif any(_ANY_MARKER.search(line) for line in content):
            problems.append(f"{where}: 槽位 `{title}` 里不能出现槽位标记")
        else:
            slots[title] = content
    return slots


def parse_fill(text: str, *, origin: str) -> SlotFill:
    """Parse a project fill file (LF or CRLF): ``template`` frontmatter, one ``## <slot id>`` section per slot."""
    text = normalize_newlines(text)
    fm, body = _split_frontmatter(text, origin)
    meta = _load_yaml(fm, origin)
    problems: list[str] = []
    template = meta.pop("template", None)
    if not isinstance(template, str) or not template:
        problems.append(f"{origin}: frontmatter 缺 template（指明填哪份模板）")
    fields = _fill_fields(meta, origin, problems)
    slots = _fill_slots(body, len(fm) + 3, origin, problems)
    if problems:
        raise ComposeError(problems)
    return SlotFill(str(template), fields, slots, sha256_text(text), origin)


def load_slot_registry(path: Path) -> SlotRegistry:
    """Read ``slots.json``: the frozen slot ids per template and the rename aliases."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ComposeError([f"{path}: 读不了槽位登记（{exc}）"]) from None
    frozen = raw.get("frozen") if isinstance(raw, dict) else None
    aliases = raw.get("aliases", {}) if isinstance(raw, dict) else None
    if (not isinstance(frozen, dict) or not isinstance(aliases, dict)
            or any(not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)
                   for ids in frozen.values())
            or any(not isinstance(m, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                      for k, v in m.items())
                   for m in aliases.values())):
        raise ComposeError([f"{path}: 须是 {{\"frozen\": {{模板: [槽位…]}}, \"aliases\": {{模板: {{旧: 新}}}}}}"])
    return SlotRegistry({t: tuple(ids) for t, ids in frozen.items()},
                        {t: dict(m) for t, m in aliases.items()})


def _check_fill(source: TemplateSource, fill: SlotFill, registry: SlotRegistry | None) -> None:
    problems: list[str] = []
    known = source.slot_ids
    for slot_id in fill.slots:
        if slot_id in known:
            continue
        renamed = registry.renamed_to(source.name, slot_id) if registry else None
        if renamed:
            problems.append(f"{fill.origin}: 槽位 `{slot_id}` 已改名为 `{renamed}`："
                            "改标题，或带 --write-renames 重跑")
        else:
            problems.append(f"{fill.origin}: 模板 `{source.name}` 没有槽位 `{slot_id}`"
                            f"（可填：{', '.join(known)}）")
    brief = fill.slots.get(DESCRIPTION_SLOT)
    if brief is not None and len(brief) != 1:
        problems.append(f"{fill.origin}: 槽位 `{DESCRIPTION_SLOT}` 接在 description 后面，只能写一行")
    present = {_top_level_key(line) for line in source.frontmatter}
    for key in fill.fields:
        if key not in present:
            problems.append(f"{fill.origin}: 模板 `{source.name}` 的 frontmatter 没有 `{key}`，不能改")
    if problems:
        raise ComposeError(problems)


def _yaml_line(key: str, value: str) -> str:
    """``key: value`` with value plain when YAML reads it back as the same string, else JSON-quoted.

    A fill's quoted ``"yes"`` or ``"on"`` written back plain would come out a boolean.
    """
    plain = f"{key}: {value}"
    try:
        if yaml.safe_load(plain) == {key: value}:
            return plain
    except yaml.YAMLError:
        pass
    return f"{key}: {json.dumps(value, ensure_ascii=False)}"


def _top_level_key(line: str) -> str | None:
    return line.split(":", 1)[0] if ":" in line and not line[:1].isspace() else None


def _frontmatter(source: TemplateSource, fill: SlotFill | None) -> list[str]:
    out: list[str] = []
    brief = fill.slots.get(DESCRIPTION_SLOT) if fill else None
    fields = fill.fields if fill else {}
    for line in source.frontmatter:
        key = _top_level_key(line)
        if key == "description" and brief:
            # parse_template_source guarantees a single-line plain description.
            base = str(_load_yaml([line], "description")["description"])
            joiner = "" if base.endswith(_CJK_END) else " "
            out.append(_yaml_line("description", f"{base}{joiner}{brief[0].strip()}"))
        elif key in fields:
            out.append(_yaml_line(key, fields[key]))
        else:
            out.append(line)
    return out


def _body(source: TemplateSource, fill: SlotFill | None) -> list[str]:
    out: list[str] = []
    drop_blank = False
    for segment in source.body:
        if isinstance(segment, str):
            if drop_blank and not segment.strip():
                drop_blank = False
                continue
            drop_blank = False
            out.append(segment)
            continue
        content = fill.slots.get(segment.id, segment.default) if fill else segment.default
        if content:
            if segment.title:
                out.append(f"### {segment.title}")
            out.extend(content)
        else:
            # An empty slot disappears with one of the blank lines around it.
            drop_blank = bool(out) and not out[-1].strip()
    return out


def compose(source: TemplateSource, fill: SlotFill | None = None, *,
            registry: SlotRegistry | None = None, fill_path: str | None = None) -> str:
    """Render ``source`` with ``fill`` (None = the shipped default); return the file text.

    ``fill_path`` (the fill file as the project names it) adds the two generated-file
    comment lines a project version carries; the shipped default has none.
    """
    if fill is not None:
        if fill.template != source.name:
            raise ComposeError([f"{fill.origin}: 填的是 `{fill.template}`，不是 `{source.name}`"])
        _check_fill(source, fill, registry)
    header: list[str] = []
    if fill is not None and fill_path is not None:
        header = [_HUMAN_HEADER.format(fill=fill_path),
                  _MACHINE_HEADER.format(template=source.sha256, fill=fill.sha256)]
    lines = ["---", *header, *_frontmatter(source, fill), "---", *_body(source, fill)]
    return "\n".join(lines) + "\n"


def _toml_string(value: str) -> str:
    """A TOML basic string (its escapes are JSON's)."""
    return json.dumps(value, ensure_ascii=False)


def _toml_multiline(text: str) -> list[str]:
    """``text`` as the lines of a TOML multi-line basic string, delimiters included."""
    escaped = text.replace("\\", "\\\\").replace('"""', '""\\"')
    escaped = "".join(ch if ch in "\n\t" or ord(ch) >= 0x20 else f"\\u{ord(ch):04x}" for ch in escaped)
    return ['"""', *escaped.split("\n"), '"""']


def compose_codex(source: TemplateSource, fill: SlotFill | None = None, *,
                  registry: SlotRegistry | None = None, fill_path: str | None = None) -> str:
    """The Codex role file (TOML) for ``source`` with ``fill``: name, description, developer_instructions.

    The same composition as :func:`compose`; ``developer_instructions`` is its body.
    Model, effort, colour and tool restrictions are not written: Codex runs its own
    models, and per-role tool filtering did not take effect there.
    """
    frontmatter, body = agent_frontmatter.split(compose(source, fill, registry=registry))
    meta = agent_frontmatter.load(frontmatter)
    header = []
    if fill is not None and fill_path is not None:
        header = [_HUMAN_HEADER.format(fill=fill_path),
                  _MACHINE_HEADER.format(template=source.sha256, fill=fill.sha256)]
    opening, *instructions = _toml_multiline("\n".join(body).strip("\n"))  # the value ends with one newline
    lines = [*header, f"name = {_toml_string(meta['name'])}", f"description = {_toml_string(meta['description'])}",
             f"developer_instructions = {opening}", *instructions]
    return "\n".join(lines) + "\n"


CODEX_SHIPPED_DIR = Path("harness") / "codex" / "agents"  # inside the shipped plugin/ folder


def distribution(sources: Mapping[str, TemplateSource], plugin_dir: Path) -> dict[Path, str]:
    """Every file the template sources ship as: ``agents/<name>.md`` and the Codex ``<name>.toml``."""
    shipped: dict[Path, str] = {}
    for name, source in sources.items():
        shipped[agent_template_ledger.Shipped(plugin_dir).agents / f"{name}.md"] = compose(source)
        shipped[plugin_dir / CODEX_SHIPPED_DIR / f"{name}.toml"] = compose_codex(source)
    return shipped


def is_generated(text: str) -> bool:
    """True when ``text`` is a project file compose wrote, by its two header lines at their fixed place.

    A Markdown agent carries them right after the opening frontmatter fence (lines 2
    and 3); a Codex role file (TOML, no fence) carries them as its first two lines.
    """
    lines = agent_frontmatter.split_lines(text)[:4]
    if lines[:1] == [agent_frontmatter.FENCE]:
        return (len(lines) == 4 and bool(_HUMAN_HEADER_RE.match(lines[1]))
                and bool(_MACHINE_HEADER_RE.match(lines[2])) and lines[3] != agent_frontmatter.FENCE)
    return len(lines) >= 2 and bool(_HUMAN_HEADER_RE.match(lines[0])) and bool(_MACHINE_HEADER_RE.match(lines[1]))


def composed_from(text: str) -> str | None:
    """The template source sha256 a composed project file was built from, or None if compose did not write it."""
    if not is_generated(text):
        return None
    machine = next(line for line in agent_frontmatter.split_lines(text)[:3] if _MACHINE_HEADER_RE.match(line))
    return machine.split("template=", 1)[1].split()[0]


@dataclass(frozen=True)
class StaleComposition:
    """A composed project file whose template source changed after compose wrote it."""

    name: str              # file name in the project folder, e.g. "builder.md"
    built_from: str        # template source sha256 recorded in its header
    current: str | None    # sha256 of that template source now (None: the template is gone)


def stale_compositions(folder: Path, templates_dir: Path) -> list[StaleComposition]:
    """Files compose wrote in ``folder`` (a project's agents folder, Claude or Codex) that lag behind.

    Reads the header of each composed file and the template source of the same stem
    in ``templates_dir``; hand-written files are skipped. A file that cannot be read
    raises (OSError, UnicodeError): the caller cannot tell whether it is behind.
    """
    behind = []
    for path in sorted(folder.glob("*")) if folder.is_dir() else ():
        if path.suffix not in (".md", ".toml"):
            continue
        source = templates_dir / f"{path.stem}.md"
        try:
            built_from = composed_from(read_text(path))
        except FileNotFoundError:
            continue  # removed while listing
        current = sha256_text(normalize_newlines(read_text(source))) if source.is_file() else None
        if built_from is not None and built_from != current:
            behind.append(StaleComposition(path.name, built_from, current))
    return behind


def _is_ours(root: Path, path: Path) -> bool:
    """True when compose may write or remove ``path``: not at or under a link, and missing or compose's own."""
    seen = managed_paths.inspect(root, path)
    if seen.kind != "file":
        return seen.kind == "absent"  # a link, a folder, or a file that cannot be read: never compose's
    try:
        return is_generated(seen.data.decode("utf-8"))
    except UnicodeError:
        return False


def _refusal(root: Path, path: Path, handwritten: str) -> str:
    """Why compose will not write or remove ``path``: a link on the way, else ``handwritten``."""
    rel = path.relative_to(root).as_posix()
    link = managed_paths.inspect(root, path).link
    if link is not None:
        return (f"{rel}: 在链接 {link.relative_to(root).as_posix() or '.'} 处或其下（用户自己的安排），"
                "compose 不写也不删")
    return f"{rel}: {handwritten}"


def declared_name(path: Path) -> str | None:
    """The name a hand-written agent file declares (Markdown frontmatter or Codex TOML)."""
    if path.suffix == ".toml":
        try:
            name = tomllib.loads(read_text(path)).get("name")
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            return None
        return name if isinstance(name, str) else path.stem
    return (parse_template(path) or {}).get("name")


def load_templates(templates_dir: Path) -> tuple[dict[str, TemplateSource], SlotRegistry]:
    """Every template source under ``templates_dir`` keyed by name, plus its slot registry."""
    if not templates_dir.is_dir():
        raise ComposeError([f"{templates_dir}: 模板源目录不存在"])
    problems: list[str] = []
    sources: dict[str, TemplateSource] = {}
    for path in sorted(templates_dir.glob("*.md")):
        try:
            sources[path.stem] = parse_template_source(read_text(path),
                                                       origin=f"{templates_dir.name}/{path.name}",
                                                       expected_name=path.stem)
        except ComposeError as exc:
            problems.extend(exc.problems)
    if not sources and not problems:
        problems.append(f"{templates_dir}: 没有模板源")
    if problems:
        raise ComposeError(problems)
    return sources, load_slot_registry(templates_dir / SLOT_REGISTRY_FILE)


def _apply_renames(text: str, template: str, registry: SlotRegistry) -> str | None:
    """The fill text with aliased ``## old`` headings renamed, or None when nothing is aliased.

    Runs on a fill parse_fill has accepted, so there are no structural problems to report.
    """
    lines = text.splitlines(keepends=True)
    changed = False
    for index, heading in heading_lines([line.rstrip("\n") for line in lines]):
        title = heading.group(2) or ""
        renamed = registry.renamed_to(template, title) if len(heading.group(1)) == 2 else None
        if renamed:
            lines[index] = f"## {renamed}\n"
            changed = True
    return "".join(lines) if changed else None


def _plan_fill(plan: ProjectPlan, path: Path, sources: Mapping[str, TemplateSource],
               registry: SlotRegistry, apply_renames: bool) -> None:
    """Add one fill's composed output (and, on request, its renamed headings) to ``plan``."""
    rel = path.relative_to(plan.root).as_posix()
    raw = read_text(path)
    text = normalize_newlines(raw)
    fill = parse_fill(text, origin=rel)
    if fill.template != path.stem:
        raise ComposeError([f"{rel}: 文件名须与 template（`{fill.template}`）一致"])
    if fill.template not in sources:
        raise ComposeError([f"{rel}: 没有模板 `{fill.template}`（有：{', '.join(sources)}）"])
    renamed = _apply_renames(text, fill.template, registry) if apply_renames else None
    if renamed is not None:
        plan.renames[path] = (raw, renamed.replace("\n", "\r\n") if "\r\n" in raw else renamed)
        fill = parse_fill(renamed, origin=rel)
    renderers = [(AGENTS_DIR / f"{fill.template}.md", compose)]
    if plan.codex:
        renderers.append((CODEX_AGENTS_DIR / f"{fill.template}.toml", compose_codex))
    for relative, render in renderers:
        target = plan.root / relative
        if not _is_ours(plan.root, target):
            handwritten = "是手写文件，compose 不覆盖（要改用填充文件，先把它移走）"
            raise ComposeError([_refusal(plan.root, target, handwritten)])
        plan.outputs[target] = _in_newlines_of(
            target, render(sources[fill.template], fill, registry=registry, fill_path=rel))


def plan_project(root: Path, templates_dir: Path, *, apply_renames: bool = False,
                 codex: bool | None = None) -> ProjectPlan:
    """Work out what compose writes in project ``root``; raise ``ComposeError`` on any problem.

    ``codex`` adds the Codex role files under ``.codex/agents``; None (the default)
    means: when the project has a ``.codex`` folder.
    """
    sources, registry = load_templates(templates_dir)
    plan = ProjectPlan(root, codex=(root / CODEX_DIR).is_dir() if codex is None else codex)
    problems: list[str] = []
    fill_dir = root / FILL_DIR
    for path in sorted(fill_dir.glob("*.md")) if fill_dir.is_dir() else []:
        try:
            _plan_fill(plan, path, sources, registry, apply_renames)
        except ComposeError as exc:
            problems.extend(exc.problems)
        except (OSError, UnicodeError) as exc:
            problems.append(f"{path.relative_to(root).as_posix()}: 读不了（{exc}）")
    composed = {path.stem for path in plan.outputs}
    for folder, pattern in ((root / AGENTS_DIR, "*.md"), (root / CODEX_AGENTS_DIR, "*.toml")):
        if managed_paths.inspect(root, folder).kind == "linked":
            continue  # the user's arrangement: never cleaned (an output planned there was refused above)
        for existing in sorted(folder.rglob(pattern)) if folder.is_dir() else []:
            if _is_ours(root, existing):
                if existing.parent == folder and existing not in plan.outputs:
                    plan.orphans.append(existing)
                continue
            name = declared_name(existing)
            if name in composed:
                problems.append(f"{existing.relative_to(root).as_posix()}: 手写文件的 name `{name}` 与合成版同名，"
                                "两份只有一份生效")
    if problems:
        raise ComposeError(problems)
    return plan


def drift(plan: ProjectPlan) -> list[str]:
    """Differences between the project's files and the plan, one line each (empty = up to date)."""
    out: list[str] = []
    for target, text in plan.outputs.items():
        rel = target.relative_to(plan.root).as_posix()
        if not target.exists():
            out.append(f"{rel}: 缺少（要合成）")
        elif target.read_bytes() != text.encode("utf-8"):
            out.append(f"{rel}: 与合成结果不同（手改过，或模板源、填充文件变了没重新合成）")
    out += [f"{p.relative_to(plan.root).as_posix()}: 填充文件已删，合成版还在" for p in plan.orphans]
    return out


def _claim(plan: ProjectPlan, *paths: Path) -> None:
    """Refuse unless compose may still write or remove every one of ``paths``."""
    taken = [_refusal(plan.root, p, "规划之后成了手写文件，compose 不覆盖也不删除")
             for p in paths if not _is_ours(plan.root, p)]
    if taken:
        raise ComposeError(taken)


def write_project_plan(plan: ProjectPlan) -> list[str]:
    """Write the plan: renamed fills, changed outputs, removed orphans. Returns one line per action.

    Ownership is checked for every target and orphan before anything is written,
    then again for each file immediately before it is written or removed: a file
    that became hand-written meanwhile stops the run and is left as it is. Every
    write and delete goes through ``managed_paths`` with the project as its root,
    so nothing lands at or under a link even if one appears in between.
    """
    _claim(plan, *plan.outputs, *plan.orphans)
    actions: list[str] = []
    try:
        for path, (planned_from, renamed) in plan.renames.items():
            if read_text(path) != planned_from:
                raise ComposeError([f"{path.relative_to(plan.root).as_posix()}: 规划之后被改过，不改它的槽位标题"])
            managed_paths.write_bytes(plan.root, path, renamed.encode("utf-8"))
            actions.append(f"改槽位标题 {path.relative_to(plan.root).as_posix()}")
        for target, text in plan.outputs.items():
            data = text.encode("utf-8")
            if target.exists() and target.read_bytes() == data:
                continue
            _claim(plan, target)
            managed_paths.write_bytes(plan.root, target, data)
            actions.append(f"写入 {target.relative_to(plan.root).as_posix()}")
        for orphan in plan.orphans:
            _claim(plan, orphan)
            managed_paths.unlink(plan.root, orphan)
            actions.append(f"删除 {orphan.relative_to(plan.root).as_posix()}（填充文件已删）")
    except managed_paths.LinkedPathError as exc:
        raise ComposeError([_refusal(plan.root, exc.target, "")]) from None
    return actions
