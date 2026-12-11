from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from aiml.frontmatter import FrontmatterError, parse_frontmatter, render_frontmatter

KIND_BY_FOLDER = {
    "_rules": "rule",
    "_slots": "state",
    "decisions": "decision",
    "gotchas": "gotcha",
    "procedures": "procedure",
    "concepts": "concept",
    "notes": "note",
    "sessions": "session",
}
PROTECTED_FOLDERS = ("_rules", "_slots")
AGENT_WRITABLE_FOLDERS = ("decisions", "gotchas", "procedures", "concepts", "notes")
BRIEF_MAX_PAGES = 24

_PAGE_PATH_PATTERN = re.compile(
    r"^(_rules|_slots|decisions|gotchas|procedures|concepts|notes)/[a-z0-9][a-z0-9._-]*\.md$"
)
_PAGE_PATH_MAX_LENGTH = 120
_DATE_ONLY_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class PageError(Exception):
    pass


def _top_folder(path: str) -> str:
    return path.split("/", 1)[0]


def _non_empty_string(value: Any) -> Optional[str]:
    if isinstance(value, str) and value:
        return value
    return None


@dataclass(frozen=True)
class Page:
    path: str
    meta: Dict[str, Any]
    body: str

    def title(self) -> str:
        title = self.meta.get("title")
        if isinstance(title, str) and title.strip():
            return title.strip()
        for line in self.body.splitlines():
            if line.startswith("# "):
                return line[2:].strip()
        name = self.path.rsplit("/", 1)[-1]
        return name[:-3] if name.endswith(".md") else name

    def kind(self) -> str:
        kind = _non_empty_string(self.meta.get("kind"))
        if kind is not None:
            return kind
        return KIND_BY_FOLDER.get(_top_folder(self.path), "note")

    def tier(self) -> str:
        tier = _non_empty_string(self.meta.get("tier"))
        if tier is not None:
            return tier
        folder = _top_folder(self.path)
        if folder == "sessions":
            return "episodic"
        if folder == "procedures":
            return "procedural"
        return "semantic"

    def pinned(self) -> bool:
        return self.meta.get("pinned") is True

    def tags(self) -> Tuple[str, ...]:
        tags = self.meta.get("tags")
        if not isinstance(tags, list):
            return ()
        return tuple(tag for tag in tags if isinstance(tag, str))


def validate_page_path(path: str) -> str:
    if len(path) > _PAGE_PATH_MAX_LENGTH or _PAGE_PATH_PATTERN.fullmatch(path) is None:
        raise PageError(f"invalid page path: {path}")
    return path


def is_protected(path: str, meta: Dict[str, Any]) -> bool:
    return _top_folder(path) in PROTECTED_FOLDERS or meta.get("pinned") is True


def _parse_expires_at(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        if _DATE_ONLY_PATTERN.fullmatch(text):
            day = datetime.strptime(text, "%Y-%m-%d")
            return day.replace(hour=23, minute=59, second=59, microsecond=999999, tzinfo=timezone.utc)
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        instant = datetime.fromisoformat(text)
    except ValueError:
        return None
    if instant.tzinfo is None:
        return instant.replace(tzinfo=timezone.utc)
    return instant


def is_expired(page: Page, now: datetime) -> bool:
    instant = _parse_expires_at(page.meta.get("expires_at"))
    if instant is None:
        return False
    return instant <= now
