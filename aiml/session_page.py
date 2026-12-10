from __future__ import annotations

import re
from pathlib import Path, PurePath
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from aiml.event import Event, EventKind, parse_ts
from aiml.frontmatter import render_frontmatter
from aiml.identity import ProjectIdentity
from aiml.storage import MemoryPaths, confine

SUBAGENT_PROMPT_PREAMBLE = "You are a subagent spawned by another session."

_MARKUP_TAG = re.compile(r"[A-Za-z0-9_/-]{1,64}")
_SCAFFOLDING_STARTS = frozenset("\u250c\u251c\u2514\u2500\u2502\u256d\u2570\u279c\u276f")
_WHITESPACE_RUN = re.compile(r"\s+")
_ELLIPSIS = "\u2026"
_TITLE_MAX_CHARS = 80
_PROMPT_MAX_CHARS = 500
_PROMPTS_MAX_BYTES = 65536
_FILES_MAX_BYTES = 32768
_TOOLS_MAX_BYTES = 8192


def is_markup_block(text: str) -> bool:
    stripped = text.strip()
    if not stripped.startswith("<"):
        return False
    closing = stripped.find(">")
    if closing < 0:
        return False
    return _MARKUP_TAG.fullmatch(stripped[1:closing]) is not None


def is_scaffolding(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if is_markup_block(stripped):
        return True
    return stripped[0] in _SCAFFOLDING_STARTS


def user_prompts(events: Sequence[Event]) -> List[Event]:
    return [
        event
        for event in events
        if event.kind is EventKind.USER_PROMPT and event.subagent_id is None and _has_text(event)
    ]


def last_reply(events: Sequence[Event]) -> Optional[Event]:
    for event in reversed(events):
        if (
            event.kind is EventKind.ASSISTANT_TEXT
            and event.subagent_id is None
            and not event.stop_hook_active
            and _has_text(event)
        ):
            return event
    return None


def session_title(events: Sequence[Event]) -> str:
    first = _first_event(events)
    for event in user_prompts(events):
        title = _title_from_prompt(event.text or "")
        if title is not None:
            return _cut(title, _TITLE_MAX_CHARS)
    return f"Session {first.session_id[:8]}"


def files_touched(events: Sequence[Event]) -> List[str]:
    if not events:
        return []
    cwd = PurePath(events[0].cwd)
    found: List[str] = []
    for event in events:
        if event.kind is not EventKind.TOOL_RESULT or event.subagent_id is not None or event.tool_ok is False:
            continue
        flat = _collapse(event.file_path or "")
        if not flat:
            continue
        shown = _relative_to(PurePath(flat), cwd)
        if shown not in found:
            found.append(shown)
    return found


def render_session_page(events: Sequence[Event], identity: ProjectIdentity) -> str:
    first = _first_event(events)
    meta: Dict[str, Any] = {
        "title": session_title(events),
        "kind": "session",
        "tier": "episodic",
        "session_id": first.session_id,
        "agent": first.agent,
        "started": first.ts,
        "last_active": _last_active(events),
    }
    ended = _ended_at(events)
    if ended is not None:
        meta["ended"] = ended
    sections = [
        _section("Prompts", _prompt_lines(events)),
        _section("Files touched", _file_lines(events)),
        _section("Tools", _tool_lines(events)),
        _section("Last reply", _reply_lines(events)),
    ]
    return render_frontmatter(meta, "\n\n".join(section for section in sections if section))


def session_page_path(paths: MemoryPaths, project_key: str, events: Sequence[Event]) -> Path:
    first = _first_event(events)
    day = parse_ts(first.ts).strftime("%Y-%m-%d")
    return confine(paths.root, paths.sessions_dir(project_key) / f"{day}-{first.session_id[:8]}.md")


def _first_event(events: Sequence[Event]) -> Event:
    if not events:
        raise ValueError("a session needs at least one event")
    return events[0]


def _has_text(event: Event) -> bool:
    return bool(event.text and event.text.strip())


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + _ELLIPSIS


def _title_from_prompt(text: str) -> Optional[str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    if lines[0] != SUBAGENT_PROMPT_PREAMBLE:
        return None if is_scaffolding(lines[0]) else lines[0]
    for line in lines[1:]:
        if line != SUBAGENT_PROMPT_PREAMBLE and not is_scaffolding(line):
            return line
    return None


def _relative_to(path: PurePath, cwd: PurePath) -> str:
    if cwd in path.parents:
        return str(path.relative_to(cwd))
    return str(path)


def _last_main_event(events: Sequence[Event]) -> Optional[Event]:
    for event in reversed(events):
        if event.subagent_id is None:
            return event
    return None


def _last_active(events: Sequence[Event]) -> str:
    last = _last_main_event(events)
    return _first_event(events).ts if last is None else last.ts


def _ended_at(events: Sequence[Event]) -> Optional[str]:
    last = _last_main_event(events)
    if last is None or last.kind is not EventKind.SESSION_END:
        return None
    return last.ts


def _collapse(text: str) -> str:
    return _WHITESPACE_RUN.sub(" ", text).strip()


def _prompt_line(event: Event) -> str:
    return _cut(_collapse(event.text or ""), _PROMPT_MAX_CHARS)


def _take_within(lines: Iterable[str], max_bytes: int) -> List[str]:
    kept: List[str] = []
    used = 0
    for line in lines:
        size = len(line.encode("utf-8")) + 1
        if used + size > max_bytes:
            break
        kept.append(line)
        used += size
    return kept


def _prompt_lines(events: Sequence[Event]) -> List[str]:
    prompts = user_prompts(events)
    newest_first = (f"{number}. {_prompt_line(prompts[number - 1])}" for number in range(len(prompts), 0, -1))
    kept = _take_within(newest_first, _PROMPTS_MAX_BYTES)
    kept.reverse()
    return _with_earlier_count(kept, len(prompts), "prompts")


def _file_lines(events: Sequence[Event]) -> List[str]:
    found = files_touched(events)
    kept = _take_within((f"- {path}" for path in reversed(found)), _FILES_MAX_BYTES)
    kept.reverse()
    return _with_earlier_count(kept, len(found), "files")


def _tool_lines(events: Sequence[Event]) -> List[str]:
    counts = _tool_counts(events)
    kept = _take_within((_tool_line(name, total, failed) for name, total, failed in counts), _TOOLS_MAX_BYTES)
    if len(kept) < len(counts):
        kept.append(f"- {len(counts) - len(kept)} more tools omitted to fit.")
    return kept


def _with_earlier_count(kept: List[str], total: int, noun: str) -> List[str]:
    if len(kept) == total:
        return kept
    return [f"- {total - len(kept)} earlier {noun} omitted to fit."] + kept


def _tool_counts(events: Sequence[Event]) -> List[Tuple[str, int, int]]:
    totals: Dict[str, List[int]] = {}
    for event in events:
        if event.kind is not EventKind.TOOL_RESULT or event.subagent_id is not None:
            continue
        name = _collapse(event.tool or "")
        if not name:
            continue
        counts = totals.setdefault(name, [0, 0])
        counts[0] += 1
        if event.tool_ok is False:
            counts[1] += 1
    return [(name, counts[0], counts[1]) for name, counts in sorted(totals.items())]


def _tool_line(name: str, total: int, failed: int) -> str:
    if failed > 0:
        return f"- {name}: {total} ({failed} failed)"
    return f"- {name}: {total}"


def _reply_lines(events: Sequence[Event]) -> List[str]:
    found = last_reply(events)
    if found is None:
        return []
    return [_escape_heading(line) for line in (found.text or "").strip().splitlines()]


def _escape_heading(line: str) -> str:
    if line.lstrip().startswith("##"):
        return "\\" + line
    return line


def _section(heading: str, lines: List[str]) -> str:
    if not lines:
        return ""
    return f"## {heading}\n" + "\n".join(lines)
