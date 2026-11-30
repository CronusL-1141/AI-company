"""Frontmatter of agent definition files: split by lines, parsed strictly.

One reading of where an agent's metadata ends, shared by the template catalogue
(``agent_template_registry``) and composition (``agent_compose``). The fences are
lines that are exactly ``---``; a ``---`` inside a value (a description, a
project's brief) is text, not the end of the metadata. A key written twice is an
error: a YAML reader keeps one of the two, and which one CC keeps is not ours to
guess.
"""

from __future__ import annotations

from collections.abc import Hashable

import yaml

FENCE = "---"


class FrontmatterError(ValueError):
    """The text has no well-formed frontmatter; the message says why."""


def split_lines(text: str) -> list[str]:
    """Lines without their terminators: ``\\n`` and ``\\r\\n`` only, never the other Unicode breaks."""
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def split(text: str) -> tuple[list[str], list[str]]:
    """(frontmatter lines, body lines) around the first two lines that are exactly ``---``."""
    lines = split_lines(text)
    if not lines or lines[0] != FENCE:
        raise FrontmatterError("须以 --- 行开头的 frontmatter 开始")
    try:
        end = lines.index(FENCE, 1)
    except ValueError:
        raise FrontmatterError("frontmatter 没有闭合的 --- 行") from None
    return lines[1:end], lines[end + 1:]


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses a mapping key written twice, or a key that is a list or mapping."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        seen: set = set()
        for key_node, _value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, Hashable):
                raise yaml.constructor.ConstructorError(
                    None, None, "键不能是列表或映射", key_node.start_mark)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"重复的键 `{key}`", key_node.start_mark)
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def load(lines: list[str] | tuple[str, ...]) -> dict:
    """The frontmatter lines as a mapping; raise ``FrontmatterError`` for bad YAML or a repeated key."""
    try:
        meta = yaml.load("\n".join(lines), Loader=_StrictLoader)  # noqa: S506 - SafeLoader subclass
    except (yaml.YAMLError, TypeError, ValueError) as exc:
        raise FrontmatterError(f"frontmatter 不是合法 YAML（{exc}）") from None
    if not isinstance(meta, dict):
        raise FrontmatterError("frontmatter 须是键值表")
    return meta


def parse(text: str) -> tuple[dict, list[str]]:
    """(metadata, body lines) of an agent definition."""
    frontmatter, body = split(text)
    return load(frontmatter), body
