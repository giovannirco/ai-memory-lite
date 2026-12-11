from __future__ import annotations

import contextlib
import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Tuple
from unittest import mock

from aiml import cli, distill, health, pages
from aiml.adapters.claude_code import ClaudeCodeAdapter
from aiml.brief import UNTRUSTED_CLOSE, UNTRUSTED_OPEN
from aiml.pages import Page
from aiml.redact import Redactor
from tests.memory_fixture import MemoryFixture
from tests.support import isolate_environment, make_config, make_memory_root, write_config_file
from tests.test_cli_pages import NOTE_TEXT, enter_work, run_main
from tests.test_distill import make_events, stamp, store_session


def context_of(out: str) -> Dict[str, Any]:
    start = out.index(UNTRUSTED_OPEN) + len(UNTRUSTED_OPEN)
    return json.loads(out[start:out.rindex(UNTRUSTED_CLOSE)])


class CliCase(unittest.TestCase):
    def setUp(self) -> None:
        self.base = isolate_environment(self)
        self.paths = make_memory_root(self.base / "memory")
        self.config = make_config(self.paths.root)
        write_config_file(self.base / "config.json", self.config)

    def run_cli(self, *argv: str) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class DistillCommandTest(CliCase):
    def setUp(self) -> None:
        super().setUp()
        distill.enqueue(self.paths, "acme-api", "s1", "2026-12-10T14:00:00Z")
        distill.enqueue(self.paths, "web", "s2", "2026-12-10T14:05:00Z")

    def leases(self) -> Dict[str, str]:
        code, out, _ = self.run_cli("distill", "next", "--json")
        self.assertEqual(code, 0)
        return {item["session_id"]: item["lease"] for item in json.loads(out)}

    def test_next_json_leases_the_batch(self) -> None:
        code, out, _ = self.run_cli("distill", "next", "--json")
        self.assertEqual(code, 0)
        listed = json.loads(out)
        tokens = [item.pop("lease") for item in listed]
        self.assertEqual(listed, [
            {"enqueued": "2026-12-10T14:00:00Z", "project_key": "acme-api", "session_id": "s1"},
            {"enqueued": "2026-12-10T14:05:00Z", "project_key": "web", "session_id": "s2"},
        ])
        for token in tokens:
            self.assertRegex(token, r"^[A-Za-z0-9._-]+$")
        code, out, _ = self.run_cli("distill", "next", "--json")
        self.assertEqual((code, json.loads(out)), (0, []))

    def test_next_plain(self) -> None:
        code, out, _ = self.run_cli("distill", "next")
        self.assertEqual(code, 0)
        lines = [line.split(" ") for line in out.splitlines()]
        self.assertEqual([line[:2] for line in lines], [["acme-api", "s1"], ["web", "s2"]])
        self.assertTrue(all(len(line) == 3 and line[2] for line in lines))
        code, out, _ = self.run_cli("distill", "next")
        self.assertEqual((code, out), (0, ""))

    def test_context_prints_json_for_a_queued_session(self) -> None:
        lease = self.leases()["s2"]
        code, out, _ = self.run_cli("distill", "context", "--session", "s2", "--lease", lease)
        self.assertEqual(code, 0)
        self.assertEqual(context_of(out)["project"], "web")
        self.assertEqual(context_of(out)["session_id"], "s2")
        self.assertLessEqual(len(out), 28001)

    def test_context_unknown_session(self) -> None:
        code, out, err = self.run_cli("distill", "context", "--session", "nope", "--lease", "x")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("session nope is not in the distill queue", err)
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_context_and_done_need_the_live_lease(self) -> None:
        store_session(self.paths, "acme-api", make_events(3, 20))
        lease = self.leases()["s1"]
        for argv in (("distill", "context", "--session", "s1"), ("distill", "done", "--session", "s1")):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv)[:2], (1, ""))
                code, out, err = self.run_cli(*argv, "--lease", lease + "x")
                self.assertEqual((code, out), (1, ""))
                self.assertIn("the lease is not the live one for session s1", err)
                self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIsNone(distill.context_event_count(self.paths, "s1"))
        self.assertEqual([item.session_id for item in distill.read_queue(self.paths)], ["s1", "s2"])

    def test_context_that_cannot_be_built_is_one_line_and_exit_1(self) -> None:
        store_session(self.paths, "acme-api", make_events(3, 20))
        lease = self.leases()["s1"]
        for error in (ValueError("bad bytes"), PermissionError("denied"), UnicodeDecodeError("utf-8", b"x", 0, 1, "bad")):
            with self.subTest(error=type(error).__name__):
                with mock.patch("aiml.capture.read_events", side_effect=error):
                    code, out, err = self.run_cli("distill", "context", "--session", "s1", "--lease", lease)
                self.assertEqual((code, out), (1, ""))
                self.assertTrue(err.startswith("aiml: cannot build the context of session s1"), err)
                self.assertEqual(len(err.strip().splitlines()), 1)

    def test_done_without_a_context_is_refused(self) -> None:
        store_session(self.paths, "acme-api", make_events(3, 20))
        lease = self.leases()["s1"]
        code, out, err = self.run_cli("distill", "done", "--session", "s1", "--lease", lease)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("nothing was marked", err)
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertEqual(distill.events_seen(self.paths, "s1"), 0)

    def test_done_records_the_count_handed_out_not_the_current_count(self) -> None:
        store_session(self.paths, "acme-api", make_events(10, 20))
        lease = self.leases()["s1"]
        code, out, _ = self.run_cli("distill", "context", "--session", "s1", "--lease", lease)
        self.assertEqual(context_of(out)["events_total"], 10)
        store_session(self.paths, "acme-api", make_events(9, 1, start=500, label="during the run"))
        self.assertEqual(self.run_cli("distill", "done", "--session", "s1", "--lease", lease)[:2], (0, "done s1\n"))
        self.assertEqual(distill.events_seen(self.paths, "s1"), 10)
        code, _, err = self.run_cli("distill", "done", "--session", "s1", "--lease", lease)
        self.assertEqual(code, 1)
        self.assertIn("session s1 is not in the distill queue", err)
        self.assertTrue(distill.enqueue(self.paths, "acme-api", "s1", stamp(900)))
        lease = self.leases()["s1"]
        code, out, _ = self.run_cli("distill", "context", "--session", "s1", "--lease", lease)
        self.assertEqual(context_of(out)["events_total"], 9)
        self.assertEqual(context_of(out)["events"][0]["text"], "during the run 0")

    def test_done_exits_0_when_the_compaction_write_fails(self) -> None:
        store_session(self.paths, "acme-api", make_events(3, 20))
        lease = self.leases()["s1"]
        self.run_cli("distill", "context", "--session", "s1", "--lease", lease)
        with mock.patch.object(distill, "COMPACT_MIN_LINES", 1), \
                mock.patch("aiml.distill._rewrite_lines", side_effect=OSError("disk full")):
            code, out, err = self.run_cli("distill", "done", "--session", "s1", "--lease", lease)
        self.assertEqual((code, out, err), (0, "done s1\n", ""))
        self.assertEqual([item.session_id for item in distill.read_queue(self.paths)], ["s2"])
        self.assertNotIn("s1", distill._read_claims(self.paths))
        self.assertIn("disk full", self.paths.errors_log().read_text(encoding="utf-8"))

    def test_invalid_session_id_is_refused(self) -> None:
        for action in ("context", "done"):
            with self.subTest(action=action):
                code, out, err = self.run_cli("distill", action, "--session", "a/b", "--lease", "x")
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(err, "aiml: invalid session id 'a/b'\n")
        self.assertEqual([item.session_id for item in distill.read_queue(self.paths)], ["s1", "s2"])


class QueuedSessionProposeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = MemoryFixture(self, with_git=True)
        enter_work(self, self.fx)
        self.other = self.fx.paths.project_dir("other-api")
        distill.enqueue(self.fx.paths, "other-api", "s9", "2026-12-10T14:00:00Z")
        distill.enqueue(self.fx.paths, "web", "s7", "2026-12-10T14:05:00Z")

    def test_propose_for_a_queued_session_of_another_project_is_allowed(self) -> None:
        code, out, _ = run_main("page", "propose", "notes/y.md", "--reason", "r", "--project", "other-api",
                                "--session", "s9", stdin=NOTE_TEXT)
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("proposed notes/y.md as "))
        self.assertEqual(len(list((self.other / "_pending").glob("*.md"))), 1)
        self.assertEqual(self.fx.last_subject(), "pending(other-api): propose notes/y.md")

    def test_propose_without_a_matching_queued_session_exits_2(self) -> None:
        source = self.fx.home / "note.md"
        source.write_text(NOTE_TEXT, encoding="utf-8")
        for extra in (("--session", "s8"), ("--session", "s7"), ("--session", "s9", "--file", str(source)), ()):
            with self.subTest(extra=extra):
                code, out, err = run_main("page", "propose", "notes/y.md", "--reason", "r", "--project", "other-api",
                                          *extra, stdin=NOTE_TEXT)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err, "aiml: page --file and other projects need a terminal\n")
        self.assertFalse(self.other.exists())

    def test_propose_at_a_terminal_does_not_read_the_queue(self) -> None:
        with mock.patch.object(distill, "read_queue", side_effect=AssertionError("queue read")):
            code, out, _ = run_main("page", "propose", "notes/y.md", "--reason", "r", "--project", "other-api",
                                    "--session", "s9", stdin=NOTE_TEXT, tty=True)
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("proposed notes/y.md as "))

    def propose_for_s9(self) -> Tuple[int, str, str]:
        return run_main("page", "propose", "notes/y.md", "--reason", "r", "--project", "other-api",
                        "--session", "s9", stdin=NOTE_TEXT)

    def test_propose_for_a_session_already_marked_done_exits_2(self) -> None:
        self.assertTrue(distill.mark_done(self.fx.paths, "s9", 3))
        code, out, err = self.propose_for_s9()
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err, "aiml: page --file and other projects need a terminal\n")
        self.assertFalse(self.other.exists())

    def test_late_done_from_an_expired_lease_leaves_the_newer_run_its_session(self) -> None:
        store_session(self.fx.paths, "other-api", make_events(10, 20, session_id="s9"))
        now = datetime.now(timezone.utc)
        slow = distill.claim_batch(self.fx.paths, self.fx.config, now - timedelta(minutes=40))[0]
        distill.leased_context(self.fx.paths, self.fx.config, "s9", slow.token)
        store_session(self.fx.paths, "other-api", make_events(6, 1, session_id="s9", start=900, label="resumed"))
        fresh = [lease for lease in distill.claim_batch(self.fx.paths, self.fx.config, now)
                 if lease.session_id == "s9"][0]
        code, out, _ = run_main("distill", "context", "--session", "s9", "--lease", fresh.token)
        self.assertEqual((code, context_of(out)["events_total"]), (0, 16))
        code, out, err = run_main("distill", "done", "--session", "s9", "--lease", slow.token)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("nothing was marked", err)
        self.assertEqual(self.propose_for_s9()[0], 0)
        self.assertEqual(run_main("distill", "done", "--session", "s9", "--lease", fresh.token)[:2], (0, "done s9\n"))
        self.assertEqual(distill.events_seen(self.fx.paths, "s9"), 16)

    def test_write_and_delete_in_another_project_still_exit_2(self) -> None:
        (self.other / "notes").mkdir(parents=True)
        (self.other / "notes" / "x.md").write_text(NOTE_TEXT, encoding="utf-8")
        for argv in (("page", "write", "notes/y.md", "--project", "other-api"),
                     ("page", "delete", "notes/x.md", "--project", "other-api")):
            with self.subTest(argv=argv):
                code, out, err = run_main(*argv, stdin=NOTE_TEXT)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err, "aiml: page --file and other projects need a terminal\n")
        self.assertEqual(sorted(path.name for path in self.other.rglob("*")), ["notes", "x.md"])


class DistillStatusTest(CliCase):
    def setUp(self) -> None:
        super().setUp()
        adapter = ClaudeCodeAdapter(home=self.base, policy_files=[])
        patcher = mock.patch("aiml.cli.get_adapter", side_effect=lambda name: adapter)
        patcher.start()
        self.addCleanup(patcher.stop)

    def propose(self, project_key: str, target: str) -> None:
        pages.propose(self.paths, project_key, target, "write", Page(path=target, meta={"title": target}, body="x"),
                      "reason", None, Redactor(), "2026-12-10T14:00:00Z")

    def test_counts_start_at_zero(self) -> None:
        report = health.status_report(self.paths, self.config)
        self.assertEqual(report["distill_queue"], 0)
        self.assertEqual(report["pending_proposals"], 0)
        self.assertEqual(report["pending_by_project"], {})
        code, out, _ = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("distill_queue: 0\n", out)
        self.assertIn("pending_proposals: 0\n", out)
        self.assertNotIn("pending_by_project", out)

    def test_counts_queue_and_pending(self) -> None:
        distill.enqueue(self.paths, "acme-api", "s1", "2026-12-10T14:00:00Z")
        distill.enqueue(self.paths, "acme-api", "s2", "2026-12-10T14:01:00Z")
        distill.enqueue(self.paths, "web", "s3", "2026-12-10T14:02:00Z")
        distill.mark_done(self.paths, "s3", 12)
        distill.claim_batch(self.paths, self.config, datetime(2026, 12, 10, 15, 0, 0, tzinfo=timezone.utc))
        self.propose("acme-api", "decisions/use-utc.md")
        self.propose("acme-api", "gotchas/flaky-login.md")
        self.propose("web", "_rules/no-force-push.md")
        report = health.status_report(self.paths, self.config)
        self.assertEqual(report["distill_queue"], 2)
        self.assertEqual(report["pending_proposals"], 3)
        self.assertEqual(report["pending_by_project"], {"acme-api": 2, "web": 1})
        code, out, _ = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("distill_queue: 2\n", out)
        self.assertIn("pending_proposals: 3\n", out)
        self.assertIn("pending_by_project.acme-api: 2\npending_by_project.web: 1\n", out)
        code, out, _ = self.run_cli("status", "--json")
        self.assertEqual(json.loads(out)["pending_by_project"], {"acme-api": 2, "web": 1})
        self.assertEqual(json.loads(out)["distill_queue"], 2)

    def test_an_incomplete_sweep_is_shown(self) -> None:
        self.assertIsNone(health.status_report(self.paths, self.config)["distill_sweep_incomplete"])
        self.assertIn("distill_sweep_incomplete: none\n", self.run_cli("status")[1])
        health.record_sweep_stopped(self.paths, "2026-12-10T14:00:00Z", None)
        health.record_sweep_stopped(self.paths, "2026-12-10T15:00:00Z", 12)
        line = "since 2026-12-10T14:00:00Z, last 2026-12-10T15:00:00Z, 12 session(s) not visited"
        self.assertEqual(health.status_report(self.paths, self.config)["distill_sweep_incomplete"], line)
        self.assertIn("distill_sweep_incomplete: " + line + "\n", self.run_cli("status")[1])
        health.record_sweep_complete(self.paths)
        self.assertIsNone(health.status_report(self.paths, self.config)["distill_sweep_incomplete"])
        self.paths.health_file().write_text(json.dumps({"distill_sweep_incomplete": {
            "since": "x\ndistill_queue: 9", "last": 7, "not_visited": "many"}}), encoding="utf-8")
        self.assertIn("distill_sweep_incomplete: since unknown, last unknown, unknown session(s) not visited\n",
                      self.run_cli("status")[1])

    def test_project_keys_with_controls_cannot_forge_status_lines(self) -> None:
        self.propose("acme-api", "decisions/use-utc.md")
        self.propose("web", "decisions/use-utc.md")
        projects = self.paths.projects_dir()
        (projects / "acme-api").rename(projects / "x\npending_proposals: 0")
        (projects / "web").rename(projects / "y\x1b[2J\rdistill_queue: 9")
        code, out, _ = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\r", out)
        self.assertNotIn("\npending_proposals: 0\n", out)
        self.assertNotIn("distill_queue: 9", out.replace("\\rdistill_queue: 9", ""))
        self.assertIn("pending_by_project.x\\npending_proposals: 0: 1\n", out)
        self.assertIn("pending_by_project.y\\x1b[2J\\rdistill_queue: 9: 1\n", out)
        self.assertIn("pending_proposals: 2\n", out)
        code, out, _ = self.run_cli("status", "--json")
        self.assertEqual(json.loads(out)["pending_by_project"],
                         {"x\npending_proposals: 0": 1, "y\x1b[2J\rdistill_queue: 9": 1})

    def test_a_failing_project_is_skipped_and_the_others_counted(self) -> None:
        self.propose("acme-api", "decisions/use-utc.md")
        (self.paths.projects_dir() / pages.PENDING_FOLDER).mkdir()
        with self.assertRaises(pages.PageError):
            pages.list_pending(self.paths, pages.PENDING_FOLDER)
        report = health.status_report(self.paths, self.config)
        self.assertEqual(report["pending_by_project"], {"acme-api": 1})
        self.assertEqual(report["pending_proposals"], 1)

    def test_an_unreadable_queue_prints_none(self) -> None:
        distill.enqueue(self.paths, "acme-api", "s1", "2026-12-10T14:00:00Z")
        queue = self.paths.state_dir() / "distill-queue.jsonl"
        queue.unlink()
        queue.mkdir()
        self.assertIsNone(health.status_report(self.paths, self.config)["distill_queue"])
        code, out, _ = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("distill_queue: none\n", out)
