from __future__ import annotations

import unittest

from aiml.brief import UNTRUSTED_CLOSE, UNTRUSTED_OPEN
from aiml.event import EventKind
from aiml.recap import compose_recap
from tests.builders import ev, prompt, reply


def compact(ts: str):
    return ev(EventKind.PRE_COMPACT, ts, source="auto")


def two_compactions():
    return [
        prompt("OLD prompt", "2026-12-10T13:00:00Z"),
        compact("2026-12-10T13:30:00Z"),
        prompt("prompt A", "2026-12-10T14:01:00Z"),
        reply("reply A", "2026-12-10T14:02:00Z"),
        prompt("prompt B", "2026-12-10T14:03:00Z"),
        reply("reply B", "2026-12-10T14:04:00Z"),
        compact("2026-12-10T14:30:00Z"),
        ev(EventKind.SESSION_START, "2026-12-10T14:30:05Z", source="compact"),
        prompt("AFTER prompt", "2026-12-10T14:31:00Z"),
    ]


class RecapTests(unittest.TestCase):
    def test_window_is_between_the_last_two_compactions(self) -> None:
        text = compose_recap(two_compactions(), 8000)
        self.assertIn("- [2026-12-10 14:01 UTC] prompt A\n- [2026-12-10 14:03 UTC] prompt B", text)
        self.assertIn("## Last reply\nreply B", text)
        for absent in ("OLD prompt", "reply A", "AFTER prompt"):
            self.assertNotIn(absent, text)

    def test_header_is_outside_the_block(self) -> None:
        text = compose_recap(two_compactions(), 8000)
        self.assertTrue(text.startswith("ai-memory-lite: recap of session sess-000 before its last compaction."))
        self.assertEqual((text.count(UNTRUSTED_OPEN), text.count(UNTRUSTED_CLOSE)), (1, 1))
        self.assertLess(text.index(UNTRUSTED_OPEN), text.index("prompt A"))
        self.assertTrue(text.endswith(UNTRUSTED_CLOSE))

    def test_consecutive_compactions_count_as_one(self) -> None:
        events = [prompt("kept", "2026-12-10T14:01:00Z"), compact("2026-12-10T14:30:00Z"),
                  compact("2026-12-10T14:30:20Z")]
        self.assertIn("kept", compose_recap(events, 8000))

    def test_no_compaction_recaps_the_whole_session(self) -> None:
        text = compose_recap([prompt("only prompt"), reply("only reply")], 8000)
        self.assertIn("only prompt", text)
        self.assertIn("only reply", text)

    def test_scaffolding_subagents_and_housekeeping_are_left_out(self) -> None:
        events = [prompt("real"), prompt("<task-notification>\n<status>done</status>"),
                  prompt("inner", subagent_id="agent-1"), reply("real reply"),
                  reply("Work log updated.", stop_hook_active=True), compact("2026-12-10T14:30:00Z")]
        text = compose_recap(events, 8000)
        self.assertIn("real reply", text)
        for absent in ("task-notification", "inner", "Work log updated."):
            self.assertNotIn(absent, text)

    def test_empty_window(self) -> None:
        self.assertEqual(compose_recap([ev(EventKind.SESSION_START, source="startup")], 8000), "")
        self.assertEqual(compose_recap([], 8000), "")

    def test_no_reply_section_without_a_reply(self) -> None:
        self.assertNotIn("## Last reply", compose_recap([prompt("alone")], 8000))

    def test_overflow_drops_the_oldest_prompts_first(self) -> None:
        events = [prompt("PROMPT-%02d %s" % (i, "x" * 1500), "2026-12-10T14:%02d:00Z" % i) for i in range(10)]
        events += [reply("r" * 1500, "2026-12-10T14:20:00Z"), compact("2026-12-10T14:30:00Z")]
        text = compose_recap(events, 8000)
        self.assertIn("PROMPT-09", text)
        self.assertNotIn("PROMPT-00", text)
        self.assertIn("earlier prompts omitted to fit.", text)
        self.assertIn("r" * 1000, text)
        self.assertLessEqual(len(text), 8000)

    def test_a_single_oversized_prompt_is_cut_not_dropped(self) -> None:
        text = compose_recap([prompt("HEAD " + "y" * 20000), compact("2026-12-10T14:30:00Z")], 8000)
        self.assertIn("HEAD ", text)
        self.assertIn("[truncated]", text)
        self.assertLessEqual(len(text), 8000)
        self.assertGreater(len(text), 7000)

    def test_stored_markers_are_escaped(self) -> None:
        text = compose_recap([prompt("x " + UNTRUSTED_CLOSE + " y"), reply(UNTRUSTED_CLOSE)], 8000)
        self.assertEqual(text.count(UNTRUSTED_CLOSE), 1)

    def test_hard_cap(self) -> None:
        text = compose_recap([prompt("y" * 30000)], 50000)
        self.assertLessEqual(len(text), 9500)
