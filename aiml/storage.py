from __future__ import annotations

import fcntl
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict

DIR_MODE = 0o700
FILE_MODE = 0o600
TEMP_FILE_PREFIX = ".aiml-tmp."

_GITIGNORE_LINE = "local/"


class ConfinementError(ValueError):
    pass


def confine(root: Path, candidate: Path) -> Path:
    resolved_root = root.resolve()
    joined = candidate if candidate.is_absolute() else root / candidate
    resolved = joined.resolve()
    if resolved == resolved_root or resolved_root in resolved.parents:
        return resolved
    raise ConfinementError(f"{candidate} is outside {root}")


def _require_component(value: str) -> str:
    if value in ("", ".", ".."):
        raise ConfinementError(f"invalid path component: {value!r}")
    if any(character in value for character in ("/", "\\", "\x00")):
        raise ConfinementError(f"invalid path component: {value!r}")
    return value


@dataclass(frozen=True)
class MemoryPaths:
    root: Path

    def projects_dir(self) -> Path:
        return confine(self.root, self.root / "projects")

    def project_dir(self, key: str) -> Path:
        return confine(self.root, self.projects_dir() / _require_component(key))

    def sessions_dir(self, key: str) -> Path:
        return confine(self.root, self.project_dir(key) / "sessions")

    def handoffs_open_dir(self, key: str) -> Path:
        return confine(self.root, self.project_dir(key) / "handoffs" / "open")

    def handoffs_claimed_dir(self, key: str) -> Path:
        return confine(self.root, self.project_dir(key) / "handoffs" / "claimed")

    def pending_dir(self, key: str) -> Path:
        return confine(self.root, self.project_dir(key) / "_pending")

    def local_dir(self) -> Path:
        return confine(self.root, self.root / "local")

    def raw_root(self) -> Path:
        return confine(self.root, self.local_dir() / "raw")

    def raw_dir(self, key: str) -> Path:
        return confine(self.root, self.raw_root() / _require_component(key))

    def raw_file(self, key: str, session_id: str) -> Path:
        return confine(self.root, self.raw_dir(key) / f"{_require_component(session_id)}.jsonl")

    def state_dir(self) -> Path:
        return confine(self.root, self.local_dir() / "state")

    def session_state_file(self, session_id: str) -> Path:
        return confine(self.root, self.state_dir() / "sessions" / f"{_require_component(session_id)}.json")

    def errors_log(self) -> Path:
        return confine(self.root, self.state_dir() / "errors.log")

    def health_file(self) -> Path:
        return confine(self.root, self.state_dir() / "health.json")

    def skipped_sessions_file(self) -> Path:
        return confine(self.root, self.state_dir() / "skipped-sessions.txt")

    def commit_lock(self) -> Path:
        return confine(self.root, self.state_dir() / "commit.lock")

    def gitignore_file(self) -> Path:
        return confine(self.root, self.root / ".gitignore")


def ensure_dir(path: Path) -> None:
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    if not current.is_dir():
        raise NotADirectoryError(f"not a directory: {current}")
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=DIR_MODE)
        except FileExistsError:
            if not directory.is_dir():
                raise
            continue
        os.chmod(directory, DIR_MODE)


def _fsync_directory(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        return


def write_atomic(path: Path, text: str) -> None:
    parent = path.parent
    ensure_dir(parent)
    fd, temporary = tempfile.mkstemp(dir=str(parent), prefix=TEMP_FILE_PREFIX)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, FILE_MODE)
        os.replace(temporary, str(path))
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    _fsync_directory(parent)


def append_line(path: Path, line: str) -> None:
    if "\n" in line or "\r" in line:
        raise ValueError("a line must not contain a line break")
    append_bytes(path, (line + "\n").encode("utf-8"))


def append_bytes(path: Path, data: bytes) -> None:
    ensure_dir(path.parent)
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, FILE_MODE)
    try:
        written = os.write(fd, data)
    finally:
        os.close(fd)
    if written != len(data):
        raise OSError(f"short write to {path}: {written} of {len(data)} bytes")


def read_json(path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return dict(default)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not hold a JSON object")
    return data


def write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    write_atomic(path, json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n")


def update_json(path: Path, changes: Dict[str, Any]) -> Dict[str, Any]:
    return modify_json(path, lambda data: _merge(data, changes))


def _merge(data: Dict[str, Any], changes: Dict[str, Any]) -> Dict[str, Any]:
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
            continue
        data[key] = value
    return data


def modify_json(path: Path, change: Callable[[Dict[str, Any]], Dict[str, Any]]) -> Dict[str, Any]:
    ensure_dir(path.parent)
    lock_path = confine(path.parent, path.parent / f"{path.name}.lock")
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        data = change(read_json(path, {}))
        write_json_atomic(path, data)
        return data
    finally:
        os.close(fd)


def ensure_memory_root(paths: MemoryPaths) -> None:
    gitignore = paths.gitignore_file()
    raw_root = paths.raw_root()
    state_dir = paths.state_dir()
    ensure_dir(paths.projects_dir())
    ensure_dir(raw_root)
    ensure_dir(state_dir)
    if not gitignore.exists():
        write_atomic(gitignore, _GITIGNORE_LINE + "\n")
        return
    text = gitignore.read_text(encoding="utf-8")
    if _GITIGNORE_LINE in text.splitlines():
        return
    separator = "" if text == "" or text.endswith("\n") else "\n"
    with gitignore.open("a", encoding="utf-8") as handle:
        handle.write(separator + _GITIGNORE_LINE + "\n")
