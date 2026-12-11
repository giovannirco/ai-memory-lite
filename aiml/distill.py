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

from aiml import capture, health
from aiml.config import Config
from aiml.event import SESSION_ID_PATTERN, Event, parse_ts, utc_now
from aiml.identity import slugify_key
from aiml.storage import FILE_MODE, MemoryPaths, append_line, confine, ensure_dir, read_json, write_json_atomic

IDLE_MINUTES_BEFORE_ENQUEUE = 30
LEASE_MINUTES = 30
SWEEP_WINDOW_DAYS = 7
STOP_INSTRUCTION = ("ai-memory-lite: {n} finished sessions are waiting to be distilled. Run the memory-distill "
                    "skill now in the background, then continue or finish as you were.")
BRIEF_INSTRUCTION = ("ai-memory-lite: {n} finished sessions are waiting to be distilled. Run the memory-distill "
                     "skill now in the background, then carry on with the user's request.")

_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_SCAN_CHECK_EVERY = 256
_COUNT_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class QueueItem:
    project_key: str
    session_id: str
    enqueued: str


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
    return [event for event in events if event.subagent_id is None and not event.stop_hook_active]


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
        text = path.read_text(encoding="utf-8")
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
        if _valid_ts(enqueued) is None:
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
        if _valid_ts(done) is None:
            continue
        lines.append(_Processed(session_id=session_id, done=done, events_seen=count))
    return lines


def _latest_done(processed: Sequence[_Processed]) -> Dict[str, datetime]:
    latest: Dict[str, datetime] = {}
    for line in processed:
        done = parse_ts(line.done)
        if line.session_id not in latest or done > latest[line.session_id]:
            latest[line.session_id] = done
    return latest


def _waiting(entries: Sequence[QueueItem], processed: Sequence[_Processed]) -> List[QueueItem]:
    latest = _latest_done(processed)
    waiting = []
    listed: Set[str] = set()
    for entry in entries:
        if entry.session_id in listed:
            continue
        done = latest.get(entry.session_id)
        if done is not None and done >= parse_ts(entry.enqueued):
            continue
        listed.add(entry.session_id)
        waiting.append(entry)
    return sorted(waiting, key=lambda item: parse_ts(item.enqueued))


def read_queue(paths: MemoryPaths) -> List[QueueItem]:
    return _waiting(_queue_entries(paths), _processed_lines(paths))


def next_batch(paths: MemoryPaths, config: Config) -> List[QueueItem]:
    return read_queue(paths)[:config.distill_max_sessions_per_run]


def _format_ts(value: datetime) -> str:
    return value.strftime(_TS_FORMAT)


def enqueue(paths: MemoryPaths, project_key: str, session_id: str, now: str) -> bool:
    with _locked(paths):
        processed = _processed_lines(paths)
        if any(item.session_id == session_id for item in _waiting(_queue_entries(paths), processed)):
            return False
        enqueued = parse_ts(now)
        done = _latest_done(processed).get(session_id)
        if done is not None and done >= enqueued:
            enqueued = done + timedelta(seconds=1)
        line = {"enqueued": _format_ts(enqueued), "project_key": project_key, "session_id": session_id}
        append_line(_queue_file(paths), json.dumps(line, sort_keys=True))
        return True


def mark_done(paths: MemoryPaths, session_id: str, events_seen: int) -> bool:
    with _locked(paths):
        waiting = [item for item in read_queue(paths) if item.session_id == session_id]
        if not waiting:
            return False
        done = max(parse_ts(utc_now()), parse_ts(waiting[0].enqueued))
        line = {"done": _format_ts(done), "events_seen": events_seen, "session_id": session_id}
        append_line(_done_file(paths), json.dumps(line, sort_keys=True))
        claims = _read_claims(paths)
        if session_id in claims:
            del claims[session_id]
            write_json_atomic(_claims_file(paths), claims)
        return True


def events_seen(paths: MemoryPaths, session_id: str) -> int:
    matching = [line.events_seen for line in _processed_lines(paths) if line.session_id == session_id]
    return matching[-1] if matching else 0


def _seen_counts(processed: Sequence[_Processed]) -> Dict[str, int]:
    return {line.session_id: line.events_seen for line in processed}


class _SweepStopped(Exception):
    pass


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


def _regular_mtime(entry: os.DirEntry[str]) -> Optional[float]:
    try:
        status = entry.stat(follow_symlinks=False)
    except OSError:
        return None
    return status.st_mtime if stat.S_ISREG(status.st_mode) else None


def _recent_sessions(paths: MemoryPaths, waiting: Set[str], now: datetime,
                     stop_at: Optional[float]) -> List[Tuple[str, str]]:
    cutoff = (now - timedelta(days=SWEEP_WINDOW_DAYS)).timestamp()
    found: List[Tuple[float, str, str]] = []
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
                    modified = _regular_mtime(entry)
                    if modified is None or modified < cutoff:
                        continue
                    found.append((modified, project_key, session_id))
        except (OSError, ValueError):
            continue
    found.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [(project_key, session_id) for _, project_key, session_id in found]


def _count_lines(path: Path, stop_at: Optional[float]) -> int:
    count = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_COUNT_CHUNK_BYTES)
            if not chunk:
                return count
            count += chunk.count(b"\n")
            _check_stop(stop_at)


def _idle_events(paths: MemoryPaths, config: Config, project_key: str, session_id: str, seen: int,
                 now: datetime, stop_at: Optional[float]) -> List[Event]:
    try:
        lines = _count_lines(paths.raw_file(project_key, session_id), stop_at)
        if lines - seen < config.distill_min_events:
            return []
        events = capture.read_events(paths, project_key, session_id)
        if not events:
            return []
        idle = now - parse_ts(events[-1].ts)
    except (OSError, ValueError):
        return []
    if idle < timedelta(minutes=IDLE_MINUTES_BEFORE_ENQUEUE):
        return []
    return events


def _sweep(paths: MemoryPaths, config: Config, now: datetime, stop_at: Optional[float],
           queued: List[str]) -> None:
    processed = _processed_lines(paths)
    waiting = {item.session_id for item in _waiting(_queue_entries(paths), processed)}
    seen_counts = _seen_counts(processed)
    for project_key, session_id in _recent_sessions(paths, waiting, now, stop_at):
        _check_stop(stop_at)
        seen = seen_counts.get(session_id, 0)
        events = _idle_events(paths, config, project_key, session_id, seen, now, stop_at)
        if not events or not should_enqueue(events, config, seen):
            continue
        if enqueue(paths, project_key, session_id, _format_ts(now)):
            queued.append(session_id)


def sweep_idle_sessions(paths: MemoryPaths, config: Config, now: datetime, *,
                        stop_at: Optional[float] = None) -> int:
    queued: List[str] = []
    try:
        _sweep(paths, config, now, stop_at, queued)
    except _SweepStopped:
        health.log_error(paths, "distill.sweep", RuntimeError("sweep stopped at its time limit"))
    return len(queued)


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


def claim_batch(paths: MemoryPaths, config: Config, now: datetime) -> List[QueueItem]:
    with _locked(paths):
        queue = read_queue(paths)
        claims = _read_claims(paths)
        batch = _unleased(queue, claims, now)[:config.distill_max_sessions_per_run]
        queued = {item.session_id for item in queue}
        kept = {session_id: entry for session_id, entry in claims.items() if session_id in queued}
        for item in batch:
            previous = kept.get(item.session_id)
            entry = dict(previous) if isinstance(previous, dict) else {}
            entry["claimed"] = _format_ts(now)
            kept[item.session_id] = entry
        write_json_atomic(_claims_file(paths), kept)
        return batch


def waiting_count(paths: MemoryPaths, now: datetime) -> int:
    return len(_unleased(read_queue(paths), _read_claims(paths), now))


def stop_check(state: Dict[str, Any], queue_len: int) -> Optional[str]:
    if queue_len <= 0 or state.get("distill_requested") is True:
        return None
    return STOP_INSTRUCTION.format(n=queue_len)


def brief_instruction(queue_len: int) -> Optional[str]:
    if queue_len <= 0:
        return None
    return BRIEF_INSTRUCTION.format(n=queue_len)
