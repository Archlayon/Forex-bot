from __future__ import annotations

import json
import math
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Callable, Mapping, ParamSpec, Sequence, TypeVar

from desk_backtest import BacktestReport
from desk_strategy import (
    BASELINE_STRATEGY,
    STRATEGY_CANDIDATES,
    STRATEGY_LABELS,
    STRATEGY_LIBRARY_VERSION,
)

MIN_WALK_FORWARD_TRADES = 8
MIN_POSITIVE_FOLDS = 3
MIN_NONEMPTY_FOLDS = 4
MIN_EXPECTANCY_R = 0.02
MIN_REALIZED_TRADES_FOR_PAUSE = 3
_P = ParamSpec("_P")
_R = TypeVar("_R")


def _synchronized(function: Callable[_P, _R]) -> Callable[_P, _R]:
    @wraps(function)
    def synchronized(self, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        with self._lock:
            return function(self, *args, **kwargs)

    return synchronized


@dataclass(frozen=True)
class StrategyCandidateScore:
    strategy_id: str
    trades: int
    positive_folds: int
    nonempty_folds: int
    net_r: float
    expectancy_r: float
    max_drawdown_r: float
    holdout_trades: int
    holdout_net_r: float
    realized_trades: int
    realized_net_r: float
    rank_score: float | None
    eligible: bool
    reason: str


@dataclass(frozen=True)
class StrategyRecommendation:
    scores: tuple[StrategyCandidateScore, ...]
    strategy_id: str | None
    reason: str


def rank_strategy_candidates(
    reports: Sequence[BacktestReport],
    realized_trade_r_by_strategy: Mapping[str, Sequence[float]] | None = None,
) -> StrategyRecommendation:
    report_by_id = {report.strategy_id: report for report in reports}
    if len(report_by_id) != len(reports):
        raise ValueError("Candidate comparison contains duplicate strategy IDs.")
    if set(report_by_id) != set(STRATEGY_CANDIDATES):
        raise ValueError("Candidate comparison must include each fixed strategy exactly once.")
    feedback = realized_trade_r_by_strategy or {}
    if any(strategy_id not in STRATEGY_CANDIDATES for strategy_id in feedback):
        raise ValueError("Realized feedback contains an unknown strategy ID.")
    if any(
        not math.isfinite(value)
        for values in feedback.values()
        for value in values
    ):
        raise ValueError("Realized strategy outcomes must be finite R values.")

    scores = []
    for strategy_id in STRATEGY_CANDIDATES:
        folds = report_by_id[strategy_id].walk_forward_folds
        nonempty = [fold for fold in folds if fold.trades > 0]
        trades = sum(fold.trades for fold in folds)
        net_r = sum(fold.net_r for fold in folds)
        expectancy = net_r / trades if trades else 0.0
        positive = sum(fold.net_r > 0 for fold in nonempty)
        max_drawdown = max((fold.max_drawdown_r for fold in folds), default=0.0)
        realized_results = tuple(
            feedback.get(strategy_id, ())
        )
        reasons = []
        if trades < MIN_WALK_FORWARD_TRADES:
            reasons.append(f"needs at least {MIN_WALK_FORWARD_TRADES} walk-forward trades")
        if len(nonempty) < MIN_NONEMPTY_FOLDS:
            reasons.append(f"needs trades in at least {MIN_NONEMPTY_FOLDS} folds")
        if positive < MIN_POSITIVE_FOLDS:
            reasons.append(f"needs at least {MIN_POSITIVE_FOLDS} positive folds")
        if net_r <= 0:
            reasons.append("walk-forward net R is not positive")
        if expectancy < MIN_EXPECTANCY_R:
            reasons.append(f"expectancy is below {MIN_EXPECTANCY_R:.2f}R per trade")
        if (
            len(realized_results) >= MIN_REALIZED_TRADES_FOR_PAUSE
            and all(value < 0 for value in realized_results[-MIN_REALIZED_TRADES_FOR_PAUSE:])
        ):
            reasons.append(
                f"the latest {MIN_REALIZED_TRADES_FOR_PAUSE} realized strategy trades "
                "were losses; new entries are paused"
            )
        eligible = not reasons
        rank_score = (
            expectancy - 0.05 * max_drawdown / math.sqrt(max(trades, 1))
            if eligible
            else None
        )
        scores.append(
            StrategyCandidateScore(
                strategy_id=strategy_id,
                trades=trades,
                positive_folds=positive,
                nonempty_folds=len(nonempty),
                net_r=net_r,
                expectancy_r=expectancy,
                max_drawdown_r=max_drawdown,
                holdout_trades=report_by_id[strategy_id].holdout.trades,
                holdout_net_r=report_by_id[strategy_id].holdout.net_r,
                realized_trades=len(realized_results),
                realized_net_r=sum(realized_results),
                rank_score=rank_score,
                eligible=eligible,
                reason="Eligible from walk-forward evidence." if eligible else "; ".join(reasons),
            )
        )

    eligible_scores = [score for score in scores if score.eligible]
    if not eligible_scores:
        return StrategyRecommendation(
            tuple(scores),
            None,
            "No candidate met the minimum walk-forward evidence rules; keep the current strategy.",
        )
    selected = max(
        eligible_scores,
        key=lambda score: (
            score.rank_score if score.rank_score is not None else float("-inf"),
            score.expectancy_r,
        ),
    )
    return StrategyRecommendation(
        tuple(scores),
        selected.strategy_id,
        (
            f"{STRATEGY_LABELS[selected.strategy_id]} ranked highest among candidates "
            "meeting the fixed walk-forward evidence rules. Holdout results were excluded "
            "from selection and are diagnostic only."
        ),
    )


class StrategySelectionStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()

    @staticmethod
    def _scope_key(symbol: str, account_login: int | None) -> str:
        return symbol if account_login is None else f"{account_login}:{symbol}"

    def _read(self) -> dict[str, object]:
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {
                "version": 1,
                "demo_active": {},
                "live_approved": {},
                "evaluations": {},
            }
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Could not read strategy-selection state: {error}") from error
        if not isinstance(state, dict) or state.get("version") != 1:
            raise RuntimeError("Strategy-selection state has an unsupported format.")
        for key in ("demo_active", "live_approved", "evaluations"):
            if not isinstance(state.get(key), dict):
                raise RuntimeError(f"Strategy-selection state has invalid {key} data.")
        return state

    def _write(self, state: dict[str, object]) -> None:
        temporary = self.path.with_suffix(".tmp")
        try:
            temporary.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
            temporary.replace(self.path)
        except OSError as error:
            raise RuntimeError(f"Could not persist strategy-selection state: {error}") from error

    @_synchronized
    def demo_strategy(
        self,
        symbol: str,
        account_login: int | None = None,
    ) -> str:
        if account_login is None:
            return BASELINE_STRATEGY
        if account_login <= 0:
            raise ValueError("A valid MT5 account login is required.")
        state = self._read()
        active = state["demo_active"]
        if not isinstance(active, dict):
            raise RuntimeError("Strategy-selection demo state has an invalid shape.")
        entry = active.get(self._scope_key(symbol, account_login))
        if entry is None:
            return BASELINE_STRATEGY
        if not isinstance(entry, dict):
            raise RuntimeError(f"Stored demo strategy for {symbol} is invalid.")
        if entry.get("account_login") != account_login:
            raise RuntimeError(f"Stored demo strategy for {symbol} has the wrong account.")
        if entry.get("strategy_version") != STRATEGY_LIBRARY_VERSION:
            return BASELINE_STRATEGY
        strategy_id = entry.get("strategy_id")
        if not isinstance(strategy_id, str) or strategy_id not in STRATEGY_CANDIDATES:
            raise RuntimeError(f"Stored demo strategy for {symbol} is invalid.")
        return strategy_id

    @_synchronized
    def live_strategy(
        self,
        symbol: str,
        account_login: int | None = None,
    ) -> str | None:
        if account_login is None or account_login <= 0:
            return None
        state = self._read()
        approved = state["live_approved"]
        if not isinstance(approved, dict):
            raise RuntimeError("Strategy-selection live state has an invalid shape.")
        entry = approved.get(self._scope_key(symbol, account_login))
        if entry is None:
            return None
        if not isinstance(entry, dict):
            raise RuntimeError(f"Stored live strategy approval for {symbol} is invalid.")
        strategy_id = entry.get("strategy_id")
        if not isinstance(strategy_id, str) or strategy_id not in STRATEGY_CANDIDATES:
            raise RuntimeError(f"Stored live strategy approval for {symbol} is invalid.")
        if entry.get("account_login") != account_login:
            raise RuntimeError(f"Stored live strategy approval for {symbol} has the wrong account.")
        if entry.get("strategy_version") != STRATEGY_LIBRARY_VERSION:
            return None
        return strategy_id

    @_synchronized
    def should_evaluate(
        self,
        symbol: str,
        latest_completed_bar: int,
        *,
        account_login: int | None = None,
        now: datetime | None = None,
    ) -> bool:
        if latest_completed_bar <= 0:
            return False
        if account_login is not None and account_login <= 0:
            raise ValueError("A valid MT5 account login is required.")
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("Strategy evaluation time must include a timezone.")
        today = current.astimezone(timezone.utc).date().isoformat()
        state = self._read()
        evaluations = state["evaluations"]
        if not isinstance(evaluations, dict):
            raise RuntimeError("Strategy-selection evaluation data has an invalid shape.")
        previous = evaluations.get(self._scope_key(symbol, account_login))
        if previous is None:
            return True
        if not isinstance(previous, dict):
            raise RuntimeError(f"Stored evaluation for {symbol} is invalid.")
        previous_bar = previous.get("latest_completed_bar")
        evaluated_at = previous.get("evaluated_at")
        if not isinstance(previous_bar, int) or not isinstance(evaluated_at, str):
            raise RuntimeError(f"Stored evaluation for {symbol} is invalid.")
        try:
            previous_timestamp = datetime.fromisoformat(evaluated_at)
        except ValueError as error:
            raise RuntimeError(f"Stored evaluation date for {symbol} is invalid.") from error
        if previous_timestamp.tzinfo is None:
            raise RuntimeError(f"Stored evaluation date for {symbol} has no timezone.")
        previous_date = previous_timestamp.astimezone(timezone.utc).date()
        return latest_completed_bar > previous_bar and previous_date.isoformat() < today

    @_synchronized
    def record_evaluation(
        self,
        symbol: str,
        latest_completed_bar: int,
        recommendation: StrategyRecommendation,
        *,
        account_login: int | None = None,
        auto_select_demo: bool = False,
        now: datetime | None = None,
    ) -> None:
        if latest_completed_bar <= 0:
            raise ValueError("A completed M5 bar timestamp is required.")
        if account_login is not None and account_login <= 0:
            raise ValueError("A valid MT5 account login is required.")
        if auto_select_demo and account_login is None:
            raise ValueError("Demo strategy selection requires a verified MT5 account login.")
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("Strategy evaluation time must include a timezone.")
        timestamp = current.astimezone(timezone.utc).isoformat()
        state = self._read()
        evaluations = state["evaluations"]
        active = state["demo_active"]
        if not isinstance(evaluations, dict) or not isinstance(active, dict):
            raise RuntimeError("Strategy-selection state has an invalid shape.")
        scope_key = self._scope_key(symbol, account_login)
        evaluations[scope_key] = {
            "evaluated_at": timestamp,
            "strategy_version": STRATEGY_LIBRARY_VERSION,
            "account_login": account_login,
            "latest_completed_bar": latest_completed_bar,
            "recommendation": recommendation.strategy_id,
            "reason": recommendation.reason,
            "candidates": [
                {
                    "strategy_id": score.strategy_id,
                    "trades": score.trades,
                    "positive_folds": score.positive_folds,
                    "nonempty_folds": score.nonempty_folds,
                    "net_r": score.net_r,
                    "expectancy_r": score.expectancy_r,
                    "max_drawdown_r": score.max_drawdown_r,
                    "holdout_trades": score.holdout_trades,
                    "holdout_net_r": score.holdout_net_r,
                    "realized_trades": score.realized_trades,
                    "realized_net_r": score.realized_net_r,
                    "eligible": score.eligible,
                    "reason": score.reason,
                }
                for score in recommendation.scores
            ],
        }
        if (
            recommendation.strategy_id is not None
            and account_login is not None
            and auto_select_demo
        ):
            active[scope_key] = {
                "strategy_id": recommendation.strategy_id,
                "strategy_version": STRATEGY_LIBRARY_VERSION,
                "account_login": account_login,
            }
        self._write(state)

    @_synchronized
    def approve_live(
        self,
        symbol: str,
        strategy_id: str,
        account_login: int,
    ) -> None:
        if strategy_id not in STRATEGY_CANDIDATES:
            raise ValueError("Select one of the fixed strategy candidates.")
        if account_login <= 0:
            raise ValueError("A verified live MT5 account login is required.")
        state = self._read()
        evaluations = state["evaluations"]
        approved = state["live_approved"]
        if not isinstance(evaluations, dict) or not isinstance(approved, dict):
            raise RuntimeError("Strategy-selection state has an invalid shape.")
        scope_key = self._scope_key(symbol, account_login)
        evaluation = evaluations.get(scope_key)
        if not isinstance(evaluation, dict):
            raise RuntimeError(f"Run candidate evaluation for {symbol} before live approval.")
        if evaluation.get("account_login") != account_login:
            raise RuntimeError(
                f"Candidate evaluation for {symbol} belongs to a different MT5 account."
            )
        if evaluation.get("strategy_version") != STRATEGY_LIBRARY_VERSION:
            raise RuntimeError(
                "Candidate evaluation uses an older strategy-library version; rerun it before approval."
            )
        candidates = evaluation.get("candidates")
        matching = next(
            (
                candidate
                for candidate in candidates
                if isinstance(candidate, dict)
                and candidate.get("strategy_id") == strategy_id
            ),
            None,
        ) if isinstance(candidates, list) else None
        if matching is None:
            raise RuntimeError(f"{strategy_id} has no saved evaluation for {symbol}.")
        if matching.get("eligible") is not True:
            raise RuntimeError(
                f"{strategy_id} did not meet the minimum walk-forward evidence rules "
                f"for {symbol} and cannot be approved for live use."
            )
        approved[scope_key] = {
            "strategy_id": strategy_id,
            "strategy_version": STRATEGY_LIBRARY_VERSION,
            "account_login": account_login,
            "approved_at": datetime.now(timezone.utc).isoformat(),
        }
        self._write(state)

    @_synchronized
    def latest_evaluation(
        self,
        symbol: str,
        account_login: int | None = None,
    ) -> dict[str, object] | None:
        state = self._read()
        evaluations = state["evaluations"]
        if not isinstance(evaluations, dict):
            raise RuntimeError("Strategy-selection evaluation data has an invalid shape.")
        evaluation = evaluations.get(self._scope_key(symbol, account_login))
        if evaluation is None:
            return None
        if not isinstance(evaluation, dict):
            raise RuntimeError(f"Stored evaluation for {symbol} is invalid.")
        return evaluation
