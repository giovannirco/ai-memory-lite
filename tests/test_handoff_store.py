from __future__ import annotations

import dataclasses
import multiprocessing
from pathlib import Path
from typing import Tuple

from aiml.event import parse_ts
from aiml.handoff import (Handoff, HandoffError, cancel, claim, list_open, parse_handoff, render_handoff,
                          select_for_session, write_open)
from aiml.storage import MemoryPaths
from tests.builders import MemoryCase

NOW = parse_ts("2026-12-10T15:00:00Z")


def make(handoff_id: str, kind: str = "auto", session_id: str = "other", updated: str = "2026-12-10T14:00:00Z",
         summary: str = "Session focused on: fix the login timeout") -> Handoff:
    return Handoff(id=handoff_id, project_key="api", session_id=session_id, agent="claude-code", kind=kind,
                   created="2026-12-10T13:00:00Z", updated=updated, summary=summary,
                   open_questions=("Continue from: fix the login timeout",), next_steps=("Tools used: Edit",),
                   files_touched=("src/login.py",))


def claim_worker(args: Tuple[str, str]) -> bool:
    root, text = args
    return claim(MemoryPaths(Path(root)), parse_handoff(text, "api"))


class RenderTests(MemoryCase):
    def test_render_matches_the_file_format(self) -> None:
        self.assertEqual(render_handoff(make("auto-abc123", session_id="abc123")), (
            "---\nid: auto-abc123\nkind: auto\nsession_id: abc123\nagent: claude-code\n"
            "created: 2026-12-10T13:00:00Z\nupdated: 2026-12-10T14:00:00Z\n---\n\n"
            "## Summary\nSession focused on: fix the login timeout\n\n"
            "## Open questions\n- Continue from: fix the login timeout\n\n"
            "## Next steps\n- Tools used: Edit\n\n"
            "## Files touched\n- src/login.py\n"))

    def test_round_trip(self) -> None:
        original = make("auto-abc123", summary="Started: a\n\nLast: b\n## Next steps\n- not a section")
        parsed = parse_handoff(render_handoff(original), "api")
        self.assertEqual(parse_handoff(render_handoff(original)).project_key, "")
        self.assertEqual(parsed.summary.replace("\\## ", "## "), original.summary)
        self.assertEqual(dataclasses.replace(parsed, summary=original.summary), original)

    def test_empty_sections_are_left_out(self) -> None:
        bare = dataclasses.replace(make("auto-x"), open_questions=(), next_steps=(), files_touched=())
        text = render_handoff(bare)
        self.assertNotIn("## Open questions", text)
        self.assertEqual(parse_handoff(text).next_steps, ())

    def test_heading_like_summary_lines_round_trip_exactly(self) -> None:
        summary = "\n".join(["## Next steps", "  ## Files touched", "\\## kept", "\\  ## kept too", "\\\\## two",
                             "plain \\## text", "#not a heading"])
        original = make("auto-abc", summary=summary)
        text = render_handoff(original)
        self.assertEqual(parse_handoff(text, "api"), original)
        headings = [line for line in text.split("\n") if line.lstrip().startswith("##")]
        self.assertEqual(headings, ["## Summary", "## Open questions", "## Next steps", "## Files touched"])

    def test_multi_line_list_items_round_trip_exactly(self) -> None:
        question = "Continue from last request: fix it\n## Files touched\n- fake step\n\n  ## indented\n\\## kept"
        original = dataclasses.replace(make("auto-abc"), open_questions=(question, "second"))
        text = render_handoff(original)
        self.assertEqual(parse_handoff(text, "api"), original)
        headings = [line for line in text.split("\n") if line.lstrip().startswith("##")]
        self.assertEqual(headings, ["## Summary", "## Open questions", "## Next steps", "## Files touched"])

    def test_parse_rejects_unusable_fields(self) -> None:
        good = render_handoff(make("auto-x"))
        for old, new in (("id: auto-x", "id: ../x"), ("kind: auto", "kind: weird"),
                         ("updated: 2026-12-10T14:00:00Z", "updated: soon"), ("agent: claude-code", "agent: [a, b]"),
                         ("session_id: other\n", "")):
            with self.subTest(new=new), self.assertRaises(HandoffError):
                parse_handoff(good.replace(old, new))

    def test_parse_rejects_text_without_frontmatter(self) -> None:
        for text in ("## Summary\nno frontmatter\n", "---\nkind: auto\n---\n\n## Summary\nno id\n",
                     "---\nid: auto-x\nnever closed\n"):
            with self.assertRaises(HandoffError):
                parse_handoff(text)


class StoreTests(MemoryCase):
    def test_write_and_list(self) -> None:
        path = write_open(self.paths, make("auto-abc"))
        self.assertEqual(path, self.root / "projects" / "api" / "handoffs" / "open" / "auto-abc.md")
        (path.parent / "broken.md").write_text("not a handoff", encoding="utf-8")
        self.assertEqual(list_open(self.paths, "api"), [make("auto-abc")])
        self.assertEqual(list_open(self.paths, "missing"), [])

    def test_unreadable_entries_are_skipped_and_logged_once_each(self) -> None:
        path = write_open(self.paths, make("auto-abc"))
        (path.parent / "zz-broken.md").mkdir()
        locked = write_open(self.paths, make("auto-locked"))
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o600)
        self.assertEqual(list_open(self.paths, "api"), [make("auto-abc")])
        logged = self.paths.errors_log().read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(logged), 2)
        self.assertTrue(any("zz-broken.md" in line for line in logged))
        self.assertTrue(any("auto-locked.md" in line for line in logged))

    def test_a_linked_handoffs_folder_is_logged_and_lists_nothing(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        write_open(self.paths, dataclasses.replace(make("auto-abc"), project_key="web"))
        self.paths.project_dir("api").mkdir(parents=True)
        (self.paths.project_dir("api") / "handoffs").symlink_to(outside)
        self.assertEqual(list_open(self.paths, "api"), [])
        self.assertIn("handoff:list", self.paths.errors_log().read_text(encoding="utf-8"))

    def test_auto_handoff_overwrites_itself(self) -> None:
        write_open(self.paths, make("auto-abc", summary="first"))
        write_open(self.paths, make("auto-abc", summary="second"))
        self.assertEqual([h.summary for h in list_open(self.paths, "api")], ["second"])

    def test_select_prefers_manual_then_newest(self) -> None:
        write_open(self.paths, make("auto-old", updated="2026-12-10T12:00:00Z"))
        write_open(self.paths, make("auto-new", updated="2026-12-10T14:00:00Z"))
        self.assertEqual(select_for_session(self.paths, "api", "me", NOW)[0].id, "auto-new")
        write_open(self.paths, make("manual-20261210T110000Z-other", kind="manual", updated="2026-12-10T11:00:00Z"))
        self.assertEqual(select_for_session(self.paths, "api", "me", NOW)[0].id, "manual-20261210T110000Z-other")
        self.assertEqual([handoff.id for handoff in select_for_session(self.paths, "api", "me", NOW)],
                         ["manual-20261210T110000Z-other", "auto-new", "auto-old"])

    def test_resumed_session_never_gets_its_own_handoff(self) -> None:
        write_open(self.paths, make("auto-me", session_id="me"))
        write_open(self.paths, make("manual-20261210T110000Z-me", kind="manual", session_id="me"))
        self.assertEqual(select_for_session(self.paths, "api", "me", NOW), [])

    def test_active_parallel_session_is_skipped(self) -> None:
        write_open(self.paths, make("auto-live", updated="2026-12-10T14:55:00Z"))
        self.assertEqual(select_for_session(self.paths, "api", "me", NOW), [])
        write_open(self.paths, make("auto-idle", updated="2026-12-10T14:50:00Z"))
        self.assertEqual(select_for_session(self.paths, "api", "me", NOW)[0].id, "auto-idle")

    def test_recent_manual_handoff_is_not_skipped(self) -> None:
        write_open(self.paths, make("manual-20261210T145900Z-other", kind="manual", updated="2026-12-10T14:59:00Z"))
        self.assertEqual(len(select_for_session(self.paths, "api", "me", NOW)), 1)

    def test_other_projects_are_never_selected(self) -> None:
        write_open(self.paths, dataclasses.replace(make("auto-web"), project_key="web"))
        self.assertEqual(select_for_session(self.paths, "api", "me", NOW), [])

    def test_claim_moves_the_file_once(self) -> None:
        handoff = make("auto-abc")
        write_open(self.paths, handoff)
        self.assertTrue(claim(self.paths, handoff))
        self.assertFalse(claim(self.paths, handoff))
        self.assertTrue((self.paths.handoffs_claimed_dir("api") / "auto-abc.md").is_file())
        self.assertEqual(list_open(self.paths, "api"), [])

    def test_many_processes_one_winner(self) -> None:
        handoff = make("auto-race")
        write_open(self.paths, handoff)
        jobs = [(str(self.root), render_handoff(handoff))] * 8
        with multiprocessing.get_context("spawn").Pool(8) as pool:
            results = pool.map(claim_worker, jobs)
        self.assertEqual(sum(1 for won in results if won), 1)

    def test_cancel(self) -> None:
        write_open(self.paths, make("auto-abc"))
        self.assertTrue(cancel(self.paths, "api", "auto-abc"))
        self.assertFalse(cancel(self.paths, "api", "auto-abc"))

    def test_cancel_rejects_path_ids(self) -> None:
        victim = self.root / "projects" / "api" / "handoffs" / "victim.md"
        write_open(self.paths, make("auto-abc"))
        victim.write_text("keep", encoding="utf-8")
        self.assertFalse(cancel(self.paths, "api", "../victim"))
        self.assertFalse(cancel(self.paths, "api", "auto-abc/../../victim"))
        self.assertTrue(victim.is_file())

    def test_write_rejects_path_ids(self) -> None:
        victim = self.root / "projects" / "api" / "handoffs" / "victim.md"
        victim.parent.mkdir(parents=True)
        victim.write_text("keep", encoding="utf-8")
        for handoff_id in ("../victim", "auto-abc/../../victim", "", "auto-abc\n"):
            with self.assertRaises(HandoffError):
                write_open(self.paths, make(handoff_id))
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
        self.assertEqual(sorted(path.name for path in victim.parent.rglob("*")), ["victim.md"])

    def test_claim_rejects_path_ids(self) -> None:
        victim = self.root / "projects" / "api" / "handoffs" / "victim.md"
        victim.parent.mkdir(parents=True)
        victim.write_text("keep", encoding="utf-8")
        for handoff_id in ("../victim", "auto-abc/../../victim"):
            self.assertFalse(claim(self.paths, make(handoff_id)))
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
        self.assertEqual(sorted(path.name for path in victim.parent.rglob("*")), ["victim.md"])

    def test_list_skips_files_whose_id_is_not_their_name(self) -> None:
        folder = self.paths.handoffs_open_dir("api")
        folder.mkdir(parents=True)
        (folder / "ok.md").write_text(render_handoff(make("../victim")), encoding="utf-8")
        (folder / "other.md").write_text(render_handoff(make("auto-abc")), encoding="utf-8")
        self.assertEqual(list_open(self.paths, "api"), [])
        self.assertEqual(select_for_session(self.paths, "api", "me", NOW), [])
