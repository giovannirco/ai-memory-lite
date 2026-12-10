from __future__ import annotations

import unittest
from typing import Any, Dict

from aiml.frontmatter import FrontmatterError, parse_frontmatter, render_frontmatter

PAGE = """---
title: Use UTC everywhere
kind: rule
tier: semantic
pinned: false
tags: [time, canonical]
---

Body in markdown.
"""

HANDOFF_META = {
    "id": "auto-abc123",
    "kind": "auto",
    "session_id": "abc123",
    "agent": "claude-code",
    "created": "2026-12-10T14:03:22Z",
    "updated": "2026-12-10T15:40:10Z",
}

AWKWARD_STRINGS = (
    "[x] fix",
    "true",
    "false",
    "",
    " padded ",
    "trailing ",
    '"quoted"',
    "'single'",
    "# not a heading",
    "#123",
    "[a, b]",
    "[draft] and [final]",
    'she said "hi"',
    "Fix: the [bug]",
    "key: value: more",
    "C:\\Users\\dev\\repo",
    ' "both" \\ ',
    "back\\slash\\",
    '\\"',
    "---",
    "True",
    "2026-12-31",
    "42",
    "ação — ✓",
    "[REDACTED:github_token]",
)


class ParseTests(unittest.TestCase):
    def test_parses_the_documented_page(self) -> None:
        meta, body = parse_frontmatter(PAGE)
        self.assertEqual(
            meta,
            {"title": "Use UTC everywhere", "kind": "rule", "tier": "semantic", "pinned": False,
             "tags": ["time", "canonical"]},
        )
        self.assertEqual(list(meta), ["title", "kind", "tier", "pinned", "tags"])
        self.assertEqual(body, "Body in markdown.\n")

    def test_text_without_a_block_is_all_body(self) -> None:
        for text in ("# Title\n\ntext\n", "", "no block\n---\nrule\n", "--- \ntitle: A\n---\n", "----\n", " ---\n"):
            with self.subTest(text=text):
                self.assertEqual(parse_frontmatter(text), ({}, text))

    def test_values_that_look_like_syntax(self) -> None:
        text = (
            '---\ntitle: Fix: the [bug]\nnote: "true"\nplan: [draft] and [final]\nempty:\nspaced:   x  \n'
            "tags: []\nwhen: 2026-12-31\nquoted: 'a, b'\nflag: true\nshout: TRUE\ncount: 3\n---\nbody"
        )
        meta, body = parse_frontmatter(text)
        self.assertEqual(
            meta,
            {"title": "Fix: the [bug]", "note": "true", "plan": "[draft] and [final]", "empty": "", "spaced": "x",
             "tags": [], "when": "2026-12-31", "quoted": "a, b", "flag": True, "shout": "TRUE", "count": "3"},
        )
        self.assertEqual(body, "body")

    def test_double_quoted_strings_are_unescaped(self) -> None:
        text = '---\na: "say \\"hi\\""\nb: "C:\\\\dir"\nc: " padded "\nd: "tab\\t"\ne: "open\nf: ""\n---\n'
        self.assertEqual(
            parse_frontmatter(text)[0],
            {"a": 'say "hi"', "b": "C:\\dir", "c": " padded ", "d": "tab\\t", "e": '"open', "f": ""},
        )

    def test_lists(self) -> None:
        text = "---\na: [one]\nb: [ one , two,three ]\nc: [\"x y\", 'z']\nd: [a,, b,]\ne: [ ]\n---\n"
        self.assertEqual(
            parse_frontmatter(text)[0],
            {"a": ["one"], "b": ["one", "two", "three"], "c": ["x y", "z"], "d": ["a", "b"], "e": []},
        )

    def test_body_keeps_everything_after_the_block(self) -> None:
        self.assertEqual(parse_frontmatter("---\na: b\n---\n")[1], "")
        self.assertEqual(parse_frontmatter("---\na: b\n---")[1], "")
        self.assertEqual(parse_frontmatter("---\na: b\n---\n\n\nsecond blank\n")[1], "\nsecond blank\n")
        self.assertEqual(parse_frontmatter("---\na: b\n---\ntext\n---\nmore\n")[1], "text\n---\nmore\n")
        self.assertEqual(parse_frontmatter("---\n---\nbody\n"), ({}, "body\n"))

    def test_blank_lines_inside_the_block_are_skipped(self) -> None:
        text = "---\n\ntitle: A\n  \nkind: note\n---\nb"
        self.assertEqual(parse_frontmatter(text), ({"title": "A", "kind": "note"}, "b"))

    def test_bom_and_crlf(self) -> None:
        self.assertEqual(parse_frontmatter("\ufeff---\r\ntitle: A\r\n---\r\n\r\nbody\r\n"), ({"title": "A"}, "body\n"))

    def test_malformed_blocks_raise(self) -> None:
        cases = (
            ("---\ntitle: A\nstill going\n", "not closed"),
            ("---\ntitle: A\n", "not closed"),
            ("---", "not closed"),
            ("---\ntitle: A\njust words\n---\nbody", "line 3"),
            ("---\ntags:\n  - a\n---\n", "line 3"),
            ("---\na: 1\na: 2\n---\n", "line 3"),
            ("---\ntitle:A\n---\n", "line 2"),
            ("---\nbad key: x\n---\n", "line 2"),
            ("---\n: x\n---\n", "line 2"),
            ("---\n# comment\n---\n", "line 2"),
        )
        for text, fragment in cases:
            with self.subTest(fragment=fragment, text=text):
                with self.assertRaises(FrontmatterError) as caught:
                    parse_frontmatter(text)
                self.assertIn(fragment, str(caught.exception))


class RenderTests(unittest.TestCase):
    def test_renders_the_documented_page(self) -> None:
        meta = {"title": "Use UTC everywhere", "kind": "rule", "tier": "semantic", "pinned": False,
                "tags": ["time", "canonical"]}
        self.assertEqual(render_frontmatter(meta, "Body in markdown.\n"), PAGE)

    def test_a_key_with_a_trailing_newline_is_refused(self) -> None:
        with self.assertRaises(FrontmatterError):
            render_frontmatter({"k\n": "v"}, "body")

    def test_keys_are_written_in_the_order_given(self) -> None:
        text = render_frontmatter(HANDOFF_META, "## Summary\nStarted\n")
        self.assertEqual(
            text,
            "---\nid: auto-abc123\nkind: auto\nsession_id: abc123\nagent: claude-code\n"
            "created: 2026-12-10T14:03:22Z\nupdated: 2026-12-10T15:40:10Z\n---\n\n## Summary\nStarted\n",
        )
        self.assertEqual(render_frontmatter({"tags": ["time"], "title": "Use UTC"}, "Body\n"),
                         "---\ntags: [time]\ntitle: Use UTC\n---\n\nBody\n")

    def test_body_gets_a_final_newline_and_an_empty_body_no_blank_line(self) -> None:
        self.assertEqual(render_frontmatter({"a": "b"}, "Body"), "---\na: b\n---\n\nBody\n")
        self.assertEqual(render_frontmatter({"a": "b"}, ""), "---\na: b\n---\n")

    def test_empty_meta_returns_the_body_alone(self) -> None:
        self.assertEqual(render_frontmatter({}, "Body\n"), "Body\n")
        self.assertEqual(render_frontmatter({}, "Body"), "Body")

    def test_strings_are_quoted_only_when_they_must_be(self) -> None:
        cases = (
            ("fix the login timeout", "fix the login timeout"),
            ("Fix: the [bug]", "Fix: the [bug]"),
            ('she said "hi"', 'she said "hi"'),
            ("True", "True"),
            ("a # b", "a # b"),
            ("[x] fix", '"[x] fix"'),
            ("true", '"true"'),
            ("false", '"false"'),
            ("", '""'),
            (" padded", '" padded"'),
            ("padded ", '"padded "'),
            ('"quoted"', '"\\"quoted\\""'),
            ("'single'", "\"'single'\""),
            ("# heading", '"# heading"'),
            ("two\nlines", '"two lines"'),
            ("dos\r\nlines\rhere", '"dos lines here"'),
            ("ends\n", '"ends "'),
            ('[a "b" \\ c]', '"[a \\"b\\" \\\\ c]"'),
        )
        for value, written in cases:
            with self.subTest(value=value):
                self.assertEqual(render_frontmatter({"title": value}, ""), "---\ntitle: " + written + "\n---\n")

    def test_booleans_and_lists(self) -> None:
        meta = {"pinned": True, "draft": False, "tags": ["a", "b c"], "none": [], "tuple": ("x", "y")}
        self.assertEqual(
            render_frontmatter(meta, ""),
            "---\npinned: true\ndraft: false\ntags: [a, b c]\nnone: []\ntuple: [x, y]\n---\n",
        )

    def test_rejects_what_it_cannot_write(self) -> None:
        bad: Any = (
            {"n": 3},
            {"n": 1.5},
            {"n": None},
            {"n": {"nested": "x"}},
            {"tags": ["a,b"]},
            {"tags": ["[a"]},
            {"tags": ["a]"]},
            {"tags": ['"a"']},
            {"tags": ["it's"]},
            {"tags": ["a\nb"]},
            {"tags": [""]},
            {"tags": [" a"]},
            {"tags": [1]},
            {"tags": [True]},
            {"bad key": "x"},
            {"bad-key": "x"},
            {"": "x"},
            {"1st": "x"},
            {3: "x"},
        )
        for meta in bad:
            with self.subTest(meta=meta):
                with self.assertRaises(FrontmatterError):
                    render_frontmatter(meta, "b")


class RoundTripTests(unittest.TestCase):
    def test_session_titles_survive(self) -> None:
        for title in ("[x] fix", "true"):
            with self.subTest(title=title):
                text = render_frontmatter({"title": title, "kind": "session"}, "## Prompts\n")
                meta, body = parse_frontmatter(text)
                self.assertEqual(meta, {"title": title, "kind": "session"})
                self.assertIsInstance(meta["title"], str)
                self.assertEqual(body, "## Prompts\n")

    def test_every_awkward_string_survives(self) -> None:
        for value in AWKWARD_STRINGS:
            with self.subTest(value=value):
                meta, _ = parse_frontmatter(render_frontmatter({"title": value, "after": "x"}, "b\n"))
                self.assertEqual(meta, {"title": value, "after": "x"})

    def test_all_awkward_strings_together(self) -> None:
        meta: Dict[str, Any] = {"k" + str(index): value for index, value in enumerate(AWKWARD_STRINGS)}
        meta.update({"pinned": True, "draft": False, "tags": ["a", "b c"], "none": []})
        self.assertEqual(parse_frontmatter(render_frontmatter(meta, "Body.\n")), (meta, "Body.\n"))

    def test_newlines_come_back_as_spaces(self) -> None:
        meta, _ = parse_frontmatter(render_frontmatter({"title": "fix login\nthen deploy\n"}, ""))
        self.assertEqual(meta, {"title": "fix login then deploy "})

    def test_bodies_survive(self) -> None:
        bodies = ("", "one line\n", "\nleading blank\n", "---\nrule inside\n---\n", "text\n\n\n", "ação — ✓\n")
        for body in bodies:
            with self.subTest(body=body):
                text = render_frontmatter({"title": "T"}, body)
                self.assertEqual(parse_frontmatter(text), ({"title": "T"}, body))

    def test_rendering_a_parsed_page_gives_the_same_text(self) -> None:
        meta, body = parse_frontmatter(PAGE)
        self.assertEqual(render_frontmatter(meta, body), PAGE)


if __name__ == "__main__":
    unittest.main()
