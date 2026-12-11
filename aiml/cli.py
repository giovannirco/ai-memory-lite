from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from aiml import gitrepo, health
from aiml.adapters.base import ForeignHooksError, InstallChange, InstallError, apply_changes, get_adapter
from aiml.adapters.claude_code import is_memory_hook_command
from aiml.brief import wrap_untrusted
from aiml.config import Config, ConfigError, load_config
from aiml.event import SESSION_ID_PATTERN, Event, utc_now
from aiml.handoff import HandoffError, build_manual_handoff, cancel, claim, list_open, render_handoff, write_open
from aiml.hooks import HookResult, finish_event, handle_event
from aiml.identity import MarkerError, resolve_project, slugify_key
from aiml.redact import Redactor
from aiml.storage import ConfinementError, MemoryPaths, ensure_memory_root

HOOK_DEADLINE_SECONDS = 2.0
_EMPTY_RESULT = "{}"
_AGENT = "claude-code"
_DEFAULT_SESSION = "manual"
_NEEDS_TERMINAL = "install and uninstall need a terminal"
_HANDOFF_NEEDS_TERMINAL = "handoff --file and other projects need a terminal"
_CONFIRM_PROMPT = "Apply these changes? [y/N] "
_LOCAL_SETTINGS_NAME = "settings.local.json"
_HANDOFF_MAX_BYTES = 65536
_HANDOFF_SUFFIX = ".md"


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
            output = empty if event is None else adapter.render(event_name, handle_event(event, config))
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
        if key != "claude_code":
            lines.append(f"{key}: {_status_value(report[key])}")
            continue
        claude = report[key]
        policy = claude["managed_policy"]
        local = claude["local_settings"]
        lines.append(f"claude_code.installed: {_status_value(claude['installed'])}")
        for name in ("present", "hooks_blocked", "skills_blocked", "agents_blocked", "unreadable"):
            lines.append(f"claude_code.managed_policy.{name}: {_status_value(policy[name])}")
        lines.append(f"claude_code.local_settings.memory_hooks: {local['memory_hooks']}")
        lines.append(f"claude_code.local_settings.unreadable: {_status_value(local['unreadable'])}")
    if report["memory_folder_open_to_others"]:
        lines.append("warning: other users can read the memory folder %s; run chmod 700 on it" % report["memory_root"])
    if report["memory_git_folder_open_to_others"]:
        lines.append("warning: other users can read the git folder %s of the memory repository; run chmod 700 on it"
                     % report["memory_git_folder"])
    local = report["claude_code"]["local_settings"]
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
    report["claude_code"] = claude
    if as_json:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        return 0
    sys.stdout.write("".join(line + "\n" for line in _status_lines(report)))
    return 0


def _project_key(value: Optional[str]) -> str:
    if value is None:
        try:
            return resolve_project(Path.cwd()).key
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


def _handoff_text(file: Optional[str]) -> str:
    source = "standard input" if file is None else file
    try:
        if file is None:
            data = sys.stdin.buffer.read(_HANDOFF_MAX_BYTES + 1)
        else:
            with open(file, "rb") as handle:
                data = handle.read(_HANDOFF_MAX_BYTES + 1)
    except OSError as error:
        raise _UserError(f"cannot read {source}: {error}") from error
    if len(data) > _HANDOFF_MAX_BYTES:
        raise _UserError(f"handoff text from {source} is over {_HANDOFF_MAX_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise _UserError(f"handoff text from {source} is not UTF-8") from error


def _refuse_existing(paths: MemoryPaths, key: str, handoff_id: str) -> None:
    name = handoff_id + _HANDOFF_SUFFIX
    for folder in (paths.handoffs_open_dir(key), paths.handoffs_claimed_dir(key)):
        if os.path.lexists(folder / name):
            raise _UserError(f"a handoff named {handoff_id} already exists; try again in a second")


def _is_current_project(value: str) -> bool:
    try:
        return resolve_project(Path.cwd()).key == value
    except (MarkerError, OSError):
        return False


def _run_handoff(config: Config, parsed: argparse.Namespace) -> int:
    key = _project_key(parsed.project)
    from_file = parsed.action == "create" and parsed.file is not None
    other_project = parsed.project is not None and not _is_current_project(key)
    if (from_file or other_project) and not sys.stdin.isatty():
        sys.stderr.write("aiml: " + _HANDOFF_NEEDS_TERMINAL + "\n")
        return 2
    paths = MemoryPaths(config.memory_root)
    if parsed.action == "list":
        lines = []
        for handoff in list_open(paths, key):
            first = handoff.summary.splitlines()[0] if handoff.summary else ""
            lines.append(f"{handoff.id}\t{handoff.kind}\t{handoff.updated}\t{first}")
        if lines:
            sys.stdout.write(wrap_untrusted("\n".join(lines)) + "\n")
        return 0
    if parsed.action == "create":
        session_id = _session_id(parsed.session)
        redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
        handoff = build_manual_handoff(_handoff_text(parsed.file), key, session_id, _AGENT, utc_now(), redactor)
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
        sys.stdout.write(wrap_untrusted(render_handoff(found[0])) + "\n")
        sys.stdout.flush()
        _commit_handoffs(config, paths, key, "claim", found[0].id)
        return 0
    if not cancel(paths, key, parsed.id):
        raise _UserError(f"no open handoff {parsed.id!r} in project {key}")
    _commit_handoffs(config, paths, key, "cancel", parsed.id)
    return 0


def _print_changes(changes: Sequence[InstallChange]) -> None:
    for change in changes:
        sys.stdout.write(change.description + "\n")
        if change.path.name != "settings.json":
            continue
        diff = difflib.unified_diff((change.old_text or "").splitlines(), (change.new_text or "").splitlines(),
                                    fromfile=str(change.path), tofile=str(change.path), lineterm="")
        sys.stdout.write("".join(line + "\n" for line in diff))


def _confirmed(skip_question: bool) -> bool:
    if skip_question:
        return True
    try:
        answer = input(_CONFIRM_PROMPT)
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _run_install(config: Config, uninstall: bool, skip_question: bool) -> int:
    adapter = get_adapter(_AGENT)
    try:
        changes = adapter.plan_uninstall() if uninstall else adapter.plan_install(_tool_dir(), _python_path(), config)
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
    for name in ("install", "uninstall"):
        command = commands.add_parser(name)
        command.add_argument("--agent", required=True, choices=[_AGENT])
        command.add_argument("--yes", action="store_true")
    return parser


def _run_command(parsed: argparse.Namespace) -> int:
    if parsed.command in ("install", "uninstall") and not sys.stdin.isatty():
        _fail(_NEEDS_TERMINAL)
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
        return _run_install(config, parsed.command == "uninstall", parsed.yes)
    except (_UserError, HandoffError, InstallError, ConfinementError, OSError) as error:
        return _fail(str(error))


def main(argv: Sequence[str]) -> int:
    arguments: List[str] = list(argv)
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
