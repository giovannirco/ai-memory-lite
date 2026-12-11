from __future__ import annotations

import os
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

from aiml import worklog
from aiml.config import RedactPattern
from aiml.event import EventKind
from aiml.frontmatter import parse_frontmatter
from aiml.handoff import build_auto_handoff
from aiml.storage import ConfinementError, read_json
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

    def test_symlinked_folder_inside_the_root_is_refused(self) -> None:
        add_events(self.paths, "api", api_session())
        month = self.base / "worklog" / "2026" / "03"
        (month / "09").mkdir(parents=True)
        os.symlink(str(month / "09"), str(month / "10"))
        with self.assertRaises(worklog.WorklogError):
            worklog.write_day_file(self.paths, self.config, date(2026, 3, 10))
        self.assertEqual(list((month / "09").iterdir()), [])

    def test_file_where_the_month_folder_should_be_is_refused(self) -> None:
        add_events(self.paths, "api", api_session())
        month = self.base / "worklog" / "2026" / "03"
        month.parent.mkdir(parents=True)
        month.write_text("mine\n", encoding="utf-8")
        with self.assertRaises(worklog.WorklogError):
            worklog.write_day_file(self.paths, self.config, date(2026, 3, 10))
        self.assertEqual(month.read_text(encoding="utf-8"), "mine\n")


BODY = "# Fix login timeout\nStatus: in-progress\n\n## Summary\nRaise the timeout.\n"
NOW = "2026-03-10T15:00:00Z"


class SlugTests(unittest.TestCase):
    def test_slugify_task(self) -> None:
        self.assertEqual(worklog.slugify_task("Fix the Login Timeout!"), "fix-the-login-timeout")
        self.assertEqual(worklog.slugify_task("Ação: café"), "acao-cafe")
        self.assertEqual(worklog.slugify_task("../../etc/passwd"), "etc-passwd")
        self.assertEqual(worklog.slugify_task("!!!"), "task")
        self.assertEqual(worklog.slugify_task(""), "task")
        self.assertEqual(worklog.slugify_task("x" * 59 + " yz"), "x" * 59)
        self.assertEqual(len(worklog.slugify_task("a" * 100)), 60)


class TaskContextTests(WorklogCase):
    def test_first_context_returns_all_events_and_no_task(self) -> None:
        add_events(self.paths, "api", api_session())
        context = worklog.task_context(self.paths, self.config, "api", "s1")
        self.assertEqual(set(context), {"task_path", "task_text", "events_since", "project", "session_id"})
        self.assertEqual((context["project"], context["session_id"]), ("api", "s1"))
        self.assertIsNone(context["task_path"])
        self.assertEqual(context["task_text"], "")
        self.assertEqual([e["kind"] for e in context["events_since"]], ["user_prompt", "tool_result", "assistant_text"])
        self.assertEqual(context["events_since"][0]["text"], "Fix the login timeout")
        self.assertEqual(read_json(self.paths.session_state_file("s1"), {})["worklog_context_events"], 3)

    def test_context_returns_only_events_after_stored_count(self) -> None:
        add_events(self.paths, "api", api_session())
        worklog.task_context(self.paths, self.config, "api", "s1")
        worklog.write_task(self.paths, self.config, "api", "s1", "fix-login", BODY, NOW)
        add_events(self.paths, "api", [make_event(EventKind.USER_PROMPT, "2026-03-10T15:05:00Z", text="Add a test")])
        context = worklog.task_context(self.paths, self.config, "api", "s1")
        self.assertEqual([e["text"] for e in context["events_since"]], ["Add a test"])
        self.assertEqual(context["task_path"], "2026/03/10/fix-login.md")
        self.assertEqual(context["task_text"], BODY)

    def test_events_after_context_are_not_marked_seen(self) -> None:
        add_events(self.paths, "api", api_session())
        worklog.task_context(self.paths, self.config, "api", "s1")
        add_events(self.paths, "api", [make_event(EventKind.USER_PROMPT, "2026-03-10T14:20:00Z", text="One more")])
        worklog.write_task(self.paths, self.config, "api", "s1", "fix-login", BODY, NOW)
        state = read_json(self.paths.session_state_file("s1"), {})
        self.assertEqual(state["worklog_events_seen"], 3)
        self.assertNotIn("worklog_context_events", state)
        context = worklog.task_context(self.paths, self.config, "api", "s1")
        self.assertEqual([e["text"] for e in context["events_since"]], ["One more"])

    def test_context_keeps_other_state_keys(self) -> None:
        add_events(self.paths, "api", api_session())
        state_file = self.paths.session_state_file("s1")
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text('{"project_key": "api", "last_commit_ts": "x"}', encoding="utf-8")
        worklog.task_context(self.paths, self.config, "api", "s1")
        worklog.write_task(self.paths, self.config, "api", "s1", "fix-login", BODY, NOW)
        state = read_json(self.paths.session_state_file("s1"), {})
        self.assertEqual((state["project_key"], state["last_commit_ts"]), ("api", "x"))

    def test_context_is_bounded(self) -> None:
        events = [make_event(EventKind.TOOL_RESULT, "2026-03-10T14:00:00Z", tool="Bash", tool_ok=True,
                             text="%03d " % index + "y" * 996) for index in range(160)]
        add_events(self.paths, "api", events)
        since = worklog.task_context(self.paths, self.config, "api", "s1")["events_since"]
        self.assertEqual(len(since), 150)
        self.assertTrue(since[0]["text"].startswith("010 "))
        self.assertEqual(len(since[-1]["text"]), 300)

    def test_context_errors(self) -> None:
        with self.assertRaises(worklog.WorklogError):
            worklog.task_context(self.paths, self.config, "api", "nope")
        with self.assertRaises(worklog.WorklogError):
            worklog.task_context(self.paths, self.config, "api", "../s1")
        with self.assertRaises(worklog.WorklogError):
            worklog.task_context(self.paths, self.config, "../api", "s1")
        unconfigured = make_worklog_config(self.base, worklog_root=None)
        self.assertEqual(worklog.task_context(self.paths, unconfigured, "api", "s1"), {})

    def test_linked_task_file_is_not_read_through_a_symlink(self) -> None:
        add_events(self.paths, "api", api_session())
        month = self.base / "worklog" / "2026" / "03"
        (month / "09").mkdir(parents=True)
        (month / "09" / "fix-login.md").write_text("---\nproject: api\n---\n\n# Real day\n", encoding="utf-8")
        os.symlink(str(month / "09"), str(month / "10"))
        outside = self.base / "outside.md"
        outside.write_text("# Outside\n", encoding="utf-8")
        os.symlink(str(outside), str(month / "09" / "linked.md"))
        state_file = self.paths.session_state_file("s1")
        state_file.parent.mkdir(parents=True, exist_ok=True)
        for link in ("2026/03/10/fix-login.md", "2026/03/09/linked.md"):
            state_file.write_text('{"worklog_task": "%s"}' % link, encoding="utf-8")
            context = worklog.task_context(self.paths, self.config, "api", "s1")
            self.assertEqual((context["task_path"], context["task_text"]), (None, ""), link)

    def test_broken_linked_task_file_raises_worklog_error(self) -> None:
        add_events(self.paths, "api", api_session())
        written = worklog.write_task(self.paths, self.config, "api", "s1", "fix-login", BODY, NOW)
        written.write_text("---\nproject: api\n# hand edit lost closing fence\n", encoding="utf-8")
        with self.assertRaises(worklog.WorklogError) as caught:
            worklog.task_context(self.paths, self.config, "api", "s1")
        self.assertIn("2026/03/10/fix-login.md", str(caught.exception))
        self.assertIsNotNone(caught.exception.__cause__)

    def test_invalid_seen_count_is_treated_as_zero(self) -> None:
        add_events(self.paths, "api", api_session())
        state_file = self.paths.session_state_file("s1")
        state_file.parent.mkdir(parents=True, exist_ok=True)
        for raw in ('"2"', "-1", "4", "true", "1.5"):
            state_file.write_text('{"worklog_events_seen": %s}' % raw, encoding="utf-8")
            context = worklog.task_context(self.paths, self.config, "api", "s1")
            self.assertEqual([e["kind"] for e in context["events_since"]],
                             ["user_prompt", "tool_result", "assistant_text"], raw)


class WriteTaskTests(WorklogCase):
    def setUp(self) -> None:
        super().setUp()
        add_events(self.paths, "api", api_session())
        self.day_folder = self.base / "worklog" / "2026" / "03" / "10"

    def write(self, slug: str = "fix-login", text: str = BODY, now: str = NOW, session_id: str = "s1") -> Path:
        return worklog.write_task(self.paths, self.config, "api", session_id, slug, text, now)

    def test_writes_task_file_and_records_state(self) -> None:
        written = self.write()
        self.assertEqual(written, self.day_folder / "fix-login.md")
        meta, body = parse_frontmatter(written.read_text(encoding="utf-8"))
        self.assertEqual(list(meta), ["project", "sessions", "created", "updated"])
        self.assertEqual((meta["project"], meta["sessions"], meta["created"], meta["updated"]),
                         ("api", ["s1"], NOW, NOW))
        self.assertEqual(body.strip(), BODY.strip())
        state = read_json(self.paths.session_state_file("s1"), {})
        self.assertEqual(state["worklog_task"], "2026/03/10/fix-login.md")
        self.assertEqual(state["worklog_events_seen"], 3)

    def test_second_write_with_other_slug_updates_same_file(self) -> None:
        first = self.write()
        second = self.write(slug="something-else", text=BODY + "\n## Next\n- Ship it\n", now="2026-03-10T16:00:00Z")
        self.assertEqual(second, first)
        self.assertEqual(sorted(p.name for p in self.day_folder.iterdir()), ["fix-login.md"])
        meta, body = parse_frontmatter(first.read_text(encoding="utf-8"))
        self.assertEqual((meta["created"], meta["updated"]), (NOW, "2026-03-10T16:00:00Z"))
        self.assertIn("- Ship it", body)

    def test_lost_state_still_updates_same_file(self) -> None:
        first = self.write()
        self.paths.session_state_file("s1").unlink()
        self.assertEqual(self.write(slug="something-else"), first)
        self.assertEqual(sorted(p.name for p in self.day_folder.iterdir()), ["fix-login.md"])

    def test_next_day_starts_a_new_file(self) -> None:
        first = self.write()
        second = self.write(now="2026-03-11T10:00:00Z")
        self.assertEqual(second, self.base / "worklog" / "2026" / "03" / "11" / "fix-login.md")
        self.assertTrue(first.exists())
        self.assertEqual(read_json(self.paths.session_state_file("s1"), {})["worklog_task"], "2026/03/11/fix-login.md")

    def test_day_folder_uses_configured_zone(self) -> None:
        config = make_worklog_config(self.base, timezone=SAO_PAULO)
        written = worklog.write_task(self.paths, config, "api", "s1", "fix-login", BODY, "2026-03-11T01:30:00Z")
        self.assertEqual(written.parent, self.day_folder)

    def test_day_argument_overrides_the_day_of_now(self) -> None:
        written = worklog.write_task(self.paths, self.config, "api", "s1", "fix-login", BODY, "2026-03-12T09:00:00Z",
                                     day=date(2026, 3, 10))
        self.assertEqual(written, self.day_folder / "fix-login.md")
        self.assertFalse((self.base / "worklog" / "2026" / "03" / "12").exists())
        meta, _ = parse_frontmatter(written.read_text(encoding="utf-8"))
        self.assertEqual(meta["updated"], "2026-03-12T09:00:00Z")
        self.assertEqual(read_json(self.paths.session_state_file("s1"), {})["worklog_task"], "2026/03/10/fix-login.md")

    def test_other_session_never_overwrites(self) -> None:
        first = self.write()
        add_events(self.paths, "api", [make_event(EventKind.USER_PROMPT, "2026-03-10T14:30:00Z",
                                                  session_id="s2", text="Other work")])
        second = self.write(session_id="s2", text="# Other\nStatus: in-progress\n")
        self.assertEqual(second, self.day_folder / "fix-login-s2.md")
        self.assertEqual(parse_frontmatter(first.read_text(encoding="utf-8"))[0]["sessions"], ["s1"])

    def test_secret_is_scrubbed(self) -> None:
        self.config = make_worklog_config(self.base, redact_extra_patterns=(RedactPattern("ticket", r"TKT-\d{6}"),))
        written = self.write(text=BODY + "Ticket TKT-123456 has the details.\n")
        text = written.read_text(encoding="utf-8")
        self.assertNotIn("TKT-123456", text)
        self.assertIn("[REDACTED:ticket]", text)

    def test_slug_escaping_the_day_folder_is_rejected(self) -> None:
        for slug in ("../../outside", "a/b", "..", "_day", ".hidden", "UPPER", "", "x" * 61):
            with self.assertRaises(worklog.WorklogError):
                self.write(slug=slug)
        self.assertFalse((self.base / "outside.md").exists())
        self.assertFalse(self.day_folder.exists())

    def test_symlinked_day_folder_is_rejected(self) -> None:
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        self.day_folder.parent.mkdir(parents=True)
        os.symlink(str(elsewhere), str(self.day_folder))
        with self.assertRaises(ConfinementError):
            self.write()
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_frontmatter_from_the_caller_is_discarded(self) -> None:
        written = self.write(text="---\nproject: evil\nsessions: [zzz]\n---\n\n" + BODY)
        meta, body = parse_frontmatter(written.read_text(encoding="utf-8"))
        self.assertEqual((meta["project"], meta["sessions"]), ("api", ["s1"]))
        self.assertTrue(body.lstrip().startswith("# Fix login timeout"))

    def test_bad_input_is_rejected(self) -> None:
        for text in ("", "   \n", "no heading\n", "---\nproject: evil\n# Never closed\n"):
            with self.assertRaises(worklog.WorklogError):
                self.write(text=text)
        with self.assertRaises(worklog.WorklogError):
            self.write(session_id="../s1")
        with self.assertRaises(worklog.WorklogError):
            worklog.write_task(self.paths, self.config, "../api", "s1", "fix-login", BODY, NOW)
        unconfigured = make_worklog_config(self.base, worklog_root=None)
        with self.assertRaises(worklog.WorklogError):
            worklog.write_task(self.paths, unconfigured, "api", "s1", "fix-login", BODY, NOW)
        self.assertFalse(self.day_folder.exists())

    def test_session_without_captured_events_is_rejected(self) -> None:
        with self.assertRaises(worklog.WorklogError) as caught:
            self.write(session_id="s9")
        self.assertEqual(str(caught.exception), "no captured events for session s9 in project api")
        self.assertFalse(self.day_folder.exists())

    def test_symlinked_day_folder_inside_the_root_is_refused(self) -> None:
        month = self.day_folder.parent
        (month / "09").mkdir(parents=True)
        os.symlink(str(month / "09"), str(self.day_folder))
        with self.assertRaises(worklog.WorklogError):
            self.write()
        self.assertEqual(list((month / "09").iterdir()), [])

    def test_file_where_the_year_folder_should_be_is_refused(self) -> None:
        year = self.day_folder.parent.parent
        year.parent.mkdir(parents=True)
        year.write_text("mine\n", encoding="utf-8")
        with self.assertRaises(worklog.WorklogError):
            self.write()
        self.assertEqual(year.read_text(encoding="utf-8"), "mine\n")

    def test_scan_skips_entries_that_are_not_regular_files(self) -> None:
        outside = self.base / "outside.md"
        outside.write_text("---\nproject: api\nsessions: [s1]\n---\n\n# Elsewhere\n", encoding="utf-8")
        self.day_folder.mkdir(parents=True)
        os.symlink(str(outside), str(self.day_folder / "aaa.md"))
        (self.day_folder / "bbb.md").mkdir()
        self.assertEqual(self.write(), self.day_folder / "fix-login.md")
        self.assertEqual(outside.read_text(encoding="utf-8"), "---\nproject: api\nsessions: [s1]\n---\n\n# Elsewhere\n")
        self.assertTrue((self.day_folder / "aaa.md").is_symlink())


EXPECTED = (
    "ai-memory-lite: this session has 8 new events and its work log task file is out of date. "
    'Run the memory-worklog skill now in the background with arguments "--project api --session s1", '
    "then continue or finish as you were."
)


def tools(count: int, **fields: object) -> list:
    return [make_event(EventKind.TOOL_RESULT, "2026-03-10T14:00:00Z", tool="Bash", tool_ok=True, text="ok", **fields)
            for _ in range(count)]


def reply(**fields: object) -> list:
    return [make_event(EventKind.ASSISTANT_TEXT, "2026-03-10T14:07:00Z", text="Done.", **fields)]


class StopCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = make_worklog_config(Path("/nonexistent"))
        self.now = datetime(2026, 3, 10, 14, 7, 0, tzinfo=timezone.utc)

    def check(self, events: list, state: object = None, now: object = None, config: object = None) -> object:
        return worklog.stop_check(state or {}, events, config or self.config, now or self.now, "api", "s1")

    def test_fires_at_threshold_with_exact_text(self) -> None:
        self.assertEqual(self.check(tools(7) + reply()), EXPECTED)

    def test_does_not_fire_below_threshold(self) -> None:
        self.assertIsNone(self.check(tools(6) + reply()))

    def test_subagent_and_housekeeping_events_do_not_count(self) -> None:
        noise = tools(5, subagent_id="a1") + reply(stop_hook_active=True)
        self.assertIsNone(self.check(tools(6) + noise + reply()))
        self.assertEqual(self.check(tools(7) + noise + reply()), EXPECTED)

    def test_session_markers_do_not_count(self) -> None:
        markers = [make_event(EventKind.SESSION_START, "2026-03-10T13:59:00Z", source="startup"),
                   make_event(EventKind.PRE_COMPACT, "2026-03-10T14:01:00Z", source="auto")]
        self.assertIsNone(self.check(markers + tools(6) + reply()))

    def test_does_not_fire_when_stop_hook_active(self) -> None:
        self.assertIsNone(self.check(tools(20) + reply(stop_hook_active=True)))

    def test_does_not_fire_twice_inside_interval(self) -> None:
        state = {"last_stop_block_ts": "2026-03-10T14:00:00Z"}
        inside = datetime(2026, 3, 10, 14, 19, 59, tzinfo=timezone.utc)
        after = datetime(2026, 3, 10, 14, 20, 0, tzinfo=timezone.utc)
        self.assertIsNone(self.check(tools(7) + reply(), state=state, now=inside))
        self.assertEqual(self.check(tools(7) + reply(), state=state, now=after), EXPECTED)

    def test_counts_only_events_after_stored_count(self) -> None:
        state = {"worklog_events_seen": 10}
        self.assertIsNone(self.check(tools(10) + tools(6) + reply(), state=state))
        self.assertEqual(self.check(tools(10) + tools(7) + reply(), state=state), EXPECTED)

    def test_thresholds_come_from_config(self) -> None:
        config = make_worklog_config(Path("/nonexistent"), worklog_min_new_events=2, worklog_interval_minutes=1)
        state = {"last_stop_block_ts": "2026-03-10T14:06:00Z"}
        self.assertEqual(self.check(tools(1) + reply(), state=state, config=config),
                         EXPECTED.replace("has 8 new", "has 2 new"))

    def test_unconfigured_never_fires(self) -> None:
        config = make_worklog_config(Path("/nonexistent"), worklog_root=None)
        self.assertIsNone(self.check(tools(20) + reply(), config=config))

    def test_malformed_last_block_ts_counts_as_absent(self) -> None:
        for value in ("yesterday", "2026-03-10 14:00:00", 1700000000, ["2026-03-10T14:00:00Z"]):
            with self.subTest(value=value):
                self.assertEqual(self.check(tools(7) + reply(), state={"last_stop_block_ts": value}), EXPECTED)

    def test_invalid_events_seen_counts_as_zero(self) -> None:
        for value in ("10", -1, 9, True, 2.0):
            with self.subTest(value=value):
                self.assertEqual(self.check(tools(7) + reply(), state={"worklog_events_seen": value}), EXPECTED)


class SubagentEditTests(WorklogCase):
    def test_subagent_edits_reach_the_day_file_but_are_not_activity(self) -> None:
        edits = [make_event(EventKind.TOOL_RESULT, "2026-03-10T14:05:00Z", tool="Edit", tool_ok=True,
                            file_path="/w/api/src/sub_%d.py" % index, text="ok", subagent_id="a1")
                 for index in range(20)]
        events = ([make_event(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")]
                  + edits + reply())
        add_events(self.paths, "api", events)
        written = worklog.write_day_file(self.paths, self.config, date(2026, 3, 10))
        text = written.read_text(encoding="utf-8")
        self.assertIn("  - src/sub_0.py\n", text)
        self.assertIn("  - src/sub_19.py\n", text)
        now = datetime(2026, 3, 10, 14, 7, 0, tzinfo=timezone.utc)
        self.assertIsNone(worklog.stop_check({}, events, self.config, now, "api", "s1"))
        self.assertEqual(worklog.stop_check({}, events + tools(5) + reply(), self.config, now, "api", "s1"), EXPECTED)
