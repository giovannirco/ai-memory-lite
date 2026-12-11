from __future__ import annotations

from typing import Dict, Sequence

AUTHORITY_MIN = 0.55
AUTHORITY_MAX = 1.50

_KIND_ADJUSTMENTS: Dict[str, float] = {
    "rule": 0.15,
    "decision": 0.15,
    "procedure": 0.12,
    "gotcha": 0.12,
    "preference": 0.12,
    "concept": 0.07,
    "state": 0.07,
    "session": -0.15,
}

_TIER_ADJUSTMENTS: Dict[str, float] = {
    "semantic": 0.10,
    "procedural": 0.10,
    "episodic": -0.08,
    "working": -0.03,
}


def _normalize_tag(tag: str) -> str:
    return tag.strip().lower().replace("_", "-")


def authority(kind: str, tier: str, pinned: bool, tags: Sequence[str]) -> float:
    normalized = {_normalize_tag(tag) for tag in tags}
    value = 1.0
    value += _KIND_ADJUSTMENTS.get(kind, 0.0)
    value += _TIER_ADJUSTMENTS.get(tier, 0.0)
    if pinned:
        value += 0.08
    if "canonical" in normalized or "source-of-truth" in normalized:
        value += 0.20
    if "active" in normalized:
        value += 0.05
    if "do-not-answer-from" in normalized or "test-fixture" in normalized:
        value = min(value, 0.55)
    elif "superseded" in normalized:
        value = min(value, 0.65)
    elif "historical" in normalized:
        value = min(value, 0.80)
    return max(AUTHORITY_MIN, min(AUTHORITY_MAX, value))
