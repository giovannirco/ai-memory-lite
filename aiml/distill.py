from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Type

from aiml import agent_text, capture, health, pages, worklog
from aiml.brief import UNTRUSTED_CLOSE, UNTRUSTED_OPEN
from aiml.config import Config
from aiml.event import SESSION_ID_PATTERN, Event, EventKind, event_to_json, parse_ts, utc_now
from aiml.frontmatter import FrontmatterError
from aiml.identity import MarkerError, resolve_project, slugify_key
from aiml.native_memory import find_native_memory_dir, read_native_entries
from aiml.redact import Redactor
from aiml.storage import (FILE_MODE, MemoryPaths, append_line, confine, ensure_dir, read_json, write_atomic,
                          write_json_atomic)

IDLE_MINUTES_BEFORE_ENQUEUE = 30
LEASE_MINUTES = 30
POISON_ATTEMPTS = 3
COMPACT_MIN_LINES = 1000
_ALWAYS_VALID_DAY = "28"
SWEEP_PARSE_BYTES_PER_SECOND = 40 * 1024 * 1024
SWEEP_WINDOW_DAYS = 7
STOP_INSTRUCTION = ("ai-memory-lite: {n} finished sessions are waiting to be distilled. Run the memory-distill "
                    "skill now with the Skill tool in the background, then continue or finish as you were.")
BRIEF_INSTRUCTION = ("ai-memory-lite: {n} finished sessions are waiting to be distilled. Run the memory-distill "
                     "skill now with the Skill tool in the background, then carry on with the user's request.")
CONTEXT_MAX_CHARS = 28000
CONTEXT_PROMPT_CHARS = 2000
CONTEXT_REPLY_CHARS = 1000
CONTEXT_TOOL_CHARS = 200
CONTEXT_MAX_PAGES = 150
CONTEXT_MAX_NATIVE = 5
CONTEXT_NATIVE_CHARS = 800
CONTEXT_TASK_CHARS = 3000
CONTEXT_TITLE_CHARS = 200
CONTEXT_PATH_CHARS = 200
CONTEXT_EVENTS_MIN_CHARS = 12000

_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_SCAN_CHECK_EVERY = 256
_LEASE_TOKEN_BYTES = 12
_STAMP = re.compile(r"\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])T([01]\d|2[0-3]):[0-5]\d:[0-5]\dZ")
_COUNT_CHUNK_BYTES = 1024 * 1024
_HEREDOC_DELIMITERS = ("AIML_PAGE", "AIML_TASK")
_PENDING_PREFIX = "_pending/"
_EVENT_DROPPED_KEYS = ("agent", "cwd", "session_id")
_UNCOUNTED_KINDS = (EventKind.SESSION_START, EventKind.SESSION_END, EventKind.PRE_COMPACT)


class DistillError(Exception):
    pass


@dataclass(frozen=True)
class QueueItem:
    project_key: str
    session_id: str
    enqueued: str


@dataclass(frozen=True)
class Lease:
    project_key: str
    session_id: str
    enqueued: str
    token: str


@dataclass(frozen=True)
class _Processed:
    session_id: str
    done: str
    events_seen: int


class _locked:
    def __init__(self, paths: MemoryPaths) -> None:
        self._path = _lock_file(paths)
        self._fd: Optional[int] = None

    def __enter__(self) -> _locked:
        ensure_dir(self._path.parent)
        fd = os.open(str(self._path), os.O_RDWR | os.O_CREAT, FILE_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def __exit__(self, exc_type: Optional[Type[BaseException]], exc: Optional[BaseException],
                 traceback: Any) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _state_file(paths: MemoryPaths, name: str) -> Path:
    return confine(paths.root, paths.state_dir() / name)


def _queue_file(paths: MemoryPaths) -> Path:
    return _state_file(paths, "distill-queue.jsonl")


def _done_file(paths: MemoryPaths) -> Path:
    return _state_file(paths, "distilled.jsonl")


def _claims_file(paths: MemoryPaths) -> Path:
    return _state_file(paths, "distill-claims.json")


def _lock_file(paths: MemoryPaths) -> Path:
    return _state_file(paths, "distill.lock")


def _main_events(events: Sequence[Event]) -> List[Event]:
    return [event for event in events if event.subagent_id is None and not event.stop_hook_active
            and event.kind not in _UNCOUNTED_KINDS]


def main_event_count(events: Sequence[Event]) -> int:
    return len(_main_events(events))


def should_enqueue(events: Sequence[Event], config: Config, already_seen: int = 0) -> bool:
    main = _main_events(events)
    if len(main) - already_seen < config.distill_min_events:
        return False
    if already_seen > 0:
        return True
    lasted = parse_ts(main[-1].ts) - parse_ts(main[0].ts)
    return lasted.total_seconds() >= config.distill_min_minutes * 60


def _read_objects(path: Path) -> List[Dict[str, Any]]:
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return []
    objects = []
    for line in text.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            objects.append(data)
    return objects


def _valid_ts(value: Any) -> Optional[datetime]:
    try:
        return parse_ts(value)
    except ValueError:
        return None


def _is_stamp(value: Any) -> bool:
    if not isinstance(value, str) or _STAMP.fullmatch(value) is None:
        return False
    if value[8:10] <= _ALWAYS_VALID_DAY:
        return True
    try:
        parse_ts(value)
    except ValueError:
        return False
    return True


def _valid_session_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(SESSION_ID_PATTERN, value) is not None


def _queue_entries(paths: MemoryPaths) -> List[QueueItem]:
    entries = []
    for data in _read_objects(_queue_file(paths)):
        session_id = data.get("session_id")
        project_key = data.get("project_key")
        enqueued = data.get("enqueued")
        if not _valid_session_id(session_id):
            continue
        if not isinstance(project_key, str) or slugify_key(project_key) != project_key:
            continue
        if not _is_stamp(enqueued):
            continue
        entries.append(QueueItem(project_key=project_key, session_id=session_id, enqueued=enqueued))
    return entries


def _processed_lines(paths: MemoryPaths) -> List[_Processed]:
    lines = []
    for data in _read_objects(_done_file(paths)):
        session_id = data.get("session_id")
        done = data.get("done")
        count = data.get("events_seen")
        if not _valid_session_id(session_id):
            continue
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            continue
        if not _is_stamp(done):
            continue
        lines.append(_Processed(session_id=session_id, done=done, events_seen=count))
    return lines


def _latest_done(processed: Sequence[_Processed]) -> Dict[str, str]:
    latest: Dict[str, str] = {}
    for line in processed:
        if line.session_id not in latest or line.done > latest[line.session_id]:
            latest[line.session_id] = line.done
    return latest


def _waiting(entries: Sequence[QueueItem], processed: Sequence[_Processed]) -> List[QueueItem]:
    latest = _latest_done(processed)
    waiting = []
    listed: Set[str] = set()
    for entry in entries:
        if entry.session_id in listed:
            continue
        done = latest.get(entry.session_id)
        if done is not None and done >= entry.enqueued:
            continue
        listed.add(entry.session_id)
        waiting.append(entry)
    return sorted(waiting, key=lambda item: item.enqueued)


def read_queue(paths: MemoryPaths) -> List[QueueItem]:
    return _waiting(_queue_entries(paths), _processed_lines(paths))


def next_batch(paths: MemoryPaths, config: Config) -> List[QueueItem]:
    return read_queue(paths)[:config.distill_max_sessions_per_run]


def _format_ts(value: datetime) -> str:
    return value.strftime(_TS_FORMAT)


def _enqueue_unlocked(paths: MemoryPaths, project_key: str, session_id: str, now: str,
                      processed: Sequence[_Processed]) -> bool:
    if any(item.session_id == session_id for item in _waiting(_queue_entries(paths), processed)):
        return False
    enqueued = _format_ts(parse_ts(now))
    done = _latest_done(processed).get(session_id)
    if done is not None and done >= enqueued:
        enqueued = _format_ts(parse_ts(done) + timedelta(seconds=1))
    line = {"enqueued": enqueued, "project_key": project_key, "session_id": session_id}
    append_line(_queue_file(paths), json.dumps(line, sort_keys=True))
    return True


def enqueue(paths: MemoryPaths, project_key: str, session_id: str, now: str) -> bool:
    with _locked(paths):
        return _enqueue_unlocked(paths, project_key, session_id, now, _processed_lines(paths))


def enqueue_if_due(paths: MemoryPaths, config: Config, project_key: str, session_id: str, events: Sequence[Event],
                   now: str) -> bool:
    with _locked(paths):
        processed = _processed_lines(paths)
        if not should_enqueue(events, config, _seen_counts(processed).get(session_id, 0)):
            return False
        return _enqueue_unlocked(paths, project_key, session_id, now, processed)


def _waiting_item(paths: MemoryPaths, session_id: str) -> Optional[QueueItem]:
    return next((item for item in read_queue(paths) if item.session_id == session_id), None)


def _append_done(paths: MemoryPaths, item: QueueItem, events_seen: int) -> None:
    line = {"done": max(utc_now(), item.enqueued), "events_seen": events_seen, "session_id": item.session_id}
    append_line(_done_file(paths), json.dumps(line, sort_keys=True))
    try:
        _compact(paths)
    except (OSError, ValueError) as error:
        health.log_error(paths, "distill.compact", error)


def _raw_session_ids(paths: MemoryPaths) -> Optional[Set[str]]:
    found: Set[str] = set()
    try:
        with os.scandir(paths.raw_root()) as roots:
            project_keys = [entry.name for entry in roots if entry.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        return found
    except (OSError, ValueError):
        return None
    try:
        for project_key in project_keys:
            with os.scandir(paths.raw_dir(project_key)) as entries:
                found.update(session_id for session_id in map(_session_id_of, entries) if session_id is not None)
    except (OSError, ValueError):
        return None
    return found


def _rewrite_lines(path: Path, lines: Sequence[Dict[str, Any]]) -> None:
    write_atomic(path, "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines))


def _compact(paths: MemoryPaths) -> None:
    entries = _queue_entries(paths)
    processed = _processed_lines(paths)
    if len(entries) + len(processed) < COMPACT_MIN_LINES:
        return
    raw_ids = _raw_session_ids(paths)
    if raw_ids is None:
        return
    waiting = _waiting(entries, processed)
    keep = raw_ids | {item.session_id for item in waiting}
    latest_done = _latest_done(processed)
    seen_counts = _seen_counts(processed)
    kept = [session_id for session_id in dict.fromkeys(line.session_id for line in reversed(processed))
            if session_id in keep][::-1]
    _rewrite_lines(_queue_file(paths), [{"enqueued": item.enqueued, "project_key": item.project_key,
                                         "session_id": item.session_id} for item in waiting])
    _rewrite_lines(_done_file(paths), [{"done": latest_done[session_id], "events_seen": seen_counts[session_id],
                                        "session_id": session_id} for session_id in kept])


def _drop_claim(paths: MemoryPaths, session_id: str) -> None:
    claims = _read_claims(paths)
    if session_id in claims:
        del claims[session_id]
        write_json_atomic(_claims_file(paths), claims)


def mark_done(paths: MemoryPaths, session_id: str, events_seen: int) -> bool:
    with _locked(paths):
        item = _waiting_item(paths, session_id)
        if item is None:
            return False
        _append_done(paths, item, events_seen)
        _drop_claim(paths, session_id)
        return True


def finish(paths: MemoryPaths, session_id: str, lease: str) -> int:
    with _locked(paths):
        item = _waiting_item(paths, session_id)
        if item is None:
            raise DistillError(f"session {session_id} is not in the distill queue")
        entry = _read_claims(paths).get(session_id)
        if not _holds_lease(entry, lease):
            raise DistillError(f"the lease is not the live one for session {session_id}; nothing was marked")
        count = _context_count(entry)
        if count is None:
            raise DistillError(f"distill context was not read under this lease for session {session_id}; "
                               "nothing was marked")
        _append_done(paths, item, count)
        _drop_claim(paths, session_id)
        return count


def events_seen(paths: MemoryPaths, session_id: str) -> int:
    matching = [line.events_seen for line in _processed_lines(paths) if line.session_id == session_id]
    return matching[-1] if matching else 0


def _seen_counts(processed: Sequence[_Processed]) -> Dict[str, int]:
    return {line.session_id: line.events_seen for line in processed}


class _SweepStopped(Exception):
    pass


class _TooLarge(Exception):
    pass


@dataclass(frozen=True)
class _Candidate:
    project_key: str
    session_id: str
    signature: List[int]


@dataclass
class _SweepProgress:
    candidates: Optional[int] = None
    visited: int = 0
    queued: int = 0
    memo: Optional[Dict[str, List[int]]] = None
    stored: Optional[Dict[str, List[int]]] = None


def _check_stop(stop_at: Optional[float]) -> None:
    if stop_at is not None and time.monotonic() >= stop_at:
        raise _SweepStopped()


def _raw_project_keys(paths: MemoryPaths) -> List[str]:
    try:
        with os.scandir(paths.raw_root()) as entries:
            return sorted(entry.name for entry in entries if entry.is_dir(follow_symlinks=False))
    except (OSError, ValueError):
        return []


def _session_id_of(entry: os.DirEntry[str]) -> Optional[str]:
    if not entry.name.endswith(".jsonl"):
        return None
    session_id = entry.name[:-len(".jsonl")]
    return session_id if _valid_session_id(session_id) else None


def _regular_signature(entry: os.DirEntry[str]) -> Optional[Tuple[float, List[int]]]:
    try:
        status = entry.stat(follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(status.st_mode):
        return None
    return status.st_mtime, [status.st_size, status.st_mtime_ns]


def _recent_sessions(paths: MemoryPaths, waiting: Set[str], now: datetime,
                     stop_at: Optional[float]) -> List[_Candidate]:
    cutoff = (now - timedelta(days=SWEEP_WINDOW_DAYS)).timestamp()
    found: List[Tuple[float, _Candidate]] = []
    visited = 0
    for project_key in _raw_project_keys(paths):
        try:
            with os.scandir(paths.raw_dir(project_key)) as entries:
                for entry in entries:
                    if visited % _SCAN_CHECK_EVERY == 0:
                        _check_stop(stop_at)
                    visited += 1
                    session_id = _session_id_of(entry)
                    if session_id is None or session_id in waiting:
                        continue
                    signature = _regular_signature(entry)
                    if signature is None or signature[0] < cutoff:
                        continue
                    found.append((signature[0], _Candidate(project_key, session_id, signature[1])))
        except (OSError, ValueError):
            continue
    found.sort(key=lambda item: (-item[0], item[1].project_key, item[1].session_id))
    return [candidate for _, candidate in found]


def _count_lines(path: Path, stop_at: Optional[float]) -> int:
    count = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_COUNT_CHUNK_BYTES)
            if not chunk:
                return count
            count += chunk.count(b"\n")
            _check_stop(stop_at)


def _idle_events(paths: MemoryPaths, config: Config, candidate: _Candidate, seen: int, now: datetime,
                 stop_at: Optional[float]) -> Optional[List[Event]]:
    try:
        lines = _count_lines(paths.raw_file(candidate.project_key, candidate.session_id), stop_at)
        if lines - seen < config.distill_min_events:
            return []
        if _too_large(candidate, stop_at):
            raise _TooLarge()
        events = capture.read_events(paths, candidate.project_key, candidate.session_id)
        if not events:
            return []
        idle = now - parse_ts(events[-1].ts)
    except (OSError, ValueError):
        return None
    if idle < timedelta(minutes=IDLE_MINUTES_BEFORE_ENQUEUE):
        return None
    return events if should_enqueue(events, config, seen) else []


def _memo_file(paths: MemoryPaths) -> Path:
    return _state_file(paths, "distill-sweep.json")


def _read_memo(paths: MemoryPaths) -> Dict[str, List[int]]:
    try:
        data = read_json(_memo_file(paths), {})
    except (OSError, ValueError):
        return {}
    return {session_id: value for session_id, value in data.items() if isinstance(value, list) and len(value) == 2
            and all(isinstance(number, int) and not isinstance(number, bool) for number in value)}


def _too_large(candidate: _Candidate, stop_at: Optional[float]) -> bool:
    if stop_at is None:
        return False
    return candidate.signature[0] / SWEEP_PARSE_BYTES_PER_SECOND > stop_at - time.monotonic()


def _sweep(paths: MemoryPaths, config: Config, now: datetime, stop_at: Optional[float],
           budget_seconds: Optional[float], progress: _SweepProgress) -> None:
    processed = _processed_lines(paths)
    waiting = {item.session_id for item in _waiting(_queue_entries(paths), processed)}
    seen_counts = _seen_counts(processed)
    memo = _read_memo(paths)
    progress.stored = memo
    if budget_seconds is not None:
        stop_at = time.monotonic() + budget_seconds
    candidates = _recent_sessions(paths, waiting, now, stop_at)
    progress.candidates = len(candidates)
    progress.memo = {candidate.session_id: memo[candidate.session_id] for candidate in candidates
                     if memo.get(candidate.session_id) == candidate.signature}
    for candidate in candidates:
        _check_stop(stop_at)
        if progress.memo.get(candidate.session_id) == candidate.signature:
            progress.visited += 1
            continue
        seen = seen_counts.get(candidate.session_id, 0)
        try:
            events = _idle_events(paths, config, candidate, seen, now, stop_at)
        except _TooLarge:
            continue
        progress.visited += 1
        if events == []:
            progress.memo[candidate.session_id] = candidate.signature
        elif events is not None and enqueue_if_due(paths, config, candidate.project_key, candidate.session_id,
                                                   events, _format_ts(now)):
            progress.queued += 1


def _record_sweep(paths: MemoryPaths, now: datetime, progress: _SweepProgress, stopped: bool) -> None:
    if progress.memo is not None and progress.memo != progress.stored:
        try:
            write_json_atomic(_memo_file(paths), progress.memo)
        except (OSError, ValueError) as error:
            health.log_error(paths, "distill.sweep", error)
    if progress.candidates is not None and not stopped and progress.visited == progress.candidates:
        health.record_sweep_complete(paths)
        return
    not_visited = None if progress.candidates is None else progress.candidates - progress.visited
    health.record_sweep_stopped(paths, _format_ts(now), not_visited)


def sweep_idle_sessions(paths: MemoryPaths, config: Config, now: datetime, *, stop_at: Optional[float] = None,
                        budget_seconds: Optional[float] = None) -> int:
    progress = _SweepProgress()
    stopped = False
    try:
        _sweep(paths, config, now, stop_at, budget_seconds, progress)
    except _SweepStopped:
        stopped = True
    _record_sweep(paths, now, progress, stopped)
    return progress.queued


def _read_claims(paths: MemoryPaths) -> Dict[str, Any]:
    path = _claims_file(paths)
    try:
        return read_json(path, {})
    except ValueError:
        return {}


def _is_leased(entry: Any, now: datetime) -> bool:
    if not isinstance(entry, dict):
        return False
    claimed = _valid_ts(entry.get("claimed"))
    if claimed is None:
        return False
    return now - claimed < timedelta(minutes=LEASE_MINUTES)


def _unleased(queue: Sequence[QueueItem], claims: Dict[str, Any], now: datetime) -> List[QueueItem]:
    return [item for item in queue if not _is_leased(claims.get(item.session_id), now)]


def _holds_lease(entry: Any, lease: str) -> bool:
    return isinstance(entry, dict) and isinstance(entry.get("lease"), str) and bool(lease) and entry["lease"] == lease


def claim_batch(paths: MemoryPaths, config: Config, now: datetime) -> List[Lease]:
    with _locked(paths):
        queue = read_queue(paths)
        claims = _read_claims(paths)
        queued = {item.session_id for item in queue}
        kept = {session_id: entry for session_id, entry in claims.items() if session_id in queued}
        leases: List[Lease] = []
        for item in _unleased(queue, claims, now):
            if len(leases) >= config.distill_max_sessions_per_run:
                break
            attempts = _attempts(kept.get(item.session_id))
            if attempts >= POISON_ATTEMPTS:
                _mark_poisoned(paths, item, attempts)
                kept.pop(item.session_id, None)
                continue
            token = os.urandom(_LEASE_TOKEN_BYTES).hex()
            kept[item.session_id] = {"claimed": _format_ts(now), "lease": token, "attempts": attempts + 1}
            leases.append(Lease(project_key=item.project_key, session_id=item.session_id, enqueued=item.enqueued,
                                token=token))
        write_json_atomic(_claims_file(paths), kept)
        return leases


def _attempts(entry: Any) -> int:
    count = entry.get("attempts") if isinstance(entry, dict) else None
    return count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 0


def _current_count(paths: MemoryPaths, item: QueueItem) -> int:
    try:
        return main_event_count(capture.read_events(paths, item.project_key, item.session_id))
    except (OSError, ValueError):
        return events_seen(paths, item.session_id)


def _mark_poisoned(paths: MemoryPaths, item: QueueItem, attempts: int) -> None:
    _append_done(paths, item, _current_count(paths, item))
    health.log_error(paths, "distill.poison", DistillError(
        f"session {item.session_id} of {item.project_key} was handed out {attempts} times without distill done; "
        "marked as distilled"))


def waiting_count(paths: MemoryPaths, now: datetime) -> int:
    return len(_unleased(read_queue(paths), _read_claims(paths), now))


def queue_status(paths: MemoryPaths, now: datetime) -> Tuple[int, bool]:
    """Sessions waiting without a live lease, and whether a distill job holds a live lease, read without locking."""
    queue = read_queue(paths)
    claims = _read_claims(paths)
    running = any(_is_leased(claims.get(item.session_id), now) for item in queue)
    return len(_unleased(queue, claims, now)), running


def stop_check(state: Dict[str, Any], queue_len: int) -> Optional[str]:
    if queue_len <= 0 or state.get("distill_requested") is True:
        return None
    return STOP_INSTRUCTION.format(n=queue_len)


def brief_instruction(queue_len: int) -> Optional[str]:
    if queue_len <= 0:
        return None
    return BRIEF_INSTRUCTION.format(n=queue_len)


def _clean(redactor: Redactor, text: str, limit: Optional[int] = None) -> str:
    cleaned = agent_text.without_delimiters(agent_text.for_agent(text, redactor), _HEREDOC_DELIMITERS)
    return cleaned if limit is None else agent_text.cut(cleaned, limit)


def _event_limits(kind: Any) -> Dict[str, Optional[int]]:
    text_limits = {"user_prompt": CONTEXT_PROMPT_CHARS, "assistant_text": CONTEXT_REPLY_CHARS,
                   "tool_result": CONTEXT_TOOL_CHARS}
    return {"text": text_limits.get(kind), "file_path": CONTEXT_PATH_CHARS, "tool": CONTEXT_TITLE_CHARS,
            "source": CONTEXT_TITLE_CHARS}


def _context_event(event: Event, redactor: Redactor) -> Dict[str, Any]:
    data = json.loads(event_to_json(event))
    for key in _EVENT_DROPPED_KEYS:
        data.pop(key, None)
    for key, limit in _event_limits(data.get("kind")).items():
        if isinstance(data.get(key), str):
            data[key] = _clean(redactor, data[key], limit)
    return data


def _existing_pages(paths: MemoryPaths, project_key: str, redactor: Redactor) -> Tuple[int, List[Dict[str, str]]]:
    try:
        found = pages.list_pages(paths, project_key, include_sessions=False)
    except pages.PageError as error:
        health.log_error(paths, "distill.context", error)
        return 0, []
    listed = sorted((page for page in found if not page.path.startswith(_PENDING_PREFIX)), key=lambda page: page.path)
    return len(listed), [
        {"path": _clean(redactor, page.path, CONTEXT_PATH_CHARS),
         "title": _clean(redactor, page.title(), CONTEXT_TITLE_CHARS),
         "kind": _clean(redactor, page.kind(), CONTEXT_TITLE_CHARS)}
        for page in listed[:CONTEXT_MAX_PAGES]
    ]


def _disabled_worklog() -> Dict[str, Any]:
    return {"enabled": False, "task_path": None, "task_text": None, "day": None}


def _worklog_part(paths: MemoryPaths, config: Config, item: QueueItem, main: Sequence[Event], has_new: bool,
                  redactor: Redactor) -> Dict[str, Any]:
    if config.worklog_root is None:
        return _disabled_worklog()
    day = worklog.local_day(main[-1].ts, config.timezone).isoformat() if main else None
    part: Dict[str, Any] = {"enabled": True, "task_path": None, "task_text": "", "day": day}
    if not has_new:
        return part
    try:
        task = worklog.task_context(paths, config, item.project_key, item.session_id)
    except (worklog.WorklogError, FrontmatterError, OSError, ValueError) as error:
        health.log_error(paths, "distill.context", error)
        return _disabled_worklog()
    task_path = task.get("task_path")
    task_text = task.get("task_text")
    part["task_path"] = _clean(redactor, task_path, CONTEXT_PATH_CHARS) if isinstance(task_path, str) else None
    part["task_text"] = _clean(redactor, task_text, CONTEXT_TASK_CHARS) if isinstance(task_text, str) else ""
    return part


def _session_repo_root(paths: MemoryPaths, config: Config, item: QueueItem) -> Optional[Path]:
    try:
        state = read_json(paths.session_state_file(item.session_id), {})
    except ValueError:
        return None
    repo_root = state.get("repo_root")
    if state.get("project_key") != item.project_key or not isinstance(repo_root, str):
        return None
    root = Path(repo_root)
    if not root.is_absolute() or resolve_project(root, config.projects).key != item.project_key:
        return None
    return root


def _native_part(paths: MemoryPaths, config: Config, item: QueueItem, redactor: Redactor) -> List[Dict[str, str]]:
    repo_root = _session_repo_root(paths, config, item)
    if repo_root is None:
        return []
    memory_dir = find_native_memory_dir(repo_root, config)
    if memory_dir is None:
        return []
    return [
        {"path": _clean(redactor, path, CONTEXT_PATH_CHARS), "title": _clean(redactor, title, CONTEXT_TITLE_CHARS),
         "body": _clean(redactor, body, CONTEXT_NATIVE_CHARS)}
        for path, title, body in read_native_entries(memory_dir)[:CONTEXT_MAX_NATIVE]
    ]


def _guarded_native_part(paths: MemoryPaths, config: Config, item: QueueItem,
                         redactor: Redactor) -> List[Dict[str, str]]:
    try:
        return _native_part(paths, config, item, redactor)
    except (OSError, ValueError, MarkerError) as error:
        health.log_error(paths, "distill.context", error)
        return []


def render_context(context: Dict[str, Any]) -> str:
    return json.dumps(context, ensure_ascii=False, sort_keys=True)


def _context_limit() -> int:
    return CONTEXT_MAX_CHARS - len(UNTRUSTED_OPEN) - len(UNTRUSTED_CLOSE) - 3


def _event_size(event: Dict[str, Any]) -> int:
    return len(render_context(event)) + 2


def _fit_pages(context: Dict[str, Any], events: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    wanted = min(CONTEXT_EVENTS_MIN_CHARS, sum(_event_size(event) for event in events))
    room = _context_limit() - wanted
    listed = list(context["existing_pages"])
    size = len(render_context(dict(context, events=[])))
    while listed and size > room:
        size -= len(render_context(listed.pop())) + 2
    return listed


def _fit_one(event: Dict[str, Any], room: int) -> Optional[Dict[str, Any]]:
    if _event_size(event) <= room:
        return event
    text = event.get("text")
    if not isinstance(text, str):
        return None
    best: Optional[Dict[str, Any]] = None
    low, high = 0, len(text)
    while low <= high:
        middle = (low + high) // 2
        candidate = dict(event, text=text[:middle] + agent_text.CUT_MARK)
        if _event_size(candidate) <= room:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


def _fit_events(context: Dict[str, Any], events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    budget = _context_limit() - len(render_context(dict(context, events=[])))
    first = next((index for index, event in enumerate(events) if event.get("kind") == "user_prompt"), None)
    chosen: Dict[int, Dict[str, Any]] = {}
    fitted = None if first is None else _fit_one(events[first], budget)
    if first is not None and fitted is not None:
        chosen[first] = fitted
    used = sum(_event_size(event) for event in chosen.values())
    for index in range(len(events) - 1, -1, -1):
        if index in chosen:
            continue
        size = _event_size(events[index])
        if used + size > budget:
            break
        chosen[index] = events[index]
        used += size
    return [chosen[index] for index in sorted(chosen)]


def _not_live(session_id: str) -> DistillError:
    return DistillError(f"the lease is not the live one for session {session_id}")


def _record_context_count(paths: MemoryPaths, session_id: str, lease: str, count: int) -> None:
    with _locked(paths):
        claims = _read_claims(paths)
        entry = claims.get(session_id)
        if not _holds_lease(entry, lease):
            raise _not_live(session_id)
        claims[session_id] = dict(entry, context_events=count)
        write_json_atomic(_claims_file(paths), claims)


def leased_context(paths: MemoryPaths, config: Config, session_id: str, lease: str) -> Dict[str, Any]:
    item = _waiting_item(paths, session_id)
    if item is None:
        raise DistillError(f"session {session_id} is not in the distill queue")
    if not _holds_lease(_read_claims(paths).get(session_id), lease):
        raise _not_live(session_id)
    try:
        context, covered = build_context(paths, config, item)
    except (OSError, ValueError) as error:
        raise DistillError(f"cannot build the context of session {session_id}: {error}") from error
    _record_context_count(paths, session_id, lease, covered)
    return context


def build_context(paths: MemoryPaths, config: Config, item: QueueItem) -> Tuple[Dict[str, Any], int]:
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    events = capture.read_events(paths, item.project_key, item.session_id)
    main = _main_events(events)
    seen = events_seen(paths, item.session_id)
    new = main[seen:]
    pages_total, existing = _existing_pages(paths, item.project_key, redactor)
    context: Dict[str, Any] = {
        "project": item.project_key,
        "session_id": item.session_id,
        "events_total": len(new),
        "events": [],
        "existing_pages_total": pages_total,
        "existing_pages": existing,
        "worklog": _worklog_part(paths, config, item, main, bool(new), redactor),
        "native_memory": _guarded_native_part(paths, config, item, redactor),
    }
    shown = [_context_event(event, redactor) for event in new]
    context["existing_pages"] = _fit_pages(context, shown)
    context["events"] = _fit_events(context, shown)
    return context, seen + len(new)


def context_event_count(paths: MemoryPaths, session_id: str) -> Optional[int]:
    return _context_count(_read_claims(paths).get(session_id))


def _context_count(entry: Any) -> Optional[int]:
    if not isinstance(entry, dict):
        return None
    count = entry.get("context_events")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return None
    return count
