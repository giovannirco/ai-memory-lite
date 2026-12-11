from __future__ import annotations

import dataclasses
import json
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path, PurePath
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from aiml import gitrepo, pages
from aiml.brief import IGNORABLE_CODE_POINTS, escape_untrusted
from aiml.capture import list_project_keys, list_session_ids, read_events
from aiml.config import Config
from aiml.event import SESSION_ID_PATTERN, Event, EventKind, event_to_json, parse_ts
from aiml.frontmatter import FrontmatterError, parse_frontmatter, render_frontmatter
from aiml.handoff import build_auto_handoff
from aiml.identity import slugify_key
from aiml.redact import Redactor, redact_and_cap
from aiml.session_page import session_title
from aiml.storage import MemoryPaths, confine, ensure_dir, read_json, update_json, write_atomic

_DAY_FILE_NAME = "_day.md"
_DAY_FILE_NOTICE = "Written by ai-memory-lite from captured sessions on every turn. Edits here are lost."
_ACTIVITY_KINDS = frozenset({EventKind.USER_PROMPT, EventKind.TOOL_RESULT, EventKind.ASSISTANT_TEXT})
_WHITESPACE_RUN = re.compile(r"\s+")
_TASK_SLUG_INVALID_RUN = re.compile(r"[^a-z0-9]+")
_TASK_SLUG_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,59}")
_TASK_SLUG_MAX_LENGTH = 60
_TASK_BODY_MAX_BYTES = 65536
_CONTEXT_MAX_EVENTS = 150
_CONTEXT_TOOL_TEXT_MAX_CHARS = 300
_AGENT_DROPPED_CATEGORIES = pages.HIDDEN_CATEGORIES + ("Cs",)


class WorklogError(Exception):
    pass


@dataclass(frozen=True)
class DaySession:
    project_key: str
    session_id: str
    title: str
    started: str
    last_active: str
    files: Tuple[str, ...]
    next_steps: Tuple[str, ...]


def local_day(ts: str, timezone: str) -> date:
    return parse_ts(ts).astimezone(ZoneInfo(timezone)).date()


def day_dir(worklog_root: Path, day: date) -> Path:
    return worklog_root / _day_link(day)


def _day_link(day: date) -> str:
    return f"{day.year:04d}/{day.month:02d}/{day.day:02d}"


def collect_day_sessions(paths: MemoryPaths, config: Config, day: date) -> List[DaySession]:
    if config.worklog_root is None:
        return []
    zone = ZoneInfo(config.timezone)
    day_start = datetime(day.year, day.month, day.day, tzinfo=zone).timestamp()
    sessions: List[DaySession] = []
    for key in list_project_keys(paths):
        for session_id in list_session_ids(paths, key):
            session = _day_session(paths, config, key, session_id, day, day_start)
            if session is not None:
                sessions.append(session)
    return sorted(sessions, key=_sort_key)


def render_day_file(day: date, sessions: Sequence[DaySession]) -> str:
    lines: List[str] = [f"# {day.isoformat()}", "", _DAY_FILE_NOTICE]
    current: Optional[str] = None
    for session in sorted(sessions, key=_sort_key):
        if session.project_key != current:
            current = session.project_key
            lines += ["", f"## {current}"]
        lines += ["", f"### {session.title}", f"- Session: {session.session_id[:8]}",
                  f"- Time: {session.started[11:16]} to {session.last_active[11:16]}"]
        lines += _block("Files", session.files)
        lines += _block("Next", session.next_steps)
    return "\n".join(lines) + "\n"


def write_day_file(paths: MemoryPaths, config: Config, day: date) -> Optional[Path]:
    if config.worklog_root is None:
        return None
    sessions = collect_day_sessions(paths, config, day)
    if not sessions:
        return None
    folder = confine(config.worklog_root, day_dir(config.worklog_root, day))
    refuse_symlinked_day(config.worklog_root, day)
    ensure_dir(folder)
    write_atomic(folder / _DAY_FILE_NAME, render_day_file(day, sessions))
    return day_dir(config.worklog_root, day) / _DAY_FILE_NAME


def tool_files(worklog_root: Path, day: date) -> List[Path]:
    link = _day_link(day)
    folder = worklog_root / link
    files: List[Path] = []
    try:
        if stat.S_ISREG(os.lstat(str(folder / _DAY_FILE_NAME)).st_mode):
            files.append(folder / _DAY_FILE_NAME)
    except OSError:
        pass
    for name in _markdown_names(folder):
        try:
            text = _read_task_file(worklog_root, f"{link}/{name}")
        except OSError:
            continue
        if text is not None and _is_tool_task(_meta_or_none(text)):
            files.append(folder / name)
    return files


def slugify_task(title: str) -> str:
    decomposed = unicodedata.normalize("NFKD", title)
    plain = "".join(character for character in decomposed if not unicodedata.combining(character))
    slug = _TASK_SLUG_INVALID_RUN.sub("-", plain.lower()).strip("-")
    return slug[:_TASK_SLUG_MAX_LENGTH].strip("-") or "task"


def task_context(paths: MemoryPaths, config: Config, project_key: str, session_id: str) -> Dict[str, Any]:
    if config.worklog_root is None:
        return {}
    _validate_ids(project_key, session_id)
    events = _require_events(paths, project_key, session_id)
    state_file = paths.session_state_file(session_id)
    state = read_json(state_file, {})
    seen = _seen_count(state.get("worklog_events_seen"), len(events))
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    since = [json.loads(event_to_json(_bounded(event, redactor))) for event in events[seen:][-_CONTEXT_MAX_EVENTS:]]
    task_path: Optional[str] = None
    task_text = ""
    link = state.get("worklog_task")
    linked = _read_task_file(config.worklog_root, link) if isinstance(link, str) else None
    if linked is not None:
        try:
            _, body = parse_frontmatter(linked)
        except FrontmatterError as error:
            raise WorklogError(f"task file {link} has a broken frontmatter block: {error}") from error
        task_path = link
        task_text = body.strip() + "\n"
    update_json(state_file, {"worklog_context_events": len(events)})
    return {
        "project": project_key,
        "session_id": session_id,
        "task_path": task_path,
        "task_text": task_text,
        "events_since": since,
    }


def write_task(paths: MemoryPaths, config: Config, project_key: str, session_id: str, slug: str, text: str, now: str,
               day: Optional[date] = None) -> Path:
    if config.worklog_root is None:
        raise WorklogError("work log is not configured (set worklog_root)")
    _validate_ids(project_key, session_id)
    if _TASK_SLUG_PATTERN.fullmatch(slug) is None:
        raise WorklogError(f"invalid task slug: {slug!r}")
    try:
        _, raw_body = parse_frontmatter(text)
    except FrontmatterError as error:
        raise WorklogError(f"task text has a broken frontmatter block: {error}") from error
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    body = redact_and_cap(redactor, raw_body.strip(), _TASK_BODY_MAX_BYTES)
    if not body.startswith("# "):
        raise WorklogError("task text must start with a '# ' title line")
    if not paths.raw_file(project_key, session_id).exists():
        raise WorklogError(_no_events_message(project_key, session_id))
    target_day = day if day is not None else local_day(now, config.timezone)
    folder = confine(config.worklog_root, day_dir(config.worklog_root, target_day))
    day_link = _day_link(target_day)
    refuse_symlinked_day(config.worklog_root, target_day)
    state_file = paths.session_state_file(session_id)
    name, meta = _choose_task_file(config.worklog_root, folder, day_link, read_json(state_file, {}), project_key,
                                   session_id, slug)
    existing = meta.get("sessions")
    sessions = [item for item in existing if isinstance(item, str)] if isinstance(existing, list) else []
    if session_id not in sessions:
        sessions.append(session_id)
    created = meta.get("created")
    new_meta: Dict[str, Any] = {
        "project": project_key,
        "sessions": sessions,
        "created": created if isinstance(created, str) and created else now,
        "updated": now,
    }
    ensure_dir(folder)
    write_atomic(folder / name, render_frontmatter(new_meta, body + "\n"))
    pending = read_json(state_file, {}).get("worklog_context_events")
    total = len(read_events(paths, project_key, session_id))
    seen = total if pending is None else _seen_count(pending, total)
    update_json(state_file, {"worklog_task": f"{day_link}/{name}", "worklog_events_seen": seen,
                             "worklog_context_events": None})
    return day_dir(config.worklog_root, target_day) / name


def read_task_entries(config: Config, project_key: str) -> List[Tuple[str, str, str]]:
    root = config.worklog_root
    if root is None:
        return []
    entries: List[Tuple[str, str, str]] = []
    for year in _digit_folders(root):
        for month in _digit_folders(root / year):
            for day in _digit_folders(root / year / month):
                try:
                    names = _markdown_names(root / year / month / day)
                except OSError:
                    continue
                for name in names:
                    entry = _task_entry(root, f"{year}/{month}/{day}/{name}", project_key)
                    if entry is not None:
                        entries.append(entry)
    return sorted(entries, key=lambda entry: entry[0])


def stop_check(state: Dict[str, Any], events: Sequence[Event], config: Config, now: datetime, project_key: str,
               session_id: str) -> Optional[str]:
    if config.worklog_root is None or not events or events[-1].stop_hook_active:
        return None
    last_block = _last_block(state.get("last_stop_block_ts"))
    if last_block is not None and now - last_block < timedelta(minutes=config.worklog_interval_minutes):
        return None
    seen = _seen_count(state.get("worklog_events_seen"), len(events))
    count = sum(1 for event in events[seen:] if _is_activity(event))
    if count < config.worklog_min_new_events:
        return None
    return (
        f"ai-memory-lite: this session has {count} new events and its work log task file is out of date. "
        f'Run the memory-worklog skill now in the background with arguments "--project {project_key} '
        f'--session {session_id}", then continue or finish as you were.'
    )


def worklog_commit_lock(paths: MemoryPaths, config: Config) -> Path:
    root = config.worklog_root
    if root is not None and gitrepo.find_git_root(root) == gitrepo.find_git_root(paths.root):
        return paths.commit_lock()
    return confine(paths.root, paths.state_dir() / "worklog" / "commit.lock")


def _last_block(value: Any) -> Optional[datetime]:
    try:
        return parse_ts(value)
    except ValueError:
        return None


def _validate_ids(project_key: str, session_id: str) -> None:
    if re.fullmatch(SESSION_ID_PATTERN, session_id) is None:
        raise WorklogError(f"invalid session id: {session_id!r}")
    if project_key != slugify_key(project_key):
        raise WorklogError(f"invalid project key: {project_key!r}")


def _require_events(paths: MemoryPaths, project_key: str, session_id: str) -> List[Event]:
    if not paths.raw_file(project_key, session_id).exists():
        raise WorklogError(_no_events_message(project_key, session_id))
    events = read_events(paths, project_key, session_id)
    if not events:
        raise WorklogError(_no_events_message(project_key, session_id))
    return events


def _no_events_message(project_key: str, session_id: str) -> str:
    return f"no captured events for session {session_id} in project {project_key}"


def _seen_count(value: Any, total: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > total:
        return 0
    return value


def _agent_text(text: str, redactor: Redactor) -> str:
    printable = "".join(character for character in text if character in pages.ALLOWED_CONTROLS or (
        ord(character) not in IGNORABLE_CODE_POINTS
        and unicodedata.category(character) not in _AGENT_DROPPED_CATEGORIES))
    return redactor.scrub(escape_untrusted(printable))


def _bounded(event: Event, redactor: Redactor) -> Event:
    if event.kind is not EventKind.TOOL_RESULT or event.text is None:
        return event
    return dataclasses.replace(event, text=_agent_text(event.text, redactor)[:_CONTEXT_TOOL_TEXT_MAX_CHARS])


def _choose_task_file(worklog_root: Path, folder: Path, day_link: str, state: Dict[str, Any], project_key: str,
                      session_id: str, slug: str) -> Tuple[str, Dict[str, Any]]:
    link = state.get("worklog_task")
    if isinstance(link, str) and link.startswith(day_link + "/"):
        name = link[len(day_link) + 1:]
        text = _read_task_file(worklog_root, link)
        if "/" not in name and text is not None:
            return name, _meta_or_empty(text)
    for name in _markdown_names(folder):
        text = _read_task_file(worklog_root, f"{day_link}/{name}")
        if text is None:
            continue
        meta = _meta_or_none(text)
        if meta is None:
            continue
        sessions = meta.get("sessions")
        if meta.get("project") == project_key and isinstance(sessions, list) and session_id in sessions:
            return name, meta
    for name in (f"{slug}.md", f"{slug}-{slugify_task(session_id[:8])}.md"):
        if not os.path.lexists(str(folder / name)):
            return name, {}
    raise WorklogError(f"task files {slug}.md and its session variant already belong to other sessions")


def refuse_symlinked_day(worklog_root: Path, day: date) -> None:
    current = worklog_root
    for part in _day_link(day).split("/"):
        current = current / part
        try:
            mode = os.lstat(str(current)).st_mode
        except FileNotFoundError:
            return
        if stat.S_ISLNK(mode):
            raise WorklogError(f"work log folder {current} is a symlink")
        if not stat.S_ISDIR(mode):
            raise WorklogError(f"work log folder {current} is not a folder")


def _markdown_names(folder: Path) -> List[str]:
    try:
        names = os.listdir(str(folder))
    except (FileNotFoundError, NotADirectoryError):
        return []
    return sorted(name for name in names if name.endswith(".md") and name != _DAY_FILE_NAME)


def _read_task_file(worklog_root: Path, link: str) -> Optional[str]:
    parts = link.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    current = worklog_root
    for index, part in enumerate(parts):
        current = current / part
        try:
            mode = os.lstat(str(current)).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return None
        is_last = index == len(parts) - 1
        if not (stat.S_ISREG(mode) if is_last else stat.S_ISDIR(mode)):
            return None
    try:
        fd = os.open(str(current), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return None
        return handle.read().decode("utf-8", errors="replace")


def _digit_folders(folder: Path) -> List[str]:
    try:
        names = os.listdir(str(folder))
    except OSError:
        return []
    found: List[str] = []
    for name in names:
        if not (name.isascii() and name.isdigit()):
            continue
        try:
            mode = os.lstat(str(folder / name)).st_mode
        except OSError:
            continue
        if stat.S_ISDIR(mode):
            found.append(name)
    return sorted(found)


def _task_entry(worklog_root: Path, link: str, project_key: str) -> Optional[Tuple[str, str, str]]:
    try:
        text = _read_task_file(worklog_root, link)
    except OSError:
        return None
    if text is None:
        return None
    try:
        meta, body = parse_frontmatter(text)
    except FrontmatterError:
        return None
    if meta.get("project") != project_key:
        return None
    title = PurePath(link).stem
    for line in body.splitlines():
        if line.startswith("# "):
            title = line[2:].strip()
            break
    return link, title, body


def _meta_or_none(text: str) -> Optional[Dict[str, Any]]:
    try:
        meta, _ = parse_frontmatter(text)
    except FrontmatterError:
        return None
    return meta


def _is_tool_task(meta: Optional[Dict[str, Any]]) -> bool:
    if meta is None:
        return False
    return (isinstance(meta.get("project"), str) and isinstance(meta.get("sessions"), list)
            and isinstance(meta.get("created"), str) and isinstance(meta.get("updated"), str))


def _meta_or_empty(text: str) -> Dict[str, Any]:
    meta = _meta_or_none(text)
    return meta if meta is not None else {}


def _is_activity(event: Event) -> bool:
    if event.subagent_id is not None or event.kind not in _ACTIVITY_KINDS:
        return False
    return not (event.kind is EventKind.ASSISTANT_TEXT and event.stop_hook_active)


def _day_session(paths: MemoryPaths, config: Config, key: str, session_id: str, day: date,
                 day_start: float) -> Optional[DaySession]:
    try:
        modified = paths.raw_file(key, session_id).stat().st_mtime
    except FileNotFoundError:
        return None
    if modified < day_start:
        return None
    events = read_events(paths, key, session_id)
    day_events = [event for event in events if local_day(event.ts, config.timezone) == day]
    activity = [event for event in day_events if _is_activity(event)]
    if not activity:
        return None
    zone = ZoneInfo(config.timezone)
    upto = [
        event
        for event in events
        if event.subagent_id is None
        and local_day(event.ts, config.timezone) <= day
        and not (event.kind is EventKind.ASSISTANT_TEXT and event.stop_hook_active)
    ]
    handoff = build_auto_handoff(upto, key)
    return DaySession(
        project_key=key,
        session_id=session_id,
        title=session_title(events),
        started=_local_iso(activity[0].ts, zone),
        last_active=_local_iso(activity[-1].ts, zone),
        files=tuple(_day_files(day_events)),
        next_steps=handoff.next_steps if handoff is not None else (),
    )


def _day_files(events: Sequence[Event]) -> List[str]:
    if not events:
        return []
    cwd = PurePath(events[0].cwd)
    found: List[str] = []
    for event in events:
        if event.kind is not EventKind.TOOL_RESULT or event.tool_ok is False:
            continue
        flat = _WHITESPACE_RUN.sub(" ", event.file_path or "").strip()
        if not flat:
            continue
        path = PurePath(flat)
        shown = str(path.relative_to(cwd)) if cwd in path.parents else str(path)
        if shown not in found:
            found.append(shown)
    return found


def _local_iso(ts: str, zone: ZoneInfo) -> str:
    return parse_ts(ts).astimezone(zone).isoformat(timespec="seconds")


def _block(heading: str, items: Sequence[str]) -> List[str]:
    if not items:
        return []
    return [f"- {heading}:"] + [f"  - {item}" for item in items]


def _sort_key(session: DaySession) -> Tuple[str, str, str]:
    return (session.project_key, session.started, session.session_id)
