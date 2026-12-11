from __future__ import annotations

import dataclasses
import fcntl
import os
import re
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Dict, List, Mapping, Optional, Sequence, Tuple

from aiml.redact import Redactor
from aiml.storage import (FILE_MODE, TEMP_FILE_PREFIX, ConfinementError, confine, ensure_dir, read_json,
                          write_json_atomic)

GIT_TIMEOUT_SECONDS = 1.5
TERMINATE_GRACE_SECONDS = 0.5
SCAN_MAX_BYTES = 262144
SCAN_SHARE = 0.5
CLEANUP_SHARE = 0.25
WRITE_MIN_SECONDS = 0.1
CLEANUP_SLACK_SECONDS = 0.05
SCAN_MIN_COST_BYTES = 4096
PENDING_RECORD_NAME = "commit-pending.json"
CONTENTS_RECORD_NAME = "commit-contents-pending.json"
BATCH_RECORD_NAME = "commit-batch.json"
TEMP_INDEX_MAX_AGE_SECONDS = 600.0
_SHOW_REF_MISSING = 2
COMMIT_USER_NAME = "ai-memory-lite"
COMMIT_USER_EMAIL = "ai-memory-lite@localhost"

_REMOTE_SECTION = re.compile(r'(?im)^[ \t]*\[[ \t]*remote[ \t]+"')
_GITDIR_LINE = re.compile(r"(?m)^gitdir:[ \t]*(.+?)[ \t]*$")
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CLEARED_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_AUTHOR_DATE",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_COMMITTER_DATE",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_REPLACE_REF_BASE",
)
_CLEARED_ENV_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


class GitError(Exception):
    pass


class _GitTimeout(GitError):
    pass


class _GitStillRunning(_GitTimeout):
    pass


class _GitExit(GitError):
    def __init__(self, message: str, returncode: int) -> None:
        super().__init__(message)
        self.returncode = returncode


_WRITE_COMMANDS = frozenset({"add", "commit", "reset", "rm", "update-index", "update-ref"})
_COMMIT_COMMANDS = frozenset({"commit", "commit-tree"})
_TEMP_INDEX_PREFIX = "aiml-index-"
_TEMP_INDEX_NAME = "index"
_FILE_MODE_ENTRY = "100644"
INDEX_LOCK_POLL_SECONDS = 0.1
_LEFT_RUNNING: List["subprocess.Popen[bytes]"] = []


@dataclass(frozen=True)
class CommitResult:
    committed: bool
    reason: str
    skipped_files: Tuple[str, ...] = ()
    unstaged_files: Tuple[str, ...] = ()


def _run_git(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False,
             index_file: Optional[Path] = None, stdin_data: Optional[bytes] = None) -> str:
    options = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    if not sign:
        options += ["-c", "commit.gpgsign=false"]
    if args[0] in _COMMIT_COMMANDS:
        for role in ("user", "author", "committer"):
            options += ["-c", role + ".name=" + COMMIT_USER_NAME, "-c", role + ".email=" + COMMIT_USER_EMAIL]
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    for name in list(env):
        if name in _CLEARED_ENV or name.startswith(_CLEARED_ENV_PREFIXES):
            del env[name]
    env["GIT_LITERAL_PATHSPECS"] = "1"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    if index_file is not None:
        env["GIT_INDEX_FILE"] = str(index_file)
    _reap_left_running()
    write = args[0] in _WRITE_COMMANDS
    if timeout <= 0 or (write and timeout < WRITE_MIN_SECONDS):
        raise _GitTimeout("too little time left to start git " + args[0])
    errors = tempfile.TemporaryFile() if write else None
    try:
        try:
            process = subprocess.Popen(
                ["git", "-C", str(repo_root), *options, *args],
                shell=False,
                stdin=subprocess.PIPE if stdin_data is not None and not write else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL if write else subprocess.PIPE,
                stderr=errors if errors is not None else subprocess.PIPE,
                env=env,
            )
        except OSError as err:
            raise GitError("cannot run git: " + str(err)) from err
        if errors is not None:
            _wait_for_write(process, errors, timeout, args[0])
            return ""
    finally:
        if errors is not None:
            errors.close()
    try:
        stdout, stderr = process.communicate(input=stdin_data, timeout=timeout)
    except subprocess.TimeoutExpired as err:
        _stop(process)
        raise _GitTimeout("git " + args[0] + " timed out") from err
    if process.returncode != 0:
        raise _GitExit("git " + args[0] + " failed: " + stderr.decode("utf-8", errors="replace").strip(),
                       process.returncode)
    return stdout.decode("utf-8", errors="surrogateescape")


def _reap_left_running() -> None:
    for process in list(_LEFT_RUNNING):
        if process.poll() is not None:
            _LEFT_RUNNING.remove(process)


def _wait_for_write(process: "subprocess.Popen[bytes]", errors: IO[bytes], timeout: float, name: str) -> None:
    try:
        returncode = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as err:
        _LEFT_RUNNING.append(process)
        raise _GitStillRunning("git " + name + " is still running and is left to finish") from err
    except BaseException:
        _LEFT_RUNNING.append(process)
        raise
    if returncode != 0:
        errors.seek(0)
        raise GitError("git " + name + " failed: " + errors.read().decode("utf-8", errors="replace").strip())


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


def find_git_dir(repo_root: Path) -> Optional[Path]:
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if not dot_git.is_file():
        return None
    match = _GITDIR_LINE.search(dot_git.read_text(encoding="utf-8", errors="replace"))
    if match is None:
        return None
    return repo_root / match.group(1)


def _config_file(repo_root: Path) -> Optional[Path]:
    git_dir = find_git_dir(repo_root)
    if git_dir is None:
        return None
    if git_dir == repo_root / ".git":
        return git_dir / "config"
    commondir = git_dir / "commondir"
    if commondir.is_file():
        git_dir = git_dir / commondir.read_text(encoding="utf-8", errors="replace").strip()
    return git_dir / "config"


def has_remote(repo_root: Path) -> bool:
    try:
        config = _config_file(repo_root)
        if config is None or not config.is_file():
            return False
        return _REMOTE_SECTION.search(config.read_text(encoding="utf-8", errors="replace")) is not None
    except OSError:
        return False


@dataclass(frozen=True)
class BranchStatus:
    head: str
    dirty: bool
    ahead: int
    behind: int


def branch_status(folder: Path, timeout: float) -> BranchStatus:
    """Read the branch, local changes and upstream distance of the work tree at folder with one git status."""
    output = _run_git(folder, ["status", "--porcelain=v2", "--branch"], timeout)
    oid = head = ""
    ahead = behind = 0
    dirty = False
    for line in output.split("\n"):
        if line.startswith("# branch.oid "):
            oid = line[len("# branch.oid "):]
        elif line.startswith("# branch.head "):
            head = line[len("# branch.head "):]
        elif line.startswith("# branch.ab "):
            counts = line.split()[2:4]
            ahead, behind = int(counts[0].lstrip("+")), int(counts[1].lstrip("-"))
        elif line and not line.startswith("#"):
            dirty = True
    if head == "(detached)":
        head = oid[:7]
    return BranchStatus(head=head, dirty=dirty, ahead=ahead, behind=behind)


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


def _status_codes(repo_root: Path, specs: Sequence[str], timeout: float) -> Dict[str, str]:
    if not specs:
        return {}
    output = _run_git(repo_root, ["status", "--porcelain", "-z", "--untracked-files=all", "--", *specs], timeout)
    fields = output.split("\0")
    codes: Dict[str, str] = {}
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 4:
            continue
        codes[entry[3:]] = entry[:2]
        if "R" in entry[:2] or "C" in entry[:2]:
            if index < len(fields) and fields[index]:
                codes.setdefault(fields[index], "D " if "R" in entry[:2] else entry[:2])
            index += 1
    return codes


def _status(repo_root: Path, specs: Sequence[str], timeout: float) -> List[str]:
    return sorted(_status_codes(repo_root, specs, timeout))


def _head_is_unborn(repo_root: Path, deadline: float) -> bool:
    try:
        ref = _run_git(repo_root, ["symbolic-ref", "-q", "HEAD"], deadline - time.monotonic()).strip()
    except _GitTimeout:
        raise
    except GitError:
        return False
    if not ref.startswith("refs/"):
        return False
    try:
        _run_git(repo_root, ["show-ref", "--exists", ref], deadline - time.monotonic())
    except _GitExit as error:
        return error.returncode == _SHOW_REF_MISSING
    return False


def committed_blobs(repo: Path, prefix: str, timeout: float) -> Dict[str, Tuple[str, str]]:
    root = repo.resolve()
    if not os.path.lexists(root / ".git"):
        raise GitError("not the top-level of a git repository: " + str(root))
    deadline = time.monotonic() + timeout
    try:
        output = _run_git(root, ["ls-tree", "-r", "-z", "HEAD", "--", prefix], timeout)
    except _GitTimeout:
        raise
    except GitError:
        if _head_is_unborn(root, deadline):
            return {}
        raise
    blobs: Dict[str, Tuple[str, str]] = {}
    for record in output.split("\0"):
        if not record:
            continue
        info, separator, path = record.partition("\t")
        fields = info.split(" ")
        if not separator or len(fields) != 3:
            raise GitError("unexpected git ls-tree output")
        blobs[path] = (fields[0], fields[2])
    return blobs


def read_blob(repo: Path, object_id: str, timeout: float) -> bytes:
    root = repo.resolve()
    if not os.path.lexists(root / ".git"):
        raise GitError("not the top-level of a git repository: " + str(root))
    if _OBJECT_ID.fullmatch(object_id) is None:
        raise GitError("invalid object id: " + object_id)
    return _run_git(root, ["cat-file", "blob", object_id], timeout).encode("utf-8", errors="surrogateescape")


def _literal_relative(root: Path, path: Path) -> str:
    literal = Path(os.path.normpath(str(path)))
    if not literal.is_absolute() or root not in literal.parents:
        raise GitError("path is not inside the repository: " + str(path))
    return literal.relative_to(root).as_posix()


def _scan_bytes(data: bytes, redactor: Redactor) -> bool:
    if len(data) > SCAN_MAX_BYTES:
        return False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return not redactor.find(text)


def _remove_temp_index(folder: Path) -> None:
    for name in (_TEMP_INDEX_NAME, _TEMP_INDEX_NAME + ".lock"):
        try:
            (folder / name).unlink()
        except FileNotFoundError:
            continue
    try:
        folder.rmdir()
    except OSError:
        return


def _entry_args(entries: Mapping[str, Optional[Tuple[str, str]]]) -> List[str]:
    args = ["update-index", "--add"]
    for rel in sorted(rel for rel, entry in entries.items() if entry is not None):
        mode, object_id = entries[rel]
        args += ["--cacheinfo", f"{mode},{object_id},{rel}"]
    removed = sorted(rel for rel, entry in entries.items() if entry is None)
    if removed:
        args += ["--force-remove", "--", *removed]
    return args


def _entries(contents: Mapping[str, Optional[bytes]], ids: Mapping[str, str]) -> Dict[str, Optional[Tuple[str, str]]]:
    return {rel: (_FILE_MODE_ENTRY, ids[rel]) if data is not None else None for rel, data in contents.items()}


def _build_tree(root: Path, git_dir: Path, head: Optional[str], entries: Mapping[str, Optional[Tuple[str, str]]],
                deadline: float) -> str:
    folder = Path(tempfile.mkdtemp(prefix=_TEMP_INDEX_PREFIX, dir=str(git_dir)))
    index = folder / _TEMP_INDEX_NAME
    try:
        if head is not None:
            _run_git(root, ["read-tree", head], deadline - time.monotonic(), index_file=index)
        _run_git(root, _entry_args(entries), deadline - time.monotonic(), index_file=index)
        return _run_git(root, ["write-tree"], deadline - time.monotonic(), index_file=index).strip()
    finally:
        _remove_temp_index(folder)


def _sweep_temp_indexes(git_dir: Path) -> None:
    cutoff = time.time() - TEMP_INDEX_MAX_AGE_SECONDS
    for folder in git_dir.iterdir():
        if not folder.name.startswith(_TEMP_INDEX_PREFIX) or folder.is_symlink() or not folder.is_dir():
            continue
        try:
            if folder.stat().st_mtime > cutoff:
                continue
            for entry in folder.iterdir():
                entry.unlink()
            folder.rmdir()
        except OSError:
            continue


def _update_real_index(root: Path, git_dir: Path, entries: Mapping[str, Optional[Tuple[str, str]]],
                       deadline: float) -> bool:
    while os.path.lexists(git_dir / "index.lock") and time.monotonic() < deadline:
        time.sleep(INDEX_LOCK_POLL_SECONDS)
    try:
        _run_git(root, _entry_args(entries), deadline - time.monotonic())
    except GitError:
        return False
    return True


def _common_dir(git_dir: Path) -> Path:
    commondir = git_dir / "commondir"
    if commondir.is_file():
        return git_dir / commondir.read_text(encoding="utf-8", errors="replace").strip()
    return git_dir


def _ref_locked(root: Path, git_dir: Path, deadline: float) -> bool:
    if os.path.lexists(git_dir / "HEAD.lock"):
        return True
    try:
        ref = _run_git(root, ["symbolic-ref", "-q", "HEAD"], deadline - time.monotonic()).strip()
    except _GitTimeout:
        raise
    except GitError:
        return False
    return ref.startswith("refs/") and os.path.lexists(_common_dir(git_dir) / (ref + ".lock"))


def _head_entries(root: Path, paths: Sequence[str], deadline: float) -> Dict[str, Optional[Tuple[str, str]]]:
    entries: Dict[str, Optional[Tuple[str, str]]] = {rel: None for rel in paths}
    output = _run_git(root, ["ls-tree", "-z", "HEAD", "--", *paths], deadline - time.monotonic())
    for record in output.split("\0"):
        info, separator, path = record.partition("\t")
        fields = info.split(" ")
        if separator and len(fields) == 3 and path in entries:
            entries[path] = (fields[0], fields[2])
    return entries


def _read_contents_record(record_file: Path) -> Tuple[Optional[str], List[str]]:
    try:
        record = read_json(record_file, {})
    except (OSError, ValueError):
        record = {}
    head_before = record.get("head_before")
    paths = record.get("paths")
    if (
        (head_before is not None and not isinstance(head_before, str))
        or not isinstance(paths, list)
        or not all(isinstance(rel, str) and _is_safe_relative(rel) for rel in paths)
    ):
        record_file.unlink()
        raise GitError("unreadable record of a git update-ref left running, removed: " + str(record_file))
    return head_before, paths


def _reconcile_contents(root: Path, git_dir: Path, record_file: Path, deadline: float) -> bool:
    if not record_file.exists():
        return True
    head_before, paths = _read_contents_record(record_file)
    head = _head(root, deadline)
    if head == head_before:
        if _ref_locked(root, git_dir, deadline):
            return False
        record_file.unlink()
        return True
    if not paths or _update_real_index(root, git_dir, _head_entries(root, paths, deadline), deadline):
        record_file.unlink()
    return True


def commit_contents(
    repo_root: Path,
    contents: Mapping[Path, Optional[bytes]],
    message: str,
    lock_file: Path,
    redactor: Redactor,
    sign: bool = False,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> CommitResult:
    root = repo_root.resolve()
    if not os.path.lexists(root / ".git"):
        return CommitResult(False, "no-repo")
    relative = {_literal_relative(root, path): data for path, data in contents.items()}
    try:
        return _commit_contents(root, relative, message, lock_file, redactor, sign, timeout)
    except OSError as err:
        raise GitError("commit failed: " + str(err)) from err


def _commit_contents(root: Path, relative: Mapping[str, Optional[bytes]], message: str, lock_file: Path,
                     redactor: Redactor, sign: bool, timeout: float) -> CommitResult:
    git_dir = find_git_dir(root)
    if git_dir is None:
        raise GitError("cannot find the git folder of " + str(root))
    deadline = time.monotonic() + timeout
    fd = _open_lock(lock_file)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return CommitResult(False, "locked")
        except OSError as err:
            raise GitError("cannot take commit lock " + str(lock_file) + ": " + str(err)) from err
        _sweep_temp_indexes(git_dir)
        if os.path.lexists(git_dir / "index.lock"):
            return CommitResult(False, "locked")
        record_file = _record_file(lock_file, PENDING_RECORD_NAME)
        contents_record = _record_file(lock_file, CONTENTS_RECORD_NAME)
        try:
            _landed, unstaged = _recover(root, record_file, deadline)
            if not _reconcile_contents(root, git_dir, contents_record, deadline) or _ref_locked(root, git_dir,
                                                                                               deadline):
                return CommitResult(False, "locked", (), unstaged)
        except _GitTimeout:
            return CommitResult(False, "timeout")
        result = _commit_contents_locked(root, git_dir, relative, message, redactor, sign, deadline, contents_record)
        return dataclasses.replace(result, unstaged_files=unstaged)
    finally:
        os.close(fd)


def _commit_contents_locked(root: Path, git_dir: Path, contents: Mapping[str, Optional[bytes]], message: str,
                            redactor: Redactor, sign: bool, deadline: float, record_file: Path) -> CommitResult:
    skipped = tuple(sorted(rel for rel, data in contents.items()
                           if data is not None and not _scan_bytes(data, redactor)))
    kept = {rel: data for rel, data in contents.items() if rel not in skipped}
    if not kept:
        return CommitResult(False, "nothing", skipped)
    try:
        head = _head(root, deadline)
    except _GitTimeout:
        return CommitResult(False, "timeout", skipped)
    try:
        ids: Dict[str, str] = {}
        for rel, data in kept.items():
            if data is not None:
                ids[rel] = _run_git(root, ["hash-object", "-w", "--stdin"], deadline - time.monotonic(),
                                    stdin_data=data).strip()
        entries = _entries(kept, ids)
        tree = _build_tree(root, git_dir, head, entries, deadline)
        if head is not None and tree == _run_git(root, ["rev-parse", head + "^{tree}"],
                                                 deadline - time.monotonic()).strip():
            if not _update_real_index(root, git_dir, entries, deadline):
                return CommitResult(False, "index-stale", skipped)
            return CommitResult(False, "nothing", skipped)
        args = ["commit-tree", tree, "-m", message] + (["-S"] if sign else []) + (["-p", head] if head else [])
        commit = _run_git(root, args, deadline - time.monotonic(), sign=sign).strip()
        old = head if head is not None else "0" * len(commit)
        try:
            _run_git(root, ["update-ref", "-m", message, "HEAD", commit, old], deadline - time.monotonic())
        except _GitStillRunning:
            _record_contents_left_running(record_file, head, sorted(kept))
            return CommitResult(False, "timeout", skipped)
        except GitError:
            raise
        except BaseException:
            _record_contents_left_running(record_file, head, sorted(kept))
            raise
    except _GitTimeout:
        return CommitResult(False, "timeout", skipped)
    except GitError:
        if _head_moved(root, head, deadline):
            return CommitResult(False, "moved", skipped)
        if _ref_locked(root, git_dir, deadline):
            return CommitResult(False, "locked", skipped)
        raise
    if not _update_real_index(root, git_dir, entries, deadline):
        return CommitResult(True, "index-stale", skipped)
    return CommitResult(True, "committed", skipped)


def _record_contents_left_running(record_file: Path, head_before: Optional[str], paths: Sequence[str]) -> None:
    try:
        write_json_atomic(record_file, {"head_before": head_before, "paths": list(paths)})
    except OSError as err:
        raise GitError("cannot record a git update-ref left running: " + str(err)) from err


def dirty_paths(repo_root: Path, pathspecs: Sequence[Path]) -> List[Path]:
    root = repo_root.resolve()
    if not os.path.lexists(root / ".git"):
        raise GitError("not the top-level of a git repository: " + str(root))
    return [root / rel for rel in _status(root, _relative_specs(root, pathspecs), GIT_TIMEOUT_SECONDS)]


_COMMIT = "commit"
_SKIP = "skip"
_LEAVE_OUT = "leave-out"


def _scan_size(path: Path) -> int:
    try:
        size = os.lstat(path).st_size
    except OSError:
        return 0
    return size if size <= SCAN_MAX_BYTES else 0


def _scan(path: Path, code: str, redactor: Redactor) -> str:
    if path.name.startswith(TEMP_FILE_PREFIX):
        return _LEAVE_OUT
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return _COMMIT if "D" in code else _LEAVE_OUT
    except OSError:
        return _SKIP
    if not stat.S_ISREG(info.st_mode) or info.st_size > SCAN_MAX_BYTES:
        return _SKIP
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return _LEAVE_OUT
    except OSError:
        return _SKIP
    if len(data) > SCAN_MAX_BYTES:
        return _SKIP
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return _SKIP
    return _SKIP if redactor.find(text) else _COMMIT


def _head(root: Path, deadline: float) -> Optional[str]:
    try:
        return _run_git(root, ["rev-parse", "-q", "--verify", "HEAD"], deadline - time.monotonic()).strip()
    except _GitTimeout:
        raise
    except GitError:
        return None


def _head_moved(root: Path, head_before: Optional[str], deadline: float) -> bool:
    try:
        return _head(root, deadline) not in (None, head_before)
    except _GitTimeout:
        return False


def _unstage(root: Path, paths: Sequence[str], head: Optional[str], deadline: float) -> None:
    if not paths:
        return
    command = ["reset", "-q", "--"] if head is not None else ["rm", "--cached", "--ignore-unmatch", "-q", "--"]
    try:
        _run_git(root, [*command, *paths], deadline - time.monotonic())
    except GitError as err:
        raise GitError("could not unstage after a failed commit, left staged: " + ", ".join(paths) + ": "
                       + str(err)) from err


def _record_file(lock_file: Path, name: str) -> Path:
    try:
        return confine(lock_file.parent, lock_file.parent / name)
    except ConfinementError as err:
        raise GitError("refusing a linked commit record: " + str(err)) from err


def _open_lock(lock_file: Path) -> int:
    try:
        ensure_dir(lock_file.parent)
        return os.open(lock_file, os.O_RDWR | os.O_CREAT, FILE_MODE)
    except OSError as err:
        raise GitError("cannot open commit lock " + str(lock_file) + ": " + str(err)) from err


def commit_paths(
    repo_root: Path,
    pathspecs: Sequence[Path],
    message: str,
    lock_file: Path,
    redactor: Redactor,
    sign: bool = False,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> CommitResult:
    root = repo_root.resolve()
    if not os.path.lexists(root / ".git"):
        return CommitResult(False, "no-repo")
    deadline = time.monotonic() + timeout
    fd = _open_lock(lock_file)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return CommitResult(False, "locked")
        except OSError as err:
            raise GitError("cannot take commit lock " + str(lock_file) + ": " + str(err)) from err
        record_file = _record_file(lock_file, PENDING_RECORD_NAME)
        contents_record = _record_file(lock_file, CONTENTS_RECORD_NAME)
        batch_file = _record_file(lock_file, BATCH_RECORD_NAME)
        try:
            landed, unstaged = _recover(root, record_file, deadline)
            git_dir = find_git_dir(root)
            if git_dir is not None and not _reconcile_contents(root, git_dir, contents_record, deadline):
                return CommitResult(False, "locked", (), unstaged)
        except _GitTimeout:
            return CommitResult(False, "timeout")
        try:
            max_files = _read_batch(batch_file)
            result, selected, backlog = _commit_locked(root, pathspecs, message, redactor, sign, timeout, deadline,
                                                       record_file, max_files)
        except GitError as err:
            if not unstaged:
                raise
            raise GitError(str(err) + "; also unstaged after a git write left running: " + ", ".join(unstaged)) from err
        timed_out = result.reason == "timeout"
        if landed and timed_out:
            result = CommitResult(True, "partial", result.skipped_files)
        if timed_out and selected:
            _write_batch(batch_file, max(1, selected // 2))
        elif result.committed and not timed_out and max_files is not None and max_files * 2 < backlog:
            _write_batch(batch_file, max_files * 2)
        elif result.committed and not timed_out:
            _remove_batch(batch_file)
        return dataclasses.replace(result, unstaged_files=unstaged)
    finally:
        os.close(fd)


def _read_batch(batch_file: Path) -> Optional[int]:
    try:
        record = read_json(batch_file, {})
    except (OSError, ValueError):
        return None
    max_files = record.get("max_files")
    if isinstance(max_files, bool) or not isinstance(max_files, int) or max_files < 1:
        return None
    return max_files


def _write_batch(batch_file: Path, max_files: int) -> None:
    try:
        write_json_atomic(batch_file, {"max_files": max_files})
    except OSError as err:
        raise GitError("cannot record the next commit batch size: " + str(err)) from err


def _remove_batch(batch_file: Path) -> None:
    try:
        batch_file.unlink()
    except FileNotFoundError:
        return
    except OSError as err:
        raise GitError("cannot remove the commit batch size: " + str(err)) from err


def _commit_locked(root: Path, pathspecs: Sequence[Path], message: str, redactor: Redactor, sign: bool,
                   timeout: float, deadline: float, record_file: Path,
                   max_files: Optional[int]) -> Tuple[CommitResult, int, int]:
    start = time.monotonic()
    work_deadline = deadline - max(timeout * CLEANUP_SHARE, WRITE_MIN_SECONDS + CLEANUP_SLACK_SECONDS)
    scan_deadline = min(start + timeout * SCAN_SHARE, work_deadline - 2 * WRITE_MIN_SECONDS)
    try:
        codes = _status_codes(root, _relative_specs(root, pathspecs), work_deadline - time.monotonic())
    except _GitTimeout:
        return CommitResult(False, "timeout"), 0, 0
    files: List[str] = []
    skipped_list: List[str] = []
    complete = True
    limited = False
    seconds_per_byte = 0.0
    for rel in sorted(codes):
        if max_files is not None and len(files) >= max_files:
            complete = False
            limited = True
            break
        now = time.monotonic()
        size = _scan_size(root / rel)
        if now >= scan_deadline or (files and now + size * seconds_per_byte > scan_deadline):
            complete = False
            break
        verdict = _scan(root / rel, codes[rel], redactor)
        seconds_per_byte = max(seconds_per_byte, (time.monotonic() - now) / max(size, SCAN_MIN_COST_BYTES))
        if verdict == _COMMIT:
            files.append(rel)
        elif verdict == _SKIP:
            skipped_list.append(rel)
    skipped = tuple(sorted(skipped_list))
    if not files:
        return CommitResult(False, "nothing" if complete else "timeout", skipped), 0, 0
    return _commit_files(root, codes, files, skipped, complete, message, sign, deadline, work_deadline,
                         record_file), len(files), len(codes) if limited else 0


def _commit_files(root: Path, codes: Mapping[str, str], files: Sequence[str], skipped: Tuple[str, ...],
                  complete: bool, message: str, sign: bool, deadline: float, work_deadline: float,
                  record_file: Path) -> CommitResult:
    if work_deadline - time.monotonic() <= 0:
        return CommitResult(False, "timeout", skipped)
    staged = [rel for rel in files if os.path.lexists(root / rel) or codes[rel][1:] == "D"]
    clean_before = [rel for rel in staged if codes[rel] == "??" or codes[rel][0] == " "]
    try:
        head_before = _head(root, work_deadline)
    except _GitTimeout:
        return CommitResult(False, "timeout", skipped)
    if head_before is None:
        clean_before = [rel for rel in clean_before if codes[rel] == "??"]
    try:
        if staged:
            _run_git(root, ["add", "--", *staged], work_deadline - time.monotonic())
    except _GitStillRunning:
        _record_left_running(record_file, head_before, staged, clean_before)
        return CommitResult(False, "timeout", skipped)
    except _GitTimeout:
        return CommitResult(False, "timeout", skipped)
    except GitError:
        raise
    except BaseException:
        _record_left_running(record_file, head_before, staged, clean_before)
        raise
    tracked = [rel for rel in files if codes[rel] not in ("AD", "RD", "CD")]
    if not tracked:
        return CommitResult(False, "nothing", skipped)
    try:
        _run_git(root, ["commit", "-q", "-m", message, "--", *tracked], work_deadline - time.monotonic(),
                 sign=sign)
    except _GitStillRunning:
        if _head_moved(root, head_before, deadline):
            return CommitResult(True, "partial", skipped)
        _record_left_running(record_file, head_before, tracked, clean_before)
        return CommitResult(False, "timeout", skipped)
    except _GitTimeout:
        _unstage(root, clean_before, head_before, deadline)
        return CommitResult(False, "timeout", skipped)
    except GitError:
        _unstage(root, clean_before, head_before, deadline)
        raise
    except BaseException:
        _record_left_running(record_file, head_before, tracked, clean_before)
        raise
    if not complete:
        return CommitResult(True, "partial", skipped)
    return CommitResult(True, "committed", skipped)


def _record_left_running(record_file: Path, head_before: Optional[str], paths: Sequence[str],
                         clean_before: Sequence[str]) -> None:
    try:
        write_json_atomic(record_file, {"head_before": head_before, "paths": list(paths),
                                        "clean_before": list(clean_before)})
    except OSError as err:
        raise GitError("cannot record a git write left running: " + str(err)) from err


def _recover(root: Path, record_file: Path, deadline: float) -> Tuple[bool, Tuple[str, ...]]:
    if not record_file.exists():
        return False, ()
    git_dir = find_git_dir(root)
    if git_dir is None or os.path.lexists(git_dir / "index.lock"):
        return False, ()
    head_before, clean_before = _read_record(record_file)
    head = _head(root, deadline)
    if head is not None and head != head_before:
        record_file.unlink()
        return True, ()
    _unstage(root, clean_before, head, deadline)
    record_file.unlink()
    return False, tuple(sorted(clean_before))


def _read_record(record_file: Path) -> Tuple[Optional[str], List[str]]:
    try:
        record = read_json(record_file, {})
    except (OSError, ValueError):
        record = {}
    head_before = record.get("head_before")
    clean_before = record.get("clean_before")
    if (
        (head_before is not None and not isinstance(head_before, str))
        or not isinstance(clean_before, list)
        or not all(isinstance(rel, str) and _is_safe_relative(rel) for rel in clean_before)
    ):
        record_file.unlink()
        raise GitError("unreadable record of a git write left running, removed: " + str(record_file))
    return head_before, clean_before


def _is_safe_relative(rel: str) -> bool:
    return bool(rel) and not rel.startswith("/") and ".." not in rel.split("/")
