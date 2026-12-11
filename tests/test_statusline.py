from __future__ import annotations

import json
import os
import re
import subprocess
import time
import unittest
from pathlib import Path
from typing import Any, Dict
from unittest import mock

from aiml import statusline
from tests import support

NOW = 1765000000.0
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def plain(text: str) -> str:
    return ANSI.sub("", text)


def clock(stamp: float) -> str:
    return time.strftime("%H:%M", time.localtime(stamp))


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


class RenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = support.isolate_environment(self)
        self.folder = self.tmp / "proj"
        self.folder.mkdir()

    def full(self) -> Dict[str, Any]:
        return {
            "model": {"display_name": "Opus"},
            "workspace": {"current_dir": str(self.folder), "git_worktree": "/x/wt-feature"},
            "session_id": "abc-123",
            "session_name": "fixing",
            "output_style": {"name": "explanatory"},
            "agent": {"name": "reviewer"},
            "effort": {"level": "high"},
            "thinking": {"enabled": True},
            "pr": {"number": 42, "review_state": "approved"},
            "context_window": {"used_percentage": 87.6, "context_window_size": 1000000,
                               "total_input_tokens": 1234567},
            "cost": {"total_cost_usd": 12.5, "total_duration_ms": 7200000, "total_api_duration_ms": 3600000},
            "rate_limits": {"five_hour": {"used_percentage": 41.2, "resets_at": NOW + 7800},
                            "seven_day": {"used_percentage": 9, "resets_at": NOW + 273600}},
        }

    def lines(self, payload: Any, now: float = NOW, **kwargs: Any) -> list:
        return plain(statusline.render(payload, now, **kwargs)).split("\n")

    def test_full_payload_renders_both_lines(self) -> None:
        line1, line2 = self.lines(self.full())
        self.assertEqual(line1, "fixing❯ Opus high✦ [explanatory]  ▸reviewer  proj ⑂wt-feature  PR#42 ✓")
        self.assertEqual(line2, "█████████░ 87%% ⚠ 1.2M/1.0M  $12.50 $6.2/h ⚡50%%  5h 41%% 2h10m · 7d 9%% 3d4h"
                                "  ⧉ abc-123  ⏱ %s (now)" % clock(NOW))

    def test_empty_payload_uses_the_defaults(self) -> None:
        self.assertEqual(self.lines({}), ["?  ~", "░░░░░░░░░░ 0%% 0/200k  $0.00  ⏱ %s (now)" % clock(NOW)])

    def test_null_and_wrong_type_fields_are_treated_as_missing(self) -> None:
        payloads = (
            {"model": None, "workspace": None, "context_window": {"used_percentage": None}, "cost": None,
             "rate_limits": None, "pr": {"number": None}, "thinking": None, "session_id": None},
            {"model": "x", "context_window": {"used_percentage": "50"}, "cost": {"total_cost_usd": "3"},
             "pr": {"number": True}, "rate_limits": {"five_hour": 5}, "effort": {"level": 3}},
            {"context_window": {"used_percentage": 10 ** 400, "total_input_tokens": float("nan")},
             "cost": {"total_cost_usd": 10 ** 400}, "rate_limits": {"five_hour": {"resets_at": -10 ** 400}}},
            None, [], "text",
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                self.assertEqual(self.lines(payload), self.lines({}))

    def test_context_colour_follows_the_thresholds(self) -> None:
        for pct, colour in ((49, "\x1b[32m"), (50, "\x1b[33m"), (75, "\x1b[38;5;208m"), (90, "\x1b[31m")):
            with self.subTest(pct=pct):
                second = statusline.render({"context_window": {"used_percentage": pct}}, NOW).split("\n")[1]
                self.assertTrue(second.startswith(colour), second)

    def test_warning_and_bar_fill(self) -> None:
        for pct, bar, warned in ((84, "████████░░", False), (85, "█████████░", True), (100, "██████████", True),
                                 (130, "██████████", True), (4, "░░░░░░░░░░", False), (5, "█░░░░░░░░░", False)):
            with self.subTest(pct=pct):
                second = self.lines({"context_window": {"used_percentage": pct}})[1]
                self.assertTrue(second.startswith("%s %d%%" % (bar, pct)), second)
                self.assertEqual("⚠" in second, warned)

    def test_token_and_cost_formats(self) -> None:
        cases = ((999, 1000, "999/1k", 0.4231, "$0.42"), (76543, 200000, "76k/200k", 3, "$3.00"),
                 (0, 1500000, "0/1.5M", 0.999, "$0.99"))
        for tokens, size, shown, cost, money in cases:
            with self.subTest(tokens=tokens):
                second = self.lines({"context_window": {"total_input_tokens": tokens, "context_window_size": size},
                                     "cost": {"total_cost_usd": cost}})[1]
                self.assertIn(" %s  %s" % (shown, money), second)

    def test_burn_rate_only_after_a_minute(self) -> None:
        short = self.lines({"cost": {"total_cost_usd": 1, "total_duration_ms": 60000}})[1]
        long = self.lines({"cost": {"total_cost_usd": 1, "total_duration_ms": 60001}})[1]
        self.assertNotIn("/h", short)
        self.assertIn("$1.00 $60.0/h", long)

    def test_api_share_is_capped(self) -> None:
        second = self.lines({"cost": {"total_duration_ms": 1000, "total_api_duration_ms": 5000}})[1]
        self.assertIn(" ⚡100%", second)

    def test_rate_limit_countdowns(self) -> None:
        second = self.lines({"rate_limits": {"seven_day": {"used_percentage": 12.9, "resets_at": NOW - 5},
                                             "five_hour": {"used_percentage": 0}}})[1]
        self.assertIn("$0.00  5h 0% · 7d 12% now  ", second)
        only_week = self.lines({"rate_limits": {"seven_day": {"used_percentage": 3, "resets_at": NOW + 600}}})[1]
        self.assertIn("$0.00 · 7d 3% 10m  ", only_week)

    def test_pull_request_states(self) -> None:
        for state, glyph in (("approved", "✓"), ("changes_requested", "✗"), ("commented", "✎"), ("pending", "⊘"),
                             (None, "⊘"), ("draft", "draft")):
            with self.subTest(state=state):
                first = self.lines({"pr": {"number": 7, "review_state": state}})[0]
                self.assertTrue(first.endswith("  PR#7 %s" % glyph), first)
        self.assertNotIn("PR#", self.lines({"pr": {"number": 0}})[0])

    def test_default_style_is_hidden(self) -> None:
        self.assertEqual(self.lines({"output_style": {"name": "default"}})[0], "?  ~")

    def test_folder_name_comes_from_the_last_part(self) -> None:
        self.assertEqual(self.lines({"cwd": "/a/b/api"})[0], "?  api")
        self.assertEqual(self.lines({"cwd": "/"})[0], "?  ~")

    def test_control_characters_are_escaped(self) -> None:
        first = self.lines({"session_name": "a\x1b[31mb\nc", "model": {"display_name": "M\x07"}})[0]
        self.assertEqual(first, "a\\x1b[31mb\\nc❯ M\\x07  ~")
        raw = statusline.render({"session_id": "s\x1b]0;t\x07", "agent": {"name": "é‮"}}, NOW)
        self.assertNotIn("\x07", raw)
        self.assertNotIn("‮", raw)
        self.assertIn("▸é\\u202e", plain(raw))

    def test_a_failing_part_is_left_out(self) -> None:
        with mock.patch.object(statusline, "_pr_part", side_effect=RuntimeError("boom")):
            first = self.lines(self.full())[0]
        self.assertEqual(first, "fixing❯ Opus high✦ [explanatory]  ▸reviewer  proj ⑂wt-feature")
        with mock.patch.object(statusline, "_cost_part", side_effect=ValueError("boom")):
            second = self.lines(self.full())[1]
        self.assertNotIn("$12.50", second)
        self.assertIn("⧉ abc-123", second)

    def test_segment_and_extra_lines_are_placed(self) -> None:
        first, second = self.lines({}, segment="SEG", extra=("FIRST", "SECOND"))
        self.assertEqual(first, "FIRST ?  ~  SEG")
        self.assertTrue(second.endswith("(now)  SECOND"), second)
        self.assertEqual(self.lines({}, extra=("", "ONLY"))[0], "?  ~")


class GitPartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = support.isolate_environment(self)
        self.repo = support.make_git_repo(self.tmp / "repo")
        git(self.repo, "checkout", "-q", "-b", "base")
        (self.repo / "a.txt").write_text("a\n", encoding="utf-8")
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-q", "-m", "one")

    def first(self) -> str:
        return plain(statusline.render({"workspace": {"current_dir": str(self.repo)}}, NOW)).split("\n")[0]

    def test_clean_branch(self) -> None:
        self.assertEqual(self.first(), "?  repo  ⎇ base")

    def test_dirty_branch_with_ahead_and_behind(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "feature")
        git(self.repo, "branch", "-q", "--set-upstream-to=base")
        (self.repo / "b.txt").write_text("b\n", encoding="utf-8")
        git(self.repo, "add", "b.txt")
        git(self.repo, "commit", "-q", "-m", "two")
        git(self.repo, "checkout", "-q", "base")
        (self.repo / "c.txt").write_text("c\n", encoding="utf-8")
        git(self.repo, "add", "c.txt")
        git(self.repo, "commit", "-q", "-m", "three")
        git(self.repo, "checkout", "-q", "feature")
        self.assertEqual(self.first(), "?  repo  ⎇ feature ↑1↓1")
        (self.repo / "new.txt").write_text("n\n", encoding="utf-8")
        self.assertEqual(self.first(), "?  repo  ⎇ feature* ↑1↓1")

    def test_detached_head_shows_the_short_commit(self) -> None:
        git(self.repo, "checkout", "-q", "--detach")
        short = git(self.repo, "rev-parse", "HEAD").strip()[:7]
        self.assertEqual(self.first(), "?  repo  ⎇ %s" % short)

    def test_outside_a_repository_or_without_git_the_part_is_left_out(self) -> None:
        outside = self.tmp / "plain"
        outside.mkdir()
        rendered = plain(statusline.render({"cwd": str(outside)}, NOW)).split("\n")[0]
        self.assertEqual(rendered, "?  plain")
        empty = self.tmp / "nobin"
        empty.mkdir()
        os.environ["PATH"] = str(empty)
        self.assertEqual(self.first(), "?  repo")

    def test_a_repository_hook_or_fsmonitor_is_not_run(self) -> None:
        witness = self.tmp / "ran"
        script = self.tmp / "monitor.sh"
        script.write_text("#!/bin/sh\ntouch %s\n" % witness, encoding="utf-8")
        script.chmod(0o755)
        git(self.repo, "config", "core.fsmonitor", str(script))
        self.assertEqual(self.first(), "?  repo  ⎇ base")
        self.assertFalse(witness.exists())


class TranscriptPartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = support.isolate_environment(self)
        self.transcript = self.tmp / "t.jsonl"

    def write(self, records: list, prefix: bytes = b"") -> None:
        self.transcript.write_bytes(prefix + b"".join(json.dumps(item).encode("utf-8") + b"\n" for item in records))

    def second(self, now: float = NOW) -> str:
        return plain(statusline.render({"transcript_path": str(self.transcript)}, now)).split("\n")[1]

    def test_last_conversation_record_sets_the_time(self) -> None:
        self.write([
            {"type": "user", "timestamp": "2025-12-06T05:00:00Z", "message": {"content": "hi"}},
            {"type": "assistant", "timestamp": "2025-12-06T05:20:30.123Z", "message": {"content": []}},
            {"type": "user", "timestamp": "2025-12-06T05:25:00Z",
             "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            {"type": "user", "isMeta": True, "timestamp": "2025-12-06T05:26:00Z", "message": {"content": "m"}},
            {"type": "system", "timestamp": "2025-12-06T05:27:00Z"},
            "not an object",
        ])
        stamp = 1764998430.0
        self.assertIn("  ⏱ %s (2h10m)" % clock(stamp), self.second(stamp + 7800))

    def test_a_text_block_user_record_counts(self) -> None:
        self.write([{"type": "user", "timestamp": "2025-12-06T05:20:30Z",
                     "message": {"content": [{"type": "text", "text": "hello"}]}}])
        self.assertIn("(3d4h)", self.second(1764998430.0 + 273600))

    def test_only_the_tail_is_read(self) -> None:
        early = {"type": "assistant", "timestamp": "2025-12-06T05:20:30Z", "message": {}}
        filler = {"type": "system", "pad": "x" * 1000}
        self.write([early] + [filler] * 300)
        mtime = 1764990000.0
        os.utime(self.transcript, (mtime, mtime))
        self.assertIn("⏱ %s (" % clock(mtime), self.second())

    def test_without_records_the_file_time_is_used(self) -> None:
        self.write([{"type": "system", "timestamp": "2025-12-06T05:27:00Z"}])
        mtime = NOW - 300
        os.utime(self.transcript, (mtime, mtime))
        self.assertIn("⏱ %s (5m)" % clock(mtime), self.second())

    def test_a_missing_or_special_file_falls_back_to_now(self) -> None:
        self.assertIn("⏱ %s (now)" % clock(NOW), self.second())
        os.mkfifo(str(self.transcript))
        started = time.monotonic()
        self.assertIn("⏱ %s (now)" % clock(NOW), self.second())
        self.assertLess(time.monotonic() - started, 2)

    @unittest.skipUnless(hasattr(os.stat_result, "st_birthtime"), "needs file birth times")
    def test_session_age_from_the_file_birth_time(self) -> None:
        self.write([])
        self.assertIn("$0.00  ⧗<1m  ⏱", self.second(time.time()))


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = support.isolate_environment(self)

    def test_prints_two_lines_and_exits_zero_without_a_config(self) -> None:
        done = support.run_cli(["statusline"], stdin=json.dumps({"model": {"display_name": "Opus"}}))
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        lines = plain(done.stdout).split("\n")
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "Opus  ~")

    def test_bad_input_still_prints_the_bar(self) -> None:
        for text in ("not json", "", "[1,", "ÿ"):
            with self.subTest(text=text):
                done = support.run_cli(["statusline"], stdin=text)
                self.assertEqual((done.returncode, done.stderr), (0, ""))
                self.assertTrue(plain(done.stdout).startswith("?  ~\n░░░░░░░░░░ 0%"))

    def test_unexpected_arguments_print_nothing_and_exit_zero(self) -> None:
        done = support.run_cli(["statusline", "--bogus"], stdin="{}")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
