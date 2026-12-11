from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

from aiml.config import Config
from aiml.event import Event, EventKind
from aiml.storage import MemoryPaths, ensure_memory_root
from tests import support

SID = "sess-0001"


def ev(kind: EventKind, ts: str = "2026-12-10T14:00:00Z", session_id: str = SID, cwd: str = "/w/api",
       **fields: Any) -> Event:
    return Event(kind=kind, agent="claude-code", session_id=session_id, cwd=cwd, ts=ts, **fields)


def prompt(text: str, ts: str = "2026-12-10T14:01:00Z", **fields: Any) -> Event:
    return ev(EventKind.USER_PROMPT, ts, text=text, **fields)


def reply(text: Optional[str], ts: str = "2026-12-10T14:04:00Z", **fields: Any) -> Event:
    return ev(EventKind.ASSISTANT_TEXT, ts, text=text, **fields)


def tool(name: str, ts: str = "2026-12-10T14:02:00Z", ok: bool = True, **fields: Any) -> Event:
    return ev(EventKind.TOOL_RESULT, ts, tool=name, tool_ok=ok, **fields)


def git_commit_count(root: Path) -> int:
    return len(support.git_log(root))


def git_last_message(root: Path) -> str:
    return support.git_log(root)[0]


def git_tracked(root: Path) -> List[str]:
    done = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True, check=False)
    return done.stdout.splitlines()


class MemoryCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = support.isolate_environment(self)
        self.home = self.tmp
        self.work = self.tmp / "work"
        self.root = self.tmp / "memory"
        self.work.mkdir()
        self.root.mkdir()
        self.root.chmod(0o700)
        self.config_file = self.tmp / "config.json"
        self.paths = MemoryPaths(self.root)
        self.config = self.make_config()
        self.repo = self.make_repo("api")

    def make_config(self, **overrides: Any) -> Config:
        values: Dict[str, Any] = {"capture_roots": (self.work,)}
        values.update(overrides)
        return support.make_config(self.root, **values)

    def make_repo(self, name: str, marker: Optional[Dict[str, Any]] = None) -> Path:
        repo = support.make_git_repo(self.work / name)
        if marker is not None:
            (repo / ".ai-memory-lite.json").write_text(json.dumps(marker), encoding="utf-8")
        return repo

    def write_config_file(self) -> None:
        support.write_config_file(self.config_file, self.config)

    def init_memory_git(self) -> None:
        support.make_git_repo(self.root)
        ensure_memory_root(self.paths)
