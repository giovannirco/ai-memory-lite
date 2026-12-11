from __future__ import annotations

import unittest

from aiml.search.authority import AUTHORITY_MAX, AUTHORITY_MIN, authority


class AuthorityTests(unittest.TestCase):
    def test_table(self) -> None:
        cases = (
            (("rule", "semantic", False, []), 1.25),
            (("decision", "semantic", False, []), 1.25),
            (("rule", "semantic", True, []), 1.33),
            (("rule", "semantic", True, ["canonical"]), 1.50),
            (("gotcha", "semantic", False, []), 1.22),
            (("procedure", "procedural", False, []), 1.22),
            (("state", "semantic", False, []), 1.17),
            (("concept", "semantic", False, []), 1.17),
            (("note", "semantic", False, []), 1.10),
            (("note", "working", False, ["active"]), 1.02),
            (("session", "episodic", False, []), 0.77),
            (("native", "", False, []), 1.00),
            (("decision", "semantic", False, ["historical"]), 0.80),
            (("decision", "semantic", False, ["Superseded"]), 0.65),
            (("decision", "semantic", False, ["canonical", "superseded"]), 0.65),
            (("note", "", False, ["test_fixture"]), 0.55),
            (("decision", "semantic", False, [" Source_Of_Truth "]), 1.45),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                self.assertAlmostEqual(authority(*arguments), expected, places=9)

    def test_bounds(self) -> None:
        self.assertEqual((AUTHORITY_MIN, AUTHORITY_MAX), (0.55, 1.50))
        self.assertAlmostEqual(authority("session", "episodic", False, ["do-not-answer-from"]), AUTHORITY_MIN)
        self.assertAlmostEqual(authority("rule", "semantic", True, ["canonical", "active"]), AUTHORITY_MAX)
