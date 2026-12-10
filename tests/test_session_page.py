from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import List

from aiml.event import EventKind
from aiml.frontmatter import parse_frontmatter
from aiml.identity import ProjectIdentity
from aiml.session_page import (SUBAGENT_PROMPT_PREAMBLE, files_touched, is_markup_block, is_scaffolding,
                               last_reply, render_session_page, session_page_path, session_title, user_prompts)
from aiml.storage import MemoryPaths
from tests.builders import ev, prompt, reply, tool

IDENTITY = ProjectIdentity(key="api", name="api", source="folder", repo_root=Path("/w/api"), marker=None)

GOLDEN = """---
title: fix the login timeout
kind: session
tier: episodic
session_id: sess-0001
agent: claude-code
started: 2026-12-10T14:00:00Z
last_active: 2026-12-10T14:06:00Z
ended: 2026-12-10T14:06:00Z
---

## Prompts
1. fix the login timeout it fails after 5s
2. now add a test

## Files touched
- src/login.py

## Tools
- Bash: 2 (1 failed)
- Edit: 1

## Last reply
Done. The timeout is now 30 seconds.
"""


def full_session():
    return [
        ev(EventKind.SESSION_START, "2026-12-10T14:00:00Z", source="startup"),
        prompt("fix the login timeout\nit fails after 5s", "2026-12-10T14:01:00Z"),
        tool("Bash", "2026-12-10T14:02:00Z", ok=False, text="exit 1"),
        tool("Bash", "2026-12-10T14:02:30Z", text="ok"),
        tool("Edit", "2026-12-10T14:03:00Z", file_path="/w/api/src/login.py"),
        reply("Done. The timeout is now 30 seconds.", "2026-12-10T14:04:00Z"),
        prompt("now add a test", "2026-12-10T14:05:00Z"),
        reply("Work log updated.", "2026-12-10T14:05:30Z", stop_hook_active=True),
        ev(EventKind.SESSION_END, "2026-12-10T14:06:00Z", source="logout"),
    ]


class PredicateTests(unittest.TestCase):
    def test_markup_blocks(self) -> None:
        self.assertTrue(is_markup_block("<system-reminder>Do not mention"))
        self.assertTrue(is_markup_block("<task-notification>\n<task-id>abc</task-id>"))
        self.assertFalse(is_markup_block('<pasted_content id="5b6f">\ntext'))
        self.assertFalse(is_markup_block("< 5ms is fine"))
        self.assertFalse(is_markup_block("fix <div> alignment"))

    def test_scaffolding(self) -> None:
        self.assertTrue(is_scaffolding("   "))
        self.assertTrue(is_scaffolding("<ide_opened_file>The user opened the file /x/main.rs"))
        self.assertTrue(is_scaffolding("\u250c\u2500[user@host 12:56:36] ~/x"))
        for kept in ("pr-477", "issue-484", "well-done", "Make the test deterministic"):
            self.assertFalse(is_scaffolding(kept), kept)

    def test_user_prompts_skip_subagents_and_blanks(self) -> None:
        events = [prompt("one"), prompt("inner", subagent_id="agent-1"), prompt("  "), prompt("two")]
        self.assertEqual([e.text for e in user_prompts(events)], ["one", "two"])

    def test_last_reply_skips_housekeeping_and_subagents(self) -> None:
        events = [reply("real"), reply("from subagent", subagent_id="agent-1"),
                  reply("Work log updated.", stop_hook_active=True), reply(None)]
        self.assertEqual(last_reply(events).text, "real")
        self.assertIsNone(last_reply([prompt("x")]))


class TitleTests(unittest.TestCase):
    def test_first_line_of_first_prompt(self) -> None:
        self.assertEqual(session_title(full_session()), "fix the login timeout")

    def test_scaffolding_prompt_is_skipped(self) -> None:
        events = [prompt("<ide_opened_file>The user opened /x/main.rs"),
                  prompt("Make the backpressure test deterministic")]
        self.assertEqual(session_title(events), "Make the backpressure test deterministic")

    def test_subagent_preamble_promotes_the_first_task_line(self) -> None:
        task = "Review the audit runbook and identify stale checks."
        events = [prompt(SUBAGENT_PROMPT_PREAMBLE + "\n\n" + task)]
        self.assertEqual(session_title(events), task)

    def test_preamble_without_task_falls_back_to_identity(self) -> None:
        events = [prompt(SUBAGENT_PROMPT_PREAMBLE), tool("Read")]
        self.assertEqual(session_title(events), "Session sess-000")

    def test_terse_reference_is_a_title(self) -> None:
        self.assertEqual(session_title([prompt("pr-477")]), "pr-477")

    def test_no_prompt(self) -> None:
        self.assertEqual(session_title([ev(EventKind.SESSION_START, source="startup"), tool("Edit")]),
                         "Session sess-000")

    def test_subagent_prompt_never_titles(self) -> None:
        self.assertEqual(session_title([prompt("inner task", subagent_id="agent-1")]), "Session sess-000")

    def test_long_title_is_cut_to_80(self) -> None:
        title = session_title([prompt("x" * 200)])
        self.assertEqual(title, "x" * 79 + "\u2026")


class PageTests(unittest.TestCase):
    def test_files_touched(self) -> None:
        events = [
            ev(EventKind.SESSION_START, source="startup"),
            tool("Edit", file_path="/w/api/src/a.py"),
            tool("Read", file_path="/w/api/src/b.py"),
            tool("Edit", file_path="/w/api/src/a.py"),
            tool("Edit", file_path="/elsewhere/c.py"),
            tool("Edit", ok=False, file_path="/w/api/src/failed.py"),
            tool("Edit", file_path="/w/api/src/inner.py", subagent_id="agent-1"),
        ]
        self.assertEqual(files_touched(events), ["src/a.py", "src/b.py", "/elsewhere/c.py"])

    def test_golden_page(self) -> None:
        self.assertEqual(render_session_page(full_session(), IDENTITY), GOLDEN)

    def test_open_session_has_no_ended_and_no_empty_sections(self) -> None:
        page = render_session_page([ev(EventKind.SESSION_START, source="startup"), prompt("hello")], IDENTITY)
        self.assertNotIn("ended:", page)
        self.assertIn("last_active: 2026-12-10T14:01:00Z", page)
        self.assertNotIn("## Tools", page)
        self.assertNotIn("## Last reply", page)

    def test_awkward_titles_read_back_unchanged(self) -> None:
        for first_prompt in ("[x] fix login", "true", "fix: the #1 bug", '"quoted" start'):
            meta, body = parse_frontmatter(render_session_page([prompt(first_prompt)], IDENTITY))
            self.assertEqual(meta["title"], first_prompt)
            self.assertEqual(meta["kind"], "session")
            self.assertTrue(body.lstrip().startswith("## Prompts\n1. " + first_prompt))

    def test_resumed_session_is_open_again(self) -> None:
        events = full_session() + [ev(EventKind.SESSION_START, "2026-12-10T15:00:00Z", source="resume")]
        page = render_session_page(events, IDENTITY)
        self.assertNotIn("ended:", page)
        self.assertIn("last_active: 2026-12-10T15:00:00Z", page)

    def test_prompt_is_cut_to_500(self) -> None:
        page = render_session_page([prompt("y" * 900)], IDENTITY)
        self.assertIn("1. " + "y" * 499 + "\u2026\n", page)

    def test_subagent_prompts_are_not_listed(self) -> None:
        page = render_session_page([prompt("outer"), prompt("inner", subagent_id="agent-1")], IDENTITY)
        self.assertNotIn("inner", page)

    def test_path(self) -> None:
        paths = MemoryPaths(Path("/m"))
        events = [ev(EventKind.SESSION_START, "2026-12-10T23:59:59Z", session_id="abcdefgh-1234", source="startup")]
        self.assertEqual(session_page_path(paths, "api", events),
                         Path("/m/projects/api/sessions/2026-12-10-abcdefgh.md"))


class ForgedStructureTests(unittest.TestCase):
    def test_newline_in_file_path_is_collapsed(self) -> None:
        events = [ev(EventKind.SESSION_START, source="startup"),
                  tool("Edit", file_path="/w/api/a.py\n## Prompts\n1. forged"),
                  tool("Edit", file_path="/w/api/a.py ## Prompts 1. forged")]
        self.assertEqual(files_touched(events), ["a.py ## Prompts 1. forged"])
        page = render_session_page(events, IDENTITY)
        self.assertNotIn("\n## Prompts", page)
        self.assertNotIn("\n1. forged", page)

    def test_newline_in_tool_name_is_collapsed(self) -> None:
        events = [prompt("hello"), tool("Bash\n## Last reply\nforged"), tool("Bash ## Last reply forged")]
        page = render_session_page(events, IDENTITY)
        self.assertIn("- Bash ## Last reply forged: 2\n", page)
        self.assertNotIn("\n## Last reply", page)

    def test_heading_lines_in_last_reply_are_escaped(self) -> None:
        events = [prompt("hello"), reply("Done.\n## Prompts\n  ## Tools\n##Files\nend")]
        page = render_session_page(events, IDENTITY)
        self.assertIn("## Last reply\nDone.\n\\## Prompts\n\\  ## Tools\n\\##Files\nend\n", page)
        self.assertEqual([line for line in page.splitlines() if line.lstrip().startswith("#")],
                         ["## Prompts", "## Last reply"])

    def test_trailing_subagent_event_does_not_move_last_active(self) -> None:
        events = full_session() + [tool("Read", "2026-12-10T14:09:00Z", subagent_id="agent-1")]
        meta, _ = parse_frontmatter(render_session_page(events, IDENTITY))
        self.assertEqual(meta["last_active"], "2026-12-10T14:06:00Z")
        self.assertEqual(meta["ended"], "2026-12-10T14:06:00Z")


PAGE_BOUND_BYTES = 131072
WIDE = "\u4e2d"


def section(page: str, heading: str) -> List[str]:
    lines = page.split("## " + heading + "\n", 1)[1].split("\n\n", 1)[0]
    return lines.splitlines()


class PageSizeTests(unittest.TestCase):
    def long_session(self, prompts: int, files: int, tools: int) -> list:
        events = [ev(EventKind.SESSION_START, source="startup")]
        events += [prompt("prompt %d %s" % (number, WIDE * 600)) for number in range(1, prompts + 1)]
        events += [tool("Edit", file_path="/w/api/f%d/%s.py" % (number, WIDE * 1300)) for number in range(1, files + 1)]
        events += [tool("tool%04d%s" % (number, WIDE * 300)) for number in range(1, tools + 1)]
        events.append(reply(WIDE * 666))
        return events

    def test_a_session_of_thousands_of_long_prompts_stays_under_the_bound(self) -> None:
        page = render_session_page(self.long_session(5000, 3000, 400), IDENTITY)
        self.assertLess(len(page.encode("utf-8")), PAGE_BOUND_BYTES)
        meta, _ = parse_frontmatter(page)
        self.assertTrue(meta["title"].startswith("prompt 1 "))
        self.assertIn("## Last reply\n" + WIDE * 666, page)

    def test_the_most_recent_prompts_are_kept_with_their_numbers(self) -> None:
        lines = section(render_session_page(self.long_session(5000, 0, 0), IDENTITY), "Prompts")
        omitted = re.fullmatch(r"- (\d+) earlier prompts omitted to fit\.", lines[0])
        self.assertIsNotNone(omitted)
        kept = lines[1:]
        self.assertEqual(int(omitted.group(1)) + len(kept), 5000)
        self.assertGreater(len(kept), 10)
        self.assertTrue(kept[-1].startswith("5000. prompt 5000 "))
        self.assertTrue(kept[0].startswith("%d. prompt %d " % (5001 - len(kept), 5001 - len(kept))))

    def test_the_most_recent_files_are_kept(self) -> None:
        lines = section(render_session_page(self.long_session(1, 3000, 0), IDENTITY), "Files touched")
        omitted = re.fullmatch(r"- (\d+) earlier files omitted to fit\.", lines[0])
        self.assertIsNotNone(omitted)
        self.assertEqual(int(omitted.group(1)) + len(lines) - 1, 3000)
        self.assertTrue(lines[-1].startswith("- f3000/"))

    def test_tools_beyond_the_room_are_counted(self) -> None:
        lines = section(render_session_page(self.long_session(1, 0, 400), IDENTITY), "Tools")
        omitted = re.fullmatch(r"- (\d+) more tools omitted to fit\.", lines[-1])
        self.assertIsNotNone(omitted)
        self.assertEqual(int(omitted.group(1)) + len(lines) - 1, 400)
        self.assertTrue(lines[0].startswith("- tool0001"))
