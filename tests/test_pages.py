from __future__ import annotations

import unittest
from datetime import datetime, timezone

from aiml import frontmatter, pages
from aiml.pages import Page, PageError


class SharedFrontmatterTests(unittest.TestCase):
    def test_pages_uses_the_shared_frontmatter_functions(self) -> None:
        self.assertIs(pages.parse_frontmatter, frontmatter.parse_frontmatter)
        self.assertIs(pages.render_frontmatter, frontmatter.render_frontmatter)

    def test_a_page_shaped_block_round_trips(self) -> None:
        meta = {"title": "Fix: the [bug]", "kind": "decision", "tier": "semantic", "pinned": True,
                "tags": ["time", "canonical"], "expires_at": "2026-12-31"}
        text = pages.render_frontmatter(meta, "Body.\n")
        self.assertEqual(
            text,
            "---\ntitle: Fix: the [bug]\nkind: decision\ntier: semantic\npinned: true\n"
            "tags: [time, canonical]\nexpires_at: 2026-12-31\n---\n\nBody.\n",
        )
        self.assertEqual(pages.parse_frontmatter(text), (meta, "Body.\n"))


class PageModelTests(unittest.TestCase):
    def test_defaults_come_from_the_folder(self) -> None:
        page = Page("decisions/use-utc.md", {}, "intro\n# Use UTC\n\ntext\n")
        self.assertEqual(
            (page.title(), page.kind(), page.tier(), page.pinned(), page.tags()),
            ("Use UTC", "decision", "semantic", False, ()),
        )
        procedure = Page("procedures/deploy.md", {}, "steps")
        self.assertEqual((procedure.title(), procedure.tier()), ("deploy", "procedural"))
        session = Page("sessions/2026-12-10-abc12345.md", {}, "")
        self.assertEqual((session.kind(), session.tier()), ("session", "episodic"))
        self.assertEqual(Page("_slots/current.md", {}, "").kind(), "state")

    def test_meta_overrides_and_wrong_types(self) -> None:
        page = Page("notes/x.md", {"title": " T ", "kind": "gotcha", "tier": "working", "pinned": True,
                                   "tags": ["A", "b"]}, "")
        self.assertEqual(
            (page.title(), page.kind(), page.tier(), page.pinned(), page.tags()),
            ("T", "gotcha", "working", True, ("A", "b")),
        )
        odd = Page("notes/x.md", {"title": ["a"], "pinned": "true", "tags": "x", "kind": ""}, "")
        self.assertEqual((odd.title(), odd.kind(), odd.pinned(), odd.tags()), ("x", "note", False, ()))

    def test_validate_page_path(self) -> None:
        for good in ("decisions/use-utc.md", "_rules/a.md", "_slots/current-state.md", "notes/v1.2_x.md"):
            self.assertEqual(pages.validate_page_path(good), good)
        bad_paths = (
            "sessions/2026-12-10-abc.md", "decisions/Use.md", "decisions/a.txt", "../x.md",
            "decisions/../_rules/a.md", "decisions/a/b.md", "/abs/a.md", "unknown/a.md",
            "decisions/.hidden.md", "decisions/", "", "_pending/a.md", "decisions/" + "a" * 120 + ".md",
        )
        for bad in bad_paths:
            with self.subTest(bad=bad):
                with self.assertRaises(PageError):
                    pages.validate_page_path(bad)

    def test_is_protected(self) -> None:
        self.assertTrue(pages.is_protected("_rules/a.md", {}))
        self.assertTrue(pages.is_protected("_slots/a.md", {}))
        self.assertTrue(pages.is_protected("notes/a.md", {"pinned": True}))
        self.assertFalse(pages.is_protected("notes/a.md", {"pinned": False}))
        self.assertFalse(pages.is_protected("decisions/a.md", {"pinned": "true"}))

    def test_is_expired(self) -> None:
        now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

        def page(value: str) -> Page:
            return Page("notes/x.md", {"expires_at": value}, "")

        self.assertTrue(pages.is_expired(page("2026-12-10T12:00:00Z"), now))
        self.assertFalse(pages.is_expired(page("2026-12-10T12:00:01Z"), now))
        self.assertTrue(pages.is_expired(page("2026-12-10T09:00:00-03:00"), now))
        self.assertTrue(pages.is_expired(page("2026-12-09"), now))
        self.assertFalse(pages.is_expired(page("2026-12-10"), now))
        self.assertFalse(pages.is_expired(page("not a date"), now))
        self.assertFalse(pages.is_expired(Page("notes/x.md", {}, ""), now))
