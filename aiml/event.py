from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Optional

SESSION_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_TS_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
_REQUIRED_STRING_FIELDS = ("agent", "session_id", "cwd", "ts")
_OPTIONAL_STRING_FIELDS = ("source", "text", "tool", "file_path", "subagent_id")


class EventKind(str, Enum):
    SESSION_START = "session_start"
    USER_PROMPT = "user_prompt"
    TOOL_RESULT = "tool_result"
    ASSISTANT_TEXT = "assistant_text"
    PRE_COMPACT = "pre_compact"
    SESSION_END = "session_end"


@dataclass(frozen=True)
class Event:
    kind: EventKind
    agent: str
    session_id: str
    cwd: str
    ts: str
    source: Optional[str] = None
    text: Optional[str] = None
    tool: Optional[str] = None
    tool_ok: Optional[bool] = None
    file_path: Optional[str] = None
    subagent_id: Optional[str] = None
    stop_hook_active: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.session_id, str) or re.fullmatch(SESSION_ID_PATTERN, self.session_id) is None:
            raise ValueError(f"unsafe session id: {self.session_id!r}")
        parse_ts(self.ts)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime(_TS_FORMAT)


def parse_ts(ts: str) -> datetime:
    if not isinstance(ts, str) or re.fullmatch(_TS_PATTERN, ts) is None:
        raise ValueError(f"timestamp is not YYYY-MM-DDTHH:MM:SSZ: {ts!r}")
    return datetime.strptime(ts, _TS_FORMAT).replace(tzinfo=timezone.utc)


def event_to_json(event: Event) -> str:
    data: Dict[str, Any] = {}
    for field in dataclasses.fields(event):
        value = getattr(event, field.name)
        if value is None:
            continue
        if field.name == "stop_hook_active" and not value:
            continue
        data[field.name] = value.value if isinstance(value, EventKind) else value
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def event_from_json(line: str) -> Event:
    try:
        data = json.loads(line)
    except RecursionError as err:
        raise ValueError("event line is nested too deeply") from err
    if not isinstance(data, dict):
        raise ValueError("event line is not a json object")
    kind = data.get("kind")
    if not isinstance(kind, str):
        raise ValueError("event kind is missing or not a string")
    values: Dict[str, Any] = {"kind": EventKind(kind)}
    for name in _REQUIRED_STRING_FIELDS:
        value = data.get(name)
        if not isinstance(value, str):
            raise ValueError(f"event field {name} is missing or not a string")
        values[name] = value
    for name in _OPTIONAL_STRING_FIELDS:
        value = data.get(name)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"event field {name} is not a string")
        values[name] = value
    tool_ok = data.get("tool_ok")
    if tool_ok is not None and not isinstance(tool_ok, bool):
        raise ValueError("event field tool_ok is not a boolean")
    values["tool_ok"] = tool_ok
    stop_hook_active = data.get("stop_hook_active", False)
    if not isinstance(stop_hook_active, bool):
        raise ValueError("event field stop_hook_active is not a boolean")
    values["stop_hook_active"] = stop_hook_active
    return Event(**values)
