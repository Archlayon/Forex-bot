"""Offline tests for the permanent state-namespace submission interlock."""
from __future__ import annotations

from unittest.mock import Mock

import desk_runtime
from desk_order_state import DemoOrderStateStore
from desk_runtime import DeskAgentCoordinator

BAR = 1_735_689_600
SYMBOL = "EURUSD"
ACCOUNT = {
    "account_login": 77,
    "account_server": "Practice-A",
    "account_trade_mode": 0,
}


def _coordinator(order_state) -> DeskAgentCoordinator:
    coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
    coordinator.order_state = order_state
    coordinator._orders_attempted_bars = set()
    return coordinator


def _submit(coordinator):
    calls = []
    result = coordinator._reserve_and_submit(
        symbol=SYMBOL,
        side="BUY",
        closed_bar_timestamp=BAR,
        volume=0.01,
        stop_loss=1.09,
        take_profit=1.12,
        order_type="BUY",
        submit=lambda: calls.append("called") or "filled; ticket 42",
        **ACCOUNT,
    )
    return result, calls


def test_source_stop_still_blocks_independently_before_namespace_check():
    state = Mock()
    coordinator = _coordinator(state)

    (message, acquired), calls = _submit(coordinator)

    assert "source-code safety stop" in message
    assert acquired is False
    assert calls == []
    state.reserve_order_attempt.assert_not_called()


def test_namespace_barrier_blocks_when_source_stop_is_bypassed(tmp_path, monkeypatch):
    monkeypatch.setattr(desk_runtime, "automatic_submission_stop", lambda action: None)
    state = DemoOrderStateStore(tmp_path / "journal.sqlite3")
    coordinator = _coordinator(state)

    try:
        (message, acquired), calls = _submit(coordinator)

        assert message == (
            "BLOCKED: state namespace integrity cannot be guaranteed; submission disabled."
        )
        assert acquired is False
        assert calls == []
        assert state.get_order_state(SYMBOL, BAR) is None
    finally:
        state.close()
