from __future__ import annotations

import os
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from aiml import worklog
from aiml.event import EventKind
from aiml.handoff import build_auto_handoff
from aiml.worklog import DaySession
from tests import support
from tests.worklog_fixtures import add_events, make_event, make_paths, make_worklog_config

SAO_PAULO = "America/Sao_Paulo"


class WorklogCase(unittest.TestCase):
    timezone = "UTC"

    def setUp(self) -> None:
        self.base = support.isolate_environment(self)
        self.config = make_worklog_config(self.base, timezone=self.timezone)
        self.paths = make_paths(self.config)


def api_session() -> list:
    return [
        make_event(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout"),
        make_event(EventKind.TOOL_RESULT, "2026-03-10T14:05:00Z", tool="Edit", tool_ok=True,
                   file_path="/w/api/src/login.py", text="ok"),
        make_event(EventKind.ASSISTANT_TEXT, "2026-03-10T14:10:00Z", text="Raised the timeout to 30 seconds."),
    ]


class LocalDayTests(unittest.TestCase):
    def test_day_uses_configured_zone_not_utc(self) -> None:
        self.assertEqual(worklog.local_day("2026-03-11T01:30:00Z", SAO_PAULO), date(2026, 3, 10))
        self.assertEqual(worklog.local_day("2026-03-11T01:30:00Z", "UTC"), date(2026, 3, 11))

    def test_day_dir_is_zero_padded(self) -> None:
        self.assertEqual(worklog.day_dir(Path("/w/log"), date(2026, 3, 5)), Path("/w/log/2026/03/05"))


class CollectTests(WorklogCase):
    def test_lists_sessions_from_two_projects(self) -> None:
        add_events(self.paths, "api", api_session())
        add_events(self.paths, "web", [make_event(EventKind.USER_PROMPT, "2026-03-10T09:00:00Z", session_id="s2",
                                                  cwd="/w/web", text="Update the footer")])
        sessions = worklog.collect_day_sessions(self.paths, self.config, date(2026, 3, 10))
        self.assertEqual([(s.project_key, s.session_id, s.title) for s in sessions],
                         [("api", "s1", "Fix the login timeout"), ("web", "s2", "Update the footer")])
        self.assertEqual(sessions[0].started, "2026-03-10T14:03:22+00:00")
        self.assertEqual(sessions[0].last_active, "2026-03-10T14:10:00+00:00")
        self.assertEqual(sessions[0].files, ("src/login.py",))
        handoff = build_auto_handoff(api_session(), "api")
        self.assertEqual(sessions[0].next_steps, handoff.next_steps if handoff else ())

    def test_other_days_are_empty(self) -> None:
        add_events(self.paths, "api", api_session())
        self.assertEqual(worklog.collect_day_sessions(self.paths, self.config, date(2026, 3, 9)), [])
        self.assertEqual(worklog.collect_day_sessions(self.paths, self.config, date(2026, 3, 11)), [])

    def test_subagent_events_do_not_list_a_session(self) -> None:
        add_events(self.paths, "api", [
            make_event(EventKind.TOOL_RESULT, "2026-03-10T10:00:00Z", session_id="s3", tool="Edit", tool_ok=True,
                       file_path="/w/api/src/only_sub.py", text="ok", subagent_id="a1"),
        ])
        add_events(self.paths, "api", api_session() + [
            make_event(EventKind.TOOL_RESULT, "2026-03-10T14:30:00Z", tool="Edit", tool_ok=True,
                       file_path="/w/api/src/sub.py", text="ok", subagent_id="a1"),
        ])
        sessions = worklog.collect_day_sessions(self.paths, self.config, date(2026, 3, 10))
        self.assertEqual([s.session_id for s in sessions], ["s1"])
        self.assertEqual(sessions[0].last_active, "2026-03-10T14:10:00+00:00")
        self.assertEqual(sessions[0].files, ("src/login.py", "src/sub.py"))

    def test_day_files_rules(self) -> None:
        def edit(path: str, ok: bool = True, **fields: object) -> object:
            return make_event(EventKind.TOOL_RESULT, "2026-03-10T14:05:00Z", tool="Edit", tool_ok=ok,
                              file_path=path, text="ok", **fields)

        add_events(self.paths, "api", [
            make_event(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout"),
            edit("/w/api/src/b.py", subagent_id="a1"),
            edit("/w/api/src/a.py"),
            edit("/w/api/src/b.py"),
            edit("/elsewhere/notes.md", subagent_id="a2"),
            edit("/w/api/src/failed.py", ok=False, subagent_id="a1"),
            make_event(EventKind.TOOL_RESULT, "2026-03-10T14:06:00Z", tool="Bash", tool_ok=True, text="ok",
                       subagent_id="a1"),
            make_event(EventKind.TOOL_RESULT, "2026-03-11T09:00:00Z", tool="Edit", tool_ok=True,
                       file_path="/w/api/src/next_day.py", text="ok", subagent_id="a1"),
        ])
        sessions = worklog.collect_day_sessions(self.paths, self.config, date(2026, 3, 10))
        self.assertEqual(sessions[0].files, ("src/b.py", "src/a.py", "/elsewhere/notes.md"))

    def test_day_files_collapse_whitespace_and_skip_blank_paths(self) -> None:
        def edit(path: str) -> object:
            return make_event(EventKind.TOOL_RESULT, "2026-03-10T14:05:00Z", tool="Edit", tool_ok=True,
                              file_path=path, text="ok")

        add_events(self.paths, "api", [
            make_event(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout"),
            edit("  /w/api/src/my\n\tfile.py "),
            edit(" \n\t "),
            edit("/w/api/src/my file.py"),
        ])
        sessions = worklog.collect_day_sessions(self.paths, self.config, date(2026, 3, 10))
        self.assertEqual(sessions[0].files, ("src/my file.py",))

    def test_skips_session_whose_raw_file_vanished(self) -> None:
        add_events(self.paths, "api", api_session())
        with mock.patch.object(worklog, "list_session_ids", return_value=["gone", "s1"]):
            sessions = worklog.collect_day_sessions(self.paths, self.config, date(2026, 3, 10))
        self.assertEqual([s.session_id for s in sessions], ["s1"])

    def test_skips_raw_files_last_modified_before_the_day(self) -> None:
        add_events(self.paths, "api", api_session())
        old = 1772323200
        os.utime(self.paths.raw_file("api", "s1"), (old, old))
        self.assertEqual(worklog.collect_day_sessions(self.paths, self.config, date(2026, 3, 10)), [])

    def test_unconfigured_returns_empty(self) -> None:
        add_events(self.paths, "api", api_session())
        config = make_worklog_config(self.base, worklog_root=None)
        self.assertEqual(worklog.collect_day_sessions(self.paths, config, date(2026, 3, 10)), [])


class MidnightTests(WorklogCase):
    timezone = SAO_PAULO

    def crossing(self) -> list:
        return [
            make_event(EventKind.USER_PROMPT, "2026-03-11T02:50:00Z", text="Late fix"),
            make_event(EventKind.ASSISTANT_TEXT, "2026-03-11T03:10:00Z", text="Done after midnight."),
        ]

    def test_session_crossing_local_midnight_is_in_both_days(self) -> None:
        add_events(self.paths, "api", self.crossing())
        first = worklog.collect_day_sessions(self.paths, self.config, date(2026, 3, 10))
        second = worklog.collect_day_sessions(self.paths, self.config, date(2026, 3, 11))
        self.assertEqual([(s.session_id, s.started, s.last_active) for s in first],
                         [("s1", "2026-03-10T23:50:00-03:00", "2026-03-10T23:50:00-03:00")])
        self.assertEqual([(s.session_id, s.started, s.last_active) for s in second],
                         [("s1", "2026-03-11T00:10:00-03:00", "2026-03-11T00:10:00-03:00")])

    def test_same_events_in_utc_are_one_day(self) -> None:
        add_events(self.paths, "api", self.crossing())
        config = make_worklog_config(self.base, timezone="UTC")
        self.assertEqual(worklog.collect_day_sessions(self.paths, config, date(2026, 3, 10)), [])
        self.assertEqual(len(worklog.collect_day_sessions(self.paths, config, date(2026, 3, 11))), 1)


class RenderTests(unittest.TestCase):
    def test_render_exact(self) -> None:
        sessions = [
            DaySession("web", "def67890-1111", "Update the footer", "2026-03-10T09:00:00-03:00",
                       "2026-03-10T09:05:00-03:00", (), ()),
            DaySession("api", "abc12345-0000", "Fix the login timeout", "2026-03-10T14:03:22-03:00",
                       "2026-03-10T15:40:10-03:00", ("src/login.py", "tests/test_login.py"),
                       ("Add a regression test",)),
        ]
        expected = (
            "# 2026-03-10\n\n"
            "Written by ai-memory-lite from captured sessions on every turn. Edits here are lost.\n\n"
            "## api\n\n"
            "### Fix the login timeout\n"
            "- Session: abc12345\n"
            "- Time: 14:03 to 15:40\n"
            "- Files:\n"
            "  - src/login.py\n"
            "  - tests/test_login.py\n"
            "- Next:\n"
            "  - Add a regression test\n\n"
            "## web\n\n"
            "### Update the footer\n"
            "- Session: def67890\n"
            "- Time: 09:00 to 09:05\n"
        )
        self.assertEqual(worklog.render_day_file(date(2026, 3, 10), sessions), expected)


class WriteDayFileTests(WorklogCase):
    def test_writes_day_file_in_day_folder(self) -> None:
        add_events(self.paths, "api", api_session())
        day = date(2026, 3, 10)
        written = worklog.write_day_file(self.paths, self.config, day)
        self.assertEqual(written, self.base / "worklog" / "2026" / "03" / "10" / "_day.md")
        expected = worklog.render_day_file(day, worklog.collect_day_sessions(self.paths, self.config, day))
        self.assertEqual(written.read_text(encoding="utf-8"), expected)
        self.assertIn("## api", expected)

    def test_file_edited_only_by_a_subagent_is_in_the_day_file(self) -> None:
        add_events(self.paths, "api", [
            make_event(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout"),
            make_event(EventKind.TOOL_RESULT, "2026-03-10T14:05:00Z", tool="Edit", tool_ok=True,
                       file_path="/w/api/src/only_sub.py", text="ok", subagent_id="a1"),
        ])
        written = worklog.write_day_file(self.paths, self.config, date(2026, 3, 10))
        self.assertIn("- Files:\n  - src/only_sub.py\n", written.read_text(encoding="utf-8"))

    def test_unconfigured_writes_nothing(self) -> None:
        add_events(self.paths, "api", api_session())
        config = make_worklog_config(self.base, worklog_root=None)
        self.assertIsNone(worklog.write_day_file(self.paths, config, date(2026, 3, 10)))
        self.assertFalse((self.base / "worklog").exists())

    def test_day_without_sessions_keeps_existing_file(self) -> None:
        folder = self.base / "worklog" / "2026" / "03" / "09"
        folder.mkdir(parents=True)
        (folder / "_day.md").write_text("keep\n", encoding="utf-8")
        self.assertIsNone(worklog.write_day_file(self.paths, self.config, date(2026, 3, 9)))
        self.assertEqual((folder / "_day.md").read_text(encoding="utf-8"), "keep\n")
        self.assertFalse((self.base / "worklog" / "2026" / "03" / "08").exists())
