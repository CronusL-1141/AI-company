#!/usr/bin/env python3
"""I44: the REST interface and its contract move together.

Clients of other installations talk to this service (docs/shared-local-service-design.md
4.6): hook copies, MCP servers and the CLI declare the interface contract they speak,
and the service refuses a client outside its window (aiteam.api.contract). That only
protects anyone if the contract is raised when the interface changes in a way clients
of an older generation cannot handle. This check keeps the shape of the REST interface
in scripts/api_contract.json beside the window it was recorded at, and compares:

  * nothing changed: in step.
  * only additions (a new route; a new optional parameter or request field; a new
    response field; a new enum value; a relaxed request requirement): record the shape.
    When new clients will rely on the additions, raise API_CONTRACT as well, so a
    service of the older generation refuses them clearly instead of answering 404.
  * a breaking change (a route, parameter or field removed or retyped; a request field
    newly required; a response field no longer always there): raise API_CONTRACT
    (hook_core, three copies) first; recording is refused until it is raised. When
    clients of the recorded generation still use what changed, raise
    OLDEST_CLIENT_CONTRACT (aiteam.api.contract) too, so they are told to update.
  * the control plane (aiteam.api.contract.CONTROL_PLANE_PATHS: health, shutdown) is
    answered to every generation: a breaking change there is refused whatever the
    window says.
  * the window moved alone: record it. A window may only go up, and its oldest client
    generation may not pass the current one.

The shape is what the routes declare: FastAPI's OpenAPI of aiteam.api.routes.api_router,
reduced to facts: an operation, each parameter, each request body and 2xx response
field, models resolved (a union's members merged, a member that is a union itself
among them), titles and descriptions left out. A body or answer records the media types
it comes in, and the fields of each media type apart (``in body(application/json).title``):
a client sends or reads one of them. A map records its values as ``.*``, whatever they
may be. A route that
builds a plain dict declares, with aiteam.api.contract.declared_answer, the fields
clients of other installations read (health, shutdown, the hook receipt); what it
declares is all that is seen of its answer. Routes defined in create_app (the HTTP MCP
readiness answer) are not seen.

Judged for a client built against the recorded shape: a request it sends must still be
taken (in), an answer it reads must still match (out). A constraint added to a request
value, or dropped from an answer value, is breaking. New enum values in an answer count
as additions, as clients pass values through, except in a field marked
aiteam.types.CLOSED_VALUES: OS's own clients recognize those one value at a time. When a
change cannot be judged (which member of a union moved its bound cannot be told), it is
judged breaking and says so.

Usage: python3 scripts/check_api_contract.py [--record REASON]
Exit: 0 = in step (or recorded), 1 = out of step.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
RECORD = ROOT / "scripts" / "api_contract.json"

# The package of this tree, not wherever it is installed.
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
from aiteam.types import CLOSED_VALUES_KEY  # noqa: E402 - after the path is set

_METHODS = ("get", "put", "post", "delete", "patch", "head", "options")
# Schema keywords a fact keeps as they are; any change to one is a change of the field.
_LEAF_KEYS = ("type", "format", "default", "pattern", "minimum", "maximum", "exclusiveMinimum",
              "exclusiveMaximum", "minLength", "maxLength", "minItems", "maxItems", "multipleOf")
# Bounds, True for an upper one: raising it (lowering a lower one) takes more requests.
_BOUNDS = {"maximum": True, "exclusiveMaximum": True, "maxLength": True, "maxItems": True,
           "minimum": False, "exclusiveMinimum": False, "minLength": False, "minItems": False}
_SHOWN = 25  # changes listed one by one
# The last step of a fact's place: a field, an array's items or a media type's schema.
_PARENT = re.compile(r"(?:\.[^.\[()]*|\[\d*\]|\([^()]*\))$")
# The place of a body's or an answer's schema in one media type: body(application/json).
_MEDIA_SCHEMA = re.compile(r"[^.\[()]+\([^()]*\)")


# ---------------------------------------------------------------- the shape


def interface_shape(openapi: dict) -> dict[str, dict]:
    """The facts of an OpenAPI document, keyed ``"<METHOD> <path>"`` for an operation and
    ``"<METHOD> <path> <in|out> <where>"`` for what it takes and answers: ``in query:limit``,
    ``in body(application/json).title``, ``out 200(application/json).items[].id`` (``(…)`` a
    media type's schema, ``[]`` an array's items, ``.*`` a map's values)."""
    components = openapi.get("components", {}).get("schemas", {})
    facts: dict[str, dict] = {}
    for path, item in openapi.get("paths", {}).items():
        for method, operation in item.items():
            if method not in _METHODS:
                continue
            route = f"{method.upper()} {path}"
            facts[route] = {}
            for parameter in operation.get("parameters", []):
                _walk(parameter.get("schema", {}), f"{route} in {parameter['in']}:{parameter['name']}",
                      bool(parameter.get("required")), facts, components, ())
            body = operation.get("requestBody")
            if body is not None:
                _walk_content(body, f"{route} in body", bool(body.get("required")), facts, components)
            for status, response in operation.get("responses", {}).items():
                if status.startswith("2"):
                    _walk_content(response, f"{route} out {status}", True, facts, components)
    return facts


def _walk_content(part: dict, at: str, required: bool, facts: dict, components: dict) -> None:
    """A request body or an answer: the media types it comes in, on its own fact, and the
    schema of each apart, as a client sends or reads the body in one of them."""
    content = part.get("content") or {}
    media = sorted(name for name, entry in content.items() if "schema" in entry)
    if not media:
        return
    facts[at] = {"required": required, "media": media}
    for name in media:
        _walk(content[name]["schema"], f"{at}({name})", required, facts, components, ())


def _resolve(schema: dict, components: dict) -> tuple[dict, str | None]:
    """*schema* with a ``$ref`` (or a lone ``allOf`` member) replaced by its target, the
    referring schema's own keywords (a default) kept over it; and the component's name."""
    name = None
    while True:
        if "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[-1]
            target = components.get(name, {})
        elif len(schema.get("allOf", ())) == 1:
            target = schema["allOf"][0]
        else:
            return schema, name
        outer = {key: value for key, value in schema.items() if key not in ("$ref", "allOf")}
        schema = {**target, **outer}


def _walk(schema: dict, at: str, required: bool, facts: dict, components: dict, stack: tuple[str, ...]) -> None:
    schema, name = _resolve(schema, components)
    if name is not None and name in stack:
        facts[at] = {"required": required, "recursive": name}
        return
    stack = (*stack, name) if name is not None else stack
    if schema.get("anyOf") or schema.get("oneOf"):
        _walk_union(schema, at, required, facts, components, stack)
        return
    facts[at] = _fact(schema, required)
    required_fields = set(schema.get("required", ()))
    for field, inner in schema.get("properties", {}).items():
        _walk(inner, f"{at}.{field}", field in required_fields, facts, components, stack)
    extra = schema.get("additionalProperties")
    if extra is True or isinstance(extra, dict):  # a map: its values, any when untyped
        _walk(extra if isinstance(extra, dict) else {}, f"{at}.*", False, facts, components, stack)
    if isinstance(schema.get("items"), dict):
        _walk(schema["items"], f"{at}[]", True, facts, components, stack)
    for index, inner in enumerate(schema.get("prefixItems", ())):
        _walk(inner, f"{at}[{index}]", True, facts, components, stack)


def _fact(schema: dict, required: bool) -> dict:
    """What one resolved schema says of its own value."""
    fact: dict = {"required": required}
    for key in _LEAF_KEYS:
        if key in schema:
            fact[key] = schema[key]
    if "enum" in schema or "const" in schema:  # a one-value Literal is written as const
        fact["enum"] = sorted(schema.get("enum", [schema.get("const")]), key=json.dumps)
    if schema.get("additionalProperties") is False:
        fact["closed"] = True
    if schema.get(CLOSED_VALUES_KEY):
        fact["closed_values"] = True
    return fact


def _walk_union(schema: dict, at: str, required: bool, facts: dict, components: dict,
                stack: tuple[str, ...]) -> None:
    """A union: its members walked one by one and merged; a null member makes it nullable."""
    members = schema.get("anyOf") or schema.get("oneOf")
    own = {key: value for key, value in schema.items() if key not in ("anyOf", "oneOf")}
    others = [member for member in members if _resolve(member, components)[0].get("type") != "null"]
    branches = []
    for member in others:
        branch: dict = {}
        _walk({**member, **own}, at, required, branch, components, stack)
        branches.append(branch)
    facts.update(_merged(branches) if branches else {at: {"required": required}})
    if len(others) < len(members):
        facts[at]["nullable"] = True


def _merged(branches: list[dict]) -> dict:
    """The members of a union as one set of facts: a field any member has is there,
    required when every member requires it; a keyword the members having the field
    disagree on holds all their values (one_of; a member that is a union itself adds
    its own, so one_of never nests); an enum is the union of theirs."""
    merged = {}
    for key in sorted({key for branch in branches for key in branch}):
        present = [branch[key] for branch in branches if key in branch]
        fact: dict = {"required": len(present) == len(branches) and all(value["required"] for value in present)}
        for attribute in sorted({attribute for value in present for attribute in value} - {"required", "enum"}):
            seen = sorted({member for value in present for member in _member_set(value.get(attribute))})
            fact[attribute] = json.loads(seen[0]) if len(seen) == 1 else {"one_of": [json.loads(v) for v in seen]}
        if all("enum" in value for value in present):
            fact["enum"] = sorted({json.dumps(v): v for value in present for v in value["enum"]}.values(),
                                  key=json.dumps)
        merged[key] = fact
    return merged


def current_shape() -> dict[str, dict]:
    from fastapi.openapi.utils import get_openapi

    from aiteam.api.routes import api_router

    return interface_shape(get_openapi(title="AI Team OS", version="contract", routes=api_router.routes))


# ---------------------------------------------------------------- comparing


class Change(NamedTuple):
    key: str
    breaking: bool
    why: str

    @property
    def path(self) -> str:
        return self.key.split(" ")[1]

    def line(self) -> str:
        return f"{'不兼容' if self.breaking else '新增'}  {self.key}：{self.why}"


def _parts(key: str) -> tuple[str, str, str]:
    """(route, direction, where) of a fact's key; the last two empty for an operation."""
    method, path, *rest = key.split(" ", 3)
    return (f"{method} {path}", *(rest if rest else ("", "")))


def _parent(key: str) -> str | None:
    """The fact *key* belongs to: a field's object, a parameter's or body's operation."""
    route, direction, where = _parts(key)
    if not direction:
        return None
    stripped = _PARENT.sub("", where)
    return f"{route} {direction} {stripped}" if stripped and stripped != where else route


def compare(before: dict[str, dict], after: dict[str, dict]) -> list[Change]:
    """What changed from *before* to *after*, each change judged for clients that were
    built against *before*: what they send must still be taken, what they read still sent."""
    removed, added = before.keys() - after.keys(), after.keys() - before.keys()
    changes = [Change(key, True, "删了") for key in sorted(removed) if not _told_elsewhere(key, removed)]
    for key in sorted(added):
        if _told_elsewhere(key, added):
            continue
        if _parts(key)[1] == "in" and after[key].get("required"):
            changes.append(Change(key, True, "新增必填，旧客户端不会带它"))
        else:
            changes.append(Change(key, False, "新增"))
    for key in sorted(before.keys() & after.keys()):
        if before[key] != after[key]:
            changes.append(_changed(key, before[key], after[key]))
    return changes


def _told_elsewhere(key: str, gone_or_new: set[str]) -> bool:
    """A fact that came or went with the one it belongs to, or the schema of a media type
    that came or went: its body's or answer's media types (_media) tell that change."""
    return _parent(key) in gone_or_new or _MEDIA_SCHEMA.fullmatch(_parts(key)[2]) is not None


def _changed(key: str, before: dict, after: dict) -> Change:
    """A fact in both shapes that differs: breaking when an older client's request may no
    longer be taken (in) or an answer it reads may no longer match (out)."""
    incoming = _parts(key)[1] == "in"
    reasons, breaking = [], False
    for attribute in sorted(before.keys() | after.keys()):
        old, new = before.get(attribute), after.get(attribute)
        if old == new:
            continue
        judge = _JUDGES.get(attribute, _constraint)
        narrowed, reason = judge(_Diff(attribute, old, new, incoming, before, after))
        reasons.append(reason)
        breaking = breaking or narrowed
    return Change(key, breaking, "，".join(reasons))


class _Diff(NamedTuple):
    """One attribute of a fact, changed; *incoming* for what a client sends."""

    attribute: str
    old: object
    new: object
    incoming: bool
    before: dict
    after: dict

    def shown(self, label: str = "") -> str:
        return f"{label or self.attribute} {_shown(self.old)} → {_shown(self.new)}"


# Each judge answers (narrowed, reason): narrowed when the change can fail an older client.


def _required(diff: _Diff) -> tuple[bool, str]:
    return (bool(diff.new) if diff.incoming else bool(diff.old)), ("改成必填" if diff.new else "改成可缺")


def _nullable(diff: _Diff) -> tuple[bool, str]:
    return (bool(diff.old) if diff.incoming else bool(diff.new)), ("可以为空" if diff.new else "不再可以为空")


def _closed(diff: _Diff) -> tuple[bool, str]:
    return diff.incoming and bool(diff.new), ("不再接受未声明的字段" if diff.new else "接受未声明的字段")


def _closed_values(diff: _Diff) -> tuple[bool, str]:
    return False, ("标为客户端逐值识别" if diff.new else "不再标为客户端逐值识别")


def _enum(diff: _Diff) -> tuple[bool, str]:
    """A request loses by fewer values; an answer breaks by more only where OS's own
    clients recognize each value (CLOSED_VALUES), as the others pass values through."""
    old = None if diff.old is None else _values(diff.old)
    new = None if diff.new is None else _values(diff.new)
    if diff.incoming:
        narrowed = new is not None and (old is None or not old <= new)
    else:
        closed = bool(diff.before.get("closed_values") or diff.after.get("closed_values"))
        narrowed = closed and old is not None and (new is None or not new <= old)
    return narrowed, diff.shown("取值")


def _default(diff: _Diff) -> tuple[bool, str]:
    # What a request that leaves the field out gets; clients that had to send it never did.
    return diff.incoming and not diff.before["required"], diff.shown("默认值")


def _media(diff: _Diff) -> tuple[bool, str]:
    """A request must still be taken in each media type it was; an answer may come only
    in media types it came in."""
    old, new = set(diff.old or ()), set(diff.new or ())
    return bool(old - new if diff.incoming else new - old), diff.shown("媒体类型")


def _bound(diff: _Diff) -> tuple[bool, str]:
    """Raising an upper bound (lowering a lower one) takes more requests and may answer
    more. A union's bounds are merged (one_of); the one member's bound that moved is
    compared, and when that member cannot be told the change is judged breaking."""
    pair = _moved_bound(diff.old, diff.new)
    if pair is None:
        return True, diff.shown() + ("（联合类型里这项约束的新旧值配不成一对：不止一个成员变了，或变的成员与别的成员"
                                     "取值相同，判断不了旧客户端还能否照用，按不兼容处理）")
    old, new = pair
    upper = _BOUNDS[diff.attribute]
    widened = new is None or (old is not None and (new >= old if upper else new <= old))
    return (not widened if diff.incoming else widened), diff.shown()


def _moved_bound(old: object, new: object) -> tuple[object, object] | None:
    """(old, new) of the one bound that changed; None when that cannot be told: more than
    one value went or came, or one went (came) without another coming (going) in its place."""
    before, after = _member_set(old), _member_set(new)
    gone, came = before - after, after - before
    if len(gone) != 1 or len(came) != 1:
        return None
    return json.loads(gone.pop()), json.loads(came.pop())


def _member_set(value: object) -> set[str]:
    """The values (JSON-encoded) a union's members hold for one keyword: merged as one_of,
    a member that is a union itself counting with its own members; else the value."""
    if isinstance(value, dict) and "one_of" in value:
        return {member for inner in value["one_of"] for member in _member_set(inner)}
    return {json.dumps(value, sort_keys=True)}


def _constraint(diff: _Diff) -> tuple[bool, str]:
    """type, format, pattern and the like: adding one takes fewer requests, dropping one
    may answer what a client never saw; changing one does both."""
    if diff.old is None:
        return diff.incoming, diff.shown()
    if diff.new is None:
        return not diff.incoming, diff.shown()
    return True, diff.shown()


_JUDGES: dict[str, Callable[[_Diff], tuple[bool, str]]] = {
    "required": _required, "nullable": _nullable, "closed": _closed, "closed_values": _closed_values,
    "enum": _enum, "default": _default, "media": _media, **dict.fromkeys(_BOUNDS, _bound),
}


def _values(enum: list) -> set[str]:
    return {json.dumps(value) for value in enum}


def _shown(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= 80 else text[:77] + "..."


# ---------------------------------------------------------------- the verdict


def blockers(record: dict, changes: list[Change], window: dict, control_plane: frozenset[str]) -> list[str]:
    """What forbids recording the current shape at *window*; empty when it may be recorded."""
    recorded = record.get("contract", {})
    found = []
    if window["oldest_client"] > window["current"]:
        found.append(f"OLDEST_CLIENT_CONTRACT {window['oldest_client']} 大于 API_CONTRACT "
                     f"{window['current']}：窗口倒置")
    if window["current"] < recorded.get("current", 0) or window["oldest_client"] < recorded.get("oldest_client", 0):
        found.append(f"接口代号窗口只能抬不能降：记录里是 {recorded}，现在是 {window}")
    breaking = [change for change in changes if change.breaking]
    control = [change for change in breaking if change.path in control_plane]
    if control:
        found.append("控制面（" + "、".join(sorted(control_plane)) + "）对每一代客户端都要答，不能做不兼容改动；"
                     "抬代号也不行，把改动撤回或改成新增：\n" + _listed(control))
    elsewhere = [change for change in breaking if change not in control]
    if elsewhere and window["current"] <= recorded.get("current", 0):
        found.append(f"接口有不兼容改动，API_CONTRACT 仍是 {window['current']}：先把 hook_core.py（三份）里的 "
                     "API_CONTRACT 加一；记录时这一代的客户端还在用改动处的话，同时抬 aiteam/api/contract.py 的 "
                     "OLDEST_CLIENT_CONTRACT，让它们被明确告知更新：\n"
                     + _listed(elsewhere))
    return found


def _listed(changes: list[Change]) -> str:
    lines = [f"     {change.line()}" for change in changes[:_SHOWN]]
    if len(changes) > _SHOWN:
        lines.append(f"     …另有 {len(changes) - _SHOWN} 处")
    return "\n".join(lines)


def _window() -> tuple[dict, frozenset[str]]:
    from aiteam.api.contract import CONTRACT_WINDOW, CONTROL_PLANE_PATHS

    return CONTRACT_WINDOW.model_dump(), CONTROL_PLANE_PATHS


def write_record(path: Path, shape: dict[str, dict], window: dict, reason: str) -> None:
    """One fact per line, so a change of the interface reads as a change of a few lines."""
    lines = [json.dumps(key, ensure_ascii=False) + ": " + json.dumps(shape[key], ensure_ascii=False, sort_keys=True)
             for key in sorted(shape)]
    path.write_text("{\n" + f'"contract": {json.dumps(window, sort_keys=True)},\n'
                    + f'"reason": {json.dumps(reason, ensure_ascii=False)},\n'
                    + '"routes": {\n' + ",\n".join(lines) + "\n}\n}\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--record", metavar="REASON", help="record the current shape and window, with why")
    args = parser.parse_args()
    try:
        record = json.loads(RECORD.read_text(encoding="utf-8"))
    except FileNotFoundError:
        record = {"contract": {}, "routes": {}}
    except ValueError as exc:
        print(f"❌ 读不了 {RECORD.relative_to(ROOT)}：{exc}")
        return 1
    shape, (window, control_plane) = current_shape(), _window()
    changes = compare(record.get("routes", {}), shape)
    problems = blockers(record, changes, window, control_plane)
    if problems:
        print("\n".join(f"❌ {problem}" for problem in problems))
        return 1
    if args.record:
        write_record(RECORD, shape, window, args.record)
        print(f"已记录：接口第 {window['current']} 代（最低接受第 {window['oldest_client']} 代），{len(shape)} 项")
        return 0
    if changes or window != record.get("contract"):
        print(f"❌ 接口或代号窗口与记录不一致（记录 {record.get('contract')}，现在 {window}），{len(changes)} 处改动：")
        if changes:
            print(_listed(changes))
        if window == record.get("contract"):
            print("   都是新增，旧客户端照用。新客户端要依赖这些新增的话，"
                  "另把 API_CONTRACT 加一，让旧服务明确拒绝它们。")
        print('   记录：python3 scripts/check_api_contract.py --record "<理由>"')
        return 1
    print(f"接口第 {window['current']} 代（最低接受第 {window['oldest_client']} 代），{len(shape)} 项与记录一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
