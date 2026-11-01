import unittest
from pathlib import Path

import live_trader
from native_desk_views import pnl_tag


ROOT = Path(__file__).resolve().parents[1]


class LauncherCompatibilityTests(unittest.TestCase):
    def test_legacy_entrypoints_route_to_native_app(self):
        for filename in ("desktop_app.py", "run_desk.py", "tray_desk.pyw"):
            with self.subTest(filename=filename):
                source = (ROOT / filename).read_text(encoding="utf-8")
                self.assertIn("from native_desk import main", source)
                self.assertNotIn("live_trader.py", source)

    def test_packaged_executable_starts_native_desk(self):
        source = (ROOT / "InstitutionalQuantDesk.spec").read_text(encoding="utf-8")
        self.assertIn('["native_desk.py"]', source)
        self.assertNotIn("tray_desk.pyw", source)
        self.assertNotIn("live_trader.py", source)

    def test_retired_live_trader_refuses_to_trade(self):
        self.assertEqual(live_trader.main(), 2)

    def test_pnl_view_uses_red_for_losses_green_for_profits_and_neutral_for_zero(self):
        self.assertEqual(pnl_tag(-0.01), "pnl_negative")
        self.assertEqual(pnl_tag(0.01), "pnl_positive")
        self.assertEqual(pnl_tag(0.0), "pnl_even")


if __name__ == "__main__":
    unittest.main()
