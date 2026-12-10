from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional, Sequence, Tuple

from aiml.adapters.base import AdapterError
from aiml.brief import INJECTION_HARD_CAP
from aiml.event import SESSION_ID_PATTERN, Event, EventKind

if TYPE_CHECKING:
    from aiml.hooks import HookResult

HOOK_EVENTS = (("SessionStart", "session-start"), ("UserPromptSubmit", "user-prompt-submit"),
               ("PostToolUse", "post-tool-use"), ("PostToolUseFailure", "post-tool-use-failure"),
               ("Stop", "stop"), ("PreCompact", "pre-compact"), ("SessionEnd", "session-end"))
OWN_AGENT_TYPES = ("memory-worklog", "memory-distill")
AGENT_NAME = "claude-code"
LABEL_MAX_CHARS = 200
_CLI_NAMES = frozenset(cli for _, cli in HOOK_EVENTS)
_INJECT_LABELS = {"session-start": "SessionStart", "user-prompt-submit": "UserPromptSubmit"}
_SOURCE_KEYS = {"session-start": "source", "pre-compact": "trigger", "session-end": "reason"}
_SOURCE_KINDS = {
    "session-start": EventKind.SESSION_START,
    "pre-compact": EventKind.PRE_COMPACT,
    "session-end": EventKind.SESSION_END,
}


def _string_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _label(value: Any) -> Optional[str]:
    return value[:LABEL_MAX_CHARS] if isinstance(value, str) else None


def _tool_text(value: Any) -> Optional[str]:
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _prompt_text(value: Any) -> Optional[str]:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return None
    parts = [
        block["text"]
        for block in value
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    return "\n".join(parts) if parts else None


def _subagent_id(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value[:LABEL_MAX_CHARS]
    return None


class ClaudeCodeAdapter:
    name = AGENT_NAME

    def __init__(self, home: Optional[Path] = None, policy_files: Optional[Sequence[Path]] = None) -> None:
        self.home = home if home is not None else Path.home()
        self.policy_files: Optional[Tuple[Path, ...]] = tuple(policy_files) if policy_files is not None else None

    def parse(self, event_name: str, payload: Dict[str, Any], now: str) -> Optional[Event]:
        if not isinstance(payload, dict) or event_name not in _CLI_NAMES:
            return None
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or re.fullmatch(SESSION_ID_PATTERN, session_id) is None:
            return None
        cwd = payload.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            return None
        if payload.get("agent_type") in OWN_AGENT_TYPES:
            return None
        fields: Dict[str, Any] = {
            "agent": AGENT_NAME,
            "session_id": session_id,
            "cwd": cwd,
            "ts": now,
            "subagent_id": _subagent_id(payload.get("agent_id")),
        }
        if event_name in _SOURCE_KINDS:
            return Event(kind=_SOURCE_KINDS[event_name], source=_label(payload.get(_SOURCE_KEYS[event_name])),
                         **fields)
        if event_name == "user-prompt-submit":
            text = _prompt_text(payload.get("prompt"))
            if text is None:
                return None
            return Event(kind=EventKind.USER_PROMPT, text=text, **fields)
        if event_name == "stop":
            return Event(kind=EventKind.ASSISTANT_TEXT, text=_string_or_none(payload.get("last_assistant_message")),
                         stop_hook_active=payload.get("stop_hook_active") is True, **fields)
        return self._tool_event(event_name, payload, fields)

    def _tool_event(self, event_name: str, payload: Dict[str, Any], fields: Dict[str, Any]) -> Optional[Event]:
        tool = payload.get("tool_name")
        if not isinstance(tool, str):
            return None
        tool_input = payload.get("tool_input")
        file_path = _string_or_none(tool_input.get("file_path")) if isinstance(tool_input, dict) else None
        succeeded = event_name == "post-tool-use"
        text = _tool_text(payload.get("tool_response") if succeeded else payload.get("error"))
        return Event(kind=EventKind.TOOL_RESULT, tool=tool[:LABEL_MAX_CHARS], tool_ok=succeeded, file_path=file_path,
                     text=text, **fields)

    def render(self, event_name: str, result: HookResult) -> str:
        if event_name == "stop" and result.block_stop_reason is not None:
            return json.dumps({"decision": "block", "reason": result.block_stop_reason})
        label = _INJECT_LABELS.get(event_name)
        if label is not None and result.inject is not None:
            if len(result.inject) > INJECTION_HARD_CAP:
                raise AdapterError(f"injection of {len(result.inject)} characters exceeds {INJECTION_HARD_CAP}")
            return json.dumps({"hookSpecificOutput": {"hookEventName": label, "additionalContext": result.inject}})
        return "{}"
