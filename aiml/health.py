from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from aiml import capture, gitrepo
from aiml.config import Config
from aiml.event import parse_ts, utc_now
from aiml.identity import unmatched_project_roots
from aiml.redact import Redactor
from aiml.storage import (ConfinementError, MemoryPaths, append_bytes, append_line, ensure_dir, modify_json, read_json,
                          update_json, write_json_atomic)

COVERAGE_WINDOW_DAYS = 7
COVERAGE_SETTLE_MINUTES = 10

_MESSAGE_MAX_CHARS = 300
_WHERE_MAX_CHARS = 80
_TRANSCRIPT_SUFFIX = ".jsonl"
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_NOT_ALPHANUMERIC = re.compile(r"[^A-Za-z0-9]")
_REMOTE_WARNING = "Pushing it would send prompt text off this machine."
_DAMAGED_LINE = "ai-memory-lite: health state is unreadable. Run aiml status."
_UNPRINTABLE_MESSAGE = "(message could not be read)"
_OPEN_FOLDER_LINE = "ai-memory-lite: the memory folder can be read by other users. Run chmod 700 on it."
_OPEN_GIT_FOLDER_LINE = ("ai-memory-lite: the git folder of the memory repository can be read by other users. "
                         "Run chmod 700 on it.")
_GROUP_AND_OTHER_BITS = 0o077
COMMIT_MISSES_KEY = "commit_misses"
WORKLOG_COMMIT_MISSES_KEY = "worklog_commit_misses"
SWEEP_INCOMPLETE_KEY = "distill_sweep_incomplete"
_SWEEP_INCOMPLETE_MESSAGE = ("the idle-session sweep has stopped at its time limit at every session start since %s; "
                             "some sessions are not checked for the distill queue")
_UNAPPROVED_LINE = ("ai-memory-lite: %d protected page file(s) changed outside the approval commands and not injected. "
                    "Check git status in the memory folder.")
_UNREADABLE_PENDING_LINE = ("ai-memory-lite: %d file(s) in _pending/ cannot be read as proposals. "
                            "Remove them by hand from the memory folder.")


class HealthStateError(ValueError):
    pass


def claude_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def _one_line(text: str) -> str:
    joined = " ".join(text.splitlines())
    return joined.encode("utf-8", errors="replace").decode("utf-8")


def _error_message(error: BaseException) -> str:
    try:
        return str(error)
    except Exception:
        return _UNPRINTABLE_MESSAGE


def log_error(paths: MemoryPaths, where: str, error: BaseException) -> None:
    try:
        redactor = Redactor()
        location = _one_line(" ".join(redactor.scrub(where).split()))[:_WHERE_MAX_CHARS]
        message = _one_line(redactor.scrub(_error_message(error)))[:_MESSAGE_MAX_CHARS]
        line = f"{utc_now()} {location} {type(error).__name__}: {message}"
        ensure_dir(paths.state_dir())
        append_line(paths.errors_log(), line)
    except Exception:
        return


def _read_state(paths: MemoryPaths) -> Dict[str, Any]:
    try:
        return read_json(paths.health_file(), {})
    except (OSError, ValueError) as error:
        raise HealthStateError(f"health state cannot be read: {error}") from error


def _error_line_count(paths: MemoryPaths) -> int:
    try:
        data = paths.errors_log().read_bytes()
    except FileNotFoundError:
        return 0
    except OSError as error:
        raise HealthStateError(f"error log cannot be read: {error}") from error
    return data.count(b"\n")


def read_new_errors(paths: MemoryPaths) -> int:
    seen = _read_state(paths).get("errors_seen", 0)
    if not isinstance(seen, int) or isinstance(seen, bool) or seen < 0:
        raise HealthStateError(f"errors_seen is not a count: {seen!r}")
    count = _error_line_count(paths)
    if seen > count:
        return count
    return count - seen


def _replace_damaged_state(paths: MemoryPaths, changes: Dict[str, Any]) -> None:
    try:
        update_json(paths.health_file(), changes)
    except ValueError:
        write_json_atomic(paths.health_file(), changes)


def mark_errors_seen(paths: MemoryPaths) -> None:
    try:
        ensure_dir(paths.state_dir())
        _replace_damaged_state(paths, {"errors_seen": _error_line_count(paths)})
    except (OSError, ValueError):
        return


def _miss_count(data: Dict[str, Any], key: str) -> int:
    value = data.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _add_miss(key: str) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    def add(data: Dict[str, Any]) -> Dict[str, Any]:
        data[key] = _miss_count(data, key) + 1
        return data
    return add


def record_miss(paths: MemoryPaths, key: str, where: str, message: str, reported_at: int) -> int:
    try:
        ensure_dir(paths.state_dir())
        count = _miss_count(modify_json(paths.health_file(), _add_miss(key)), key)
    except (OSError, ValueError):
        count = 0
    if count == reported_at:
        log_error(paths, where, RuntimeError(message))
    return count


def reset_misses(paths: MemoryPaths, key: str) -> None:
    try:
        ensure_dir(paths.state_dir())
        update_json(paths.health_file(), {key: 0})
    except (OSError, ValueError):
        return


def _sweep_record(data: Dict[str, Any]) -> Dict[str, Any]:
    record = data.get(SWEEP_INCOMPLETE_KEY)
    return dict(record) if isinstance(record, dict) else {}


def record_sweep_stopped(paths: MemoryPaths, now: str, not_visited: Optional[int]) -> None:
    late_since: List[str] = []

    def stopped(data: Dict[str, Any]) -> Dict[str, Any]:
        record = _sweep_record(data)
        since = record.get("since")
        try:
            parse_ts(since)
        except ValueError:
            since = now
        record.update({"since": since, "last": now, "not_visited": not_visited})
        if parse_ts(now) - parse_ts(since) > timedelta(days=1) and record.get("logged") != now[:10]:
            record["logged"] = now[:10]
            late_since.append(since)
        data[SWEEP_INCOMPLETE_KEY] = record
        return data

    try:
        ensure_dir(paths.state_dir())
        modify_json(paths.health_file(), stopped)
    except (OSError, ValueError):
        return
    if late_since:
        log_error(paths, "distill.sweep", RuntimeError(_SWEEP_INCOMPLETE_MESSAGE % late_since[-1]))


def record_sweep_complete(paths: MemoryPaths) -> None:
    def complete(data: Dict[str, Any]) -> Dict[str, Any]:
        data.pop(SWEEP_INCOMPLETE_KEY, None)
        return data

    try:
        if SWEEP_INCOMPLETE_KEY in _read_state(paths):
            modify_json(paths.health_file(), complete)
    except (OSError, ValueError):
        return


def sweep_incomplete_line(paths: MemoryPaths) -> Optional[str]:
    record = _sweep_record(_read_state(paths))
    if not record:
        return None
    not_visited = record.get("not_visited")
    count = str(not_visited) if isinstance(not_visited, int) and not isinstance(not_visited, bool) else "unknown"
    return (f"since {_stamp_or_unknown(record.get('since'))}, last {_stamp_or_unknown(record.get('last'))}, "
            f"{count} session(s) not visited")


def _stamp_or_unknown(value: Any) -> str:
    try:
        return parse_ts(value).strftime(_TS_FORMAT)
    except ValueError:
        return "unknown"


def _skipped_lines(paths: MemoryPaths) -> List[bytes]:
    try:
        return paths.skipped_sessions_file().read_bytes().split(b"\n")
    except FileNotFoundError:
        return []


def is_skipped_session(paths: MemoryPaths, session_id: str) -> bool:
    try:
        lines = _skipped_lines(paths)
    except (OSError, ValueError) as error:
        log_error(paths, "hook:skipped-sessions", error)
        return False
    return session_id.encode("utf-8") in lines


def record_skipped_session(paths: MemoryPaths, session_id: str) -> None:
    try:
        ensure_dir(paths.state_dir())
        try:
            data = paths.skipped_sessions_file().read_bytes()
        except FileNotFoundError:
            data = b""
        entry = session_id.encode("utf-8")
        if entry in data.split(b"\n"):
            return
        separator = b"\n" if data and not data.endswith(b"\n") else b""
        append_bytes(paths.skipped_sessions_file(), separator + entry + b"\n")
    except (OSError, ValueError):
        return


def _encode_project_folder(path: Path) -> str:
    return _NOT_ALPHANUMERIC.sub("-", str(path))


def _is_captured_folder(name: str, encoded_roots: List[str]) -> bool:
    return any(name == encoded or name.startswith(encoded + "-") for encoded in encoded_roots)


def _known_session_ids(paths: MemoryPaths) -> Set[str]:
    known: Set[str] = set()
    try:
        for project_key in capture.list_project_keys(paths):
            known.update(capture.list_session_ids(paths, project_key))
        known.update(paths.skipped_sessions_file().read_text(encoding="utf-8").splitlines())
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        raise HealthStateError(f"captured session list cannot be read: {error}") from error
    return known


def _coverage_since(paths: MemoryPaths, now: datetime) -> Optional[datetime]:
    stored = _read_state(paths).get("coverage_since")
    if stored is not None:
        if not isinstance(stored, str):
            raise HealthStateError(f"coverage_since is not a timestamp: {stored!r}")
        try:
            return parse_ts(stored)
        except ValueError as error:
            raise HealthStateError(f"coverage_since is not a timestamp: {stored!r}") from error
    try:
        ensure_dir(paths.state_dir())
        update_json(paths.health_file(), {"coverage_since": now.astimezone(timezone.utc).strftime(_TS_FORMAT)})
    except (OSError, ValueError) as error:
        raise HealthStateError(f"health state cannot be written: {error}") from error
    return None


def _list_entries(directory: Path) -> List[os.DirEntry[str]]:
    try:
        with os.scandir(directory) as iterator:
            return list(iterator)
    except OSError:
        return []


def count_uncaptured_transcripts(paths: MemoryPaths, config: Config, transcripts_dir: Path, now: datetime) -> int:
    since = _coverage_since(paths, now)
    if since is None:
        return 0
    oldest = max(since, now - timedelta(days=COVERAGE_WINDOW_DAYS)).timestamp()
    newest = (now - timedelta(minutes=COVERAGE_SETTLE_MINUTES)).timestamp()
    encoded_roots = [_encode_project_folder(root) for root in config.capture_roots]
    candidates: List[str] = []
    for folder in _list_entries(transcripts_dir):
        if not _is_captured_folder(folder.name, encoded_roots):
            continue
        try:
            if not folder.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        candidates.extend(_recent_session_ids(Path(folder.path), oldest, newest))
    if not candidates:
        return 0
    known = _known_session_ids(paths)
    return sum(1 for session_id in candidates if session_id not in known)


def _recent_session_ids(folder: Path, oldest: float, newest: float) -> List[str]:
    session_ids: List[str] = []
    for entry in _list_entries(folder):
        if not entry.name.endswith(_TRANSCRIPT_SUFFIX):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            modified = entry.stat(follow_symlinks=False).st_mtime
        except OSError:
            continue
        if oldest < modified < newest:
            session_ids.append(entry.name[: -len(_TRANSCRIPT_SUFFIX)])
    return session_ids


def _uncaptured_now(paths: MemoryPaths, config: Config) -> int:
    return count_uncaptured_transcripts(paths, config, claude_projects_dir(), datetime.now(timezone.utc))


def _health_counts(paths: MemoryPaths, config: Config, root_exists: bool = True) -> Tuple[int, int, bool]:
    damaged = False
    try:
        new_errors = read_new_errors(paths)
    except (OSError, ValueError):
        damaged = True
        new_errors = 0
    try:
        uncaptured = _uncaptured_now(paths, config) if root_exists else 0
    except (OSError, ValueError):
        damaged = True
        uncaptured = 0
    return new_errors, uncaptured, damaged


def _open_to_others(path: Optional[Path]) -> bool:
    if path is None:
        return False
    try:
        return os.stat(path).st_mode & _GROUP_AND_OTHER_BITS != 0
    except OSError:
        return False


def _outer_git_folder(paths: MemoryPaths) -> Optional[Path]:
    git_root = gitrepo.find_git_root(paths.root)
    if git_root is None or git_root == paths.root.resolve():
        return None
    try:
        return gitrepo.find_git_dir(git_root)
    except OSError:
        return None


def unapproved_line(count: int) -> Optional[str]:
    if count <= 0:
        return None
    return _UNAPPROVED_LINE % count


def unreadable_pending_line(count: int) -> Optional[str]:
    if count <= 0:
        return None
    return _UNREADABLE_PENDING_LINE % count


def health_lines(paths: MemoryPaths, config: Config, memory_has_remote: bool, worklog_has_remote: bool) -> List[str]:
    lines: List[str] = []
    new_errors, uncaptured, damaged = _health_counts(paths, config)
    if damaged:
        lines.append(_DAMAGED_LINE)
    if _open_to_others(paths.root):
        lines.append(_OPEN_FOLDER_LINE)
    if _open_to_others(_outer_git_folder(paths)):
        lines.append(_OPEN_GIT_FOLDER_LINE)
    if new_errors > 0:
        lines.append("ai-memory-lite: %d hook error(s) since the last brief. Run aiml status." % new_errors)
    if memory_has_remote:
        lines.append("ai-memory-lite: the memory repository has a git remote. " + _REMOTE_WARNING)
    if worklog_has_remote:
        lines.append("ai-memory-lite: the work log repository has a git remote. " + _REMOTE_WARNING)
    if uncaptured > 0:
        lines.append(
            "ai-memory-lite: %d Claude Code session(s) from the last %d days in captured folders have no captured "
            "events. Run aiml status." % (uncaptured, COVERAGE_WINDOW_DAYS)
        )
    unmatched = unmatched_project_roots(config.projects)
    if unmatched:
        more = " (and %d more)" % (len(unmatched) - 1) if len(unmatched) > 1 else ""
        lines.append("ai-memory-lite: a projects entry in config.json matches no repository: %s%s. Run aiml status."
                     % (escaped_path(unmatched[0]), more))
    return lines


def escaped_path(path: Path) -> str:
    return str(path).encode("unicode_escape").decode("ascii")


def _repo_has_remote(git_root: Optional[Path]) -> bool:
    return git_root is not None and gitrepo.has_remote(git_root)


def _open_handoff_count(paths: MemoryPaths, project_keys: List[str]) -> int:
    count = 0
    for project_key in project_keys:
        directory = paths.handoffs_open_dir(project_key)
        if directory.is_dir():
            count += sum(1 for path in directory.glob("*.md") if path.is_file())
    return count


def _store_counts(paths: MemoryPaths) -> Dict[str, int]:
    try:
        project_keys = capture.list_project_keys(paths)
        return {
            "projects": len(project_keys),
            "sessions": sum(len(capture.list_session_ids(paths, key)) for key in project_keys),
            "open_handoffs": _open_handoff_count(paths, project_keys),
        }
    except (OSError, ValueError):
        return {"projects": 0, "sessions": 0, "open_handoffs": 0}


def _errors_log_if_safe(paths: MemoryPaths) -> Optional[Path]:
    try:
        paths.health_file()
        paths.skipped_sessions_file()
        paths.commit_lock()
        return paths.errors_log()
    except ConfinementError:
        return None


def _distill_queue_count(paths: MemoryPaths) -> Optional[int]:
    from aiml import distill
    try:
        return len(distill.read_queue(paths))
    except (OSError, ValueError):
        return None


def _sweep_incomplete(paths: MemoryPaths) -> Optional[str]:
    try:
        return sweep_incomplete_line(paths)
    except (OSError, ValueError):
        return None


def _pending_by_project(paths: MemoryPaths) -> Dict[str, int]:
    from aiml import pages
    try:
        project_keys = capture.list_project_keys(paths)
    except (OSError, ValueError):
        return {}
    counts: Dict[str, int] = {}
    for key in project_keys:
        try:
            count = len(pages.list_pending(paths, key))
        except (OSError, ValueError, pages.PageError):
            continue
        if count > 0:
            counts[key] = count
    return counts


def status_report(paths: MemoryPaths, config: Config) -> Dict[str, Any]:
    memory_git_root = gitrepo.find_git_root(paths.root)
    worklog_git_root = None if config.worklog_root is None else gitrepo.find_git_root(config.worklog_root)
    root_exists = paths.root.is_dir()
    new_errors, uncaptured, damaged = _health_counts(paths, config, root_exists)
    report: Dict[str, Any] = {
        "memory_root": str(paths.root),
        "memory_root_exists": root_exists,
        "memory_git_repo": memory_git_root is not None,
        "memory_has_remote": _repo_has_remote(memory_git_root),
        "worklog_root": None if config.worklog_root is None else str(config.worklog_root),
        "worklog_has_remote": _repo_has_remote(worklog_git_root),
        "new_errors": new_errors,
        "uncaptured_transcripts": uncaptured,
        "health_state_damaged": damaged,
        "capture_roots": [str(root) for root in config.capture_roots],
    }
    git_folder = _outer_git_folder(paths)
    report["memory_folder_open_to_others"] = _open_to_others(paths.root)
    report["memory_git_folder"] = None if git_folder is None else str(git_folder)
    report["memory_git_folder_open_to_others"] = _open_to_others(git_folder)
    errors_log = _errors_log_if_safe(paths)
    report["state_folder_unsafe"] = errors_log is None
    report["errors_log"] = None if errors_log is None else str(errors_log)
    report.update(_store_counts(paths))
    report["distill_queue"] = _distill_queue_count(paths)
    report["distill_sweep_incomplete"] = _sweep_incomplete(paths)
    pending = _pending_by_project(paths)
    report["pending_proposals"] = sum(pending.values())
    report["pending_by_project"] = pending
    report["projects_unmatched"] = [str(root) for root in unmatched_project_roots(config.projects)]
    return report
