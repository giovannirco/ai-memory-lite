from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Sequence
from unittest import mock

_ENTRY_POINT = Path(__file__).resolve().parent.parent / "aiml.py"


def isolate_environment(test: unittest.TestCase) -> Path:
    holder = tempfile.TemporaryDirectory()
    test.addCleanup(holder.cleanup)
    base = Path(holder.name).resolve()
    git_config = base / ".gitconfig"
    git_config.write_text("", encoding="utf-8")
    patcher = mock.patch.dict(os.environ, {})
    patcher.start()
    test.addCleanup(patcher.stop)
    for name in list(os.environ):
        if name.startswith("GIT_") or name == "XDG_CONFIG_HOME":
            del os.environ[name]
    os.environ["HOME"] = str(base)
    os.environ["AIML_CONFIG"] = str(base / "config.json")
    os.environ["GIT_CONFIG_GLOBAL"] = str(git_config)
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    return base


def _git(repo_root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo_root), *args], check=True, capture_output=True, text=True)
    return done.stdout


def make_git_repo(path: Path, remote_url: Optional[str] = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    repo = path.resolve()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.invalid")
    if remote_url is not None:
        _git(repo, "remote", "add", "origin", remote_url)
    return repo


def git_log(repo_root: Path) -> List[str]:
    head = subprocess.run(["git", "-C", str(repo_root), "rev-parse", "-q", "--verify", "HEAD"], capture_output=True)
    if head.returncode != 0:
        return []
    return _git(repo_root, "log", "--format=%s").splitlines()


def run_cli(args: Sequence[str], stdin: str = "", env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    merged = dict(os.environ)
    merged.update(env or {})
    return subprocess.run(
        [sys.executable, str(_ENTRY_POINT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=merged,
        timeout=30,
    )
