"""Post-trade review by local LLM + deterministic agents.

After a trade closes, this module:
1. Compares actual outcome vs projected outcome (MFE/MAE, timing, net R)
2. Runs the ChallengeAgent on the original entry context to see if it should have been blocked
3. Runs the LocalLLMReviewer to generate lessons learned
4. Produces a TradeReview with actionable improvements

The review is stored and can be surfaced in the Simulation tab's "Lessons Learned" panel.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from typing import Sequence

from desk_agents import Challenge, ChallengeAgent, PairAnalysis
from local_llm_advisor import LocalLLMAdvisory, LocalLLMReviewer


@dataclass(frozen=True)
class TradeReview:
    """Post-trade review of a completed position."""

    symbol: str
    side: str
    strategy_id: str
    strategy_label: str
    entry_price: float
    stop_price: float
    target_price: float
    actual_net_r: float
    projected_net_r: float
    actual_outcome: str  # "WIN", "LOSS", "BREAKEVEN", "UNRESOLVED"
    projected_outcome: str
    mfe_r: float | None
    mae_r: float | None
    time_in_trade_seconds: int | None
    challenge_verdict: str
    challenge_reasons: tuple[str, ...]
    llm_advisory: LocalLLMAdvisory
    lessons_learned: tuple[str, ...]
    alternative_exit_suggestions: tuple[str, ...]
    should_have_been_blocked: bool
    improvement_note: str


def review_completed_trade(
    *,
    symbol: str,
    side: str,
    strategy_id: str,
    strategy_label: str,
    entry_price: float,
    stop_price: float,
    target_price: float,
    actual_exit_price: float,
    actual_exit_time: int,
    entry_time: int,
    actual_net_r: float,
    projected: TradeProjection | None,
    challenge_agent: ChallengeAgent,
    llm_reviewer: LocalLLMReviewer | None,
    analysis: PairAnalysis | None = None,
    spread_points: float | None = None,
    calendar_available: bool = True,
    news_available: bool = True,
    current_time: int | None = None,
    headlines: Sequence = (),
) -> TradeReview:
    """Review a completed trade and generate lessons learned.

    Compares actual result against the projection, runs the ChallengeAgent on the
    original entry context, and asks the local LLM for lessons learned.
    """
    import time as _time

    if current_time is None:
        current_time = int(_time.time())

    # Determine actual outcome from net R.
    if actual_net_r >= 1.0 - 1e-9:
        actual_outcome = "WIN"
    elif actual_net_r <= -1.0 + 1e-9:
        actual_outcome = "LOSS"
    elif abs(actual_net_r) < 1e-9:
        actual_outcome = "BREAKEVEN"
    else:
        actual_outcome = "PARTIAL"

    projected_outcome = projected.outcome if projected else "UNKNOWN"
    projected_net_r = projected.net_r if projected else 0.0

    # MFE/MAE from projection if available.
    mfe_r = projected.max_favorable_r if projected else None
    mae_r = projected.max_adverse_r if projected else None
    time_in_trade = actual_exit_time - entry_time

    # Run ChallengeAgent on original entry context to see if it should have been blocked.
    challenge_verdict = "ALLOWED"
    challenge_reasons: tuple[str, ...] = ()
    should_have_been_blocked = False
    if analysis is not None:
        try:
            challenge = challenge_agent.review(
                analysis,
                spread_points or 0.0,
                headlines,
                news_available=news_available,
                calendar_available=calendar_available,
                calendar_events=(),
                data_available=True,
                current_time=current_time,
            )
            challenge_verdict = challenge.verdict
            challenge_reasons = challenge.reasons
            should_have_been_blocked = not challenge.approved
        except Exception:
            challenge_verdict = "ERROR"
            challenge_reasons = ("ChallengeAgent review failed",)

    # Run LocalLLMReviewer for lessons learned.
    llm_advisory = LocalLLMAdvisory(
        False, False, "", (), "Local LLM reviewer is disabled."
    )
    lessons_learned: list[str] = []
    alternative_exit_suggestions: tuple[str, ...] = ()

    if projected:
        alt_list = list(projected.alternative_exits)
        alternative_exit_suggestions = tuple(alt_list)

    if llm_reviewer is not None and llm_reviewer.enabled:
        review_payload = {
            "symbol": symbol,
            "side": side,
            "strategy": strategy_id,
            "entry_price": entry_price,
            "stop_price": stop_price,
            "target_price": target_price,
            "actual_exit_price": actual_exit_price,
            "actual_net_r": round(actual_net_r, 3),
            "projected_net_r": round(projected_net_r, 3),
            "actual_outcome": actual_outcome,
            "projected_outcome": projected_outcome,
            "mfe_r": round(mfe_r, 2) if mfe_r is not None else None,
            "mae_r": round(mae_r, 2) if mae_r is not None else None,
            "time_in_trade_seconds": time_in_trade,
            "challenge_verdict": challenge_verdict,
            "should_have_been_blocked": should_have_been_blocked,
            "alternative_exits": list(alternative_exit_suggestions),
        }
        try:
            llm_advisory = llm_reviewer.review(
                review_payload, purpose="trade_learning"
            )
            if llm_advisory.available and llm_advisory.summary:
                lessons_learned.append(llm_advisory.summary)
            if llm_advisory.cautions:
                lessons_learned.extend(list(llm_advisory.cautions))
        except Exception:
            llm_advisory = LocalLLMAdvisory(
                True, False, "", (), "Local LLM review failed."
            )

    # Build improvement note.
    improvement_parts: list[str] = []
    if should_have_been_blocked:
        improvement_parts.append(
            "Entry should have been blocked by deterministic rules: "
            + "; ".join(challenge_reasons)
        )
    if actual_outcome == "LOSS" and projected_outcome == "WIN":
        improvement_parts.append(
            f"Trade was projected to win ({projected_net_r:+.2f}R) but closed at loss "
            f"({actual_net_r:+.2f}R); consider tighter stop or earlier exit."
        )
    if actual_outcome == "WIN" and projected_outcome == "LOSS":
        improvement_parts.append(
            f"Trade was projected to lose but closed at profit; consider wider stop."
        )
    if mfe_r is not None and actual_net_r < mfe_r * 0.5:
        improvement_parts.append(
            f"MFE was {mfe_r:+.2f}R but trade only captured {actual_net_r:+.2f}R; "
            "consider trailing stop or profit-taking at +1R."
        )
    if mae_r is not None and mae_r > 1.5 and actual_net_r < 0:
        improvement_parts.append(
            f"Trade went {mae_r:+.2f}R against before loss; consider earlier stop reduction."
        )
    if not improvement_parts:
        improvement_parts.append(
            "Trade outcome was consistent with projection; no major structural issue detected."
        )

    improvement_note = " ".join(improvement_parts)

    return TradeReview(
        symbol=symbol,
        side=side,
        strategy_id=strategy_id,
        strategy_label=strategy_label,
        entry_price=entry_price,
        stop_price=stop_price,
        target_price=target_price,
        actual_net_r=actual_net_r,
        projected_net_r=projected_net_r,
        actual_outcome=actual_outcome,
        projected_outcome=projected_outcome,
        mfe_r=mfe_r,
        mae_r=mae_r,
        time_in_trade_seconds=time_in_trade,
        challenge_verdict=challenge_verdict,
        challenge_reasons=challenge_reasons,
        llm_advisory=llm_advisory,
        lessons_learned=tuple(lessons_learned),
        alternative_exit_suggestions=alternative_exit_suggestions,
        should_have_been_blocked=should_have_been_blocked,
        improvement_note=improvement_note,
    )


def serialize_review(review: TradeReview) -> dict:
    """Serialize a TradeReview to a JSON-friendly dict."""
    return {
        "symbol": review.symbol,
        "side": review.side,
        "strategy_id": review.strategy_id,
        "strategy_label": review.strategy_label,
        "entry_price": review.entry_price,
        "stop_price": review.stop_price,
        "target_price": review.target_price,
        "actual_net_r": review.actual_net_r,
        "projected_net_r": review.projected_net_r,
        "actual_outcome": review.actual_outcome,
        "projected_outcome": review.projected_outcome,
        "mfe_r": review.mfe_r,
        "mae_r": review.mae_r,
        "time_in_trade_seconds": review.time_in_trade_seconds,
        "challenge_verdict": review.challenge_verdict,
        "challenge_reasons": list(review.challenge_reasons),
        "llm_available": review.llm_advisory.available,
        "llm_summary": review.llm_advisory.summary,
        "lessons_learned": list(review.lessons_learned),
        "alternative_exit_suggestions": list(review.alternative_exit_suggestions),
        "should_have_been_blocked": review.should_have_been_blocked,
        "improvement_note": review.improvement_note,
    }


def deserialize_review(data: dict) -> TradeReview:
    """Deserialize a TradeReview from a JSON-friendly dict."""
    llm = LocalLLMAdvisory(
        enabled=data.get("llm_available", False),
        available=data.get("llm_available", False),
        summary=data.get("llm_summary", ""),
        cautions=tuple(),
        status="Restored from log.",
    )
    return TradeReview(
        symbol=data["symbol"],
        side=data["side"],
        strategy_id=data["strategy_id"],
        strategy_label=data.get("strategy_label", data["strategy_id"]),
        entry_price=data["entry_price"],
        stop_price=data["stop_price"],
        target_price=data["target_price"],
        actual_net_r=data["actual_net_r"],
        projected_net_r=data.get("projected_net_r", 0.0),
        actual_outcome=data["actual_outcome"],
        projected_outcome=data.get("projected_outcome", "UNKNOWN"),
        mfe_r=data.get("mfe_r"),
        mae_r=data.get("mae_r"),
        time_in_trade_seconds=data.get("time_in_trade_seconds"),
        challenge_verdict=data.get("challenge_verdict", "UNKNOWN"),
        challenge_reasons=tuple(data.get("challenge_reasons", [])),
        llm_advisory=llm,
        lessons_learned=tuple(data.get("lessons_learned", [])),
        alternative_exit_suggestions=tuple(data.get("alternative_exit_suggestions", [])),
        should_have_been_blocked=data.get("should_have_been_blocked", False),
        improvement_note=data.get("improvement_note", ""),
    )
