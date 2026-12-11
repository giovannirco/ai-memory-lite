from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from aiml import health
from aiml.event import Event, EventKind, parse_ts
from aiml.frontmatter import FrontmatterError, parse_frontmatter, render_frontmatter
from aiml.redact import Redactor
from aiml.session_page import files_touched, is_markup_block, last_reply, user_prompts
from aiml.storage import ConfinementError, MemoryPaths, confine, ensure_dir, write_atomic

HANDOFF_ACTIVE_WINDOW_MINUTES = 10

_PROMPT_CAP_CHARS = 1500
_FILES_TOUCHED_MAX = 20
_ELLIPSIS = "…"
_ACK_PHRASES = ("ok", "okay", "okk", "k", "kk", "thanks", "thank you", "thx", "ty", "got it", "done",
                "great", "nice", "cool", "perfect", "sure", "sounds good", "will do", "understood",
                "好的", "好", "嗯", "谢谢", "收到", "明白",
                "了解", "可以的")
_QUESTION_MARKS = ("?", "？")
_SUMMARY_HEADING = "## Summary"
_OPEN_QUESTIONS = "open_questions"
_NEXT_STEPS = "next_steps"
_FILES_TOUCHED = "files_touched"
_LIST_HEADINGS = {
    "## Open questions": _OPEN_QUESTIONS,
    "## Next steps": _NEXT_STEPS,
    "## Files touched": _FILES_TOUCHED,
}
_BULLET = "- "
_META_KEYS = ("id", "kind", "session_id", "agent", "created", "updated")
_KINDS = ("auto", "manual")
_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,160}")
_FILE_SUFFIX = ".md"
_HEADING_LIKE = re.compile(r"[\s\\]*##")
_ESCAPE = "\\"
_CONTINUATION = "  "


class HandoffError(Exception):
    pass


@dataclass(frozen=True)
class Handoff:
    id: str
    project_key: str
    session_id: str
    agent: str
    kind: str
    created: str
    updated: str
    summary: str
    open_questions: Tuple[str, ...]
    next_steps: Tuple[str, ...]
    files_touched: Tuple[str, ...]


def build_auto_handoff(events: Sequence[Event], project_key: str) -> Optional[Handoff]:
    main = [event for event in events if event.subagent_id is None]
    if not any(event.kind in (EventKind.USER_PROMPT, EventKind.TOOL_RESULT) for event in main):
        return None
    ended = main[-1].kind is EventKind.SESSION_END
    prompts = [(event.text or "").strip() for event in user_prompts(events) if not is_markup_block(event.text or "")]
    first = events[0]
    return Handoff(
        id=f"auto-{first.session_id}",
        project_key=project_key,
        session_id=first.session_id,
        agent=first.agent,
        kind="auto",
        created=first.ts,
        updated=events[-1].ts,
        summary=_auto_summary(events, prompts, ended, len(main)),
        open_questions=_auto_open_questions(main, prompts, ended),
        next_steps=_auto_next_steps(main),
        files_touched=tuple(files_touched(events)[-_FILES_TOUCHED_MAX:]),
    )


def build_manual_handoff(text: str, project_key: str, session_id: str, agent: str, now: str,
                         redactor: Redactor) -> Handoff:
    summary_lines: List[str] = []
    lists: Dict[str, List[str]] = {_OPEN_QUESTIONS: [], _NEXT_STEPS: [], _FILES_TOUCHED: []}
    section: Optional[str] = None
    for line in redactor.scrub(text).splitlines():
        heading = line.strip()
        if heading == _SUMMARY_HEADING:
            section = None
            continue
        if heading in _LIST_HEADINGS:
            section = _LIST_HEADINGS[heading]
            continue
        if section is not None and line.startswith(_BULLET):
            item = line[len(_BULLET):].strip()
            if item:
                lists[section].append(item)
            continue
        summary_lines.append(line)
    summary = "\n".join(summary_lines).strip()
    if not summary:
        raise HandoffError("handoff text is empty")
    stamp = now.replace("-", "").replace(":", "")
    return Handoff(
        id=f"manual-{stamp}-{session_id[:8]}",
        project_key=project_key,
        session_id=session_id,
        agent=agent,
        kind="manual",
        created=now,
        updated=now,
        summary=summary,
        open_questions=tuple(lists[_OPEN_QUESTIONS]),
        next_steps=tuple(lists[_NEXT_STEPS]),
        files_touched=tuple(lists[_FILES_TOUCHED]),
    )


def _cap(text: str) -> str:
    if len(text) <= _PROMPT_CAP_CHARS:
        return text
    return text[:_PROMPT_CAP_CHARS] + _ELLIPSIS


def _is_acknowledgment(text: str) -> bool:
    lowered = text.lower().strip()
    if not lowered:
        return True
    if len(lowered) > 20:
        return False
    if lowered in _ACK_PHRASES:
        return True
    parts = [part.strip() for part in re.split(r"[,.，。!]+", lowered)]
    return all(part == "" or part in _ACK_PHRASES for part in parts)


def _auto_summary(events: Sequence[Event], prompts: List[str], ended: bool, main_count: int) -> str:
    if not prompts:
        summary = f"{'Session ended' if ended else 'Turn checkpoint'}; {main_count} events recorded."
    elif len(prompts) == 1 or prompts[0] == prompts[-1]:
        summary = f"Session focused on: {_cap(prompts[0])}"
    else:
        summary = f"Started: {_cap(prompts[0])}\n\nLast: {_cap(prompts[-1])}"
    found = last_reply(events)
    if found is not None:
        summary += f"\n\nLatest assistant response: {(found.text or '').strip()}"
    return summary


def _auto_open_questions(main: List[Event], prompts: List[str], ended: bool) -> Tuple[str, ...]:
    last = prompts[-1] if prompts else None
    if not ended:
        if last is None or _is_acknowledgment(last):
            return ()
        return (f"Continue from last request: {_cap(last)}",)
    if last is not None and last.endswith(_QUESTION_MARKS):
        return (f"Unresolved question: {_cap(last)}",)
    if _ended_while_working_with_files(main):
        return ("Session ended without a normal stop while working with files",
                "Check the working tree for uncommitted or unverified changes")
    if last is not None and not _is_acknowledgment(last):
        return (f"Continue from: {_cap(last)}",)
    return ()


def _ended_while_working_with_files(main: List[Event]) -> bool:
    if any(event.kind is EventKind.ASSISTANT_TEXT for event in main):
        return False
    results = [event for event in main if event.kind is EventKind.TOOL_RESULT]
    return bool(results) and bool(results[-1].file_path)


def _auto_next_steps(main: List[Event]) -> Tuple[str, ...]:
    names = sorted({event.tool for event in main if event.kind is EventKind.TOOL_RESULT and event.tool})
    if not names:
        return ()
    return (f"Tools used: {', '.join(names)}",)


def render_handoff(handoff: Handoff) -> str:
    meta: Dict[str, Any] = {
        "id": handoff.id,
        "kind": handoff.kind,
        "session_id": handoff.session_id,
        "agent": handoff.agent,
        "created": handoff.created,
        "updated": handoff.updated,
    }
    sections = ["\n".join([_SUMMARY_HEADING] + [_escape_line(line) for line in handoff.summary.split("\n")])]
    for heading, field in _LIST_HEADINGS.items():
        items: Tuple[str, ...] = getattr(handoff, field)
        if items:
            sections.append("\n".join([heading] + [_render_item(item) for item in items]))
    return render_frontmatter(meta, "\n\n".join(sections))


def parse_handoff(text: str, project_key: str = "") -> Handoff:
    try:
        meta, body = parse_frontmatter(text)
    except FrontmatterError as error:
        raise HandoffError(f"handoff frontmatter is malformed: {error}") from error
    if not meta:
        raise HandoffError("handoff has no frontmatter")
    values = _read_meta(meta)
    summary, lists = _parse_sections(body)
    return Handoff(
        id=values["id"],
        project_key=project_key,
        session_id=values["session_id"],
        agent=values["agent"],
        kind=values["kind"],
        created=values["created"],
        updated=values["updated"],
        summary=summary,
        open_questions=tuple(lists[_OPEN_QUESTIONS]),
        next_steps=tuple(lists[_NEXT_STEPS]),
        files_touched=tuple(lists[_FILES_TOUCHED]),
    )


def write_open(paths: MemoryPaths, handoff: Handoff) -> Path:
    path = _open_file(paths, handoff.project_key, handoff.id)
    write_atomic(path, render_handoff(handoff))
    return path


def list_open(paths: MemoryPaths, project_key: str) -> List[Handoff]:
    try:
        directory = paths.handoffs_open_dir(project_key)
    except ConfinementError as error:
        health.log_error(paths, "handoff:list", error)
        return []
    if not directory.is_dir():
        return []
    handoffs = []
    for path in sorted(directory.glob("*" + _FILE_SUFFIX)):
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise HandoffError(f"not a regular file: {path}")
            text = path.read_text(encoding="utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            continue
        except (OSError, HandoffError) as error:
            health.log_error(paths, "handoff:list", error)
            continue
        try:
            handoff = parse_handoff(text, project_key)
        except HandoffError:
            continue
        if handoff.id + _FILE_SUFFIX == path.name:
            handoffs.append(handoff)
    return handoffs


def select_for_session(paths: MemoryPaths, project_key: str, session_id: str, now: datetime) -> Optional[Handoff]:
    window = timedelta(minutes=HANDOFF_ACTIVE_WINDOW_MINUTES)
    candidates = [
        handoff for handoff in list_open(paths, project_key)
        if handoff.session_id != session_id
        and not (handoff.kind == "auto" and now - parse_ts(handoff.updated) < window)
    ]
    candidates.sort(key=lambda handoff: handoff.updated, reverse=True)
    candidates.sort(key=lambda handoff: handoff.kind != "manual")
    return candidates[0] if candidates else None


def claim(paths: MemoryPaths, handoff: Handoff) -> bool:
    if not _is_valid_id(handoff.id):
        return False
    source = _open_file(paths, handoff.project_key, handoff.id)
    claimed_dir = paths.handoffs_claimed_dir(handoff.project_key)
    ensure_dir(claimed_dir)
    target = confine(paths.root, claimed_dir / (handoff.id + _FILE_SUFFIX))
    try:
        os.rename(str(source), str(target))
    except FileNotFoundError:
        return False
    return True


def cancel(paths: MemoryPaths, project_key: str, handoff_id: str) -> bool:
    if not _is_valid_id(handoff_id):
        return False
    try:
        _open_file(paths, project_key, handoff_id).unlink()
    except FileNotFoundError:
        return False
    return True


def _read_meta(meta: Dict[str, Any]) -> Dict[str, str]:
    values: Dict[str, str] = {}
    for key in _META_KEYS:
        value = meta.get(key)
        if not isinstance(value, str):
            raise HandoffError(f"handoff field {key!r} is missing or not text")
        values[key] = value
    if not _is_valid_id(values["id"]):
        raise HandoffError(f"invalid handoff id: {values['id']!r}")
    if values["kind"] not in _KINDS:
        raise HandoffError(f"unknown handoff kind: {values['kind']!r}")
    for key in ("created", "updated"):
        try:
            parse_ts(values[key])
        except ValueError as error:
            raise HandoffError(f"handoff field {key!r}: {error}") from error
    return values


def _is_valid_id(handoff_id: str) -> bool:
    return isinstance(handoff_id, str) and _ID_PATTERN.fullmatch(handoff_id) is not None


def _open_file(paths: MemoryPaths, project_key: str, handoff_id: str) -> Path:
    if not _is_valid_id(handoff_id):
        raise HandoffError(f"invalid handoff id: {handoff_id!r}")
    return confine(paths.root, paths.handoffs_open_dir(project_key) / (handoff_id + _FILE_SUFFIX))


def _render_item(item: str) -> str:
    first, *rest = item.split("\n")
    return "\n".join([_BULLET + first] + [_CONTINUATION + _escape_line(line) for line in rest])


def _escape_line(line: str) -> str:
    if _HEADING_LIKE.match(line):
        return _ESCAPE + line
    return line


def _unescape_line(line: str) -> str:
    if line.startswith(_ESCAPE) and _HEADING_LIKE.match(line, len(_ESCAPE)):
        return line[len(_ESCAPE):]
    return line


def _parse_sections(body: str) -> Tuple[str, Dict[str, List[str]]]:
    summary_lines: List[str] = []
    lists: Dict[str, List[str]] = {field: [] for field in _LIST_HEADINGS.values()}
    section: Optional[str] = None
    for line in body.split("\n"):
        if line == _SUMMARY_HEADING:
            section = _SUMMARY_HEADING
            continue
        if line in _LIST_HEADINGS:
            section = _LIST_HEADINGS[line]
            continue
        if section == _SUMMARY_HEADING:
            summary_lines.append(_unescape_line(line))
            continue
        if section is not None and line.startswith(_BULLET):
            lists[section].append(line[len(_BULLET):])
            continue
        if section is not None and lists[section] and line.startswith(_CONTINUATION):
            lists[section][-1] += "\n" + _unescape_line(line[len(_CONTINUATION):])
            continue
        if line.strip():
            raise HandoffError(f"unexpected line in handoff: {line!r}")
    return "\n".join(summary_lines).rstrip("\n"), lists
