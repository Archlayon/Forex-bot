"""Honest statistical evidence + code-enforced demo-forward pass criteria.

Pure standard library only.  All randomness is seeded and deterministic.
No project modules are imported; the only file I/O is the demo-forward gate
JSON state written by :class:`DemoForwardGate`.

The verdict strings are deliberately conservative: this module never claims
that a strategy is profitable, only that in-sample statistics do (or do not)
clear a set of explicit, pre-registered pass criteria.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import statistics
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

__all__ = [
    "EvidenceReport",
    "analyze_evidence",
    "format_evidence_report",
    "GateDecision",
    "DemoForwardGate",
]

_DISCLAIMER = "In-sample statistics only; they do not establish future profitability."
_MIN_TRADES = 30
_ALPHA = 0.05
_SUPPORTED_PF = 1.1


# --------------------------------------------------------------------------- #
# Statistical evidence
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class EvidenceReport:
    trades: int
    net_r: float
    expectancy_r: float
    win_rate: float                      # 0..100
    profit_factor: float
    max_drawdown_r: float
    sharpe: float | None                 # per-trade mean / population std of R
    sortino: float | None
    bootstrap_ci_low: float | None       # 95% CI of expectancy
    bootstrap_ci_high: float | None
    monte_carlo_ruin_probability: float | None   # 0..1
    deflated_sharpe: float | None        # adjusted for number of strategies tried
    p_value: float | None                # two-sided, mean != 0
    verdict: str                         # insufficient | reject | inconclusive | supported
    reasons: tuple[str, ...]


def _percentile(sorted_values: list[float], q: float) -> float | None:
    """Linear-interpolated percentile of an already sorted, non-empty list."""
    if not sorted_values:
        return None
    pos = (len(sorted_values) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return sorted_values[int(pos)]
    return sorted_values[lo] * (hi - pos) + sorted_values[hi] * (pos - lo)


def _max_drawdown(data: list[float]) -> float:
    """Worst peak-to-trough of cumulative R, returned as a positive number."""
    cum = peak = worst = 0.0
    for x in data:
        cum += x
        peak = max(peak, cum)
        worst = max(worst, peak - cum)
    return worst


def analyze_evidence(
    outcomes: Sequence[float],
    *,
    trials: int = 1,
    bootstrap_samples: int = 2000,
    monte_carlo_samples: int = 2000,
    ruin_threshold_r: float = -10.0,
    seed: int = 20261109,
) -> EvidenceReport:
    """Compute significance-aware evidence from realized per-trade R-multiples."""
    # Drop non-finite (and non-numeric) outcomes before anything else.
    data: list[float] = []
    for x in outcomes:
        try:
            v = float(x)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            data.append(v)

    n = len(data)
    if n == 0:
        return EvidenceReport(
            trades=0, net_r=0.0, expectancy_r=0.0, win_rate=0.0,
            profit_factor=0.0, max_drawdown_r=0.0,
            sharpe=None, sortino=None,
            bootstrap_ci_low=None, bootstrap_ci_high=None,
            monte_carlo_ruin_probability=None,
            deflated_sharpe=None, p_value=None,
            verdict="insufficient",
            reasons=(
                "No finite trade outcomes supplied; nothing to evaluate.",
                _DISCLAIMER,
            ),
        )

    rng = random.Random(seed)
    net_r = math.fsum(data)
    mean = net_r / n
    std = statistics.pstdev(data) if n > 1 else 0.0   # population std

    # Dispersion-based statistics.
    sharpe = mean / std if std > 0 else None
    neg_sq = math.fsum(x * x for x in data if x < 0)
    sortino = mean / math.sqrt(neg_sq / n) if neg_sq > 0 else None
    p_value = (
        math.erfc(abs(mean / (std / math.sqrt(n))) / math.sqrt(2))
        if std > 0 else None
    )
    if sharpe is None:
        deflated: float | None = None
    elif trials <= 1:
        deflated = sharpe
    else:
        deflated = sharpe - math.sqrt(2.0 * math.log(max(trials, 1))) / math.sqrt(max(n, 1))

    # Bootstrap 95% CI of the mean (resample with replacement).
    ci_low: float | None = None
    ci_high: float | None = None
    if bootstrap_samples > 0:
        means: list[float] = []
        for _ in range(bootstrap_samples):
            total = 0.0
            for _ in range(n):
                total += data[rng.randrange(n)]
            means.append(total / n)
        means.sort()
        ci_low = _percentile(means, 0.025)
        ci_high = _percentile(means, 0.975)

    # Monte-Carlo path ruin probability (shuffled order of the same outcomes).
    ruin_prob: float | None = None
    if monte_carlo_samples > 0:
        ruin = 0
        for _ in range(monte_carlo_samples):
            seq = data[:]
            rng.shuffle(seq)
            cum = trough = 0.0
            for x in seq:
                cum += x
                trough = min(trough, cum)
            if trough <= ruin_threshold_r:
                ruin += 1
        ruin_prob = ruin / monte_carlo_samples

    # Aggregates.
    positives = math.fsum(x for x in data if x > 0)
    negatives = math.fsum(x for x in data if x < 0)
    if negatives == 0.0:
        profit_factor = float("inf") if positives > 0 else 0.0
    else:
        profit_factor = positives / abs(negatives)
    win_rate = 100.0 * sum(1 for x in data if x > 0) / n
    max_dd = _max_drawdown(data)

    # --------------------------- verdict ---------------------------------- #
    reasons: list[str] = []
    ci_spans_zero = (
        ci_low is not None and ci_high is not None and ci_low <= 0.0 <= ci_high
    )
    if n < _MIN_TRADES:
        reasons.append(f"only {n} trades; >= {_MIN_TRADES} required for any inference")
    if ci_spans_zero:
        reasons.append(
            f"bootstrap 95% CI [{ci_low:.4f}, {ci_high:.4f}] spans 0; "
            "edge indistinguishable from noise"
        )

    if n < _MIN_TRADES or ci_spans_zero:
        verdict = "insufficient"
    else:
        reject: list[str] = []
        if mean <= 0:
            reject.append("expectancy <= 0 (no positive edge)")
        if p_value is not None and p_value > _ALPHA:
            reject.append(f"p_value {p_value:.4f} > {_ALPHA} (not significant)")
        if deflated is not None and deflated <= 0:
            reject.append(
                f"deflated_sharpe {deflated:.4f} <= 0 (fails multiple-testing adjustment)"
            )
        if ci_low is not None and ci_low < 0:
            reject.append(f"lower bootstrap CI {ci_low:.4f} < 0 (downside edge possible)")

        if reject:
            verdict = "reject"
            reasons.extend(reject)
        else:
            support: list[tuple[bool, str]] = [
                (n >= _MIN_TRADES, f"need >= {_MIN_TRADES} trades"),
                (mean > 0, "expectancy must be > 0"),
                (p_value is not None and p_value < _ALPHA, f"p_value must be < {_ALPHA} and computable"),
                (ci_low is not None and ci_low > 0, "lower bootstrap CI must be > 0"),
                (deflated is not None and deflated > 0, "deflated Sharpe must be > 0 and computable"),
                (profit_factor > _SUPPORTED_PF, f"profit_factor must be > {_SUPPORTED_PF}"),
            ]
            failing = [msg for ok, msg in support if not ok]
            if not failing:
                verdict = "supported"
                reasons.append(
                    "All six pass criteria cleared in-sample (n>=30, expectancy>0, "
                    "p<0.05, CI low>0, deflated Sharpe>0, PF>1.1); statistical "
                    "support only."
                )
            else:
                verdict = "inconclusive"
                reasons.extend(f"pass criterion unmet: {msg}" for msg in failing)

    reasons.append(_DISCLAIMER)
    return EvidenceReport(
        trades=n, net_r=net_r, expectancy_r=mean, win_rate=win_rate,
        profit_factor=profit_factor, max_drawdown_r=max_dd,
        sharpe=sharpe, sortino=sortino,
        bootstrap_ci_low=ci_low, bootstrap_ci_high=ci_high,
        monte_carlo_ruin_probability=ruin_prob,
        deflated_sharpe=deflated, p_value=p_value,
        verdict=verdict, reasons=tuple(reasons),
    )


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else format(value, ".4f")


def format_evidence_report(report: EvidenceReport) -> str:
    """Compact plain-text summary (no tables) with a mandatory caveat."""
    lines = [
        "Evidence summary (in-sample, per-trade R-multiples):",
        f"  trades: {report.trades}",
        f"  net_R: {report.net_r:.2f}",
        f"  expectancy_R: {report.expectancy_r:.4f}",
        f"  win_rate: {report.win_rate:.1f}%",
        f"  profit_factor: {report.profit_factor:.4f}",
        f"  max_drawdown_R: {report.max_drawdown_r:.2f}",
        f"  sharpe: {_fmt(report.sharpe)}",
        f"  sortino: {_fmt(report.sortino)}",
        f"  bootstrap_CI_95_expectancy: [{_fmt(report.bootstrap_ci_low)}, {_fmt(report.bootstrap_ci_high)}]",
        f"  monte_carlo_ruin_probability: {_fmt(report.monte_carlo_ruin_probability)}",
        f"  deflated_sharpe: {_fmt(report.deflated_sharpe)}",
        f"  p_value(two-sided, mean!=0): {_fmt(report.p_value)}",
        f"  verdict: {report.verdict}",
        "  reasons:",
    ]
    lines.extend(f"    - {r}" for r in report.reasons)
    lines.append(
        "Past performance does not predict future results; this is in-sample "
        "evidence, not a profitability guarantee."
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Demo-forward gate
# --------------------------------------------------------------------------- #

def _digest(config: Mapping[str, object]) -> str:
    """Stable SHA-256 digest of a strategy config."""
    return hashlib.sha256(
        json.dumps(dict(config), sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    phase: str                 # "review-only" | "demo-auto" | "halted"
    reason: str
    blocked_reasons: tuple[str, ...]


class DemoForwardGate:
    """Persisted, side-effect-light gate enforcing the demo-forward pass rules."""

    def __init__(
        self,
        path: Path,
        *,
        max_trades: int = 30,
        max_drawdown_percent: float = 3.0,
        review_sessions: int = 5,
        frozen_config: Mapping[str, object] | None = None,
    ) -> None:
        self.path = Path(path)
        self.max_trades = max_trades
        self.max_drawdown_percent = max_drawdown_percent
        self.review_sessions = review_sessions
        self._frozen_digest = _digest(frozen_config) if frozen_config is not None else None
        self._state: dict[str, object] | None = self._load_state()
        self._eval_initialized = False

    # -- persistence (robust to missing/corrupt files) --------------------- #
    def _load_state(self) -> dict[str, object] | None:
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                return raw
            raise ValueError("Demo-forward state must contain a JSON object.")
        except FileNotFoundError:
            return None

    def _write_state(self, state: dict[str, object]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", encoding="utf-8") as fh:
            json.dump(state, fh, sort_keys=True, default=str)

    @staticmethod
    def _fresh_state(
        now: float,
        digest: str | None,
        starting_equity: float,
        account_login: int | None = None,
    ) -> dict[str, object]:
        return {
            "config_digest": digest,
            "account_login": account_login,
            "review_sessions": 0,
            "trades_recorded": 0,
            "started_at": float(now),
            "starting_equity": float(starting_equity),
        }

    def _ensure_state(
        self, now: float | None, account_login: int | None = None
    ) -> dict[str, object]:
        if self._state is None:
            t = time.time() if now is None else now
            state = self._fresh_state(
                t, self._frozen_digest, 0.0, account_login
            )
            self._write_state(state)
            self._state = state
        return self._state

    # -- counter mutators -------------------------------------------------- #
    def note_review_session(
        self, *, account_login: int | None = None, now: float | None = None
    ) -> int:
        if account_login is None or account_login <= 0:
            raise ValueError("A verified MT5 account login is required.")
        state = self._ensure_state(now, account_login)
        if state.get("account_login") != account_login:
            raise ValueError("Demo-forward review state belongs to another account.")
        current_date = time.strftime(
            "%Y-%m-%d", time.gmtime(time.time() if now is None else now)
        )
        if state.get("last_review_session_date") == current_date:
            raise ValueError("Today's demo review session has already been recorded.")
        updated = dict(state)
        updated["review_sessions"] = int(state.get("review_sessions", 0)) + 1
        updated["last_review_session_date"] = current_date
        self._write_state(updated)
        self._state = updated
        return int(updated["review_sessions"])

    def note_trade(self, *, now: float | None = None) -> None:
        state = self._ensure_state(now)
        updated = dict(state)
        updated["trades_recorded"] = int(state.get("trades_recorded", 0)) + 1
        self._write_state(updated)
        self._state = updated

    def state(self) -> dict[str, object]:
        return dict(self._state) if self._state is not None else {}

    # -- main check (side-effect free except initial state setup) ---------- #
    def evaluate(
        self,
        *,
        account_is_demo: bool,
        equity: float,
        starting_equity: float,
        closed_trades: int,
        config: Mapping[str, object],
        unexplained_blocks: int,
        kill_switch_trips: int,
        gate_violations: int,
        account_login: int | None = None,
        now: float | None = None,
    ) -> GateDecision:
        t = time.time() if now is None else now
        state = self._state
        current_digest = _digest(config)

        # Determine the expected (frozen) config digest.  When frozen_config
        # was None, the first evaluate adopts the supplied config.
        if self._frozen_digest is not None:
            expected_digest = self._frozen_digest
        elif state is not None and state.get("config_digest"):
            expected_digest = str(state["config_digest"])
        else:
            expected_digest = current_digest

        blocked: list[str] = []
        halt = False
        if current_digest != expected_digest:
            blocked.append("config freeze violation: strategy config changed after gate start")
            halt = True

        # Initializing state is the only permitted side effect of evaluate.
        if state is None:
            fresh = self._fresh_state(
                t, expected_digest, starting_equity, account_login
            )
            self._write_state(fresh)
            self._state = fresh
        elif not self._eval_initialized:
            fresh = dict(state)
            if (
                account_login is not None
                and fresh.get("account_login") not in {None, account_login}
            ):
                blocked.append("demo-forward state belongs to a different MT5 account")
                halt = True
            elif account_login is not None and fresh.get("account_login") is None:
                fresh["account_login"] = account_login
            fresh["started_at"] = float(t)
            fresh["starting_equity"] = float(starting_equity)
            if self._frozen_digest is None and not fresh.get("config_digest"):
                fresh["config_digest"] = current_digest
            self._write_state(fresh)
            self._state = fresh
        self._eval_initialized = True
        state = self._state

        # Hard halts.
        if account_login is None or account_login <= 0:
            blocked.append("verified MT5 account login unavailable")
            halt = True
        elif state.get("account_login") != account_login:
            blocked.append("demo-forward state is not bound to this MT5 account")
            halt = True
        if not account_is_demo:
            blocked.append("live account: demo-forward gate permits demo accounts only")
            halt = True
        if starting_equity > 0:
            dd_pct = (starting_equity - equity) / starting_equity * 100.0
            if dd_pct >= self.max_drawdown_percent:
                blocked.append(
                    f"drawdown {dd_pct:.2f}% >= limit {self.max_drawdown_percent:.2f}% "
                    "(includes floating P&L)"
                )
                halt = True
        else:
            blocked.append("invalid starting_equity (<= 0); drawdown cannot be computed")
            halt = True
        if closed_trades >= self.max_trades:
            blocked.append(f"trade cap reached: {closed_trades} >= {self.max_trades}")
            halt = True
        if unexplained_blocks > 0:
            blocked.append(f"{unexplained_blocks} unexplained order/broker blocks")
            halt = True
        if kill_switch_trips > 0:
            blocked.append(f"{kill_switch_trips} kill-switch trips")
            halt = True
        if gate_violations > 0:
            blocked.append(f"{gate_violations} gate violations")
            halt = True

        # Mandatory review phase before demo-auto trading.
        reviews_done = int(state.get("review_sessions", 0))
        trades_recorded = int(state.get("trades_recorded", 0))
        reviews_ok = reviews_done >= self.review_sessions
        if not reviews_ok:
            blocked.append(
                f"mandatory review sessions incomplete: {reviews_done}/{self.review_sessions}"
            )
            if trades_recorded > 0 or closed_trades > 0:
                blocked.append("trades/orders present during review-only phase; auto-trading disabled")

        if halt:
            phase, allowed, reason = "halted", False, blocked[0]
        elif not reviews_ok:
            phase, allowed, reason = "review-only", False, blocked[0]
        else:
            phase, allowed, reason = "demo-auto", True, "demo-forward pass criteria satisfied"

        return GateDecision(
            allowed=allowed,
            phase=phase,
            reason=reason,
            blocked_reasons=tuple(blocked),
        )

    def reset(self, *, config: Mapping[str, object]) -> None:
        """Clear counters and re-baseline on a freshly adopted config."""
        fresh = self._fresh_state(time.time(), _digest(config), 0.0)
        self._write_state(fresh)
        self._state = fresh
        self._eval_initialized = False
