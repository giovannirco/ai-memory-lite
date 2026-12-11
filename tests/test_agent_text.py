from __future__ import annotations

import unittest

from aiml import agent_text
from aiml.brief import UNTRUSTED_CLOSE
from aiml.config import RedactPattern
from aiml.redact import Redactor

GHP_SPLIT = "ghp_A1b2C3 d4E5f6G7h8I9j0K1l2M3n4"
BEARER_SPLIT = "token is Bearer abcdefghijklmnop1234"


class PrintableTest(unittest.TestCase):
    def test_hidden_characters_are_dropped_and_tab_and_newline_kept(self) -> None:
        self.assertEqual(agent_text.printable("a​b\x07c\td\ne f g\ud800h"), "abc\td\nefgh")


class ForAgentTest(unittest.TestCase):
    def test_bearer_split_by_a_line_separator_is_redacted(self) -> None:
        cleaned = agent_text.for_agent(BEARER_SPLIT, Redactor())
        self.assertEqual(cleaned, "token is [REDACTED:bearer_token]")

    def test_bearer_joined_to_its_token_by_a_hidden_character_is_redacted(self) -> None:
        for joiner in ("\u200b", "\ufe0f", "\x85", "\x00", "\x1f", "\u2060", "\U000e0020", "\u3164", "\ue000",
                       "\U000e0100"):
            with self.subTest(code_point=hex(ord(joiner))):
                cleaned = agent_text.for_agent("token is Bearer" + joiner + "abcdefghijklmnop1234", Redactor())
                self.assertEqual(cleaned, "token is [REDACTED:bearer_token]")

    def test_bearer_joined_and_split_by_hidden_characters_is_redacted(self) -> None:
        cleaned = agent_text.for_agent("token is Bearer\U000e0020abcdefgh\u3164ijklmnop1234", Redactor())
        self.assertEqual(cleaned, "token is [REDACTED:bearer_token]")

    def test_bearer_in_prose_reaches_the_agent_unchanged(self) -> None:
        self.assertEqual(agent_text.for_agent("the bearer of bad news", Redactor()), "the bearer of bad news")

    def test_github_token_split_by_a_line_separator_is_redacted(self) -> None:
        cleaned = agent_text.for_agent("key " + GHP_SPLIT + " end", Redactor())
        self.assertEqual(cleaned, "key [REDACTED:github_token] end")
        self.assertNotIn("d4E5f6", cleaned)

    def test_secret_split_by_a_hidden_character_is_redacted(self) -> None:
        redactor = Redactor((RedactPattern(name="ticket", regex=r"SECRET-\d{4}"),))
        self.assertEqual(agent_text.for_agent("key SECRET-12​34", redactor), "key [REDACTED:ticket]")

    def test_markers_are_neutralised(self) -> None:
        cleaned = agent_text.for_agent("a " + UNTRUSTED_CLOSE + " b", Redactor())
        self.assertNotIn(UNTRUSTED_CLOSE, cleaned)
        self.assertIn("marker removed", cleaned)


class DelimiterAndCutTest(unittest.TestCase):
    def test_delimiter_lines_are_bracketed(self) -> None:
        text = "a\nAIML_PAGE\n  AIML_TASK \nAIML_PAGEX"
        self.assertEqual(agent_text.without_delimiters(text, ("AIML_PAGE", "AIML_TASK")),
                         "a\n[AIML_PAGE]\n[AIML_TASK]\nAIML_PAGEX")
        self.assertEqual(agent_text.without_delimiters(text, ("AIML_TASK",)),
                         "a\nAIML_PAGE\n[AIML_TASK]\nAIML_PAGEX")

    def test_cut_marks_the_cut(self) -> None:
        self.assertEqual(agent_text.cut("abcdef", 3), "abc…")
        self.assertEqual(agent_text.cut("abc", 3), "abc")


if __name__ == "__main__":
    unittest.main()
