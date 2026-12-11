from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import signal
import stat
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from aiml import agent_text, distill, gitrepo, health, pages, worklog
from aiml.adapters.base import ForeignHooksError, InstallChange, InstallError, apply_changes, get_adapter
from aiml.adapters.claude_code import is_memory_hook_command
from aiml.brief import escape_untrusted, wrap_untrusted
from aiml.config import Config, ConfigError, load_config
from aiml.event import SESSION_ID_PATTERN, Event, parse_ts, utc_now
from aiml.frontmatter import FrontmatterError, parse_frontmatter
from aiml.handoff import HandoffError, build_manual_handoff, cancel, claim, list_open, render_handoff, write_open
from aiml.hooks import HookResult, finish_event, handle_event
from aiml.identity import MarkerError, resolve_project, slugify_key
from aiml.pages import Page, PageError
from aiml.redact import Redactor
from aiml.search.engine import SearchHit, search
from aiml.storage import ConfinementError, MemoryPaths, ensure_memory_root
from aiml.worklog import WorklogError

HOOK_DEADLINE_SECONDS = 2.0
_EMPTY_RESULT = "{}"
_FINISH_DEADLINE = "hook deadline reached in the finish step"
_AGENT = "claude-code"
_DEFAULT_SESSION = "manual"
_NEEDS_TERMINAL = "install and uninstall need a terminal"
_HANDOFF_NEEDS_TERMINAL = "handoff --file and other projects need a terminal"
_CONFIRM_PROMPT = "Apply these changes? [y/N] "
_LOCAL_SETTINGS_NAME = "settings.local.json"
_TEXT_MAX_BYTES = 65536
_HANDOFF_SUFFIX = ".md"
_PAGE_NEEDS_TERMINAL = "page --file and other projects need a terminal"
_WORKLOG_NEEDS_TERMINAL = "worklog --file needs a terminal"
_WORKLOG_NOT_CONFIGURED = "work log is not configured (set worklog_root)"
_HEREDOC_DELIMITER = "AIML_TASK"
_FRONTMATTER_LINE = re.compile(r"^line (\d+):")
COMMIT_TIMEOUT_SECONDS = 10.0
LOCK_RETRY_SECONDS = 5.0
LOCK_RETRY_INTERVAL_SECONDS = 0.1
HEAD_CHECK_TIMEOUT_SECONDS = 10.0
_PENDING_NEEDS_TERMINAL = "pending {} needs an interactive terminal on stdin and stdout; run it yourself in a separate terminal (the ! prefix has no terminal)"
_PENDING_REFUSED = "refused, nothing changed"
_PENDING_PROMPTS = {"approve": "Approve", "reject": "Reject"}
_DIFF_UNAVAILABLE = "diff: not available (the proposal or its target cannot be shown)"
_APPROVE_STOPPED = "pending approve stopped partway"
_APPROVE_NOT_COMMITTED = ("approved files are written but not committed; propose and approve the same text "
                          "again, or commit them yourself")
_HIDDEN_NOTE = "note: the current text is shown with <U+XXXX> escapes for hidden characters"
_NOT_COMMITTED_NOTE = "note: the current file is not the committed copy"
_RECENT_GIT_FAILED ="cannot read the committed pages; see aiml status"
_SNIPPET_MAX_CHARS = 400


class _Deadline(BaseException):
    pass


def _log_hook_error(config: Optional[Config], where: str, error: BaseException) -> None:
    if config is not None:
        health.log_error(MemoryPaths(config.memory_root), where, error)
        return
    try:
        sys.stderr.write(f"aiml: {where} {type(error).__name__}: {error}\n")
    except Exception:
        return


def _silence_stdout() -> None:
    try:
        target = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    if target == 1:
        return
    try:
        os.dup2(target, 1)
    except OSError:
        return
    finally:
        os.close(target)


def _run_hook(agent: str, event_name: str) -> int:
    state: Dict[str, bool] = {"printed": False}
    empty = _EMPTY_RESULT

    def emit(text: str) -> None:
        if state["printed"]:
            return
        try:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
        except (OSError, ValueError, AttributeError) as error:
            _log_hook_error(config, "emit:" + event_name, error)
            _silence_stdout()
            return
        state["printed"] = True

    def on_alarm(signum: int, frame: Any) -> None:
        raise _Deadline()

    deadline = time.monotonic() + HOOK_DEADLINE_SECONDS
    previous = signal.signal(signal.SIGALRM, on_alarm)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
    signal.setitimer(signal.ITIMER_REAL, HOOK_DEADLINE_SECONDS)
    config: Optional[Config] = None
    event: Optional[Event] = None
    try:
        try:
            config = load_config()
            adapter = get_adapter(agent)
            empty = adapter.render(event_name, HookResult())
            event = adapter.parse(event_name, json.loads(sys.stdin.read()), utc_now())
            result = None if event is None else handle_event(event, config, deadline - time.monotonic())
            output = empty if result is None else adapter.render(event_name, result)
        except (Exception, _Deadline) as error:
            event = None
            output = empty
            _log_hook_error(config, "hook:" + event_name, error)
        emit(output)
        if event is not None and config is not None:
            try:
                finish_event(event, config, deadline - time.monotonic())
            except Exception as error:
                _log_hook_error(config, "finish:" + event_name, error)
    except _Deadline:
        if state["printed"]:
            _log_hook_error(config, "finish:" + event_name, RuntimeError(_FINISH_DEADLINE))
        emit(empty)
    finally:
        signal.signal(signal.SIGALRM, signal.SIG_IGN)
        signal.setitimer(signal.ITIMER_REAL, 0)
        if previous is not None:
            signal.signal(signal.SIGALRM, previous)
    return 0


class _UserError(Exception):
    pass


def _tool_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _python_path() -> Path:
    return Path(os.path.abspath(sys.executable))


def _fail(message: str) -> int:
    sys.stderr.write("aiml: " + " ".join(message.splitlines()) + "\n")
    return 1


def _status_value(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if value is None:
        return "none"
    if isinstance(value, list):
        return ", ".join(str(item) for item in value) if value else "none"
    return str(value)


def _memory_hook_count(data: Dict[str, Any]) -> int:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return 0
    count = 0
    for groups in hooks.values():
        for group in groups if isinstance(groups, list) else []:
            inner = group.get("hooks") if isinstance(group, dict) else None
            for entry in inner if isinstance(inner, list) else []:
                command = entry.get("command") if isinstance(entry, dict) else None
                if isinstance(command, str) and is_memory_hook_command(command):
                    count += 1
    return count


def _local_settings_report(path: Path) -> Dict[str, Any]:
    report: Dict[str, Any] = {"path": str(path), "memory_hooks": 0, "unreadable": False}
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return report
    except (OSError, ValueError):
        report["unreadable"] = True
        return report
    if not isinstance(data, dict):
        report["unreadable"] = True
        return report
    report["memory_hooks"] = _memory_hook_count(data)
    return report


def _status_lines(report: Dict[str, Any]) -> List[str]:
    lines: List[str] = []
    for key in sorted(report):
        if key == "pending_by_project":
            for project_key in sorted(report[key]):
                shown = project_key.encode("unicode_escape").decode("ascii")
                lines.append(f"pending_by_project.{shown}: {report[key][project_key]}")
            continue
        if key == "projects_unmatched":
            lines.append(f"{key}: {len(report[key])}")
            continue
        if key != "claude_code":
            lines.append(f"{key}: {_status_value(report[key])}")
            continue
        claude = report[key]
        policy = claude["managed_policy"]
        local = claude["local_settings"]
        lines.append(f"claude_code.installed: {_status_value(claude['installed'])}")
        lines.append(f"claude_code.hooks_missing: {_status_value(claude['hooks_missing'])}")
        lines.append(f"claude_code.settings_unreadable: {_status_value(claude['settings_unreadable'])}")
        lines.append(f"claude_code.install_outdated: {_status_value(claude['install_outdated'])}")
        for name in ("present", "hooks_blocked", "skills_blocked", "agents_blocked", "unreadable"):
            lines.append(f"claude_code.managed_policy.{name}: {_status_value(policy[name])}")
        lines.append(f"claude_code.local_settings.memory_hooks: {local['memory_hooks']}")
        lines.append(f"claude_code.local_settings.unreadable: {_status_value(local['unreadable'])}")
    if report["memory_folder_open_to_others"]:
        lines.append("warning: other users can read the memory folder %s; run chmod 700 on it" % report["memory_root"])
    if report["memory_git_folder_open_to_others"]:
        lines.append("warning: other users can read the git folder %s of the memory repository; run chmod 700 on it"
                     % report["memory_git_folder"])
    for root in report["projects_unmatched"]:
        lines.append("warning: the projects entry %s in config.json matches no repository root"
                     % health.escaped_path(Path(root)))
    claude = report["claude_code"]
    if claude["settings_unreadable"]:
        lines.append("warning: %s cannot be parsed; Claude Code may not run the memory hooks" % claude["settings_path"])
    if claude["hooks_missing"]:
        lines.append("warning: the memory hooks for %s are missing from %s; run aiml install --agent claude-code again"
                     % (", ".join(claude["hooks_missing"]), claude["settings_path"]))
    if claude["install_outdated"]:
        lines.append("warning: the install is older than this version of the tool; "
                     "run aiml install --agent claude-code again")
    local = claude["local_settings"]
    if local["memory_hooks"] > 0:
        lines.append("warning: %d hook command(s) of a memory system are in %s; install does not manage that file"
                     % (local["memory_hooks"], local["path"]))
    return lines


def _run_status(config: Config, as_json: bool) -> int:
    paths = MemoryPaths(config.memory_root)
    report = health.status_report(paths, config)
    adapter = get_adapter(_AGENT)
    claude = adapter.status()
    claude["local_settings"] = _local_settings_report(adapter.claude_dir / _LOCAL_SETTINGS_NAME)
    claude["settings_path"] = str(adapter.settings_path)
    claude["install_outdated"] = adapter.install_outdated(_tool_dir(), config)
    report["claude_code"] = claude
    if as_json:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        return 0
    sys.stdout.write("".join(line + "\n" for line in _status_lines(report)))
    return 0


def _project_key(config: Config, value: Optional[str]) -> str:
    if value is None:
        try:
            return resolve_project(Path.cwd(), config.projects).key
        except (MarkerError, OSError) as error:
            raise _UserError(f"cannot name the project here: {error}") from error
    if slugify_key(value) != value:
        raise _UserError(f"invalid project key {value!r}")
    return value


def _session_id(value: Optional[str]) -> str:
    if value is None:
        return _DEFAULT_SESSION
    if re.fullmatch(SESSION_ID_PATTERN, value) is None:
        raise _UserError(f"invalid session id {value!r}")
    return value


def _commit_handoffs(config: Config, paths: MemoryPaths, key: str, action: str, handoff_id: str) -> None:
    repo_root = gitrepo.find_git_root(paths.root)
    if repo_root is None:
        return
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    problem = ""
    try:
        result = gitrepo.commit_paths(repo_root=repo_root, pathspecs=[paths.handoffs_open_dir(key).parent],
                                      message=f"handoff({key}): {action} {handoff_id}",
                                      lock_file=paths.commit_lock(), redactor=redactor, sign=config.git_sign_commits)
    except gitrepo.GitError as error:
        problem = str(error)
    else:
        if result.reason == "locked":
            return
        if result.reason not in ("committed", "partial", "nothing"):
            problem = f"commit {result.reason}"
        elif result.skipped_files or result.unstaged_files:
            problem = "left out of the commit: " + ", ".join(result.skipped_files + result.unstaged_files)
    if problem:
        health.log_error(paths, "handoff:" + action, RuntimeError(problem))
        sys.stderr.write("aiml: the handoff change was not fully committed; see aiml status\n")


def _read_text(file: Optional[str], what: str) -> str:
    source = "standard input" if file is None else file
    try:
        if file is None:
            data = sys.stdin.buffer.read(_TEXT_MAX_BYTES + 1)
        else:
            with open(file, "rb") as handle:
                data = handle.read(_TEXT_MAX_BYTES + 1)
    except OSError as error:
        raise _UserError(f"cannot read {source}: {error}") from error
    if len(data) > _TEXT_MAX_BYTES:
        raise _UserError(f"{what} from {source} is over {_TEXT_MAX_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise _UserError(f"{what} from {source} is not UTF-8") from error


def _refuse_existing(paths: MemoryPaths, key: str, handoff_id: str) -> None:
    name = handoff_id + _HANDOFF_SUFFIX
    for folder in (paths.handoffs_open_dir(key), paths.handoffs_claimed_dir(key)):
        if os.path.lexists(folder / name):
            raise _UserError(f"a handoff named {handoff_id} already exists; try again in a second")


def _is_current_project(config: Config, value: str) -> bool:
    try:
        return resolve_project(Path.cwd(), config.projects).key == value
    except (MarkerError, OSError):
        return False


def _run_handoff(config: Config, parsed: argparse.Namespace) -> int:
    key = _project_key(config, parsed.project)
    from_file = parsed.action == "create" and parsed.file is not None
    other_project = parsed.project is not None and not _is_current_project(config, key)
    if (from_file or other_project) and not sys.stdin.isatty():
        sys.stderr.write("aiml: " + _HANDOFF_NEEDS_TERMINAL + "\n")
        return 2
    paths = MemoryPaths(config.memory_root)
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    if parsed.action == "list":
        lines = []
        for handoff in list_open(paths, key):
            summary = agent_text.for_agent(handoff.summary, redactor)
            first = summary.splitlines()[0] if summary else ""
            lines.append(f"{handoff.id}\t{handoff.kind}\t{handoff.updated}\t{first}")
        if lines:
            _print_for_agent("\n".join(lines), redactor)
        return 0
    if parsed.action == "create":
        session_id = _session_id(parsed.session)
        text = _read_text(parsed.file, "handoff text")
        handoff = build_manual_handoff(text, key, session_id, _AGENT, utc_now(), redactor)
        _refuse_existing(paths, key, handoff.id)
        ensure_memory_root(paths)
        write_open(paths, handoff)
        _commit_handoffs(config, paths, key, "create", handoff.id)
        sys.stdout.write(handoff.id + "\n")
        return 0
    if parsed.action == "claim":
        found = [handoff for handoff in list_open(paths, key) if handoff.id == parsed.id]
        if not found or not claim(paths, found[0]):
            raise _UserError(f"no open handoff {parsed.id!r} in project {key}")
        _print_for_agent(render_handoff(found[0]), redactor)
        sys.stdout.flush()
        _commit_handoffs(config, paths, key, "claim", found[0].id)
        return 0
    if not cancel(paths, key, parsed.id):
        raise _UserError(f"no open handoff {parsed.id!r} in project {key}")
    _commit_handoffs(config, paths, key, "cancel", parsed.id)
    return 0


def _repo_name(repo_root: Path, file: Path) -> str:
    try:
        return file.relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return str(file)


def _commit_with_retries(config: Config, paths: MemoryPaths, repo_root: Path,
                         contents: Mapping[Path, Optional[bytes]], message: str) -> gitrepo.CommitResult:
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    deadline = time.monotonic() + LOCK_RETRY_SECONDS
    while True:
        result = gitrepo.commit_contents(repo_root=repo_root, contents=contents, message=message,
                                         lock_file=paths.commit_lock(), redactor=redactor,
                                         sign=config.git_sign_commits, timeout=COMMIT_TIMEOUT_SECONDS)
        if result.reason != "locked" or time.monotonic() >= deadline:
            return result
        time.sleep(LOCK_RETRY_INTERVAL_SECONDS)


def _mismatched(repo_root: Path, contents: Mapping[Path, Optional[bytes]], skipped: Sequence[str]) -> List[str]:
    found: List[str] = []
    for file, data in contents.items():
        name = _repo_name(repo_root, file)
        if name in skipped:
            continue
        entry = gitrepo.committed_blobs(repo_root, name, COMMIT_TIMEOUT_SECONDS).get(name)
        if data is None:
            if entry is not None:
                found.append(name)
        elif entry is None or entry[0] not in pages.REGULAR_FILE_MODES:
            found.append(name)
        elif pages.git_blob_id(data, len(entry[1])) != entry[1]:
            found.append(name)
    return found


def _report_commit(paths: MemoryPaths, line: str, detail: str) -> None:
    health.log_error(paths, "cli:commit", RuntimeError(line + ": " + detail))
    sys.stderr.write("aiml: " + line + "\n")


def _commit_files(config: Config, paths: MemoryPaths, contents: Mapping[Path, Optional[bytes]],
                  message: str) -> bool:
    repo_root = gitrepo.find_git_root(paths.root)
    if repo_root is None:
        sys.stderr.write("aiml: not committed (memory root is not in a git repository)\n")
        return True
    names = ", ".join(_repo_name(repo_root, file) for file in contents)
    try:
        result = _commit_with_retries(config, paths, repo_root, contents, message)
    except (gitrepo.GitError, OSError, ValueError) as error:
        _report_commit(paths, f"not committed (git error): {names}", str(error))
        return False
    if result.reason == "index-stale" and not result.committed:
        _report_commit(paths, "the git index was not updated: " + names, message)
        return True
    if not (result.committed or result.reason == "nothing"):
        _report_commit(paths, f"not committed ({result.reason}): {names}", message)
        return False
    try:
        mismatched = _mismatched(repo_root, contents, result.skipped_files)
    except (gitrepo.GitError, OSError, ValueError) as error:
        _report_commit(paths, "could not check the committed content: " + names, str(error))
        return False
    if result.reason == "index-stale":
        _report_commit(paths, "committed, but the git index was not updated: " + names, message)
    elif mismatched:
        _report_commit(paths, "committed content differs from what was written: " + ", ".join(mismatched), message)
    if result.skipped_files:
        _report_commit(paths, "not committed, secret scan matched " + ", ".join(result.skipped_files), message)
    if result.unstaged_files:
        _report_commit(paths, "unstaged after an interrupted commit: " + ", ".join(result.unstaged_files), message)
    return not (mismatched or result.skipped_files)


def _protected_at_head(paths: MemoryPaths, key: str, path: str) -> bool:
    repo_root = gitrepo.find_git_root(paths.root)
    if repo_root is None:
        return False
    name = _repo_name(repo_root, paths.project_dir(key) / path)
    try:
        entry = gitrepo.committed_blobs(repo_root, name, HEAD_CHECK_TIMEOUT_SECONDS).get(name)
        if entry is None:
            return False
        if entry[0] not in pages.REGULAR_FILE_MODES:
            return True
        data = gitrepo.read_blob(repo_root, entry[1], HEAD_CHECK_TIMEOUT_SECONDS)
    except gitrepo.GitError as error:
        raise _UserError(f"{path}: cannot check the committed copy: {error}") from error
    try:
        meta, _body = parse_frontmatter(data.decode("utf-8"))
    except (UnicodeDecodeError, FrontmatterError):
        return True
    return pages.is_protected(path, meta)


def _frontmatter_message(path: str, error: BaseException) -> str:
    line = _FRONTMATTER_LINE.match(str(error))
    return f"{path}: the frontmatter is not valid" + (f" (line {line.group(1)})" if line else "")


def _page_error_message(path: str, error: Exception) -> str:
    cause = error if isinstance(error, FrontmatterError) else error.__cause__
    if isinstance(cause, FrontmatterError):
        return _frontmatter_message(path, cause)
    return str(error)


def _submitted_page(path: str, file: Optional[str]) -> Page:
    text = _read_text(file, "page text")
    if not text.strip():
        raise _UserError(f"{path}: the page text is empty")
    try:
        meta, body = parse_frontmatter(text)
    except FrontmatterError as error:
        raise _UserError(_frontmatter_message(path, error)) from error
    if not body.strip():
        raise _UserError(f"{path}: the page body is empty")
    return Page(path, meta, body)


def _page_text(paths: MemoryPaths, key: str, path: str) -> str:
    pages.read_page(paths, key, path)
    data = _read_regular_file(paths.project_dir(key) / path)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise _UserError(f"{path}: not UTF-8") from error


def _pending_contents(paths: MemoryPaths, key: str, proposal_id: str, text: str) -> Dict[Path, Optional[bytes]]:
    return {paths.project_dir(key) / pages.PENDING_FOLDER / f"{proposal_id}.md": text.encode("utf-8")}


def _read_regular_file(path: Path) -> bytes:
    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(f"not a regular file: {path.name}")
        return handle.read()


def _log_contents(paths: MemoryPaths, key: str, now: str) -> Dict[Path, Optional[bytes]]:
    log_file = paths.project_dir(key) / f"log-{now[:7]}.md"
    try:
        return {log_file: _read_regular_file(log_file)}
    except OSError as error:
        repo_root = gitrepo.find_git_root(paths.root) or paths.root
        _report_commit(paths, "not committed (log unreadable): " + _repo_name(repo_root, log_file), str(error))
        return {}


def _proposed(config: Config, paths: MemoryPaths, key: str, path: str, proposal_id: str, text: str) -> int:
    _commit_files(config, paths, _pending_contents(paths, key, proposal_id, text), f"pending({key}): propose {path}")
    sys.stdout.write(f"proposed {path} as {proposal_id}: protected page, waiting for human approval\n")
    return 2


def _page_write(config: Config, paths: MemoryPaths, key: str, parsed: argparse.Namespace) -> int:
    path = pages.validate_page_path(parsed.path)
    page = _submitted_page(path, parsed.file)
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    now = utc_now()
    protected = _protected_at_head(paths, key, path)
    ensure_memory_root(paths)
    if protected:
        proposal = pages.propose(paths, key, path, "write", page, pages.PROTECTED_WRITE_REASON, None, redactor, now)
        return _proposed(config, paths, key, path, proposal.id, proposal.text)
    outcome = pages.write_page(paths, key, page, redactor, now)
    if outcome.status == "proposed":
        return _proposed(config, paths, key, path, Path(outcome.path).stem, outcome.text)
    contents: Dict[Path, Optional[bytes]] = {paths.project_dir(key) / path: outcome.text.encode("utf-8")}
    contents.update(_log_contents(paths, key, now))
    _commit_files(config, paths, contents, f"page({key}): write {path}")
    sys.stdout.write(f"written {path}\n")
    return 0


def _page_delete(config: Config, paths: MemoryPaths, key: str, parsed: argparse.Namespace) -> int:
    path = pages.validate_page_path(parsed.path)
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    now = utc_now()
    if _protected_at_head(paths, key, path):
        proposal = pages.propose(paths, key, path, "delete", None, pages.PROTECTED_DELETE_REASON, None, redactor, now)
        return _proposed(config, paths, key, path, proposal.id, proposal.text)
    outcome = pages.delete_page(paths, key, path, redactor, now)
    if outcome.status == "proposed":
        return _proposed(config, paths, key, path, Path(outcome.path).stem, outcome.text)
    contents: Dict[Path, Optional[bytes]] = {paths.project_dir(key) / path: None}
    contents.update(_log_contents(paths, key, now))
    _commit_files(config, paths, contents, f"page({key}): delete {path}")
    sys.stdout.write(f"deleted {path}\n")
    return 0


def _page_propose(config: Config, paths: MemoryPaths, key: str, parsed: argparse.Namespace) -> int:
    path = pages.validate_page_path(parsed.path)
    page = None if parsed.delete else _submitted_page(path, parsed.file)
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    ensure_memory_root(paths)
    proposal = pages.propose(paths, key, path, "delete" if parsed.delete else "write", page, parsed.reason,
                             parsed.session, redactor, utc_now())
    _commit_files(config, paths, _pending_contents(paths, key, proposal.id, proposal.text),
                  f"pending({key}): propose {path}")
    sys.stdout.write(f"proposed {path} as {proposal.id}\n")
    return 0


def _is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _print_for_agent(text: str, redactor: Redactor) -> None:
    sys.stdout.write(wrap_untrusted(agent_text.for_agent(text, redactor)) + "\n")


def _print_untrusted(text: str) -> None:
    sys.stdout.write(wrap_untrusted(agent_text.printable(text)) + "\n")


def _field_lines(item: Any) -> List[str]:
    return [f"id: {item.id}", f"target: {item.target}", f"action: {item.action}", f"reason: {item.reason}"]


def _proposal_block(proposal: pages.Proposal, diff: str, not_committed: bool = False) -> str:
    lines = _field_lines(proposal)
    if proposal.session_id is not None:
        lines.append(f"session: {proposal.session_id}")
    lines.append(f"created: {proposal.created}")
    if pages.snapshot_is_escaped(proposal):
        lines.append(_HIDDEN_NOTE)
    if not_committed:
        lines.append(_NOT_COMMITTED_NOTE)
    return "\n".join(lines) + "\n\n" + diff


def _snapshot_not_committed(paths: MemoryPaths, key: str, proposal: pages.Proposal) -> bool:
    if proposal.target_snapshot is None:
        return False
    repo_root = gitrepo.find_git_root(paths.root)
    if repo_root is None:
        return False
    name = _repo_name(repo_root, paths.project_dir(key) / proposal.target)
    try:
        entry = gitrepo.committed_blobs(repo_root, name, HEAD_CHECK_TIMEOUT_SECONDS).get(name)
    except gitrepo.GitError as error:
        raise _UserError(f"{proposal.target}: cannot check the committed copy: {error}") from error
    if entry is None or entry[0] not in pages.REGULAR_FILE_MODES:
        return True
    return pages.git_blob_id(proposal.target_snapshot, len(entry[1])) != entry[1]


def _count_line(proposal_id: str, diff: str) -> str:
    body = diff.split("\n")[2:]
    added = sum(1 for line in body if line.startswith("+"))
    removed = sum(1 for line in body if line.startswith("-"))
    return f"{proposal_id}: +{added} -{removed} lines"


def _rendered_diff(paths: MemoryPaths, key: str, proposal: Optional[pages.Proposal]) -> Optional[str]:
    if proposal is None:
        return None
    try:
        return pages.proposal_diff(paths, key, proposal)
    except PageError:
        return None


def _entry_block(paths: MemoryPaths, key: str, entry: pages.PendingEntry,
                 loaded: Mapping[str, pages.Proposal]) -> Tuple[str, str]:
    proposal = loaded.get(entry.id)
    diff = _rendered_diff(paths, key, proposal)
    if proposal is None or diff is None:
        return "\n".join(_field_lines(entry)) + "\n\n" + _DIFF_UNAVAILABLE, f"{entry.id}: diff not available"
    return _proposal_block(proposal, diff), _count_line(entry.id, diff)


def _no_proposal(key: str, proposal_id: str) -> _UserError:
    return _UserError(f"no pending proposal {proposal_id!r} in project {key}")


def _not_shown_exactly(proposal_id: str) -> _UserError:
    return _UserError(f"pending approve: proposal {proposal_id} cannot be shown exactly; "
                      f"reject it with aiml pending reject {proposal_id}")


def _selected_ids(key: str, available: Sequence[str], ids: Sequence[str], select_all: bool) -> List[str]:
    if select_all == bool(ids):
        raise _UserError("give the proposal ids or --all")
    if not available:
        raise _UserError(f"nothing is pending in project {key}")
    if select_all:
        return list(available)
    for proposal_id in ids:
        if proposal_id not in available:
            raise _no_proposal(key, proposal_id)
    return list(dict.fromkeys(ids))


def _show_and_ask(action: str, shown: Sequence[Tuple[str, str]]) -> bool:
    for block, count_line in shown:
        _print_untrusted(block)
        sys.stdout.write(count_line + "\n")
    if _answered_yes(f"{_PENDING_PROMPTS[action]} {len(shown)} proposal(s)? [y/N] "):
        return True
    sys.stderr.write("aiml: " + _PENDING_REFUSED + "\n")
    return False


def _approved_contents(paths: MemoryPaths, key: str, changed: Sequence[str], written: Mapping[str, Optional[str]],
                       now: str) -> Dict[Path, Optional[bytes]]:
    project = paths.project_dir(key)
    log_contents = _log_contents(paths, key, now)
    log_names = {file.name for file in log_contents}
    contents: Dict[Path, Optional[bytes]] = {}
    for name in changed:
        if name in log_names:
            continue
        text = written.get(name)
        contents[project / name] = text.encode("utf-8") if text is not None else None
    contents.update(log_contents)
    return contents


def _approve_started(paths: MemoryPaths, key: str, chosen: Sequence[pages.Proposal]) -> bool:
    folder = paths.project_dir(key) / pages.PENDING_FOLDER
    return any(not os.path.lexists(folder / f"{proposal.id}.md") for proposal in chosen)


def _unusable_target(paths: MemoryPaths, key: str, proposal_id: str, target: str) -> Optional[_UserError]:
    problem = pages.target_problem(paths, key, target)
    if problem is None:
        return None
    return _UserError(f"pending approve: the current {target} {problem}; fix or remove it by hand, "
                      f"or reject it with aiml pending reject {proposal_id}")


def _shown_diff(paths: MemoryPaths, key: str, proposal: pages.Proposal) -> str:
    try:
        return pages.proposal_diff(paths, key, proposal)
    except PageError:
        unusable = _unusable_target(paths, key, proposal.id, proposal.target)
        if unusable is not None:
            raise unusable from None
        raise


def _pending_approve(config: Config, paths: MemoryPaths, key: str, parsed: argparse.Namespace) -> int:
    listed = {proposal.id: proposal for proposal in pages.list_pending(paths, key)}
    entries = {entry.id: entry for entry in pages.pending_entries(paths, key)}
    for proposal_id in parsed.ids:
        if proposal_id in entries and proposal_id not in listed:
            unusable = _unusable_target(paths, key, proposal_id, entries[proposal_id].target)
            raise unusable if unusable is not None else _not_shown_exactly(proposal_id)
    unshowable = [proposal_id for proposal_id in entries if proposal_id not in listed]
    if parsed.all and unshowable:
        note = (f"{len(unshowable)} proposal(s) cannot be shown exactly and were left out; reject them with "
                f"aiml pending reject {' '.join(unshowable)}")
        if not listed:
            raise _UserError(note)
        sys.stderr.write("aiml: " + note + "\n")
    chosen = [listed[proposal_id] for proposal_id in _selected_ids(key, list(listed), parsed.ids, parsed.all)]
    shown: List[Tuple[str, str]] = []
    for proposal in chosen:
        diff = _shown_diff(paths, key, proposal)
        block = _proposal_block(proposal, diff, _snapshot_not_committed(paths, key, proposal))
        if escape_untrusted(agent_text.printable(block)) != block:
            raise _not_shown_exactly(proposal.id)
        shown.append((block, _count_line(proposal.id, diff)))
    if not _show_and_ask("approve", shown):
        return 2
    written = {proposal.target: pages.approved_text(proposal) for proposal in chosen}
    now = utc_now()
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    try:
        changed = pages.approve(paths, key, [proposal.id for proposal in chosen],
                                {proposal.id: proposal.digest for proposal in chosen}, redactor, now)
    except (OSError, PageError) as error:
        if isinstance(error, PageError) and not _approve_started(paths, key, chosen):
            raise
        health.log_error(paths, "cli:pending", RuntimeError(_APPROVE_STOPPED))
        raise _UserError(_APPROVE_STOPPED + "; some files may have changed and nothing was committed; "
                         "see aiml status") from error
    if not _commit_files(config, paths, _approved_contents(paths, key, changed, written, now),
                         f"pending({key}): approve {len(chosen)}"):
        sys.stderr.write("aiml: " + _APPROVE_NOT_COMMITTED + "\n")
    sys.stdout.write(f"approved {len(chosen)}\n")
    return 0


def _pending_reject(config: Config, paths: MemoryPaths, key: str, parsed: argparse.Namespace) -> int:
    loaded = {proposal.id: proposal for proposal in pages.list_pending(paths, key)}
    entries = {entry.id: entry for entry in pages.pending_entries(paths, key)}
    ids = _selected_ids(key, list(entries), parsed.ids, parsed.all)
    if not _show_and_ask("reject", [_entry_block(paths, key, entries[proposal_id], loaded) for proposal_id in ids]):
        return 2
    removed = pages.reject(paths, key, ids)
    _commit_files(config, paths, {paths.project_dir(key) / name: None for name in removed},
                  f"pending({key}): reject {len(ids)}")
    sys.stdout.write(f"rejected {len(ids)}\n")
    return 0


def _run_pending(config: Config, parsed: argparse.Namespace) -> int:
    try:
        return _run_pending_action(config, parsed)
    except (PageError, FrontmatterError) as error:
        raise _UserError(f"pending {parsed.action}: a proposal or its target cannot be used; "
                         "see aiml pending list") from error


def _run_pending_action(config: Config, parsed: argparse.Namespace) -> int:
    key = _project_key(config, parsed.project)
    paths = MemoryPaths(config.memory_root)
    if parsed.action == "list":
        listed = pages.list_pending(paths, key)
        if listed:
            _print_untrusted("\n".join(f"{proposal.id}\t{proposal.action}\t{proposal.target}\t{proposal.reason}"
                                       for proposal in listed))
        return 0
    if parsed.action == "show":
        found = [entry for entry in pages.pending_entries(paths, key) if entry.id == parsed.id]
        if not found:
            raise _no_proposal(key, parsed.id)
        loaded = {proposal.id: proposal for proposal in pages.list_pending(paths, key)}
        _print_untrusted(_entry_block(paths, key, found[0], loaded)[0])
        return 0
    if parsed.action == "approve":
        return _pending_approve(config, paths, key, parsed)
    return _pending_reject(config, paths, key, parsed)


def _run_page(config: Config, parsed: argparse.Namespace) -> int:
    try:
        return _run_page_action(config, parsed)
    except (PageError, FrontmatterError) as error:
        raise _UserError(_page_error_message(parsed.path, error)) from error


def _proposes_for_queued_session(paths: MemoryPaths, key: str, parsed: argparse.Namespace) -> bool:
    if parsed.action != "propose" or parsed.session is None:
        return False
    return any(item.session_id == parsed.session and item.project_key == key for item in distill.read_queue(paths))


def _run_page_action(config: Config, parsed: argparse.Namespace) -> int:
    key = _project_key(config, parsed.project)
    paths = MemoryPaths(config.memory_root)
    if parsed.action != "read" and not sys.stdin.isatty():
        from_file = getattr(parsed, "file", None) is not None
        other_project = (parsed.project is not None and not _is_current_project(config, key)
                         and not _proposes_for_queued_session(paths, key, parsed))
        if from_file or other_project:
            sys.stderr.write("aiml: " + _PAGE_NEEDS_TERMINAL + "\n")
            return 2
    if parsed.action == "read":
        redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
        sys.stdout.write(wrap_untrusted(agent_text.for_agent(_page_text(paths, key, parsed.path), redactor)) + "\n")
        return 0
    if parsed.action == "write":
        return _page_write(config, paths, key, parsed)
    if parsed.action == "delete":
        return _page_delete(config, paths, key, parsed)
    return _page_propose(config, paths, key, parsed)


def _limit(value: int) -> int:
    if value < 1:
        raise _UserError(f"--limit must be at least 1, got {value}")
    return value


def _native_repo_root(config: Config, key: str) -> Optional[Path]:
    try:
        project = resolve_project(Path.cwd(), config.projects)
    except (MarkerError, OSError):
        return None
    return project.repo_root if project.key == key else None


def _single_line(text: str) -> str:
    return text.replace("\t", " ").replace("\n", " ")


def _clean_hit(hit: SearchHit, redactor: Redactor) -> Dict[str, Any]:
    return {"source": agent_text.for_agent(hit.source, redactor), "path": agent_text.for_agent(hit.path, redactor),
            "title": agent_text.for_agent(hit.title, redactor), "kind": agent_text.for_agent(hit.kind, redactor),
            "score": hit.score, "snippet": agent_text.for_agent(hit.snippet, redactor)[:_SNIPPET_MAX_CHARS]}


def _hit_lines(number: int, hit: Mapping[str, Any]) -> str:
    source, kind, path, title, snippet = (_single_line(hit[name])
                                          for name in ("source", "kind", "path", "title", "snippet"))
    return f"{number}. [{source}/{kind}] {path} | {title} | {hit['score']:.4f}\n   {snippet}"


def _run_search(config: Config, parsed: argparse.Namespace) -> int:
    key = _project_key(config, parsed.project)
    limit = _limit(parsed.limit)
    paths = MemoryPaths(config.memory_root)
    hits = search(paths, config, key, parsed.query, limit=limit, kinds=parsed.kind,
                  repo_root=_native_repo_root(config, key))
    if not hits:
        sys.stdout.write("[]\n" if parsed.json else "no results\n")
        return 0
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    cleaned = [_clean_hit(hit, redactor) for hit in hits]
    if parsed.json:
        block = json.dumps(cleaned, ensure_ascii=False)
    else:
        block = "\n".join(_hit_lines(number, hit) for number, hit in enumerate(cleaned, start=1))
    sys.stdout.write(wrap_untrusted(block) + "\n")
    return 0


def _committed_in_project(paths: MemoryPaths, key: str) -> Optional[Dict[str, Tuple[str, str]]]:
    repo_root = gitrepo.find_git_root(paths.root)
    if repo_root is None:
        return None
    prefix = _repo_name(repo_root, paths.project_dir(key)) + "/"
    blobs = gitrepo.committed_blobs(repo_root, prefix, HEAD_CHECK_TIMEOUT_SECONDS)
    return {name[len(prefix):]: entry for name, entry in blobs.items() if name.startswith(prefix)}


def _run_recent(config: Config, parsed: argparse.Namespace) -> int:
    key = _project_key(config, parsed.project)
    limit = _limit(parsed.limit)
    paths = MemoryPaths(config.memory_root)
    try:
        committed = _committed_in_project(paths, key)
    except gitrepo.GitError as error:
        health.log_error(paths, "cli:recent", error)
        return _fail(_RECENT_GIT_FAILED)
    listed = pages.recent_pages(paths, key, committed, limit, parse_ts(utc_now()))
    if not listed:
        sys.stdout.write("no pages\n")
        return 0
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    _print_for_agent("\n".join(f"{_single_line(agent_text.for_agent(page.path, redactor))}\t"
                                f"{_single_line(agent_text.for_agent(page.title(), redactor))}" for page in listed),
                     redactor)
    return 0


def _report_worklog_commit(paths: MemoryPaths, line: str, detail: str) -> None:
    health.log_error(paths, "cli:worklog", RuntimeError(line + ": " + detail))
    sys.stderr.write("aiml: " + line + "\n")


def _commit_worklog_files(config: Config, paths: MemoryPaths, files: Sequence[Path], message: str) -> None:
    repo_root = gitrepo.find_git_root(config.worklog_root) if config.worklog_root is not None else None
    if repo_root is None:
        return
    names = ", ".join(_repo_name(repo_root, file) for file in files)
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    deadline = time.monotonic() + LOCK_RETRY_SECONDS
    try:
        lock_file = worklog.worklog_commit_lock(paths, config)
        while True:
            result = gitrepo.commit_paths(repo_root=repo_root, pathspecs=list(files), message=message,
                                          lock_file=lock_file, redactor=redactor, sign=config.git_sign_commits,
                                          timeout=COMMIT_TIMEOUT_SECONDS)
            if result.reason != "locked" or time.monotonic() >= deadline:
                break
            time.sleep(LOCK_RETRY_INTERVAL_SECONDS)
    except (gitrepo.GitError, OSError, ValueError) as error:
        _report_worklog_commit(paths, f"not committed (git error): {names}", str(error))
        return
    if not (result.committed or result.reason == "nothing"):
        _report_worklog_commit(paths, f"not committed ({result.reason}): {names}", message)
    if result.skipped_files:
        _report_worklog_commit(paths, "not committed, secret scan matched " + ", ".join(result.skipped_files),
                               message)
    if result.unstaged_files:
        _report_worklog_commit(paths, "unstaged after an interrupted commit: " + ", ".join(result.unstaged_files),
                               message)


def _worklog_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise _UserError(f"invalid --date {value!r}, expected YYYY-MM-DD") from error


def _clean_context_value(value: Any, redactor: Redactor) -> Any:
    if not isinstance(value, str):
        return value
    return agent_text.without_delimiters(agent_text.for_agent(value, redactor), (_HEREDOC_DELIMITER,))


def _worklog_context(args: argparse.Namespace, config: Config) -> int:
    key = _project_key(config, args.project)
    session_id = _session_id(args.session)
    paths = MemoryPaths(config.memory_root)
    context = worklog.task_context(paths, config, key, session_id)
    if not context:
        raise _UserError(_WORKLOG_NOT_CONFIGURED)
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    context["task_text"] = _clean_context_value(context["task_text"], redactor)
    context["events_since"] = [{name: _clean_context_value(value, redactor) for name, value in event.items()}
                               for event in context["events_since"]]
    block = json.dumps(context, indent=2, sort_keys=True, ensure_ascii=False)
    sys.stdout.write(wrap_untrusted(block) + "\n")
    return 0


def _worklog_write(args: argparse.Namespace, config: Config) -> int:
    if args.file is not None and not sys.stdin.isatty():
        sys.stderr.write("aiml: " + _WORKLOG_NEEDS_TERMINAL + "\n")
        return 2
    root = config.worklog_root
    if root is None:
        raise _UserError(_WORKLOG_NOT_CONFIGURED)
    key = _project_key(config, args.project)
    session_id = _session_id(args.session)
    day = _worklog_date(args.date) if args.date is not None else None
    text = _read_text(args.file, "task text")
    paths = MemoryPaths(config.memory_root)
    task_path = worklog.write_task(paths, config, key, session_id, args.slug, text, utc_now(), day=day)
    _commit_worklog_files(config, paths, [task_path], "worklog: " + task_path.stem)
    sys.stdout.write(task_path.relative_to(root).as_posix() + "\n")
    return 0


def _worklog_day(args: argparse.Namespace, config: Config) -> int:
    if config.worklog_root is None:
        raise _UserError(_WORKLOG_NOT_CONFIGURED)
    day = _worklog_date(args.date) if args.date is not None else worklog.local_day(utc_now(), config.timezone)
    paths = MemoryPaths(config.memory_root)
    path = worklog.write_day_file(paths, config, day)
    if path is None:
        sys.stdout.write(f"no captured sessions on {day.isoformat()}\n")
        return 0
    _commit_worklog_files(config, paths, [path], "worklog: " + day.isoformat())
    sys.stdout.write(str(path) + "\n")
    return 0


def _run_worklog(config: Config, parsed: argparse.Namespace) -> int:
    if parsed.action == "context":
        return _worklog_context(parsed, config)
    if parsed.action == "write":
        return _worklog_write(parsed, config)
    return _worklog_day(parsed, config)


def _distill_next(args: argparse.Namespace, config: Config) -> int:
    leases = distill.claim_batch(MemoryPaths(config.memory_root), config, datetime.now(timezone.utc))
    if args.json:
        listed = [{"project_key": lease.project_key, "session_id": lease.session_id, "enqueued": lease.enqueued,
                   "lease": lease.token} for lease in leases]
        sys.stdout.write(json.dumps(listed, sort_keys=True) + "\n")
        return 0
    sys.stdout.write("".join(f"{lease.project_key} {lease.session_id} {lease.token}\n" for lease in leases))
    return 0


def _distill_context(args: argparse.Namespace, config: Config) -> int:
    session_id = _session_id(args.session)
    paths = MemoryPaths(config.memory_root)
    context = distill.leased_context(paths, config, session_id, args.lease)
    sys.stdout.write(wrap_untrusted(distill.render_context(context)) + "\n")
    return 0


def _distill_done(args: argparse.Namespace, config: Config) -> int:
    session_id = _session_id(args.session)
    distill.finish(MemoryPaths(config.memory_root), session_id, args.lease)
    sys.stdout.write(f"done {session_id}\n")
    return 0


def _run_distill(config: Config, parsed: argparse.Namespace) -> int:
    if parsed.action == "next":
        return _distill_next(parsed, config)
    if parsed.action == "context":
        return _distill_context(parsed, config)
    return _distill_done(parsed, config)


def _print_changes(changes: Sequence[InstallChange]) -> None:
    for change in changes:
        sys.stdout.write(change.description + "\n")
        if change.path.name != "settings.json":
            continue
        diff = difflib.unified_diff((change.old_text or "").splitlines(), (change.new_text or "").splitlines(),
                                    fromfile=str(change.path), tofile=str(change.path), lineterm="")
        sys.stdout.write("".join(line + "\n" for line in diff))


def _answered_yes(prompt: str) -> bool:
    try:
        answer = input(prompt)
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _confirmed(skip_question: bool) -> bool:
    if skip_question:
        return True
    return _answered_yes(_CONFIRM_PROMPT)


def _run_install(config: Config, uninstall: bool, skip_question: bool, statusline: bool) -> int:
    adapter = get_adapter(_AGENT)
    try:
        changes = adapter.plan_uninstall() if uninstall else adapter.plan_install(_tool_dir(), _python_path(), config,
                                                                                  statusline=statusline)
    except ForeignHooksError as error:
        sys.stderr.write("aiml: hooks of another memory system are installed; remove them first:\n")
        sys.stderr.write("".join(command + "\n" for command in error.commands))
        return 2
    if not changes:
        sys.stdout.write("nothing to uninstall\n")
        return 0
    _print_changes(changes)
    if not _confirmed(skip_question):
        sys.stdout.write("nothing was changed\n")
        return 0
    apply_changes(changes)
    sys.stdout.write("done\n")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aiml")
    commands = parser.add_subparsers(dest="command", required=True)
    hook = commands.add_parser("hook")
    hook.add_argument("--agent", required=True)
    hook.add_argument("--event", required=True)
    status = commands.add_parser("status")
    status.add_argument("--json", action="store_true")
    handoff = commands.add_parser("handoff")
    actions = handoff.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create")
    create.add_argument("--project")
    create.add_argument("--session")
    create.add_argument("--file")
    listing = actions.add_parser("list")
    listing.add_argument("--project")
    for name in ("claim", "cancel"):
        action = actions.add_parser(name)
        action.add_argument("id")
        action.add_argument("--project")
    page = commands.add_parser("page")
    page_actions = page.add_subparsers(dest="action", required=True)
    for name in ("read", "write", "delete", "propose"):
        page_action = page_actions.add_parser(name)
        page_action.add_argument("path")
        page_action.add_argument("--project")
        if name in ("write", "propose"):
            page_action.add_argument("--file")
        if name == "propose":
            page_action.add_argument("--reason", required=True)
            page_action.add_argument("--session")
            page_action.add_argument("--delete", action="store_true")
    pending = commands.add_parser("pending")
    pending_actions = pending.add_subparsers(dest="action", required=True)
    pending_list = pending_actions.add_parser("list")
    pending_list.add_argument("--project")
    pending_show = pending_actions.add_parser("show")
    pending_show.add_argument("id")
    pending_show.add_argument("--project")
    for name in ("approve", "reject"):
        decision = pending_actions.add_parser(name)
        decision.add_argument("ids", nargs="*")
        decision.add_argument("--all", action="store_true")
        decision.add_argument("--project")
    search_command = commands.add_parser("search")
    search_command.add_argument("query")
    search_command.add_argument("--project")
    search_command.add_argument("--kind", action="append")
    search_command.add_argument("--limit", type=int, default=10)
    search_command.add_argument("--json", action="store_true")
    recent = commands.add_parser("recent")
    recent.add_argument("--project")
    recent.add_argument("--limit", type=int, default=10)
    worklog_command = commands.add_parser("worklog")
    worklog_actions = worklog_command.add_subparsers(dest="action", required=True)
    worklog_context = worklog_actions.add_parser("context")
    worklog_context.add_argument("--project")
    worklog_context.add_argument("--session", required=True)
    worklog_write = worklog_actions.add_parser("write")
    worklog_write.add_argument("--project")
    worklog_write.add_argument("--session", required=True)
    worklog_write.add_argument("--slug", required=True)
    worklog_write.add_argument("--file")
    worklog_write.add_argument("--date")
    worklog_day = worklog_actions.add_parser("day")
    worklog_day.add_argument("--date")
    distill_command = commands.add_parser("distill")
    distill_actions = distill_command.add_subparsers(dest="action", required=True)
    distill_next = distill_actions.add_parser("next")
    distill_next.add_argument("--json", action="store_true")
    for name in ("context", "done"):
        distill_action = distill_actions.add_parser(name)
        distill_action.add_argument("--session", required=True)
        distill_action.add_argument("--lease", required=True)
    for name in ("install", "uninstall"):
        command = commands.add_parser(name)
        command.add_argument("--agent", required=True, choices=[_AGENT])
        command.add_argument("--yes", action="store_true")
        if name == "install":
            command.add_argument("--no-statusline", action="store_true")
    return parser


def _run_command(parsed: argparse.Namespace) -> int:
    if parsed.command in ("install", "uninstall") and not sys.stdin.isatty():
        _fail(_NEEDS_TERMINAL)
        return 2
    if parsed.command == "pending" and parsed.action in ("approve", "reject") and not _is_interactive():
        _fail(_PENDING_NEEDS_TERMINAL.format(parsed.action))
        return 2
    try:
        config = load_config()
    except ConfigError as error:
        return _fail(str(error))
    try:
        if parsed.command == "status":
            return _run_status(config, parsed.json)
        if parsed.command == "handoff":
            return _run_handoff(config, parsed)
        if parsed.command == "page":
            return _run_page(config, parsed)
        if parsed.command == "pending":
            return _run_pending(config, parsed)
        if parsed.command == "search":
            return _run_search(config, parsed)
        if parsed.command == "recent":
            return _run_recent(config, parsed)
        if parsed.command == "worklog":
            return _run_worklog(config, parsed)
        if parsed.command == "distill":
            return _run_distill(config, parsed)
        return _run_install(config, parsed.command == "uninstall", parsed.yes,
                            not getattr(parsed, "no_statusline", False))
    except (_UserError, HandoffError, InstallError, ConfinementError, PageError, FrontmatterError, WorklogError,
            distill.DistillError, OSError) as error:
        return _fail(str(error))


def _run_statusline(arguments: Sequence[str]) -> int:
    try:
        if arguments:
            return 0
        from aiml import statusline
        text = statusline.command_output(sys.stdin.buffer.read(statusline.STDIN_MAX_BYTES + 1), time.time())
        sys.stdout.buffer.write(text.encode("utf-8", errors="replace"))
        sys.stdout.flush()
    except Exception:
        _silence_stdout()
    return 0


def main(argv: Sequence[str]) -> int:
    arguments: List[str] = list(argv)
    if arguments[:1] == ["statusline"]:
        return _run_statusline(arguments[1:])
    try:
        parsed = _build_parser().parse_args(arguments)
    except SystemExit as exit_request:
        if arguments[:1] == ["hook"]:
            sys.stdout.write(_EMPTY_RESULT + "\n")
            sys.stdout.flush()
            return 0
        return 0 if exit_request.code == 0 else 1
    if parsed.command == "hook":
        return _run_hook(parsed.agent, parsed.event)
    return _run_command(parsed)
