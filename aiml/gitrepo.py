from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import List, Optional, Sequence, Set

from aiml.storage import ensure_dir

GIT_TIMEOUT_SECONDS = 1.5
TERMINATE_GRACE_SECONDS = 0.5
COMMIT_USER_NAME = "ai-memory-lite"
COMMIT_USER_EMAIL = "ai-memory-lite@localhost"

_REMOTE_SECTION = re.compile(r'(?im)^[ \t]*\[[ \t]*remote[ \t]+"')
_GITDIR_LINE = re.compile(r"(?m)^gitdir:[ \t]*(.+?)[ \t]*$")


class GitError(Exception):
    pass


class _GitTimeout(GitError):
    pass


def _run_git(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
    options = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    if not sign:
        options += ["-c", "commit.gpgsign=false"]
    if args[0] == "commit":
        options += ["-c", "user.name=" + COMMIT_USER_NAME, "-c", "user.email=" + COMMIT_USER_EMAIL]
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    if timeout <= 0:
        raise _GitTimeout("no time left for git " + args[0])
    process = subprocess.Popen(
        ["git", "-C", str(repo_root), *options, *args],
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as err:
        _stop(process)
        raise _GitTimeout("git " + args[0] + " timed out") from err
    if process.returncode != 0:
        raise GitError("git " + args[0] + " failed: " + stderr.decode("utf-8", errors="replace").strip())
    return stdout.decode("utf-8", errors="surrogateescape")


def _stop(process: "subprocess.Popen[bytes]") -> None:
    process.terminate()
    try:
        process.wait(timeout=TERMINATE_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            stream.close()


def find_git_root(path: Path) -> Optional[Path]:
    resolved = path.resolve()
    for candidate in (resolved, *resolved.parents):
        if os.path.lexists(candidate / ".git"):
            return candidate
    return None


def _config_file(repo_root: Path) -> Optional[Path]:
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git / "config"
    if not dot_git.is_file():
        return None
    match = _GITDIR_LINE.search(dot_git.read_text(encoding="utf-8", errors="replace"))
    if match is None:
        return None
    git_dir = repo_root / match.group(1)
    commondir = git_dir / "commondir"
    if commondir.is_file():
        git_dir = git_dir / commondir.read_text(encoding="utf-8", errors="replace").strip()
    return git_dir / "config"


def has_remote(repo_root: Path) -> bool:
    config = _config_file(repo_root)
    if config is None or not config.is_file():
        return False
    return _REMOTE_SECTION.search(config.read_text(encoding="utf-8", errors="replace")) is not None


def init_repo(path: Path) -> None:
    if find_git_root(path) is not None:
        return
    ensure_dir(path)
    _run_git(path, ["init", "-q"], GIT_TIMEOUT_SECONDS)


def _relative_specs(repo_root: Path, pathspecs: Sequence[Path]) -> List[str]:
    root = repo_root.resolve()
    specs: List[str] = []
    for pathspec in pathspecs:
        resolved = pathspec.resolve()
        if root not in resolved.parents:
            raise GitError("pathspec is not inside the repository: " + str(pathspec))
        specs.append(resolved.relative_to(root).as_posix())
    return specs


def _status(repo_root: Path, specs: Sequence[str], timeout: float) -> List[str]:
    if not specs:
        return []
    output = _run_git(repo_root, ["status", "--porcelain", "-z", "--untracked-files=all", "--", *specs], timeout)
    fields = output.split("\0")
    paths: Set[str] = set()
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 4:
            continue
        paths.add(entry[3:])
        if "R" in entry[:2] or "C" in entry[:2]:
            if index < len(fields) and fields[index]:
                paths.add(fields[index])
            index += 1
    return sorted(paths)


def dirty_paths(repo_root: Path, pathspecs: Sequence[Path]) -> List[Path]:
    root = repo_root.resolve()
    return [root / rel for rel in _status(root, _relative_specs(root, pathspecs), GIT_TIMEOUT_SECONDS)]
