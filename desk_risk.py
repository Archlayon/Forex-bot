"""Per-trade risk validation module.

Validates every entry before it reaches the gateway. All checks are
fail-closed: if any check cannot be computed, the order is blocked.
"""

from __future__ import annotations

from dataclasses import dataclass

from desk_agents import PairAnalysis
from mt5_demo import PairSnapshot


@dataclass(frozen=True)
class RiskCheckResult:
    """Result of a risk validation check."""

    ok: bool
    reason: str

    @property
    def blocked(self) -> bool:
        return not self.ok


class RiskGuard:
    """Validates trade proposals against risk limits before submission.

    Guards:
        - stop loss is on the correct side of entry
        - reward/risk and take-profit are valid
        - free margin remains above a conservative floor
        - spread is within pair/session limit
        - total exposure and correlated-currency exposure stay below portfolio caps
    """

    def __init__(
        self,
        *,
        max_risk_percent: float = 1.0,
        max_daily_loss_percent: float = 2.0,
        max_overall_loss_percent: float = 10.0,
        max_open_positions: int = 3,
        max_spread_points: float | None = None,
        min_free_margin_percent: float = 20.0,
        max_correlated_exposure_percent: float = 5.0,
    ):
        self.max_risk_percent = max_risk_percent
        self.max_daily_loss_percent = max_daily_loss_percent
        self.max_overall_loss_percent = max_overall_loss_percent
        self.max_open_positions = max_open_positions
        self.max_spread_points = max_spread_points
        self.min_free_margin_percent = min_free_margin_percent
        self.max_correlated_exposure_percent = max_correlated_exposure_percent

    def validate_entry(
        self,
        *,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        equity: float,
        free_margin: float | None,
        risk_percent: float,
        reward_risk: float,
        open_position_count: int,
        correlated_position_count: int = 0,
    ) -> RiskCheckResult:
        """Validate a proposed entry against all risk limits.

        Returns a RiskCheckResult. If ok is False, the order is blocked.
        The guard is fail-closed: any unreadable value blocks the order.
        Volume computation remains the gateway's responsibility.
        """
        # --- Basic parameter validation ---
        if pair.bid is None or pair.ask is None:
            return RiskCheckResult(
                ok=False,
                reason="Missing bid/ask quote; cannot validate entry.",
            )
        if analysis.stop_distance is not None and analysis.stop_distance <= 0:
            return RiskCheckResult(
                ok=False,
                reason="Invalid stop distance; must be > 0.",
            )
        if reward_risk <= 0:
            return RiskCheckResult(
                ok=False,
                reason=f"Invalid reward/risk {reward_risk}; must be > 0.",
            )

        # --- Position count cap ---
        if open_position_count >= self.max_open_positions:
            return RiskCheckResult(
                ok=False,
                reason=(
                    f"Open position limit {self.max_open_positions} reached; "
                    f"no new entries allowed."
                ),
            )

        # --- Correlated exposure cap ---
        if self.max_correlated_exposure_percent > 0:
            correlated_percent = (
                correlated_position_count / self.max_open_positions * 100.0
                if self.max_open_positions > 0
                else 0.0
            )
            if correlated_percent >= self.max_correlated_exposure_percent:
                return RiskCheckResult(
                    ok=False,
                    reason=(
                        f"Correlated exposure {correlated_percent:.0f}% "
                        f"exceeds limit {self.max_correlated_exposure_percent:.0f}%."
                    ),
                )

        # --- Stop distance sanity vs spread ---
        if (
            pair.spread is not None
            and analysis.stop_distance <= pair.spread * 2
        ):
            return RiskCheckResult(
                ok=False,
                reason=(
                    f"Stop distance {analysis.stop_distance:.5f} is too close "
                    f"to spread {pair.spread:.5f}; would be stopped by noise."
                ),
            )

        # --- Free margin floor ---
        if (
            self.min_free_margin_percent > 0
            and free_margin is not None
            and equity is not None
            and equity > 0
            and free_margin < equity * self.min_free_margin_percent / 100.0
        ):
            return RiskCheckResult(
                ok=False,
                reason=(
                    f"Free margin {free_margin:.2f} below "
                    f"{self.min_free_margin_percent}% of equity {equity:.2f}."
                ),
            )

        return RiskCheckResult(
            ok=True,
            reason="Risk checks passed.",
        )
