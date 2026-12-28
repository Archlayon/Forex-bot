import unittest
from tkinter import ttk
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

from native_desk import NativeDesk


class NativeLearningPanelTests(unittest.TestCase):
    def test_learning_panel_uses_fields_available_in_stored_records(self):
        setup = SimpleNamespace(
            created_at=1_700_000_000,
            symbol="EURUSD",
            side="BUY",
            strategy_label="Baseline",
            outcome="WIN",
            actual_net_r=1.25,
            improvement_note="",
            lessons_learned=(),
            mfe_r=None,
            mae_r=None,
            source="LIVE_TRADE",
        )
        blocked_trade = SimpleNamespace(
            timestamp=1_700_000_000,
            symbol="EURUSD",
            signal="SELL",
            strategy_id="baseline",
            confluence_score=0.6,
            block_reasons=("Spread too wide.",),
            blocked_by="spread",
        )
        desk = NativeDesk.__new__(NativeDesk)
        desk.coordinator = SimpleNamespace(
            learned_setups=SimpleNamespace(
                recent=mock.Mock(return_value=(setup,))
            ),
            blocked_trades=SimpleNamespace(
                recent=mock.Mock(return_value=(blocked_trade,))
            ),
        )
        desk._card = mock.Mock(return_value=mock.Mock())
        tree = mock.Mock()

        with (
            patch("tkinter.Frame", return_value=mock.Mock()),
            patch("tkinter.Text", return_value=mock.Mock()),
            patch.object(ttk, "Notebook", return_value=mock.Mock()),
            patch.object(ttk, "Treeview", return_value=tree),
        ):
            NativeDesk._build_trade_log_panel(desk, object())

        trade_log_values = tree.insert.call_args_list[0].kwargs["values"]
        blocked_values = tree.insert.call_args_list[2].kwargs["values"]
        self.assertEqual(trade_log_values[6], "—")
        self.assertEqual(blocked_values[2], "SELL")


if __name__ == "__main__":
    unittest.main()
