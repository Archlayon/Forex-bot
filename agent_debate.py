"""Local role-based trade committee; no LLM or autonomous order tools are used."""

import math
from dataclasses import dataclass

from desk_strategy import (
    BASELINE_STRATEGY,
    HYBRID_STRATEGY,
    MEAN_REVERSION_STRATEGY,
    STRATEGY_CANDIDATES,
)


DEFAULT_MIN_CONFLUENCE = 0.55
MIN_CONFLUENCE_FLOOR = 0.40
MIN_CONFLUENCE_CEIL = 0.75


@dataclass(frozen=True)
class AgentOpinion:
    role: str
    approved: bool
    rationale: str


@dataclass(frozen=True)
class DebateVerdict:
    approved: bool
    rationale: str
    opinions: tuple[AgentOpinion, ...] = ()


def compute_dynamic_confluence(
    *,
    recent_win_rate: float | None,
    recent_drawdown_r: float | None,
    base: float = DEFAULT_MIN_CONFLUENCE,
) -> float:
    """Adjust confluence threshold based on recent performance.

    - If win rate is low and drawdown is high -> raise threshold (stricter)
    - If win rate is high and drawdown is low -> lower threshold (more permissive)
    - Bounded between floor and ceil
    """
    threshold = base
    if recent_win_rate is not None and recent_drawdown_r is not None:
        # Win rate adjustment: lower WR -> higher threshold
        if recent_win_rate < 0.35:
            threshold += 0.10
        elif recent_win_rate < 0.45:
            threshold += 0.05
        elif recent_win_rate > 0.60:
            threshold -= 0.05
        elif recent_win_rate > 0.70:
            threshold -= 0.10

        # Drawdown adjustment: higher DD -> higher threshold
        if recent_drawdown_r < -10:
            threshold += 0.10
        elif recent_drawdown_r < -5:
            threshold += 0.05
        elif recent_drawdown_r > 0:
            threshold -= 0.05

    return max(MIN_CONFLUENCE_FLOOR, min(MIN_CONFLUENCE_CEIL, threshold))


def debate_signal(
    signal: str,
    confidence: float,
    risk_ok: bool,
    strategy_id: str = BASELINE_STRATEGY,
    *,
    risk_reason: str | None = None,
    min_confluence: float = DEFAULT_MIN_CONFLUENCE,
) -> DebateVerdict:
    analyst = signal in {"BUY", "SELL"}
    confidence_is_valid = math.isfinite(confidence) and 0 <= confidence <= 1
    if strategy_id not in STRATEGY_CANDIDATES:
        researcher = False
        research_note = "unknown strategy"
    elif not confidence_is_valid:
        researcher = False
        research_note = "invalid confidence"
    elif strategy_id == MEAN_REVERSION_STRATEGY or (
        strategy_id == HYBRID_STRATEGY and confidence < min_confluence
    ):
        researcher = analyst
        research_note = "strategy-specific range rule"
    else:
        researcher = confidence >= min_confluence
        research_note = f"confluence {confidence:.2f} (min {min_confluence:.2f})"
    trader = analyst and researcher and risk_ok
    rationale = (
        f"analyst={analyst}; researcher={researcher} ({research_note}); "
        f"risk_manager={risk_ok}; trader={trader}"
    )
    return DebateVerdict(
        approved=trader,
        rationale=rationale,
        opinions=(
            AgentOpinion(
                "Strategy agent",
                analyst,
                f"Proposed {signal} using {strategy_id}."
                if analyst
                else f"No directional proposal ({signal}).",
            ),
            AgentOpinion(
                "Evidence agent",
                researcher,
                research_note,
            ),
            AgentOpinion(
                "Risk manager",
                risk_ok,
                "Entry risk gates passed."
                if risk_ok
                else risk_reason
                or "One or more account, market, or sizing gates blocked entry.",
            ),
            AgentOpinion(
                "Coordinator",
                trader,
                "Committee approved the proposal."
                if trader
                else "Committee rejected the proposal; no order is permitted.",
            ),
        ),
    )
