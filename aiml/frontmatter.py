from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple, Union

_DELIMITER = "---"
_LINE_PATTERN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):(?: (.*))?$")
_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_QUOTE_STARTS = ("[", '"', "'", "#")
_FORBIDDEN_ITEM_CHARS = frozenset(",[]\"'\r\n")


class FrontmatterError(Exception):
    pass


def parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """Split text into its flat frontmatter block, read as a dict in file order, and the body."""
    normalized = text[1:] if text.startswith("﻿") else text
    lines = normalized.replace("\r\n", "\n").split("\n")
    if lines[0] != _DELIMITER:
        return {}, text
    closing = _find_closing_line(lines)
    meta: Dict[str, Any] = {}
    for index in range(1, closing):
        line = lines[index]
        if not line.strip():
            continue
        match = _LINE_PATTERN.match(line)
        if match is None:
            raise FrontmatterError(f"line {index + 1}: expected 'key: value'")
        key = match.group(1)
        if key in meta:
            raise FrontmatterError(f"line {index + 1}: duplicate key {key!r}")
        meta[key] = _read_value((match.group(2) or "").strip())
    body = "\n".join(lines[closing + 1 :])
    if body.startswith("\n"):
        body = body[1:]
    return meta, body


def render_frontmatter(meta: Dict[str, Any], body: str) -> str:
    """Write meta as a flat frontmatter block, keys in the order given, followed by body."""
    if not meta:
        return body
    lines = [_DELIMITER]
    for key, value in meta.items():
        if not isinstance(key, str) or _KEY_PATTERN.fullmatch(key) is None:
            raise FrontmatterError(f"invalid key {key!r}")
        lines.append(f"{key}: {_write_value(key, value)}")
    lines.append(_DELIMITER)
    rendered = "\n".join(lines) + "\n"
    if not body:
        return rendered
    return rendered + "\n" + body + ("" if body.endswith("\n") else "\n")


def _find_closing_line(lines: List[str]) -> int:
    for index in range(1, len(lines)):
        if lines[index] == _DELIMITER:
            return index
    raise FrontmatterError("frontmatter block is not closed")


def _read_value(raw: str) -> Union[bool, str, List[str]]:
    if raw == "true":
        return True
    if raw == "false":
        return False
    if _is_list(raw):
        return _read_list(raw[1:-1])
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        return _unescape(raw[1:-1])
    if len(raw) >= 2 and raw.startswith("'") and raw.endswith("'"):
        return raw[1:-1]
    return raw


def _is_list(raw: str) -> bool:
    if len(raw) < 2 or not raw.startswith("[") or not raw.endswith("]"):
        return False
    inner = raw[1:-1]
    return "[" not in inner and "]" not in inner


def _read_list(inner: str) -> List[str]:
    items = []
    for part in inner.split(","):
        item = _strip_matching_quotes(part.strip())
        if item:
            items.append(item)
    return items


def _strip_matching_quotes(item: str) -> str:
    if len(item) >= 2 and item[0] == item[-1] and item[0] in ('"', "'"):
        return item[1:-1]
    return item


def _unescape(inner: str) -> str:
    result = []
    index = 0
    while index < len(inner):
        char = inner[index]
        if char == "\\" and index + 1 < len(inner) and inner[index + 1] in ('"', "\\"):
            result.append(inner[index + 1])
            index += 2
            continue
        result.append(char)
        index += 1
    return "".join(result)


def _write_value(key: str, value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return _write_string(value)
    if isinstance(value, (list, tuple)):
        return _write_list(key, value)
    raise FrontmatterError(f"key {key!r}: cannot write a value of type {type(value).__name__}")


def _write_string(value: str) -> str:
    has_line_break = "\r" in value or "\n" in value
    flat = value.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    must_quote = (
        has_line_break
        or not flat
        or flat != flat.strip()
        or flat.startswith(_QUOTE_STARTS)
        or flat in ("true", "false")
    )
    if not must_quote:
        return flat
    return '"' + flat.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _write_list(key: str, items: Union[List[Any], Tuple[Any, ...]]) -> str:
    for item in items:
        if not isinstance(item, str) or not item or item != item.strip() or _FORBIDDEN_ITEM_CHARS & set(item):
            raise FrontmatterError(f"key {key!r}: list item {item!r} could not be read back")
    return "[" + ", ".join(items) + "]"
