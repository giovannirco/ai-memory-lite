from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from aiml import capture, gitrepo
from aiml.config import Config
from aiml.event import parse_ts, utc_now
from aiml.redact import Redactor
from aiml.storage import MemoryPaths, append_line, ensure_dir, read_json, update_json

COVERAGE_WINDOW_DAYS = 7
COVERAGE_SETTLE_MINUTES = 10

_MESSAGE_MAX_CHARS = 300
_TRANSCRIPT_SUFFIX = ".jsonl"
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_NOT_ALPHANUMERIC = re.compile(r"[^A-Za-z0-9]")
_REMOTE_WARNING = "Pushing it would send prompt text off this machine."


def _health_file(paths: MemoryPaths) -> Path:
    return paths.state_dir() / "health.json"


def _skipped_file(paths: MemoryPaths) -> Path:
    return paths.state_dir() / "skipped-sessions.txt"


def claude_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def _one_line(text: str) -> str:
    joined = " ".join(text.splitlines())
    return joined.encode("utf-8", errors="replace").decode("utf-8")


def log_error(paths: MemoryPaths, where: str, error: BaseException) -> None:
    redactor = Redactor()
    location = _one_line(redactor.scrub(where))
    message = _one_line(redactor.scrub(str(error)))[:_MESSAGE_MAX_CHARS]
    line = f"{utc_now()} {location} {type(error).__name__}: {message}"
    try:
        ensure_dir(paths.state_dir())
        append_line(paths.errors_log(), line)
    except OSError:
        return


def _error_line_count(paths: MemoryPaths) -> int:
    try:
        data = paths.errors_log().read_bytes()
    except FileNotFoundError:
        return 0
    return data.count(b"\n")


def read_new_errors(paths: MemoryPaths) -> int:
    seen = read_json(_health_file(paths), {}).get("errors_seen", 0)
    if not isinstance(seen, int):
        seen = 0
    return max(0, _error_line_count(paths) - seen)


def mark_errors_seen(paths: MemoryPaths) -> None:
    ensure_dir(paths.state_dir())
    update_json(_health_file(paths), {"errors_seen": _error_line_count(paths)})


def record_skipped_session(paths: MemoryPaths, session_id: str) -> None:
    ensure_dir(paths.state_dir())
    append_line(_skipped_file(paths), session_id)


def _encode_project_folder(path: Path) -> str:
    return _NOT_ALPHANUMERIC.sub("-", str(path))


def _is_captured_folder(name: str, encoded_roots: List[str]) -> bool:
    return any(name == encoded or name.startswith(encoded + "-") for encoded in encoded_roots)


def _known_session_ids(paths: MemoryPaths) -> Set[str]:
    known: Set[str] = set()
    for project_key in capture.list_project_keys(paths):
        known.update(capture.list_session_ids(paths, project_key))
    try:
        known.update(_skipped_file(paths).read_text(encoding="utf-8").splitlines())
    except FileNotFoundError:
        pass
    return known


def _coverage_since(paths: MemoryPaths, now: datetime) -> Optional[datetime]:
    stored = read_json(_health_file(paths), {}).get("coverage_since")
    if isinstance(stored, str):
        return parse_ts(stored)
    ensure_dir(paths.state_dir())
    update_json(_health_file(paths), {"coverage_since": now.astimezone(timezone.utc).strftime(_TS_FORMAT)})
    return None


def count_uncaptured_transcripts(paths: MemoryPaths, config: Config, transcripts_dir: Path, now: datetime) -> int:
    since = _coverage_since(paths, now)
    if since is None or not transcripts_dir.is_dir():
        return 0
    oldest = max(since, now - timedelta(days=COVERAGE_WINDOW_DAYS)).timestamp()
    newest = (now - timedelta(minutes=COVERAGE_SETTLE_MINUTES)).timestamp()
    encoded_roots = [_encode_project_folder(root) for root in config.capture_roots]
    candidates: List[str] = []
    with os.scandir(transcripts_dir) as folders:
        for folder in folders:
            if not folder.is_dir(follow_symlinks=False) or not _is_captured_folder(folder.name, encoded_roots):
                continue
            candidates.extend(_recent_session_ids(Path(folder.path), oldest, newest))
    if not candidates:
        return 0
    known = _known_session_ids(paths)
    return sum(1 for session_id in candidates if session_id not in known)


def _recent_session_ids(folder: Path, oldest: float, newest: float) -> List[str]:
    session_ids: List[str] = []
    try:
        with os.scandir(folder) as iterator:
            entries = list(iterator)
    except FileNotFoundError:
        return session_ids
    for entry in entries:
        if not entry.name.endswith(_TRANSCRIPT_SUFFIX):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            modified = entry.stat(follow_symlinks=False).st_mtime
        except FileNotFoundError:
            continue
        if oldest < modified < newest:
            session_ids.append(entry.name[: -len(_TRANSCRIPT_SUFFIX)])
    return session_ids


def health_lines(paths: MemoryPaths, config: Config, memory_has_remote: bool, worklog_has_remote: bool) -> List[str]:
    lines: List[str] = []
    new_errors = read_new_errors(paths)
    if new_errors > 0:
        lines.append("ai-memory-lite: %d hook error(s) since the last brief. Run aiml status." % new_errors)
    if memory_has_remote:
        lines.append("ai-memory-lite: the memory repository has a git remote. " + _REMOTE_WARNING)
    if worklog_has_remote:
        lines.append("ai-memory-lite: the work log repository has a git remote. " + _REMOTE_WARNING)
    uncaptured = count_uncaptured_transcripts(paths, config, claude_projects_dir(), datetime.now(timezone.utc))
    if uncaptured > 0:
        lines.append(
            "ai-memory-lite: %d Claude Code session(s) from the last %d days in captured folders have no captured "
            "events. Run aiml status." % (uncaptured, COVERAGE_WINDOW_DAYS)
        )
    return lines


def _repo_has_remote(git_root: Optional[Path]) -> bool:
    return git_root is not None and gitrepo.has_remote(git_root)


def _open_handoff_count(paths: MemoryPaths, project_keys: List[str]) -> int:
    count = 0
    for project_key in project_keys:
        directory = paths.handoffs_open_dir(project_key)
        if directory.is_dir():
            count += sum(1 for path in directory.glob("*.md") if path.is_file())
    return count


def status_report(paths: MemoryPaths, config: Config) -> Dict[str, Any]:
    memory_git_root = gitrepo.find_git_root(paths.root)
    worklog_git_root = None if config.worklog_root is None else gitrepo.find_git_root(config.worklog_root)
    project_keys = capture.list_project_keys(paths)
    return {
        "memory_root": str(paths.root),
        "memory_git_repo": memory_git_root is not None,
        "memory_has_remote": _repo_has_remote(memory_git_root),
        "worklog_root": None if config.worklog_root is None else str(config.worklog_root),
        "worklog_has_remote": _repo_has_remote(worklog_git_root),
        "projects": len(project_keys),
        "sessions": sum(len(capture.list_session_ids(paths, key)) for key in project_keys),
        "open_handoffs": _open_handoff_count(paths, project_keys),
        "new_errors": read_new_errors(paths),
        "uncaptured_transcripts": count_uncaptured_transcripts(
            paths, config, claude_projects_dir(), datetime.now(timezone.utc)
        ),
        "capture_roots": [str(root) for root in config.capture_roots],
    }
