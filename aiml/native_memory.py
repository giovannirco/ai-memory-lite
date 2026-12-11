from __future__ import annotations

import re
import stat
from pathlib import Path
from typing import List, Optional, Tuple

from aiml.config import Config

NATIVE_MAX_FILE_BYTES = 262144

_NOT_ALPHANUMERIC = re.compile(r"[^A-Za-z0-9]")


def encode_project_dir(repo_root: Path) -> str:
    return _NOT_ALPHANUMERIC.sub("-", str(repo_root))


def find_native_memory_dir(repo_root: Path, config: Config, home: Optional[Path] = None) -> Optional[Path]:
    if config.native_memory_dir is not None:
        candidate = config.native_memory_dir
    else:
        base = home if home is not None else Path.home()
        candidate = base / ".claude" / "projects" / encode_project_dir(repo_root) / "memory"
    try:
        if candidate.is_symlink() or not candidate.is_dir():
            return None
    except OSError:
        return None
    return candidate


def read_native_entries(memory_dir: Path) -> List[Tuple[str, str, str]]:
    try:
        if memory_dir.is_symlink() or not memory_dir.is_dir():
            return []
        root = memory_dir.resolve()
        candidates = sorted(memory_dir.rglob("*.md"), key=str)
    except OSError:
        return []
    entries: List[Tuple[str, str, str]] = []
    for candidate in candidates:
        entry = _read_entry(memory_dir, root, candidate)
        if entry is not None:
            entries.append(entry)
    return entries


def _read_entry(memory_dir: Path, root: Path, candidate: Path) -> Optional[Tuple[str, str, str]]:
    try:
        if _passes_through_link(memory_dir, candidate):
            return None
        info = candidate.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > NATIVE_MAX_FILE_BYTES:
            return None
        if not candidate.resolve().is_relative_to(root):
            return None
        text = candidate.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    if len(text.encode("utf-8")) > NATIVE_MAX_FILE_BYTES:
        return None
    return str(candidate), _title(text, candidate), text


def _passes_through_link(memory_dir: Path, candidate: Path) -> bool:
    current = candidate
    while current != memory_dir:
        if current.is_symlink():
            return True
        if current.parent == current:
            return True
        current = current.parent
    return False


def _title(text: str, candidate: Path) -> str:
    for line in text.lstrip("\ufeff").splitlines():
        if line.startswith("# "):
            return line[2:].strip() or candidate.stem
    return candidate.stem
