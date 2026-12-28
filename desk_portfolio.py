"""Portfolio-level risk optimization module.

Extends per-pair risk management (desk_risk.py RiskGuard) with portfolio-wide
metrics: correlation-aware position sizing, Value-at-Risk, expected shortfall,
drawdown analysis, Sharpe/Sortino ratios, and Kelly-fraction guidance.

Pure stdlib only (math, statistics, dataclasses, typing, logging).
"""
from __future__ import annotations

import logging
import math
import statistics
from dataclasses import dataclass
from typing import Sequence

__all__ = [
    "PositionInfo",
    "PortfolioSnapshot",
    "PortfolioRiskMetrics",
    "PositionSizingResult",
    "compute_correlation_matrix",
    "kelly_fraction",
    "historical_var",
    "historical_cvar",
    "max_drawdown",
    "sharpe_ratio",
    "sortino_ratio",
    "analyze_portfolio",
    "optimize_position_size",
]

_logger = logging.getLogger(__name__)

# ── Minimum data thresholds ─────────────────────────────────────────────────
_MIN_RETURNS_FOR_RATIOS = 30  # Sharpe/Sortino need a meaningful sample
_MIN_RETURNS_FOR_VAR = 20     # VaR/CVaR need a reasonable tail sample

# ── Risk scaling thresholds ─────────────────────────────────────────────────
_VAR_HIGH_THRESHOLD = 0.03    # Portfolio VaR > 3% of equity → high risk
_DRAWDOWN_DEEP_THRESHOLD = 0.10  # 10% drawdown → deep, reduce sizing
_TRADING_DAYS = 252           # Daily-return annualization factor


# ════════════════════════════════════════════════════════════════════════════
# Data containers
# ════════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class PositionInfo:
    """Lightweight representation of an open position for portfolio analysis."""

    symbol: str
    side: str  # "BUY" or "SELL"
    volume: float
    entry_price: float
    current_price: float
    stop_loss: float | None
    take_profit: float | None


@dataclass(frozen=True)
class PortfolioSnapshot:
    """Point-in-time snapshot of the account and open positions."""

    equity: float
    free_margin: float
    open_positions: tuple[PositionInfo, ...]
    recent_returns: tuple[float, ...]  # daily returns as decimals


@dataclass(frozen=True)
class PortfolioRiskMetrics:
    """Aggregated risk metrics for the whole portfolio."""

    var_95: float  # 95% Value at Risk in account currency
    cvar_95: float  # Conditional VaR (expected shortfall)
    max_drawdown: float
    sharpe_ratio: float | None
    sortino_ratio: float | None
    correlation_matrix: dict[str, dict[str, float]]
    kelly_fractions: dict[str, float]  # per symbol
    recommended_risk_percent: float
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class PositionSizingResult:
    """Per-symbol sizing recommendation after portfolio-level adjustments."""

    symbol: str
    base_risk_percent: float
    adjusted_risk_percent: float
    kelly_fraction: float
    correlation_penalty: float
    portfolio_var_contribution: float
    reasons: tuple[str, ...]


# ════════════════════════════════════════════════════════════════════════════
# Statistical primitives
# ════════════════════════════════════════════════════════════════════════════

def _mean(values: Sequence[float]) -> float:
    """Return arithmetic mean, or 0.0 for empty input."""
    return sum(values) / len(values) if values else 0.0


def _std(values: Sequence[float]) -> float:
    """Return population standard deviation, or 0.0 for empty/single input."""
    if len(values) < 2:
        return 0.0
    return statistics.pstdev(values)


def compute_correlation_matrix(
    returns_by_symbol: dict[str, Sequence[float]],
) -> dict[str, dict[str, float]]:
    """Build a symmetric Pearson correlation matrix across symbols.

    Each entry ``matrix[a][b]`` is the Pearson correlation coefficient between
    the return series of *a* and *b*, clamped to [-1, 1]. Symbols with
    insufficient overlapping data yield a correlation of 0.0.

    Args:
        returns_by_symbol: mapping of symbol → sequence of daily returns.
            Series of unequal length are aligned on their trailing overlap.

    Returns:
        Symmetric dict-of-dicts where ``matrix[sym][sym] == 1.0`` and missing
        symbols are represented by 0.0.
    """
    symbols = list(returns_by_symbol.keys())
    # Truncate each series to the common trailing length for pairwise alignment.
    series: dict[str, list[float]] = {}
    for sym in symbols:
        raw = returns_by_symbol[sym]
        series[sym] = [float(r) for r in raw if math.isfinite(float(r))]

    matrix: dict[str, dict[str, float]] = {}
    for sym_a in symbols:
        matrix[sym_a] = {}
        for sym_b in symbols:
            if sym_a == sym_b:
                matrix[sym_a][sym_b] = 1.0
                continue
            # Align on the trailing overlap of the two series.
            len_a = len(series[sym_a])
            len_b = len(series[sym_b])
            n = min(len_a, len_b)
            if n < 2:
                matrix[sym_a][sym_b] = 0.0
                continue
            a = series[sym_a][-n:]
            b = series[sym_b][-n:]
            mean_a = _mean(a)
            mean_b = _mean(b)
            cov = sum((a[i] - mean_a) * (b[i] - mean_b) for i in range(n)) / n
            std_a = _std(a)
            std_b = _std(b)
            if std_a == 0.0 or std_b == 0.0:
                matrix[sym_a][sym_b] = 0.0
            else:
                corr = cov / (std_a * std_b)
                # Clamp to [-1, 1] to guard against floating-point drift.
                matrix[sym_a][sym_b] = max(-1.0, min(1.0, corr))
    return matrix


def kelly_fraction(
    win_rate: float,
    avg_win_r: float,
    avg_loss_r: float,
) -> float:
    """Compute the Kelly criterion fraction, capped at quarter-Kelly.

    The full Kelly fraction is::

        f* = (b * p - q) / b

    where ``b = avg_win / avg_loss`` (the odds ratio), ``p = win_rate``, and
    ``q = 1 - p``.

    .. note::
        **Quarter-Kelly safety cap.**  Full Kelly is theoretically optimal for
        long-run growth but is notoriously aggressive in practice — it produces
        large drawdowns and is highly sensitive to parameter estimation error.
        We cap the output at **25% of the computed Kelly fraction** (commonly
        called "quarter-Kelly"), which dramatically reduces volatility of
        returns while retaining most of the growth advantage.  The result is
        further clamped to ``[0, 0.25]`` so we never recommend risking more
        than 25% of equity on a single position and never recommend a negative
        (short) fraction.

    Args:
        win_rate: fraction of winning trades, in [0, 1].
        avg_win_r: average return on a winning trade (positive decimal).
        avg_loss_r: average return on a losing trade (positive decimal,
            i.e. the magnitude of the average loss).

    Returns:
        Quarter-Kelly fraction clamped to [0, 0.25], or 0.0 if inputs are
        degenerate (avg_loss_r == 0, win_rate out of range, etc.).
    """
    if avg_loss_r == 0.0:
        # Cannot compute odds ratio b without a loss magnitude.
        return 0.0
    if not (0.0 <= win_rate <= 1.0):
        return 0.0
    if avg_win_r <= 0.0:
        return 0.0

    b = avg_win_r / avg_loss_r
    p = win_rate
    q = 1.0 - p
    full_kelly = (b * p - q) / b
    if full_kelly <= 0.0:
        # No edge — don't bet.
        return 0.0
    # Quarter-Kelly cap for safety (see docstring).
    quarter = full_kelly * 0.25
    return max(0.0, min(0.25, quarter))


def historical_var(
    returns: Sequence[float],
    confidence: float = 0.95,
) -> float:
    """Historical (non-parametric) Value at Risk.

    Sorts the return series and takes the ``(1 - confidence)`` percentile as
    the VaR.  The returned value is a **loss expressed as a positive number**
    (e.g. 0.02 means a 2% daily loss at the 95% confidence level).

    Returns 0.0 when there are fewer than ``_MIN_RETURNS_FOR_VAR`` (20) data
    points — insufficient data for a reliable tail estimate.
    """
    clean = [float(r) for r in returns if math.isfinite(float(r))]
    if len(clean) < _MIN_RETURNS_FOR_VAR:
        return 0.0
    clean.sort()
    # Index for the (1-confidence) percentile.
    index = int((1.0 - confidence) * len(clean))
    if index < 0:
        index = 0
    var = clean[index]
    # VaR is the magnitude of the loss; return as a positive number.
    return abs(var) if var < 0 else var


def historical_cvar(
    returns: Sequence[float],
    confidence: float = 0.95,
) -> float:
    """Conditional VaR (Expected Shortfall) — average loss beyond the VaR.

    Computes the mean of all returns at or below the VaR threshold.  Like
    :func:`historical_var`, the result is a positive number representing the
    average loss magnitude.

    Returns 0.0 when there are fewer than ``_MIN_RETURNS_FOR_VAR`` (20) data
    points.
    """
    clean = [float(r) for r in returns if math.isfinite(float(r))]
    if len(clean) < _MIN_RETURNS_FOR_VAR:
        return 0.0
    clean.sort()
    index = int((1.0 - confidence) * len(clean))
    if index < 0:
        index = 0
    tail = clean[: index + 1]
    if not tail:
        return 0.0
    avg = _mean(tail)
    return abs(avg) if avg < 0 else avg


def max_drawdown(equity_curve: Sequence[float]) -> float:
    """Compute the maximum drawdown of an equity curve.

    Args:
        equity_curve: sequence of equity values in chronological order.

    Returns:
        Maximum drawdown as a positive decimal (e.g. 0.15 = 15% peak-to-trough
        decline).  Returns 0.0 for empty or non-decreasing curves.
    """
    clean = [float(v) for v in equity_curve if math.isfinite(float(v))]
    if len(clean) < 2:
        return 0.0
    peak = clean[0]
    max_dd = 0.0
    for value in clean:
        if value > peak:
            peak = value
        if peak > 0:
            dd = (peak - value) / peak
            if dd > max_dd:
                max_dd = dd
    return max_dd


def sharpe_ratio(
    returns: Sequence[float],
    risk_free: float = 0.0,
) -> float | None:
    """Annualized Sharpe ratio assuming daily returns.

    .. math::
        S = \\frac{\\bar{r} - r_f}{\\sigma} \\sqrt{252}

    Returns ``None`` when there are fewer than ``_MIN_RETURNS_FOR_RATIOS`` (30)
    data points or when the standard deviation is zero.
    """
    clean = [float(r) for r in returns if math.isfinite(float(r))]
    if len(clean) < _MIN_RETURNS_FOR_RATIOS:
        return None
    excess = [r - risk_free for r in clean]
    std = _std(excess)
    if std == 0.0:
        return None
    daily_sharpe = _mean(excess) / std
    return daily_sharpe * math.sqrt(_TRADING_DAYS)


def sortino_ratio(
    returns: Sequence[float],
    risk_free: float = 0.0,
) -> float | None:
    """Annualized Sortino ratio using downside deviation only.

    Downside deviation considers only returns below ``risk_free`` (the target
    / minimum acceptable return), penalizing harmful volatility rather than all
    volatility.

    Returns ``None`` when there are fewer than ``_MIN_RETURNS_FOR_RATIOS`` (30)
    data points or when the downside deviation is zero.
    """
    clean = [float(r) for r in returns if math.isfinite(float(r))]
    if len(clean) < _MIN_RETURNS_FOR_RATIOS:
        return None
    excess = [r - risk_free for r in clean]
    downside = [min(0.0, e) for e in excess]
    # Downside deviation (population) over all observations.
    if len(downside) < 2:
        return None
    downside_var = sum(d * d for d in downside) / len(downside)
    downside_std = math.sqrt(downside_var)
    if downside_std == 0.0:
        return None
    daily_sortino = _mean(excess) / downside_std
    return daily_sortino * math.sqrt(_TRADING_DAYS)


# ════════════════════════════════════════════════════════════════════════════
# Portfolio analysis
# ════════════════════════════════════════════════════════════════════════════

def analyze_portfolio(snapshot: PortfolioSnapshot) -> PortfolioRiskMetrics:
    """Compute a full set of portfolio risk metrics from a snapshot.

    This aggregates VaR, CVaR, max drawdown, Sharpe and Sortino ratios from
    the snapshot's recent daily returns, and produces a recommended risk
    percent that is reduced when portfolio risk is elevated.

    Args:
        snapshot: current equity, free margin, open positions, and recent
            daily returns.

    Returns:
        A :class:`PortfolioRiskMetrics` with all fields populated.  Ratio
        fields are ``None`` when data is insufficient.
    """
    returns = snapshot.recent_returns
    reasons: list[str] = []

    # ── VaR / CVaR (as fraction of equity) ──
    var_frac = historical_var(returns, confidence=0.95)
    cvar_frac = historical_cvar(returns, confidence=0.95)

    # Convert to account currency.
    equity = snapshot.equity if snapshot.equity > 0 else 0.0
    var_95 = var_frac * equity
    cvar_95 = cvar_frac * equity

    if len([r for r in returns if math.isfinite(r)]) < _MIN_RETURNS_FOR_VAR:
        reasons.append(
            f"VaR=0.0: fewer than {_MIN_RETURNS_FOR_VAR} return data points "
            f"(got {len(returns)})."
        )

    # ── Max drawdown from the equity-implied curve ──
    # We approximate the equity curve from returns when a direct curve is not
    # available, starting at 1.0 and compounding.
    clean_returns = [r for r in returns if math.isfinite(r)]
    if clean_returns:
        equity_curve: list[float] = [1.0]
        for r in clean_returns:
            equity_curve.append(equity_curve[-1] * (1.0 + r))
        mdd = max_drawdown(equity_curve)
    else:
        mdd = 0.0

    # ── Sharpe / Sortino ──
    sr = sharpe_ratio(returns)
    sor = sortino_ratio(returns)
    if sr is None:
        reasons.append(
            f"Sharpe/Sortino=None: fewer than {_MIN_RETURNS_FOR_RATIOS} "
            f"return data points (got {len(clean_returns)})."
        )

    # ── Correlation matrix (empty — no per-symbol returns here) ──
    # The snapshot only carries portfolio-level returns, so the correlation
    # matrix is empty here.  Callers with per-symbol returns should use
    # compute_correlation_matrix separately.
    correlation_matrix: dict[str, dict[str, float]] = {}

    # ── Kelly fractions per open position symbol ──
    # Without per-symbol trade history in the snapshot, Kelly fractions cannot
    # be computed here; they are populated by optimize_position_size.
    kelly_fractions: dict[str, float] = {}

    # ── Recommended portfolio risk percent ──
    recommended = 1.0  # start at the bot's default 1% per-trade model
    if var_frac > _VAR_HIGH_THRESHOLD:
        reduction = min(recommended * 0.5, recommended * var_frac / _VAR_HIGH_THRESHOLD * 0.5)
        recommended -= reduction
        reasons.append(
            f"Portfolio VaR {var_frac:.2%} exceeds {_VAR_HIGH_THRESHOLD:.0%} "
            f"threshold; reducing recommended risk."
        )
    if mdd > _DRAWDOWN_DEEP_THRESHOLD:
        reduction = min(recommended * 0.5, recommended * mdd / _DRAWDOWN_DEEP_THRESHOLD * 0.3)
        recommended -= reduction
        reasons.append(
            f"Max drawdown {mdd:.2%} exceeds {_DRAWDOWN_DEEP_THRESHOLD:.0%} "
            f"threshold; reducing recommended risk."
        )
    if len(snapshot.open_positions) >= 3:
        reasons.append(
            f"{len(snapshot.open_positions)} open positions; portfolio "
            f"concentration risk is elevated."
        )

    # Clamp to a sensible range.
    recommended = max(0.25, min(recommended, 1.0))

    if not reasons:
        reasons.append("Portfolio risk within normal parameters.")

    return PortfolioRiskMetrics(
        var_95=round(var_95, 2),
        cvar_95=round(cvar_95, 2),
        max_drawdown=round(mdd, 6),
        sharpe_ratio=round(sr, 4) if sr is not None else None,
        sortino_ratio=round(sor, 4) if sor is not None else None,
        correlation_matrix=correlation_matrix,
        kelly_fractions=kelly_fractions,
        recommended_risk_percent=round(recommended, 4),
        reasons=tuple(reasons),
    )


# ════════════════════════════════════════════════════════════════════════════
# Position sizing optimization
# ════════════════════════════════════════════════════════════════════════════

def optimize_position_size(
    symbol: str,
    base_risk_percent: float,
    portfolio: PortfolioSnapshot,
    symbol_correlations: dict[str, dict[str, float]] | None = None,
    recent_symbol_win_rate: float | None = None,
    recent_symbol_avg_win_r: float | None = None,
    recent_symbol_avg_loss_r: float | None = None,
    max_risk_percent: float = 1.0,
) -> PositionSizingResult:
    """Optimize position size for a new entry, accounting for portfolio risk.

    Starts from ``base_risk_percent`` and applies downward-only adjustments:

    1. **Portfolio VaR penalty** — if portfolio VaR exceeds 3% of equity,
       risk is scaled down proportionally.
    2. **Correlation penalty** — if the new symbol is highly correlated with
       an already-open position, risk is reduced proportionally to the
       correlation coefficient.
    3. **Drawdown penalty** — if the portfolio is in a deep drawdown (> 10%),
       risk is reduced further.
    4. **Kelly guidance** — if Kelly statistics are provided and the Kelly
       fraction suggests a smaller size, risk is capped at the Kelly-implied
       level.

    Risk is **never** increased above ``base_risk_percent`` or
    ``max_risk_percent``.

    Args:
        symbol: the pair about to be traded (e.g. ``"EURUSD"``).
        base_risk_percent: the default per-trade risk percentage (e.g. 1.0).
        portfolio: current portfolio snapshot.
        symbol_correlations: optional pre-computed correlation matrix
            (``matrix[symbol][other]``).  When ``None``, the correlation
            penalty is skipped.
        recent_symbol_win_rate: optional recent win rate for *symbol*.
        recent_symbol_avg_win_r: optional average win return for *symbol*.
        recent_symbol_avg_loss_r: optional average loss return for *symbol*.
        max_risk_percent: hard ceiling on risk percentage.

    Returns:
        A :class:`PositionSizingResult` with the adjusted risk and the reasons
        for each adjustment.
    """
    reasons: list[str] = []
    adjusted = base_risk_percent

    # ── Kelly fraction ──
    kelly_f = 0.0
    if (
        recent_symbol_win_rate is not None
        and recent_symbol_avg_win_r is not None
        and recent_symbol_avg_loss_r is not None
    ):
        kelly_f = kelly_fraction(
            recent_symbol_win_rate,
            recent_symbol_avg_win_r,
            recent_symbol_avg_loss_r,
        )
        if kelly_f > 0.0:
            # Convert Kelly fraction (0..0.25) to a risk-percent equivalent.
            # Kelly fraction of 0.25 → 1% risk is the max; scale linearly.
            kelly_risk_percent = kelly_f * 4.0  # 0.25 → 1.0%
            if kelly_risk_percent < adjusted:
                reduction = adjusted - kelly_risk_percent
                adjusted = kelly_risk_percent
                reasons.append(
                    f"Kelly fraction {kelly_f:.4f} suggests risk "
                    f"{kelly_risk_percent:.2f}% (reduced by {reduction:.2f}%)."
                )
            else:
                reasons.append(
                    f"Kelly fraction {kelly_f:.4f} is consistent with base risk."
                )
        else:
            reasons.append(
                "Kelly fraction is 0.0 (no edge detected or degenerate inputs)."
            )
    else:
        reasons.append("Kelly statistics not provided; skipping Kelly sizing.")

    # ── Portfolio VaR penalty ──
    returns = portfolio.recent_returns
    var_frac = historical_var(returns, confidence=0.95)
    var_contribution = var_frac  # fraction of equity at risk
    if var_frac > _VAR_HIGH_THRESHOLD:
        # Scale down proportionally: at 3% VaR → no extra penalty; at 6% → halve.
        scale = max(0.25, 1.0 - (var_frac - _VAR_HIGH_THRESHOLD) / _VAR_HIGH_THRESHOLD * 0.5)
        new_adjusted = adjusted * scale
        reasons.append(
            f"Portfolio VaR {var_frac:.2%} > {_VAR_HIGH_THRESHOLD:.0%}; "
            f"scaling risk by {scale:.2f} (was {adjusted:.2f}%, "
            f"now {new_adjusted:.2f}%)."
        )
        adjusted = new_adjusted
    elif len([r for r in returns if math.isfinite(r)]) < _MIN_RETURNS_FOR_VAR:
        reasons.append(
            f"VaR not computed: fewer than {_MIN_RETURNS_FOR_VAR} data points."
        )

    # ── Correlation penalty ──
    correlation_penalty = 0.0
    if symbol_correlations and symbol in symbol_correlations:
        open_symbols = {p.symbol for p in portfolio.open_positions}
        row = symbol_correlations[symbol]
        # Take the max absolute correlation with any open position (excluding self).
        max_corr = 0.0
        for open_sym in open_symbols:
            if open_sym == symbol:
                continue
            corr = abs(row.get(open_sym, 0.0))
            if corr > max_corr:
                max_corr = corr
        if max_corr > 0.0:
            # Penalty proportional to correlation: corr=1.0 → 50% reduction.
            correlation_penalty = max_corr * 0.5
            reduction = adjusted * correlation_penalty
            new_adjusted = adjusted - reduction
            reasons.append(
                f"Max correlation {max_corr:.2f} with open positions "
                f"({', '.join(sorted(open_symbols & set(row.keys())))}); "
                f"penalty {correlation_penalty:.2f} reduces risk by "
                f"{reduction:.2f}% to {new_adjusted:.2f}%."
            )
            adjusted = new_adjusted
    else:
        reasons.append("No correlation matrix provided; skipping correlation penalty.")

    # ── Drawdown penalty ──
    clean_returns = [r for r in returns if math.isfinite(r)]
    if clean_returns:
        equity_curve = [1.0]
        for r in clean_returns:
            equity_curve.append(equity_curve[-1] * (1.0 + r))
        mdd = max_drawdown(equity_curve)
        if mdd > _DRAWDOWN_DEEP_THRESHOLD:
            # Scale: at 10% DD → small cut; at 20% DD → 30% cut.
            dd_scale = min(0.3, mdd / _DRAWDOWN_DEEP_THRESHOLD * 0.3)
            new_adjusted = adjusted * (1.0 - dd_scale)
            reasons.append(
                f"Portfolio drawdown {mdd:.2%} > {_DRAWDOWN_DEEP_THRESHOLD:.0%}; "
                f"reducing risk by {dd_scale:.0%} to {new_adjusted:.2f}%."
            )
            adjusted = new_adjusted

    # ── Clamp to [0, min(base, max)] — never increase above base or max ──
    ceiling = min(base_risk_percent, max_risk_percent)
    if adjusted > ceiling:
        adjusted = ceiling
    if adjusted < 0.0:
        adjusted = 0.0

    if not reasons:
        reasons.append("No portfolio-level adjustments applied.")

    return PositionSizingResult(
        symbol=symbol,
        base_risk_percent=base_risk_percent,
        adjusted_risk_percent=round(adjusted, 4),
        kelly_fraction=round(kelly_f, 6),
        correlation_penalty=round(correlation_penalty, 4),
        portfolio_var_contribution=round(var_contribution, 6),
        reasons=tuple(reasons),
    )
