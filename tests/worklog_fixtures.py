from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Dict, Sequence

from aiml.capture import append_event
from aiml.config import Config
from aiml.event import Event, EventKind, parse_ts
from aiml.storage import MemoryPaths
from tests import support


def make_worklog_config(base: Path, timezone: str = "UTC", **overrides: Any) -> Config:
    values: Dict[str, Any] = dict(worklog_root=base / "worklog", capture_roots=(base / "work",), timezone=timezone)
    values.update(overrides)
    return support.make_config(base / "memory", **values)


def make_paths(config: Config) -> MemoryPaths:
    return support.make_memory_root(config.memory_root)


def make_event(kind: EventKind, ts: str, session_id: str = "s1", cwd: str = "/w/api", **fields: Any) -> Event:
    return Event(kind=kind, agent="claude-code", session_id=session_id, cwd=cwd, ts=ts, **fields)


def add_events(paths: MemoryPaths, project_key: str, events: Sequence[Event]) -> None:
    latest: Dict[str, int] = {}
    for event in events:
        append_event(paths, project_key, event)
        stamp = int(parse_ts(event.ts).timestamp())
        latest[event.session_id] = max(stamp, latest.get(event.session_id, 0))
    for session_id, stamp in latest.items():
        os.utime(paths.raw_file(project_key, session_id), (stamp, stamp))


def git_out(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo)] + list(args), capture_output=True, text=True, check=True)
    return done.stdout.strip()


def make_repo_with_commit(repo: Path) -> Path:
    root = support.make_git_repo(repo)
    (root / "README.md").write_text("notes\n", encoding="utf-8")
    git_out(root, "add", "README.md")
    git_out(root, "commit", "-q", "-m", "init")
    return root
