from __future__ import annotations

import dataclasses
import json
import re
import unittest
from datetime import datetime, timezone

from aiml.event import SESSION_ID_PATTERN, Event, EventKind, event_from_json, event_to_json, parse_ts, utc_now

PROMPT = Event(
    kind=EventKind.USER_PROMPT,
    agent="claude-code",
    session_id="abc",
    cwd="/w/api",
    ts="2026-12-10T14:03:22Z",
    text="fix the login timeout",
)


class TimestampTests(unittest.TestCase):
    def test_utc_now_has_second_precision_and_z_suffix(self) -> None:
        self.assertRegex(utc_now(), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def test_parse_ts_returns_an_aware_utc_datetime(self) -> None:
        self.assertEqual(parse_ts("2026-12-10T14:03:22Z"), datetime(2026, 12, 10, 14, 3, 22, tzinfo=timezone.utc))
        self.assertEqual(parse_ts(utc_now()).tzinfo, timezone.utc)

    def test_parse_ts_rejects_other_formats(self) -> None:
        for bad in ("2026-12-10T14:03:22", "2026-12-10 14:03:22Z", "2026-12-10T14:03:22.123Z", "2026-12-10", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_ts(bad)


class EventJsonTests(unittest.TestCase):
    def test_line_matches_the_documented_format(self) -> None:
        self.assertEqual(
            event_to_json(PROMPT),
            '{"agent":"claude-code","cwd":"/w/api","kind":"user_prompt","session_id":"abc",'
            '"text":"fix the login timeout","ts":"2026-12-10T14:03:22Z"}',
        )

    def test_kind_values(self) -> None:
        self.assertEqual(
            [kind.value for kind in EventKind],
            ["session_start", "user_prompt", "tool_result", "assistant_text", "pre_compact", "session_end"],
        )

    def test_every_field_round_trips(self) -> None:
        event = Event(
            kind=EventKind.TOOL_RESULT,
            agent="claude-code",
            session_id="A-b_9",
            cwd="/w/api",
            ts="2026-12-10T14:03:22Z",
            source="startup",
            text="linha 1\nlinha 2 — ação",
            tool="Edit",
            tool_ok=False,
            file_path="src/login.py",
            subagent_id="agent-7",
            stop_hook_active=True,
        )
        line = event_to_json(event)
        self.assertNotIn("\n", line)
        self.assertIn("ação", line)
        self.assertEqual(event_from_json(line), event)
        self.assertEqual(list(json.loads(line)), sorted(json.loads(line)))

    def test_false_stop_hook_active_and_none_fields_are_omitted(self) -> None:
        keys = set(json.loads(event_to_json(PROMPT)))
        self.assertEqual(keys, {"agent", "cwd", "kind", "session_id", "text", "ts"})
        self.assertFalse(event_from_json(event_to_json(PROMPT)).stop_hook_active)

    def test_unknown_keys_are_ignored(self) -> None:
        data = json.loads(event_to_json(PROMPT))
        data["added_later"] = 1
        self.assertEqual(event_from_json(json.dumps(data)), PROMPT)

    def test_bad_lines_raise_value_error(self) -> None:
        good = json.loads(event_to_json(PROMPT))
        bad_lines = ["", "not json", "[]", '"text"', "null"]
        for key in ("kind", "agent", "session_id", "cwd", "ts"):
            bad_lines.append(json.dumps({k: v for k, v in good.items() if k != key}))
        wrong = (("kind", "nope"), ("ts", "yesterday"), ("session_id", "../x"), ("text", 5), ("tool_ok", "yes"))
        for key, value in wrong + (("cwd", None), ("stop_hook_active", "no")):
            bad_lines.append(json.dumps(dict(good, **{key: value})))
        for line in bad_lines:
            with self.subTest(line=line):
                with self.assertRaises(ValueError):
                    event_from_json(line)


class EventValidationTests(unittest.TestCase):
    def test_session_id_pattern(self) -> None:
        self.assertEqual(SESSION_ID_PATTERN, r"^[A-Za-z0-9_-]{1,128}$")
        self.assertIsNotNone(re.match(SESSION_ID_PATTERN, "3b58f2d3-c1ac-81b2-b387-dd04ff9a3d11"))

    def test_constructor_rejects_unsafe_session_ids_and_bad_timestamps(self) -> None:
        for session_id in ("", "../x", "a/b", "a b", "a.b", "x" * 129, "abc\n"):
            with self.subTest(session_id=session_id):
                with self.assertRaises(ValueError):
                    dataclasses.replace(PROMPT, session_id=session_id)
        with self.assertRaises(ValueError):
            dataclasses.replace(PROMPT, ts="now")


if __name__ == "__main__":
    unittest.main()
