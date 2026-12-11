from __future__ import annotations

import re
import unicodedata
from typing import FrozenSet, List, Set

STOPWORDS: FrozenSet[str] = frozenset(
    (
        "a an and are as at be been but by can could did do does for from had has have how i if in is it its me "
        "my of on or our she should so that the their them they this to was we were what when where which who why "
        "will with would you your"
    ).split()
)

_JOINERS = "/_-"
_JOINER_SPLIT = re.compile(r"[/_-]+")


def tokenize(text: str) -> List[str]:
    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(c for c in decomposed if not unicodedata.combining(c)).lower()
    tokens: List[str] = []
    current: List[str] = []
    for c in folded + " ":
        if c.isalnum() or c in _JOINERS:
            current.append(c)
            continue
        if current:
            token = "".join(current).strip(_JOINERS)
            if token:
                tokens.append(token)
            current = []
    return tokens


def _parts(token: str) -> List[str]:
    if not any(c in _JOINERS for c in token):
        return []
    return [part for part in _JOINER_SPLIT.split(token) if part]


def index_tokens(text: str) -> List[str]:
    result: List[str] = []
    for token in tokenize(text):
        result.append(token)
        result.extend(_parts(token))
    return result


def query_terms(query: str) -> List[str]:
    tokens = tokenize(query)
    kept = [token for token in tokens if token not in STOPWORDS]
    only_stopwords = not kept
    if only_stopwords:
        kept = tokens
    terms: List[str] = []
    seen: Set[str] = set()
    for token in kept:
        candidates = [token] + [part for part in _parts(token) if only_stopwords or part not in STOPWORDS]
        for candidate in candidates:
            if candidate not in seen:
                seen.add(candidate)
                terms.append(candidate)
    return terms
