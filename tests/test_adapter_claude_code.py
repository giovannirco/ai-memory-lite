from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any, Dict
from unittest import mock

from aiml.adapters.base import AdapterError, get_adapter
from aiml.adapters.claude_code import HOOK_EVENTS, ClaudeCodeAdapter, is_memory_hook_command
from aiml.event import Event, EventKind, event_from_json, event_to_json
from aiml.hooks import HookResult

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "claude_code"
SESSION = "3f6c2a1e-0d4b-4c58-9a57-1b2c3d4e5f60"
NOW = "2026-12-10T14:03:22Z"


def fixture(name: str, **changes: Any) -> Dict[str, Any]:
    payload = json.loads((FIXTURES / (name + ".json")).read_text(encoding="utf-8"))
    payload.update(changes)
    return payload


def expected(kind: EventKind, **fields: Any) -> Event:
    return Event(kind=kind, agent="claude-code", session_id=SESSION, cwd="/w/api", ts=NOW, **fields)


class ParseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = ClaudeCodeAdapter(home=Path("/nonexistent-home"))

    def parse(self, name: str, **changes: Any) -> Any:
        return self.adapter.parse(name.replace("-subagent", "").replace("-own-job", ""), fixture(name, **changes), NOW)

    def test_registry(self) -> None:
        self.assertIsInstance(get_adapter("claude-code"), ClaudeCodeAdapter)
        self.assertEqual(get_adapter("claude-code").name, "claude-code")
        with self.assertRaises(AdapterError):
            get_adapter("kimi")
        self.assertEqual([cli for _, cli in HOOK_EVENTS],
                         ["session-start", "user-prompt-submit", "post-tool-use", "post-tool-use-failure", "stop",
                          "pre-compact", "session-end"])

    def test_golden_events(self) -> None:
        self.assertEqual(self.parse("session-start"), expected(EventKind.SESSION_START, source="startup"))
        self.assertEqual(self.parse("user-prompt-submit"),
                         expected(EventKind.USER_PROMPT, text="fix the login timeout"))
        self.assertEqual(self.parse("post-tool-use"), expected(
            EventKind.TOOL_RESULT, tool="Edit", tool_ok=True, file_path="/w/api/src/login.py",
            text='{"filePath":"/w/api/src/login.py","success":true}'))
        self.assertEqual(self.parse("post-tool-use-failure"), expected(
            EventKind.TOOL_RESULT, tool="Bash", tool_ok=False, text="Command exited with non-zero status code 1"))
        self.assertEqual(self.parse("stop"),
                         expected(EventKind.ASSISTANT_TEXT, text="Done. The timeout is now 30 seconds."))
        self.assertEqual(self.parse("pre-compact"), expected(EventKind.PRE_COMPACT, source="auto"))
        self.assertEqual(self.parse("session-end"), expected(EventKind.SESSION_END, source="prompt_input_exit"))

    def test_every_session_start_source(self) -> None:
        for source in ("startup", "resume", "clear", "compact", "fork"):
            self.assertEqual(self.parse("session-start", source=source).source, source)

    def test_subagent_event_carries_its_id(self) -> None:
        self.assertEqual(self.parse("post-tool-use-subagent"), expected(
            EventKind.TOOL_RESULT, tool="Grep", tool_ok=True, text="src/login.py:12", subagent_id="agent-abc123"))

    def handback(self, **changes: Any) -> Any:
        return self.adapter.parse("post-tool-use", fixture("post-tool-use-subagent-handback", **changes), NOW)

    def test_subagent_handback_keeps_the_report(self) -> None:
        self.assertEqual(self.handback(), expected(
            EventKind.TOOL_RESULT, tool="SubagentHandback", tool_ok=True, subagent_id="agent-abc123",
            text="I ran `echo hi-from-subagent` and it printed:\n\nhi-from-subagent"))

    def test_subagent_handback_without_a_string_message_uses_the_response(self) -> None:
        for tool_input in ({}, {"message": 7}, {"message": None}, "not a dict"):
            self.assertEqual(self.handback(tool_input=tool_input).text,
                             '{"message":"Report delivered to your caller.","success":true}', repr(tool_input))

    def test_message_input_of_other_tools_is_not_the_text(self) -> None:
        self.assertEqual(self.parse("post-tool-use", tool_input={"message": "MARK"}).text,
                         '{"filePath":"/w/api/src/login.py","success":true}')

    def test_own_jobs_are_dropped(self) -> None:
        self.assertIsNone(self.parse("stop-own-job"))
        self.assertIsNone(self.parse("post-tool-use-subagent", agent_type="memory-distill"))

    def test_agent_type_alone_is_not_a_subagent(self) -> None:
        for agent_id in (None, "", "   ", 42, False):
            event = self.parse("stop", agent_type="regulus:regulus", agent_id=agent_id)
            self.assertIsNone(event.subagent_id, repr(agent_id))

    def test_housekeeping_flag(self) -> None:
        self.assertTrue(self.parse("stop", stop_hook_active=True).stop_hook_active)
        self.assertFalse(self.parse("stop", stop_hook_active="true").stop_hook_active)

    def test_running_background_tasks_do_not_change_the_stop_event(self) -> None:
        self.assertEqual(self.adapter.parse("stop", fixture("stop-background"), NOW),
                         expected(EventKind.ASSISTANT_TEXT, text="Done. The timeout is now 30 seconds."))

    def test_stop_without_message(self) -> None:
        payload = fixture("stop")
        del payload["last_assistant_message"]
        self.assertEqual(self.adapter.parse("stop", payload, NOW), expected(EventKind.ASSISTANT_TEXT))

    def test_prompt_blocks_and_missing_prompt(self) -> None:
        blocks = [{"type": "text", "text": "hello"}, {"type": "image"}, {"type": "text", "text": "world"}]
        self.assertEqual(self.parse("user-prompt-submit", prompt=blocks).text, "hello\nworld")
        self.assertIsNone(self.parse("user-prompt-submit", prompt=None))

    def test_subagent_hand_back_prompt_is_dropped(self) -> None:
        payload = fixture("user-prompt-submit-agent-message")
        self.assertIsNone(self.adapter.parse("user-prompt-submit", payload, NOW))
        for prompt in ("<agent-message>\nreport\n</agent-message>", "  \n\t<agent-message from=\"a1\">\nreport",
                       [{"type": "text", "text": "<agent-message from=\"a1\">\nreport"}]):
            self.assertIsNone(self.parse("user-prompt-submit", prompt=prompt), repr(prompt))

    def test_task_notification_prompt_is_dropped(self) -> None:
        payload = fixture("user-prompt-submit-task-notification")
        self.assertIsNone(self.adapter.parse("user-prompt-submit", payload, NOW))
        for prompt in ("<task-notification>\n<task-id>a1</task-id>", "  \n<task-notification>",
                       [{"type": "text", "text": "<task-notification>\n<status>completed</status>"}]):
            self.assertIsNone(self.parse("user-prompt-submit", prompt=prompt), repr(prompt))
        for prompt in ("what is a <task-notification>?", "<task-notifications>", "task-notification"):
            self.assertEqual(self.parse("user-prompt-submit", prompt=prompt),
                             expected(EventKind.USER_PROMPT, text=prompt), repr(prompt))

    def test_launches_of_own_jobs_are_dropped(self) -> None:
        for name in ("post-tool-use-own-agent-launch", "post-tool-use-own-skill-launch"):
            for event_name in ("post-tool-use", "post-tool-use-failure"):
                with self.subTest(name=name, event_name=event_name):
                    self.assertIsNone(self.adapter.parse(event_name, fixture(name), NOW))
        agent = fixture("post-tool-use-own-agent-launch")
        for subagent_type in ("memory-worklog", "memory-distill"):
            for tool in ("Agent", "Task"):
                payload = dict(agent, tool_name=tool, tool_input=dict(agent["tool_input"], subagent_type=subagent_type))
                self.assertIsNone(self.adapter.parse("post-tool-use", payload, NOW), (tool, subagent_type))
        skill = fixture("post-tool-use-own-skill-launch")
        payload = dict(skill, tool_input=dict(skill["tool_input"], skill="memory-distill"))
        self.assertIsNone(self.adapter.parse("post-tool-use", payload, NOW))

    def test_launches_of_other_agents_and_skills_are_kept(self) -> None:
        agent = fixture("post-tool-use-own-agent-launch")
        skill = fixture("post-tool-use-own-skill-launch")
        for payload in (dict(agent, tool_input=dict(agent["tool_input"], subagent_type="Explore")),
                        dict(agent, tool_input="memory-distill"),
                        dict(agent, tool_name="Bash"),
                        dict(skill, tool_input=dict(skill["tool_input"], skill="memory-save")),
                        dict(skill, tool_name="Agent")):
            event = self.adapter.parse("post-tool-use", payload, NOW)
            self.assertIsNotNone(event, payload["tool_name"])
            self.assertEqual(event.tool, payload["tool_name"])

    def test_prompts_that_only_mention_agent_messages_are_kept(self) -> None:
        for prompt in ("fix the login timeout", "why is <agent-message from=\"a1\"> in my page?",
                       "<agent-messages>", "<agent-message-x>", "agent-message"):
            self.assertEqual(self.parse("user-prompt-submit", prompt=prompt),
                             expected(EventKind.USER_PROMPT, text=prompt), repr(prompt))

    def test_tool_edge_cases(self) -> None:
        self.assertEqual(self.parse("post-tool-use", tool_response="ok").text, "ok")
        self.assertEqual(self.parse("post-tool-use", tool_response=[{"type": "text", "text": "MARK"}]).text,
                         '[{"text":"MARK","type":"text"}]')
        self.assertIsNone(self.parse("post-tool-use", tool_response=None).text)
        self.assertIsNone(self.parse("post-tool-use", tool_input={"file_path": 7}).file_path)
        self.assertIsNone(self.parse("post-tool-use", tool_input="not a dict").file_path)
        self.assertIsNone(self.parse("post-tool-use", tool_name=7))

    def test_bad_session_id_is_dropped(self) -> None:
        for bad in ("../../etc/passwd", "a/b", "", "x" * 129, 7, None):
            self.assertIsNone(self.parse("stop", session_id=bad), repr(bad))

    def test_bad_shapes_are_dropped(self) -> None:
        self.assertIsNone(self.parse("stop", cwd=None))
        self.assertIsNone(self.parse("stop", cwd=""))
        self.assertIsNone(self.adapter.parse("stop", ["not", "a", "dict"], NOW))
        self.assertIsNone(self.adapter.parse("subagent-stop", fixture("stop"), NOW))

    def test_transcript_is_never_opened(self) -> None:
        payload = fixture("stop")
        refuse = AssertionError("opened a file")
        with mock.patch("builtins.open", side_effect=refuse), mock.patch("io.open", side_effect=refuse), \
                mock.patch("os.open", side_effect=refuse):
            self.assertIsNotNone(self.adapter.parse("stop", payload, NOW))

    def assert_round_trips(self, event: Any) -> None:
        self.assertIsNotNone(event)
        self.assertEqual(event_from_json(event_to_json(event)), event)

    def test_labels_are_cut_to_200_characters(self) -> None:
        for name in ("post-tool-use", "post-tool-use-failure"):
            self.assertEqual(self.parse(name, tool_name="T" * 250).tool, "T" * 200)
            self.assertEqual(self.parse(name, tool_name="T" * 200).tool, "T" * 200)
        for name, key in (("session-start", "source"), ("pre-compact", "trigger"), ("session-end", "reason")):
            self.assertEqual(self.parse(name, **{key: "s" * 250}).source, "s" * 200)
            self.assertEqual(self.parse(name, **{key: "s" * 200}).source, "s" * 200)
        self.assertEqual(self.parse("stop", agent_id="a" * 250).subagent_id, "a" * 200)
        self.assertEqual(self.parse("stop", agent_id="a" * 200).subagent_id, "a" * 200)

    def test_subagent_id_is_never_a_non_string(self) -> None:
        for agent_id in (True, 1, 42, 1.5, ["agent-1"], {"id": "agent-1"}):
            event = self.parse("stop", agent_id=agent_id)
            self.assertIsNone(event.subagent_id, repr(agent_id))
            self.assert_round_trips(event)

    def test_wrong_types_never_reach_the_event(self) -> None:
        odd_values = (7, True, 1.5, ["x"], {"x": 1})
        for value in odd_values:
            for name, key in (("session-start", "source"), ("pre-compact", "trigger"), ("session-end", "reason")):
                event = self.parse(name, **{key: value})
                self.assertIsNone(event.source, repr(value))
                self.assert_round_trips(event)
            event = self.parse("post-tool-use", tool_input={"file_path": value})
            self.assertIsNone(event.file_path, repr(value))
            self.assert_round_trips(event)
            event = self.parse("stop", last_assistant_message=value)
            self.assertIsNone(event.text, repr(value))
            self.assert_round_trips(event)
            for name, key in (("post-tool-use", "tool_response"), ("post-tool-use-failure", "error")):
                event = self.parse(name, **{key: value})
                self.assertIsInstance(event.text, str, repr(value))
                self.assert_round_trips(event)

    def test_required_fields_of_the_wrong_type_drop_the_event(self) -> None:
        for value in (7, True, ["/w/api"], {"cwd": "/w/api"}):
            self.assertIsNone(self.parse("stop", cwd=value), repr(value))
            self.assertIsNone(self.parse("stop", session_id=value), repr(value))
            for name in ("post-tool-use", "post-tool-use-failure"):
                self.assertIsNone(self.parse(name, tool_name=value), repr(value))
        for name in ("post-tool-use", "post-tool-use-failure"):
            self.assertIsNone(self.parse(name, tool_name=None))

    def test_unusable_prompt_drops_the_event(self) -> None:
        for prompt in (7, True, 1.5, {"type": "text", "text": "hello"}, [], [{"type": "image"}],
                       [{"type": "text", "text": 7}], ["hello"]):
            self.assertIsNone(self.parse("user-prompt-submit", prompt=prompt), repr(prompt))
        self.assert_round_trips(self.parse("user-prompt-submit", prompt=[{"type": "text", "text": "hello"}, "junk"]))


class MemoryHookCommandTests(unittest.TestCase):
    def test_memory_hook_commands(self) -> None:
        for command in ("/opt/bin/ai-memory hook --event stop", '"/opt/x/ai-memory" hook', "ai-memory  hook",
                        "ai-memory\thook", "bash -c '/opt/bin/ai-memory hook --event stop'",
                        "/usr/bin/python3 /x/AIML.PY hook --event stop", "/usr/bin/python3 '/opt/a b/aiml.py' hook",
                        "export DAILY_WORK_DIR=/w; /w/stop.sh"):
            self.assertTrue(is_memory_hook_command(command), command)

    def test_other_commands(self) -> None:
        for command in ("echo done", "/opt/ai-memory-tools/notify hook", "/opt/bin/ai-memory status",
                        "/usr/bin/python3 /x/aiml.pyc hook", "cat notes-aiml.py.txt"):
            self.assertFalse(is_memory_hook_command(command), command)


class RenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = ClaudeCodeAdapter(home=Path("/nonexistent-home"))

    def test_empty_result(self) -> None:
        for _, name in HOOK_EVENTS:
            self.assertEqual(self.adapter.render(name, HookResult()), "{}")

    def test_injection_envelopes(self) -> None:
        for name, label in (("session-start", "SessionStart"), ("user-prompt-submit", "UserPromptSubmit")):
            out = self.adapter.render(name, HookResult(inject="brief … text\nline two"))
            self.assertNotIn("\n", out)
            self.assertEqual(json.loads(out), {"hookSpecificOutput": {
                "hookEventName": label, "additionalContext": "brief … text\nline two"}})

    def test_block_envelope(self) -> None:
        out = self.adapter.render("stop", HookResult(block_stop_reason="run the skill"))
        self.assertEqual(json.loads(out), {"decision": "block", "reason": "run the skill"})

    def test_results_that_do_not_fit_the_event_are_ignored(self) -> None:
        self.assertEqual(self.adapter.render("stop", HookResult(inject="x")), "{}")
        self.assertEqual(self.adapter.render("post-tool-use", HookResult(inject="x")), "{}")
        self.assertEqual(self.adapter.render("session-start", HookResult(block_stop_reason="x")), "{}")

    def test_oversized_injection_is_refused(self) -> None:
        self.assertEqual(len(json.loads(self.adapter.render("session-start", HookResult(inject="x" * 9500)))
                             ["hookSpecificOutput"]["additionalContext"]), 9500)
        with self.assertRaises(AdapterError):
            self.adapter.render("session-start", HookResult(inject="x" * 9501))
