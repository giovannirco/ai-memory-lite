from __future__ import annotations

import difflib
import hashlib
import os
import re
import stat
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from aiml.brief import IGNORABLE_CODE_POINTS
from aiml.event import SESSION_ID_PATTERN, parse_ts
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
PENDING_FOLDER = "_pending"
_PENDING_PREFIX = "pending_"
_KEY_ORDER = ("title", "kind", "tier", "pinned", "tags", "entities", "abstract", "expires_at", "session_id", "agent")
_PROPOSAL_ACTIONS = ("write", "delete")
PROTECTED_WRITE_REASON = "direct write to a protected page"
PROTECTED_DELETE_REASON = "direct delete of a protected page"
_DATE_ONLY_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_FRACTION_PATTERN = re.compile(r"(:[0-9]{2})\.([0-9]+)")
_FRACTION_DIGITS = 6
_PENDING_ID_PATTERN = re.compile(r"^[a-z0-9_][a-z0-9._-]*$")
ALLOWED_CONTROLS = ("\t", "\n")
HIDDEN_CATEGORIES = ("Cc", "Cf", "Co", "Cn", "Zl", "Zp")
_TARGET_PRESENT = b"\x00present\x00"
_TARGET_ABSENT = b"\x00absent"
_LINE_BREAKS = ("\r\n", "\r", "\u2028", "\u2029")
_RESERVED_PROJECT_KEYS = PROTECTED_FOLDERS + (PENDING_FOLDER,)
REGULAR_FILE_MODES = ("100644", "100755")
_SHA1_HEX_LENGTH = 40
_SHA256_HEX_LENGTH = 64
_READ_CHUNK_BYTES = 65536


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
                return line[2:].strip() or self._file_stem()
        return self._file_stem()

    def _file_stem(self) -> str:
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
        instant = datetime.fromisoformat(_FRACTION_PATTERN.sub(_six_digit_fraction, text, count=1))
    except ValueError:
        return None
    if instant.tzinfo is None:
        return instant.replace(tzinfo=timezone.utc)
    return instant


def _six_digit_fraction(match: "re.Match[str]") -> str:
    return match.group(1) + "." + match.group(2).ljust(_FRACTION_DIGITS, "0")[:_FRACTION_DIGITS]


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
    digest: str = field(default="", compare=False)
    target_snapshot: Optional[bytes] = field(default=None, compare=False)
    text: str = field(default="", compare=False)


@dataclass(frozen=True)
class WriteOutcome:
    status: str
    path: str
    text: str = field(default="", compare=False)


def _readable_project(paths: MemoryPaths, project_key: str) -> Optional[Path]:
    if project_key.casefold() in _RESERVED_PROJECT_KEYS:
        raise PageError(f"invalid project key: {project_key}")
    try:
        if (paths.projects_dir() / project_key).is_symlink():
            return None
        return paths.project_dir(project_key)
    except ConfinementError as error:
        raise PageError(f"invalid project key: {project_key}") from error


def _project(paths: MemoryPaths, project_key: str) -> Path:
    project = _readable_project(paths, project_key)
    if project is None:
        raise PageError(f"refusing a linked project folder: {project_key}")
    return project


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
    return _guarded_file(_project(paths, project_key), folder, name)


def _log_file(paths: MemoryPaths, project_key: str, ts: str) -> Path:
    try:
        parse_ts(ts)
    except ValueError as error:
        raise PageError(f"invalid log timestamp: {ts!r}") from error
    project = _project(paths, project_key)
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


def _opens_with_delimiter(body: str) -> bool:
    normalized = body[1:] if body.startswith("\ufeff") else body
    return normalized.replace("\r\n", "\n").split("\n", 1)[0] == "---"


def _render_checked(path: str, meta: Dict[str, Any], body: str) -> Tuple[str, Page]:
    text = _render(path, meta, body)
    try:
        written_meta, written_body = parse_frontmatter(text)
    except FrontmatterError as error:
        raise PageError(f"{path}: the text to write does not read back: {error}") from error
    if _opens_with_delimiter(written_body):
        raise PageError(f"{path}: the body would start with another frontmatter block")
    return text, Page(path, written_meta, written_body)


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


def _existing_page(path: str, target: Path) -> Optional[Page]:
    if not target.exists():
        return None
    if not target.is_file():
        raise PageError(f"{path} is not a regular file")
    try:
        return _parse_file(path, target)
    except OSError as error:
        raise PageError(f"{path}: cannot be read") from error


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
    project = _readable_project(paths, project_key)
    if project is None:
        return []
    found: List[Page] = []
    for folder in KIND_BY_FOLDER:
        if folder == "sessions" and not include_sessions:
            continue
        for name in _folder_names(project, folder):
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


def _folder_names(project: Path, folder: str) -> List[str]:
    directory = project / folder
    if directory.is_symlink() or not directory.is_dir():
        return []
    try:
        return sorted(entry.name for entry in directory.iterdir())
    except OSError:
        return []


def _read_regular(target: Path) -> bytes:
    descriptor = os.open(str(target), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(f"not a regular file: {target.name}")
        chunks: List[bytes] = []
        while True:
            chunk = os.read(descriptor, _READ_CHUNK_BYTES)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(descriptor)
    return b"".join(chunks)


def _read_listed(project: Path, path: str) -> Optional[bytes]:
    folder, name = path.split("/", 1)
    try:
        return _read_regular(_guarded_file(project, folder, name))
    except (PageError, OSError):
        return None


def git_blob_id(data: bytes, id_length: int) -> Optional[str]:
    content = b"blob %d\0" % len(data) + data
    if id_length == _SHA1_HEX_LENGTH:
        return hashlib.sha1(content).hexdigest()
    if id_length == _SHA256_HEX_LENGTH:
        return hashlib.sha256(content).hexdigest()
    return None


def _matches_head(path: str, data: Optional[bytes], committed: Mapping[str, Tuple[str, str]]) -> bool:
    entry = committed.get(path)
    if entry is None or data is None or entry[0] not in REGULAR_FILE_MODES:
        return False
    return git_blob_id(data, len(entry[1])) == entry[1]


def _parsed_bytes(path: str, data: bytes) -> Optional[Page]:
    try:
        meta, body = parse_frontmatter(data.decode("utf-8"))
    except (UnicodeDecodeError, FrontmatterError):
        return None
    return Page(path, meta, body)


def _committed_page(project: Path, path: str, committed: Mapping[str, Tuple[str, str]]) -> Optional[Page]:
    if path not in committed:
        return None
    data = _read_listed(project, path)
    if data is None or not _matches_head(path, data, committed):
        return None
    return _parsed_bytes(path, data)


def brief_pages(paths: MemoryPaths, project_key: str, now: datetime,
                committed: Optional[Mapping[str, Tuple[str, str]]]) -> List[Page]:
    project = _readable_project(paths, project_key)
    if project is None or committed is None:
        return []
    kept: List[Page] = []
    for folder in KIND_BY_FOLDER:
        if folder == "sessions":
            continue
        for name in _folder_names(project, folder):
            if _FILE_NAME_PATTERN.fullmatch(name) is None:
                continue
            page = _committed_page(project, f"{folder}/{name}", committed)
            if page is not None and not is_expired(page, now):
                kept.append(page)
    kept.sort(key=lambda page: page.path)
    pinned = [page for page in kept if page.pinned()]
    rules = [page for page in kept if not page.pinned() and _top_folder(page.path) == "_rules"]
    slots = [page for page in kept if not page.pinned() and _top_folder(page.path) == "_slots"]
    return (pinned + rules + slots)[:BRIEF_MAX_PAGES]


def _recent_candidates(project: Path) -> List[Tuple[int, str]]:
    found: List[Tuple[int, str]] = []
    for folder in KIND_BY_FOLDER:
        for name in _folder_names(project, folder):
            if _FILE_NAME_PATTERN.fullmatch(name) is None:
                continue
            try:
                target = _guarded_file(project, folder, name)
                if not target.is_file():
                    continue
                found.append((target.stat().st_mtime_ns, f"{folder}/{name}"))
            except (PageError, OSError):
                continue
    return sorted(found, key=lambda item: (-item[0], item[1]))


def recent_pages(paths: MemoryPaths, project_key: str, committed: Optional[Mapping[str, Tuple[str, str]]],
                 limit: int = 10, now: Optional[datetime] = None) -> List[Page]:
    project = _readable_project(paths, project_key)
    if project is None or committed is None:
        return []
    kept: List[Page] = []
    for _mtime, path in _recent_candidates(project):
        if len(kept) >= limit:
            break
        page = _committed_page(project, path, committed)
        if page is None or (now is not None and is_expired(page, now)):
            continue
        kept.append(page)
    return kept


def recent_titles(paths: MemoryPaths, project_key: str, committed: Optional[Mapping[str, Tuple[str, str]]],
                  limit: int = 10, now: Optional[datetime] = None) -> List[str]:
    return [page.title() for page in recent_pages(paths, project_key, committed, limit, now)]


def count_unapproved(paths: MemoryPaths, project_key: str,
                     committed: Optional[Mapping[str, Tuple[str, str]]]) -> int:
    project = _readable_project(paths, project_key)
    if project is None or committed is None:
        return 0
    unapproved: Set[str] = set()
    for folder in PROTECTED_FOLDERS:
        directory = project / folder
        if directory.is_symlink() or (os.path.lexists(directory) and not directory.is_dir()):
            unapproved.add(folder)
        for name in _folder_names(project, folder):
            path = f"{folder}/{name}"
            if name.lower().endswith(".md") and not _matches_head(path, _read_listed(project, path), committed):
                unapproved.add(path)
    for folder in AGENT_WRITABLE_FOLDERS:
        for name in _folder_names(project, folder):
            path = f"{folder}/{name}"
            if _FILE_NAME_PATTERN.fullmatch(name) is None:
                continue
            data = _read_listed(project, path)
            page = _parsed_bytes(path, data) if data is not None else None
            if page is not None and page.pinned() and not _matches_head(path, data, committed):
                unapproved.add(path)
    listed = {folder: set(_folder_names(project, folder)) for folder in PROTECTED_FOLDERS}
    counted = {path.casefold() for path in unapproved}
    for path in committed:
        if _top_folder(path) in PROTECTED_FOLDERS and "/" in path and path not in unapproved:
            folder, name = path.split("/", 1)
            if name not in listed[folder] and path.casefold() in counted:
                continue
            if not _matches_head(path, _read_listed(project, path), committed):
                unapproved.add(path)
    return len(unapproved)


def write_page(paths: MemoryPaths, project_key: str, page: Page, redactor: Redactor, now: str) -> WriteOutcome:
    path = validate_page_path(page.path)
    target = _page_file(paths, project_key, path)
    on_disk = _existing_page(path, target)
    scrubbed = _normalised_line_endings(_scrub_page(page, redactor))
    text, written = _render_checked(path, scrubbed.meta, scrubbed.body)
    if is_protected(path, written.meta) or (on_disk is not None and on_disk.pinned()):
        proposal = propose(paths, project_key, path, "write", page, PROTECTED_WRITE_REASON, None, redactor, now)
        return WriteOutcome("proposed", f"{PENDING_FOLDER}/{proposal.id}.md", proposal.text)
    _log_file(paths, project_key, now)
    action = "update" if on_disk is not None else "create"
    write_atomic(target, text)
    append_log(paths, project_key, now, action, scrubbed.title(), redactor)
    return WriteOutcome("written", path, text)


def delete_page(paths: MemoryPaths, project_key: str, path: str, redactor: Redactor, now: str) -> WriteOutcome:
    validate_page_path(path)
    target = _page_file(paths, project_key, path)
    on_disk = _existing_page(path, target)
    if on_disk is None:
        raise PageError(f"page not found: {path}")
    if is_protected(path, on_disk.meta):
        proposal = propose(paths, project_key, path, "delete", None, PROTECTED_DELETE_REASON, None, redactor, now)
        return WriteOutcome("proposed", f"{PENDING_FOLDER}/{proposal.id}.md", proposal.text)
    _log_file(paths, project_key, now)
    target.unlink()
    append_log(paths, project_key, now, "delete", on_disk.title(), redactor)
    return WriteOutcome("written", path)


def propose(paths: MemoryPaths, project_key: str, target: str, action: str, page: Optional[Page],
            reason: str, session_id: Optional[str], redactor: Redactor, now: str) -> Proposal:
    validate_page_path(target)
    try:
        parse_ts(now)
    except ValueError as error:
        raise PageError(f"invalid timestamp: {now!r}") from error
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
    scrubbed = _normalised_line_endings(_scrub_page(page, redactor)) if page is not None else None
    written = _page_as_written(target, scrubbed.meta, scrubbed.body)[1] if scrubbed is not None else None
    meta: Dict[str, Any] = dict(scrubbed.meta) if scrubbed is not None else {}
    meta.update({"pending_target": target, "pending_action": action, "pending_reason": clean_reason,
                 "pending_created": now})
    if session_id is not None:
        meta["pending_session"] = session_id
    text = _render(target, meta, scrubbed.body if scrubbed is not None else "")
    if _has_hidden_characters(text):
        raise PageError(f"{target}: contains invisible, control or format characters")
    proposal_id = _proposal_id(target)
    pending_file = _guarded_file(_project(paths, project_key), PENDING_FOLDER, f"{proposal_id}.md")
    current = _target_bytes(target, _page_file(paths, project_key, target))
    write_atomic(pending_file, text)
    return Proposal(proposal_id, target, action, clean_reason, session_id, now, written, _digest(text, current),
                    current, text)


def _replace_line_breaks(text: str, replacement: str) -> str:
    for line_break in _LINE_BREAKS:
        text = text.replace(line_break, replacement)
    return text


def _flattened_value(value: Any) -> Any:
    if isinstance(value, str):
        return _replace_line_breaks(value, " ")
    if isinstance(value, list):
        return [_flattened_value(item) for item in value]
    return value


def _normalised_line_endings(page: Page) -> Page:
    meta = {key: _flattened_value(value) for key, value in page.meta.items()}
    return Page(page.path, meta, _replace_line_breaks(page.body, "\n"))


def _page_as_written(path: str, meta: Dict[str, Any], body: str) -> Tuple[str, Page]:
    text, written = _render_checked(path, meta, body)
    for key in written.meta:
        if key.startswith(_PENDING_PREFIX):
            raise PageError(f"{path}: key {key!r} is reserved")
    return text, written


def _target_bytes(path: str, target: Path) -> Optional[bytes]:
    if not target.exists():
        return None
    if not target.is_file():
        raise PageError(f"{path} is not a regular file")
    try:
        return target.read_bytes()
    except OSError as error:
        raise PageError(f"{path}: cannot be read") from error


def _digest(pending_text: str, current: Optional[bytes]) -> str:
    suffix = _TARGET_ABSENT if current is None else _TARGET_PRESENT + current
    return hashlib.sha256(pending_text.encode("utf-8") + suffix).hexdigest()


def append_log(paths: MemoryPaths, project_key: str, ts: str, action: str, title: str, redactor: Redactor) -> None:
    flat = redactor.scrub(title).replace("\r", " ").replace("\n", " ")
    append_line(_log_file(paths, project_key, ts), f"## [{ts}] {action} | {flat}")


def _proposal_id(target: str) -> str:
    return target[: -len(".md")].replace("/", "--")


def _is_hidden(character: str) -> bool:
    if character in ALLOWED_CONTROLS:
        return False
    return ord(character) in IGNORABLE_CODE_POINTS or unicodedata.category(character) in HIDDEN_CATEGORIES


def _has_hidden_characters(text: str) -> bool:
    return any(_is_hidden(character) for character in text)


def _escaped_hidden(text: str) -> str:
    return "".join(f"<U+{ord(character):04X}>" if _is_hidden(character) else character for character in text)


def _pending_file(paths: MemoryPaths, project_key: str, proposal_id: str) -> Path:
    if _PENDING_ID_PATTERN.fullmatch(proposal_id) is None:
        raise PageError(f"invalid proposal id: {proposal_id}")
    return _guarded_file(_project(paths, project_key), PENDING_FOLDER, f"{proposal_id}.md")


def _pending_string(meta: Dict[str, Any], key: str, proposal_id: str) -> str:
    value = meta.get(key)
    if not isinstance(value, str) or not value:
        raise PageError(f"proposal {proposal_id}: {key} is missing or not text")
    return value


@dataclass(frozen=True)
class _PendingFile:
    text: str
    meta: Dict[str, Any]
    body: str
    target: str
    action: str


def _read_pending(paths: MemoryPaths, project_key: str, proposal_id: str) -> _PendingFile:
    pending_file = _pending_file(paths, project_key, proposal_id)
    if not pending_file.is_file():
        raise PageError(f"proposal not found: {proposal_id}")
    try:
        text = pending_file.read_bytes().decode("utf-8")
    except UnicodeDecodeError as error:
        raise PageError(f"proposal {proposal_id}: not UTF-8") from error
    except OSError as error:
        raise PageError(f"proposal {proposal_id}: cannot be read") from error
    try:
        meta, body = parse_frontmatter(text)
    except FrontmatterError as error:
        raise PageError(f"proposal {proposal_id}: {error}") from error
    target = validate_page_path(_pending_string(meta, "pending_target", proposal_id))
    action = _pending_string(meta, "pending_action", proposal_id)
    if action not in _PROPOSAL_ACTIONS:
        raise PageError(f"proposal {proposal_id}: invalid action")
    if _proposal_id(target) != proposal_id:
        raise PageError(f"proposal {proposal_id}: does not match its target {target}")
    _pending_string(meta, "pending_reason", proposal_id)
    _pending_string(meta, "pending_created", proposal_id)
    session = meta.get("pending_session")
    if session is not None and not isinstance(session, str):
        raise PageError(f"proposal {proposal_id}: pending_session is not text")
    return _PendingFile(text, meta, body, target, action)


def _load_proposal(paths: MemoryPaths, project_key: str, proposal_id: str) -> Proposal:
    pending = _read_pending(paths, project_key, proposal_id)
    if _has_hidden_characters(pending.text):
        raise PageError(f"proposal {proposal_id}: contains control or format characters")
    meta = pending.meta
    page_meta = {key: value for key, value in meta.items() if not key.startswith(_PENDING_PREFIX)}
    page = _page_as_written(pending.target, page_meta, pending.body)[1] if pending.action == "write" else None
    current = _target_bytes(pending.target, _page_file(paths, project_key, pending.target))
    return Proposal(proposal_id, pending.target, pending.action, meta["pending_reason"], meta.get("pending_session"),
                    meta["pending_created"], page, _digest(pending.text, current), current, pending.text)


@dataclass(frozen=True)
class PendingEntry:
    id: str
    target: str
    action: str
    reason: str


def pending_ids(paths: MemoryPaths, project_key: str) -> List[str]:
    project = _readable_project(paths, project_key)
    if project is None:
        return []
    directory = project / PENDING_FOLDER
    if directory.is_symlink() or not directory.is_dir():
        return []
    try:
        names = sorted(entry.name for entry in directory.iterdir())
    except OSError:
        return []
    return [name[: -len(".md")] for name in names if name.endswith(".md")]


def list_pending(paths: MemoryPaths, project_key: str) -> List[Proposal]:
    found: List[Proposal] = []
    for proposal_id in pending_ids(paths, project_key):
        try:
            found.append(_load_proposal(paths, project_key, proposal_id))
        except (PageError, OSError):
            continue
    return sorted(found, key=lambda proposal: proposal.id)


def pending_entries(paths: MemoryPaths, project_key: str) -> List[PendingEntry]:
    found: List[PendingEntry] = []
    for proposal_id in pending_ids(paths, project_key):
        try:
            pending = _read_pending(paths, project_key, proposal_id)
        except (PageError, OSError):
            continue
        found.append(PendingEntry(proposal_id, pending.target, pending.action, pending.meta["pending_reason"]))
    return found


def count_unreadable_pending(paths: MemoryPaths, project_key: str) -> int:
    project = _readable_project(paths, project_key)
    if project is None:
        return 0
    directory = project / PENDING_FOLDER
    count = 0
    for proposal_id in pending_ids(paths, project_key):
        try:
            if not stat.S_ISREG(os.lstat(directory / f"{proposal_id}.md").st_mode):
                continue
        except OSError:
            continue
        try:
            _read_pending(paths, project_key, proposal_id)
        except (PageError, OSError):
            count += 1
    return count


def count_pending(paths: MemoryPaths, project_key: str, proposal_ids: Sequence[str]) -> Tuple[int, int]:
    project = _readable_project(paths, project_key)
    if project is None:
        return 0, 0
    directory = project / PENDING_FOLDER
    readable = 0
    unreadable = 0
    for proposal_id in proposal_ids:
        try:
            _read_pending(paths, project_key, proposal_id)
        except (PageError, OSError):
            try:
                if stat.S_ISREG(os.lstat(directory / f"{proposal_id}.md").st_mode):
                    unreadable += 1
            except OSError:
                pass
            continue
        readable += 1
    return readable, unreadable


def _unique(ids: Sequence[str]) -> List[str]:
    seen: List[str] = []
    for proposal_id in ids:
        if proposal_id not in seen:
            seen.append(proposal_id)
    return seen


def _checked_target(paths: MemoryPaths, project_key: str, proposal: Proposal) -> Path:
    target = _page_file(paths, project_key, validate_page_path(proposal.target))
    if target.exists() and not target.is_file():
        raise PageError(f"{proposal.target} is not a regular file")
    return target


def _snapshot_text(path: str, snapshot: Optional[bytes]) -> Optional[str]:
    if snapshot is None:
        return None
    try:
        text = snapshot.decode("utf-8")
    except UnicodeDecodeError as error:
        raise PageError(f"{path}: not UTF-8") from error
    return text


def snapshot_is_escaped(proposal: Proposal) -> bool:
    if proposal.target_snapshot is None:
        return False
    try:
        return _has_hidden_characters(proposal.target_snapshot.decode("utf-8"))
    except UnicodeDecodeError:
        return False


def target_problem(paths: MemoryPaths, project_key: str, target: str) -> Optional[str]:
    folder, name = validate_page_path(target).split("/", 1)
    directory = _project(paths, project_key) / folder
    if directory.is_symlink():
        return "is in a linked folder"
    candidate = directory / name
    if candidate.is_symlink():
        return "is a symbolic link"
    if not candidate.exists():
        return None
    if not candidate.is_file():
        return "is not a regular file"
    try:
        data = candidate.read_bytes()
    except OSError:
        return "cannot be read"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "is not UTF-8"
    return None


def approved_text(proposal: Proposal) -> Optional[str]:
    if proposal.page is None:
        return None
    return _render_checked(proposal.target, proposal.page.meta, proposal.page.body)[0]


def approve(paths: MemoryPaths, project_key: str, ids: Sequence[str], expected: Dict[str, str],
            redactor: Redactor, now: str) -> List[str]:
    planned: List[Tuple[Proposal, Optional[str]]] = []
    for proposal_id in _unique(ids):
        proposal = _load_proposal(paths, project_key, proposal_id)
        if expected.get(proposal_id) != proposal.digest:
            raise PageError(f"proposal {proposal_id} changed after it was shown")
        _checked_target(paths, project_key, proposal)
        _snapshot_text(proposal.target, proposal.target_snapshot)
        planned.append((proposal, approved_text(proposal)))
    if not planned:
        return []
    log_file = _log_file(paths, project_key, now)
    for proposal, text in planned:
        target = _checked_target(paths, project_key, proposal)
        if proposal.page is not None and text is not None:
            action = "update" if target.exists() else "create"
            write_atomic(target, text)
            append_log(paths, project_key, now, action, proposal.page.title(), redactor)
        else:
            on_disk = _page_on_disk(proposal.target, target) if target.is_file() else None
            if target.is_file():
                target.unlink()
            title = (on_disk or Page(proposal.target, {}, "")).title()
            append_log(paths, project_key, now, "delete", title, redactor)
        _pending_file(paths, project_key, proposal.id).unlink()
    changed = [proposal.target for proposal, _text in planned]
    changed += [f"{PENDING_FOLDER}/{proposal.id}.md" for proposal, _text in planned]
    changed.append(log_file.name)
    return changed


def reject(paths: MemoryPaths, project_key: str, ids: Sequence[str]) -> List[str]:
    proposal_ids = _unique(ids)
    for proposal_id in proposal_ids:
        _read_pending(paths, project_key, proposal_id)
    removed: List[str] = []
    for proposal_id in proposal_ids:
        _pending_file(paths, project_key, proposal_id).unlink()
        removed.append(f"{PENDING_FOLDER}/{proposal_id}.md")
    return removed


def proposal_diff(paths: MemoryPaths, project_key: str, proposal: Proposal) -> str:
    _page_file(paths, project_key, validate_page_path(proposal.target))
    existing = _snapshot_text(proposal.target, proposal.target_snapshot)
    current = _escaped_hidden(existing) if existing is not None else ""
    fromfile = f"a/{proposal.target}" if existing is not None else "/dev/null"
    if proposal.page is not None:
        proposed = _render(proposal.target, proposal.page.meta, proposal.page.body)
        tofile = f"b/{proposal.target}"
    else:
        proposed = ""
        tofile = "/dev/null"
    before, after = current.splitlines(), proposed.splitlines()
    if before == after and after:
        span = f"1,{len(after)}"
        return "\n".join([f"--- {fromfile}", f"+++ {tofile}", f"@@ -{span} +{span} @@"]
                         + [" " + line for line in after])
    return "\n".join(difflib.unified_diff(before, after, fromfile=fromfile, tofile=tofile,
                                          n=len(before) + len(after), lineterm=""))
