"""Offline-only regression tests for verified MT5 position closes."""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

import mt5_demo
from mt5_demo import DESK_MAGIC, MT5DemoGateway


ACCOUNT = dict(trade_mode=0, login=123, server="Broker-Demo")
POSITION = SimpleNamespace(
    ticket=42, symbol="EURUSD", magic=DESK_MAGIC, type=0, volume=0.10,
)


def _fake_gateway(*, result=None, post_positions=(), account_sequence=None,
                  position=POSITION, final_position=None, tick=None):
    """Fake only: first two ticket reads are pre-submit; third is post-submit."""
    position_reads = []

    def positions_get(*, ticket=None):
        position_reads.append(ticket)
        if len(position_reads) == 1:
            return (position,)
        if len(position_reads) == 2:
            return (final_position if final_position is not None else position,)
        if isinstance(post_positions, BaseException):
            raise post_positions
        return post_positions

    accounts = list(account_sequence or [dict(ACCOUNT) for _ in range(4)])

    def account_info():
        if accounts:
            details = accounts.pop(0)
        else:
            details = dict(ACCOUNT)
        return SimpleNamespace(**details)

    mt5 = SimpleNamespace(
        initialize=mock.Mock(return_value=True),
        shutdown=mock.Mock(),
        account_info=mock.Mock(side_effect=account_info),
        positions_get=mock.Mock(side_effect=positions_get),
        symbol_info=mock.Mock(return_value=SimpleNamespace(
            trade_exemode=2, filling_mode=2,
        )),
        symbol_info_tick=mock.Mock(return_value=tick or SimpleNamespace(
            bid=1.1000, ask=1.1001, time=int(time.time()),
        )),
        POSITION_TYPE_BUY=0,
        POSITION_TYPE_SELL=1,
        TRADE_ACTION_DEAL=1,
        ORDER_TYPE_BUY=0,
        ORDER_TYPE_SELL=1,
        ORDER_TIME_GTC=0,
        ORDER_FILLING_FOK=0,
        ORDER_FILLING_IOC=1,
        ORDER_FILLING_RETURN=2,
        SYMBOL_FILLING_FOK=1,
        SYMBOL_FILLING_IOC=2,
        SYMBOL_TRADE_EXECUTION_REQUEST=0,
        SYMBOL_TRADE_EXECUTION_INSTANT=1,
        SYMBOL_TRADE_EXECUTION_MARKET=2,
        SYMBOL_TRADE_EXECUTION_EXCHANGE=3,
        TRADE_RETCODE_DONE=10009,
        TRADE_RETCODE_DONE_PARTIAL=10010,
        order_check=mock.Mock(return_value=SimpleNamespace(retcode=0, comment="ok")),
        order_send=mock.Mock(return_value=result or SimpleNamespace(
            retcode=10009, order=51, volume=0.10, comment="Done",
        )),
        last_error=mock.Mock(return_value=(0, "ok")),
    )
    gateway = MT5DemoGateway()
    return gateway, mt5


def _close(gateway, ticket=42):
    return gateway.close_demo_position(
        ticket, "EURUSD", expected_account_login=123,
        expected_server="Broker-Demo", required_trade_mode=0,
    )


class CloseConfirmationRegressionTests(unittest.TestCase):
    def _run(self, *, result=None, post_positions=(), account_sequence=None,
             position=POSITION, final_position=None, tick=None, ticket=42):
        gateway, mt5 = _fake_gateway(
            result=result, post_positions=post_positions,
            account_sequence=account_sequence, position=position,
            final_position=final_position, tick=tick,
        )
        # Exercise post-gate validation and receipt-confirmation behavior only
        # against fakes. The production stop is never changed; its public-path
        # behavior is covered unmocked in test_unconditional_submission_stop.
        with (
            mock.patch.object(gateway, "_module", return_value=mt5),
            mock.patch.object(mt5_demo, "automatic_submission_stop", return_value=None),
        ):
            status = _close(gateway, ticket=ticket)
        return status, mt5

    def test_done_full_volume_and_post_query_absence_confirms_close(self):
        status, mt5 = self._run(post_positions=())
        self.assertEqual(status, "Position 42 closed.")
        self.assertEqual(mt5.positions_get.call_count, 3)
        self.assertEqual(mt5.positions_get.call_args.kwargs, {"ticket": 42})
        self.assertEqual(mt5.account_info.call_count, 4)

    def test_done_underfill_with_remaining_position_is_not_reported_closed(self):
        result = SimpleNamespace(retcode=10009, order=51, volume=0.01, comment="Done")
        status, mt5 = self._run(result=result, post_positions=(POSITION,))
        self.assertIn("Close status unknown", status)
        self.assertIn("0.01", status)
        self.assertIn("0.1", status)
        self.assertNotEqual(status, "Position 42 closed.")
        mt5.order_send.assert_called_once()

    def test_done_full_receipt_but_position_remains_reports_exposure(self):
        status, _ = self._run(post_positions=(POSITION,))
        self.assertIn("was not confirmed", status)
        self.assertIn("0.1 volume remains open", status)
        self.assertNotEqual(status, "Position 42 closed.")

    def test_post_close_position_query_failure_preserves_ambiguity(self):
        status, mt5 = self._run(post_positions=None)
        self.assertIn("could not verify the position", status)
        self.assertNotEqual(status, "Position 42 closed.")
        mt5.order_send.assert_called_once()

    def test_post_close_position_query_exception_preserves_ambiguity(self):
        status, _ = self._run(post_positions=RuntimeError("fake read failed"))
        self.assertIn("post-close broker verification failed", status)
        self.assertNotEqual(status, "Position 42 closed.")

    def test_account_change_before_post_query_prevents_claim_and_query(self):
        changed = dict(ACCOUNT, login=999)
        accounts = [dict(ACCOUNT), dict(ACCOUNT), changed, dict(ACCOUNT)]
        status, mt5 = self._run(post_positions=(), account_sequence=accounts)
        self.assertIn("account identity changed after submission", status)
        self.assertNotEqual(status, "Position 42 closed.")
        self.assertEqual(mt5.positions_get.call_count, 2)

    def test_account_change_after_post_query_prevents_claim(self):
        changed = dict(ACCOUNT, server="Other-Demo")
        accounts = [dict(ACCOUNT), dict(ACCOUNT), dict(ACCOUNT), changed]
        status, mt5 = self._run(post_positions=(), account_sequence=accounts)
        self.assertIn("account identity changed during post-close verification", status)
        self.assertNotEqual(status, "Position 42 closed.")
        self.assertEqual(mt5.positions_get.call_count, 3)

    def test_each_account_identity_component_is_checked_before_and_after_query(self):
        for query_boundary in (2, 3):
            for field, wrong_value in (
                ("login", 999),
                ("server", "Other-Demo"),
                ("trade_mode", 2),
            ):
                with self.subTest(query_boundary=query_boundary, field=field):
                    accounts = [dict(ACCOUNT) for _ in range(4)]
                    accounts[query_boundary][field] = wrong_value
                    status, mt5 = self._run(
                        post_positions=(), account_sequence=accounts,
                    )
                    self.assertNotEqual(status, "Position 42 closed.")
                    self.assertIn("identity changed", status)
                    self.assertEqual(mt5.order_send.call_count, 1)

    def test_partial_close_retcode_never_claims_closed_or_retries(self):
        result = SimpleNamespace(retcode=10010, order=51, volume=0.04, comment="partial")
        status, mt5 = self._run(result=result, post_positions=(POSITION,))
        self.assertIn("was partial", status)
        self.assertIn("do not retry blindly", status)
        self.assertNotEqual(status, "Position 42 closed.")
        mt5.order_send.assert_called_once()
        self.assertEqual(mt5.positions_get.call_count, 2)

    def test_invalid_position_volumes_fail_closed_before_order_check_or_send(self):
        for volume in (0, -0.1, float("nan"), float("inf"), float("-inf"), "bad"):
            with self.subTest(volume=volume):
                invalid_position = SimpleNamespace(
                    ticket=42, symbol="EURUSD", magic=DESK_MAGIC,
                    type=0, volume=volume,
                )
                status, mt5 = self._run(position=invalid_position)
                self.assertIn("BLOCKED", status)
                mt5.order_check.assert_not_called()
                mt5.order_send.assert_not_called()

    def test_unsupported_position_sides_fail_closed(self):
        for side in (2, -1, "bad"):
            with self.subTest(side=side):
                invalid_position = SimpleNamespace(
                    ticket=42, symbol="EURUSD", magic=DESK_MAGIC,
                    type=side, volume=0.10,
                )
                status, mt5 = self._run(position=invalid_position)
                self.assertIn("BLOCKED", status)
                mt5.order_check.assert_not_called()
                mt5.order_send.assert_not_called()

    def test_invalid_side_specific_close_prices_fail_closed(self):
        invalid_values = (0, -1, float("nan"), float("inf"), float("-inf"), "bad")
        for side, field in ((0, "bid"), (1, "ask")):
            for value in invalid_values:
                with self.subTest(side=side, field=field, value=value):
                    position = SimpleNamespace(
                        ticket=42, symbol="EURUSD", magic=DESK_MAGIC,
                        type=side, volume=0.10,
                    )
                    tick = SimpleNamespace(
                        bid=1.1000, ask=1.1001, time=int(time.time()),
                    )
                    setattr(tick, field, value)
                    status, mt5 = self._run(position=position, tick=tick)
                    self.assertIn("BLOCKED", status)
                    mt5.order_check.assert_not_called()
                    mt5.order_send.assert_not_called()

    def test_initial_position_identity_fields_require_strict_integrals(self):
        invalid_fields = {
            "ticket": (True, 42.0, 42.9, "42"),
            "magic": (True, float(DESK_MAGIC), DESK_MAGIC + 0.9, str(DESK_MAGIC)),
            "type": (True, 0.0, 0.9, 1.9, "0", "1"),
        }
        for field, values in invalid_fields.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    fields = dict(ticket=42, symbol="EURUSD", magic=DESK_MAGIC,
                                  type=0, volume=0.10)
                    fields[field] = value
                    status, mt5 = self._run(position=SimpleNamespace(**fields))
                    self.assertIn("BLOCKED", status)
                    mt5.order_check.assert_not_called()
                    mt5.order_send.assert_not_called()

    def test_final_position_identity_fields_require_strict_integrals(self):
        invalid_fields = {
            "ticket": (True, 42.9, "42"),
            "magic": (True, DESK_MAGIC + 0.9, str(DESK_MAGIC)),
            "type": (True, 0.9, 1.9, "0"),
        }
        for field, values in invalid_fields.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    fields = dict(ticket=42, symbol="EURUSD", magic=DESK_MAGIC,
                                  type=0, volume=0.10)
                    fields[field] = value
                    status, mt5 = self._run(final_position=SimpleNamespace(**fields))
                    self.assertIn("BLOCKED", status)
                    mt5.order_send.assert_not_called()

    def test_changed_final_position_fails_closed(self):
        changed_position = SimpleNamespace(
            ticket=42, symbol="EURUSD", magic=DESK_MAGIC,
            type=1, volume=0.10,
        )
        status, mt5 = self._run(final_position=changed_position)
        self.assertIn("changed or became invalid", status)
        mt5.order_send.assert_not_called()

    def test_expected_ticket_requires_strict_integral(self):
        for ticket in (True, 42.0, 42.9, "42"):
            with self.subTest(ticket=ticket):
                status, mt5 = self._run(ticket=ticket)
                self.assertIn("BLOCKED", status)
                mt5.initialize.assert_not_called()
                mt5.order_check.assert_not_called()
                mt5.order_send.assert_not_called()

    def test_valid_sell_position_sends_buy_at_ask(self):
        sell_position = SimpleNamespace(
            ticket=42, symbol="EURUSD", magic=DESK_MAGIC,
            type=1, volume=0.10,
        )
        tick = SimpleNamespace(bid=1.1000, ask=1.1001, time=int(time.time()))
        status, mt5 = self._run(position=sell_position, tick=tick, post_positions=())
        self.assertEqual(status, "Position 42 closed.")
        request = mt5.order_send.call_args.args[0]
        self.assertEqual(request["type"], mt5.ORDER_TYPE_BUY)
        self.assertEqual(request["price"], tick.ask)


if __name__ == "__main__":
    unittest.main()
