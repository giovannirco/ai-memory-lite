from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiml.event import SESSION_ID_PATTERN
from aiml.frontmatter import FrontmatterError, parse_frontmatter, render_frontmatter
from aiml.redact import Redactor
from aiml.storage import ConfinementError, MemoryPaths, append_line, confine, write_atomic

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
_READ_PATH_PATTERN = re.compile(
    r"^(_rules|_slots|decisions|gotchas|procedures|concepts|notes|sessions)/[a-z0-9][a-z0-9._-]*\.md$"
)
_FILE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]*\.md$")
_PAGE_PATH_MAX_LENGTH = 120
_PENDING_FOLDER = "_pending"
_PENDING_PREFIX = "pending_"
_KEY_ORDER = ("title", "kind", "tier", "pinned", "tags", "entities", "abstract", "expires_at", "session_id", "agent")
_PROPOSAL_ACTIONS = ("write", "delete")
_PROTECTED_WRITE_REASON = "direct write to a protected page"
_PROTECTED_DELETE_REASON = "direct delete of a protected page"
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


@dataclass(frozen=True)
class Proposal:
    id: str
    target: str
    action: str
    reason: str
    session_id: Optional[str]
    created: str
    page: Optional[Page]


@dataclass(frozen=True)
class WriteOutcome:
    status: str
    path: str


def _guarded_file(project: Path, folder: str, name: str) -> Path:
    directory = project / folder
    if directory.is_symlink():
        raise PageError(f"refusing a linked folder: {folder}")
    candidate = directory / name
    if candidate.is_symlink():
        raise PageError(f"refusing a linked file: {folder}/{name}")
    try:
        return confine(project, candidate)
    except ConfinementError as error:
        raise PageError(f"{folder}/{name} is outside the project") from error


def _page_file(paths: MemoryPaths, project_key: str, path: str) -> Path:
    folder, name = path.split("/", 1)
    return _guarded_file(paths.project_dir(project_key), folder, name)


def _log_file(paths: MemoryPaths, project_key: str, ts: str) -> Path:
    project = paths.project_dir(project_key)
    candidate = project / f"log-{ts[:7]}.md"
    if candidate.is_symlink():
        raise PageError(f"refusing a linked file: {candidate.name}")
    try:
        return confine(project, candidate)
    except ConfinementError as error:
        raise PageError(f"{candidate.name} is outside the project") from error


def _ordered(meta: Dict[str, Any]) -> Dict[str, Any]:
    ordered = {key: meta[key] for key in _KEY_ORDER if key in meta}
    for key in sorted(key for key in meta if key not in ordered):
        ordered[key] = meta[key]
    return ordered


def _render(path: str, meta: Dict[str, Any], body: str) -> str:
    try:
        return render_frontmatter(_ordered(meta), body)
    except FrontmatterError as error:
        raise PageError(f"{path}: {error}") from error


def _scrub_value(value: Any, redactor: Redactor) -> Any:
    if isinstance(value, str):
        return redactor.scrub(value)
    if isinstance(value, (list, tuple)):
        return [redactor.scrub(item) if isinstance(item, str) else item for item in value]
    return value


def _scrub_page(page: Page, redactor: Redactor) -> Page:
    for key in page.meta:
        if isinstance(key, str) and key.startswith(_PENDING_PREFIX):
            raise PageError(f"{page.path}: key {key!r} is reserved")
    meta = {key: _scrub_value(value, redactor) for key, value in page.meta.items()}
    return Page(page.path, meta, redactor.scrub(page.body))


def _parse_file(path: str, target: Path) -> Page:
    try:
        text = target.read_bytes().decode("utf-8")
    except UnicodeDecodeError as error:
        raise PageError(f"{path}: not UTF-8") from error
    try:
        meta, body = parse_frontmatter(text)
    except FrontmatterError as error:
        raise PageError(f"{path}: {error}") from error
    return Page(path, meta, body)


def _page_on_disk(path: str, target: Path) -> Optional[Page]:
    try:
        return _parse_file(path, target)
    except (PageError, OSError):
        return None


def _validated_read_path(path: str) -> str:
    if len(path) > _PAGE_PATH_MAX_LENGTH or _READ_PATH_PATTERN.fullmatch(path) is None:
        raise PageError(f"invalid page path: {path}")
    return path


def read_page(paths: MemoryPaths, project_key: str, path: str) -> Page:
    target = _page_file(paths, project_key, _validated_read_path(path))
    if not target.is_file():
        raise PageError(f"page not found: {path}")
    return _parse_file(path, target)


def list_pages(paths: MemoryPaths, project_key: str, include_sessions: bool = True) -> List[Page]:
    project = paths.project_dir(project_key)
    found: List[Page] = []
    for folder in KIND_BY_FOLDER:
        if folder == "sessions" and not include_sessions:
            continue
        directory = project / folder
        if directory.is_symlink() or not directory.is_dir():
            continue
        try:
            names = sorted(entry.name for entry in directory.iterdir())
        except OSError:
            continue
        for name in names:
            page = _listed_page(project, folder, name)
            if page is not None:
                found.append(page)
    return sorted(found, key=lambda page: page.path)


def _listed_page(project: Path, folder: str, name: str) -> Optional[Page]:
    if _FILE_NAME_PATTERN.fullmatch(name) is None:
        return None
    try:
        target = _guarded_file(project, folder, name)
        if not target.is_file():
            return None
        return _parse_file(f"{folder}/{name}", target)
    except (PageError, OSError):
        return None


def write_page(paths: MemoryPaths, project_key: str, page: Page, redactor: Redactor, now: str) -> WriteOutcome:
    path = validate_page_path(page.path)
    target = _page_file(paths, project_key, path)
    on_disk = _page_on_disk(path, target) if target.is_file() else None
    if is_protected(path, page.meta) or (on_disk is not None and on_disk.pinned()):
        proposal = propose(paths, project_key, path, "write", page, _PROTECTED_WRITE_REASON, None, redactor, now)
        return WriteOutcome("proposed", f"{_PENDING_FOLDER}/{proposal.id}.md")
    scrubbed = _scrub_page(page, redactor)
    text = _render(path, scrubbed.meta, scrubbed.body)
    _log_file(paths, project_key, now)
    action = "update" if target.exists() else "create"
    write_atomic(target, text)
    append_log(paths, project_key, now, action, scrubbed.title())
    return WriteOutcome("written", path)


def delete_page(paths: MemoryPaths, project_key: str, path: str, now: str) -> WriteOutcome:
    validate_page_path(path)
    target = _page_file(paths, project_key, path)
    if not target.is_file():
        raise PageError(f"page not found: {path}")
    on_disk = _page_on_disk(path, target)
    if is_protected(path, {}) or (on_disk is not None and on_disk.pinned()):
        proposal = propose(paths, project_key, path, "delete", None, _PROTECTED_DELETE_REASON, None, Redactor(), now)
        return WriteOutcome("proposed", f"{_PENDING_FOLDER}/{proposal.id}.md")
    title = (on_disk or Page(path, {}, "")).title()
    _log_file(paths, project_key, now)
    target.unlink()
    append_log(paths, project_key, now, "delete", title)
    return WriteOutcome("written", path)


def propose(paths: MemoryPaths, project_key: str, target: str, action: str, page: Optional[Page],
            reason: str, session_id: Optional[str], redactor: Redactor, now: str) -> Proposal:
    validate_page_path(target)
    if action not in _PROPOSAL_ACTIONS:
        raise PageError(f"invalid proposal action: {action}")
    if action == "write" and (page is None or page.path != target):
        raise PageError(f"a write proposal needs a page for {target}")
    if action == "delete" and page is not None:
        raise PageError(f"a delete proposal takes no page: {target}")
    if action == "delete" and not _page_file(paths, project_key, target).is_file():
        raise PageError(f"page not found: {target}")
    clean_reason = " ".join(redactor.scrub(reason).split())
    if not clean_reason:
        raise PageError("a proposal needs a reason")
    if session_id is not None and re.fullmatch(SESSION_ID_PATTERN, session_id) is None:
        raise PageError(f"invalid session id: {session_id}")
    scrubbed = _scrub_page(page, redactor) if page is not None else None
    meta: Dict[str, Any] = dict(scrubbed.meta) if scrubbed is not None else {}
    meta.update({"pending_target": target, "pending_action": action, "pending_reason": clean_reason,
                 "pending_created": now})
    if session_id is not None:
        meta["pending_session"] = session_id
    text = _render(target, meta, scrubbed.body if scrubbed is not None else "")
    proposal_id = target[: -len(".md")].replace("/", "--")
    pending_file = _guarded_file(paths.project_dir(project_key), _PENDING_FOLDER, f"{proposal_id}.md")
    write_atomic(pending_file, text)
    return Proposal(proposal_id, target, action, clean_reason, session_id, now, scrubbed)


def append_log(paths: MemoryPaths, project_key: str, ts: str, action: str, title: str) -> None:
    flat = Redactor().scrub(title).replace("\r", " ").replace("\n", " ")
    append_line(_log_file(paths, project_key, ts), f"## [{ts}] {action} | {flat}")
