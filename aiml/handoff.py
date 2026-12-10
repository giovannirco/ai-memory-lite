from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from aiml.event import Event, EventKind
from aiml.redact import Redactor
from aiml.session_page import files_touched, is_markup_block, last_reply, user_prompts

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
