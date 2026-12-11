from __future__ import annotations

import dataclasses
import fnmatch
import os
import posixpath
import re
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import List, Optional, Tuple

from aiml.config import Config
from aiml.event import SESSION_ID_PATTERN, Event, EventKind, event_from_json, event_to_json
from aiml.identity import ProjectIdentity
from aiml.redact import Redactor, redact_and_cap
from aiml.storage import MemoryPaths, append_line

PROMPT_MAX_BYTES = 16384
TOOL_RESULT_MAX_BYTES = 2000
ASSISTANT_MAX_BYTES = 2000
_PATH_MAX_BYTES = 4096


def is_captured(identity: ProjectIdentity, cwd: Path, config: Config) -> bool:
    """True only inside a capture root; a marker can turn capture off there but never on elsewhere."""
    if identity.marker is not None and identity.marker.capture is False:
        return False
    repo_root = identity.repo_root.resolve()
    for capture_root in config.capture_roots:
        resolved_root = capture_root.resolve()
        if repo_root == resolved_root or resolved_root in repo_root.parents:
            return True
    return False


def is_path_ignored(identity: ProjectIdentity, file_path: Optional[str]) -> bool:
    """Match the original, unredacted path against the marker's ignore globs."""
    if identity.marker is None or not identity.marker.ignore_paths or not file_path:
        return False
    if _matches_ignore_glob(identity.repo_root, identity.marker.ignore_paths, file_path):
        return True
    if not os.path.isabs(file_path):
        return False
    return _matches_ignore_glob(identity.repo_root, identity.marker.ignore_paths, os.path.realpath(file_path))


def _matches_ignore_glob(repo_root_path: Path, ignore_paths: Tuple[str, ...], file_path: str) -> bool:
    path = PurePosixPath(posixpath.normpath(file_path.replace("\\", "/")))
    repo_root = PurePosixPath(repo_root_path.as_posix())
    if path == repo_root or repo_root in path.parents:
        path = path.relative_to(repo_root)
    candidate = str(path)
    for glob in ignore_paths:
        pattern = glob.replace("**", "*")
        if fnmatch.fnmatchcase(candidate, pattern) or fnmatch.fnmatchcase(path.name, pattern):
            return True
    return False


def _text_cap(kind: EventKind) -> int:
    if kind == EventKind.USER_PROMPT:
        return PROMPT_MAX_BYTES
    if kind == EventKind.TOOL_RESULT:
        return TOOL_RESULT_MAX_BYTES
    return ASSISTANT_MAX_BYTES


def sanitize_event(event: Event, redactor: Redactor) -> Event:
    text = None if event.text is None else redact_and_cap(redactor, event.text, _text_cap(event.kind))
    file_path = None if event.file_path is None else redact_and_cap(redactor, event.file_path, _PATH_MAX_BYTES)
    return dataclasses.replace(
        event,
        text=text,
        file_path=file_path,
        cwd=redact_and_cap(redactor, event.cwd, _PATH_MAX_BYTES),
        tool=_scrub_optional(redactor, event.tool),
        source=_scrub_optional(redactor, event.source),
        subagent_id=_scrub_optional(redactor, event.subagent_id),
    )


def _scrub_optional(redactor: Redactor, value: Optional[str]) -> Optional[str]:
    return None if value is None else redactor.scrub(value)


def append_event(paths: MemoryPaths, project_key: str, event: Event) -> None:
    append_line(paths.raw_file(project_key, event.session_id), event_to_json(event))


def read_events(paths: MemoryPaths, project_key: str, session_id: str) -> List[Event]:
    try:
        data = paths.raw_file(project_key, session_id).read_bytes()
    except FileNotFoundError:
        return []
    events: List[Event] = []
    for line in data.decode("utf-8", errors="replace").split("\n"):
        if not line.strip():
            continue
        try:
            events.append(event_from_json(line))
        except ValueError:
            continue
    return events


def list_session_ids(paths: MemoryPaths, project_key: str) -> List[str]:
    raw_dir = paths.raw_dir(project_key)
    if not raw_dir.is_dir():
        return []
    return sorted(
        entry.stem
        for entry in raw_dir.glob("*.jsonl")
        if entry.is_file() and re.fullmatch(SESSION_ID_PATTERN, entry.stem) is not None
    )


def _folder_names(folder: Path) -> List[str]:
    if not folder.is_dir():
        return []
    with os.scandir(folder) as entries:
        return [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]


def list_project_keys(paths: MemoryPaths) -> List[str]:
    names = set(_folder_names(paths.projects_dir())) | set(_folder_names(paths.raw_root()))
    return sorted(names)


def prune_raw(paths: MemoryPaths, retention_days: int, now: datetime) -> int:
    if retention_days <= 0:
        return 0
    cutoff = (now - timedelta(days=retention_days)).timestamp()
    raw_root = paths.raw_root()
    if not raw_root.is_dir():
        return 0
    deleted = 0
    for key_dir in raw_root.iterdir():
        if not key_dir.is_dir():
            continue
        for raw_file in key_dir.glob("*.jsonl"):
            try:
                if raw_file.is_file() and raw_file.stat().st_mtime < cutoff:
                    raw_file.unlink()
                    deleted += 1
            except FileNotFoundError:
                continue
    return deleted
