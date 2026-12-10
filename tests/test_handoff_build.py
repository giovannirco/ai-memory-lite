from __future__ import annotations

import unittest

from aiml.event import EventKind
from aiml.handoff import HandoffError, build_auto_handoff, build_manual_handoff
from aiml.redact import Redactor
from tests.builders import ev, prompt, reply, tool

START = ev(EventKind.SESSION_START, "2026-12-10T14:00:00Z", source="startup")
END = ev(EventKind.SESSION_END, "2026-12-10T14:09:00Z", source="logout")
NOTIFICATION = "<task-notification>\n<task-id>abc</task-id>\n<status>completed</status>\n</task-notification>"


class AutoHandoffTests(unittest.TestCase):
    def test_lifecycle_only_session_has_no_handoff(self) -> None:
        self.assertIsNone(build_auto_handoff([START, END], "api"))
        self.assertIsNone(build_auto_handoff([START, reply("hello")], "api"))

    def test_identity_fields(self) -> None:
        handoff = build_auto_handoff([START, prompt("fix the bug"), reply("ok", "2026-12-10T14:04:00Z")], "api")
        self.assertEqual((handoff.id, handoff.kind, handoff.project_key, handoff.session_id, handoff.agent),
                         ("auto-sess-0001", "auto", "api", "sess-0001", "claude-code"))
        self.assertEqual((handoff.created, handoff.updated), ("2026-12-10T14:00:00Z", "2026-12-10T14:04:00Z"))

    def test_single_prompt_turn_checkpoint(self) -> None:
        events = [START, prompt("fix the login timeout"), tool("Edit", file_path="/w/api/src/login.py"),
                  tool("Bash"), reply("Done.")]
        handoff = build_auto_handoff(events, "api")
        self.assertEqual(handoff.summary,
                         "Session focused on: fix the login timeout\n\nLatest assistant response: Done.")
        self.assertEqual(handoff.open_questions, ("Continue from last request: fix the login timeout",))
        self.assertEqual(handoff.next_steps, ("Tools used: Bash, Edit",))
        self.assertEqual(handoff.files_touched, ("src/login.py",))

    def test_two_prompts(self) -> None:
        events = [START, prompt("map the sweep code"), prompt("fix the pinned-page sweep")]
        handoff = build_auto_handoff(events, "api")
        self.assertEqual(handoff.summary, "Started: map the sweep code\n\nLast: fix the pinned-page sweep")
        self.assertEqual(handoff.next_steps, ())

    def test_answered_question_is_not_unresolved_while_open(self) -> None:
        events = [START, prompt("why is the cache empty?"), reply("Because of the TTL.")]
        self.assertEqual(build_auto_handoff(events, "api").open_questions,
                         ("Continue from last request: why is the cache empty?",))

    def test_ended_session_with_closing_question(self) -> None:
        events = [START, prompt("why is the cache empty?"), END]
        self.assertEqual(build_auto_handoff(events, "api").open_questions,
                         ("Unresolved question: why is the cache empty?",))

    def test_resumed_session_is_a_turn_checkpoint_again(self) -> None:
        events = [START, prompt("first task"), reply("a"), END,
                  ev(EventKind.SESSION_START, "2026-12-10T15:00:00Z", source="resume"),
                  prompt("why is it slow?", "2026-12-10T15:01:00Z"), reply("b", "2026-12-10T15:02:00Z")]
        self.assertEqual(build_auto_handoff(events, "api").open_questions,
                         ("Continue from last request: why is it slow?",))

    def test_ended_while_working_with_files(self) -> None:
        events = [START, prompt("rework the retry loop"), tool("Edit", file_path="/w/api/retry.py"), END]
        self.assertEqual(build_auto_handoff(events, "api").open_questions,
                         ("Session ended without a normal stop while working with files",
                          "Check the working tree for uncommitted or unverified changes"))

    def test_ended_normally(self) -> None:
        events = [START, prompt("rework the retry loop"), tool("Edit", file_path="/w/api/retry.py"),
                  reply("Done."), END]
        self.assertEqual(build_auto_handoff(events, "api").open_questions,
                         ("Continue from: rework the retry loop",))

    def test_acknowledgment_is_not_an_open_question(self) -> None:
        for ack in ("ok", "Thanks", "ok, thanks", "好的，谢谢", "sounds good."):
            events = [START, prompt("fix the sweep"), prompt(ack), reply("Done."), END]
            self.assertEqual(build_auto_handoff(events, "api").open_questions, (), ack)
        events = [START, prompt("ok now fix the other test"), reply("Done."), END]
        self.assertEqual(build_auto_handoff(events, "api").open_questions,
                         ("Continue from: ok now fix the other test",))

    def test_trailing_task_notification_is_skipped(self) -> None:
        events = [START, prompt("map the sweep code"), prompt("fix the pinned-page sweep"), prompt(NOTIFICATION), END]
        handoff = build_auto_handoff(events, "api")
        self.assertEqual(handoff.summary, "Started: map the sweep code\n\nLast: fix the pinned-page sweep")
        self.assertEqual(handoff.open_questions, ("Continue from: fix the pinned-page sweep",))

    def test_pasted_content_prompt_is_kept(self) -> None:
        pasted = '<pasted_content id="5b6f">\nEu quero inicializar um harness'
        handoff = build_auto_handoff([START, prompt("map the sweep code"), prompt(pasted), END], "api")
        self.assertTrue(handoff.summary.endswith("Last: " + pasted))

    def test_tools_without_prompt(self) -> None:
        self.assertEqual(build_auto_handoff([START, tool("Bash")], "api").summary,
                         "Turn checkpoint; 2 events recorded.")
        self.assertEqual(build_auto_handoff([START, tool("Bash"), END], "api").summary,
                         "Session ended; 3 events recorded.")

    def test_long_prompt_is_capped_at_1500(self) -> None:
        handoff = build_auto_handoff([START, prompt("z" * 4000), END], "api")
        self.assertEqual(handoff.summary, "Session focused on: " + "z" * 1500 + "\u2026")
        self.assertEqual(handoff.open_questions, ("Continue from: " + "z" * 1500 + "\u2026",))

    def test_housekeeping_reply_is_excluded(self) -> None:
        events = [START, prompt("fix it"), reply("Real answer."),
                  reply("Work log updated.", "2026-12-10T14:05:00Z", stop_hook_active=True)]
        summary = build_auto_handoff(events, "api").summary
        self.assertTrue(summary.endswith("Latest assistant response: Real answer."))
        self.assertNotIn("Work log updated.", summary)

    def test_subagent_events_are_excluded(self) -> None:
        events = [START, prompt("outer task"), prompt("inner task", subagent_id="agent-1"),
                  tool("Grep", subagent_id="agent-1"), tool("Edit", file_path="/w/api/inner.py", subagent_id="agent-1"),
                  reply("inner reply", subagent_id="agent-1")]
        handoff = build_auto_handoff(events, "api")
        self.assertEqual(handoff.summary, "Session focused on: outer task")
        self.assertEqual((handoff.next_steps, handoff.files_touched), ((), ()))

    def test_files_touched_keeps_the_last_20(self) -> None:
        events = [START, prompt("go")] + [tool("Edit", file_path="/w/api/f%02d.py" % i) for i in range(25)]
        handoff = build_auto_handoff(events, "api")
        self.assertEqual(len(handoff.files_touched), 20)
        self.assertEqual(handoff.files_touched[-1], "f24.py")


class ManualHandoffTests(unittest.TestCase):
    def build(self, text: str):
        return build_manual_handoff(text, "api", "sess-0001", "claude-code", "2026-12-10T14:03:22Z", Redactor())

    def test_plain_text_is_the_summary(self) -> None:
        handoff = self.build("Half way through the retry rework.\nTests still red.")
        self.assertEqual(handoff.id, "manual-20261210T140322Z-sess-000")
        self.assertEqual((handoff.kind, handoff.created, handoff.updated),
                         ("manual", "2026-12-10T14:03:22Z", "2026-12-10T14:03:22Z"))
        self.assertEqual(handoff.summary, "Half way through the retry rework.\nTests still red.")

    def test_sections(self) -> None:
        handoff = self.build("## Summary\nRework.\n\n## Open questions\n- keep jitter?\n\n"
                             "## Next steps\n- run tests\n- open PR\n\n## Files touched\n- retry.py\n")
        self.assertEqual(handoff.summary, "Rework.")
        self.assertEqual(handoff.open_questions, ("keep jitter?",))
        self.assertEqual(handoff.next_steps, ("run tests", "open PR"))
        self.assertEqual(handoff.files_touched, ("retry.py",))

    def test_text_is_redacted(self) -> None:
        from aiml.config import RedactPattern
        handoff = build_manual_handoff("see TICKET-4411", "api", "s", "claude-code", "2026-12-10T14:03:22Z",
                                       Redactor((RedactPattern("ticket", r"TICKET-\d+"),)))
        self.assertEqual(handoff.summary, "see [REDACTED:ticket]")

    def test_empty_text_is_refused(self) -> None:
        with self.assertRaises(HandoffError):
            self.build("  \n")
