from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from unittest import mock

from aiml.config import Config, Models, ProjectSettings
from aiml.storage import MemoryPaths, ensure_memory_root

_ENTRY_POINT = Path(__file__).resolve().parent.parent / "aiml.py"
_PATH_FIELDS = ("memory_root", "worklog_root", "native_memory_dir", "statusline_command")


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


def make_config(memory_root: Path, **overrides: Any) -> Config:
    config = Config(
        memory_root=memory_root,
        worklog_root=None,
        capture_roots=(),
        timezone="UTC",
        brief_max_chars=4000,
        commit_interval_minutes=10,
        raw_retention_days=0,
        redact_extra_patterns=(),
        redact_allowlist=(),
        models=Models(),
        worklog_min_new_events=8,
        worklog_interval_minutes=20,
        distill_min_events=8,
        distill_min_minutes=2,
        distill_max_sessions_per_run=3,
        native_memory_dir=None,
        git_sign_commits=False,
    )
    return dataclasses.replace(config, **overrides)


def write_config_file(path: Path, config: Config) -> Path:
    data = dataclasses.asdict(config)
    for name in _PATH_FIELDS:
        data[name] = None if data[name] is None else str(data[name])
    data["capture_roots"] = [str(root) for root in config.capture_roots]
    data["redact_allowlist"] = list(config.redact_allowlist)
    data["projects"] = {str(root): _project_entry(settings) for root, settings in config.projects.items()}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _project_entry(settings: ProjectSettings) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"ignore_paths": list(settings.ignore_paths)}
    if settings.project is not None:
        entry["project"] = settings.project
    if settings.capture is not None:
        entry["capture"] = settings.capture
    return entry


def make_memory_root(base: Path, git: bool = True) -> MemoryPaths:
    base.mkdir(parents=True, exist_ok=True)
    base.chmod(0o700)
    root = base.resolve()
    if git:
        make_git_repo(root)
    paths = MemoryPaths(root=root)
    ensure_memory_root(paths)
    return paths
