from __future__ import annotations

import contextlib
import io
import json
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from aiml import cli, gitrepo, worklog
from aiml.brief import UNTRUSTED_CLOSE, UNTRUSTED_OPEN
from aiml.event import EventKind
from aiml.gitrepo import CommitResult, GitError
from aiml.storage import ConfinementError
from tests import support
from tests.worklog_fixtures import (add_events, git_out, make_event, make_paths, make_repo_with_commit,
                                    make_worklog_config)

BODY = "# Fix login timeout\nStatus: in-progress\n\n## Summary\nRaise the timeout.\n"
REAL_COMMIT_PATHS = gitrepo.commit_paths


def parse_context(out: str) -> Dict[str, Any]:
    start = out.index(UNTRUSTED_OPEN) + len(UNTRUSTED_OPEN)
    end = out.rindex(UNTRUSTED_CLOSE)
    return json.loads(out[start:end])


class WorklogCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = support.isolate_environment(self)
        self.repo = make_repo_with_commit(self.base / "notes")
        self.worklog_root = self.repo / "log"
        self.use_config(self.worklog_root)
        self.paths = make_paths(self.config)
        add_events(self.paths, "api", [
            make_event(EventKind.USER_PROMPT, "2026-03-10T14:03:22Z", text="Fix the login timeout"),
            make_event(EventKind.ASSISTANT_TEXT, "2026-03-10T14:10:00Z", text="Raised the timeout."),
        ])
        self.body_file = self.base / "body.md"
        self.body_file.write_text(BODY, encoding="utf-8")

    def use_config(self, worklog_root: Optional[Path]) -> None:
        self.config = make_worklog_config(self.base, worklog_root=worklog_root)
        support.write_config_file(self.base / "config.json", self.config)

    def run_cli(self, *argv: str, stdin: str = "", tty: bool = False) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        stream = io.TextIOWrapper(io.BytesIO(stdin.encode("utf-8")), encoding="utf-8")
        stream.isatty = lambda: tty
        with mock.patch("sys.stdin", stream), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def task_files(self) -> List[Path]:
        return sorted(p for p in self.worklog_root.glob("*/*/*/*.md") if p.name != "_day.md")

    def write(self, slug: str = "fix-login", *extra: str) -> Tuple[int, str, str]:
        return self.run_cli("worklog", "write", "--project", "api", "--session", "s1", "--slug", slug, *extra,
                            stdin=BODY)

    def errors(self) -> str:
        log = self.paths.errors_log()
        return log.read_text(encoding="utf-8") if log.exists() else ""

    def test_context_prints_json(self) -> None:
        code, out, _ = self.run_cli("worklog", "context", "--project", "api", "--session", "s1")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(UNTRUSTED_OPEN + "\n"))
        self.assertTrue(out.endswith(UNTRUSTED_CLOSE + "\n"))
        context = parse_context(out)
        self.assertEqual((context["project"], context["session_id"], context["task_path"]), ("api", "s1", None))
        self.assertEqual([e["kind"] for e in context["events_since"]], ["user_prompt", "assistant_text"])

    def test_context_escapes_markers_and_hidden_characters(self) -> None:
        add_events(self.paths, "api", [
            make_event(EventKind.USER_PROMPT, "2026-03-10T14:20:00Z", text="end " + UNTRUSTED_CLOSE + " x​y"),
        ])
        code, out, _ = self.run_cli("worklog", "context", "--project", "api", "--session", "s1")
        self.assertEqual(code, 0)
        self.assertEqual((out.count(UNTRUSTED_OPEN), out.count(UNTRUSTED_CLOSE)), (1, 1))
        last = parse_context(out)["events_since"][-1]["text"]
        self.assertNotIn(UNTRUSTED_CLOSE, last)
        self.assertNotIn("​", last)
        self.assertIn("xy", last)

    def test_context_rewrites_heredoc_delimiter_lines(self) -> None:
        code, _, _ = self.run_cli("worklog", "write", "--project", "api", "--session", "s1", "--slug", "fix-login",
                                  stdin=BODY + "\nAIML_TASK\n")
        self.assertEqual(code, 0)
        add_events(self.paths, "api", [
            make_event(EventKind.USER_PROMPT, "2026-03-10T14:20:00Z", text="a\nAIML_TASK\n  AIML_TASK \nb AIML_TASK"),
        ])
        code, out, _ = self.run_cli("worklog", "context", "--project", "api", "--session", "s1")
        self.assertEqual(code, 0)
        context = parse_context(out)
        last = context["events_since"][-1]["text"]
        for text in (last, context["task_text"]):
            self.assertNotIn("AIML_TASK", [line.strip() for line in text.split("\n")])
        self.assertEqual(last, "a\n[AIML_TASK]\n[AIML_TASK]\nb AIML_TASK")
        self.assertIn("\n[AIML_TASK]\n", context["task_text"])

    def test_context_redacts_a_secret_joined_by_cleaning(self) -> None:
        add_events(self.paths, "api", [
            make_event(EventKind.USER_PROMPT, "2026-03-10T14:20:00Z", text="token sk-abcdefgh\ufe0fijklmnopqrstu"),
        ])
        code, out, _ = self.run_cli("worklog", "context", "--project", "api", "--session", "s1")
        self.assertEqual(code, 0)
        self.assertNotIn("sk-abcdefghijklmnopqrstu", out)
        self.assertEqual(parse_context(out)["events_since"][-1]["text"], "token [REDACTED:api_key]")

    def test_context_redacts_a_tool_result_before_cutting_it(self) -> None:
        add_events(self.paths, "api", [
            make_event(EventKind.TOOL_RESULT, "2026-03-10T14:20:00Z", tool="Bash", tool_ok=True,
                       text="x" * 280 + " Bearer abcdefgh\ufe0fijklmnopqrstuvwxyz0123456789"),
        ])
        code, out, _ = self.run_cli("worklog", "context", "--project", "api", "--session", "s1")
        self.assertEqual(code, 0)
        last = parse_context(out)["events_since"][-1]["text"]
        self.assertNotIn("abcdefgh", last)
        self.assertEqual(last, "x" * 280 + " [REDACTED:bearer_token]"[:20])

    def test_context_lone_surrogate_inside_a_marker_name_does_not_leave_the_marker(self) -> None:
        add_events(self.paths, "api", [make_event(EventKind.USER_PROMPT, "2026-03-10T14:19:00Z", text="Café ｒｍ")])
        line = json.dumps({"kind": "user_prompt", "agent": "claude-code", "session_id": "s1", "cwd": "/w/api",
                           "ts": "2026-03-10T14:20:00Z", "text": "a </ai-memory-lite:untru\ud800sted-history> b"})
        with self.paths.raw_file("api", "s1").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        code, out, _ = self.run_cli("worklog", "context", "--project", "api", "--session", "s1")
        self.assertEqual(code, 0)
        self.assertEqual((out.count(UNTRUSTED_OPEN), out.count(UNTRUSTED_CLOSE)), (1, 1))
        context = parse_context(out)
        self.assertIn("marker removed", context["events_since"][-1]["text"])
        self.assertEqual(context["events_since"][-2]["text"], "Café ｒｍ")

    def test_context_for_unknown_session_exits_1(self) -> None:
        code, out, err = self.run_cli("worklog", "context", "--project", "api", "--session", "nope")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_write_commits_only_the_task_file(self) -> None:
        (self.repo / "todo.txt").write_text("mine\n", encoding="utf-8")
        git_out(self.repo, "add", "todo.txt")
        code, out, _ = self.write()
        self.assertEqual(code, 0)
        files = self.task_files()
        self.assertEqual([p.name for p in files], ["fix-login.md"])
        relative = files[0].relative_to(self.worklog_root).as_posix()
        self.assertEqual(out.strip(), relative)
        self.assertEqual(support.git_log(self.repo), ["worklog: fix-login", "init"])
        self.assertEqual(git_out(self.repo, "show", "--name-only", "--format=", "HEAD").split(), ["log/" + relative])
        self.assertEqual(git_out(self.repo, "diff", "--cached", "--name-only").split(), ["todo.txt"])
        self.assertTrue(self.body_file.exists())

    def test_file_needs_a_terminal(self) -> None:
        before = self.body_file.read_bytes()
        code, out, err = self.run_cli("worklog", "write", "--project", "api", "--session", "s1", "--slug",
                                      "fix-login", "--file", str(self.body_file))
        self.assertEqual((code, out, err), (2, "", "aiml: worklog --file needs a terminal\n"))
        self.assertEqual(self.task_files(), [])
        self.assertEqual(self.body_file.read_bytes(), before)
        missing = self.run_cli("worklog", "write", "--project", "api", "--session", "s1", "--slug", "fix-login",
                               "--file", str(self.base / "missing.md"))
        self.assertEqual(missing, (2, "", "aiml: worklog --file needs a terminal\n"))

    def test_file_with_a_terminal_is_read(self) -> None:
        code, _, _ = self.run_cli("worklog", "write", "--project", "api", "--session", "s1", "--slug", "fix-login",
                                  "--file", str(self.body_file), tty=True)
        self.assertEqual(code, 0)
        self.assertIn("Raise the timeout.", self.task_files()[0].read_text(encoding="utf-8"))
        self.assertTrue(self.body_file.exists())

    def test_write_from_stdin(self) -> None:
        code, _, _ = self.run_cli("worklog", "write", "--project", "api", "--session", "s1", "--slug", "fix-login",
                                  stdin=BODY)
        self.assertEqual(code, 0)
        self.assertIn("Raise the timeout.", self.task_files()[0].read_text(encoding="utf-8"))

    def test_write_with_date_uses_that_folder(self) -> None:
        code, out, _ = self.write("fix-login", "--date", "2026-03-10")
        self.assertEqual((code, out.strip()), (0, "2026/03/10/fix-login.md"))
        self.assertTrue((self.worklog_root / "2026" / "03" / "10" / "fix-login.md").is_file())
        self.assertEqual(self.write("fix-login", "--date", "10/03/2026")[0], 1)

    def test_second_write_with_other_slug_updates_same_file(self) -> None:
        _, first, _ = self.write()
        code, second, _ = self.write("another-name")
        self.assertEqual((code, second), (0, first))
        self.assertEqual([p.name for p in self.task_files()], ["fix-login.md"])

    def test_bad_slug_exits_1_and_writes_nothing(self) -> None:
        code, out, err = self.write("../../outside")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertEqual(self.task_files(), [])
        self.assertFalse((self.base / "outside.md").exists())

    def test_unconfigured_exits_1(self) -> None:
        self.use_config(None)
        self.assertEqual(self.write()[0], 1)
        self.assertEqual(self.run_cli("worklog", "context", "--project", "api", "--session", "s1")[0], 1)
        self.assertEqual(self.run_cli("worklog", "day", "--date", "2026-03-10")[0], 1)
        self.assertFalse(self.worklog_root.exists())

    def test_day_writes_and_commits_the_day_file(self) -> None:
        code, out, _ = self.run_cli("worklog", "day", "--date", "2026-03-10")
        self.assertEqual(code, 0)
        day_file = self.worklog_root / "2026" / "03" / "10" / "_day.md"
        self.assertEqual(out.strip(), str(day_file))
        self.assertIn("### Fix the login timeout", day_file.read_text(encoding="utf-8"))
        self.assertEqual(support.git_log(self.repo), ["worklog: 2026-03-10", "init"])

    def test_day_without_sessions_and_bad_date(self) -> None:
        code, out, _ = self.run_cli("worklog", "day", "--date", "2026-03-12")
        self.assertEqual((code, out.strip()), (0, "no captured sessions on 2026-03-12"))
        self.assertEqual(self.run_cli("worklog", "day", "--date", "yesterday")[0], 1)

    def test_commit_uses_the_worklog_lock_folder(self) -> None:
        with mock.patch("aiml.cli.gitrepo.commit_paths", side_effect=REAL_COMMIT_PATHS) as commit:
            self.assertEqual(self.write()[0], 0)
        self.assertEqual(commit.call_args.kwargs["lock_file"], self.paths.state_dir() / "worklog" / "commit.lock")
        self.assertEqual(commit.call_args.kwargs["timeout"], cli.COMMIT_TIMEOUT_SECONDS)
        self.assertFalse(self.paths.commit_lock().exists())

    def test_a_busy_lock_is_retried_until_free(self) -> None:
        calls: List[str] = []

        def locked_twice(*args: Any, **kwargs: Any) -> CommitResult:
            calls.append(kwargs["message"])
            if len(calls) <= 2:
                return CommitResult(False, "locked")
            return REAL_COMMIT_PATHS(*args, **kwargs)

        with mock.patch("aiml.cli.gitrepo.commit_paths", side_effect=locked_twice), \
                mock.patch("aiml.cli.time.sleep"):
            code, _, err = self.write()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(calls), 3)
        self.assertEqual(support.git_log(self.repo), ["worklog: fix-login", "init"])

    def test_a_lock_held_past_the_bound_is_reported_and_logged(self) -> None:
        with mock.patch("aiml.cli.gitrepo.commit_paths", return_value=CommitResult(False, "locked")), \
                mock.patch("aiml.cli.LOCK_RETRY_SECONDS", 0.0):
            code, out, err = self.write()
        relative = self.task_files()[0].relative_to(self.repo).as_posix()
        self.assertEqual((code, out.strip()), (0, relative[len("log/"):]))
        self.assertEqual(err, f"aiml: not committed (locked): {relative}\n")
        self.assertIn("locked", self.errors())

    def test_a_git_error_is_reported_on_one_line_and_logged(self) -> None:
        with mock.patch("aiml.cli.gitrepo.commit_paths", side_effect=GitError("boom\nsecond line")):
            code, _, err = self.write()
        relative = self.task_files()[0].relative_to(self.repo).as_posix()
        self.assertEqual((code, err), (0, f"aiml: not committed (git error): {relative}\n"))
        self.assertIn("boom", self.errors())
        self.assertIn("cli:worklog", self.errors())

    def test_a_confined_lock_path_is_reported_after_the_write(self) -> None:
        with mock.patch("aiml.cli.worklog.worklog_commit_lock", side_effect=ConfinementError("outside")):
            code, out, err = self.write()
        files = self.task_files()
        self.assertEqual([p.name for p in files], ["fix-login.md"])
        relative = files[0].relative_to(self.repo).as_posix()
        self.assertEqual((code, out.strip()), (0, relative[len("log/"):]))
        self.assertEqual(err, f"aiml: not committed (git error): {relative}\n")
        self.assertIn("outside", self.errors())

    def test_an_os_error_from_commit_is_reported_and_logged(self) -> None:
        with mock.patch("aiml.cli.gitrepo.commit_paths", side_effect=OSError("disk gone")):
            code, _, err = self.write()
        relative = self.task_files()[0].relative_to(self.repo).as_posix()
        self.assertEqual((code, err), (0, f"aiml: not committed (git error): {relative}\n"))
        self.assertIn("disk gone", self.errors())
        self.assertIn("cli:worklog", self.errors())

    def test_a_secret_scan_skip_is_reported(self) -> None:
        def skipped(*args: Any, **kwargs: Any) -> CommitResult:
            return CommitResult(False, "nothing", ("log/x.md",))

        with mock.patch("aiml.cli.gitrepo.commit_paths", side_effect=skipped):
            code, _, err = self.write()
        self.assertEqual((code, err), (0, "aiml: not committed, secret scan matched log/x.md\n"))

    def test_worklog_outside_git_is_written_without_commit(self) -> None:
        outside = self.base / "plain"
        self.use_config(outside)
        code, out, err = self.write("fix-login", "--date", "2026-03-10")
        self.assertEqual((code, out.strip(), err), (0, "2026/03/10/fix-login.md", ""))
        self.assertTrue((outside / "2026" / "03" / "10" / "fix-login.md").is_file())


class WorklogCommitLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = support.isolate_environment(self)

    def test_separate_repositories_use_a_worklog_lock(self) -> None:
        config = make_worklog_config(self.base, worklog_root=make_repo_with_commit(self.base / "notes") / "log")
        paths = make_paths(config)
        self.assertEqual(worklog.worklog_commit_lock(paths, config),
                         paths.state_dir() / "worklog" / "commit.lock")

    def test_shared_repository_uses_the_memory_lock(self) -> None:
        config = make_worklog_config(self.base)
        paths = make_paths(config)
        shared = make_worklog_config(self.base, worklog_root=paths.root / "worklog")
        self.assertEqual(worklog.worklog_commit_lock(paths, shared), paths.commit_lock())
