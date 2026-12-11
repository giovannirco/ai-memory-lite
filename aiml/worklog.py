from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path, PurePath
from typing import List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from aiml.capture import list_project_keys, list_session_ids, read_events
from aiml.config import Config
from aiml.event import Event, EventKind, parse_ts
from aiml.handoff import build_auto_handoff
from aiml.session_page import session_title
from aiml.storage import MemoryPaths, confine, ensure_dir, write_atomic

_DAY_FILE_NAME = "_day.md"
_DAY_FILE_NOTICE = "Written by ai-memory-lite from captured sessions on every turn. Edits here are lost."
_ACTIVITY_KINDS = frozenset({EventKind.USER_PROMPT, EventKind.TOOL_RESULT, EventKind.ASSISTANT_TEXT})
_WHITESPACE_RUN = re.compile(r"\s+")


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
    return worklog_root / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"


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
    ensure_dir(folder)
    write_atomic(folder / _DAY_FILE_NAME, render_day_file(day, sessions))
    return day_dir(config.worklog_root, day) / _DAY_FILE_NAME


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
