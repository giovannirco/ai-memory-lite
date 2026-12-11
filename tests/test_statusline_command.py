from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from aiml import statusline, statusline_command
from tests import support

ENTRY_POINT = Path(__file__).resolve().parent.parent / "aiml.py"
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def plain(text: str) -> str:
    return ANSI.sub("", text)


def gone(pid: int) -> bool:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


class CleanLineTests(unittest.TestCase):
    def test_colour_codes_stay_and_other_controls_go(self) -> None:
        self.assertEqual(statusline_command.clean_line("\x1b[31mred\x1b[0m ok"), "\x1b[31mred\x1b[0m ok\x1b[0m")
        self.assertEqual(statusline_command.clean_line("a\x07b\rc\x1b]0;title\x07d\x1b[2Je\x1b[1;5Hf‮g"),
                         "abcdefg")
        self.assertEqual(statusline_command.clean_line("plain"), "plain")

    def test_long_lines_are_cut_by_visible_characters(self) -> None:
        cut = statusline_command.clean_line("\x1b[1m" + "x" * 300)
        self.assertEqual(plain(cut), "x" * statusline_command.VISIBLE_MAX_CHARS)
        self.assertTrue(cut.endswith("\x1b[0m"))


class RunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = support.isolate_environment(self)

    def script(self, body: str) -> Path:
        path = self.tmp / "extra.sh"
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def run_script(self, path: Path, data: bytes = b"{}", timeout: float = 1.0) -> list:
        process = statusline_command.start(path)
        return statusline_command.finish(process, data, time.monotonic() + timeout)

    def test_output_lines_are_read_and_cleaned(self) -> None:
        received = self.tmp / "received"
        path = self.script("cat > %s\nprintf 'one\\033[32m!\\n\\ttwo\\x07\\nthree\\n'\n" % received)
        self.assertEqual(self.run_script(path, b'{"session_id": "s"}'), ["one\x1b[32m!\x1b[0m", "two"])
        self.assertEqual(received.read_bytes(), b'{"session_id": "s"}')

    def test_one_line_is_enough(self) -> None:
        self.assertEqual(self.run_script(self.script("printf 'only'\n")), ["only"])

    def test_failure_gives_nothing(self) -> None:
        self.assertEqual(self.run_script(self.script("echo text\nexit 3\n")), [])
        with self.assertRaises(OSError):
            statusline_command.start(self.tmp / "missing")
        plain_file = self.tmp / "not-executable"
        plain_file.write_text("echo x\n", encoding="utf-8")
        with self.assertRaises(OSError):
            statusline_command.start(plain_file)

    def test_a_slow_command_is_stopped_with_its_children(self) -> None:
        pids = self.tmp / "pids"
        path = self.script("echo $$ > %s\nsleep 30 &\necho $! >> %s\nwait\n" % (pids, pids))
        started = time.monotonic()
        self.assertEqual(self.run_script(path, timeout=0.5), [])
        self.assertLess(time.monotonic() - started, 2)
        for pid in pids.read_text(encoding="utf-8").split():
            self.assertTrue(gone(int(pid)), pid)

    def test_a_background_helper_does_not_outlive_a_successful_run(self) -> None:
        pids = self.tmp / "pids"
        path = self.script("sleep 47 > /dev/null 2>&1 &\necho $! > %s\nprintf 'ok\\n'\n" % pids)
        self.assertEqual(self.run_script(path), ["ok"])
        self.assertTrue(gone(int(pids.read_text(encoding="utf-8").split()[0])))

    def test_signal_handlers_are_put_back_after_the_run(self) -> None:
        before = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGHUP)}
        self.run_script(self.script("printf 'x'\n"))
        self.assertEqual({number: signal.getsignal(number) for number in before}, before)


class SignalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = support.isolate_environment(self)
        self.memory = self.tmp / "memory"
        self.memory.mkdir()

    def test_a_terminated_status_line_kills_the_extra_command(self) -> None:
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number):
                pids = self.tmp / ("pids-%d" % number)
                path = self.tmp / ("extra-%d.sh" % number)
                path.write_text("#!/bin/sh\necho $$ > %s\nexec sleep 47\n" % pids, encoding="utf-8")
                path.chmod(0o755)
                support.write_config_file(self.tmp / "config.json",
                                          support.make_config(self.memory, statusline_command=path))
                runner = subprocess.Popen([sys.executable, str(ENTRY_POINT), "statusline"], stdin=subprocess.PIPE,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                runner.stdin.write(b"{}")
                runner.stdin.close()
                deadline = time.monotonic() + 5
                while not pids.exists() or not pids.read_text(encoding="utf-8").strip():
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                runner.send_signal(number)
                runner.wait(timeout=5)
                self.assertTrue(gone(int(pids.read_text(encoding="utf-8").split()[0])))


class CommandOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = support.isolate_environment(self)
        self.memory = self.tmp / "memory"
        self.memory.mkdir()

    def configure(self, body: str) -> None:
        path = self.tmp / "extra.sh"
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)
        support.write_config_file(self.tmp / "config.json",
                                  support.make_config(self.memory, statusline_command=path))

    def lines(self) -> list:
        return plain(statusline.command_output(b"{}", time.time())).split("\n")

    def test_extra_lines_are_added(self) -> None:
        self.configure("cat > /dev/null\nprintf 'pager on call\\nnight shift\\n'\n")
        first, second = self.lines()
        self.assertEqual(first, "pager on call ?  ~")
        self.assertTrue(second.endswith(")  night shift"), second)

    def test_a_failing_or_slow_command_is_ignored(self) -> None:
        for body in ("echo partial\nexit 1\n", "sleep 5\n"):
            with self.subTest(body=body):
                self.configure(body)
                with mock.patch.object(statusline, "EXTRA_TIMEOUT_SECONDS", 0.3):
                    first, second = self.lines()
                self.assertEqual(first, "?  ~")
                self.assertTrue(second.endswith(")"), second)

    def test_a_missing_command_is_ignored(self) -> None:
        support.write_config_file(self.tmp / "config.json",
                                  support.make_config(self.memory, statusline_command=self.tmp / "missing"))
        self.assertEqual(self.lines()[0], "?  ~")


if __name__ == "__main__":
    unittest.main()
