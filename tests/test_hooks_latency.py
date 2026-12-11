from __future__ import annotations

import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import List

from aiml import distill, hooks, worklog
from aiml.adapters.claude_code import ClaudeCodeAdapter
from aiml.event import Event, EventKind, event_to_json
from aiml.identity import MARKER_FILENAME
from aiml.storage import ensure_dir, update_json
from tests import support
from tests.worklog_fixtures import add_events, make_event, make_paths, make_repo_with_commit, make_worklog_config

SESSIONS = 30
EVENTS_PER_SESSION = 300
ASSISTANT_TEXT_BOUND_SECONDS = 1.2
SESSION_START_BOUND_SECONDS = 1.8
DAY_START = datetime(2026, 3, 10, 8, 0, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 3, 10, 16, 0, 0, tzinfo=timezone.utc)
SPAN_SECONDS = 4 * 3600
SWEEP_DAYS = 7
SHORT_SESSIONS = 10000
SHORT_SESSION_EVENTS = 10
SWEEP_STARTS_TO_FINISH = 60


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class BusyWorklogDayLatencyTests(unittest.TestCase):
    def setUp(self) -> None:
        base = support.isolate_environment(self)
        repo = make_repo_with_commit(base / "notes")
        self.config = make_worklog_config(base, worklog_root=repo / "log")
        self.paths = make_paths(self.config)
        work = base / "work" / "api"
        (work / ".git").mkdir(parents=True)
        (work / MARKER_FILENAME).write_text(json.dumps({"project": "api", "capture": True}), encoding="utf-8")
        self.cwd = str(work)
        self.adapter = ClaudeCodeAdapter(home=base)
        last = None
        for number in range(SESSIONS):
            last = self._busy_session("s%02d" % number)
        assert last is not None
        hooks.finish_event(last, self.config, 30.0)
        worklog.write_day_file(self.paths, self.config, NOW.date())
        self.assertTrue(worklog.day_dir(repo / "log", NOW.date()).is_dir())

    def _event(self, kind: EventKind, moment: datetime, session_id: str, **fields: object) -> Event:
        return make_event(kind, stamp(moment), session_id=session_id, cwd=self.cwd, **fields)

    def _busy_session(self, session_id: str) -> Event:
        hooks.handle_event(self._event(EventKind.SESSION_START, DAY_START, session_id, source="startup"), self.config)
        events: List[Event] = []
        for index in range(EVENTS_PER_SESSION - 2):
            moment = DAY_START + timedelta(seconds=SPAN_SECONDS * index // EVENTS_PER_SESSION)
            if index % 3 == 0:
                events.append(self._event(EventKind.USER_PROMPT, moment, session_id,
                                          text="Fix the login timeout in module %d " % index + "x" * 200))
            elif index % 3 == 1:
                events.append(self._event(EventKind.TOOL_RESULT, moment, session_id, tool="Edit", tool_ok=True,
                                          file_path="src/file_%d.py" % (index % 40), text="edited " + "y" * 300))
            else:
                events.append(self._event(EventKind.ASSISTANT_TEXT, moment, session_id,
                                          text="Done with step %d. " % index + "z" * 300))
        add_events(self.paths, "api", events)
        last = self._event(EventKind.ASSISTANT_TEXT, DAY_START + timedelta(seconds=SPAN_SECONDS), session_id,
                           text="Finished.")
        hooks.handle_event(last, self.config)
        update_json(self.paths.session_state_file(session_id), {"last_stop_block_ts": None})
        return last

    def _timed(self, event: Event, event_name: str) -> float:
        begin = time.monotonic()
        result = hooks.handle_event(event, self.config, 2.0)
        output = self.adapter.render(event_name, result)
        elapsed = time.monotonic() - begin
        if event.kind is EventKind.ASSISTANT_TEXT:
            self.assertIsNotNone(result.block_stop_reason)
            self.assertIn('"decision": "block"', output)
        else:
            self.assertIn("additionalContext", output)
        return elapsed

    def test_stop_and_brief_stay_inside_their_bounds(self) -> None:
        replies = [self._timed(self._event(EventKind.ASSISTANT_TEXT, NOW, "s%02d" % number, text="All done."), "stop")
                   for number in range(3)]
        starts = [self._timed(self._event(EventKind.SESSION_START, NOW, "n%02d" % number, source="startup"),
                              "session-start") for number in range(3)]
        self.assertLess(sorted(replies)[1], ASSISTANT_TEXT_BOUND_SECONDS)
        self.assertLess(sorted(starts)[1], SESSION_START_BOUND_SECONDS)


class SweepLatencyTests(unittest.TestCase):
    def setUp(self) -> None:
        base = support.isolate_environment(self)
        self.paths = support.make_memory_root(base / "memory")
        self.config = support.make_config(self.paths.root, capture_roots=(base / "work",))
        work = base / "work" / "api"
        (work / ".git").mkdir(parents=True)
        (work / MARKER_FILENAME).write_text(json.dumps({"project": "api", "capture": True}), encoding="utf-8")
        self.cwd = str(work)
        self.adapter = ClaudeCodeAdapter(home=base)
        ensure_dir(self.paths.raw_dir("api"))
        for day in range(SWEEP_DAYS):
            start = NOW - timedelta(days=day + 1)
            for number in range(SESSIONS):
                session_id = "d%dp%02d" % (day, number)
                self._write_raw(session_id, start, EVENTS_PER_SESSION, SPAN_SECONDS)
                self.assertTrue(distill.enqueue(self.paths, "api", session_id, stamp(start)))
                self.assertTrue(distill.mark_done(self.paths, session_id, EVENTS_PER_SESSION // 3))
        for number in range(SHORT_SESSIONS):
            start = NOW - timedelta(days=1 + number % SWEEP_DAYS, minutes=number % 600)
            self._write_raw("q%05d" % number, start, SHORT_SESSION_EVENTS, 60)

    def _write_raw(self, session_id: str, start: datetime, count: int, span_seconds: int) -> None:
        lines = []
        for index in range(count):
            moment = start + timedelta(seconds=span_seconds * index // count)
            kind = EventKind.USER_PROMPT if index % 2 == 0 else EventKind.ASSISTANT_TEXT
            event = make_event(kind, stamp(moment), session_id=session_id, cwd=self.cwd,
                               text="Fix the login timeout in module %d " % index + "x" * 200,
                               subagent_id="a1" if count == EVENTS_PER_SESSION and index % 3 else None)
            lines.append(event_to_json(event) + "\n")
        raw_file = self.paths.raw_file("api", session_id)
        raw_file.write_text("".join(lines), encoding="utf-8")
        last = (start + timedelta(seconds=span_seconds)).timestamp()
        os.utime(raw_file, (last, last))

    def _timed(self, event: Event) -> float:
        begin = time.monotonic()
        result = hooks.handle_event(event, self.config, 2.0)
        self.adapter.render("session-start", result)
        return time.monotonic() - begin

    def _incomplete(self) -> object:
        return json.loads(self.paths.health_file().read_text(encoding="utf-8")).get("distill_sweep_incomplete")

    def test_session_start_with_a_large_raw_store_stays_inside_its_bound(self) -> None:
        starts = [self._timed(make_event(EventKind.SESSION_START, stamp(NOW), session_id="n%02d" % number,
                                         cwd=self.cwd, source="startup")) for number in range(3)]
        self.assertLess(sorted(starts)[1], SESSION_START_BOUND_SECONDS)
        self.assertIsNotNone(self._incomplete())
        for number in range(3, SWEEP_STARTS_TO_FINISH):
            if self._incomplete() is None:
                break
            self.assertLess(self._timed(make_event(EventKind.SESSION_START, stamp(NOW), session_id="n%02d" % number,
                                                   cwd=self.cwd, source="startup")), SESSION_START_BOUND_SECONDS)
        self.assertIsNone(self._incomplete())
        self.assertEqual(distill.read_queue(self.paths), [])
        self.assertFalse(self.paths.errors_log().exists())


QUEUE_FILE_LINES = 10000
QUEUE_STOP_BOUND_SECONDS = 0.15
QUEUE_START_BOUND_SECONDS = 0.4


class QueueFileLatencyTests(unittest.TestCase):
    def setUp(self) -> None:
        base = support.isolate_environment(self)
        self.paths = support.make_memory_root(base / "memory")
        self.config = support.make_config(self.paths.root, capture_roots=(base / "work",))
        work = base / "work" / "api"
        (work / ".git").mkdir(parents=True)
        (work / MARKER_FILENAME).write_text(json.dumps({"project": "api", "capture": True}), encoding="utf-8")
        self.cwd = str(work)
        queued = []
        done = []
        for number in range(QUEUE_FILE_LINES):
            moment = NOW - timedelta(days=400) + timedelta(minutes=number)
            session_id = "old%05d" % number
            queued.append(json.dumps({"enqueued": stamp(moment), "project_key": "api", "session_id": session_id}))
            done.append(json.dumps({"done": stamp(moment + timedelta(seconds=30)), "events_seen": 12,
                                    "session_id": session_id}))
        state = self.paths.state_dir()
        ensure_dir(state)
        (state / "distill-queue.jsonl").write_text("\n".join(queued) + "\n", encoding="utf-8")
        (state / "distilled.jsonl").write_text("\n".join(done) + "\n", encoding="utf-8")
        hooks.handle_event(make_event(EventKind.SESSION_START, stamp(NOW), session_id="live", cwd=self.cwd,
                                      source="startup"), self.config)

    def _timed(self, event: Event) -> float:
        begin = time.monotonic()
        hooks.handle_event(event, self.config, 2.0)
        return time.monotonic() - begin

    def test_stop_and_session_start_stay_fast_with_ten_thousand_queue_lines(self) -> None:
        stops = [self._timed(make_event(EventKind.ASSISTANT_TEXT, stamp(NOW + timedelta(seconds=number)),
                                        session_id="live", cwd=self.cwd, text="done")) for number in range(3)]
        starts = [self._timed(make_event(EventKind.SESSION_START, stamp(NOW), session_id="n%02d" % number,
                                         cwd=self.cwd, source="startup")) for number in range(3)]
        self.assertEqual(distill.read_queue(self.paths), [])
        self.assertLess(sorted(stops)[1], QUEUE_STOP_BOUND_SECONDS)
        self.assertLess(sorted(starts)[1], QUEUE_START_BOUND_SECONDS)


if __name__ == "__main__":
    unittest.main()
