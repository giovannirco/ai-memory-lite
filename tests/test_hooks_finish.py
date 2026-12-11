from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any, List, Sequence
from unittest import mock

from aiml import gitrepo, health, hooks
from aiml.event import Event, EventKind
from aiml.gitrepo import SCAN_MAX_BYTES, CommitResult, GitError
from aiml.hooks import finish_event, handle_event
from aiml.redact import Redactor
from aiml.storage import update_json, write_atomic
from tests.builders import SID, MemoryCase, ev, git_commit_count, git_last_message, git_tracked


def git_staged(root: Path) -> List[str]:
    done = subprocess.run(["git", "-C", str(root), "diff", "--cached", "--name-only"], capture_output=True,
                          text=True, check=True)
    return done.stdout.splitlines()


class FinishEventTests(MemoryCase):
    def setUp(self) -> None:
        super().setUp()
        self.init_memory_git()

    def run_event(self, kind: EventKind, ts: str, finish: bool = True, session_id: str = SID, budget: float = 10.0,
                  **fields: Any) -> Event:
        event = ev(kind, ts, session_id=session_id, cwd=str(self.repo), **fields)
        handle_event(event, self.config)
        if finish:
            finish_event(event, self.config, budget)
        return event

    def state(self) -> Any:
        return json.loads(self.paths.session_state_file(SID).read_text(encoding="utf-8"))

    def test_session_end_commits_pages_and_handoffs_only(self) -> None:
        self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="fix the login timeout")
        self.assertEqual(git_commit_count(self.root), 0)
        self.run_event(EventKind.SESSION_END, "2026-12-10T14:02:00Z", source="logout")
        self.assertEqual(git_commit_count(self.root), 1)
        self.assertEqual(git_last_message(self.root), "capture(api): session sess-000")
        self.assertEqual(git_tracked(self.root), ["projects/api/_meta.md",
                                                  "projects/api/handoffs/open/auto-sess-0001.md",
                                                  "projects/api/sessions/2026-12-10-sess-000.md"])

    def test_project_meta_is_committed_with_the_first_capture(self) -> None:
        self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
        self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="first")
        self.assertIn("projects/api/_meta.md", git_tracked(self.root))
        self.assertEqual(git_commit_count(self.root), 1)

    def test_stop_commits_at_most_once_per_interval(self) -> None:
        self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
        self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:04:00Z", text="first")
        self.assertEqual(git_commit_count(self.root), 1)
        self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:13:59Z", text="second")
        self.assertEqual(git_commit_count(self.root), 1)
        self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:14:00Z", text="third")
        self.assertEqual(git_commit_count(self.root), 2)
        self.assertEqual(self.state()["last_commit_ts"], "2026-12-10T14:14:00Z")

    def test_first_stop_commits_even_right_after_session_start(self) -> None:
        self.run_event(EventKind.SESSION_START, "2026-12-10T14:00:00Z", source="startup")
        self.assertNotIn("last_commit_ts", self.state())
        self.assertEqual(git_tracked(self.root), ["projects/api/_meta.md"])
        self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:00:10Z", text="one")
        self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:00:20Z", text="first")
        self.assertEqual(git_commit_count(self.root), 2)
        self.assertEqual(self.state()["last_commit_ts"], "2026-12-10T14:00:20Z")

    def test_session_start_commits_leftovers(self) -> None:
        self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", finish=False, text="one")
        self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", finish=False, text="left uncommitted")
        self.run_event(EventKind.SESSION_START, "2026-12-10T16:00:00Z", session_id="sess-0002", source="startup")
        self.assertEqual(git_commit_count(self.root), 1)

    def test_prompts_and_tools_never_commit(self) -> None:
        with mock.patch("aiml.hooks.gitrepo.commit_paths") as commit:
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", tool="Bash", tool_ok=True)
            self.run_event(EventKind.PRE_COMPACT, "2026-12-10T14:03:00Z", source="auto")
            commit.assert_not_called()

    def test_commit_call_is_narrow(self) -> None:
        done = CommitResult(committed=True, reason="committed")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=done) as commit:
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.SESSION_END, "2026-12-10T14:02:00Z", source="logout")
        kwargs = commit.call_args.kwargs
        self.assertEqual(kwargs["repo_root"], self.root)
        self.assertEqual(kwargs["pathspecs"], [self.root / "projects" / "api" / "sessions",
                                               self.root / "projects" / "api" / "handoffs",
                                               self.root / "projects" / "api" / "_meta.md"])
        self.assertEqual(kwargs["message"], "capture(api): session sess-000")
        self.assertEqual(kwargs["lock_file"], self.paths.commit_lock())
        self.assertEqual(kwargs["sign"], False)

    def test_commit_gets_the_time_left_minus_the_stop_margin(self) -> None:
        done = CommitResult(committed=True, reason="committed")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=done) as commit:
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.SESSION_END, "2026-12-10T14:02:00Z", budget=2.0, source="logout")
        timeout = commit.call_args.kwargs["timeout"]
        self.assertGreater(timeout, 1.0)
        self.assertLessEqual(timeout, 1.3)

    def test_commit_is_skipped_when_too_little_time_is_left(self) -> None:
        with mock.patch("aiml.hooks.gitrepo.commit_paths") as commit:
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", budget=0.99, text="reply")
            self.run_event(EventKind.SESSION_END, "2026-12-10T14:03:00Z", budget=0.0, source="logout")
            commit.assert_not_called()
        self.assertNotIn("last_commit_ts", self.state())
        self.assertEqual(health.read_new_errors(self.paths), 0)
        self.run_event(EventKind.SESSION_START, "2026-12-10T16:00:00Z", session_id="sess-0002", source="startup")
        self.assertEqual(git_commit_count(self.root), 1)

    def test_state_keys_of_other_writers_survive_the_commit(self) -> None:
        self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
        update_json(self.paths.session_state_file(SID), {"worklog_events_seen": 4})
        self.run_event(EventKind.SESSION_END, "2026-12-10T14:02:00Z", source="logout")
        self.assertEqual((self.state()["worklog_events_seen"], self.state()["last_commit_ts"]),
                         (4, "2026-12-10T14:02:00Z"))

    def test_locked_commit_is_retried_by_the_next_hook(self) -> None:
        busy = CommitResult(committed=False, reason="locked")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=busy):
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="reply")
        self.assertNotIn("last_commit_ts", self.state())
        self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:03:00Z", text="again")
        self.assertEqual(git_commit_count(self.root), 1)

    def test_skipped_files_are_logged(self) -> None:
        partial = CommitResult(committed=True, reason="committed", skipped_files=("projects/api/sessions/x.md",))
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=partial):
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.SESSION_END, "2026-12-10T14:02:00Z", source="logout")
        self.assertEqual(health.read_new_errors(self.paths), 1)
        logged = self.paths.errors_log().read_text(encoding="utf-8")
        self.assertIn("left out of the commit by the pre-commit checks", logged)
        self.assertNotIn("redaction scan", logged)
        self.assertIn("projects/api/sessions/x.md", logged)

    def test_no_git_repo_is_not_an_error(self) -> None:
        (self.root / ".git").rename(self.tmp / "parked-git")
        self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
        self.run_event(EventKind.SESSION_END, "2026-12-10T14:02:00Z", source="logout")
        self.assertEqual(health.read_new_errors(self.paths), 0)
        self.assertTrue((self.root / "projects" / "api" / "sessions" / "2026-12-10-sess-000.md").is_file())

    def test_session_that_was_never_captured_commits_nothing(self) -> None:
        with mock.patch("aiml.hooks.gitrepo.commit_paths") as commit:
            finish_event(ev(EventKind.SESSION_END, session_id="never-seen", cwd=str(self.tmp)), self.config, 10.0)
            commit.assert_not_called()

    def test_a_git_error_is_logged_and_the_extra_step_still_runs(self) -> None:
        with mock.patch("aiml.hooks.gitrepo.commit_paths", side_effect=GitError("git commit failed: boom")), \
                mock.patch("aiml.hooks._finish_extra") as extra:
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.SESSION_END, "2026-12-10T14:02:00Z", source="logout")
        self.assertNotIn("last_commit_ts", self.state())
        self.assertEqual(health.read_new_errors(self.paths), 1)
        self.assertIn("boom", self.paths.errors_log().read_text(encoding="utf-8"))
        self.assertEqual(extra.call_count, 2)

    def test_extra_step_runs_with_the_same_deadline_when_no_commit_is_due(self) -> None:
        with mock.patch("aiml.hooks._finish_extra") as extra:
            before = time.monotonic()
            event = self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", budget=1.5, text="one")
            after = time.monotonic()
        args = extra.call_args.args
        self.assertEqual(args[0], event)
        self.assertEqual(args[1]["project_key"], "api")
        self.assertEqual((args[2], args[3].root), (self.config, self.paths.root))
        self.assertGreaterEqual(args[4], before + 1.5)
        self.assertLessEqual(args[4], after + 1.5)

    def test_a_session_excluded_by_its_marker_commits_nothing(self) -> None:
        excluded = self.make_repo("private", marker={"capture": False})
        with mock.patch("aiml.hooks.gitrepo.commit_paths") as commit:
            event = ev(EventKind.SESSION_END, "2026-12-10T14:02:00Z", session_id="sess-0009", cwd=str(excluded),
                       source="logout")
            handle_event(event, self.config)
            finish_event(event, self.config, 10.0)
            commit.assert_not_called()

    def test_a_timed_out_commit_leaves_nothing_staged_and_the_next_hook_commits(self) -> None:
        real_run_git = gitrepo._run_git
        timed_out: List[bool] = []

        def commit_times_out_once(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            if args[0] == "commit" and not timed_out:
                timed_out.append(True)
                raise gitrepo._GitTimeout("git commit timed out")
            return real_run_git(repo_root, args, timeout, sign)

        with mock.patch("aiml.gitrepo._run_git", commit_times_out_once):
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="reply")
        self.assertEqual(timed_out, [True])
        self.assertNotIn("last_commit_ts", self.state())
        self.assertEqual(git_staged(self.root), [])
        self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:03:00Z", text="again")
        self.assertEqual(git_commit_count(self.root), 1)
        self.assertEqual(git_staged(self.root), [])
        self.assertNotIn("last_commit_ts", self.state())
        self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:04:00Z", text="more")
        self.assertEqual(git_commit_count(self.root), 2)
        self.assertEqual(git_staged(self.root), [])
        self.assertEqual(self.state()["last_commit_ts"], "2026-12-10T14:04:00Z")

    def misses(self) -> Any:
        return json.loads(self.paths.health_file().read_text(encoding="utf-8")).get("commit_misses")

    def test_three_timeouts_in_a_row_log_one_error_and_a_commit_resets_the_count(self) -> None:
        timeout = CommitResult(committed=False, reason="timeout")
        done = CommitResult(committed=True, reason="committed")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=timeout):
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="a")
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:03:00Z", text="b")
            self.assertEqual(health.read_new_errors(self.paths), 0)
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:04:00Z", text="c")
            self.assertEqual(health.read_new_errors(self.paths), 1)
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:05:00Z", text="d")
        self.assertEqual(health.read_new_errors(self.paths), 1)
        self.assertEqual(self.misses(), 4)
        self.assertNotIn("commit_timeouts", self.state())
        self.assertIn("the capture commit has not run 3 times in a row",
                      self.paths.errors_log().read_text(encoding="utf-8"))
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=done):
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:06:00Z", text="e")
        self.assertEqual(self.misses(), 0)

    def test_skips_and_timeouts_of_different_sessions_add_up_and_nothing_resets(self) -> None:
        timeout = CommitResult(committed=False, reason="timeout")
        nothing = CommitResult(committed=False, reason="nothing")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=timeout):
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="a")
        self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:03:00Z", session_id="sess-0002", text="two")
        self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:04:00Z", session_id="sess-0002", budget=1.0,
                       text="b")
        self.assertEqual((self.misses(), health.read_new_errors(self.paths)), (2, 0))
        self.run_event(EventKind.SESSION_END, "2026-12-10T14:05:00Z", budget=0.5, source="logout")
        self.assertEqual((self.misses(), health.read_new_errors(self.paths)), (3, 1))
        self.assertIn("the capture commit has not run 3 times in a row",
                      self.paths.errors_log().read_text(encoding="utf-8"))
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=nothing):
            self.run_event(EventKind.SESSION_END, "2026-12-10T14:06:00Z", session_id="sess-0002", source="logout")
        self.assertEqual(self.misses(), 0)

    def test_a_partial_commit_keeps_the_next_stop_due(self) -> None:
        partial = CommitResult(committed=True, reason="partial")
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=partial) as commit:
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="a")
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:03:00Z", text="b")
        self.assertEqual(commit.call_count, 2)
        self.assertNotIn("last_commit_ts", self.state())

    def test_a_malformed_last_commit_ts_is_treated_as_absent(self) -> None:
        self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
        update_json(self.paths.session_state_file(SID), {"last_commit_ts": "not a time"})
        self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="reply")
        self.assertEqual(git_commit_count(self.root), 1)
        self.assertEqual(self.state()["last_commit_ts"], "2026-12-10T14:02:00Z")

    def test_a_damaged_health_file_leaves_the_commit_bookkeeping_alone(self) -> None:
        self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
        self.paths.health_file().write_text("{not json", encoding="utf-8")
        with mock.patch("aiml.hooks._finish_extra") as extra:
            self.run_event(EventKind.SESSION_END, "2026-12-10T14:02:00Z", source="logout")
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:30:00Z", budget=0.5, text="late")
        self.assertEqual(self.state()["last_commit_ts"], "2026-12-10T14:02:00Z")
        self.assertEqual(git_commit_count(self.root), 1)
        self.assertEqual(extra.call_count, 2)

    def test_a_malformed_miss_count_is_treated_as_zero(self) -> None:
        timeout = CommitResult(committed=False, reason="timeout")
        self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
        update_json(self.paths.health_file(), {"commit_misses": "many"})
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=timeout):
            self.run_event(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="a")
        self.assertEqual(self.misses(), 1)

    def test_files_unstaged_after_a_write_left_running_are_logged_once(self) -> None:
        done = CommitResult(committed=True, reason="committed", unstaged_files=("projects/api/sessions/x.md",))
        with mock.patch("aiml.hooks.gitrepo.commit_paths", return_value=done):
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.SESSION_END, "2026-12-10T14:02:00Z", source="logout")
        self.assertEqual(health.read_new_errors(self.paths), 1)
        logged = self.paths.errors_log().read_text(encoding="utf-8")
        self.assertIn("recovered after a git write left running: projects/api/sessions/x.md", logged)
        self.assertIn("projects/api/sessions/x.md", logged)

    def test_a_commit_budget_below_the_floor_is_skipped_silently(self) -> None:
        with mock.patch("aiml.hooks.gitrepo.commit_paths") as commit:
            self.run_event(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="one")
            self.run_event(EventKind.SESSION_END, "2026-12-10T14:02:00Z", budget=1.29, source="logout")
            commit.assert_not_called()
        self.assertEqual(health.read_new_errors(self.paths), 0)

    def test_a_near_cap_page_commits_at_the_budget_floor(self) -> None:
        self.assertEqual(hooks.COMMIT_MIN_SECONDS, 0.6)
        words = ["login", "timeout", "session", "handoff", "commit", "page", "retry", "budget", "scan", "index"]
        text = " ".join(words[index % len(words)] + str(index % 97) for index in range(40000))
        page = self.paths.sessions_dir("api") / "2026-12-10-near-cap.md"
        write_atomic(page, text[:SCAN_MAX_BYTES - 100])
        real_monotonic = time.monotonic
        skew = [0.0]
        charged: List[int] = []

        class SizeChargingRedactor(Redactor):
            def find(self, text: str) -> list:
                charged.append(len(text))
                skew[0] += len(text) * 0.2 / SCAN_MAX_BYTES
                return []

        with mock.patch.object(time, "monotonic", lambda: real_monotonic() + skew[0]):
            result = gitrepo.commit_paths(repo_root=self.root, pathspecs=[self.paths.sessions_dir("api")],
                                          message="capture(api): session near-cap",
                                          lock_file=self.paths.commit_lock(), redactor=SizeChargingRedactor(),
                                          timeout=hooks.COMMIT_MIN_SECONDS)
        self.assertEqual(charged, [SCAN_MAX_BYTES - 100])
        self.assertEqual(result.reason, "committed")
        self.assertIn("projects/api/sessions/2026-12-10-near-cap.md", git_tracked(self.root))
