from __future__ import annotations

import dataclasses
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Tuple
from unittest import mock

from aiml import capture
from aiml.event import Event, EventKind
from aiml.search import engine
from aiml.session_page import session_page_path
from tests.memory_fixture import MemoryFixture

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
LONG = " ".join("w%d" % number for number in range(1, 41))
MALFORMED = "---\ntitle: A\nno colon here\n---\nbody quokka\n"


def page_text(title: str, body: str, extra: str = "") -> str:
    return "---\ntitle: " + title + "\n" + extra + "---\n\n" + body + "\n"


def snapshot(root: Path) -> Dict[str, Tuple[int, int]]:
    found = {}
    for folder, _, names in os.walk(root):
        for name in names:
            status = os.stat(os.path.join(folder, name))
            found[os.path.join(folder, name)] = (status.st_size, status.st_mtime_ns)
    return found


class FuseTests(unittest.TestCase):
    def test_reciprocal_rank_sum(self) -> None:
        scores = engine.fuse([["a", "b", "c"], ["b", "d"]])
        self.assertEqual(sorted(scores), ["a", "b", "c", "d"])
        self.assertAlmostEqual(scores["a"], 1 / 61)
        self.assertAlmostEqual(scores["b"], 1 / 62 + 1 / 61)
        self.assertAlmostEqual(scores["c"], 1 / 63)
        self.assertAlmostEqual(scores["d"], 1 / 62)
        self.assertEqual(engine.fuse([]), {})
        self.assertAlmostEqual(engine.fuse([["a"]], k=1)["a"], 0.5)
        self.assertEqual((engine.RRF_K, engine.SNIPPET_TOKENS), (60, 24))


class SnippetTests(unittest.TestCase):
    def test_window_starts_a_quarter_before_the_match(self) -> None:
        self.assertEqual(engine.make_snippet(LONG, ["w20"]), "…" + " ".join("w%d" % n for n in range(14, 38)) + "…")

    def test_match_near_the_start_or_end(self) -> None:
        self.assertEqual(engine.make_snippet(LONG, ["w3"]), " ".join("w%d" % n for n in range(1, 25)) + "…")
        self.assertEqual(engine.make_snippet(LONG, ["w39"]), "…" + " ".join("w%d" % n for n in range(17, 41)))

    def test_window_with_most_matches_wins(self) -> None:
        self.assertEqual(
            engine.make_snippet(LONG, ["w10", "w30", "w33"]), "…" + " ".join("w%d" % n for n in range(17, 41))
        )

    def test_no_match_short_text_and_empty_text(self) -> None:
        self.assertEqual(engine.make_snippet(LONG, ["zzz"]), " ".join("w%d" % n for n in range(1, 25)) + "…")
        self.assertEqual(engine.make_snippet("short text about  UTC\nhere", ["utc"]), "short text about UTC here")
        self.assertEqual(engine.make_snippet("", ["utc"]), "")


class SearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = MemoryFixture(self)

    def _search(self, query: str, **options: object) -> List[engine.SearchHit]:
        return engine.search(self.fx.paths, self.fx.config, self.fx.key, query, now=NOW, **options)

    def _paths(self, query: str, **options: object) -> List[str]:
        return [hit.path for hit in self._search(query, **options)]

    def _session(self, session_id: str, day: str, texts: List[str]) -> List[Event]:
        events = [
            Event(kind=EventKind.USER_PROMPT, agent="claude-code", session_id=session_id, cwd="/w/shop-api",
                  ts="%sT09:00:%02dZ" % (day, index), text=text)
            for index, text in enumerate(texts)
        ]
        for event in events:
            capture.append_event(self.fx.paths, self.fx.key, event)
        return events

    def test_page_hit_fields(self) -> None:
        self.fx.put("decisions/use-utc.md", page_text("Use UTC", "Store every timestamp in UTC."))
        hits = self._search("utc timestamp")
        self.assertEqual(len(hits), 1)
        self.assertEqual(
            (hits[0].source, hits[0].path, hits[0].title, hits[0].kind, hits[0].snippet),
            ("page", "decisions/use-utc.md", "Use UTC", "decision", "Store every timestamp in UTC."),
        )
        self.assertAlmostEqual(hits[0].score, 1 / 61)

    def test_authority_orders_equal_matches(self) -> None:
        self.fx.put("notes/a.md", page_text("Cache", "The cache uses redis."))
        self.fx.put("decisions/z.md", page_text("Cache", "The cache uses redis."))
        self.assertEqual(self._paths("redis"), ["decisions/z.md", "notes/a.md"])
        self.fx.put("decisions/z.md", page_text("Cache", "The cache uses redis.", "tags: [superseded]\n"))
        self.assertEqual(self._paths("redis"), ["notes/a.md", "decisions/z.md"])

    def test_expired_pending_and_malformed_files_are_not_searched(self) -> None:
        self.fx.put("notes/live.md", page_text("Live", "quokka"))
        self.fx.put("notes/old.md", page_text("Old", "quokka", "expires_at: 2026-12-01\n"))
        self.fx.put("_pending/notes--p.md", page_text("Pending", "quokka"))
        self.fx.put("notes/broken.md", MALFORMED)
        self.assertEqual(self._paths("quokka"), ["notes/live.md"])

    def test_stopword_only_and_empty_queries(self) -> None:
        self.fx.put("notes/q.md", page_text("Q", "what it is"))
        self.fx.put("notes/other.md", page_text("Other", "nothing relevant"))
        self.assertEqual(self._paths("what is it"), ["notes/q.md"])
        self.assertEqual(self._search("?!"), [])
        self.assertEqual(self._search(""), [])
        self.assertEqual(self._search("what", limit=0), [])

    def test_accents_and_path_words_match(self) -> None:
        self.fx.put("concepts/ambiente.md", page_text("Configuração de ambiente", "Produção nunca lê arquivos."))
        self.fx.put("notes/followup-bulk-rename.md", page_text("Elephants", "Unrelated prose."))
        self.assertEqual(self._paths("configuracao producao"), ["concepts/ambiente.md"])
        self.assertEqual(self._paths("rename"), ["notes/followup-bulk-rename.md"])
        self.assertEqual(self._paths("followup-bulk-rename"), ["notes/followup-bulk-rename.md"])

    def test_kind_filter_and_limit(self) -> None:
        self.fx.put("notes/a.md", page_text("A", "redis"))
        self.fx.put("decisions/b.md", page_text("B", "redis"))
        self.fx.put("gotchas/c.md", page_text("C", "redis"))
        self.assertEqual(self._paths("redis", kinds=["note", "gotcha"]), ["gotchas/c.md", "notes/a.md"])
        self.assertEqual(self._paths("redis", limit=1), ["decisions/b.md"])

    def test_raw_events_vote_for_their_session_page_once(self) -> None:
        events = self._session("aaaa1111", "2026-11-03",
                               ["fix the login timeout", "the ldap bind hit the socket limit"])
        session_file = session_page_path(self.fx.paths, self.fx.key, events)
        session_rel = session_file.relative_to(self.fx.project_dir()).as_posix()
        self.fx.put(session_rel, page_text("fix the login timeout", "1. fix the login timeout",
                                           "kind: session\ntier: episodic\n"))
        self.fx.put("notes/login.md", page_text("Login", "Login timeout is 30 seconds."))
        hits = self._search("ldap bind")
        self.assertEqual([(hit.source, hit.path, hit.kind) for hit in hits], [("page", session_rel, "session")])
        self.assertEqual(hits[0].snippet, "the ldap bind hit the socket limit")
        hits = self._search("login timeout")
        self.assertEqual([hit.path for hit in hits], ["notes/login.md", session_rel])
        self.assertAlmostEqual(hits[0].score, 1 / 61)
        self.assertAlmostEqual(hits[1].score, 1 / 61)

    def test_raw_fallback_when_no_page_matches(self) -> None:
        self.fx.put("notes/a.md", page_text("A", "nothing relevant"))
        self._session("cccc3333", "2026-11-05", ["hello there", "rotate the grafana api key"])
        hits = self._search("grafana")
        self.assertEqual(len(hits), 1)
        self.assertEqual(
            (hits[0].source, hits[0].path, hits[0].title, hits[0].kind, hits[0].snippet),
            ("raw", "local/raw/shop-api/cccc3333.jsonl", "Session cccc3333", "user_prompt",
             "rotate the grafana api key"),
        )
        self.assertGreater(hits[0].score, 0.0)
        self.assertEqual(self._search("grafana", kinds=["decision"]), [])

    def test_native_memory_is_searched_and_never_written(self) -> None:
        native = self.fx.home / "native"
        native.mkdir()
        (native / "MEMORY.md").write_text("# Project memory\n\nThe team uses pnpm workspaces.\n", encoding="utf-8")
        config = dataclasses.replace(self.fx.config, native_memory_dir=native)
        before = snapshot(native)
        hits = engine.search(self.fx.paths, config, self.fx.key, "pnpm", now=NOW, repo_root=Path("/Users/x/git/app"))
        self.assertEqual(
            [(hit.source, hit.path, hit.title, hit.kind) for hit in hits],
            [("native", str(native / "MEMORY.md"), "Project memory", "native")],
        )
        self.assertEqual(snapshot(native), before)
        self.assertEqual(engine.search(self.fx.paths, config, self.fx.key, "pnpm", now=NOW), [])

    def test_search_writes_nothing_and_the_worklog_seam_is_empty(self) -> None:
        self.fx.put("notes/a.md", page_text("A", "redis"))
        self._session("dddd4444", "2026-11-06", ["redis is down"])
        before = snapshot(self.fx.root)
        self._search("redis")
        self.assertEqual(snapshot(self.fx.root), before)
        self.assertEqual(engine._worklog_documents(self.fx.config, self.fx.key), [])


class RobustnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = MemoryFixture(self)
        self.fx.put("notes/a.md", page_text("A", "redis cache"))

    def _session(self, session_id: str, text: str) -> Path:
        capture.append_event(self.fx.paths, self.fx.key, Event(
            kind=EventKind.USER_PROMPT, agent="claude-code", session_id=session_id, cwd="/w/shop-api",
            ts="2026-11-07T09:00:00Z", text=text))
        return self.fx.paths.raw_file(self.fx.key, session_id)

    def _search(self, query: str, **options: object) -> List[engine.SearchHit]:
        return engine.search(self.fx.paths, self.fx.config, self.fx.key, query, now=NOW, **options)

    def test_unreadable_raw_file_is_skipped(self) -> None:
        locked = self._session("eeee5555", "grafana locked")
        self._session("ffff6666", "grafana open")
        locked.chmod(0o000)
        self.addCleanup(locked.chmod, 0o600)
        self.assertEqual([hit.path for hit in self._search("redis")], ["notes/a.md"])
        self.assertEqual([hit.title for hit in self._search("grafana")], ["Session ffff6666"])

    def test_raw_file_linked_outside_the_root_is_skipped(self) -> None:
        linked = self._session("eeee5555", "grafana linked")
        self._session("ffff6666", "grafana open")
        outside = self.fx.home / "outside.jsonl"
        linked.rename(outside)
        linked.symlink_to(outside)
        self.assertEqual([hit.path for hit in self._search("redis")], ["notes/a.md"])
        self.assertEqual([hit.title for hit in self._search("grafana")], ["Session ffff6666"])

    def test_linked_raw_folder_is_skipped(self) -> None:
        self._session("eeee5555", "grafana linked")
        raw_dir = self.fx.paths.raw_dir(self.fx.key)
        outside = self.fx.home / "outside-raw"
        raw_dir.rename(outside)
        raw_dir.symlink_to(outside, target_is_directory=True)
        self.assertEqual([hit.path for hit in self._search("redis")], ["notes/a.md"])
        self.assertEqual(self._search("grafana"), [])

    def test_raw_reads_stop_at_the_budget_newest_first(self) -> None:
        older = self._session("eeee5555", "grafana grafana grafana older")
        newer = self._session("ffff6666", "grafana newer")
        os.utime(older, (1000000000, 1000000000))
        os.utime(newer, (1000001000, 1000001000))
        self.assertEqual(engine.SEARCH_RAW_MAX_BYTES, 16 * 1024 * 1024)
        self.assertEqual([hit.title for hit in self._search("grafana")], ["Session eeee5555", "Session ffff6666"])
        with mock.patch.object(engine, "SEARCH_RAW_MAX_BYTES", newer.stat().st_size):
            self.assertEqual([hit.title for hit in self._search("grafana")], ["Session ffff6666"])

    def test_kind_filter_ignores_case(self) -> None:
        self.fx.put("notes/d.md", page_text("D", "redis", "kind: Decision\n"))
        self.assertEqual([hit.path for hit in self._search("redis", kinds=["decision"])], ["notes/d.md"])
        self.assertEqual([hit.path for hit in self._search("redis", kinds=["DECISION"])], ["notes/d.md"])


class NativePathTests(unittest.TestCase):
    def test_native_files_match_by_relative_path_only(self) -> None:
        fx = MemoryFixture(self)
        native = fx.home / "claude" / "projects" / "app" / "memory"
        native.mkdir(parents=True)
        (native / "MEMORY.md").write_text("# Index\n\nThe team uses pnpm workspaces.\n", encoding="utf-8")
        (native / "deploy-app.md").write_text("# Deploy\n\nShip on fridays.\n", encoding="utf-8")
        config = dataclasses.replace(fx.config, native_memory_dir=native)

        def found(query: str) -> List[str]:
            hits = engine.search(fx.paths, config, fx.key, query, now=NOW, repo_root=Path("/Users/x/git/app"))
            return [hit.path for hit in hits]

        self.assertEqual(found("claude"), [])
        self.assertEqual(found("projects"), [])
        self.assertEqual(found("app"), [str(native / "deploy-app.md")])
        self.assertEqual(found("memory"), [str(native / "MEMORY.md")])
