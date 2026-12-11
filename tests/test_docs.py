from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CITED = re.compile(r"(tests/test_\w+\.py)::(\w+)::(test_\w+)")
HEADINGS = ("What it reads", "What it writes", "What it runs", "What it never does", "What reaches the agent",
            "Properties and the tests that enforce them", "The installer", "Remaining risks",
            "How to check these claims")


class SecurityDocTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (ROOT / "SECURITY.md").read_text(encoding="utf-8")

    def test_outline(self) -> None:
        for heading in HEADINGS:
            self.assertRegex(self.text, r"(?m)^## (\d+\. )?%s" % re.escape(heading))

    def test_every_cited_test_exists(self) -> None:
        cited = CITED.findall(self.text)
        self.assertGreaterEqual(len(cited), 25)
        loader = unittest.TestLoader()
        for file_name, class_name, test_name in cited:
            name = "%s.%s.%s" % (file_name[:-3].replace("/", "."), class_name, test_name)
            suite = loader.loadTestsFromName(name)
            self.assertEqual(loader.errors, [], name)
            self.assertEqual(suite.countTestCases(), 1, name)

    def test_named_risks(self) -> None:
        for phrase in ("run `git` itself", "best effort", "second layer", "not being a security boundary",
                       "disk encryption", "8,192", "linked worktree", "work log repository is written by hooks",
                       "starts with `<agent-message`", "asked to do more", "before the hook prints"):
            self.assertIn(phrase, self.text)


class NoticeAndReadmeTests(unittest.TestCase):
    def test_notice(self) -> None:
        notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
        for part in ("78008738", "Fabio Akita", "MIT License", "Permission is hereby granted", "synth.rs",
                     "router.rs", "recap.rs"):
            self.assertIn(part, notice)

    def test_readme(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for part in ("install --agent claude-code", "uninstall --agent claude-code", "config.json", "SECURITY.md",
                     "never add a remote", "reload context", "worklog context", "worklog write", "memory-worklog",
                     "work log commit has not run 3 times in a row",
                     "your edits to `_day.md` and to the tool's task files are, staged or not", "memory-distill",
                     "pending_by_project", "statusline_command", "--no-statusline", "`⌕3`"):
            self.assertIn(part, readme)
        self.assertNotIn("user.email", readme)
