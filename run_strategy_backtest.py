from __future__ import annotations

from desk_backtest import BacktestCosts, run_strategy_validation
from desk_strategy import STRATEGY_CANDIDATES, STRATEGY_LABELS
from mt5_demo import MT5DemoGateway
from strategy_selection import rank_strategy_candidates

SYMBOL = "GBPUSD"
BARS = 50_000
REWARD_RISK = 1.0
RISK_PERCENT = 0.25
STARTING_EQUITY = 10_000.0

COSTS = BacktestCosts(
    commission_per_lot_round_turn=3.50,
    slippage_points_per_side=1.0,
    swap_long_per_lot_night=-0.50,
    swap_short_per_lot_night=-0.50,
)


def fmt(metrics) -> str:
    pf = "∞" if metrics.profit_factor == float("inf") else f"{metrics.profit_factor:.2f}"
    return (
        f"  trades={metrics.trades}  wins={metrics.wins}  losses={metrics.losses}  "
        f"win_rate={metrics.win_rate_percent:.1f}%  net_R={metrics.net_r:+.2f}  "
        f"expectancy={metrics.expectancy_r:+.3f}R  PF={pf}  "
        f"maxDD={metrics.max_drawdown_r:.2f}R  unresolved={metrics.unresolved_at_end}"
    )


def fmt_diagnostics(period: str, diagnostics) -> str:
    return (
        f"  {period} diagnostics: "
        f"evaluated={diagnostics.evaluated_bars:,}; "
        f"missing-TF-history={diagnostics.incomplete_timeframes:,}; "
        f"open-position={diagnostics.open_position:,}; "
        f"position-exits={diagnostics.position_exit:,}; "
        f"no-signal={diagnostics.no_strategy_signal:,}; "
        f"signals={diagnostics.usable_signals:,}; "
        f"bad-ATR={diagnostics.invalid_atr:,}; "
        f"spread-rejected={diagnostics.rejected_spread:,}; "
        f"entries={diagnostics.opened_positions:,}"
    )


def main() -> None:
    gateway = MT5DemoGateway()
    pair = gateway.read_backtest_pair(SYMBOL, count=BARS)
    if pair.error:
        raise RuntimeError(f"MT5 history unavailable: {pair.error}")

    tf = pair.candles_by_timeframe
    print(f"=== {SYMBOL} strategy backtest ===")
    print(f"M5 bars: {len(tf['M5']):,}  D1: {len(tf['D1'])}  H4: {len(tf['H4'])}  "
          f"H1: {len(tf['H1'])}  M30: {len(tf['M30'])}  M15: {len(tf['M15'])}")
    print(f"point={pair.point}  tick_size={pair.tick_size}  tick_value={pair.tick_value}")
    print(f"costs: commission={COSTS.commission_per_lot_round_turn}/lot RT, "
          f"slippage={COSTS.slippage_points_per_side}pt/side, swap={COSTS.swap_long_per_lot_night}/night")
    print()

    reports = []
    for strategy_id in STRATEGY_CANDIDATES:
        report = run_strategy_validation(
            pair.requested_symbol,
            tf["D1"], tf["H4"], tf["H1"], tf["M30"], tf["M15"], tf["M5"],
            point=float(pair.point or 0),
            tick_size=float(pair.tick_size or 0),
            tick_value=float(pair.tick_value or 0),
            reward_risk=REWARD_RISK,
            costs=COSTS,
            strategy_id=strategy_id,
        )
        reports.append(report)
        label = STRATEGY_LABELS[strategy_id]
        print(f"--- {label} ({strategy_id}) ---")
        print(fmt(report.train))
        print(fmt(report.holdout))
        print(fmt_diagnostics("train", report.train_diagnostics))
        print(fmt_diagnostics("holdout", report.holdout_diagnostics))
        folds = "; ".join(
            f"WF{i+1}: {f.trades}tr / {f.net_r:+.2f}R" for i, f in enumerate(report.walk_forward_folds)
        )
        print(f"  walk-forward: {folds}")
        print()

    recommendation = rank_strategy_candidates(reports)
    print("=== RANKING ===")
    for score in recommendation.scores:
        flag = "SELECTED" if score.strategy_id == recommendation.strategy_id else ""
        eligible = "eligible" if score.eligible else "NOT eligible"
        print(
            f"{STRATEGY_LABELS[score.strategy_id]:32s} "
            f"{eligible:14s} "
            f"WF_trades={score.trades:3d} net_R={score.net_r:+.2f} "
            f"exp={score.expectancy_r:+.3f}R maxDD={score.max_drawdown_r:.2f}R "
            f"holdout={score.holdout_net_r:+.2f}R {flag}"
        )
        if score.reason != "Eligible from walk-forward evidence.":
            print(f"     reason: {score.reason}")
    print()
    if recommendation.strategy_id is None:
        print("RESULT: No strategy met the minimum walk-forward evidence rules.")
        print("        Keep the current baseline (mtf_sma_baseline) and fix the data gates.")
    else:
        print(f"RESULT: {STRATEGY_LABELS[recommendation.strategy_id]} "
              f"({recommendation.strategy_id}) is the recommended strategy.")
        print(f"        {recommendation.reason}")
        print(f"        Holdout (out-of-sample): {recommendation.scores[0].holdout_net_r:+.2f}R over "
              f"{recommendation.scores[0].holdout_trades} trades")


if __name__ == "__main__":
    main()
