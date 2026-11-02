"""Strategy selection store - stub implementation."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class StrategyScore:
    strategy_id: str
    trades: int
    net_r: float
    expectancy_r: float
    max_drawdown_r: float
    eligible: bool
    reason: str


@dataclass
class StrategySelectionStore:
    path: Path
    strategies: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.strategies = data.get("strategies", {})
            except (OSError, json.JSONDecodeError):
                self.strategies = {}

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"strategies": self.strategies}, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self.path)
        except OSError:
            pass

    def demo_strategy(self, symbol: str, login: int) -> str | None:
        key = f"{symbol}:{login}"
        return self.strategies.get(key, {}).get("strategy_id")

    def record_result(
        self,
        symbol: str,
        login: int,
        strategy_id: str,
        trades: int,
        net_r: float,
        expectancy_r: float,
        max_drawdown_r: float,
        eligible: bool,
        reason: str,
    ) -> None:
        key = f"{symbol}:{login}"
        self.strategies[key] = {
            "strategy_id": strategy_id,
            "trades": trades,
            "net_r": net_r,
            "expectancy_r": expectancy_r,
            "max_drawdown_r": max_drawdown_r,
            "eligible": eligible,
            "reason": reason,
        }
        self.save()
