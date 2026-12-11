from __future__ import annotations

import json
import os
import time
import unittest
from datetime import date
from pathlib import Path
from typing import Any, List, Tuple
from unittest import mock

from aiml import hooks, worklog
from aiml.event import Event, EventKind
from aiml.gitrepo import CommitResult, GitError
from aiml.health import read_new_errors, status_report
from aiml.identity import MARKER_FILENAME
from aiml.storage import read_json, update_json
from tests import support
from tests.worklog_fixtures import git_out, make_event, make_paths, make_repo_with_commit, make_worklog_config

REMOTE_WARNING = ("ai-memory-lite: the work log repository has a git remote. "
                  "Pushing it would send prompt text off this machine.")
MISSES_LINE = "the work log commit has not run 3 times in a row"


def block_text(count: int) -> str:
    return (
        "ai-memory-lite: this session has %d new events and its work log task file is out of date. "
        'Run the memory-worklog skill now in the background with arguments "--project api --session s1", '
        "then continue or finish as you were." % count
    )


class WorklogHookCase(unittest.TestCase):
    timezone = "UTC"

    def setUp(self) -> None:
        self.base = support.isolate_environment(self)
        self.repo = make_repo_with_commit(self.base / "notes")
        self.config = make_worklog_config(self.base, timezone=self.timezone, worklog_root=self.repo / "log")
        self.paths = make_paths(self.config)
        self.cwd = {"api": self.project("api"), "web": self.project("web")}
        self.day_file = self.repo / "log" / "2026" / "03" / "10" / "_day.md"

    def project(self, name: str) -> str:
        folder = self.base / "work" / name
        (folder / ".git").mkdir(parents=True)
        (folder / MARKER_FILENAME).write_text(json.dumps({"project": name, "capture": True}), encoding="utf-8")
        return str(folder)

    def event(self, kind: EventKind, ts: str, project: str = "api", session_id: str = "s1", **fields: Any) -> Event:
        return make_event(kind, ts, session_id=session_id, cwd=self.cwd[project], **fields)

    def send(self, kind: EventKind, ts: str, project: str = "api", session_id: str = "s1", finish: bool = False,
             **fields: Any) -> hooks.HookResult:
        event = self.event(kind, ts, project, session_id, **fields)
        result = hooks.handle_event(event, self.config)
        if finish:
            hooks.finish_event(event, self.config, 2.0)
        return result

    def tools(self, count: int, ts: str) -> None:
        for _ in range(count):
            self.send(EventKind.TOOL_RESULT, ts, tool="Bash", tool_ok=True, text="ok")

    def state(self, session_id: str = "s1") -> Any:
        return read_json(self.paths.session_state_file(session_id), {})


class DayFileHookTests(WorklogHookCase):
    def test_reply_rewrites_day_file_with_both_projects(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-10T09:00:00Z", project="web", session_id="s2", finish=True,
                  text="Update the footer")
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", finish=True, text="Fix the login timeout")
        self.assertFalse(self.day_file.exists())
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:10:00Z", finish=True, text="Done.")
        text = self.day_file.read_text(encoding="utf-8")
        self.assertIn("## api\n\n### Fix the login timeout", text)
        self.assertIn("## web\n\n### Update the footer", text)

    def test_session_end_rewrites_day_file(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", finish=True, text="Fix the login timeout")
        self.send(EventKind.SESSION_END, "2026-03-10T14:20:00Z", finish=True, source="other")
        self.assertIn("### Fix the login timeout", self.day_file.read_text(encoding="utf-8"))

    def test_unconfigured_is_a_no_op(self) -> None:
        self.config = make_worklog_config(self.base, worklog_root=None)
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", finish=True, text="Fix the login timeout")
        self.tools(10, "2026-03-10T14:04:00Z")
        result = self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:10:00Z", finish=True, text="Done.")
        self.assertIsNone(result.block_stop_reason)
        self.assertFalse((self.repo / "log").exists())
        self.assertEqual(support.git_log(self.repo), ["init"])
        self.assertNotIn("worklog_last_commit_ts", self.state())
        self.assertEqual(read_new_errors(self.paths), 0)

    def test_worklog_failure_does_not_stop_capture(self) -> None:
        (self.repo / "log").write_text("a file where the folder should be\n", encoding="utf-8")
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", finish=True, text="Fix the login timeout")
        result = self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:10:00Z", finish=True, text="Done.")
        self.assertIsInstance(result, hooks.HookResult)
        self.assertEqual(len(list(self.paths.sessions_dir("api").glob("*.md"))), 1)
        self.assertGreaterEqual(read_new_errors(self.paths), 1)


class LocalDayHookTests(WorklogHookCase):
    timezone = "America/Sao_Paulo"

    def test_day_folder_follows_configured_zone(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-11T02:50:00Z", finish=True, text="Late fix")
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-11T02:51:00Z", finish=True, text="Done.")
        self.assertTrue(self.day_file.exists())
        self.assertFalse((self.repo / "log" / "2026" / "03" / "11").exists())

    def test_turn_crossing_midnight_rebuilds_both_days(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-10T02:50:00Z", text="Late fix")
        self.send(EventKind.TOOL_RESULT, "2026-03-10T02:55:00Z", tool="Edit", tool_ok=True,
                  file_path=self.cwd["api"] + "/src/a.py", text="ok")
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T03:10:00Z", finish=True, text="Done.")
        earlier = (self.repo / "log" / "2026" / "03" / "09" / "_day.md").read_text(encoding="utf-8")
        self.assertIn("### Late fix\n- Session: s1\n- Time: 23:50 to 23:55\n- Files:\n  - src/a.py\n", earlier)
        self.assertIn("### Late fix\n- Session: s1\n- Time: 00:10 to 00:10\n",
                      self.day_file.read_text(encoding="utf-8"))
        self.assertEqual(self.state()["worklog_day"], "2026-03-10")
        self.assertEqual(sorted(subject for subject in support.git_log(self.repo) if subject.startswith("worklog: ")),
                         ["worklog: 2026-03-09", "worklog: 2026-03-10"])


class StopHookTests(WorklogHookCase):
    def first_block(self) -> hooks.HookResult:
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:00:00Z", text="Fix the login timeout")
        self.tools(6, "2026-03-10T14:01:00Z")
        return self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:07:00Z", text="Done.")

    def test_blocks_once_then_waits_for_the_interval(self) -> None:
        self.assertEqual(self.first_block().block_stop_reason, block_text(8))
        state = self.state()
        self.assertEqual(state["last_stop_block_ts"], "2026-03-10T14:07:00Z")
        self.assertEqual(state["project_key"], "api")
        housekeeping = self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:08:00Z", text="Started the work log job.",
                                 stop_hook_active=True)
        self.assertIsNone(housekeeping.block_stop_reason)
        self.tools(8, "2026-03-10T14:09:00Z")
        inside = self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:17:00Z", text="More done.")
        self.assertIsNone(inside.block_stop_reason)
        after = self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:27:00Z", text="Even more done.")
        self.assertEqual(after.block_stop_reason, block_text(18))

    def test_below_threshold_does_not_block(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:00:00Z", text="Fix the login timeout")
        self.assertIsNone(self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:01:00Z", text="Done.").block_stop_reason)

    def test_stop_hook_active_never_blocks(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:00:00Z", text="Fix the login timeout")
        self.tools(20, "2026-03-10T14:01:00Z")
        result = self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:07:00Z", text="Done.", stop_hook_active=True)
        self.assertIsNone(result.block_stop_reason)
        self.assertNotIn("last_stop_block_ts", self.state())

    def test_written_task_file_resets_the_count(self) -> None:
        self.first_block()
        worklog.write_task(self.paths, self.config, "api", "s1", "fix-login", "# Fix login\nStatus: in-progress\n",
                           "2026-03-10T14:08:00Z")
        later = self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:40:00Z", text="Done.")
        self.assertIsNone(later.block_stop_reason)
        self.assertEqual(self.state()["worklog_task"], "2026/03/10/fix-login.md")


class CommitHookTests(WorklogHookCase):
    def worklog_subjects(self) -> List[str]:
        return [subject for subject in support.git_log(self.repo) if subject.startswith("worklog: ")]

    def recorder(self, seen: List[Tuple[str, float]]) -> Any:
        def record(*args: Any, **kwargs: Any) -> CommitResult:
            seen.append((kwargs["message"], kwargs["timeout"]))
            return CommitResult(committed=True, reason="committed")
        return record

    def test_session_end_commits_only_the_day_folder(self) -> None:
        (self.repo / "todo.txt").write_text("mine\n", encoding="utf-8")
        git_out(self.repo, "add", "todo.txt")
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        self.send(EventKind.SESSION_END, "2026-03-10T14:20:00Z", finish=True, source="other")
        self.assertEqual(support.git_log(self.repo), ["worklog: 2026-03-10", "init"])
        self.assertEqual(git_out(self.repo, "show", "--name-only", "--format=", "HEAD").split(),
                         ["log/2026/03/10/_day.md"])
        self.assertEqual(git_out(self.repo, "diff", "--cached", "--name-only").split(), ["todo.txt"])
        self.assertEqual(self.state()["worklog_last_commit_ts"], "2026-03-10T14:20:00Z")

    def test_owner_files_in_the_day_folder_are_left_alone(self) -> None:
        folder = self.repo / "log" / "2026" / "03" / "10"
        folder.mkdir(parents=True)
        (folder / "notes.md").write_text("# My notes\n", encoding="utf-8")
        git_out(self.repo, "add", "log/2026/03/10/notes.md")
        (folder / "notes.md").write_text("# My notes\nUnstaged edit.\n", encoding="utf-8")
        (folder / "draft.md").write_text("---\nproject: api\n---\n\n# Draft\n", encoding="utf-8")
        (self.repo / "plans").mkdir()
        (self.repo / "plans" / "plan.md").write_text(
            "---\nproject: api\nsessions: [s1]\ncreated: x\nupdated: x\n---\n\n# Plan\n", encoding="utf-8")
        os.symlink(str(self.repo / "plans" / "plan.md"), str(folder / "linked.md"))
        staged_before = git_out(self.repo, "diff", "--cached")
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        worklog.write_task(self.paths, self.config, "api", "s1", "fix-login", "# Fix login\n", "2026-03-10T14:05:00Z")
        self.send(EventKind.SESSION_END, "2026-03-10T14:20:00Z", finish=True, source="other")
        self.assertEqual(self.worklog_subjects(), ["worklog: 2026-03-10"])
        self.assertEqual(sorted(git_out(self.repo, "show", "--name-only", "--format=", "HEAD").split()),
                         ["log/2026/03/10/_day.md", "log/2026/03/10/fix-login.md"])
        self.assertEqual(git_out(self.repo, "diff", "--cached"), staged_before)
        self.assertEqual(git_out(self.repo, "status", "--porcelain", "--", "log").splitlines(),
                         ["AM log/2026/03/10/notes.md", "?? log/2026/03/10/draft.md", "?? log/2026/03/10/linked.md"])

    def linked_folder_is_not_committed(self, link: Path, owner_folder: Path) -> None:
        owner_folder.mkdir(parents=True)
        (owner_folder / "secret-plan.txt").write_text("mine\n", encoding="utf-8")
        (owner_folder / "_day.md").write_text("# mine\n", encoding="utf-8")
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(str(self.repo / "src"), str(link))
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        self.send(EventKind.SESSION_END, "2026-03-10T14:20:00Z", finish=True, source="other")
        self.assertEqual(self.worklog_subjects(), [])
        self.assertEqual(git_out(self.repo, "ls-files", "--", "src"), "")
        log = self.paths.errors_log().read_text(encoding="utf-8")
        self.assertIn("is a symlink", log)

    def test_symlinked_day_folder_is_not_committed(self) -> None:
        self.linked_folder_is_not_committed(self.repo / "log" / "2026" / "03" / "10", self.repo / "src")

    def test_symlinked_month_folder_is_not_committed(self) -> None:
        self.linked_folder_is_not_committed(self.repo / "log" / "2026" / "03", self.repo / "src" / "10")

    def test_file_where_yesterdays_month_folder_should_be_does_not_stop_todays_commit(self) -> None:
        (self.repo / "log" / "2026").mkdir(parents=True)
        (self.repo / "log" / "2026" / "02").write_text("mine\n", encoding="utf-8")
        self.send(EventKind.USER_PROMPT, "2026-03-01T14:03:22Z", text="Fix the login timeout")
        self.send(EventKind.SESSION_END, "2026-03-01T14:20:00Z", finish=True, source="other")
        self.assertEqual(self.worklog_subjects(), ["worklog: 2026-03-01"])
        self.assertIn("is not a folder", self.paths.errors_log().read_text(encoding="utf-8"))

    def test_yesterdays_folder_is_committed_too(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-09T23:50:00Z", text="Late fix")
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-09T23:55:00Z", finish=True, text="Done.")
        self.send(EventKind.USER_PROMPT, "2026-03-10T00:10:00Z", text="And one more thing")
        self.send(EventKind.SESSION_END, "2026-03-10T00:20:00Z", finish=True, source="other")
        self.assertEqual(sorted(self.worklog_subjects()), ["worklog: 2026-03-09", "worklog: 2026-03-10"])
        self.assertEqual(git_out(self.repo, "status", "--porcelain", "--", "log"), "")

    def test_failed_yesterday_rebuild_is_tried_once_per_local_day(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-09T23:50:00Z", text="Late fix")
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-09T23:55:00Z", finish=True, text="Done.")
        real_write = worklog.write_day_file
        yesterday_calls: List[date] = []

        def fail_yesterday(paths: Any, config: Any, day: date) -> Any:
            if day == date(2026, 3, 9):
                yesterday_calls.append(day)
                raise worklog.WorklogError("yesterday is broken")
            return real_write(paths, config, day)

        with mock.patch("aiml.hooks.worklog.write_day_file", side_effect=fail_yesterday):
            self.send(EventKind.USER_PROMPT, "2026-03-10T00:10:00Z", text="And one more thing")
            self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T00:15:00Z", finish=True, text="Done again.")
            self.assertEqual(self.state()["worklog_day"], "2026-03-10")
            self.send(EventKind.USER_PROMPT, "2026-03-10T00:40:00Z", text="A last change")
            self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T00:45:00Z", finish=True, text="Done at last.")
        self.assertEqual(yesterday_calls, [date(2026, 3, 9)])
        self.assertIn("- Time: 00:10 to 00:45\n", self.day_file.read_text(encoding="utf-8"))
        self.assertEqual(self.worklog_subjects(), ["worklog: 2026-03-10", "worklog: 2026-03-10", "worklog: 2026-03-09"])
        self.assertEqual(len([line for line in self.paths.errors_log().read_text(encoding="utf-8").splitlines()
                              if "yesterday is broken" in line]), 1)

    def test_reply_commits_work_log_once_per_interval(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:00:00Z", text="Fix the login timeout")
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:04:00Z", finish=True, text="First.")
        self.assertEqual(self.worklog_subjects(), ["worklog: 2026-03-10"])
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:05:00Z", finish=True, text="Go on")
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:13:59Z", finish=True, text="Second.")
        self.assertEqual(len(self.worklog_subjects()), 1)
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:14:00Z", finish=True, text="Third.")
        self.assertEqual(len(self.worklog_subjects()), 2)
        self.assertEqual(self.state()["worklog_last_commit_ts"], "2026-03-10T14:14:00Z")

    def test_worklog_commits_without_a_memory_repository(self) -> None:
        (self.config.memory_root / ".git").rename(self.base / "memory-git-aside")
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        self.send(EventKind.SESSION_END, "2026-03-10T14:20:00Z", finish=True, source="other")
        self.assertEqual(self.worklog_subjects(), ["worklog: 2026-03-10"])

    def test_commits_get_the_remaining_budget(self) -> None:
        seen: List[Tuple[str, float]] = []
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", side_effect=self.recorder(seen)):
            self.send(EventKind.SESSION_END, "2026-03-10T14:20:00Z", finish=True, source="other")
        self.assertEqual([message for message, _ in seen], ["capture(api): session s1", "worklog: 2026-03-10"])
        for _, timeout in seen:
            self.assertGreater(timeout, 0.3)
            self.assertLessEqual(timeout, 1.3)

    def test_no_commit_is_attempted_without_budget(self) -> None:
        seen: List[Tuple[str, float]] = []
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        event = self.event(EventKind.SESSION_END, "2026-03-10T14:20:00Z", source="other")
        hooks.handle_event(event, self.config)
        with mock.patch("aiml.hooks.gitrepo.commit_paths", side_effect=self.recorder(seen)):
            hooks.finish_event(event, self.config, 0.9)
        self.assertEqual(seen, [])
        self.assertNotIn("worklog_last_commit_ts", self.state())

    def test_worklog_commit_is_skipped_when_capture_used_the_budget(self) -> None:
        messages: List[str] = []

        def slow_capture(*args: Any, **kwargs: Any) -> CommitResult:
            messages.append(kwargs["message"])
            time.sleep(0.5)
            return CommitResult(committed=False, reason="timeout")

        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        event = self.event(EventKind.SESSION_END, "2026-03-10T14:20:00Z", source="other")
        hooks.handle_event(event, self.config)
        with mock.patch("aiml.hooks.gitrepo.commit_paths", side_effect=slow_capture):
            hooks.finish_event(event, self.config, 1.5)
        self.assertEqual(messages, ["capture(api): session s1"])
        self.assertEqual(support.git_log(self.repo), ["init"])
        self.assertNotIn("worklog_last_commit_ts", self.state())
        self.send(EventKind.SESSION_START, "2026-03-10T15:00:00Z", session_id="s9", finish=True, source="startup")
        self.assertEqual(self.worklog_subjects(), ["worklog: 2026-03-10"])

    def test_locked_commit_is_retried_by_the_next_hook(self) -> None:
        busy = CommitResult(committed=False, reason="locked")
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=busy):
            self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:04:00Z", finish=True, text="First.")
        self.assertNotIn("worklog_last_commit_ts", self.state())
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:05:00Z", finish=True, text="Second.")
        self.assertEqual(self.worklog_subjects(), ["worklog: 2026-03-10"])


class CommitHealthHookTests(WorklogHookCase):
    def worklog_misses(self) -> Any:
        return read_json(self.paths.health_file(), {}).get("worklog_commit_misses")

    def error_lines(self) -> List[str]:
        log = self.paths.errors_log()
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def finish_session_end(self, ts: str, budget: float) -> None:
        event = self.event(EventKind.SESSION_END, ts, source="other")
        hooks.handle_event(event, self.config)
        hooks.finish_event(event, self.config, budget)

    def test_malformed_last_commit_time_counts_as_absent(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:00:00Z", text="Fix the login timeout")
        update_json(self.paths.session_state_file("s1"), {"worklog_last_commit_ts": "yesterday"})
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:04:00Z", finish=True, text="First.")
        self.assertEqual(support.git_log(self.repo), ["worklog: 2026-03-10", "init"])
        self.assertEqual(self.state()["worklog_last_commit_ts"], "2026-03-10T14:04:00Z")

    def test_commit_uses_the_work_log_lock(self) -> None:
        locks: List[Path] = []

        def record(*args: Any, **kwargs: Any) -> CommitResult:
            locks.append(kwargs["lock_file"])
            return CommitResult(committed=True, reason="committed")

        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", side_effect=record):
            self.send(EventKind.SESSION_END, "2026-03-10T14:20:00Z", finish=True, source="other")
        self.assertEqual(locks, [self.paths.commit_lock(), worklog.worklog_commit_lock(self.paths, self.config)])
        self.assertNotEqual(locks[0], locks[1])

    def test_budget_misses_are_reported_once_at_three(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        for minute in range(4):
            self.finish_session_end("2026-03-10T14:2%d:00Z" % minute, 0.9)
        self.assertEqual(self.worklog_misses(), 4)
        self.assertEqual(len([line for line in self.error_lines() if MISSES_LINE in line]), 1)
        self.assertEqual(support.git_log(self.repo), ["init"])

    def test_timeouts_count_and_locked_neither_counts_nor_resets(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        self.finish_session_end("2026-03-10T14:10:00Z", 2.0)
        timeout = CommitResult(committed=False, reason="timeout")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=timeout):
            self.finish_session_end("2026-03-10T14:20:00Z", 2.0)
            self.finish_session_end("2026-03-10T14:21:00Z", 2.0)
        self.assertEqual(self.worklog_misses(), 2)
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=CommitResult(committed=False, reason="locked")):
            self.finish_session_end("2026-03-10T14:22:00Z", 2.0)
        self.assertEqual(self.worklog_misses(), 2)
        self.finish_session_end("2026-03-10T14:23:00Z", 2.0)
        self.assertEqual(self.worklog_misses(), 0)

    def test_clean_earlier_folder_does_not_reset_todays_misses(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-09T23:50:00Z", text="Late fix")
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-09T23:55:00Z", finish=True, text="Done.")
        self.send(EventKind.USER_PROMPT, "2026-03-10T00:10:00Z", text="And one more thing")
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T00:15:00Z", finish=True, text="Done again.")
        outcomes = {"worklog: 2026-03-09": "nothing", "worklog: 2026-03-10": "timeout"}

        def by_message(*args: Any, **kwargs: Any) -> CommitResult:
            reason = outcomes.get(kwargs["message"], "committed")
            return CommitResult(committed=reason == "committed", reason=reason)

        with mock.patch("aiml.hooks.gitrepo.commit_paths", side_effect=by_message):
            for minute in range(3):
                self.finish_session_end("2026-03-10T00:2%d:00Z" % minute, 2.0)
        self.assertEqual(self.worklog_misses(), 3)
        self.assertEqual(len([line for line in self.error_lines() if MISSES_LINE in line]), 1)

    def test_commit_time_is_stored_only_after_a_folder_commit(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:00:00Z", text="Fix the login timeout")
        event = self.event(EventKind.ASSISTANT_TEXT, "2026-03-10T14:04:00Z", text="First.")
        hooks.handle_event(event, self.config)
        hooks.finish_event(event, self.config, 0.5)
        self.assertFalse(self.day_file.exists())
        self.assertNotIn("worklog_last_commit_ts", self.state())
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-10T14:05:00Z", finish=True, text="Second.")
        self.assertEqual(support.git_log(self.repo), ["worklog: 2026-03-10", "init"])

    def finish_after_midnight(self, target: str, side_effect: Any) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-09T23:50:00Z", text="Late fix")
        self.send(EventKind.ASSISTANT_TEXT, "2026-03-09T23:55:00Z", finish=True, text="Done.")
        self.send(EventKind.USER_PROMPT, "2026-03-10T00:10:00Z", text="And one more thing")
        event = self.event(EventKind.ASSISTANT_TEXT, "2026-03-10T00:15:00Z", text="Done again.")
        hooks.handle_event(event, self.config)
        with mock.patch(target, side_effect=side_effect):
            hooks.finish_event(event, self.config, 2.0)

    def test_unreadable_raw_file_after_midnight_counts_a_miss(self) -> None:
        self.finish_after_midnight("aiml.hooks.capture.read_events", PermissionError("raw file denied"))
        self.assertEqual(self.worklog_misses(), 1)
        self.assertTrue(any(" worklog PermissionError: raw file denied" in line for line in self.error_lines()))
        self.assertEqual(self.state()["worklog_day"], "2026-03-09")

    def test_read_only_state_after_midnight_counts_a_miss(self) -> None:
        real_update = update_json

        def refuse_worklog_day(path: Path, changes: Any) -> Any:
            if "worklog_day" in changes:
                raise PermissionError("state is read-only")
            return real_update(path, changes)

        self.finish_after_midnight("aiml.hooks.update_json", refuse_worklog_day)
        self.assertEqual(self.worklog_misses(), 1)
        self.assertTrue(any(" worklog PermissionError: state is read-only" in line for line in self.error_lines()))

    def test_refresh_skipped_for_budget_counts_a_miss(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-03-10T14:00:00Z", text="Fix the login timeout")
        for minute in range(3):
            self.finish_session_end("2026-03-10T14:2%d:00Z" % minute, 0.5)
        self.assertFalse(self.day_file.exists())
        self.assertEqual(self.worklog_misses(), 3)
        self.assertEqual(len([line for line in self.error_lines() if MISSES_LINE in line]), 1)

    def test_git_error_is_logged_and_the_hook_returns(self) -> None:
        def capture_then_fail(*args: Any, **kwargs: Any) -> CommitResult:
            if kwargs["message"].startswith("worklog: "):
                raise GitError("git commit failed")
            return CommitResult(committed=True, reason="committed")

        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", side_effect=capture_then_fail):
            self.finish_session_end("2026-03-10T14:20:00Z", 2.0)
        self.assertTrue(any(" worklog GitError: git commit failed" in line for line in self.error_lines()))
        self.assertNotIn("worklog_last_commit_ts", self.state())
        self.assertIsNone(self.worklog_misses())

    def test_skipped_and_unstaged_files_are_logged(self) -> None:
        def capture_then_partial(*args: Any, **kwargs: Any) -> CommitResult:
            if kwargs["message"].startswith("worklog: "):
                return CommitResult(committed=True, reason="partial", skipped_files=("log/a.md",),
                                    unstaged_files=("log/b.md",))
            return CommitResult(committed=True, reason="committed")

        self.send(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", side_effect=capture_then_partial):
            self.finish_session_end("2026-03-10T14:20:00Z", 2.0)
        lines = self.error_lines()
        self.assertTrue(any(" worklog RuntimeError: left out of the commit by the pre-commit checks: log/a.md" in line
                            for line in lines))
        self.assertTrue(any(" worklog RuntimeError: recovered after a git write left running: log/b.md" in line
                            for line in lines))
        self.assertNotIn("worklog_last_commit_ts", self.state())
        self.assertEqual(self.worklog_misses(), 0)


class RemoteWarningTests(WorklogHookCase):
    def test_session_start_warns_about_a_worklog_remote(self) -> None:
        git_out(self.repo, "remote", "add", "origin", "https://example.invalid/notes.git")
        result = self.send(EventKind.SESSION_START, "2026-03-10T15:00:00Z", session_id="s9", source="startup")
        self.assertIn(REMOTE_WARNING, result.inject or "")
        self.assertIs(status_report(self.paths, self.config)["worklog_has_remote"], True)

    def test_no_warning_without_a_remote(self) -> None:
        result = self.send(EventKind.SESSION_START, "2026-03-10T15:00:00Z", session_id="s9", source="startup")
        self.assertNotIn(REMOTE_WARNING, result.inject or "")
        self.assertIs(status_report(self.paths, self.config)["worklog_has_remote"], False)
