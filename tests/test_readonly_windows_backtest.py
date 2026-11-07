import math
import unittest

from run_readonly_windows_backtest import _json_safe


class ReadOnlyBacktestRunnerTests(unittest.TestCase):
    def test_non_finite_values_are_json_safe(self):
        payload = {"positive": math.inf, "negative": -math.inf, "nested": [1.0, math.nan]}
        self.assertEqual(
            _json_safe(payload),
            {"positive": None, "negative": None, "nested": [1.0, None]},
        )

    def test_plain_values_are_preserved(self):
        payload = {"mode": "demo", "fold": {"trades": 8, "net_r": 1.25}}
        self.assertEqual(_json_safe(payload), payload)


if __name__ == "__main__":
    unittest.main()
