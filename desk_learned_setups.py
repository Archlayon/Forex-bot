"""Persistent storage of learned trade setups and strategy performance.

Stores:
- Good setups (winning trades with strong MFE, clean execution)
- Bad setups (losing trades with lessons learned)
- Strategy performance over time
- Alternative exit recommendations that worked well

Used by the LLM + agents to inform future trade decisions and by the UI to
show "what worked before" in the Simulation tab.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from desk_paths import ensure_user_data_directory, STATE_PATH


@dataclass(frozen=True)
class LearnedSetup:
    """A learned trade setup - what worked, what didn't, and why."""

    setup_id: str
    symbol: str
    side: str
    strategy_id: str
    strategy_label: str
    entry_price: float
    stop_price: float
    target_price: float
    actual_net_r: float
    outcome: str  # "WIN", "LOSS", "BREAKEVEN"
    mfe_r: float | None
    mae_r: float | None
    time_in_trade_seconds: int | None
    challenge_verdict: str
    should_have_been_blocked: bool
    improvement_note: str
    lessons_learned: tuple[str, ...]
    alternative_exits: tuple[str, ...]
    created_at: int
    source: str  # "LIVE_TRADE", "SIMULATION", "BACKTEST"


@dataclass(frozen=True)
class LearnedSetupsStore:
    """In-memory store with persistence to disk."""

    setups: tuple[LearnedSetup, ...] = ()
    path: Path = field(default_factory=lambda: STATE_PATH.parent / "learned_setups.json")

    def add(self, setup: LearnedSetup) -> "LearnedSetupsStore":
        setups = list(self.setups)
        setups.append(setup)
        return LearnedSetupsStore(tuple(setups), self.path)

    def by_symbol(self, symbol: str) -> tuple[LearnedSetup, ...]:
        return tuple(s for s in self.setups if s.symbol == symbol)

    def by_strategy(self, strategy_id: str) -> tuple[LearnedSetup, ...]:
        return tuple(s for s in self.setups if s.strategy_id == strategy_id)

    def winners(self) -> tuple[LearnedSetup, ...]:
        return tuple(s for s in self.setups if s.outcome == "WIN")

    def losers(self) -> tuple[LearnedSetup, ...]:
        return tuple(s for s in self.setups if s.outcome == "LOSS")

    def recent(self, limit: int = 20) -> tuple[LearnedSetup, ...]:
        return tuple(sorted(self.setups, key=lambda s: s.created_at, reverse=True))[:limit]

    def save(self) -> None:
        """Persist setups to disk."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            data = [
                {
                    "setup_id": s.setup_id,
                    "symbol": s.symbol,
                    "side": s.side,
                    "strategy_id": s.strategy_id,
                    "strategy_label": s.strategy_label,
                    "entry_price": s.entry_price,
                    "stop_price": s.stop_price,
                    "target_price": s.target_price,
                    "actual_net_r": s.actual_net_r,
                    "outcome": s.outcome,
                    "mfe_r": s.mfe_r,
                    "mae_r": s.mae_r,
                    "time_in_trade_seconds": s.time_in_trade_seconds,
                    "challenge_verdict": s.challenge_verdict,
                    "should_have_been_blocked": s.should_have_been_blocked,
                    "improvement_note": s.improvement_note,
                    "lessons_learned": list(s.lessons_learned),
                    "alternative_exits": list(s.alternative_exits),
                    "created_at": s.created_at,
                    "source": s.source,
                }
                for s in self.setups
            ]
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass  # Best-effort persistence

    @classmethod
    def load(cls, path: Path | None = None) -> "LearnedSetupsStore":
        """Load setups from disk."""
        target = path or STATE_PATH.parent / "learned_setups.json"
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return cls(path=target)
        setups = []
        for item in data:
            setups.append(
                LearnedSetup(
                    setup_id=item["setup_id"],
                    symbol=item["symbol"],
                    side=item["side"],
                    strategy_id=item["strategy_id"],
                    strategy_label=item.get("strategy_label", item["strategy_id"]),
                    entry_price=item["entry_price"],
                    stop_price=item["stop_price"],
                    target_price=item["target_price"],
                    actual_net_r=item["actual_net_r"],
                    outcome=item["outcome"],
                    mfe_r=item.get("mfe_r"),
                    mae_r=item.get("mae_r"),
                    time_in_trade_seconds=item.get("time_in_trade_seconds"),
                    challenge_verdict=item.get("challenge_verdict", "UNKNOWN"),
                    should_have_been_blocked=item.get("should_have_been_blocked", False),
                    improvement_note=item.get("improvement_note", ""),
                    lessons_learned=tuple(item.get("lessons_learned", [])),
                    alternative_exits=tuple(item.get("alternative_exits", [])),
                    created_at=item.get("created_at", int(time.time())),
                    source=item.get("source", "LIVE_TRADE"),
                )
            )
        return cls(tuple(setups), target)


def record_trade_as_learned_setup(
    store: LearnedSetupsStore,
    *,
    review,  # TradeReview
    source: str = "LIVE_TRADE",
) -> LearnedSetupsStore:
    """Convert a TradeReview into a LearnedSetup and add to store."""
    setup_id = f"{review.symbol}-{review.entry_price}-{int(review.entry_price * 10000)}-{review.created_at if hasattr(review, 'created_at') else int(time.time())}"
    setup = LearnedSetup(
        setup_id=setup_id,
        symbol=review.symbol,
        side=review.side,
        strategy_id=review.strategy_id,
        strategy_label=review.strategy_label,
        entry_price=review.entry_price,
        stop_price=review.stop_price,
        target_price=review.target_price,
        actual_net_r=review.actual_net_r,
        outcome=review.actual_outcome,
        mfe_r=review.mfe_r,
        mae_r=review.mae_r,
        time_in_trade_seconds=review.time_in_trade_seconds,
        challenge_verdict=review.challenge_verdict,
        should_have_been_blocked=review.should_have_been_blocked,
        improvement_note=review.improvement_note,
        lessons_learned=review.lessons_learned,
        alternative_exits=review.alternative_exit_suggestions,
        created_at=int(time.time()),
        source=source,
    )
    return store.add(setup)
