"""Produce a local, demo-account-only strategy-validation artifact on Windows.

This program never starts the desk, authorizes orders, or calls an MT5 trading
function. It validates the selected terminal account before requesting market
history through ``MT5DemoGateway.read_backtest_pair``.
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from desk_backtest import BacktestCosts, run_strategy_validation
from desk_strategy import STRATEGY_CANDIDATES, STRATEGY_LABELS
from mt5_demo import MT5DemoGateway
from strategy_selection import rank_strategy_candidates

DEFAULT_COSTS = BacktestCosts(
    commission_per_lot_round_turn=3.50,
    slippage_points_per_side=1.0,
    swap_long_per_lot_night=-0.50,
    swap_short_per_lot_night=-0.50,
)


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _require_expected_demo_account(expected_login: int) -> None:
    try:
        import MetaTrader5 as mt5
    except ImportError as error:
        raise RuntimeError("This runner requires MetaTrader5 on the Windows host.") from error
    if not mt5.initialize():
        raise RuntimeError(f"MetaTrader 5 initialize failed: {mt5.last_error()}")
    try:
        account = mt5.account_info()
        if account is None:
            raise RuntimeError("MetaTrader 5 returned no account information.")
        if int(account.login) != expected_login:
            raise PermissionError("The connected account does not match --expected-login.")
        if int(account.trade_mode) != 0:
            raise PermissionError("Read-only validation is limited to a demo account.")
    finally:
        mt5.shutdown()


def build_artifact(symbol: str, bars: int, expected_login: int) -> dict[str, Any]:
    _require_expected_demo_account(expected_login)
    gateway = MT5DemoGateway()
    pair = gateway.read_backtest_pair(symbol, count=bars)
    if pair.error:
        raise RuntimeError(f"MT5 history unavailable: {pair.error}")
    timeframe_bars = {name: len(candles) for name, candles in pair.candles_by_timeframe.items()}
    reports = []
    for strategy_id in STRATEGY_CANDIDATES:
        report = run_strategy_validation(
            pair.requested_symbol,
            pair.candles_by_timeframe["D1"],
            pair.candles_by_timeframe["H4"],
            pair.candles_by_timeframe["H1"],
            pair.candles_by_timeframe["M30"],
            pair.candles_by_timeframe["M15"],
            pair.candles_by_timeframe["M5"],
            point=float(pair.point or 0),
            tick_size=float(pair.tick_size or 0),
            tick_value=float(pair.tick_value or 0),
            reward_risk=1.0,
            costs=DEFAULT_COSTS,
            strategy_id=strategy_id,
        )
        reports.append(report)
    ranking = rank_strategy_candidates(reports)
    return _json_safe({
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "purpose": "demo-only read-only historical validation",
        "symbol": pair.requested_symbol,
        "requested_m5_bars": bars,
        "timeframe_bars": timeframe_bars,
        "market_inputs": {
            "point": pair.point,
            "tick_size": pair.tick_size,
            "tick_value": pair.tick_value,
        },
        "costs": asdict(DEFAULT_COSTS),
        "strategies": [
            {
                "id": report.strategy_id,
                "label": STRATEGY_LABELS[report.strategy_id],
                "train": asdict(report.train),
                "holdout": asdict(report.holdout),
                "walk_forward_folds": [asdict(fold) for fold in report.walk_forward_folds],
                "warning": report.warning,
            }
            for report in reports
        ],
        "ranking": asdict(ranking),
        "safety_note": "No order, position-management, desk-launch or automation call is made by this runner.",
    })


def main() -> None:
    parser = argparse.ArgumentParser(description="Write a demo-only, read-only MT5 historical validation artifact.")
    parser.add_argument("--symbol", default="GBPUSD")
    parser.add_argument("--bars", type=int, default=50_000, choices=range(1_000, 100_001))
    parser.add_argument("--expected-login", type=int, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    artifact = build_artifact(args.symbol.upper(), args.bars, args.expected_login)
    if args.output is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        args.output = Path("review-artifacts") / "windows-backtests" / f"{args.symbol.upper()}-{stamp}.json"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Read-only demo validation saved: {args.output}")


if __name__ == "__main__":
    main()
