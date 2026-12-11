from __future__ import annotations

import os
import re
import signal
import subprocess
import time
import unicodedata
from pathlib import Path
from typing import List

VISIBLE_MAX_CHARS = 200
OUTPUT_MAX_BYTES = 65536
_RESET = "\x1b[0m"
_SEQUENCE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b.?")
_COLOUR = re.compile(r"\x1b\[[0-9;]*m")
_HIDDEN_CATEGORIES = ("Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp")
Process = subprocess.Popen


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


def start(command: Path) -> "Process[bytes]":
    """Start the configured program in its own process group, without a shell; raises OSError when it cannot run."""
    return subprocess.Popen([str(command)], shell=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, start_new_session=True)


def _stop(process: "Process[bytes]") -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass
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


def finish(process: "Process[bytes]", data: bytes, deadline: float) -> List[str]:
    """Send the payload, wait until deadline, and return the first two cleaned output lines; nothing on any failure."""
    try:
        output, _ = process.communicate(input=data, timeout=max(deadline - time.monotonic(), 0.01))
    except (subprocess.TimeoutExpired, OSError, ValueError):
        _stop(process)
        return []
    if process.returncode != 0:
        return []
    lines = output[:OUTPUT_MAX_BYTES].decode("utf-8", errors="replace").split("\n")[:2]
    cleaned = [clean_line(line) for line in lines]
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    return cleaned
