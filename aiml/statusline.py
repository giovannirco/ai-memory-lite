from __future__ import annotations

import json
import math
import os
import re
import stat
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence

from aiml import gitrepo, statusline_command
from aiml.config import Config, load_config

STDIN_MAX_BYTES = 1048576
TRANSCRIPT_TAIL_BYTES = 262144
GIT_TIMEOUT_SECONDS = 0.5
EXTRA_TIMEOUT_SECONDS = 1.0
LABEL_MAX_CHARS = 200
DEFAULT_CONTEXT_SIZE = 200000
BAR_CELLS = 10
TOOL_DIR = Path(__file__).resolve().parent.parent

RESET = "\x1b[0m"
DIM = "\x1b[2m"
BOLD = "\x1b[1m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
ORANGE = "\x1b[38;5;208m"
RED = "\x1b[31m"
BLUE = "\x1b[38;5;75m"
GREY = "\x1b[38;5;245m"

_HIDDEN_CATEGORIES = ("Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp")
_PR_GLYPHS = {"approved": "✓", "changes_requested": "✗", "commented": "✎", "pending": "⊘", "": "⊘"}
_STAMP = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(\.[0-9]+)?Z")


@dataclass(frozen=True)
class Inputs:
    model: str
    cwd: str
    session_id: str
    transcript: str
    worktree: str
    session_name: str
    style: str
    agent: str
    effort: str
    thinking: bool
    pr_number: int
    pr_state: str
    pct: int
    context_size: int
    tokens: int
    cost: float
    duration_ms: float
    api_ms: float
    five_hour: Optional[int]
    seven_day: Optional[int]
    five_hour_reset: int
    seven_day_reset: int


def escape_label(text: str, limit: int = LABEL_MAX_CHARS) -> str:
    """Show control, format and other hidden characters as escapes so a label cannot move the cursor or recolour."""
    return "".join(character.encode("unicode_escape").decode("ascii")
                   if unicodedata.category(character) in _HIDDEN_CATEGORIES else character
                   for character in text[:limit])


def _get(payload: Any, *keys: str) -> Any:
    value = payload
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _floor(value: Any, default: int) -> int:
    number = _number(value)
    return default if number is None else int(math.floor(number))


def _optional_floor(value: Any) -> Optional[int]:
    number = _number(value)
    return None if number is None else int(math.floor(number))


def read_inputs(payload: Any) -> Inputs:
    model = _get(payload, "model", "display_name")
    cwd = _get(payload, "workspace", "current_dir")
    return Inputs(
        model=model if isinstance(model, str) else "?",
        cwd=cwd if isinstance(cwd, str) else _text(_get(payload, "cwd")),
        session_id=_text(_get(payload, "session_id")),
        transcript=_text(_get(payload, "transcript_path")),
        worktree=_text(_get(payload, "workspace", "git_worktree")),
        session_name=_text(_get(payload, "session_name")),
        style=_text(_get(payload, "output_style", "name")),
        agent=_text(_get(payload, "agent", "name")),
        effort=_text(_get(payload, "effort", "level")),
        thinking=_get(payload, "thinking", "enabled") is True,
        pr_number=_floor(_get(payload, "pr", "number"), 0),
        pr_state=_text(_get(payload, "pr", "review_state")),
        pct=_floor(_get(payload, "context_window", "used_percentage"), 0),
        context_size=_floor(_get(payload, "context_window", "context_window_size"), DEFAULT_CONTEXT_SIZE),
        tokens=_floor(_get(payload, "context_window", "total_input_tokens"), 0),
        cost=_number(_get(payload, "cost", "total_cost_usd")) or 0.0,
        duration_ms=_number(_get(payload, "cost", "total_duration_ms")) or 0.0,
        api_ms=_number(_get(payload, "cost", "total_api_duration_ms")) or 0.0,
        five_hour=_optional_floor(_get(payload, "rate_limits", "five_hour", "used_percentage")),
        seven_day=_optional_floor(_get(payload, "rate_limits", "seven_day", "used_percentage")),
        five_hour_reset=_floor(_get(payload, "rate_limits", "five_hour", "resets_at"), 0),
        seven_day_reset=_floor(_get(payload, "rate_limits", "seven_day", "resets_at"), 0),
    )


def format_tokens(count: int) -> str:
    if count >= 1000000:
        return "%d.%dM" % (count // 1000000, (count % 1000000) // 100000)
    if count >= 1000:
        return "%dk" % (count // 1000)
    return "%d" % count


def format_cost(cost: float) -> str:
    text = repr(cost)
    if "e" in text or "E" in text:
        text = "%.10f" % cost
    whole, _, fraction = text.partition(".")
    return "$%s.%s" % (whole, (fraction + "00")[:2])


def _span(seconds: int) -> str:
    days, hours, minutes = seconds // 86400, (seconds % 86400) // 3600, (seconds % 3600) // 60
    if days > 0:
        return "%dd%dh" % (days, hours)
    if hours > 0:
        return "%dh%dm" % (hours, minutes)
    return "%dm" % minutes


def format_eta(target: int, now: float) -> str:
    if target <= 0:
        return ""
    delta = target - int(now)
    return "now" if delta <= 0 else _span(delta)


def format_ago(moment: float, now: float) -> str:
    if moment == 0:
        return ""
    delta = max(int(now) - int(moment), 0)
    return "now" if delta < 60 else _span(delta)


def _context_colour(pct: int) -> str:
    if pct >= 90:
        return RED
    if pct >= 75:
        return ORANGE
    if pct >= 50:
        return YELLOW
    return GREEN


def _session_name_part(inputs: Inputs, now: float) -> str:
    if not inputs.session_name:
        return ""
    return "%s%s❯%s " % (DIM, escape_label(inputs.session_name), RESET)


def _model_part(inputs: Inputs, now: float) -> str:
    return "%s%s%s%s" % (BLUE, BOLD, escape_label(inputs.model), RESET)


def _meta_part(inputs: Inputs, now: float) -> str:
    meta = ""
    if inputs.effort:
        meta += " %s%s%s" % (DIM, escape_label(inputs.effort), RESET)
    if inputs.thinking:
        meta += "%s✦%s" % (DIM, RESET)
    if inputs.style and inputs.style != "default":
        meta += " %s[%s]%s" % (DIM, escape_label(inputs.style), RESET)
    return meta


def _agent_part(inputs: Inputs, now: float) -> str:
    if not inputs.agent:
        return ""
    return "  %s▸%s%s" % (ORANGE, escape_label(inputs.agent), RESET)


def _folder_part(inputs: Inputs, now: float) -> str:
    name = inputs.cwd.rsplit("/", 1)[-1] or "~"
    return "  %s%s%s" % (DIM, escape_label(name), RESET)


def _branch_part(inputs: Inputs, now: float) -> str:
    if not inputs.cwd:
        return ""
    status = gitrepo.branch_status(Path(inputs.cwd), GIT_TIMEOUT_SECONDS)
    distance = ("↑%d" % status.ahead if status.ahead > 0 else "") + ("↓%d" % status.behind if status.behind > 0 else "")
    return "  %s⎇ %s%s%s%s" % (GREY, escape_label(status.head), "*" if status.dirty else "",
                                " " + distance if distance else "", RESET)


def _worktree_part(inputs: Inputs, now: float) -> str:
    if not inputs.worktree:
        return ""
    return " %s⑂%s%s" % (GREY, escape_label(inputs.worktree.rsplit("/", 1)[-1]), RESET)


def _pr_part(inputs: Inputs, now: float) -> str:
    if inputs.pr_number <= 0:
        return ""
    glyph = _PR_GLYPHS.get(inputs.pr_state, escape_label(inputs.pr_state))
    return "  %sPR#%d %s%s" % (GREY, inputs.pr_number, glyph, RESET)


def _context_part(inputs: Inputs, now: float) -> str:
    colour = _context_colour(inputs.pct)
    filled = min(max((inputs.pct + 5) // 10, 0), BAR_CELLS)
    bar = "█" * filled + "░" * (BAR_CELLS - filled)
    warn = " %s⚠%s" % (RED, RESET) if inputs.pct >= 85 else ""
    return "%s%s%s %s%d%%%s%s %s%s/%s%s" % (colour, bar, RESET, colour, inputs.pct, RESET, warn, DIM,
                                           format_tokens(inputs.tokens), format_tokens(inputs.context_size), RESET)


def _cost_part(inputs: Inputs, now: float) -> str:
    burn = ""
    if inputs.duration_ms > 60000:
        burn = " %s$%.1f/h%s" % (DIM, inputs.cost / (inputs.duration_ms / 3600000), RESET)
    return "  %s%s%s%s" % (GREY, format_cost(inputs.cost), RESET, burn)


def _regular_stat(path: str) -> Optional[os.stat_result]:
    if not path:
        return None
    info = os.stat(path)
    return info if stat.S_ISREG(info.st_mode) else None


def _age_part(inputs: Inputs, now: float) -> str:
    info = _regular_stat(inputs.transcript)
    birth = getattr(info, "st_birthtime", None) if info is not None else None
    if not isinstance(birth, (int, float)) or birth <= 0:
        return ""
    age = format_ago(birth, now)
    return "  %s⧗%s%s" % (DIM, "<1m" if age == "now" else age, RESET)


def _api_part(inputs: Inputs, now: float) -> str:
    if inputs.duration_ms <= 0 or inputs.api_ms <= 0:
        return ""
    share = min(int(inputs.api_ms * 100 // inputs.duration_ms), 100)
    return " %s⚡%d%%%s" % (DIM, share, RESET)


def _limits_part(inputs: Inputs, now: float) -> str:
    limits = ""
    if inputs.five_hour is not None and inputs.five_hour >= 0:
        eta = format_eta(inputs.five_hour_reset, now)
        limits += "  %s5h %d%%%s%s" % (GREY, inputs.five_hour, RESET, " %s%s%s" % (DIM, eta, RESET) if eta else "")
    if inputs.seven_day is not None and inputs.seven_day >= 0:
        eta = format_eta(inputs.seven_day_reset, now)
        limits += " %s· 7d %d%%%s%s" % (GREY, inputs.seven_day, RESET, " %s%s%s" % (DIM, eta, RESET) if eta else "")
    return limits


def _session_id_part(inputs: Inputs, now: float) -> str:
    if not inputs.session_id:
        return ""
    return "  %s⧉ %s%s" % (DIM, escape_label(inputs.session_id), RESET)


def _conversation_stamp(line: bytes) -> Optional[float]:
    try:
        record = json.loads(line.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict):
        return None
    kind = record.get("type")
    if kind == "user":
        if record.get("isMeta") not in (None, False):
            return None
        content = _get(record, "message", "content")
        is_text = isinstance(content, list) and bool(content) and _get(content[0], "type") == "text"
        if not (isinstance(content, str) or is_text):
            return None
    elif kind != "assistant":
        return None
    match = _STAMP.fullmatch(_text(record.get("timestamp")))
    if match is None:
        return None
    return datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def _read_tail(descriptor: int, start: int) -> bytes:
    os.lseek(descriptor, start, os.SEEK_SET)
    chunks: List[bytes] = []
    remaining = TRANSCRIPT_TAIL_BYTES
    while remaining > 0:
        chunk = os.read(descriptor, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def last_message_time(path: str) -> Optional[float]:
    """Newest user prompt or assistant message time in the transcript tail, else the file time, else None."""
    if not path:
        return None
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return None
        start = max(info.st_size - TRANSCRIPT_TAIL_BYTES, 0)
        lines = _read_tail(descriptor, start).split(b"\n")
    finally:
        os.close(descriptor)
    for line in reversed(lines[1:] if start > 0 else lines):
        stamp = _conversation_stamp(line)
        if stamp is not None:
            return stamp
    return info.st_mtime


def _last_part(inputs: Inputs, now: float) -> str:
    try:
        moment = last_message_time(inputs.transcript)
    except (OSError, ValueError):
        moment = None
    shown = now if moment is None else moment
    return "  %s⏱ %s (%s)%s" % (DIM, time.strftime("%H:%M", time.localtime(shown)), format_ago(shown, now), RESET)


Part = Callable[[Inputs, float], str]
LINE_ONE: Sequence[str] = ("_session_name_part", "_model_part", "_meta_part", "_agent_part", "_folder_part",
                           "_branch_part", "_worktree_part", "_pr_part")
LINE_TWO: Sequence[str] = ("_context_part", "_cost_part", "_age_part", "_api_part", "_limits_part",
                           "_session_id_part", "_last_part")


def _joined(names: Sequence[str], inputs: Inputs, now: float) -> str:
    shown: List[str] = []
    for name in names:
        part: Part = globals()[name]
        try:
            shown.append(part(inputs, now))
        except Exception:
            continue
    return "".join(shown)


def render(payload: Any, now: float, segment: str = "", extra: Sequence[str] = ()) -> str:
    """Two status lines for the Claude Code status-line payload; a part that fails is left out."""
    inputs = read_inputs(payload)
    first = _joined(LINE_ONE, inputs, now)
    if segment:
        first += "  " + segment
    return with_extra(first + "\n" + _joined(LINE_TWO, inputs, now), extra)


def with_extra(rendered: str, extra: Sequence[str]) -> str:
    first, _, second = rendered.partition("\n")
    if extra and extra[0]:
        first = extra[0] + " " + first
    if len(extra) > 1 and extra[1]:
        second += "  " + extra[1]
    return first + "\n" + second


def parse_payload(data: bytes) -> Any:
    try:
        return json.loads(data[:STDIN_MAX_BYTES].decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return {}


def _load_config() -> Optional[Config]:
    try:
        return load_config()
    except Exception:
        return None


def _memory_segment(config: Optional[Config], payload: Any, now: float) -> str:
    if config is None:
        return ""
    from aiml import statusline_memory
    try:
        inputs = read_inputs(payload)
        return statusline_memory.segment(config, inputs.cwd, inputs.session_id, now, TOOL_DIR)
    except Exception:
        return ""


def _start_extra(config: Optional[Config]) -> Optional[statusline_command.Running]:
    if config is None or config.statusline_command is None:
        return None
    try:
        return statusline_command.start(config.statusline_command)
    except Exception:
        return None


def _finish_extra(process: Optional[statusline_command.Running], data: bytes, deadline: float) -> List[str]:
    if process is None:
        return []
    try:
        return statusline_command.finish(process, data[:STDIN_MAX_BYTES], deadline)
    except Exception:
        return []


def command_output(data: bytes, now: float) -> str:
    """Render the status line for the raw stdin bytes, with the memory segment and the configured extra lines."""
    deadline = time.monotonic() + EXTRA_TIMEOUT_SECONDS
    payload = parse_payload(data)
    config = _load_config()
    process = _start_extra(config)
    rendered = render(payload, now, segment=_memory_segment(config, payload, now))
    return with_extra(rendered, _finish_extra(process, data, deadline))
