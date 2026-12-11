from __future__ import annotations

import contextlib
import io
import json
import unittest
from typing import Any, Dict, Tuple

from aiml import cli, distill
from aiml.brief import UNTRUSTED_CLOSE, UNTRUSTED_OPEN
from tests.support import isolate_environment, make_config, make_memory_root, write_config_file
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

    def test_next_json_leases_the_batch(self) -> None:
        code, out, _ = self.run_cli("distill", "next", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [
            {"enqueued": "2026-12-10T14:00:00Z", "project_key": "acme-api", "session_id": "s1"},
            {"enqueued": "2026-12-10T14:05:00Z", "project_key": "web", "session_id": "s2"},
        ])
        code, out, _ = self.run_cli("distill", "next", "--json")
        self.assertEqual((code, json.loads(out)), (0, []))

    def test_next_plain(self) -> None:
        code, out, _ = self.run_cli("distill", "next")
        self.assertEqual((code, out), (0, "acme-api s1\nweb s2\n"))
        code, out, _ = self.run_cli("distill", "next")
        self.assertEqual((code, out), (0, ""))

    def test_context_prints_json_for_a_queued_session(self) -> None:
        self.run_cli("distill", "next")
        code, out, _ = self.run_cli("distill", "context", "--session", "s2")
        self.assertEqual(code, 0)
        self.assertEqual(context_of(out)["project"], "web")
        self.assertEqual(context_of(out)["session_id"], "s2")
        self.assertLessEqual(len(out), 28001)

    def test_context_unknown_session(self) -> None:
        code, out, err = self.run_cli("distill", "context", "--session", "nope")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("session nope is not in the distill queue", err)
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_done_without_a_context_marks_the_current_count(self) -> None:
        store_session(self.paths, "acme-api", make_events(3, 20) + make_events(2, 20, subagent_id="a1", start=100))
        code, out, _ = self.run_cli("distill", "done", "--session", "s1")
        self.assertEqual((code, out), (0, "done s1\n"))
        self.assertEqual([item.session_id for item in distill.read_queue(self.paths)], ["s2"])
        self.assertEqual(distill.events_seen(self.paths, "s1"), 3)
        code, _, err = self.run_cli("distill", "done", "--session", "s1")
        self.assertEqual(code, 1)
        self.assertIn("session s1 is not in the distill queue", err)

    def test_done_records_the_count_handed_out_not_the_current_count(self) -> None:
        store_session(self.paths, "acme-api", make_events(10, 20))
        self.run_cli("distill", "next")
        code, out, _ = self.run_cli("distill", "context", "--session", "s1")
        self.assertEqual(context_of(out)["events_total"], 10)
        store_session(self.paths, "acme-api", make_events(9, 1, start=500, label="during the run"))
        self.assertEqual(self.run_cli("distill", "done", "--session", "s1")[0], 0)
        self.assertEqual(distill.events_seen(self.paths, "s1"), 10)
        self.assertTrue(distill.enqueue(self.paths, "acme-api", "s1", stamp(900)))
        code, out, _ = self.run_cli("distill", "context", "--session", "s1")
        self.assertEqual(context_of(out)["events_total"], 9)
        self.assertEqual(context_of(out)["events"][0]["text"], "during the run 0")

    def test_invalid_session_id_is_refused(self) -> None:
        for action in ("context", "done"):
            with self.subTest(action=action):
                code, out, err = self.run_cli("distill", action, "--session", "a/b")
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(err, "aiml: invalid session id 'a/b'\n")
        self.assertEqual([item.session_id for item in distill.read_queue(self.paths)], ["s1", "s2"])
