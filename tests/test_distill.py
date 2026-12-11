from __future__ import annotations

import multiprocessing
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional

from aiml import distill
from aiml.distill import QueueItem
from aiml.event import Event, EventKind
from aiml.storage import ConfinementError, MemoryPaths, append_line
from tests.support import isolate_environment, make_config, make_memory_root

BASE = datetime(2026, 12, 10, 14, 0, 0, tzinfo=timezone.utc)
KEY = "acme-api"


def stamp(offset_seconds: int) -> str:
    return (BASE + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_events(count: int, seconds_apart: int = 20, session_id: str = "s1", subagent_id: Optional[str] = None,
                start: int = 0, label: str = "prompt") -> List[Event]:
    return [
        Event(kind=EventKind.USER_PROMPT, agent="claude-code", session_id=session_id, cwd="/w/api",
              ts=stamp(start + index * seconds_apart), text="%s %d" % (label, index), subagent_id=subagent_id)
        for index in range(count)
    ]


def enqueue_worker(root: str, session_id: str, results: Any) -> None:
    results.put(distill.enqueue(MemoryPaths(root=Path(root)), KEY, session_id, stamp(0)))


class DistillTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.base = isolate_environment(self)
        self.paths = make_memory_root(self.base / "memory", git=False)
        self.config = make_config(self.paths.root)
        self.queue_file = self.paths.state_dir() / "distill-queue.jsonl"
        self.done_file = self.paths.state_dir() / "distilled.jsonl"

    def queued_ids(self) -> List[str]:
        return [item.session_id for item in distill.read_queue(self.paths)]


class ShouldEnqueueTest(DistillTestCase):
    def test_long_session_qualifies(self) -> None:
        self.assertTrue(distill.should_enqueue(make_events(8, 20), self.config))

    def test_exactly_two_minutes_qualifies(self) -> None:
        self.assertTrue(distill.should_enqueue(make_events(9, 15), self.config))

    def test_too_few_events(self) -> None:
        self.assertFalse(distill.should_enqueue(make_events(7, 60), self.config))

    def test_too_short(self) -> None:
        self.assertFalse(distill.should_enqueue(make_events(8, 17), self.config))

    def test_no_events(self) -> None:
        self.assertFalse(distill.should_enqueue([], self.config))

    def test_subagent_events_do_not_count(self) -> None:
        self.assertFalse(distill.should_enqueue(make_events(12, 20, subagent_id="a1"), self.config))
        mixed = make_events(7, 30) + make_events(5, 30, subagent_id="a1", start=300)
        self.assertFalse(distill.should_enqueue(mixed, self.config))

    def test_housekeeping_replies_do_not_count(self) -> None:
        replies = [
            Event(kind=EventKind.ASSISTANT_TEXT, agent="claude-code", session_id="s1", cwd="/w/api",
                  ts=stamp(400 + index), text="ok", stop_hook_active=True)
            for index in range(3)
        ]
        self.assertFalse(distill.should_enqueue(make_events(7, 30) + replies, self.config))
        self.assertEqual(distill.main_event_count(make_events(7, 30) + replies), 7)

    def test_main_event_count(self) -> None:
        events = make_events(7, 30) + make_events(5, 30, subagent_id="a1", start=300)
        self.assertEqual(distill.main_event_count(events), 7)
        self.assertEqual(distill.main_event_count([]), 0)

    def test_already_seen_needs_eight_more_events_and_no_duration(self) -> None:
        events = make_events(20, 1)
        self.assertFalse(distill.should_enqueue(events, self.config))
        self.assertTrue(distill.should_enqueue(events, self.config, already_seen=12))
        self.assertFalse(distill.should_enqueue(events, self.config, already_seen=13))
        self.assertFalse(distill.should_enqueue(events, self.config, already_seen=20))
        self.assertFalse(distill.should_enqueue(events, self.config, already_seen=25))


class QueueTest(DistillTestCase):
    def test_enqueue_once(self) -> None:
        self.assertTrue(distill.enqueue(self.paths, KEY, "s1", stamp(0)))
        self.assertFalse(distill.enqueue(self.paths, KEY, "s1", stamp(60)))
        self.assertEqual(distill.read_queue(self.paths), [QueueItem(project_key=KEY, session_id="s1", enqueued=stamp(0))])

    def test_empty_queue_when_no_file(self) -> None:
        self.assertEqual(distill.read_queue(self.paths), [])
        self.assertEqual(distill.events_seen(self.paths, "s1"), 0)

    def test_mark_done_clears_the_entry_and_records_the_count(self) -> None:
        distill.enqueue(self.paths, KEY, "s1", stamp(0))
        self.assertTrue(distill.mark_done(self.paths, "s1", 10))
        self.assertFalse(distill.mark_done(self.paths, "s1", 11))
        self.assertFalse(distill.mark_done(self.paths, "never-queued", 3))
        self.assertEqual(distill.read_queue(self.paths), [])
        self.assertEqual(distill.events_seen(self.paths, "s1"), 10)
        self.assertEqual(distill.events_seen(self.paths, "never-queued"), 0)

    def test_processed_session_can_be_queued_again(self) -> None:
        distill.enqueue(self.paths, KEY, "s1", stamp(0))
        distill.mark_done(self.paths, "s1", 10)
        self.assertTrue(distill.enqueue(self.paths, KEY, "s1", stamp(600)))
        self.assertFalse(distill.enqueue(self.paths, KEY, "s1", stamp(660)))
        self.assertEqual(self.queued_ids(), ["s1"])
        self.assertEqual(distill.events_seen(self.paths, "s1"), 10)
        self.assertTrue(distill.mark_done(self.paths, "s1", 25))
        self.assertEqual(self.queued_ids(), [])
        self.assertEqual(distill.events_seen(self.paths, "s1"), 25)

    def test_requeue_is_visible_whatever_the_clocks_say(self) -> None:
        distill.enqueue(self.paths, KEY, "s1", "2099-01-01T00:00:00Z")
        self.assertTrue(distill.mark_done(self.paths, "s1", 10))
        self.assertEqual(self.queued_ids(), [])
        self.assertTrue(distill.enqueue(self.paths, KEY, "s1", "2020-01-01T00:00:00Z"))
        self.assertEqual(distill.read_queue(self.paths),
                         [QueueItem(project_key=KEY, session_id="s1", enqueued="2099-01-01T00:00:01Z")])
        self.assertTrue(distill.mark_done(self.paths, "s1", 20))
        self.assertEqual(self.queued_ids(), [])
        self.assertEqual(distill.events_seen(self.paths, "s1"), 20)

    def test_next_batch_limit_and_oldest_first(self) -> None:
        for session_id, offset in (("s3", 300), ("s1", 100), ("s5", 500), ("s2", 200), ("s4", 400)):
            distill.enqueue(self.paths, KEY, session_id, stamp(offset))
        self.assertEqual([item.session_id for item in distill.next_batch(self.paths, self.config)], ["s1", "s2", "s3"])
        two = make_config(self.paths.root, distill_max_sessions_per_run=2)
        self.assertEqual([item.session_id for item in distill.next_batch(self.paths, two)], ["s1", "s2"])
        self.assertEqual(len(distill.read_queue(self.paths)), 5)

    def test_damaged_lines_are_skipped(self) -> None:
        distill.enqueue(self.paths, KEY, "s1", stamp(0))
        for line in (
            "{not json",
            "[1, 2]",
            '{"enqueued": "yesterday", "project_key": "acme-api", "session_id": "badts"}',
            '{"enqueued": "2026-12-10T14:00:00Z", "project_key": "../etc", "session_id": "escape1"}',
            '{"enqueued": "2026-12-10T14:00:00Z", "project_key": "acme-api", "session_id": "a/b"}',
            '{"enqueued": "2026-12-10T14:00:00Z", "project_key": "acme-api"}',
        ):
            append_line(self.queue_file, line)
        distill.enqueue(self.paths, KEY, "s2", stamp(60))
        for line in (
            "{not json",
            '{"session_id": "s1"}',
            '{"done": "yesterday", "events_seen": 3, "session_id": "s1"}',
            '{"done": "2099-01-01T00:00:00Z", "events_seen": "many", "session_id": "s1"}',
            '{"done": "2099-01-01T00:00:00Z", "events_seen": true, "session_id": "s1"}',
            '{"done": "2099-01-01T00:00:00Z", "events_seen": -1, "session_id": "s1"}',
        ):
            append_line(self.done_file, line)
        self.assertEqual(self.queued_ids(), ["s1", "s2"])
        self.assertEqual(distill.events_seen(self.paths, "s1"), 0)
        self.assertTrue(distill.mark_done(self.paths, "s1", 4))
        self.assertEqual(self.queued_ids(), ["s2"])
        self.assertEqual(distill.events_seen(self.paths, "s1"), 4)

    def test_queue_file_linked_outside_the_root_is_refused(self) -> None:
        outside = self.base / "outside.jsonl"
        self.queue_file.symlink_to(outside)
        with self.assertRaises(ConfinementError):
            distill.enqueue(self.paths, KEY, "s1", stamp(0))
        self.assertFalse(outside.exists())


class ConcurrentEnqueueTest(DistillTestCase):
    def run_workers(self, session_ids: List[str]) -> List[bool]:
        context = multiprocessing.get_context("spawn")
        results = context.Queue()
        workers = [
            context.Process(target=enqueue_worker, args=(str(self.paths.root), session_id, results))
            for session_id in session_ids
        ]
        for worker in workers:
            worker.start()
        outcomes = [results.get(timeout=60) for _ in workers]
        for worker in workers:
            worker.join(60)
        return outcomes

    def test_same_session_from_many_processes_is_queued_once(self) -> None:
        outcomes = self.run_workers(["s1"] * 8)
        self.assertEqual(sorted(outcomes), [False] * 7 + [True])
        self.assertEqual(self.queued_ids(), ["s1"])

    def test_distinct_sessions_from_many_processes_all_land(self) -> None:
        session_ids = ["s%d" % index for index in range(8)]
        self.assertEqual(self.run_workers(session_ids), [True] * 8)
        self.assertEqual(sorted(self.queued_ids()), session_ids)

    def test_processed_session_from_many_processes_is_requeued_once(self) -> None:
        distill.enqueue(self.paths, KEY, "s1", stamp(0))
        distill.mark_done(self.paths, "s1", 10)
        outcomes = self.run_workers(["s1"] * 8)
        self.assertEqual(sorted(outcomes), [False] * 7 + [True])
        self.assertEqual(self.queued_ids(), ["s1"])
