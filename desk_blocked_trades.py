"""Blocked trade tracking and feedback loop.

Logs every signal that gets blocked by the Challenger, news filter, calendar,
spread gate, or agent debate. Stores the full context so we can later
backtest whether the block was correct or a false positive.

Used by:
- desk_runtime.py: record every blocked signal during the cycle
- desk_blocked_feedback.py: periodically backtest blocked trades to tune blockers
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Sequence

from desk_paths import STATE_PATH


@dataclass(frozen=True)
class BlockedTrade:
    """A single blocked trade signal with full context."""

    blocked_id: str
    timestamp: int
    symbol: str
    signal: str  # "BUY" or "SELL"
    strategy_id: str
    confluence_score: float | None
    entry_price: float | None
    stop_distance: float | None
    spread_points: float | None
    atr_points: float | None
    h1_bias: str
    m15_bias: str
    m5_crossover: str
    block_reasons: tuple[str, ...]
    blocked_by: str  # "challenger", "news", "calendar", "spread", "debate", "memory"
    news_headlines: tuple[str, ...]
    calendar_events: tuple[str, ...]
    confluence_threshold: float | None


@dataclass(frozen=True)
class BlockedTradeStore:
    """In-memory store with persistence to disk."""

    blocks: tuple[BlockedTrade, ...] = ()
    path: Path = field(default_factory=lambda: STATE_PATH.parent / "blocked_trades.json")

    def add(self, block: BlockedTrade) -> "BlockedTradeStore":
        blocks = list(self.blocks)
        blocks.append(block)
        return BlockedTradeStore(tuple(blocks), self.path)

    def by_symbol(self, symbol: str) -> tuple[BlockedTrade, ...]:
        return tuple(b for b in self.blocks if b.symbol == symbol)

    def by_blocker(self, blocked_by: str) -> tuple[BlockedTrade, ...]:
        return tuple(b for b in self.blocks if b.blocked_by == blocked_by)

    def recent(self, limit: int = 50) -> tuple[BlockedTrade, ...]:
        return tuple(sorted(self.blocks, key=lambda b: b.timestamp, reverse=True))[:limit]

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            data = [asdict(b) for b in self.blocks]
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    @classmethod
    def load(cls, path: Path | None = None) -> "BlockedTradeStore":
        target = path or STATE_PATH.parent / "blocked_trades.json"
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return cls(path=target)
        blocks = []
        for item in data:
            blocks.append(
                BlockedTrade(
                    blocked_id=item["blocked_id"],
                    timestamp=item["timestamp"],
                    symbol=item["symbol"],
                    signal=item["signal"],
                    strategy_id=item["strategy_id"],
                    confluence_score=item.get("confluence_score"),
                    entry_price=item.get("entry_price"),
                    stop_distance=item.get("stop_distance"),
                    spread_points=item.get("spread_points"),
                    atr_points=item.get("atr_points"),
                    h1_bias=item.get("h1_bias", ""),
                    m15_bias=item.get("m15_bias", ""),
                    m5_crossover=item.get("m5_crossover", ""),
                    block_reasons=tuple(item.get("block_reasons", [])),
                    blocked_by=item.get("blocked_by", "unknown"),
                    news_headlines=tuple(item.get("news_headlines", [])),
                    calendar_events=tuple(item.get("calendar_events", [])),
                    confluence_threshold=item.get("confluence_threshold"),
                )
            )
        return cls(tuple(blocks), target)

    def blocker_stats(self) -> dict[str, dict]:
        """Return count and false-positive hints per blocker."""
        stats: dict[str, dict] = {}
        for b in self.blocks:
            s = stats.setdefault(
                b.blocked_by,
                {"count": 0, "symbols": set(), "avg_confluence": [], "reasons": []},
            )
            s["count"] += 1
            s["symbols"].add(b.symbol)
            if b.confluence_score is not None:
                s["avg_confluence"].append(b.confluence_score)
            for r in b.block_reasons:
                s["reasons"].append(r)
        for s in stats.values():
            s["symbols"] = list(s["symbols"])
            if s["avg_confluence"]:
                s["avg_confluence"] = round(
                    sum(s["avg_confluence"]) / len(s["avg_confluence"]), 3
                )
            else:
                s["avg_confluence"] = None
        return stats


def record_blocked_trade(
    store: BlockedTradeStore,
    *,
    symbol: str,
    signal: str,
    strategy_id: str,
    confluence_score: float | None,
    entry_price: float | None,
    stop_distance: float | None,
    spread_points: float | None,
    atr_points: float | None,
    h1_bias: str,
    m15_bias: str,
    m5_crossover: str,
    block_reasons: Sequence[str],
    blocked_by: str,
    news_headlines: Sequence[str] = (),
    calendar_events: Sequence[str] = (),
    confluence_threshold: float | None = None,
) -> BlockedTradeStore:
    """Record a blocked trade and return the updated store."""
    block = BlockedTrade(
        blocked_id=f"{symbol}-{signal}-{int(time.time())}",
        timestamp=int(time.time()),
        symbol=symbol,
        signal=signal,
        strategy_id=strategy_id,
        confluence_score=confluence_score,
        entry_price=entry_price,
        stop_distance=stop_distance,
        spread_points=spread_points,
        atr_points=atr_points,
        h1_bias=h1_bias,
        m15_bias=m15_bias,
        m5_crossover=m5_crossover,
        block_reasons=tuple(block_reasons),
        blocked_by=blocked_by,
        news_headlines=tuple(news_headlines),
        calendar_events=tuple(calendar_events),
        confluence_threshold=confluence_threshold,
    )
    return store.add(block)
