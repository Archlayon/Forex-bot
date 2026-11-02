import json
import unittest
from unittest import mock

from desk_news_interpretation import (
    _split_symbol,
    blocking_interpretations,
    interpret_news_headlines,
)
from local_llm_advisor import LocalLLMReviewer


class SplitSymbolTests(unittest.TestCase):
    def test_splits_six_char_symbol(self):
        self.assertEqual(_split_symbol("EURUSD"), ("EUR", "USD"))
        self.assertEqual(_split_symbol("GBPUSD"), ("GBP", "USD"))
        self.assertEqual(_split_symbol("USDJPY"), ("USD", "JPY"))
        self.assertEqual(_split_symbol("XAUUSD"), ("XAU", "USD"))

    def test_rejects_unmapped_symbol(self):
        for bad in ("EURUSD.m", "EUR", "EURUSDM", "", "EURUSDEUR"):
            with self.assertRaises(ValueError):
                _split_symbol(bad)


class InterpretNewsHeadlinesTests(unittest.TestCase):
    def _make_reviewer(self, enabled=True, available=True, summary=None, error=None):
        reviewer = mock.MagicMock(spec=LocalLLMReviewer)
        reviewer.enabled = enabled
        if error is not None:
            reviewer.review.side_effect = error
        else:
            advisory = mock.MagicMock()
            advisory.available = available
            advisory.summary = summary
            reviewer.review.return_value = advisory
        return reviewer

    def test_disabled_reviewer_blocks(self):
        reviewer = self._make_reviewer(enabled=False)
        interpretations = interpret_news_headlines(
            reviewer, "EURUSD", ["Eurozone CPI beats expectations"]
        )
        self.assertEqual(len(interpretations), 1)
        self.assertTrue(interpretations[0].should_block)
        self.assertEqual(interpretations[0].confidence, 100)

    def test_reviewer_raises_blocks(self):
        reviewer = self._make_reviewer(error=RuntimeError("LLM on fire"))
        interpretations = interpret_news_headlines(
            reviewer, "EURUSD", ["Eurozone CPI beats expectations"]
        )
        self.assertEqual(len(interpretations), 1)
        self.assertTrue(interpretations[0].should_block)
        self.assertEqual(interpretations[0].confidence, 100)

    def test_unparseable_output_blocks(self):
        reviewer = self._make_reviewer(
            available=True, summary="this is not json at all"
        )
        interpretations = interpret_news_headlines(
            reviewer, "EURUSD", ["Eurozone CPI beats expectations"]
        )
        self.assertEqual(len(interpretations), 1)
        self.assertTrue(interpretations[0].should_block)
        self.assertEqual(interpretations[0].confidence, 100)

    def test_unmapped_symbol_raises(self):
        reviewer = self._make_reviewer(enabled=True)
        with self.assertRaises(ValueError):
            interpret_news_headlines(reviewer, "EURUSD.m", ["headline"])


class BlockingInterpretationsTests(unittest.TestCase):
    def test_filters_by_confidence(self):
        interpretations = [
            mock.MagicMock(should_block=True, confidence=90),
            mock.MagicMock(should_block=True, confidence=50),
            mock.MagicMock(should_block=False, confidence=99),
        ]
        blockers = blocking_interpretations(
            interpretations, min_confidence=60
        )
        self.assertEqual(len(blockers), 1)
        self.assertEqual(blockers[0].confidence, 90)


if __name__ == "__main__":
    unittest.main()
