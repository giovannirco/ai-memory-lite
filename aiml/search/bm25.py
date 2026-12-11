from __future__ import annotations

import math
from typing import Dict, List, Sequence


class Bm25:
    def __init__(self, documents: Sequence[Sequence[str]], k1: float = 1.2, b: float = 0.75) -> None:
        self._k1 = k1
        self._b = b
        self._counts: List[Dict[str, int]] = []
        self._lengths: List[int] = []
        self._document_frequency: Dict[str, int] = {}
        for document in documents:
            counts: Dict[str, int] = {}
            for token in document:
                counts[token] = counts.get(token, 0) + 1
            self._counts.append(counts)
            self._lengths.append(len(document))
            for token in counts:
                self._document_frequency[token] = self._document_frequency.get(token, 0) + 1
        total = len(self._lengths)
        self._average_length = sum(self._lengths) / total if total else 0.0

    def scores(self, terms: Sequence[str]) -> List[float]:
        total = len(self._counts)
        idf: Dict[str, float] = {}
        for term in terms:
            frequency = self._document_frequency.get(term, 0)
            if frequency == 0 or term in idf:
                continue
            idf[term] = math.log(1.0 + (total - frequency + 0.5) / (frequency + 0.5))
        results: List[float] = []
        for counts, length in zip(self._counts, self._lengths):
            score = 0.0
            for term, weight in idf.items():
                count = counts.get(term, 0)
                if count == 0:
                    continue
                norm = self._k1 * (1.0 - self._b + self._b * length / self._average_length)
                score += weight * count * (self._k1 + 1.0) / (count + norm)
            results.append(score)
        return results
