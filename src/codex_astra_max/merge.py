"""Merge the profile and the managed instructions into existing UTF-8 files."""

from __future__ import annotations

import codecs
import re
import tomllib
from datetime import datetime, time
from typing import Any

import tomlkit
from tomlkit.exceptions import InvalidStringError, TOMLKitError
from tomlkit.items import AoT, Comment, InlineTable, SingleKey, String, Table
from tomlkit.toml_document import TOMLDocument

_BEGIN = "<!-- codex-quality-defaults-v1:begin -->"
_END = "<!-- codex-quality-defaults-v1:end -->"
_DAMAGED_MARKER = re.compile(
    r"<!--[ \t]*codex-quality-defaults-v1\b|\bcodex-quality-defaults-v1:(?:begin|end)[ \t]*-->"
)
_FENCE = re.compile(r"^( {0,3})((?:[-+*]|\d{1,9}[.)])[ \t]+)?(`{3,}|~{3,})(.*)$")
_EOL = re.compile(r"\r\n|\n|\r")
_THREAD_LIMIT = "max_concurrent_threads_per_session"
_LEGACY_LIMIT = "max_threads"
_Path = tuple[str, ...]
_Edit = tuple[_Path, Any]


def _decode(original: bytes | None) -> tuple[bytes, str]:
    data = original or b""
    bom = codecs.BOM_UTF8 if data.startswith(codecs.BOM_UTF8) else b""
    return bom, data[len(bom) :].decode("utf-8")


def _same(left: Any, right: Any) -> bool:
    """Compare TOML values with their types, including nested arrays and tables."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    if isinstance(left, float):
        return left.hex() == right.hex()  # Includes NaN and signed zero.
    if isinstance(left, (datetime, time)):
        return left.isoformat() == right.isoformat()
    return left == right


def _plan(current: dict, defaults: dict, prefix: _Path, edits: list[_Edit]) -> dict:
    expected = current.copy()
    for key, target in defaults.items():
        path = (*prefix, key)
        if key in current:
            old = current[key]
            if isinstance(target, dict) and isinstance(old, dict):
                expected[key] = _plan(old, target, path, edits)
                continue
            if any(isinstance(old, kind) != isinstance(target, kind) for kind in (dict, list)):
                name = tomlkit.key(path).as_string()
                raise ValueError(f"Incompatible TOML structure at {name}")
            if _same(old, target):
                continue
        edits.append((path, target))
        expected[key] = target
    return expected


def _plan_legacy_limit(current: dict, defaults: dict) -> str | None:
    target = defaults.get("agents")
    if not isinstance(target, dict) or _THREAD_LIMIT not in target:
        return None
    if _LEGACY_LIMIT in target:
        raise ValueError("Template specifies both spellings of the agent thread limit")
    agents = current.get("agents")
    if not isinstance(agents, dict) or _LEGACY_LIMIT not in agents:
        return None
    legacy = agents.pop(_LEGACY_LIMIT)
    if _THREAD_LIMIT not in agents:
        agents[_THREAD_LIMIT] = legacy
        return "rename"
    if not _same(agents[_THREAD_LIMIT], legacy):
        raise ValueError(f"Conflicting values for agents.{_LEGACY_LIMIT} and agents.{_THREAD_LIMIT}")
    return "deduplicate"


def _migrate_limit(document: TOMLDocument, action: str) -> TOMLDocument:
    for name, table in document.body:
        if name is None or name.key != "agents" or not isinstance(table, (InlineTable, Table)):
            continue
        members = table.value.body
        for index, (key, value) in enumerate(members):
            if not isinstance(key, SingleKey) or key.key != _LEGACY_LIMIT:
                continue
            if action == "rename":
                spelling = key.as_string()
                token = key.delimiter + _THREAD_LIMIT + key.delimiter
                spelling = spelling.replace(spelling.strip(" \t"), token, 1)
                members[index] = SingleKey(_THREAD_LIMIT, key.t, key.sep, spelling), value
            elif value.trivia.comment:
                members[index] = None, Comment(value.trivia.copy())
            else:
                del members[index]
            # Rebuild the lookup indexes after editing this one key's syntax token.
            return tomlkit.parse(document.as_string())
    raise ValueError(f"Unable to locate the legacy setting agents.{_LEGACY_LIMIT}")


def _inline_item(value: Any):
    # In an expression, mappings and lists of mappings need inline TOML syntax.
    holder = tomlkit.inline_table()
    holder["v"] = value
    return holder.value.item("v")


def _replace(table, key: str, value: Any) -> None:
    old = table[key]
    if isinstance(old, String) and isinstance(value, str):
        spelling = old.as_string()
        multiline = spelling.startswith(("'''", '"""')) and not value.startswith(("\n", "\r"))
        try:
            value = tomlkit.string(value, literal=spelling.startswith("'"), multiline=multiline)
        except InvalidStringError:
            value = tomlkit.string(value)
    elif isinstance(value, list) and not isinstance(old, AoT):
        value = _inline_item(value)
    table[key] = value


def _set_inline(owner, key: str, path: _Path, value: Any) -> None:
    literal = parent = owner[key]
    suffix = path
    for index, part in enumerate(path[:-1]):
        child = parent[part]
        if isinstance(child, InlineTable):
            owner, key, literal = parent, part, child
            suffix = path[index + 1 :]
        parent = child
    if path[-1] in parent:
        _replace(parent, path[-1], value)
        return

    # An inline table is closed to outside declarations. Add the expression inside
    # its own braces, including a dotted key if part of the path is implicit.
    body = literal.as_string()[:-1]
    content = body.rstrip(" \t")
    padding = body[len(content) :]
    separator = ", " if literal else padding
    entry = tomlkit.key(suffix).as_string() + " = " + _inline_item(value).as_string()
    owner[key] = tomlkit.parse("v = " + content + separator + entry + padding + "}")["v"]


def _placement(fragment: tuple[bool, TOMLDocument | Table]) -> int:
    dotted, table = fragment
    if isinstance(table, TOMLDocument) or not table.is_super_table():
        return 0
    return 1 if dotted else 2


def _set_value(document: TOMLDocument, path: _Path, value: Any) -> None:
    # One logical table can have several physical declarations, e.g. [a.b]
    # followed later by [a]. Put new settings inside the appropriate declaration.
    fragments = [(False, document)]
    for index, part in enumerate(path[:-1]):
        children = []
        for _, parent in fragments:
            body = parent.body if isinstance(parent, TOMLDocument) else parent.value.body
            for key, item in body:
                if key is None or key.key != part:
                    continue
                if isinstance(item, InlineTable):
                    _set_inline(parent, part, path[index + 1 :], value)
                    return
                if isinstance(item, Table):
                    children.append((key.is_dotted(), item))
        if not children:
            raise ValueError(f"Unable to locate TOML table {tomlkit.key(path[:index + 1]).as_string()}")
        fragments = children

    key = path[-1]
    for _, parent in fragments:
        if key in parent:
            _replace(parent, key, value)
            return
    dotted, parent = min(fragments, key=_placement)
    # A new section header here could capture root keys following a dotted key.
    parent[key] = _inline_item(value) if dotted else value


def merge_config(original: bytes | None, template: str) -> bytes:
    """Return the merged config, migrating the managed agents.max_threads alias.

    Equal dual declarations collapse to the canonical setting. Conflicting
    declarations or incompatible structural edits raise ValueError.
    """
    bom, text = _decode(original)
    template = template.removeprefix("\ufeff")
    defaults = tomllib.loads(template)
    current = tomllib.loads(text)
    legacy_action = _plan_legacy_limit(current, defaults)
    if original is None:
        return template.encode("utf-8")
    edits: list[_Edit] = []
    expected = _plan(current, defaults, (), edits)
    if not edits and legacy_action is None:
        return original
    if not text:
        return bom + template.encode("utf-8")

    # A dotted assignment at EOF has no separator for a newly appended root key.
    # Give the editor a complete last line, then restore the file's EOF style.
    terminated = text.endswith("\n")
    try:
        document = tomlkit.parse(text if terminated else text + "\n")
        if legacy_action is not None:
            document = _migrate_limit(document, legacy_action)
        for path, value in edits:
            _set_value(document, path, value)
        rendered = document.as_string()
    except TOMLKitError as error:
        raise ValueError("Could not edit this TOML configuration safely") from error
    if "\r\n" in text and re.search(r"(?<!\r)\n", text) is None:
        rendered = re.sub(r"(?<!\r)\n", "\r\n", rendered)
    if not terminated:
        rendered = re.sub(r"(?:\r\n|\n)\Z", "", rendered)
    if not _same(tomllib.loads(rendered), expected):
        raise ValueError("Rendered TOML differs from the requested settings or unrelated values")
    return bom + rendered.encode("utf-8")


def _block(text: str) -> tuple[int, int] | None:
    markers = []
    fence = ""
    list_indent = 0
    for match in re.finditer(r"[^\r\n]+", text):
        line = match.group()
        if fence:
            # A fence opened on a list marker belongs to that list item's content.
            if list_indent and line.strip() and not line.startswith(" " * list_indent):
                fence = ""
            else:
                closing = _FENCE.fullmatch(line[list_indent:])
                if closing and not closing[2] and closing[3].startswith(fence) and not closing[4].strip():
                    fence = ""
                continue
        opening = _FENCE.fullmatch(line)
        if opening and (opening[3][0] == "~" or "`" not in opening[4]):
            fence = opening[3]
            list_indent = opening.start(3) if opening[2] else 0
            continue
        indent = line[: len(line) - len(line.lstrip(" \t"))]
        if len(indent.expandtabs(4)) >= 4:
            continue
        stripped = line.strip(" \t")
        if stripped in (_BEGIN, _END):
            markers.append((stripped, match.start() + line.index(stripped)))
        elif _DAMAGED_MARKER.match(stripped):
            remainder = stripped.replace(_BEGIN, "").replace(_END, "").strip()
            if not remainder or not stripped.startswith((_BEGIN, _END)):
                raise ValueError("Incomplete or ambiguous managed instruction marker")
    if not markers:
        if fence:
            raise ValueError("Cannot append managed instructions after an unclosed Markdown fence")
        return None
    if len(markers) != 2 or markers[0][0] != _BEGIN or markers[1][0] != _END:
        raise ValueError("Expected one ordered pair of managed instruction markers")
    return markers[0][1], markers[1][1] + len(_END)


def merge_instructions(original: bytes | None, policy: str) -> bytes:
    """Replace the single managed block, or append it to the existing instructions."""
    policy = policy.removeprefix("\ufeff")
    source = _block(policy)
    if source is None:
        raise ValueError("The instruction policy is missing its managed block")
    start, end = source
    new_block = _EOL.sub("\n", policy[start:end])
    bom, text = _decode(original)
    existing = _block(text)
    if existing:
        start, stop = existing
        old_block = text[start:stop]
        if _EOL.sub("\n", old_block) == new_block:
            return original
        style = _EOL.search(old_block) or _EOL.search(text)
        newline = style.group() if style else "\n"
        merged = text[:start] + new_block.replace("\n", newline) + text[stop:]
    else:
        style = _EOL.search(text) or _EOL.search(policy)
        newline = style.group() if style else "\n"
        normalized = _EOL.sub("\n", text)
        separator = ""
        if text and not normalized.endswith("\n\n"):
            separator = newline if normalized.endswith("\n") else newline * 2
        terminator = newline if _EOL.match(policy, end) else ""
        merged = text + separator + new_block.replace("\n", newline) + terminator
    return bom + merged.encode("utf-8")
