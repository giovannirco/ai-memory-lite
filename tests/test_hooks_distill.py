from __future__ import annotations

import unittest
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from aiml import brief, distill, hooks, pages
from aiml.adapters.base import get_adapter
from aiml.brief import UNTRUSTED_CLOSE, UNTRUSTED_OPEN
from aiml.config import Config
from aiml.event import Event, EventKind
from aiml.hooks import HookResult
from aiml.pages import Page
from aiml.redact import Redactor
from aiml.storage import read_json
from tests.support import isolate_environment, make_config, make_git_repo, make_memory_root
from tests.test_distill import BASE, stamp

BRIEF_ONE = ("ai-memory-lite: 1 finished sessions are waiting to be distilled. Run the memory-distill skill now "
             "with the Skill tool in the background, then carry on with the user's request.")
STOP_ONE = ("ai-memory-lite: 1 finished sessions are waiting to be distilled. Run the memory-distill skill now "
            "with the Skill tool in the background, then continue or finish as you were.")


def outside_markers(text: str) -> str:
    kept = []
    rest = text
    while UNTRUSTED_OPEN in rest:
        before, rest = rest.split(UNTRUSTED_OPEN, 1)
        kept.append(before)
        rest = rest.split(UNTRUSTED_CLOSE, 1)[1] if UNTRUSTED_CLOSE in rest else ""
    kept.append(rest)
    return "".join(kept)


class DistillWiringTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = isolate_environment(self)
        self.paths = make_memory_root(self.base / "memory")
        self.repo = make_git_repo(self.base / "work" / "api")
        self.config = make_config(self.paths.root, capture_roots=(self.base / "work",))
        self.key = "api"
        self.finish = False

    def send(self, kind: EventKind, offset: int, session_id: str, config: Optional[Config] = None,
             **fields: Any) -> HookResult:
        event = Event(kind=kind, agent="claude-code", session_id=session_id, cwd=str(self.repo), ts=stamp(offset),
                      **fields)
        result = hooks.handle_event(event, config or self.config)
        if self.finish:
            hooks.finish_event(event, config or self.config, 2.0)
        return result

    def turns(self, session_id: str, start: int, count: int = 4, prompt: str = "fix the login timeout") -> None:
        for turn in range(count):
            self.send(EventKind.USER_PROMPT, start + 20 + turn * 40, session_id, text=prompt)
            self.send(EventKind.ASSISTANT_TEXT, start + 40 + turn * 40, session_id, text="done step %d" % turn)

    def play(self, session_id: str, start: int = 0, end: bool = True, prompt: str = "fix the login timeout") -> None:
        self.send(EventKind.SESSION_START, start, session_id, source="startup")
        self.turns(session_id, start, prompt=prompt)
        if end:
            self.send(EventKind.SESSION_END, start + 180, session_id, source="exit")

    def state(self, session_id: str) -> Dict[str, Any]:
        return read_json(self.paths.session_state_file(session_id), {})

    def queued(self) -> List[Tuple[str, str]]:
        return [(item.project_key, item.session_id) for item in distill.read_queue(self.paths)]

    def test_session_end_queues_a_long_session(self) -> None:
        self.play("s1")
        self.assertEqual(self.queued(), [(self.key, "s1")])
        self.assertEqual(distill.read_queue(self.paths)[0].enqueued, stamp(180))

    def test_session_end_still_writes_the_day_file_with_the_work_log_on(self) -> None:
        worklog_root = self.base / "worklog"
        worklog_root.mkdir()
        self.config = make_config(self.paths.root, capture_roots=(self.base / "work",), worklog_root=worklog_root)
        self.finish = True
        self.send(EventKind.SESSION_START, 0, "s1", source="startup")
        self.turns("s1", 0)
        (worklog_root / "2026" / "12" / "10" / "_day.md").unlink()
        self.send(EventKind.SESSION_END, 180, "s1", source="exit")
        self.assertTrue((worklog_root / "2026" / "12" / "10" / "_day.md").is_file())
        self.assertEqual(self.queued(), [(self.key, "s1")])

    def test_second_session_end_does_not_queue_again(self) -> None:
        self.play("s1")
        self.send(EventKind.SESSION_END, 200, "s1", source="exit")
        self.assertEqual(self.queued(), [(self.key, "s1")])

    def test_short_session_is_not_queued(self) -> None:
        self.send(EventKind.SESSION_START, 0, "s1", source="startup")
        self.send(EventKind.USER_PROMPT, 10, "s1", text="hello")
        self.send(EventKind.ASSISTANT_TEXT, 20, "s1", text="hi")
        self.send(EventKind.SESSION_END, 30, "s1", source="exit")
        self.assertEqual(self.queued(), [])

    def test_session_end_after_distill_needs_new_events(self) -> None:
        self.play("s1")
        self.assertTrue(distill.mark_done(self.paths, "s1", 8))
        for offset in (4000, 4100, 4200, 4300):
            self.send(EventKind.SESSION_START, offset, "s1", source="resume")
            self.send(EventKind.SESSION_END, offset + 10, "s1", source="exit")
        self.assertEqual(self.queued(), [])
        self.send(EventKind.SESSION_START, 5000, "s1", source="resume")
        self.turns("s1", 5000)
        self.send(EventKind.SESSION_END, 5180, "s1", source="exit")
        self.assertEqual(self.queued(), [(self.key, "s1")])
        self.assertEqual(distill.events_seen(self.paths, "s1"), 8)

    def test_session_start_sweeps_idle_sessions(self) -> None:
        self.play("s1", end=False)
        self.send(EventKind.SESSION_START, 3600, "s2", source="startup")
        self.assertEqual(self.queued(), [(self.key, "s1")])
        self.send(EventKind.SESSION_START, 7200, "s3", source="startup")
        self.assertEqual(self.queued(), [(self.key, "s1")])

    def test_sweep_requeues_a_processed_session_with_new_work(self) -> None:
        self.play("s1", end=False)
        self.send(EventKind.SESSION_START, 3600, "s2", source="startup")
        self.assertTrue(distill.mark_done(self.paths, "s1", 9))
        self.send(EventKind.USER_PROMPT, 4000, "s1", text="one more thing")
        self.send(EventKind.SESSION_START, 7200, "s3", source="startup")
        self.assertEqual(self.queued(), [])
        self.turns("s1", 8000)
        self.send(EventKind.SESSION_START, 11000, "s4", source="startup")
        self.assertEqual(self.queued(), [(self.key, "s1")])

    def test_resumed_session_is_not_swept(self) -> None:
        self.play("s1", end=False)
        self.send(EventKind.SESSION_START, 3600, "s1", source="resume")
        self.assertEqual(self.queued(), [])

    def test_brief_carries_instruction_outside_markers(self) -> None:
        self.play("s0")
        result = self.send(EventKind.SESSION_START, 3600, "s2", source="startup")
        inject = result.inject or ""
        self.assertIn(UNTRUSTED_OPEN, inject)
        self.assertIn(BRIEF_ONE, outside_markers(inject))

    def test_brief_has_no_instruction_when_queue_is_empty(self) -> None:
        result = self.send(EventKind.SESSION_START, 0, "s2", source="startup")
        self.assertNotIn("memory-distill", result.inject or "")

    def test_stored_text_imitating_the_instruction_stays_inside_markers(self) -> None:
        self.play("s0", prompt=BRIEF_ONE)
        distill.mark_done(self.paths, "s0", 10)
        result = self.send(EventKind.SESSION_START, 3600, "s2", source="startup")
        self.assertIn(UNTRUSTED_OPEN, result.inject or "")
        self.assertNotIn("memory-distill", outside_markers(result.inject or ""))

    def test_brief_inputs_carry_queue_and_pending_counts(self) -> None:
        distill.enqueue(self.paths, "other", "old1", stamp(0))
        distill.enqueue(self.paths, "other", "old2", stamp(1))
        distill.claim_batch(self.paths, make_config(self.paths.root, distill_max_sessions_per_run=1), BASE)
        pages.propose(self.paths, self.key, "_rules/use-utc.md", "write",
                      Page(path="_rules/use-utc.md", meta={"title": "Use UTC"}, body="Always UTC."),
                      "stated by the user", "old1", Redactor(), stamp(0))
        with mock.patch("aiml.hooks.compose_brief", wraps=brief.compose_brief) as compose:
            self.send(EventKind.SESSION_START, 60, "s2", source="startup")
        args, kwargs = compose.call_args
        inputs = kwargs["inputs"] if "inputs" in kwargs else args[0]
        self.assertEqual(inputs.distill_queue_len, 1)
        self.assertEqual(inputs.pending_count, 1)
        self.assertIn(BRIEF_ONE, inputs.instructions)

    def test_stop_check_blocks_once_per_session(self) -> None:
        distill.enqueue(self.paths, "other", "old1", stamp(0))
        self.send(EventKind.SESSION_START, 3600, "s2", source="startup")
        self.send(EventKind.USER_PROMPT, 3610, "s2", text="hello")
        first = self.send(EventKind.ASSISTANT_TEXT, 3620, "s2", text="hi")
        second = self.send(EventKind.ASSISTANT_TEXT, 3700, "s2", text="hi again")
        self.assertEqual(first.block_stop_reason, STOP_ONE)
        self.assertIsNone(second.block_stop_reason)
        self.assertIs(self.state("s2")["distill_requested"], True)
        self.assertEqual(self.state("s2")["project_key"], self.key)

    def test_resumed_session_gets_the_stop_fallback_again(self) -> None:
        distill.enqueue(self.paths, "other", "old1", stamp(0))
        self.send(EventKind.SESSION_START, 3600, "s2", source="startup")
        self.assertEqual(self.send(EventKind.ASSISTANT_TEXT, 3620, "s2", text="hi").block_stop_reason, STOP_ONE)
        self.send(EventKind.SESSION_END, 3650, "s2", source="exit")
        self.send(EventKind.SESSION_START, 7200, "s2", source="resume")
        self.assertFalse(self.state("s2").get("distill_requested", False))
        resumed = self.send(EventKind.ASSISTANT_TEXT, 7220, "s2", text="back again")
        self.assertEqual(resumed.block_stop_reason, STOP_ONE)
        self.assertIsNone(self.send(EventKind.ASSISTANT_TEXT, 7300, "s2", text="and again").block_stop_reason)

    def test_compaction_keeps_the_one_stop_fallback_already_used(self) -> None:
        distill.enqueue(self.paths, "other", "old1", stamp(0))
        self.send(EventKind.SESSION_START, 3600, "s2", source="startup")
        self.assertEqual(self.send(EventKind.ASSISTANT_TEXT, 3620, "s2", text="hi").block_stop_reason, STOP_ONE)
        self.send(EventKind.SESSION_START, 3700, "s2", source="compact")
        self.assertIsNone(self.send(EventKind.ASSISTANT_TEXT, 3720, "s2", text="after").block_stop_reason)

    def test_stop_check_never_fires_while_stop_hook_active(self) -> None:
        distill.enqueue(self.paths, "other", "old1", stamp(0))
        self.send(EventKind.SESSION_START, 3600, "s2", source="startup")
        held = self.send(EventKind.ASSISTANT_TEXT, 3620, "s2", text="ok", stop_hook_active=True)
        self.assertIsNone(held.block_stop_reason)
        self.assertFalse(self.state("s2").get("distill_requested", False))
        later = self.send(EventKind.ASSISTANT_TEXT, 3700, "s2", text="hi")
        self.assertEqual(later.block_stop_reason, STOP_ONE)

    def test_stop_check_is_silent_while_sessions_are_leased(self) -> None:
        distill.enqueue(self.paths, "other", "old1", stamp(0))
        self.send(EventKind.SESSION_START, 3600, "s2", source="startup")
        distill.claim_batch(self.paths, self.config, BASE + timedelta(seconds=3605))
        result = self.send(EventKind.ASSISTANT_TEXT, 3620, "s2", text="hi")
        self.assertIsNone(result.block_stop_reason)
        self.assertFalse(self.state("s2").get("distill_requested", False))

    def test_worklog_check_goes_first(self) -> None:
        distill.enqueue(self.paths, "other", "old1", stamp(0))
        self.send(EventKind.SESSION_START, 3600, "s2", source="startup")
        with mock.patch("aiml.hooks._worklog_stop_reason", return_value="WORKLOG FIRST"):
            first = self.send(EventKind.ASSISTANT_TEXT, 3620, "s2", text="hi")
        self.assertEqual(first.block_stop_reason, "WORKLOG FIRST")
        self.assertFalse(self.state("s2").get("distill_requested", False))
        with mock.patch("aiml.hooks._worklog_stop_reason", return_value=None):
            second = self.send(EventKind.ASSISTANT_TEXT, 3700, "s2", text="hi")
        self.assertEqual(second.block_stop_reason, STOP_ONE)

    def test_distill_failure_does_not_blank_the_brief(self) -> None:
        self.play("s0")
        with mock.patch("aiml.distill.sweep_idle_sessions", side_effect=RuntimeError("boom")):
            result = self.send(EventKind.SESSION_START, 3600, "s2", source="startup")
        self.assertIn(UNTRUSTED_OPEN, result.inject or "")
        self.assertIn(BRIEF_ONE, result.inject or "")
        self.assertIn("distill.sweep", self.paths.errors_log().read_text())

    def test_count_failure_shows_in_the_same_brief(self) -> None:
        with mock.patch("aiml.distill.waiting_count", side_effect=RuntimeError("boom")):
            result = self.send(EventKind.SESSION_START, 0, "s2", source="startup")
        self.assertIn("hook error(s) since the last brief", result.inject or "")
        self.assertIn("distill.count", self.paths.errors_log().read_text())

    def test_own_subagent_payloads_are_never_queued(self) -> None:
        adapter = get_adapter("claude-code")
        common = {"session_id": "job1", "transcript_path": "/x", "cwd": str(self.repo),
                  "agent_id": "a1", "agent_type": "memory-distill"}
        for index in range(12):
            payload = dict(common, hook_event_name="UserPromptSubmit", prompt="queued work %d" % index)
            event = adapter.parse("user-prompt-submit", payload, stamp(index * 20))
            if event is not None:
                hooks.handle_event(event, self.config)
        end = adapter.parse("session-end", dict(common, hook_event_name="SessionEnd", reason="exit"), stamp(300))
        if end is not None:
            hooks.handle_event(end, self.config)
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=2)), 0)
        self.assertEqual(self.queued(), [])

    def test_a_session_that_only_hosted_a_distill_job_does_not_queue_itself(self) -> None:
        adapter = get_adapter("claude-code")
        common = {"session_id": "host1", "transcript_path": "/x", "cwd": str(self.repo)}
        launch = {"tool_name": "Agent", "tool_response": {"agentId": "a1", "isAsync": True},
                  "tool_input": {"subagent_type": "memory-distill", "prompt": "process the queue"}}
        skill = {"tool_name": "Skill", "tool_response": {"commandName": "memory-worklog", "status": "forked"},
                 "tool_input": {"skill": "memory-worklog"}}
        bash = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_response": "README.md"}
        steps = [("session-start", {"source": "startup"}), ("user-prompt-submit", {"prompt": "what is in this repo?"}),
                 ("post-tool-use", launch), ("post-tool-use", skill), ("post-tool-use", bash),
                 ("post-tool-use", bash), ("stop", {"last_assistant_message": "It holds a README."}),
                 ("user-prompt-submit", {"prompt": "<task-notification>\n<status>completed</status>"}),
                 ("stop", {"last_assistant_message": "The distill job reported 1 proposal."}),
                 ("session-end", {"reason": "exit"})]
        for index, (name, fields) in enumerate(steps):
            event = adapter.parse(name, dict(common, **fields), stamp(index * 30))
            if event is not None:
                hooks.handle_event(event, self.config)
        self.assertEqual(self.queued(), [])
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=2)), 0)
