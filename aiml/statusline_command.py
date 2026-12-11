from __future__ import annotations

import os
import re
import signal
import subprocess
import time
import unicodedata
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Dict, List

VISIBLE_MAX_CHARS = 200
OUTPUT_MAX_BYTES = 65536
_RESET = "\x1b[0m"
_SEQUENCE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b.?")
_COLOUR = re.compile(r"\x1b\[[0-9;]*m")
_HIDDEN_CATEGORIES = ("Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp")
Process = subprocess.Popen
_FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


def clean_line(text: str) -> str:
    """Keep colour codes, drop every other escape or control character, and cut at VISIBLE_MAX_CHARS characters."""
    kept: List[str] = []
    visible = 0
    coloured = False
    position = 0
    while position < len(text) and visible < VISIBLE_MAX_CHARS:
        match = _SEQUENCE.match(text, position)
        if match is not None:
            if _COLOUR.fullmatch(match.group(0)):
                kept.append(match.group(0))
                coloured = True
            position = match.end()
            continue
        character = text[position]
        position += 1
        if unicodedata.category(character) in _HIDDEN_CATEGORIES:
            continue
        kept.append(character)
        visible += 1
    return "".join(kept) + (_RESET if coloured else "")


@dataclass
class Running:
    process: "Process[bytes]"
    previous: Dict[int, Any] = field(default_factory=dict)


def _kill_group(process: "Process[bytes]") -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass


def _guard_signals(running: Running) -> None:
    def on_signal(number: int, frame: Any) -> None:
        _kill_group(running.process)
        os._exit(0)

    for number in _FORWARDED_SIGNALS:
        running.previous[number] = signal.signal(number, on_signal)


def _restore_signals(running: Running) -> None:
    for number, handler in running.previous.items():
        signal.signal(number, handler)
    running.previous.clear()


def start(command: Path) -> Running:
    """Start the configured program in its own process group, without a shell, and kill that group if this
    process is terminated or hung up before finish; raises OSError when it cannot run."""
    running = Running(subprocess.Popen([str(command)], shell=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, start_new_session=True))
    try:
        _guard_signals(running)
    except BaseException:
        _stop(running.process)
        _restore_signals(running)
        raise
    return running


def _stop(process: "Process[bytes]") -> None:
    _kill_group(process)
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    for stream in (process.stdin, process.stdout):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def finish(running: Running, data: bytes, deadline: float) -> List[str]:
    """Send the payload, wait until deadline, kill the program's process group, and return the first two cleaned
    output lines; nothing on any failure."""
    process = running.process
    try:
        try:
            output, _ = process.communicate(input=data, timeout=max(deadline - time.monotonic(), 0.01))
        except (subprocess.TimeoutExpired, OSError, ValueError):
            _stop(process)
            return []
        _kill_group(process)
    finally:
        _restore_signals(running)
    if process.returncode != 0:
        return []
    lines = output[:OUTPUT_MAX_BYTES].decode("utf-8", errors="replace").split("\n")[:2]
    cleaned = [clean_line(line) for line in lines]
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    return cleaned
