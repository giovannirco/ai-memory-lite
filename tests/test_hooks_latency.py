from __future__ import annotations

import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import List

from aiml import hooks, worklog
from aiml.adapters.claude_code import ClaudeCodeAdapter
from aiml.event import Event, EventKind
from aiml.identity import MARKER_FILENAME
from aiml.storage import update_json
from tests import support
from tests.worklog_fixtures import add_events, make_event, make_paths, make_repo_with_commit, make_worklog_config

SESSIONS = 30
EVENTS_PER_SESSION = 300
ASSISTANT_TEXT_BOUND_SECONDS = 1.2
SESSION_START_BOUND_SECONDS = 1.8
DAY_START = datetime(2026, 3, 10, 8, 0, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 3, 10, 16, 0, 0, tzinfo=timezone.utc)
SPAN_SECONDS = 4 * 3600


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


if __name__ == "__main__":
    unittest.main()
