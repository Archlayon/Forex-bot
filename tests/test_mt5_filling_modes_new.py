"""Offline unit tests for MT5 symbol filling flags versus request enums.

These exercise policy helpers only. They never call ``order_send`` or bypass
the runtime's unconditional source-code safety stop.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from mt5_demo import (
    _order_check_with_supported_filling,
    _supported_order_filling_modes,
)


# MT5 symbol filling values are bit flags (1/2), while request filling values
# are enum values (0/1/2). The test deliberately models the two namespaces.
MT5_CONSTANTS = dict(
    ORDER_FILLING_FOK=0,
    ORDER_FILLING_IOC=1,
    ORDER_FILLING_RETURN=2,
    SYMBOL_FILLING_FOK=1,
    SYMBOL_FILLING_IOC=2,
    SYMBOL_TRADE_EXECUTION_REQUEST=0,
    SYMBOL_TRADE_EXECUTION_INSTANT=1,
    SYMBOL_TRADE_EXECUTION_MARKET=2,
    SYMBOL_TRADE_EXECUTION_EXCHANGE=3,
)


def _fixtures(*, execution: int, flags: int, check_results=None):
    info = SimpleNamespace(trade_exemode=execution, filling_mode=flags)
    attempts = []
    replies = iter(check_results if check_results is not None else [0])

    def order_check(request):
        attempts.append(request)
        retcode = next(replies)
        return SimpleNamespace(
            retcode=retcode,
            comment="ok" if retcode == 0 else "invalid filling mode",
        )

    mt5 = SimpleNamespace(
        **MT5_CONSTANTS,
        order_check=mock.Mock(side_effect=order_check),
        order_send=mock.Mock(),
    )
    return mt5, info, attempts


class MT5FillingModeTests(unittest.TestCase):
    def test_market_execution_maps_symbol_ioc_bit_to_request_enum(self):
        mt5, info, attempts = _fixtures(execution=2, flags=2)

        self.assertEqual(_supported_order_filling_modes(mt5, info), (1,))
        checked, error = _order_check_with_supported_filling(
            mt5, info, {"action": 1, "type": 0}
        )

        self.assertEqual(error, "")
        self.assertEqual(checked["type_filling"], 1)
        self.assertIs(checked, attempts[0])
        mt5.order_send.assert_not_called()

    def test_market_execution_maps_symbol_fok_bit_to_request_enum_zero(self):
        mt5, info, attempts = _fixtures(execution=2, flags=1)

        self.assertEqual(_supported_order_filling_modes(mt5, info), (0,))
        checked, error = _order_check_with_supported_filling(
            mt5, info, {"action": 1, "type": 0}
        )

        self.assertEqual(error, "")
        self.assertEqual(checked["type_filling"], 0)
        self.assertIs(checked, attempts[0])
        mt5.order_send.assert_not_called()

    def test_market_execution_rejects_return_when_symbol_has_no_flags(self):
        mt5, info, attempts = _fixtures(execution=2, flags=0)

        self.assertEqual(_supported_order_filling_modes(mt5, info), ())
        checked, error = _order_check_with_supported_filling(
            mt5, info, {"action": 1, "type": 0}
        )

        self.assertIsNone(checked)
        self.assertIn("no valid MT5 filling policy", error)
        self.assertEqual(attempts, [])
        mt5.order_check.assert_not_called()
        mt5.order_send.assert_not_called()

    def test_non_market_execution_can_use_return_with_empty_symbol_flags(self):
        mt5, info, attempts = _fixtures(execution=0, flags=0)

        self.assertEqual(_supported_order_filling_modes(mt5, info), (2,))
        checked, error = _order_check_with_supported_filling(
            mt5, info, {"action": 1, "type": 0}
        )

        self.assertEqual(error, "")
        self.assertEqual(checked["type_filling"], 2)
        self.assertIs(checked, attempts[0])
        mt5.order_send.assert_not_called()

    def test_only_supported_market_modes_are_checked_in_stable_order(self):
        mt5, info, attempts = _fixtures(
            execution=2, flags=3, check_results=[10030, 0]
        )

        self.assertEqual(_supported_order_filling_modes(mt5, info), (1, 0))
        checked, error = _order_check_with_supported_filling(
            mt5, info, {"action": 1, "type": 0}
        )

        self.assertEqual(error, "")
        self.assertEqual([request["type_filling"] for request in attempts], [1, 0])
        self.assertIs(checked, attempts[1])
        mt5.order_send.assert_not_called()

    def test_rejected_supported_policies_return_no_checked_request(self):
        mt5, info, attempts = _fixtures(
            execution=2, flags=3, check_results=[10030, 10030]
        )

        checked, error = _order_check_with_supported_filling(
            mt5, info, {"action": 1, "type": 0}
        )

        self.assertIsNone(checked)
        self.assertEqual([request["type_filling"] for request in attempts], [1, 0])
        self.assertIn("retcode 10030", error)
        self.assertEqual(mt5.order_check.call_count, 2)
        mt5.order_send.assert_not_called()

    def test_unknown_execution_metadata_fails_closed_without_checking(self):
        mt5, info, attempts = _fixtures(execution=99, flags=3)

        self.assertEqual(_supported_order_filling_modes(mt5, info), ())
        checked, error = _order_check_with_supported_filling(
            mt5, info, {"action": 1, "type": 0}
        )

        self.assertIsNone(checked)
        self.assertIn("no valid MT5 filling policy", error)
        self.assertEqual(attempts, [])
        mt5.order_check.assert_not_called()
        mt5.order_send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
