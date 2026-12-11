from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import List

from aiml.adapters.claude_code import ClaudeCodeAdapter
from aiml.config import Models
from tests import support
from tests.worklog_fixtures import make_worklog_config

TOOL_DIR = Path(__file__).resolve().parents[1]
AGENT = TOOL_DIR / "agents" / "claude-code" / "memory-worklog.md.tmpl"
SKILL = TOOL_DIR / "skills" / "claude-code" / "memory-worklog" / "SKILL.md.tmpl"
COMMAND_TOKEN = re.compile(
    r"(\{\{AIML\}\}|cd|ls|cat|git|bash|sh|zsh|echo|grep|find|rm|sed|awk|env|sudo|[\w./-]*python[\d.]*|[/.$~]\S*)$")
TOOL_COMMAND = re.compile(r"\{\{AIML\}\} worklog (context|write)( --[a-z]+ <[a-z-]+>)+( <<'AIML_TASK')?")
SKILL_MENTIONS = ("{{AIML}} worklog context", "{{AIML}} worklog write")
TASK_SHAPE_LINE = re.compile(r"(# <[^>]+>|Status: in-progress|## [A-Z][a-z]+|- (\[[x ]\] )?<[^>]+>|<[^>]+>)?")


def frontmatter_lines(text: str) -> list:
    lines = text.split("\n")
    return lines[1:lines.index("---", 1)]


def indented_blocks(text: str) -> List[List[str]]:
    lines = text.split("\n")
    blocks: List[List[str]] = []
    current: List[str] = []
    for index, line in enumerate(lines):
        if line.startswith("    "):
            current.append(line[4:])
        elif line == "" and current and index + 1 < len(lines) and lines[index + 1].startswith("    "):
            current.append("")
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks


def prose_of(text: str) -> str:
    return "\n".join(line for line in text.split("\n") if not line.startswith("    "))


class TemplateTests(unittest.TestCase):
    def test_agent_template(self) -> None:
        text = AGENT.read_text(encoding="utf-8")
        head = frontmatter_lines(text)
        self.assertIn("name: memory-worklog", head)
        self.assertIn("tools: Bash", head)
        self.assertIn("model: {{MODEL_WORKLOG}}", head)
        self.assertIn("{{AIML}} worklog context --project <key> --session <session-id>", text)
        self.assertIn("{{AIML}} worklog write --project <key> --session <session-id> --slug <slug> <<'AIML_TASK'", text)
        for heading in ("Status: in-progress", "## Summary", "## References", "## Progress", "## Findings",
                        "## Decisions", "## Next"):
            self.assertIn(heading, text)

    def test_skill_template(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        head = frontmatter_lines(text)
        self.assertIn("name: memory-worklog", head)
        self.assertIn("context: fork", head)
        self.assertIn("agent: memory-worklog", head)
        self.assertIn("$ARGUMENTS", text)
        self.assertIn("{{AIML}} worklog context", text)
        self.assertIn("{{AIML}} worklog write", text)

    def test_installer_renders_both_with_the_configured_model(self) -> None:
        home = support.isolate_environment(self)
        config = make_worklog_config(home, models=Models(worklog="sonnet", distill="opus"))
        adapter = ClaudeCodeAdapter(home=home, policy_files=[])
        changes = adapter.plan_install(TOOL_DIR, Path("/usr/bin/python3"), config)
        by_path = {str(change.path): change.new_text or "" for change in changes}
        agent = by_path[str(home / ".claude" / "agents" / "memory-worklog.md")]
        skill = by_path[str(home / ".claude" / "skills" / "memory-worklog" / "SKILL.md")]
        prefix = "/usr/bin/python3 %s/aiml.py" % TOOL_DIR
        self.assertIn("model: sonnet", agent)
        self.assertIn(prefix + " worklog context --project", agent)
        self.assertIn(prefix + " worklog write --project", agent)
        self.assertNotIn("{{", agent)
        self.assertNotIn("{{", skill)
        self.assertIn("agent: memory-worklog", skill)

    def test_agent_template_guards_the_heredoc_and_the_retry(self) -> None:
        text = " ".join(AGENT.read_text(encoding="utf-8").split())
        self.assertIn("No line of the task file may be exactly `AIML_TASK`", text)
        self.assertIn("run the same command once more with the corrected task file or slug", text)
        self.assertIn("never another way of running it", text)
        self.assertIn("If a value holds anything other than letters, digits, `.`, `_` or `-`", text)
        self.assertNotIn("fix what its error line names", text)

    def test_template_commands_are_only_the_tool(self) -> None:
        for path, heredocs in ((AGENT, 1), (SKILL, 0)):
            text = path.read_text(encoding="utf-8")
            with self.subTest(template=path.name):
                commands = [line.strip() for line in text.split("\n")
                            if line.strip() and COMMAND_TOKEN.match(line.strip().split()[0])]
                for command in commands:
                    self.assertTrue(command.startswith("{{AIML}} worklog "), command)
                    self.assertIsNotNone(TOOL_COMMAND.fullmatch(command), command)
                self.assertEqual(len(re.findall(r"\{\{AIML\}\}(?! worklog (?:context|write)\b)", text)), 0)
                self.assertEqual(text.count("<<"), heredocs)
                self.assertEqual(len([command for command in commands if "<<" in command]), heredocs)
                if heredocs:
                    self.assertIn("\n    AIML_TASK\n", text)
                prose = prose_of(text)
                self.assertEqual(prose.count("{{AIML}}"), prose.count("`{{AIML}} "))
                spans = re.findall(r"`(\{\{AIML\}\} [^`\n]*)`", prose)
                self.assertEqual(len(spans), prose.count("{{AIML}}"))
                for span in spans:
                    self.assertTrue(path == SKILL and span in SKILL_MENTIONS, span)
        blocks = indented_blocks(AGENT.read_text(encoding="utf-8"))
        self.assertEqual(len(blocks), 3)
        context, shape, write = blocks
        self.assertEqual(len(context), 1)
        self.assertIsNotNone(TOOL_COMMAND.fullmatch(context[0]), context[0])
        self.assertNotIn("<<", context[0])
        for line in shape:
            self.assertIsNotNone(TASK_SHAPE_LINE.fullmatch(line), line)
        self.assertEqual(len(write), 3)
        self.assertIsNotNone(TOOL_COMMAND.fullmatch(write[0]), write[0])
        self.assertTrue(write[0].endswith(" <<'AIML_TASK'"), write[0])
        self.assertEqual(write[1:], ["<the whole task file>", "AIML_TASK"])
