from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from typing import Any, Dict, List, Optional, Sequence

from aiml import health
from aiml.adapters.base import get_adapter
from aiml.config import Config, load_config
from aiml.event import Event, utc_now
from aiml.hooks import HookResult, finish_event, handle_event
from aiml.storage import MemoryPaths

HOOK_DEADLINE_SECONDS = 2.0
_EMPTY_RESULT = "{}"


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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aiml")
    commands = parser.add_subparsers(dest="command", required=True)
    hook = commands.add_parser("hook")
    hook.add_argument("--agent", required=True)
    hook.add_argument("--event", required=True)
    return parser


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
    return _run_hook(parsed.agent, parsed.event)
