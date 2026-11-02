"""Kronos forecast adapter - stub implementation."""

from __future__ import annotations

from typing import Sequence

from desk_agents import Candle


class KronosAdapter:
    def forecast_next_close(
        self,
        candles: Sequence[Candle],
        timeframe_seconds: int = 3600,
    ) -> float | None:
        """Return a forecasted next close price, or None if unavailable."""
        if not candles:
            return None
        # Simple forecast: last close price
        return candles[-1].close
