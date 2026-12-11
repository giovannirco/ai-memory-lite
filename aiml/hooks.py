from __future__ import annotations

import dataclasses
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, TypeVar

from aiml import capture, distill, gitrepo, health, pages, worklog
from aiml.adapters.claude_code import ClaudeCodeAdapter
from aiml.brief import INJECTION_HARD_CAP, BriefInputs, brief_includes_handoff, compose_brief
from aiml.config import Config, ProjectSettings
from aiml.event import Event, EventKind, parse_ts
from aiml.frontmatter import render_frontmatter
from aiml.handoff import Handoff, HandoffError, build_auto_handoff, claim, select_for_session, write_open
from aiml.identity import ProjectIdentity, find_repo_root, project_settings, read_marker, resolve_project
from aiml.pages import PageError
from aiml.recap import compose_recap
from aiml.redact import Redactor
from aiml.session_page import render_session_page, session_page_path
from aiml.storage import (ConfinementError, MemoryPaths, confine, ensure_dir, ensure_memory_root, read_json,
                          update_json, write_atomic)

RECAP_MAX_CHARS = 8000
COMMIT_STOP_MARGIN_SECONDS = 0.7
COMMIT_MIN_SECONDS = 0.6
COMMIT_MISSES_REPORTED_AT = 3
PAGES_GIT_TIMEOUT_SECONDS = 0.8
RECENT_TITLES_SHOWN = 10
HANDOFF_ATTEMPTS = 3
PAGES_MIN_SECONDS = 0.6
SWEEP_MAX_SECONDS = 0.3
INSTALL_OUTDATED_LINE = ("ai-memory-lite: the install is older than this version of the tool. "
                         "Run aiml install --agent claude-code again.")
_TOOL_DIR = Path(__file__).resolve().parent.parent

Committed = Dict[str, Tuple[str, str]]
T = TypeVar("T")

_RELOAD_CONTEXT = re.compile(r"^\s*reload context(?!\w)", re.IGNORECASE)


@dataclass(frozen=True)
class HookResult:
    inject: Optional[str] = None
    block_stop_reason: Optional[str] = None


def handle_event(event: Event, config: Config, budget_seconds: Optional[float] = None) -> HookResult:
    deadline = None if budget_seconds is None else time.monotonic() + budget_seconds
    paths = MemoryPaths(config.memory_root)
    state_file = paths.session_state_file(event.session_id)
    state = read_json(state_file, {})
    stored_key = state.get("project_key")
    if stored_key is None:
        cwd = Path(event.cwd)
        identity = resolve_project(cwd, config.projects)
        if not capture.is_captured(identity, cwd, config):
            if _inside_capture_root(identity, cwd, config):
                ensure_memory_root(paths)
                health.record_skipped_session(paths, event.session_id)
            return HookResult()
        if health.is_skipped_session(paths, event.session_id) or _file_excluded_by_marker(event, config.projects):
            return HookResult()
        try:
            state = _start_session_state(paths, state_file, identity, event)
        except ConfinementError as error:
            if event.kind is not EventKind.SESSION_START:
                raise
            health.log_error(paths, "hook:session", error)
            return HookResult(inject=_tool_lines_only(paths, config) or None)
        identity = _stored_identity(state, identity, config)
    else:
        if (_excluded_by_marker(Path(event.cwd), config.projects)
                or _file_excluded_by_marker(event, config.projects)):
            return HookResult()
        identity = _stored_identity(state, None, config)
    ignored = event.kind is EventKind.TOOL_RESULT and capture.is_path_ignored(identity, event.file_path)
    now = parse_ts(event.ts)
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    clean = capture.sanitize_event(event, redactor)
    result = _route(clean, ignored, identity, state, state_file, config, paths, now, deadline)
    return HookResult(inject=result.inject or None, block_stop_reason=result.block_stop_reason)


def finish_event(event: Event, config: Config, budget_seconds: float) -> None:
    deadline = time.monotonic() + budget_seconds
    paths = MemoryPaths(config.memory_root)
    state_file = paths.session_state_file(event.session_id)
    state = read_json(state_file, {})
    key = state.get("project_key")
    if key is None:
        return
    if _commit_due(event, state, config):
        _commit_capture(event, key, state_file, config, paths, deadline)
    _finish_extra(event, state, config, paths, deadline)


def _commit_due(event: Event, state: Dict[str, Any], config: Config) -> bool:
    if event.kind in (EventKind.SESSION_START, EventKind.SESSION_END):
        return True
    if event.kind is not EventKind.ASSISTANT_TEXT:
        return False
    try:
        last = parse_ts(state.get("last_commit_ts"))
    except ValueError:
        return True
    return parse_ts(event.ts) - last >= timedelta(minutes=config.commit_interval_minutes)


def _commit_capture(event: Event, key: str, state_file: Path, config: Config, paths: MemoryPaths,
                    deadline: float) -> None:
    repo_root = gitrepo.find_git_root(config.memory_root)
    if repo_root is None:
        return
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    remaining = deadline - time.monotonic()
    if remaining - COMMIT_STOP_MARGIN_SECONDS < COMMIT_MIN_SECONDS:
        _count_commit_miss(paths)
        return
    try:
        result = gitrepo.commit_paths(repo_root=repo_root,
                                      pathspecs=[paths.sessions_dir(key), paths.handoffs_open_dir(key).parent,
                                                 paths.project_dir(key) / "_meta.md"],
                                      message="capture(%s): session %s" % (key, event.session_id[:8]),
                                      lock_file=paths.commit_lock(), redactor=redactor, sign=config.git_sign_commits,
                                      timeout=remaining - COMMIT_STOP_MARGIN_SECONDS)
    except gitrepo.GitError as error:
        health.log_error(paths, "commit", error)
        return
    _record_commit_result(event, result, state_file, paths)
    if result.skipped_files:
        health.log_error(paths, "commit", RuntimeError("left out of the commit by the pre-commit checks: "
                                                       + ", ".join(result.skipped_files)))
    if result.unstaged_files:
        health.log_error(paths, "commit", RuntimeError("recovered after a git write left running: "
                                                       + ", ".join(result.unstaged_files)))


def _count_commit_miss(paths: MemoryPaths) -> None:
    health.record_miss(paths, health.COMMIT_MISSES_KEY, "commit",
                       "the capture commit has not run %d times in a row" % COMMIT_MISSES_REPORTED_AT,
                       COMMIT_MISSES_REPORTED_AT)


def _record_commit_result(event: Event, result: gitrepo.CommitResult, state_file: Path, paths: MemoryPaths) -> None:
    if result.reason == "timeout":
        _count_commit_miss(paths)
        return
    if result.reason not in ("committed", "partial", "nothing"):
        return
    if event.kind is not EventKind.SESSION_START and result.reason != "partial":
        update_json(state_file, {"last_commit_ts": event.ts})
    health.reset_misses(paths, health.COMMIT_MISSES_KEY)


def _excluded_by_marker(cwd: Path, projects: Optional[Mapping[Path, ProjectSettings]] = None) -> bool:
    return _marker_excludes(find_repo_root(cwd) or cwd.resolve(), projects)


def _file_excluded_by_marker(event: Event, projects: Optional[Mapping[Path, ProjectSettings]] = None) -> bool:
    if event.kind is not EventKind.TOOL_RESULT or not isinstance(event.file_path, str) or not event.file_path:
        return False
    path = Path(event.cwd) / event.file_path
    repo_root = find_repo_root(path)
    return repo_root is not None and _marker_excludes(repo_root, projects)


def _marker_excludes(repo_root: Path, projects: Optional[Mapping[Path, ProjectSettings]]) -> bool:
    settings = project_settings(projects, repo_root)
    if settings is not None and settings.capture is False:
        return True
    marker = read_marker(repo_root)
    return marker is not None and marker.capture is False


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


def _stored_identity(state: Dict[str, Any], resolved: Optional[ProjectIdentity], config: Config) -> ProjectIdentity:
    key = state["project_key"]
    repo_root = state["repo_root"]
    if resolved is not None and resolved.key == key and str(resolved.repo_root) == repo_root:
        return resolved
    return dataclasses.replace(resolve_project(Path(repo_root), config.projects), key=key)


def _route(event: Event, ignored: bool, identity: ProjectIdentity, state: Dict[str, Any], state_file: Path,
           config: Config, paths: MemoryPaths, now: datetime, deadline: Optional[float] = None) -> HookResult:
    key = identity.key
    if event.kind is EventKind.SESSION_START:
        capture.append_event(paths, key, event)
        _prune(paths, config, now)
        _guard(paths, "distill.sweep",
               lambda: distill.sweep_idle_sessions(paths, config, now, budget_seconds=SWEEP_MAX_SECONDS), 0)
        if event.source == "compact":
            return HookResult(inject=_compact_text(paths, key, event, now, deadline))
        _guard(paths, "distill.reset", lambda: update_json(state_file, {"distill_requested": None}), None)
        return HookResult(inject=_brief(paths, key, event, state, state_file, config, now, deadline))
    if event.kind is EventKind.USER_PROMPT:
        capture.append_event(paths, key, event)
        if _RELOAD_CONTEXT.match(event.text or "") is None:
            return HookResult()
        return HookResult(inject=compose_recap(_without(capture.read_events(paths, key, event.session_id), event),
                                               RECAP_MAX_CHARS))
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


def _without(events: List[Event], event: Event) -> List[Event]:
    for index in range(len(events) - 1, -1, -1):
        if events[index] == event:
            return events[:index] + events[index + 1:]
    return events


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
           now: datetime, deadline: Optional[float] = None) -> str:
    try:
        candidates = select_for_session(paths, key, event.session_id, now)[:HANDOFF_ATTEMPTS]
    except (OSError, ValueError, HandoffError) as error:
        health.log_error(paths, "hook:handoff", error)
        candidates = []
    skipped: List[str] = []
    committed = _committed_pages(paths, key) if _page_time(deadline, skipped, "git") else None
    unapproved = _unapproved_lines(paths, key, committed) if _page_time(deadline, skipped, "unapproved") else ()
    pinned = _pinned_pages(paths, key, now, committed) if _page_time(deadline, skipped, "pinned") else ()
    titles = _recent_titles(paths, key, now, committed) if _page_time(deadline, skipped, "titles") else ()
    pending_count, unreadable = _pending_counts(paths, key, deadline, skipped)
    _log_skipped(paths, skipped)
    waiting = _distill_queue_len(paths, now)
    lines = tuple(health.health_lines(paths, config, _has_remote(config.memory_root),
                                      _has_remote(config.worklog_root)))
    lines += _install_lines(config) + unapproved + unreadable
    inputs = BriefInputs(lines, None, pinned, titles, waiting, pending_count, _brief_instructions(waiting))
    first = _with_handoff(inputs, candidates[0], config) if candidates else ""
    without_handoff = compose_brief(inputs, config.brief_max_chars)
    health.mark_errors_seen(paths)
    update_json(state_file, {"brief_shown": True})
    for index, candidate in enumerate(candidates):
        text = first if index == 0 else _with_handoff(inputs, candidate, config)
        if brief_includes_handoff(text) and _claim(paths, candidate):
            return text
    return without_handoff


def _install_lines(config: Config) -> Tuple[str, ...]:
    if not ClaudeCodeAdapter().install_outdated(_TOOL_DIR, config):
        return ()
    return (INSTALL_OUTDATED_LINE,)


def _with_handoff(inputs: BriefInputs, handoff: Handoff, config: Config) -> str:
    return compose_brief(dataclasses.replace(inputs, handoff=handoff), config.brief_max_chars)


def _tool_lines_only(paths: MemoryPaths, config: Config) -> str:
    lines = tuple(health.health_lines(paths, config, _has_remote(config.memory_root),
                                      _has_remote(config.worklog_root)))
    text = compose_brief(BriefInputs(lines, None, (), (), 0, 0, ()), config.brief_max_chars)
    health.mark_errors_seen(paths)
    return text


def _claim(paths: MemoryPaths, handoff: Handoff) -> bool:
    try:
        return claim(paths, handoff)
    except (OSError, ValueError, HandoffError) as error:
        health.log_error(paths, "hook:handoff", error)
        return False


def _compact_text(paths: MemoryPaths, key: str, event: Event, now: datetime, deadline: Optional[float] = None) -> str:
    events = capture.read_events(paths, key, event.session_id)
    skipped: List[str] = []
    committed = _committed_pages(paths, key) if _page_time(deadline, skipped, "git") else None
    pinned = _pinned_pages(paths, key, now, committed) if _page_time(deadline, skipped, "pinned") else ()
    lines = _unapproved_lines(paths, key, committed) if _page_time(deadline, skipped, "unapproved") else ()
    _log_skipped(paths, skipped)
    recap = compose_recap(events, RECAP_MAX_CHARS if not pinned else INJECTION_HARD_CAP // 2)
    if not pinned and not lines:
        return recap
    inputs = BriefInputs(health_lines=lines, handoff=None, pinned_pages=pinned, recent_titles=(), distill_queue_len=0,
                         pending_count=0, instructions=())
    return recap + "\n" + compose_brief(inputs, INJECTION_HARD_CAP - len(recap) - 1)


def _has_remote(path: Optional[Path]) -> bool:
    if path is None:
        return False
    root = gitrepo.find_git_root(path)
    if root is None:
        return False
    return gitrepo.has_remote(root)


def _page_time(deadline: Optional[float], skipped: List[str], step: str) -> bool:
    if deadline is None or deadline - time.monotonic() >= PAGES_MIN_SECONDS:
        return True
    skipped.append(step)
    return False


def _log_skipped(paths: MemoryPaths, skipped: List[str]) -> None:
    if skipped:
        health.log_error(paths, "hooks.pages", RuntimeError("page reads skipped near the hook deadline: "
                                                            + ", ".join(skipped)))


def _committed_pages(paths: MemoryPaths, project_key: str) -> Optional[Committed]:
    repo_root = gitrepo.find_git_root(paths.root)
    if repo_root is None:
        return None
    try:
        toplevel = repo_root.resolve()
        prefix = paths.project_dir(project_key).relative_to(toplevel).as_posix() + "/"
        blobs = gitrepo.committed_blobs(toplevel, prefix, PAGES_GIT_TIMEOUT_SECONDS)
    except (OSError, ValueError, gitrepo.GitError) as error:
        health.log_error(paths, "hooks.pages", error)
        return None
    return {name[len(prefix):]: entry for name, entry in blobs.items() if name.startswith(prefix)}


def _unapproved_lines(paths: MemoryPaths, project_key: str, committed: Optional[Committed]) -> Tuple[str, ...]:
    if committed is None:
        return ()
    try:
        line = health.unapproved_line(pages.count_unapproved(paths, project_key, committed))
    except (OSError, ValueError, PageError) as error:
        health.log_error(paths, "hooks.pages", error)
        return ()
    return (line,) if line is not None else ()


def _pinned_pages(paths: MemoryPaths, project_key: str, now: datetime,
                  committed: Optional[Committed]) -> Tuple[Tuple[str, str], ...]:
    try:
        return tuple((page.path, page.body) for page in pages.brief_pages(paths, project_key, now, committed))
    except (OSError, ValueError, PageError) as error:
        health.log_error(paths, "hooks.pages", error)
        return ()


def _recent_titles(paths: MemoryPaths, project_key: str, now: datetime,
                   committed: Optional[Committed]) -> Tuple[str, ...]:
    try:
        return tuple(pages.recent_titles(paths, project_key, committed, RECENT_TITLES_SHOWN, now))
    except (OSError, ValueError, PageError) as error:
        health.log_error(paths, "hooks.pages", error)
        return ()


def _pending_counts(paths: MemoryPaths, project_key: str, deadline: Optional[float],
                    skipped: List[str]) -> Tuple[int, Tuple[str, ...]]:
    try:
        proposal_ids = pages.pending_ids(paths, project_key)
    except (OSError, ValueError, PageError) as error:
        health.log_error(paths, "hooks.pages", error)
        return 0, ()
    if not proposal_ids:
        return 0, ()
    if not _page_time(deadline, skipped, "pending"):
        return len(proposal_ids), ()
    try:
        readable, unreadable = pages.count_pending(paths, project_key, proposal_ids)
    except (OSError, ValueError, PageError) as error:
        health.log_error(paths, "hooks.pages", error)
        return 0, ()
    line = health.unreadable_pending_line(unreadable)
    return readable, (line,) if line is not None else ()


def _guard(paths: MemoryPaths, where: str, action: Callable[[], T], fallback: T) -> T:
    try:
        return action()
    except Exception as error:
        health.log_error(paths, where, error)
        return fallback


def _distill_queue_len(paths: MemoryPaths, now: datetime) -> int:
    return _guard(paths, "distill.count", lambda: distill.waiting_count(paths, now), 0)


def _brief_instructions(queue_len: int) -> Tuple[str, ...]:
    text = distill.brief_instruction(queue_len)
    return (text,) if text is not None else ()


def _enqueue_for_distill(event: Event, state: Dict[str, Any], events: Sequence[Event], config: Config,
                         paths: MemoryPaths) -> bool:
    return distill.enqueue_if_due(paths, config, state["project_key"], event.session_id, events, event.ts)


def _distill_stop_reason(event: Event, state: Dict[str, Any], paths: MemoryPaths) -> Optional[str]:
    if event.stop_hook_active or event.subagent_id is not None:
        return None
    state_file = paths.session_state_file(event.session_id)
    fresh = read_json(state_file, {})
    if fresh.get("distill_requested") is True:
        return None
    reason = distill.stop_check(fresh, distill.waiting_count(paths, parse_ts(event.ts)))
    if reason is not None:
        update_json(state_file, {"distill_requested": True})
    return reason


def _after_turn(event: Event, state: Dict[str, Any], events: List[Event], config: Config,
                paths: MemoryPaths) -> Optional[str]:
    reason = _worklog_stop_reason(event, state, events, config, paths)
    if reason is not None:
        return reason
    return _guard(paths, "distill.stop", lambda: _distill_stop_reason(event, state, paths), None)


def _after_session_end(event: Event, state: Dict[str, Any], events: List[Event], config: Config,
                       paths: MemoryPaths) -> None:
    _guard(paths, "distill.enqueue", lambda: _enqueue_for_distill(event, state, events, config, paths), False)


def _finish_extra(event: Event, state: Dict[str, Any], config: Config, paths: MemoryPaths, deadline: float) -> None:
    if config.worklog_root is None:
        return
    turn_ended = event.kind is EventKind.ASSISTANT_TEXT and event.subagent_id is None and not event.stop_hook_active
    refresh_due = turn_ended or event.kind is EventKind.SESSION_END
    if refresh_due and not _refresh_worklog_days(event, state, config, paths, deadline):
        _count_worklog_miss(paths)
        return
    _commit_worklog(event, config, paths, deadline)


def _refresh_worklog_days(event: Event, state: Dict[str, Any], config: Config, paths: MemoryPaths,
                          deadline: float) -> bool:
    if deadline - time.monotonic() < COMMIT_MIN_SECONDS:
        return False
    today = worklog.local_day(event.ts, config.timezone)
    yesterday = today - timedelta(days=1)
    state_file = paths.session_state_file(event.session_id)
    try:
        stale = read_json(state_file, {}).get("worklog_day") != today.isoformat()
        rebuilt = stale and _session_has_day(event, state, config, paths, yesterday)
        if rebuilt:
            _refresh_worklog_day(yesterday, config, paths)
        if stale:
            update_json(state_file, {"worklog_day": today.isoformat()})
    except (OSError, ValueError) as error:
        health.log_error(paths, "worklog", error)
        return False
    if rebuilt and deadline - time.monotonic() < COMMIT_MIN_SECONDS:
        return False
    _refresh_worklog_day(today, config, paths)
    return True


def _session_has_day(event: Event, state: Dict[str, Any], config: Config, paths: MemoryPaths, day: date) -> bool:
    events = capture.read_events(paths, state["project_key"], event.session_id)
    return any(worklog.local_day(item.ts, config.timezone) == day for item in events)


def _refresh_worklog_day(day: date, config: Config, paths: MemoryPaths) -> None:
    try:
        worklog.write_day_file(paths, config, day)
    except Exception as error:
        health.log_error(paths, "worklog", error)


def _worklog_stop_reason(event: Event, state: Dict[str, Any], events: Sequence[Event], config: Config,
                         paths: MemoryPaths) -> Optional[str]:
    if config.worklog_root is None:
        return None
    try:
        state_file = paths.session_state_file(event.session_id)
        fresh = read_json(state_file, {})
        reason = worklog.stop_check(fresh, events, config, parse_ts(event.ts), state["project_key"],
                                    event.session_id)
        if reason is not None:
            update_json(state_file, {"last_stop_block_ts": event.ts})
        return reason
    except Exception as error:
        health.log_error(paths, "worklog", error)
        return None


def _commit_worklog(event: Event, config: Config, paths: MemoryPaths, deadline: float) -> None:
    root = config.worklog_root
    if root is None:
        return
    try:
        if event.kind not in (EventKind.SESSION_START, EventKind.ASSISTANT_TEXT, EventKind.SESSION_END):
            return
        state_file = paths.session_state_file(event.session_id)
        if event.kind is EventKind.ASSISTANT_TEXT and not _worklog_commit_due(event, read_json(state_file, {}),
                                                                              config):
            return
        repo = gitrepo.find_git_root(root)
        if repo is None:
            return
        lock_file = worklog.worklog_commit_lock(paths, config)
        today = worklog.local_day(event.ts, config.timezone)
        ran = False
        for day in (today - timedelta(days=1), today):
            try:
                worklog.refuse_symlinked_day(root, day)
            except worklog.WorklogError as error:
                health.log_error(paths, "worklog", error)
                continue
            files = worklog.tool_files(root, day)
            if not files:
                continue
            reason = _commit_worklog_day(repo, files, day.isoformat(), lock_file, config, paths, deadline)
            if reason in ("timeout", "budget"):
                _count_worklog_miss(paths)
                return
            if reason == "partial":
                _reset_worklog_misses(paths)
                return
            if reason not in ("committed", "nothing"):
                return
            ran = True
        if not ran:
            return
        _reset_worklog_misses(paths)
        if event.kind is not EventKind.SESSION_START:
            update_json(state_file, {"worklog_last_commit_ts": event.ts})
    except Exception as error:
        health.log_error(paths, "worklog", error)


def _worklog_commit_due(event: Event, state: Dict[str, Any], config: Config) -> bool:
    try:
        last = parse_ts(state.get("worklog_last_commit_ts"))
    except ValueError:
        return True
    return parse_ts(event.ts) - last >= timedelta(minutes=config.commit_interval_minutes)


def _commit_worklog_day(repo: Path, files: List[Path], day: str, lock_file: Path, config: Config, paths: MemoryPaths,
                        deadline: float) -> Optional[str]:
    remaining = deadline - time.monotonic()
    if remaining - COMMIT_STOP_MARGIN_SECONDS < COMMIT_MIN_SECONDS:
        return "budget"
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    try:
        result = gitrepo.commit_paths(repo_root=repo, pathspecs=files, message="worklog: " + day,
                                      lock_file=lock_file, redactor=redactor, sign=config.git_sign_commits,
                                      timeout=remaining - COMMIT_STOP_MARGIN_SECONDS)
    except gitrepo.GitError as error:
        health.log_error(paths, "worklog", error)
        return None
    if result.skipped_files:
        health.log_error(paths, "worklog", RuntimeError("left out of the commit by the pre-commit checks: "
                                                        + ", ".join(result.skipped_files)))
    if result.unstaged_files:
        health.log_error(paths, "worklog", RuntimeError("recovered after a git write left running: "
                                                        + ", ".join(result.unstaged_files)))
    return result.reason


def _count_worklog_miss(paths: MemoryPaths) -> None:
    health.record_miss(paths, health.WORKLOG_COMMIT_MISSES_KEY, "worklog",
                       "the work log commit has not run %d times in a row" % COMMIT_MISSES_REPORTED_AT,
                       COMMIT_MISSES_REPORTED_AT)


def _reset_worklog_misses(paths: MemoryPaths) -> None:
    health.reset_misses(paths, health.WORKLOG_COMMIT_MISSES_KEY)
