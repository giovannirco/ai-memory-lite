from __future__ import annotations

import json
import re
import stat
import subprocess
from typing import Any, Dict

from aiml.brief import UNTRUSTED_CLOSE, UNTRUSTED_OPEN
from tests import support
from tests.builders import MemoryCase, git_commit_count, git_tracked

SESSION_A = "aaaaaaaa-0000-4000-8000-000000000001"
SESSION_B = "bbbbbbbb-0000-4000-8000-000000000002"
SESSION_C = "cccccccc-0000-4000-8000-000000000003"
SECRET = "abc123def456ghi789jkl012mno345"


class EndToEndTests(MemoryCase):
    def setUp(self) -> None:
        super().setUp()
        self.init_memory_git()
        self.write_config_file()
        self.open_dir = self.paths.handoffs_open_dir("api")

    def run_raw(self, event: str, stdin_text: str) -> "subprocess.CompletedProcess[str]":
        return support.run_cli(["hook", "--agent", "claude-code", "--event", event], stdin=stdin_text)

    def hook(self, event: str, session_id: str, **fields: Any) -> Dict[str, Any]:
        payload = {"session_id": session_id, "transcript_path": str(self.home / "no-such-transcript.jsonl"),
                   "cwd": str(self.repo), "hook_event_name": event}
        payload.update(fields)
        done = self.run_raw(event, json.dumps(payload))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(done.stdout.splitlines()), 1, done.stdout)
        return json.loads(done.stdout)

    def raw_lines(self, session_id: str) -> int:
        return len(self.paths.raw_file("api", session_id).read_text(encoding="utf-8").splitlines())

    def test_two_sessions(self) -> None:
        self.assertEqual(self.hook("session-start", SESSION_A, source="startup"), {})
        self.assertEqual(self.hook("user-prompt-submit", SESSION_A,
                                   prompt="fix the login timeout, API_TOKEN=" + SECRET), {})
        self.assertEqual(self.hook("post-tool-use", SESSION_A, tool_name="Edit",
                                   tool_input={"file_path": str(self.repo / "src" / "login.py")},
                                   tool_response={"success": True}), {})
        self.assertEqual(self.hook("stop", SESSION_A, stop_hook_active=False,
                                   last_assistant_message="Done. The timeout is now 30 seconds."), {})
        pages = list(self.paths.sessions_dir("api").glob("*-aaaaaaaa.md"))
        self.assertEqual(len(pages), 1)
        self.assertIn("- src/login.py", pages[0].read_text(encoding="utf-8"))
        handoff_file = self.open_dir / ("auto-" + SESSION_A + ".md")
        self.assertTrue(handoff_file.is_file())
        self.assertEqual(git_commit_count(self.root), 2)
        self.assertIn("projects/api/_meta.md", git_tracked(self.root))

        self.assertEqual(self.hook("stop", SESSION_A, stop_hook_active=True, last_assistant_message="Housekeeping."), {})
        self.assertNotIn("Housekeeping.", handoff_file.read_text(encoding="utf-8"))
        self.assertEqual(self.hook("stop", SESSION_A, agent_id="agent-1", agent_type="memory-worklog",
                                   last_assistant_message="Task file written."), {})
        self.assertEqual(self.raw_lines(SESSION_A), 5)

        self.assertEqual(self.hook("session-end", SESSION_A, reason="logout"), {})
        self.assertEqual(git_commit_count(self.root), 3)
        self.assertTrue(all(path.startswith("projects/api/") for path in git_tracked(self.root)))

        self.assertNotIn("## Pending handoff", json.dumps(self.hook("session-start", SESSION_B, source="startup")))
        self.assertTrue(handoff_file.is_file())

        text = handoff_file.read_text(encoding="utf-8")
        handoff_file.write_text(re.sub(r"(?m)^updated: .*$", "updated: 2020-01-01T00:00:00Z", text), encoding="utf-8")

        self.assertNotIn("## Pending handoff", json.dumps(self.hook("session-start", SESSION_A, source="resume")))
        self.assertTrue(handoff_file.is_file())

        envelope = self.hook("session-start", SESSION_B, source="clear")["hookSpecificOutput"]
        context = envelope["additionalContext"]
        self.assertEqual(envelope["hookEventName"], "SessionStart")
        self.assertIn("fix the login timeout", context)
        self.assertIn("Done. The timeout is now 30 seconds.", context)
        self.assertEqual((context.count(UNTRUSTED_OPEN), context.count(UNTRUSTED_CLOSE)), (1, 1))
        self.assertLessEqual(len(context), 9500)
        self.assertFalse(handoff_file.exists())
        self.assertTrue((self.paths.handoffs_claimed_dir("api") / handoff_file.name).is_file())

        self.assertNotIn("## Pending handoff", json.dumps(self.hook("session-start", SESSION_C, source="startup")))
        self.assertTrue((self.paths.handoffs_claimed_dir("api") / handoff_file.name).is_file())

        recap = self.hook("user-prompt-submit", SESSION_A, prompt="reload context")["hookSpecificOutput"]
        self.assertEqual(recap["hookEventName"], "UserPromptSubmit")
        self.assertIn("fix the login timeout", recap["additionalContext"])

        history = subprocess.run(["git", "-C", str(self.root), "log", "-p", "--all"], capture_output=True, text=True,
                                 check=False).stdout
        self.assertNotIn(SECRET, history)
        for path in self.root.rglob("*"):
            if ".git" in path.parts or not path.is_file():
                continue
            self.assertNotIn(SECRET, path.read_text(encoding="utf-8"), str(path))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0, str(path))
        self.assertIn("[REDACTED:", self.paths.raw_file("api", SESSION_A).read_text(encoding="utf-8"))

    def test_failures_print_empty_and_exit_zero(self) -> None:
        for stdin_text in ("not json", "", "[]", json.dumps({"session_id": "../x", "cwd": str(self.repo)})):
            done = self.run_raw("stop", stdin_text)
            self.assertEqual((done.returncode, done.stdout), (0, "{}\n"), stdin_text)
        self.config_file.unlink()
        done = self.run_raw("stop", json.dumps({"session_id": SESSION_A, "cwd": str(self.repo)}))
        self.assertEqual((done.returncode, done.stdout), (0, "{}\n"))

    def test_session_outside_capture_roots_leaves_no_trace(self) -> None:
        outside = self.tmp / "elsewhere"
        (outside / ".git").mkdir(parents=True)
        before = sorted(str(path) for path in self.root.rglob("*") if ".git" not in path.parts)
        done = self.run_raw("user-prompt-submit", json.dumps(
            {"session_id": SESSION_A, "cwd": str(outside), "prompt": "private work"}))
        self.assertEqual((done.returncode, done.stdout), (0, "{}\n"))
        self.assertEqual(sorted(str(path) for path in self.root.rglob("*") if ".git" not in path.parts), before)
