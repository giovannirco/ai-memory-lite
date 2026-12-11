from __future__ import annotations

import time
import unittest

from aiml.search.tokenize import STOPWORDS, index_tokens, query_terms, tokenize


class TokenizeTests(unittest.TestCase):
    def test_accents_are_folded_and_case_lowered(self) -> None:
        self.assertEqual(tokenize("Configuração de AMBIENTE"), ["configuracao", "de", "ambiente"])
        self.assertEqual(tokenize("naïve café ﬁle"), ["naive", "cafe", "file"])

    def test_path_characters_stay_inside_tokens(self) -> None:
        self.assertEqual(
            tokenize("see src/aiml/hooks.py and foo_bar-baz"), ["see", "src/aiml/hooks", "py", "and", "foo_bar-baz"]
        )
        self.assertEqual(tokenize("timeout=30s; retry(3)"), ["timeout", "30s", "retry", "3"])

    def test_edge_punctuation_is_stripped(self) -> None:
        self.assertEqual(tokenize("- item --flag /abs/path/ --- a_b"), ["item", "flag", "abs/path", "a_b"])
        self.assertEqual(tokenize(""), [])
        self.assertEqual(tokenize("?! ... --"), [])

    def test_index_tokens_add_the_parts_of_compound_tokens(self) -> None:
        self.assertEqual(
            index_tokens("see src/aiml/hooks.py and use-utc"),
            ["see", "src/aiml/hooks", "src", "aiml", "hooks", "py", "and", "use-utc", "use", "utc"],
        )


class QueryTermsTests(unittest.TestCase):
    def test_stopword_list_is_upstreams(self) -> None:
        self.assertEqual(len(STOPWORDS), 57)
        self.assertTrue({"the", "how", "what", "should", "your"} <= STOPWORDS)
        self.assertFalse({"not", "no", "use"} & STOPWORDS)

    def test_stopwords_are_dropped(self) -> None:
        self.assertEqual(query_terms("How do I rotate the staging password"), ["rotate", "staging", "password"])

    def test_query_of_only_stopwords_keeps_them_all(self) -> None:
        self.assertEqual(query_terms("what is it"), ["what", "is", "it"])

    def test_compound_terms_expand_and_duplicates_collapse(self) -> None:
        self.assertEqual(query_terms("the use-utc rule"), ["use-utc", "use", "utc", "rule"])
        self.assertEqual(query_terms("how-to guide"), ["how-to", "guide"])
        self.assertEqual(query_terms("UTC utc Utc"), ["utc"])

    def test_empty_query(self) -> None:
        self.assertEqual(query_terms("   "), [])
        self.assertEqual(query_terms("?!"), [])

    def test_large_query_is_deduplicated_in_linear_time_keeping_order(self) -> None:
        words = ["w{}".format(i) for i in range(50000)]
        query = " ".join(words + list(reversed(words)))
        started = time.monotonic()
        terms = query_terms(query)
        elapsed = time.monotonic() - started
        self.assertEqual(terms, words)
        self.assertLess(elapsed, 2.0)
