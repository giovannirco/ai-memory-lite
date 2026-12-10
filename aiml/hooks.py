from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiml import capture, gitrepo, health
from aiml.brief import INJECTION_HARD_CAP, BriefInputs, brief_includes_handoff, compose_brief
from aiml.config import Config
from aiml.event import Event, EventKind, parse_ts
from aiml.frontmatter import render_frontmatter
from aiml.handoff import Handoff, HandoffError, build_auto_handoff, claim, select_for_session, write_open
from aiml.identity import ProjectIdentity, resolve_project
from aiml.recap import compose_recap
from aiml.redact import Redactor
from aiml.session_page import render_session_page, session_page_path
from aiml.storage import MemoryPaths, confine, ensure_dir, ensure_memory_root, read_json, update_json, write_atomic

RECAP_MAX_CHARS = 8000

_RELOAD_CONTEXT = re.compile(r"^\s*reload context(?!\w)", re.IGNORECASE)


@dataclass(frozen=True)
class HookResult:
    inject: Optional[str] = None
    block_stop_reason: Optional[str] = None


def handle_event(event: Event, config: Config) -> HookResult:
    paths = MemoryPaths(config.memory_root)
    state_file = paths.session_state_file(event.session_id)
    state = read_json(state_file, {})
    stored_key = state.get("project_key")
    if stored_key is None:
        if health.is_skipped_session(paths, event.session_id):
            return HookResult()
        cwd = Path(event.cwd)
        identity = resolve_project(cwd)
        if not capture.is_captured(identity, cwd, config):
            if _inside_capture_root(identity, cwd, config):
                ensure_memory_root(paths)
                health.record_skipped_session(paths, event.session_id)
            return HookResult()
        state = _start_session_state(paths, state_file, identity, event)
        identity = _stored_identity(state, identity)
    else:
        identity = _stored_identity(state, None)
    ignored = event.kind is EventKind.TOOL_RESULT and capture.is_path_ignored(identity, event.file_path)
    now = parse_ts(event.ts)
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    clean = capture.sanitize_event(event, redactor)
    result = _route(clean, ignored, identity, state, state_file, config, paths, now)
    return HookResult(inject=result.inject or None, block_stop_reason=result.block_stop_reason)


def _inside_capture_root(identity: ProjectIdentity, cwd: Path, config: Config) -> bool:
    return capture.is_captured(dataclasses.replace(identity, marker=None), cwd, config)


def _start_session_state(paths: MemoryPaths, state_file: Path, identity: ProjectIdentity,
                         event: Event) -> Dict[str, Any]:
    ensure_memory_root(paths)
    state = read_json(state_file, {})
    if state.get("project_key") is not None:
        return state
    meta_file = confine(paths.root, paths.project_dir(identity.key) / "_meta.md")
    if not meta_file.exists():
        meta = {"title": identity.name, "identity_source": identity.source, "created": event.ts}
        write_atomic(meta_file, render_frontmatter(meta, ""))
    update_json(state_file, {"project_key": identity.key, "repo_root": str(identity.repo_root)})
    return read_json(state_file, {})


def _stored_identity(state: Dict[str, Any], resolved: Optional[ProjectIdentity]) -> ProjectIdentity:
    key = state["project_key"]
    repo_root = state["repo_root"]
    if resolved is not None and resolved.key == key and str(resolved.repo_root) == repo_root:
        return resolved
    return dataclasses.replace(resolve_project(Path(repo_root)), key=key)


def _route(event: Event, ignored: bool, identity: ProjectIdentity, state: Dict[str, Any], state_file: Path,
           config: Config, paths: MemoryPaths, now: datetime) -> HookResult:
    key = identity.key
    if event.kind is EventKind.SESSION_START:
        capture.append_event(paths, key, event)
        _prune(paths, config, now)
        if event.source == "compact":
            return HookResult(inject=_compact_text(paths, key, event, now))
        return HookResult(inject=_brief(paths, key, event, state, state_file, config, now))
    if event.kind is EventKind.USER_PROMPT:
        earlier = capture.read_events(paths, key, event.session_id)
        capture.append_event(paths, key, event)
        if _RELOAD_CONTEXT.match(event.text or "") is None:
            return HookResult()
        return HookResult(inject=compose_recap(earlier, RECAP_MAX_CHARS))
    if event.kind is EventKind.TOOL_RESULT:
        if not ignored:
            capture.append_event(paths, key, event)
        return HookResult()
    capture.append_event(paths, key, event)
    if event.kind is EventKind.ASSISTANT_TEXT:
        events = _rewrite(paths, identity, event)
        turn_ended = not event.stop_hook_active and event.subagent_id is None
        reason = _after_turn(event, state, events, config, paths) if turn_ended else None
        return HookResult(block_stop_reason=reason)
    if event.kind is EventKind.SESSION_END:
        events = _rewrite(paths, identity, event)
        _after_session_end(event, state, events, config, paths)
    return HookResult()


def _prune(paths: MemoryPaths, config: Config, now: datetime) -> None:
    if config.raw_retention_days <= 0:
        return
    try:
        capture.prune_raw(paths, config.raw_retention_days, now)
    except OSError as error:
        health.log_error(paths, "hook:prune", error)


def _rewrite(paths: MemoryPaths, identity: ProjectIdentity, event: Event) -> List[Event]:
    events = capture.read_events(paths, identity.key, event.session_id)
    page = session_page_path(paths, identity.key, events)
    ensure_dir(page.parent)
    write_atomic(page, render_session_page(events, identity))
    handoff = build_auto_handoff(events, identity.key)
    if handoff is not None:
        try:
            write_open(paths, handoff)
        except HandoffError as error:
            health.log_error(paths, "hook:handoff", error)
    return events


def _brief(paths: MemoryPaths, key: str, event: Event, state: Dict[str, Any], state_file: Path, config: Config,
           now: datetime) -> str:
    candidate = select_for_session(paths, key, event.session_id, now)
    lines = tuple(health.health_lines(paths, config, _has_remote(config.memory_root),
                                      _has_remote(config.worklog_root)))
    text = compose_brief(_brief_inputs(paths, key, state, lines, candidate, now), config.brief_max_chars)
    if candidate is not None and brief_includes_handoff(text) and not claim(paths, candidate):
        text = compose_brief(_brief_inputs(paths, key, state, lines, None, now), config.brief_max_chars)
    health.mark_errors_seen(paths)
    update_json(state_file, {"brief_shown": True})
    return text


def _brief_inputs(paths: MemoryPaths, key: str, state: Dict[str, Any], lines: Tuple[str, ...],
                  handoff: Optional[Handoff], now: datetime) -> BriefInputs:
    return BriefInputs(lines, handoff, _pinned_pages(paths, key, now), _recent_titles(paths, key),
                       _distill_queue_len(paths), _pending_count(paths, key), _brief_instructions(paths, state))


def _compact_text(paths: MemoryPaths, key: str, event: Event, now: datetime) -> str:
    events = capture.read_events(paths, key, event.session_id)
    pages = _pinned_pages(paths, key, now)
    recap = compose_recap(events, RECAP_MAX_CHARS if not pages else INJECTION_HARD_CAP // 2)
    if not pages:
        return recap
    inputs = BriefInputs((), None, pages, (), 0, 0, ())
    return recap + "\n" + compose_brief(inputs, INJECTION_HARD_CAP - len(recap) - 1)


def _has_remote(path: Optional[Path]) -> bool:
    if path is None:
        return False
    root = gitrepo.find_git_root(path)
    if root is None:
        return False
    return gitrepo.has_remote(root)


def _pinned_pages(paths: MemoryPaths, project_key: str, now: datetime) -> Tuple[Tuple[str, str], ...]:
    return ()


def _recent_titles(paths: MemoryPaths, project_key: str) -> Tuple[str, ...]:
    return ()


def _pending_count(paths: MemoryPaths, project_key: str) -> int:
    return 0


def _distill_queue_len(paths: MemoryPaths) -> int:
    return 0


def _brief_instructions(paths: MemoryPaths, state: Dict[str, Any]) -> Tuple[str, ...]:
    return ()


def _after_turn(event: Event, state: Dict[str, Any], events: List[Event], config: Config,
                paths: MemoryPaths) -> Optional[str]:
    return None


def _after_session_end(event: Event, state: Dict[str, Any], events: List[Event], config: Config,
                       paths: MemoryPaths) -> None:
    return None
