import tempfile
import unittest
from pathlib import Path

from desk_journal import DemoTradeJournal
from desk_learning import TradePathMetrics
from desk_strategy import BASELINE_STRATEGY, STRATEGY_LIBRARY_VERSION
from mt5_demo import DemoDeal

REGIME = "D1:UP|H4:UP|H1:UP|M30:UP|M15:UP"


def add_completed_trade(
    journal: DemoTradeJournal,
    position_id: int,
    net_pnl: float,
    net_r: float,
    *,
    account_login: int = 77,
    account_server: str = "Practice-A",
    market_regime: str = REGIME,
) -> None:
    timestamp = 1_800_000_000_000 + position_id * 1_000
    order_ticket = 10_000 + position_id
    journal.record_trade_context(
        account_login=account_login,
        account_server=account_server,
        order_ticket=order_ticket,
        symbol="EURUSD",
        side="BUY",
        context={
            "strategy_id": BASELINE_STRATEGY,
            "strategy_version": STRATEGY_LIBRARY_VERSION,
            "session": "London",
            "market_regime": market_regime,
            "high_impact_event": False,
            "rationale": "Test setup",
        },
        timestamp=timestamp // 1_000,
    )
    journal.record_deals(
        (
            DemoDeal(
                ticket=20_000 + position_id * 2,
                timestamp=timestamp,
                symbol="EURUSD",
                side="BUY",
                entry="IN",
                volume=0.1,
                price=1.1,
                profit=0,
                commission=0,
                swap=0,
                fee=0,
                reason="EXPERT",
                position_id=position_id,
                order_ticket=order_ticket,
                account_login=account_login,
                account_server=account_server,
            ),
            DemoDeal(
                ticket=20_001 + position_id * 2,
                timestamp=timestamp + 60_000,
                symbol="EURUSD",
                side="SELL",
                entry="OUT",
                volume=0.1,
                price=1.09,
                profit=net_pnl,
                commission=0,
                swap=0,
                fee=0,
                reason="SL" if net_pnl < 0 else "TP",
                position_id=position_id,
                order_ticket=order_ticket,
                account_login=account_login,
                account_server=account_server,
            ),
        ),
        account_server=account_server,
    )
    journal.record_path_review(
        account_login=account_login,
        account_server=account_server,
        position_id=position_id,
        metrics=TradePathMetrics(
            "COMPLETE",
            "Test path",
            2,
            0.5,
            -1.0,
            30,
            60,
            (),
        ),
        actual_net_r=net_r,
    )


class TradeMemoryTests(unittest.TestCase):
    def test_reflections_persist_and_veto_only_with_strong_same_regime_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            for position_id in range(1, 6):
                add_completed_trade(journal, position_id, -10, -1.0)

            scope = {"account_login": 77, "account_server": "Practice-A"}
            self.assertEqual(journal.reflect_completed_trades(**scope), 5)
            self.assertEqual(journal.reflect_completed_trades(**scope), 0)
            review = journal.review_trade_memory(
                account_login=77,
                account_server="Practice-A",
                symbol="EURUSD",
                side="BUY",
                strategy_id=BASELINE_STRATEGY,
                strategy_version=STRATEGY_LIBRARY_VERSION,
                session="London",
                market_regime=REGIME,
                high_impact_event=False,
            )
            reflections = journal.recent_trade_reflections(account_login=77, account_server="Practice-A")

        self.assertTrue(review.blocks_entry)
        self.assertEqual(review.similar_positions, 5)
        self.assertEqual(review.scored_positions, 5)
        self.assertEqual(review.losses, 5)
        self.assertIn("Memory critic veto", review.message)
        self.assertEqual(len(reflections), 5)
        self.assertIn("does not establish causation", reflections[0].reflection)

    def test_memory_is_account_and_regime_scoped(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            for position_id in range(1, 6):
                add_completed_trade(journal, position_id, -10, -1.0)
            journal.reflect_completed_trades(account_login=77, account_server="Practice-A")

            other_account = journal.review_trade_memory(
                account_login=88,
                account_server="Practice-A",
                symbol="EURUSD",
                side="BUY",
                strategy_id=BASELINE_STRATEGY,
                strategy_version=STRATEGY_LIBRARY_VERSION,
                session="London",
                market_regime=REGIME,
                high_impact_event=False,
            )
            other_regime = journal.review_trade_memory(
                account_login=77,
                account_server="Practice-A",
                symbol="EURUSD",
                side="BUY",
                strategy_id=BASELINE_STRATEGY,
                strategy_version=STRATEGY_LIBRARY_VERSION,
                session="London",
                market_regime="D1:DOWN|H4:DOWN|H1:DOWN|M30:DOWN|M15:DOWN",
                high_impact_event=False,
            )
            other_server = journal.review_trade_memory(
                account_login=77,
                account_server="Practice-B",
                symbol="EURUSD",
                side="BUY",
                strategy_id=BASELINE_STRATEGY,
                strategy_version=STRATEGY_LIBRARY_VERSION,
                session="London",
                market_regime=REGIME,
                high_impact_event=False,
            )

        self.assertFalse(other_account.blocks_entry)
        self.assertFalse(other_regime.blocks_entry)
        self.assertFalse(other_server.blocks_entry)
        self.assertEqual(other_account.similar_positions, 0)
        self.assertEqual(other_regime.similar_positions, 0)
        self.assertEqual(other_server.similar_positions, 0)

    def test_four_losses_are_advisory_and_unknown_regime_never_blocks(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            for position_id in range(1, 5):
                add_completed_trade(journal, position_id, -10, -1.0)
            journal.reflect_completed_trades(account_login=77, account_server="Practice-A")

            review = journal.review_trade_memory(
                account_login=77,
                account_server="Practice-A",
                symbol="EURUSD",
                side="BUY",
                strategy_id=BASELINE_STRATEGY,
                strategy_version=STRATEGY_LIBRARY_VERSION,
                session="London",
                market_regime=REGIME,
                high_impact_event=False,
            )
            unknown_regime = journal.review_trade_memory(
                account_login=77,
                account_server="Practice-A",
                symbol="EURUSD",
                side="BUY",
                strategy_id=BASELINE_STRATEGY,
                strategy_version=STRATEGY_LIBRARY_VERSION,
                session="London",
                market_regime="",
                high_impact_event=False,
            )

        self.assertFalse(review.blocks_entry)
        self.assertIn("threshold for a veto was not met", review.message)
        self.assertFalse(unknown_regime.blocks_entry)


if __name__ == "__main__":
    unittest.main()
