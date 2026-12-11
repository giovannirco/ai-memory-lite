from __future__ import annotations

import multiprocessing
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional
from unittest import mock

from aiml import distill
from aiml.capture import append_event
from aiml.distill import QueueItem
from aiml.event import Event, EventKind, parse_ts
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


def claim_worker(root: str, results: Any) -> None:
    paths = MemoryPaths(root=Path(root))
    items = distill.claim_batch(paths, make_config(paths.root), BASE)
    results.put([item.session_id for item in items])


class ClaimTest(DistillTestCase):
    def fill(self, count: int) -> None:
        for index in range(1, count + 1):
            distill.enqueue(self.paths, KEY, "s%d" % index, stamp(index))

    def test_claim_hands_out_each_session_once(self) -> None:
        self.fill(5)
        first = distill.claim_batch(self.paths, self.config, BASE)
        second = distill.claim_batch(self.paths, self.config, BASE)
        third = distill.claim_batch(self.paths, self.config, BASE)
        self.assertEqual([item.session_id for item in first], ["s1", "s2", "s3"])
        self.assertEqual([item.session_id for item in second], ["s4", "s5"])
        self.assertEqual(third, [])

    def test_waiting_count_leaves_leased_out(self) -> None:
        self.fill(5)
        self.assertEqual(distill.waiting_count(self.paths, BASE), 5)
        distill.claim_batch(self.paths, self.config, BASE)
        self.assertEqual(distill.waiting_count(self.paths, BASE), 2)
        self.assertEqual(len(distill.read_queue(self.paths)), 5)

    def test_claim_expires_after_lease(self) -> None:
        self.fill(3)
        distill.claim_batch(self.paths, self.config, BASE)
        self.assertEqual(distill.waiting_count(self.paths, BASE + timedelta(minutes=29, seconds=59)), 0)
        self.assertEqual(distill.waiting_count(self.paths, BASE + timedelta(minutes=30)), 3)
        again = distill.claim_batch(self.paths, self.config, BASE + timedelta(minutes=30))
        self.assertEqual([item.session_id for item in again], ["s1", "s2", "s3"])

    def test_done_sessions_are_not_waiting(self) -> None:
        self.fill(2)
        distill.claim_batch(self.paths, self.config, BASE)
        distill.mark_done(self.paths, "s1", 9)
        self.assertEqual(distill.waiting_count(self.paths, BASE + timedelta(hours=2)), 1)

    def test_enqueue_is_refused_while_waiting_or_leased(self) -> None:
        self.fill(1)
        distill.claim_batch(self.paths, self.config, BASE)
        self.assertFalse(distill.enqueue(self.paths, KEY, "s1", stamp(600)))
        self.assertFalse(distill.enqueue(self.paths, KEY, "s1", stamp(3 * 3600)))
        self.assertEqual(self.queued_ids(), ["s1"])
        distill.mark_done(self.paths, "s1", 9)
        self.assertTrue(distill.enqueue(self.paths, KEY, "s1", stamp(4 * 3600)))

    def test_requeued_session_is_handed_out_again_at_once(self) -> None:
        self.fill(1)
        distill.claim_batch(self.paths, self.config, BASE)
        distill.mark_done(self.paths, "s1", 9)
        distill.enqueue(self.paths, KEY, "s1", stamp(60))
        self.assertEqual(distill.waiting_count(self.paths, BASE + timedelta(minutes=2)), 1)
        again = distill.claim_batch(self.paths, self.config, BASE + timedelta(minutes=2))
        self.assertEqual([item.session_id for item in again], ["s1"])

    def test_damaged_claims_file_counts_as_no_leases(self) -> None:
        self.fill(3)
        (self.paths.state_dir() / "distill-claims.json").write_text(
            '{"s1": {"claimed": "not a time"}, "s2": 7, "s3": {"context_events": 4}}')
        self.assertEqual(distill.waiting_count(self.paths, BASE), 3)
        self.assertEqual(len(distill.claim_batch(self.paths, self.config, BASE)), 3)

    def test_unreadable_claims_file_counts_as_no_leases(self) -> None:
        self.fill(3)
        (self.paths.state_dir() / "distill-claims.json").write_text("{broken")
        self.assertEqual(distill.waiting_count(self.paths, BASE), 3)
        self.assertEqual(len(distill.claim_batch(self.paths, self.config, BASE)), 3)

    def test_parallel_claims_do_not_overlap(self) -> None:
        self.fill(3)
        context = multiprocessing.get_context("spawn")
        results = context.Queue()
        workers = [context.Process(target=claim_worker, args=(str(self.paths.root), results)) for _ in range(4)]
        for worker in workers:
            worker.start()
        batches = [results.get(timeout=60) for _ in workers]
        for worker in workers:
            worker.join(60)
        handed_out = sorted(session_id for batch in batches for session_id in batch)
        self.assertEqual(handed_out, ["s1", "s2", "s3"])


class InstructionTest(unittest.TestCase):
    def test_stop_check_text(self) -> None:
        state = {}
        self.assertEqual(
            distill.stop_check(state, 2),
            "ai-memory-lite: 2 finished sessions are waiting to be distilled. Run the memory-distill skill now "
            "in the background, then continue or finish as you were.",
        )
        self.assertEqual(state, {})

    def test_stop_check_silent_when_empty_or_already_requested(self) -> None:
        self.assertIsNone(distill.stop_check({}, 0))
        self.assertIsNone(distill.stop_check({"distill_requested": True}, 2))
        self.assertIsNotNone(distill.stop_check({"distill_requested": False}, 2))

    def test_brief_instruction_text(self) -> None:
        self.assertIsNone(distill.brief_instruction(0))
        self.assertEqual(
            distill.brief_instruction(3),
            "ai-memory-lite: 3 finished sessions are waiting to be distilled. Run the memory-distill skill now "
            "in the background, then carry on with the user's request.",
        )


def store_session(paths: MemoryPaths, project_key: str, events: List[Event]) -> None:
    for event in events:
        append_event(paths, project_key, event)
    last = parse_ts(events[-1].ts).timestamp()
    os.utime(str(paths.raw_file(project_key, events[0].session_id)), (last, last))


class SweepTest(DistillTestCase):
    def test_idle_session_without_end_is_queued(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20))
        now = BASE + timedelta(seconds=140, minutes=30)
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, now), 1)
        self.assertEqual(
            distill.read_queue(self.paths),
            [QueueItem(project_key=KEY, session_id="s1", enqueued="2026-12-10T14:32:20Z")],
        )

    def test_active_session_is_left_alone(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20))
        now = BASE + timedelta(seconds=140 + 1799)
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, now), 0)
        self.assertEqual(self.queued_ids(), [])

    def test_second_sweep_does_not_queue_again(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20))
        now = BASE + timedelta(hours=1)
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, now), 1)
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, now + timedelta(hours=1)), 0)
        self.assertEqual(self.queued_ids(), ["s1"])

    def test_session_queued_at_end_is_not_queued_again(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20))
        distill.enqueue(self.paths, KEY, "s1", stamp(160))
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=1)), 0)
        self.assertEqual(self.queued_ids(), ["s1"])

    def test_leased_session_is_not_queued_again(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20))
        distill.enqueue(self.paths, KEY, "s1", stamp(160))
        distill.claim_batch(self.paths, self.config, BASE + timedelta(seconds=3000))
        store_session(self.paths, KEY, make_events(20, 1, start=3100))
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=2)), 0)
        self.assertEqual(len(distill.read_queue(self.paths)), 1)

    def test_processed_session_without_new_events_is_not_queued_again(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20))
        distill.enqueue(self.paths, KEY, "s1", stamp(160))
        distill.mark_done(self.paths, "s1", 8)
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=1)), 0)
        self.assertEqual(self.queued_ids(), [])

    def test_processed_session_with_few_new_events_is_not_queued_again(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20))
        distill.enqueue(self.paths, KEY, "s1", stamp(160))
        distill.mark_done(self.paths, "s1", 8)
        store_session(self.paths, KEY, make_events(7, 60, start=4000))
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=3)), 0)
        self.assertEqual(self.queued_ids(), [])

    def test_processed_session_with_enough_new_events_is_queued_again(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20))
        distill.enqueue(self.paths, KEY, "s1", stamp(160))
        distill.mark_done(self.paths, "s1", 8)
        store_session(self.paths, KEY, make_events(8, 1, start=4000))
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=3)), 1)
        self.assertEqual(self.queued_ids(), ["s1"])
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=4)), 0)

    def test_short_idle_session_is_not_queued(self) -> None:
        store_session(self.paths, KEY, make_events(3, 20))
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=1)), 0)

    def test_subagent_only_session_is_not_queued(self) -> None:
        store_session(self.paths, KEY, make_events(12, 20, subagent_id="a1"))
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=1)), 0)

    def test_sessions_outside_the_window_are_not_read(self) -> None:
        self.assertEqual(distill.SWEEP_WINDOW_DAYS, 7)
        store_session(self.paths, KEY, make_events(8, 20))
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(days=8)), 0)
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(days=6)), 1)

    def test_every_project_is_swept(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20, session_id="s1"))
        store_session(self.paths, "web", make_events(8, 20, session_id="s2"))
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=1)), 2)
        self.assertEqual(
            sorted((item.project_key, item.session_id) for item in distill.read_queue(self.paths)),
            [("acme-api", "s1"), ("web", "s2")],
        )

    def test_damaged_raw_file_does_not_raise(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20))
        append_line(self.paths.raw_file(KEY, "s1"), "{broken")
        last = BASE.timestamp() + 140
        os.utime(str(self.paths.raw_file(KEY, "s1")), (last, last))
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=1)), 1)

    def test_stop_at_already_past_queues_nothing_and_logs_once(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20, session_id="s1"))
        store_session(self.paths, KEY, make_events(8, 20, session_id="s2"))
        swept = distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=1),
                                            stop_at=time.monotonic() - 1)
        self.assertEqual(swept, 0)
        self.assertEqual(self.queued_ids(), [])
        lines = self.paths.errors_log().read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("distill.sweep", lines[0])

    def test_processed_session_with_few_new_lines_is_not_parsed(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20))
        distill.enqueue(self.paths, KEY, "s1", stamp(160))
        distill.mark_done(self.paths, "s1", 8)
        store_session(self.paths, KEY, make_events(7, 60, start=4000))
        with mock.patch("aiml.capture.read_events") as read_events:
            swept = distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=3))
        self.assertEqual(swept, 0)
        read_events.assert_not_called()

    def test_raw_file_linked_outside_the_root_is_skipped(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20, session_id="s1"))
        outside = self.base / "outside.jsonl"
        outside.write_bytes(self.paths.raw_file(KEY, "s1").read_bytes())
        last = BASE.timestamp() + 140
        os.utime(str(outside), (last, last))
        (self.paths.raw_dir(KEY) / "s2.jsonl").symlink_to(outside)
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=1)), 1)
        self.assertEqual(self.queued_ids(), ["s1"])

    def test_stop_at_already_past_confines_no_raw_file(self) -> None:
        for index in range(5):
            store_session(self.paths, KEY, make_events(8, 20, session_id="s%d" % index))
        with mock.patch.object(MemoryPaths, "raw_file", autospec=True,
                               side_effect=MemoryPaths.raw_file) as raw_file:
            swept = distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=1),
                                                stop_at=time.monotonic() - 1)
        self.assertEqual(swept, 0)
        raw_file.assert_not_called()
        self.assertEqual(len(self.paths.errors_log().read_text(encoding="utf-8").splitlines()), 1)

    def test_old_and_waiting_raw_files_are_not_confined(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20, session_id="s1"))
        store_session(self.paths, KEY, make_events(8, 20, session_id="s2", start=8 * 86400))
        distill.enqueue(self.paths, KEY, "s2", stamp(8 * 86400 + 160))
        with mock.patch.object(MemoryPaths, "raw_file", autospec=True,
                               side_effect=MemoryPaths.raw_file) as raw_file:
            swept = distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(days=8, hours=1))
        self.assertEqual(swept, 0)
        raw_file.assert_not_called()

    def test_raw_file_larger_than_one_chunk_is_counted_whole(self) -> None:
        events = make_events(8, 20)
        events[3] = Event(kind=EventKind.USER_PROMPT, agent="claude-code", session_id="s1", cwd="/w/api",
                          ts=stamp(60), text="x" * (3 * 1024 * 1024))
        store_session(self.paths, KEY, events)
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=1)), 1)
        self.assertEqual(self.queued_ids(), ["s1"])

    def test_projects_folder_linked_outside_the_root_does_not_stop_the_sweep(self) -> None:
        store_session(self.paths, KEY, make_events(8, 20, session_id="s1"))
        projects = self.paths.root / "projects"
        if projects.exists():
            projects.rename(self.base / "outside-projects")
        else:
            (self.base / "outside-projects").mkdir()
        projects.symlink_to(self.base / "outside-projects", target_is_directory=True)
        self.assertEqual(distill.sweep_idle_sessions(self.paths, self.config, BASE + timedelta(hours=1)), 1)
        self.assertEqual(self.queued_ids(), ["s1"])


class SweepLatencyTest(DistillTestCase):
    def test_sweep_of_ten_thousand_raw_files_stays_within_its_cap(self) -> None:
        for project in range(20):
            raw_dir = self.paths.raw_dir("p%d" % project)
            raw_dir.mkdir(parents=True)
            for session in range(500):
                (raw_dir / ("s%d.jsonl" % session)).write_bytes(b"")
        now = datetime.now(timezone.utc)
        started = time.monotonic()
        distill.sweep_idle_sessions(self.paths, self.config, now, stop_at=started + 0.3)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)
