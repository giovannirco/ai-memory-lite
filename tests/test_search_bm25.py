from __future__ import annotations

import unittest

from aiml.search.bm25 import Bm25

DOCUMENTS = [["utc", "timestamp", "utc"], ["local", "time"], ["utc", "time", "zone", "offset"]]


class Bm25Tests(unittest.TestCase):
    def assert_scores(self, actual: list, expected: list) -> None:
        self.assertEqual(len(actual), len(expected))
        for got, want in zip(actual, expected):
            self.assertAlmostEqual(got, want, places=6)

    def test_single_term(self) -> None:
        self.assert_scores(Bm25(DOCUMENTS).scores(["utc"]), [0.646255, 0.0, 0.413603])

    def test_terms_are_summed(self) -> None:
        self.assert_scores(Bm25(DOCUMENTS).scores(["time", "utc"]), [0.646255, 0.544215, 0.827206])

    def test_repeated_term_counts_once(self) -> None:
        self.assert_scores(Bm25(DOCUMENTS).scores(["utc", "utc"]), [0.646255, 0.0, 0.413603])

    def test_no_match_and_empty_inputs(self) -> None:
        self.assertEqual(Bm25(DOCUMENTS).scores(["missing"]), [0.0, 0.0, 0.0])
        self.assertEqual(Bm25(DOCUMENTS).scores([]), [0.0, 0.0, 0.0])
        self.assertEqual(Bm25([]).scores(["utc"]), [])
        self.assertEqual(Bm25([[], []]).scores(["utc"]), [0.0, 0.0])

    def test_term_in_every_document_still_scores_above_zero(self) -> None:
        scores = Bm25([["a", "b"], ["a", "c"]]).scores(["a"])
        self.assertTrue(all(score > 0.0 for score in scores))
