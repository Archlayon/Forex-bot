import unittest

from desk_news_interpretation import (
    _split_symbol,
    blocking_interpretations,
    deterministic_interpretation,
)


class DeterministicNewsInterpretationTests(unittest.TestCase):
    def test_splits_six_character_symbols(self):
        self.assertEqual(_split_symbol("EURUSD"), ("EUR", "USD"))
        self.assertEqual(_split_symbol("GBPUSD"), ("GBP", "USD"))
        self.assertEqual(_split_symbol("USDJPY"), ("USD", "JPY"))
        self.assertEqual(_split_symbol("XAUUSD"), ("XAU", "USD"))

    def test_rejects_unmapped_symbols(self):
        for bad in ("EURUSD.m", "EUR", "EURUSDM", "", "EURUSDEUR"):
            with self.subTest(symbol=bad), self.assertRaises(ValueError):
                _split_symbol(bad)

    def test_only_matching_high_impact_headlines_are_blocked(self):
        interpretations = deterministic_interpretation(
            "EURUSD",
            (
                "European Central Bank rate decision expected",
                "Local football team wins final",
                "Bank of Japan announces a policy change",
            ),
        )

        blockers = blocking_interpretations(interpretations)

        self.assertEqual(
            tuple(item.headline for item in blockers),
            ("European Central Bank rate decision expected",),
        )


if __name__ == "__main__":
    unittest.main()
