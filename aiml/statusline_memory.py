from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from aiml import capture, distill, health, pages
from aiml.adapters.claude_code import ClaudeCodeAdapter
from aiml.brief import UNTRUSTED_OPEN
from aiml.config import Config
from aiml.event import SESSION_ID_PATTERN
from aiml.identity import ProjectIdentity, resolve_project, slugify_key
from aiml.statusline import BLUE, DIM, GREEN, GREY, ORANGE, RED, RESET, YELLOW, escape_label, format_ago
from aiml.storage import MemoryPaths, read_json

RAW_SCAN_MAX_BYTES = 64 * 1024 * 1024
RAW_CHUNK_BYTES = 1024 * 1024

_MARKER = UNTRUSTED_OPEN.encode("utf-8")
_TOOL_RESULT = b'"kind":"tool_result"'


@dataclass(frozen=True)
class RawStats:
    lines: int
    complete: bool
    recalls: int
    mtime: float


@dataclass(frozen=True)
class Context:
    config: Config
    paths: MemoryPaths
    now: float
    tool_dir: Path
    identity: Optional[ProjectIdentity]
    captured: bool
    state: Dict[str, Any]
    key: Optional[str]
    raw: Optional[RawStats]


def _recalls_in(block: bytes) -> int:
    count = 0
    position = block.find(_MARKER)
    while position >= 0:
        start = block.rfind(b"\n", 0, position) + 1
        end = block.find(b"\n", position)
        end = len(block) if end < 0 else end
        if _TOOL_RESULT in block[start:end]:
            count += 1
        position = block.find(_MARKER, end)
    return count


def scan_raw(path: Path) -> Optional[RawStats]:
    """Count the event lines of a raw session file and the memory reads among its tool results, within a byte cap."""
    try:
        descriptor = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return None
        lines = recalls = read = 0
        carry = b""
        while read < RAW_SCAN_MAX_BYTES:
            chunk = os.read(descriptor, min(RAW_CHUNK_BYTES, RAW_SCAN_MAX_BYTES - read))
            if not chunk:
                break
            read += len(chunk)
            block = carry + chunk
            cut = block.rfind(b"\n") + 1
            whole, carry = block[:cut], block[cut:]
            lines += whole.count(b"\n")
            recalls += _recalls_in(whole)
        complete = read >= info.st_size
    finally:
        os.close(descriptor)
    return RawStats(lines=lines, complete=complete, recalls=recalls, mtime=info.st_mtime)


def _capture_part(context: Context) -> str:
    if context.identity is None:
        return ""
    if not context.captured:
        return "%s◇off%s" % (DIM, RESET)
    return "%s◆%s%s" % (GREEN, escape_label(context.identity.key), RESET)


def _raw_part(context: Context) -> str:
    raw = context.raw
    if raw is None:
        return ""
    return "%s●%d%s %s%s" % (GREY, raw.lines, "" if raw.complete else "+", format_ago(raw.mtime, context.now), RESET)


def _brief_part(context: Context) -> str:
    return "%s✓%s" % (GREEN, RESET) if context.state.get("brief_shown") is True else ""


def _recall_part(context: Context) -> str:
    if context.raw is None or context.raw.recalls <= 0:
        return ""
    return "%s⌕%d%s" % (BLUE, context.raw.recalls, RESET)


def _worklog_part(context: Context) -> str:
    if not isinstance(context.state.get("worklog_task"), str):
        return ""
    seen = context.state.get("worklog_events_seen")
    since = 0
    if context.raw is not None and isinstance(seen, int) and not isinstance(seen, bool):
        since = context.raw.lines - seen
    return "%s✎%s%s" % (GREEN, "%d" % since if since > 0 else "", RESET)


def _distill_part(context: Context) -> str:
    waiting, running = distill.queue_status(context.paths, datetime.fromtimestamp(context.now, timezone.utc))
    shown: List[str] = []
    if waiting > 0:
        shown.append("%s⚗%d%s" % (YELLOW, waiting, RESET))
    if running:
        shown.append("%s⚗▸%s" % (ORANGE, RESET))
    return " ".join(shown)


def _pending_part(context: Context) -> str:
    counts = {key: _attempt(lambda: len(pages.pending_ids(context.paths, key)), 0)
              for key in capture.list_project_keys(context.paths)}
    total = sum(counts.values())
    if total == 0:
        return ""
    here = counts.get(context.key, 0) if context.key is not None else 0
    shown = "%d" % here if here == total else "%d/%d" % (here, total)
    return "%s📥%s%s" % (YELLOW, shown, RESET)


def _handoff_part(context: Context) -> str:
    if context.key is None:
        return ""
    try:
        with os.scandir(context.paths.handoffs_open_dir(context.key)) as entries:
            count = sum(1 for entry in entries if entry.name.endswith(".md") and entry.is_file(follow_symlinks=False))
    except FileNotFoundError:
        return ""
    return "%s⇄%d%s" % (BLUE, count, RESET) if count > 0 else ""


def _errors_part(context: Context) -> str:
    count = health.read_new_errors(context.paths)
    return "%s⚠%d%s" % (RED, count, RESET) if count > 0 else ""


def _outdated_part(context: Context) -> str:
    return "%s⬆%s" % (ORANGE, RESET) if ClaudeCodeAdapter().install_outdated(context.tool_dir, context.config) else ""


PARTS: Sequence[str] = ("_capture_part", "_raw_part", "_brief_part", "_recall_part", "_worklog_part",
                        "_distill_part", "_pending_part", "_handoff_part", "_errors_part", "_outdated_part")


def _attempt(step: Callable[[], Any], fallback: Any) -> Any:
    try:
        return step()
    except Exception:
        return fallback


def _valid_session(session_id: str) -> bool:
    return re.fullmatch(SESSION_ID_PATTERN, session_id) is not None


def _context(config: Config, cwd: str, session_id: str, now: float, tool_dir: Path) -> Context:
    paths = MemoryPaths(config.memory_root)
    identity: Optional[ProjectIdentity] = _attempt(lambda: resolve_project(Path(cwd), config.projects), None) \
        if cwd else None
    captured = identity is not None and _attempt(lambda: capture.is_captured(identity, Path(cwd), config), False)
    state: Dict[str, Any] = {}
    if _valid_session(session_id):
        state = _attempt(lambda: read_json(paths.session_state_file(session_id), {}), {})
    stored = state.get("project_key")
    key = stored if isinstance(stored, str) and slugify_key(stored) == stored else None
    raw = None
    if key is not None:
        raw = _attempt(lambda: scan_raw(paths.raw_file(key, session_id)), None)
    elif identity is not None:
        key = identity.key
    return Context(config=config, paths=paths, now=now, tool_dir=tool_dir, identity=identity, captured=captured,
                   state=state, key=key, raw=raw)


def segment(config: Config, cwd: str, session_id: str, now: float, tool_dir: Path) -> str:
    """The ai-memory-lite part of the status line; reads memory state only and leaves out any part that fails."""
    context = _context(config, cwd, session_id, now, tool_dir)
    shown: List[str] = []
    for name in PARTS:
        part: Callable[[Context], str] = globals()[name]
        text = _attempt(lambda: part(context), "")
        if text:
            shown.append(text)
    return " ".join(shown)
