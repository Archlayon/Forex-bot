"""Edge-decay monitor: detect a deteriorating realized edge and latch a
human-resettable demotion.

A strategy that was profitable in a backtest can quietly stop working. The
desk already measures *whether* an edge exists (``desk_evidence``) and stops
after a losing streak (``desk_kill_switch``), but it never watched the
**rolling quality of realized outcomes** and asked whether the edge itself
had decayed. This module closes that gap.

SAFETY BOUNDARY
---------------
* Assessment is pure and offline. It reads realized journal outcomes only;
  it never fetches market data, never talks to MT5 and never sends orders.
* ``review`` mode (the default) never blocks. It still records the
  assessment and demotion latch for operator visibility; only the CLI's
  ``--assess``/``--status`` commands are strictly free of writes.
* ``enforce`` mode blocks **new entries only**. It never closes, modifies or
  manages an existing position, never changes sizing and never changes the
  selected strategy. Position management always keeps running.
* A demotion is STICKY. Recovering numbers never clear it automatically —
  a human must explicitly reset it with a recorded acknowledgement.
* A corrupt or unreadable state file fails closed (demoted) in enforce mode.
* Enabling this feature is opt-in; with the flag off the coordinator does
  not even query the journal for it.

Outcomes are supplied newest-first, matching
``DemoTradeJournal.learning_report()`` ordering.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Sequence

__all__ = [
    "DEFAULT_MODE",
    "DEFAULT_STATE_FILENAME",
    "ENFORCE_MODE",
    "REVIEW_MODE",
    "STATUS_DECAYED",
    "STATUS_HEALTHY",
    "STATUS_INSUFFICIENT",
    "STATUS_WATCH",
    "EdgeAssessment",
    "EdgeDecayMonitor",
    "EdgeDecayState",
    "EdgeThresholds",
    "EdgeWindow",
    "TradeOutcome",
    "assess_edge",
    "edge_outcomes",
    "format_edge_report",
    "normalize_mode",
]

REVIEW_MODE = "review"
ENFORCE_MODE = "enforce"
DEFAULT_MODE = REVIEW_MODE
DEFAULT_STATE_FILENAME = "edge_decay_state.json"

STATUS_INSUFFICIENT = "INSUFFICIENT_DATA"
STATUS_HEALTHY = "HEALTHY"
STATUS_WATCH = "WATCH"
STATUS_DECAYED = "DECAYED"


def normalize_mode(value: object) -> str:
    """Resolve a mode token.

    Only an explicit ``review`` disables blocking. An unrecognised token
    resolves to ``enforce`` rather than silently downgrading a safety
    feature the operator deliberately enabled (fail closed).
    """
    token = str(value if value is not None else "").strip().lower()
    if token in {REVIEW_MODE, "off", "0", "false", "no"}:
        return REVIEW_MODE
    return ENFORCE_MODE


@dataclass(frozen=True)
class EdgeThresholds:
    """Conservative, explicit thresholds. No learned or adaptive constants."""

    min_sample: int = 12
    recent_window: int = 30
    baseline_window: int = 100
    decay_expectancy_r: float = 0.0
    watch_expectancy_r: float = 0.15
    decay_win_rate: float = 0.35
    watch_win_rate: float = 0.45
    min_expectancy_drop: float = 0.30
    consecutive_loss_limit: int = 6

    def __post_init__(self) -> None:
        if self.min_sample < 2:
            raise ValueError("min_sample must be at least 2.")
        if not 1 <= self.recent_window <= self.baseline_window:
            raise ValueError("Windows must satisfy 1 <= recent <= baseline.")
        if not 0 <= self.decay_win_rate <= self.watch_win_rate <= 1:
            raise ValueError("Win-rate thresholds must be ordered 0..1.")
        if not self.decay_expectancy_r <= self.watch_expectancy_r:
            raise ValueError("Decay expectancy must not exceed watch expectancy.")
        if self.min_expectancy_drop < 0 or self.consecutive_loss_limit < 2:
            raise ValueError("Drop must be >= 0 and the loss streak limit >= 2.")


@dataclass(frozen=True)
class TradeOutcome:
    """One realized, closed trade. ``net_r`` is None when unscored."""

    net_pnl: float
    net_r: float | None = None
    closed_at: int = 0
    symbol: str = ""


@dataclass(frozen=True)
class EdgeWindow:
    trades: int
    wins: int
    losses: int
    win_rate: float
    net_pnl: float
    profit_factor: float | None
    scored_trades: int
    expectancy_r: float | None


@dataclass(frozen=True)
class EdgeAssessment:
    status: str
    reason: str
    triggers: tuple[str, ...]
    sample_size: int
    recent: EdgeWindow
    baseline: EdgeWindow | None
    demoted: bool = False
    blocking: bool = False
    mode: str = REVIEW_MODE
    assessed_at: int = 0
    manual_reset_required: bool = False

    @property
    def blocks_new_entries(self) -> bool:
        return self.blocking


@dataclass(frozen=True)
class EdgeDecayState:
    """Durable, human-owned demotion latch."""

    demoted: bool = False
    demoted_at: int = 0
    demotion_reason: str = ""
    corrupted: bool = False
    reset_at: int = 0
    reset_by: str = ""
    last_status: str = STATUS_INSUFFICIENT
    last_assessed_at: int = 0
    assessments: int = 0

    @classmethod
    def load(cls, path: Path | None) -> EdgeDecayState:
        if path is None or not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("state must be a JSON object")
            return cls(
                demoted=bool(data.get("demoted", False)),
                demoted_at=int(data.get("demoted_at", 0)),
                demotion_reason=str(data.get("demotion_reason", "")),
                corrupted=bool(data.get("corrupted", False)),
                reset_at=int(data.get("reset_at", 0)),
                reset_by=str(data.get("reset_by", "")),
                last_status=str(data.get("last_status", STATUS_INSUFFICIENT)),
                last_assessed_at=int(data.get("last_assessed_at", 0)),
                assessments=int(data.get("assessments", 0)),
            )
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            # Fail closed: an unreadable state file is never treated as healthy.
            return cls(
                demoted=True,
                corrupted=True,
                demotion_reason=(
                    "Edge-decay state file is missing, corrupt or unreadable; "
                    "failing closed until a human reset."
                ),
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": 1,
            "demoted": self.demoted,
            "demoted_at": self.demoted_at,
            "demotion_reason": self.demotion_reason,
            "corrupted": self.corrupted,
            "reset_at": self.reset_at,
            "reset_by": self.reset_by,
            "last_status": self.last_status,
            "last_assessed_at": self.last_assessed_at,
            "assessments": self.assessments,
        }


def edge_outcomes(
    trades: Sequence[object],
    *,
    limit: int = 200,
) -> tuple[TradeOutcome, ...]:
    """Normalize journal review rows into plain numeric outcomes.

    Rows are expected **newest first** (``learning_report`` order). Trades
    without a scored R-multiple still count towards win rate and net PnL;
    their ``net_r`` stays ``None`` so R-expectancy is computed only from
    genuinely scored outcomes. Non-finite values are discarded.
    """
    outcomes: list[TradeOutcome] = []
    for trade in list(trades)[: max(0, int(limit))]:
        try:
            pnl = float(getattr(trade, "net_pnl", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(pnl):
            continue
        raw_r = getattr(trade, "actual_net_r", None)
        net_r: float | None
        try:
            net_r = float(raw_r) if raw_r is not None else None
        except (TypeError, ValueError):
            net_r = None
        if net_r is not None and not math.isfinite(net_r):
            net_r = None
        try:
            closed_at = int(getattr(trade, "closed_at", 0) or 0)
        except (TypeError, ValueError):
            closed_at = 0
        symbol = str(getattr(trade, "symbol", "") or "")
        outcomes.append(
            TradeOutcome(
                net_pnl=pnl,
                net_r=net_r,
                closed_at=closed_at,
                symbol=symbol,
            )
        )
    return tuple(outcomes)


def _window(outcomes: Sequence[TradeOutcome]) -> EdgeWindow:
    count = len(outcomes)
    wins = sum(1 for item in outcomes if item.net_pnl > 0)
    losses = sum(1 for item in outcomes if item.net_pnl < 0)
    gross_win = sum(item.net_pnl for item in outcomes if item.net_pnl > 0)
    gross_loss = -sum(item.net_pnl for item in outcomes if item.net_pnl < 0)
    scored = tuple(item.net_r for item in outcomes if item.net_r is not None)
    return EdgeWindow(
        trades=count,
        wins=wins,
        losses=losses,
        win_rate=(wins / count) if count else 0.0,
        net_pnl=sum(item.net_pnl for item in outcomes),
        profit_factor=(gross_win / gross_loss) if gross_loss > 0 else None,
        scored_trades=len(scored),
        expectancy_r=(sum(scored) / len(scored)) if scored else None,
    )


def _consecutive_losses(outcomes: Sequence[TradeOutcome]) -> int:
    streak = 0
    for item in outcomes:
        if item.net_pnl < 0:
            streak += 1
        elif item.net_pnl > 0:
            break
        else:
            break  # breakeven ends the streak; ambiguity is not a loss
    return streak


def assess_edge(
    outcomes: Sequence[TradeOutcome],
    *,
    thresholds: EdgeThresholds | None = None,
    now: int | None = None,
) -> EdgeAssessment:
    """Pure assessment. No I/O, no persistence, no side effects.

    ``outcomes`` must be newest-first. The returned assessment is always
    non-blocking; only :class:`EdgeDecayMonitor` applies the persisted
    demotion latch and the review/enforce mode.
    """
    config = thresholds or EdgeThresholds()
    assessed_at = int(time.time()) if now is None else int(now)
    recent = _window(tuple(outcomes)[: config.recent_window])
    baseline = _window(tuple(outcomes)[: config.baseline_window])

    def build(
        status: str,
        reason: str,
        triggers: tuple[str, ...],
    ) -> EdgeAssessment:
        return EdgeAssessment(
            status=status,
            reason=reason,
            triggers=triggers,
            sample_size=recent.trades,
            recent=recent,
            baseline=baseline,
            assessed_at=assessed_at,
        )

    if recent.trades < config.min_sample:
        return build(
            STATUS_INSUFFICIENT,
            (
                f"Only {recent.trades} realized trades in the rolling window; "
                f"at least {config.min_sample} are required before the edge "
                "can be judged. No demotion is possible on thin evidence."
            ),
            (),
        )

    hard: list[str] = []
    soft: list[str] = []

    # Require enough genuinely scored outcomes before R-expectancy can
    # demote an edge; win-rate/PnL evidence is used in parallel.
    scored_ok = recent.scored_trades >= min(config.min_sample, 8)
    if (
        scored_ok
        and recent.expectancy_r is not None
        and recent.expectancy_r <= config.decay_expectancy_r
    ):
        hard.append(
            f"rolling expectancy {recent.expectancy_r:+.3f}R over "
            f"{recent.scored_trades} scored trades is at or below "
            f"{config.decay_expectancy_r:+.2f}R"
        )
    if recent.win_rate <= config.decay_win_rate and recent.net_pnl < 0:
        hard.append(
            f"win rate {recent.win_rate:.1%} with negative net PnL "
            f"({recent.net_pnl:+.2f})"
        )
    if (
        baseline.expectancy_r is not None
        and recent.expectancy_r is not None
        and scored_ok
        and baseline.expectancy_r > 0
        and baseline.expectancy_r - recent.expectancy_r
        >= config.min_expectancy_drop
    ):
        hard.append(
            f"expectancy fell {baseline.expectancy_r - recent.expectancy_r:.3f}R "
            f"from the {baseline.trades}-trade baseline "
            f"({baseline.expectancy_r:+.3f}R -> {recent.expectancy_r:+.3f}R)"
        )
    streak = _consecutive_losses(tuple(outcomes)[: config.recent_window])
    if streak >= config.consecutive_loss_limit:
        hard.append(f"{streak} consecutive losing trades")

    if recent.expectancy_r is not None and recent.expectancy_r < config.watch_expectancy_r:
        soft.append(f"expectancy {recent.expectancy_r:+.3f}R is below watch level")
    if recent.win_rate < config.watch_win_rate:
        soft.append(f"win rate {recent.win_rate:.1%} is below watch level")
    if recent.net_pnl <= 0:
        soft.append(f"rolling net PnL is {recent.net_pnl:+.2f}")

    if hard:
        return build(
            STATUS_DECAYED,
            "Realized edge decay: " + "; ".join(hard) + ".",
            tuple(hard + soft),
        )
    if soft:
        return build(
            STATUS_WATCH,
            "Edge is deteriorating but has not demoted: " + "; ".join(soft) + ".",
            tuple(soft),
        )
    return build(
        STATUS_HEALTHY,
        (
            f"Rolling edge is intact: {recent.trades} trades, "
            f"win rate {recent.win_rate:.1%}, "
            f"expectancy "
            + (
                f"{recent.expectancy_r:+.3f}R"
                if recent.expectancy_r is not None
                else "unscored"
            )
            + f", net PnL {recent.net_pnl:+.2f}."
        ),
        (),
    )


class EdgeDecayMonitor:
    """Pure assessment + durable demotion latch + explicit human reset."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        mode: str = DEFAULT_MODE,
        thresholds: EdgeThresholds | None = None,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.mode = normalize_mode(mode)
        self.thresholds = thresholds or EdgeThresholds()
        self.state = EdgeDecayState.load(self.path)

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(self.state.to_dict(), indent=2), encoding="utf-8"
            )
            temporary.replace(self.path)
        except OSError:
            # A latch that cannot be persisted must at least stay active in
            # this process. Never silently report "healthy" after a failure.
            self.state = replace(self.state, corrupted=True)

    def assess(
        self,
        outcomes: Sequence[TradeOutcome],
        *,
        now: int | None = None,
    ) -> EdgeAssessment:
        """Assess and apply the persistent latch. Never auto-clears a demotion."""
        stamp = int(time.time()) if now is None else int(now)
        pure = assess_edge(outcomes, thresholds=self.thresholds, now=stamp)
        before = self.state
        after = replace(
            before,
            last_status=pure.status,
            last_assessed_at=stamp,
            assessments=before.assessments + 1,
        )

        if before.corrupted:
            reason = (
                before.demotion_reason
                or "Edge-decay state is unreadable; failing closed."
            )
            assessment = replace(
                pure,
                status=STATUS_DECAYED,
                reason=reason + " A human reset is required.",
                triggers=pure.triggers + ("corrupt persisted state",),
                demoted=True,
                blocking=self.mode == ENFORCE_MODE,
                mode=self.mode,
                manual_reset_required=True,
            )
        elif pure.status == STATUS_DECAYED:
            if not before.demoted:
                after = replace(
                    after,
                    demoted=True,
                    demoted_at=stamp,
                    demotion_reason=pure.reason,
                )
            reason = (
                after.demotion_reason or pure.reason
            ) + " A human reset is required."
            assessment = replace(
                pure,
                reason=reason,
                demoted=True,
                blocking=self.mode == ENFORCE_MODE,
                mode=self.mode,
                manual_reset_required=True,
            )
        elif before.demoted:
            assessment = replace(
                pure,
                reason=(
                    f"Edge demotion latched at {before.demoted_at}: "
                    f"{before.demotion_reason} Current metrics read "
                    f"{pure.status.lower()}, but recovery never clears a "
                    "demotion automatically. A human reset is required."
                ),
                demoted=True,
                blocking=self.mode == ENFORCE_MODE,
                mode=self.mode,
                manual_reset_required=True,
            )
        else:
            assessment = replace(pure, mode=self.mode, demoted=False, blocking=False)

        if self.mode == REVIEW_MODE:
            # In review mode the latch is still recorded for visibility, but
            # the assessment is informational and cannot stop an order.
            assessment = replace(
                assessment,
                blocking=False,
                reason=assessment.reason + " [review-only: no entries blocked]",
            )

        changed = (
            after.demoted != before.demoted
            or after.last_status != before.last_status
            or after.corrupted != before.corrupted
        )
        self.state = after
        if changed:
            self._save()
        return assessment

    def reset(
        self,
        *,
        acknowledged_by: str,
        now: int | None = None,
    ) -> EdgeDecayState:
        """Clear the demotion latch. Requires a recorded human acknowledgement.

        There is no soft/partial reset and no automatic caller: recovery in
        the numbers is deliberately insufficient.
        """
        token = str(acknowledged_by or "").strip()
        if len(token) < 3:
            raise ValueError(
                "A human acknowledgement of at least 3 characters is required "
                "to reset an edge demotion."
            )
        stamp = int(time.time()) if now is None else int(now)
        self.state = EdgeDecayState(
            demoted=False,
            corrupted=False,
            reset_at=stamp,
            reset_by=token,
            last_status=self.state.last_status,
            last_assessed_at=self.state.last_assessed_at,
            assessments=self.state.assessments,
        )
        self._save()
        return self.state


def _fmt_r(value: float | None) -> str:
    return "n/a" if value is None else f"{value:+.3f}R"


def _fmt_pf(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def format_edge_report(assessment: EdgeAssessment, state: EdgeDecayState | None = None) -> str:
    """Plain-text, human-reviewable report. No ANSI, no network, no files."""
    recent = assessment.recent
    baseline = assessment.baseline
    lines = [
        "EDGE-DECAY MONITOR",
        "==================",
        f"Status           : {assessment.status}",
        f"Mode             : {assessment.mode}",
        f"Blocks entries   : {'YES' if assessment.blocking else 'no'}",
        f"Demotion latched : {'YES' if assessment.demoted else 'no'}",
        f"Human reset req. : {'YES' if assessment.manual_reset_required else 'no'}",
        f"Assessed at      : {assessment.assessed_at}",
        "",
        (
            f"Recent window    : {recent.trades} trades, {recent.wins}W/"
            f"{recent.losses}L, win rate {recent.win_rate:.1%}, "
            f"net PnL {recent.net_pnl:+.2f}, PF {_fmt_pf(recent.profit_factor)}"
        ),
        (
            f"R expectancy     : {_fmt_r(recent.expectancy_r)} "
            f"({recent.scored_trades} scored trades)"
        ),
    ]
    if baseline is not None:
        lines.append(
            f"Baseline         : {baseline.trades} trades, "
            f"win rate {baseline.win_rate:.1%}, "
            f"R expectancy {_fmt_r(baseline.expectancy_r)}"
        )
    lines.extend(["", f"Reason: {assessment.reason}"])
    if assessment.triggers:
        lines.append("Triggers:")
        lines.extend(f"  - {item}" for item in assessment.triggers)
    if state is not None:
        lines.extend(
            [
                "",
                f"Latched at       : {state.demoted_at or 'never'}",
                f"Last reset at    : {state.reset_at or 'never'}",
                f"Last reset by    : {state.reset_by or 'n/a'}",
                f"Assessments run  : {state.assessments}",
            ]
        )
    lines.extend(
        [
            "",
            "Review-only by default. Enforcing blocks NEW ENTRIES ONLY;",
            "position management, exits and risk guards keep running.",
            "Recovery in the numbers never clears a demotion: reset with",
            '  python run_edge_decay.py --reset --i-understand --by "Risk Owner"',
        ]
    )
    return "\n".join(lines)
