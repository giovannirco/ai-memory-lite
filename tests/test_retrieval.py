from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

from aiml import pages
from aiml.search import engine
from tests.memory_fixture import MemoryFixture

FIXTURE = Path(__file__).parent / "fixtures" / "retrieval"


def copy_tree(source: Path, target: Path) -> None:
    if not source.is_dir():
        raise FileNotFoundError(str(source))
    for file in sorted(source.rglob("*")):
        if not file.is_file():
            continue
        destination = target / file.relative_to(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(file.read_bytes())


class RetrievalCheck(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = MemoryFixture(self)
        copy_tree(FIXTURE / "pages", self.fx.project_dir())
        raw_dir = self.fx.paths.raw_dir(self.fx.key)
        raw_dir.mkdir(parents=True, exist_ok=True)
        for raw_file in sorted((FIXTURE / "raw").glob("*.jsonl")):
            (raw_dir / raw_file.name).write_bytes(raw_file.read_bytes())
        self.queries = json.loads((FIXTURE / "queries.json").read_text(encoding="utf-8"))

    def _engine_top(self, query: str) -> Optional[str]:
        hits = engine.search(self.fx.paths, self.fx.config, self.fx.key, query)
        return hits[0].path if hits else None

    def _baseline_documents(self) -> List[Tuple[str, str]]:
        documents = []
        for file in sorted(self.fx.project_dir().rglob("*.md")):
            rel = file.relative_to(self.fx.project_dir()).as_posix()
            text = file.read_text(encoding="utf-8")
            if rel.startswith("sessions/"):
                session_id = pages.read_page(self.fx.paths, self.fx.key, rel).meta["session_id"]
                text += "\n" + (FIXTURE / "raw" / (session_id + ".jsonl")).read_text(encoding="utf-8")
            documents.append((rel, text.lower()))
        return documents

    def _baseline_top(self, query: str) -> Optional[str]:
        terms = [term for term in re.split(r"[^a-z0-9_]+", query.lower()) if len(term) > 2]
        scored = [(rel, sum(1 for term in terms if term in text)) for rel, text in self._baseline_documents()]
        scored = [entry for entry in scored if entry[1] > 0]
        scored.sort(key=lambda entry: -entry[1])
        return scored[0][0] if scored else None

    def test_fixture_is_complete(self) -> None:
        self.assertEqual(len(self.queries), 9)
        self.assertEqual(len(list(self.fx.project_dir().rglob("*.md"))), 12)

    def test_engine_finds_every_expected_page_first(self) -> None:
        for entry in self.queries:
            with self.subTest(query=entry["query"]):
                self.assertEqual(self._engine_top(entry["query"]), entry["expect"])

    def test_an_expected_durable_page_outranks_every_session_result(self) -> None:
        checked = 0
        for entry in self.queries:
            if entry["expect"].startswith("sessions/"):
                continue
            with self.subTest(query=entry["query"]):
                hits = engine.search(self.fx.paths, self.fx.config, self.fx.key, entry["query"])
                order = [hit.path for hit in hits]
                self.assertIn(entry["expect"], order)
                sessions = [index for index, hit in enumerate(hits) if hit.kind == "session"]
                for index in sessions:
                    self.assertLess(order.index(entry["expect"]), index)
                checked += 1
        self.assertEqual(checked, 8)

    def test_sessions_do_appear_next_to_pages(self) -> None:
        hits = engine.search(self.fx.paths, self.fx.config, self.fx.key, "why does the checkout test fail")
        self.assertEqual(
            [hit.path for hit in hits],
            ["notes/flaky-checkout-test.md", "sessions/2026-11-20-bbbb2222.md", "sessions/2026-11-03-aaaa1111.md"],
        )

    def test_engine_beats_the_substring_baseline(self) -> None:
        engine_right = sum(1 for entry in self.queries if self._engine_top(entry["query"]) == entry["expect"])
        baseline_right = sum(1 for entry in self.queries if self._baseline_top(entry["query"]) == entry["expect"])
        self.assertEqual(engine_right, 9)
        self.assertEqual(baseline_right, 4)
        self.assertGreater(engine_right, baseline_right)
