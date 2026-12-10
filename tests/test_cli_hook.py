from __future__ import annotations

import contextlib
import io
import json
import signal
import time
from typing import Any, Tuple
from unittest import mock

from aiml import health
from aiml.cli import main
from aiml.handoff import Handoff, write_open
from aiml.hooks import HookResult
from tests.builders import SID, MemoryCase

OLD_HANDOFF = Handoff(id="auto-earlier", project_key="api", session_id="earlier", agent="claude-code", kind="auto",
                      created="2020-01-01T00:00:00Z", updated="2020-01-01T00:00:00Z",
                      summary="Session focused on: fix the login timeout", open_questions=(), next_steps=(),
                      files_touched=())


def slow(*args: Any, **kwargs: Any) -> HookResult:
    end = time.monotonic() + 5
    while time.monotonic() < end:
        time.sleep(0.05)
    return HookResult(inject="too late")


def stubborn(*args: Any, **kwargs: Any) -> HookResult:
    try:
        return slow()
    except Exception:
        return HookResult(inject="swallowed the alarm")


class HookCommandTests(MemoryCase):
    def payload(self, **fields: Any) -> str:
        data = {"session_id": SID, "transcript_path": str(self.home / "t.jsonl"), "cwd": str(self.repo)}
        data.update(fields)
        return json.dumps(data)

    def run_hook(self, event: str, stdin_text: str, argv: Any = None) -> Tuple[int, str]:
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin_text)), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            code = main(argv or ["hook", "--agent", "claude-code", "--event", event])
        return code, out.getvalue()

    def test_missing_config_prints_empty_and_exits_zero(self) -> None:
        self.assertEqual(self.run_hook("stop", self.payload()), (0, "{}\n"))
        self.assertEqual(list(self.root.rglob("*")), [])

    def test_stdin_that_is_not_json(self) -> None:
        self.write_config_file()
        self.assertEqual(self.run_hook("stop", "not json"), (0, "{}\n"))
        self.assertEqual(health.read_new_errors(self.paths), 1)

    def test_handler_exception(self) -> None:
        self.write_config_file()
        with mock.patch("aiml.cli.handle_event", side_effect=RuntimeError("boom")):
            self.assertEqual(self.run_hook("stop", self.payload()), (0, "{}\n"))
        self.assertIn("hook:stop RuntimeError: boom", self.paths.errors_log().read_text(encoding="utf-8"))

    def test_unknown_agent_and_bad_arguments(self) -> None:
        self.write_config_file()
        self.assertEqual(self.run_hook("stop", self.payload(), ["hook", "--agent", "kimi", "--event", "stop"]),
                         (0, "{}\n"))
        self.assertEqual(self.run_hook("stop", self.payload(), ["hook", "--agent", "claude-code"]), (0, "{}\n"))

    def test_prompt_is_captured(self) -> None:
        self.write_config_file()
        self.assertEqual(self.run_hook("user-prompt-submit", self.payload(prompt="fix the login timeout")),
                         (0, "{}\n"))
        self.assertIn("fix the login timeout", self.paths.raw_file("api", SID).read_text(encoding="utf-8"))

    def test_session_start_prints_the_brief_before_the_commit_step(self) -> None:
        self.write_config_file()
        write_open(self.paths, OLD_HANDOFF)
        seen = []
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(self.payload(source="startup"))), \
                mock.patch("aiml.cli.finish_event", side_effect=lambda *a, **k: seen.append(out.getvalue())), \
                contextlib.redirect_stdout(out):
            code = main(["hook", "--agent", "claude-code", "--event", "session-start"])
        self.assertEqual(code, 0)
        self.assertEqual(seen, [out.getvalue()])
        envelope = json.loads(out.getvalue())["hookSpecificOutput"]
        self.assertEqual(envelope["hookEventName"], "SessionStart")
        self.assertIn("fix the login timeout", envelope["additionalContext"])

    def test_commit_step_gets_the_time_left_before_the_deadline(self) -> None:
        self.write_config_file()
        with mock.patch("aiml.cli.finish_event") as finish:
            self.assertEqual(self.run_hook("stop", self.payload(last_assistant_message="Done.")), (0, "{}\n"))
        event, config, budget = finish.call_args.args
        self.assertEqual((event.session_id, config.memory_root), (SID, self.root))
        self.assertGreater(budget, 1.0)
        self.assertLessEqual(budget, 2.0)

    def test_slow_commit_step_neither_delays_nor_duplicates_the_result(self) -> None:
        self.write_config_file()
        write_open(self.paths, OLD_HANDOFF)
        started = time.monotonic()
        with mock.patch("aiml.cli.HOOK_DEADLINE_SECONDS", 0.5), mock.patch("aiml.cli.finish_event", side_effect=slow):
            code, text = self.run_hook("session-start", self.payload(source="startup"))
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(code, 0)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn("hookSpecificOutput", json.loads(text))
        self.assertEqual(health.read_new_errors(self.paths), 0)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)

    def test_deadline_during_handling_prints_empty(self) -> None:
        self.write_config_file()
        started = time.monotonic()
        with mock.patch("aiml.cli.HOOK_DEADLINE_SECONDS", 0.3), mock.patch("aiml.cli.handle_event", side_effect=slow):
            self.assertEqual(self.run_hook("stop", self.payload()), (0, "{}\n"))
        self.assertLess(time.monotonic() - started, 3)
        self.assertIn("hook:stop _Deadline", self.paths.errors_log().read_text(encoding="utf-8"))

    def test_handler_code_cannot_swallow_the_deadline(self) -> None:
        self.write_config_file()
        with mock.patch("aiml.cli.HOOK_DEADLINE_SECONDS", 0.3), \
                mock.patch("aiml.cli.handle_event", side_effect=stubborn):
            self.assertEqual(self.run_hook("session-start", self.payload(source="startup")), (0, "{}\n"))

    def test_oversized_inject_prints_empty_and_logs(self) -> None:
        self.write_config_file()
        with mock.patch("aiml.cli.handle_event", return_value=HookResult(inject="x" * 9501)), \
                mock.patch("aiml.cli.finish_event") as finish:
            self.assertEqual(self.run_hook("session-start", self.payload(source="startup")), (0, "{}\n"))
        self.assertIn("hook:session-start AdapterError: injection of 9501 characters exceeds 9500",
                      self.paths.errors_log().read_text(encoding="utf-8"))
        finish.assert_not_called()
