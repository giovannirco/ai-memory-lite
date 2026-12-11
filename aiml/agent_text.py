from __future__ import annotations

import unicodedata
from typing import Sequence

from aiml.brief import IGNORABLE_CODE_POINTS, escape_untrusted
from aiml.pages import ALLOWED_CONTROLS, HIDDEN_CATEGORIES
from aiml.redact import Redactor

CUT_MARK = "…"
_DROPPED_CATEGORIES = HIDDEN_CATEGORIES + ("Cs",)


def printable(text: str) -> str:
    return "".join(character for character in text if character in ALLOWED_CONTROLS or (
        ord(character) not in IGNORABLE_CODE_POINTS and unicodedata.category(character) not in _DROPPED_CATEGORIES))


def for_agent(text: str, redactor: Redactor) -> str:
    return redactor.scrub(escape_untrusted(printable(redactor.scrub(text))))


def without_delimiters(text: str, delimiters: Sequence[str]) -> str:
    return "\n".join("[" + line.strip() + "]" if line.strip() in delimiters else line for line in text.split("\n"))


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + CUT_MARK
