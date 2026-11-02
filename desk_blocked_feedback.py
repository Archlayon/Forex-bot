"""Blocked trade feedback loop.

Periodically backtests blocked trades to determine whether each blocker
(challenger, news, calendar, spread, debate, memory) was correct or a false
positive. Results are used to tune blocker parameters.

Usage:
    from desk_blocked_feedback import evaluate_blockers
    stats = evaluate_blockers(blocked_store, gateway, candles_by_timeframe)
    # stats[blocker] = {"total": N, "false_positives": M, "fp_rate": x.xx}
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from desk_blocked_trades import BlockedTrade, BlockedTradeStore
from desk_projection import project_trade
from desk_paths import STATE_PATH


@dataclass(frozen=True)
class BlockerStat:
    blocker: str
    total_blocks: int
    false_positives: int  # blocked but would have been profitable
    false_negative_risk: int  # not blocked but would have lost (not tracked here)
    fp_rate: float
    avg_confluence_at_block: float | None


@dataclass(frozen=True)
class BlockerEvaluation:
    stats: tuple[BlockerStat, ...]
    recommendations: tuple[str, ...]


def evaluate_blockers(
    store: BlockedTradeStore,
    *,
    candles_by_timeframe: dict,
    digits: int = 5,
    reward_risk: float = 1.5,
    lookback_days: int = 7,
) -> BlockerEvaluation:
    """Evaluate each blocker type by simulating what would have happened
    if blocked trades had been taken instead.

    Returns per-blocker stats and recommendations for tuning.
    """
    import time

    cutoff = now() - lookback_days * 86400
    recent = [b for b in store.recent(500) if b.timestamp >= cutoff]

    # Group by blocker
    by_blocker: dict[str, list[BlockedTrade]] = {}
    for b in recent:
        by_blocker.setdefault(b.blocked_by, []).append(b)

    stats = []
    recommendations = []

    for blocker, blocks in sorted(by_blocker.items()):
        total = len(blocks)
        false_positives = 0
        confl_scores = []

        for b in blocks:
            confl_scores.append(b.confluence_score)
            # Simulate the trade using M5 candles
            m5 = candles_by_timeframe.get("M5", ())
            if not m5 or b.entry_price is None or b.stop_distance is None:
                continue
            side = b.signal
            entry = b.entry_price
            stop_dist = b.stop_distance

            # Project what would have happened
            proj = project_trade(
                symbol=b.symbol,
                side=side,
                strategy_id=b.strategy_id,
                strategy_label=b.strategy_id,
                entry_price=entry,
                stop_distance=stop_dist,
                reward_risk=reward_risk,
                candles=m5,
                entry_time=b.timestamp,
                digits=digits,
            )
            # If the projection shows a win, the block was a false positive
            if proj.outcome == "WIN" and proj.net_r > 0:
                false_positives += 1

        fp_rate = false_positives / total if total > 0 else 0.0
        avg_confl = (
            sum(c for c in confl_scores if c is not None) / len([c for c in confl_scores if c is not None])
            if confl_scores
            else None
        )

        stats.append(
            BlockerStat(
                blocker=blocker,
                total_blocks=total,
                false_positives=false_positives,
                false_negative_risk=0,
                fp_rate=round(fp_rate, 3),
                avg_confluence_at_block=round(avg_confl, 3) if avg_confl is not None else None,
            )
        )

        # Generate recommendations
        if fp_rate > 0.5 and total >= 5:
            recommendations.append(
                f"{blocker}: {fp_rate:.0%} false positive rate over {total} blocks "
                f"— consider loosening this gate."
            )
        elif fp_rate < 0.1 and total >= 5:
            recommendations.append(
                f"{blocker}: only {fp_rate:.0%} false positives over {total} blocks "
                f"— gate is working well."
            )

    return BlockerEvaluation(stats=tuple(stats), recommendations=tuple(recommendations))


def now() -> int:
    import time

    return int(time.time())
