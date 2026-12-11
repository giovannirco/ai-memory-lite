from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple
from unittest import mock

from aiml import distill, statusline, statusline_memory
from aiml.adapters.base import apply_changes
from aiml.adapters.claude_code import ClaudeCodeAdapter
from aiml.config import ProjectSettings
from aiml.event import event_to_json
from aiml.hooks import handle_event
from aiml.storage import ensure_memory_root, write_json_atomic
from tests import support
from tests.builders import SID, MemoryCase, prompt, reply, tool

ANSI = re.compile(r"\x1b\[[0-9;]*m")
MARKER = "<ai-memory-lite:untrusted-history>"
STAMP = "2026-12-10T14:00:00Z"


def plain(text: str) -> str:
    return ANSI.sub("", text)


def snapshot(folder: Path) -> Dict[str, Tuple[bytes, int]]:
    found: Dict[str, Tuple[bytes, int]] = {}
    for base, folders, files in os.walk(folder):
        for name in folders + files:
            path = Path(base) / name
            info = path.lstat()
            found[str(path)] = (path.read_bytes() if path.is_file() and not path.is_symlink() else b"",
                                info.st_mtime_ns)
    return found


class SegmentTests(MemoryCase):
    def setUp(self) -> None:
        super().setUp()
        ensure_memory_root(self.paths)
        self.tool_dir = self.tmp / "tool"
        self.tool_dir.mkdir()
        self.now = time.time()

    def segment(self, cwd: Optional[Path] = None, session_id: str = SID) -> str:
        folder = self.repo if cwd is None else cwd
        return plain(statusline_memory.segment(self.config, str(folder), session_id, self.now, self.tool_dir))

    def write_state(self, **values: object) -> None:
        write_json_atomic(self.paths.session_state_file(SID), dict({"project_key": "api"}, **values))

    def write_raw(self, lines: list, age_seconds: float = 0) -> Path:
        raw = self.paths.raw_file("api", SID)
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        moment = self.now - age_seconds
        os.utime(raw, (moment, moment))
        return raw

    def events(self) -> list:
        return [event_to_json(prompt("look " + MARKER)), event_to_json(tool("Bash", text=MARKER + "\nhits")),
                event_to_json(tool("Bash", text="plain output")), event_to_json(reply("done")),
                event_to_json(tool("Bash", text=json.dumps({"stdout": MARKER + "\npage"}))),
                event_to_json(tool("Read", text="file"))]

    def test_captured_project_without_session_data(self) -> None:
        self.assertEqual(self.segment(), "◆api")

    def test_not_captured_outside_the_capture_roots(self) -> None:
        outside = support.make_git_repo(self.tmp / "elsewhere")
        self.assertEqual(self.segment(outside), "◇off")

    def test_capture_turned_off_by_a_marker_or_the_config(self) -> None:
        marked = self.make_repo("quiet", marker={"capture": False})
        self.assertEqual(self.segment(marked), "◇off")
        self.config = self.make_config(projects={self.repo: ProjectSettings(project=None, capture=False,
                                                                            ignore_paths=())})
        self.assertEqual(self.segment(), "◇off")

    def test_session_parts(self) -> None:
        self.write_state(brief_shown=True, worklog_task="2026/12/10/task.md", worklog_events_seen=4)
        self.write_raw(self.events(), age_seconds=125)
        self.assertEqual(self.segment(), "◆api ●6 2m ✓ ⌕2 ✎2")

    def test_worklog_mark_without_new_events(self) -> None:
        self.write_state(worklog_task="2026/12/10/task.md", worklog_events_seen=6)
        self.write_raw(self.events())
        self.assertEqual(self.segment(), "◆api ●6 now ⌕2 ✎")

    def test_the_session_key_comes_from_the_session_state(self) -> None:
        self.write_state()
        self.write_raw(self.events())
        other = self.make_repo("web")
        self.assertEqual(self.segment(other), "◆web ●6 now ⌕2")

    def test_distill_waiting_and_running(self) -> None:
        stamp = datetime.fromtimestamp(self.now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for session_id in ("s-1", "s-2", "s-3"):
            distill.enqueue(self.paths, "api", session_id, stamp)
        self.assertEqual(self.segment(), "◆api ⚗3")
        one = self.make_config(distill_max_sessions_per_run=1)
        distill.claim_batch(self.paths, one, datetime.fromtimestamp(self.now, timezone.utc))
        self.assertEqual(self.segment(), "◆api ⚗2 ⚗▸")

    def test_pending_proposals_this_project_then_total(self) -> None:
        for key, names in (("api", ("a",)), ("web", ("b", "c"))):
            folder = self.paths.project_dir(key) / "_pending"
            folder.mkdir(parents=True)
            for name in names:
                (folder / (name + ".md")).write_text("x", encoding="utf-8")
        self.assertEqual(self.segment(), "◆api 📥1/3")
        for name in ("b", "c"):
            (self.paths.project_dir("web") / "_pending" / (name + ".md")).unlink()
        self.assertEqual(self.segment(), "◆api 📥1")

    def test_open_handoffs_of_this_project(self) -> None:
        folder = self.paths.handoffs_open_dir("api")
        folder.mkdir(parents=True)
        (folder / "h1.md").write_text("x", encoding="utf-8")
        (folder / "h2.md").write_text("x", encoding="utf-8")
        (folder / "notes.txt").write_text("x", encoding="utf-8")
        (folder / "dir.md").mkdir()
        self.assertEqual(self.segment(), "◆api ⇄2")

    def test_new_errors_since_the_last_brief(self) -> None:
        self.paths.errors_log().write_text("a\nb\nc\n", encoding="utf-8")
        write_json_atomic(self.paths.health_file(), {"errors_seen": 1})
        self.assertEqual(self.segment(), "◆api ⚠2")

    def test_outdated_install(self) -> None:
        template = self.tool_dir / "skills" / "claude-code" / "memory-demo" / "SKILL.md.tmpl"
        template.parent.mkdir(parents=True)
        template.write_text("one", encoding="utf-8")
        adapter = ClaudeCodeAdapter(home=self.home, policy_files=[])
        apply_changes(adapter.plan_install(self.tool_dir, Path("/usr/bin/python3"), self.config))
        self.assertEqual(self.segment(), "◆api")
        template.write_text("two", encoding="utf-8")
        self.assertEqual(self.segment(), "◆api ⬆")

    def test_everything_at_once(self) -> None:
        self.write_state(brief_shown=True)
        self.write_raw(self.events())
        self.paths.errors_log().write_text("a\n", encoding="utf-8")
        handoffs = self.paths.handoffs_open_dir("api")
        handoffs.mkdir(parents=True)
        (handoffs / "h.md").write_text("x", encoding="utf-8")
        self.assertEqual(self.segment(), "◆api ●6 now ✓ ⌕2 ⇄1 ⚠1")

    def test_a_memory_read_captured_by_the_hooks_is_counted(self) -> None:
        adapter = ClaudeCodeAdapter(home=self.home, policy_files=[])
        payloads = (("session-start", {"source": "startup"}),
                    ("post-tool-use", {"tool_name": "Bash", "tool_input": {"command": "aiml search x"},
                                       "tool_response": {"stdout": MARKER + "\n1. hit", "stderr": "",
                                                         "interrupted": False, "isImage": False}}),
                    ("post-tool-use", {"tool_name": "Bash", "tool_input": {"command": "ls"},
                                       "tool_response": {"stdout": "a.txt", "stderr": ""}}))
        for name, fields in payloads:
            event = adapter.parse(name, dict({"session_id": SID, "cwd": str(self.repo)}, **fields), STAMP)
            handle_event(event, self.config)
        self.assertEqual(self.segment(), "◆api ●3 now ✓ ⌕1")

    def test_a_failing_part_is_left_out(self) -> None:
        self.write_state(brief_shown=True)
        self.write_raw(self.events())
        with mock.patch.object(statusline_memory, "_recall_part", side_effect=RuntimeError("boom")):
            self.assertEqual(self.segment(), "◆api ●6 now ✓")

    def test_damaged_inputs_leave_their_parts_out(self) -> None:
        self.paths.session_state_file(SID).parent.mkdir(parents=True, exist_ok=True)
        self.paths.session_state_file(SID).write_text("{broken", encoding="utf-8")
        write_json_atomic(self.paths.health_file(), {"errors_seen": "many"})
        self.paths.errors_log().write_text("a\n", encoding="utf-8")
        self.assertEqual(self.segment(), "◆api")
        self.assertEqual(self.segment(session_id="../x"), "◆api")
        broken = self.repo / ".ai-memory-lite.json"
        broken.write_text("{", encoding="utf-8")
        self.assertEqual(self.segment(), "")

    def test_a_raw_path_that_is_not_a_file_is_skipped(self) -> None:
        self.write_state(brief_shown=True)
        self.paths.raw_file("api", SID).mkdir(parents=True)
        self.assertEqual(self.segment(), "◆api ✓")
        self.paths.raw_file("api", SID).rmdir()
        os.mkfifo(str(self.paths.raw_file("api", SID)))
        started = time.monotonic()
        self.assertEqual(self.segment(), "◆api ✓")
        self.assertLess(time.monotonic() - started, 2)

    def test_nothing_is_written(self) -> None:
        self.write_state(brief_shown=True, worklog_task="x.md", worklog_events_seen=1)
        self.write_raw(self.events())
        stamp = datetime.fromtimestamp(self.now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        distill.enqueue(self.paths, "api", "s-1", stamp)
        handoffs = self.paths.handoffs_open_dir("api")
        handoffs.mkdir(parents=True)
        (handoffs / "bad.md").write_text("not a handoff", encoding="utf-8")
        (handoffs / "link.md").symlink_to(self.tmp / "missing")
        self.paths.errors_log().write_text("a\n", encoding="utf-8")
        outside = support.make_git_repo(self.tmp / "elsewhere")
        before = snapshot(self.tmp)
        for cwd, session_id in ((self.repo, SID), (outside, SID), (self.repo, "unknown"), (self.tmp, "../x")):
            self.segment(cwd, session_id)
        self.assertEqual(snapshot(self.tmp), before)

    def test_a_large_raw_file_stays_fast(self) -> None:
        self.write_state()
        line = event_to_json(tool("Bash", text="y" * 250))
        raw = self.paths.raw_file("api", SID)
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_text((line + "\n") * 50000, encoding="utf-8")
        timings = []
        for _ in range(3):
            started = time.monotonic()
            shown = self.segment()
            timings.append(time.monotonic() - started)
        self.assertIn("●50000 ", shown)
        self.assertLess(min(timings), 0.15)

    def test_the_scan_is_bounded(self) -> None:
        self.write_state()
        self.write_raw(self.events())
        with mock.patch.object(statusline_memory, "RAW_SCAN_MAX_BYTES", 300):
            self.assertRegex(self.segment(), r"^◆api ●\d\+ now$")


class CommandSegmentTests(MemoryCase):
    def test_the_command_adds_the_segment_from_the_config(self) -> None:
        ensure_memory_root(self.paths)
        self.write_config_file()
        write_json_atomic(self.paths.session_state_file(SID), {"project_key": "api", "brief_shown": True})
        payload = {"workspace": {"current_dir": str(self.repo)}, "session_id": SID}
        first = plain(statusline.command_output(json.dumps(payload).encode("utf-8"), time.time())).split("\n")[0]
        self.assertTrue(first.endswith("  ◆api ✓"), first)

    def test_a_broken_config_leaves_only_the_segment_out(self) -> None:
        self.config_file.write_text("{", encoding="utf-8")
        payload = {"workspace": {"current_dir": str(self.repo)}}
        first = plain(statusline.command_output(json.dumps(payload).encode("utf-8"), time.time())).split("\n")[0]
        self.assertTrue(first.startswith("?  api"), first)
        self.assertNotIn("◆", first)
