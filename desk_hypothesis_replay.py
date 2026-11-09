"""Offline SIGNAL AUDIT for the research detectors.

This is deliberately NOT a performance backtest. It counts how often each
research hypothesis would emit BUY / SELL / WAIT on caller-supplied OHLC bars.
It computes no PnL, no win rate, no Sharpe ratio and no drawdown, applies no
slippage, spread model or execution assumptions, and cannot satisfy the
tick-data backtest or walk-forward validation that the playbook requires.

No market data is invented here. Every price comes from the CSV. Optional
``spread``, ``us10y``, ``event`` and ``multi_year_high`` inputs must be supplied
by the caller; when they are absent the corresponding detectors report missing
inputs and stay WAIT (fail closed).

Outputs are advisory research signals only. Nothing from this module can reach
``_place_order()`` or be selected as a runtime strategy.
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from desk_hypothesis_engine import (
    SIGNAL_BUY,
    SIGNAL_SELL,
    HypothesisContext,
    HypothesisEvent,
    atr_from_bars,
    evaluate_symbol,
    registry_completeness,
)
from desk_strategy_playbook import PLAYBOOK_SYMBOLS, STATUS_RESEARCH_ONLY

REPLAY_DISCLAIMER = (
    "SIGNAL AUDIT ONLY — not a performance backtest. No PnL, no slippage, no "
    "execution model, no tick data and no walk-forward validation. This output "
    "does NOT establish an edge and must not be used to promote a hypothesis."
)

REQUIRED_COLUMNS = ("timestamp", "open", "high", "low", "close")
OPTIONAL_COLUMNS = ("spread", "us10y", "event", "multi_year_high")


@dataclass(frozen=True)
class Bar:
    """Minimal OHLC bar; structurally compatible with the detector engine."""

    timestamp: int
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class ReplayBarData:
    bars: tuple[Bar, ...]
    spreads: tuple[float | None, ...]
    yields: tuple[float | None, ...]
    events: tuple[int, ...]
    multi_year_high: float | None


@dataclass(frozen=True)
class HypothesisAudit:
    hypothesis_id: str
    buy: int
    sell: int
    wait: int
    missing_inputs: int
    top_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReplayReport:
    symbol: str
    bars_loaded: int
    bars_evaluated: int
    timeframe_minutes: int
    broker_offset_hours: float
    audits: tuple[HypothesisAudit, ...]
    validation_stage: str = STATUS_RESEARCH_ONLY

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "bars_loaded": self.bars_loaded,
            "bars_evaluated": self.bars_evaluated,
            "timeframe_minutes": self.timeframe_minutes,
            "broker_offset_hours": self.broker_offset_hours,
            "validation_stage": self.validation_stage,
            "disclaimer": REPLAY_DISCLAIMER,
            "audits": [
                {
                    "hypothesis_id": row.hypothesis_id,
                    "buy": row.buy,
                    "sell": row.sell,
                    "wait": row.wait,
                    "missing_inputs": row.missing_inputs,
                    "top_reasons": list(row.top_reasons),
                }
                for row in self.audits
            ],
        }


def _parse_timestamp(raw: str, row_number: int) -> int:
    value = raw.strip()
    if not value:
        raise ValueError(f"Row {row_number}: empty timestamp.")
    try:
        return int(float(value))
    except ValueError:
        pass
    try:
        text = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp())
    except ValueError as error:
        raise ValueError(
            f"Row {row_number}: timestamp {value!r} is neither epoch seconds nor ISO-8601."
        ) from error


def _parse_float(raw: str | None, row_number: int, column: str) -> float | None:
    if raw is None or not raw.strip():
        return None
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError(
            f"Row {row_number}: {column} value {raw!r} is not numeric."
        ) from error
    if not math.isfinite(value):
        raise ValueError(f"Row {row_number}: {column} must be finite.")
    return value


def load_ohlc_csv(path: str | Path) -> ReplayBarData:
    """Read a caller-owned CSV. Raises on malformed input; never invents data."""
    file_path = Path(path)
    with file_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError("The replay CSV has no header row.")
        columns = {str(name).strip().lower() for name in reader.fieldnames}
        missing = [name for name in REQUIRED_COLUMNS if name not in columns]
        if missing:
            raise ValueError(
                "The replay CSV is missing required column(s): " + ", ".join(missing)
            )
        bars: list[Bar] = []
        spreads: list[float | None] = []
        yields: list[float | None] = []
        events: list[int] = []
        multi_year_high: float | None = None
        for row_number, row in enumerate(reader, start=2):
            normalised = {
                str(key).strip().lower(): (value or "").strip()
                for key, value in row.items()
                if key is not None
            }
            timestamp = _parse_timestamp(normalised.get("timestamp", ""), row_number)
            values = {
                name: _parse_float(normalised.get(name), row_number, name)
                for name in ("open", "high", "low", "close")
            }
            if any(value is None for value in values.values()):
                raise ValueError(f"Row {row_number}: OHLC values must all be present.")
            bar = Bar(
                timestamp=timestamp,
                open=float(values["open"]),
                high=float(values["high"]),
                low=float(values["low"]),
                close=float(values["close"]),
            )
            if bar.high < bar.low or bar.high < bar.open or bar.high < bar.close:
                raise ValueError(f"Row {row_number}: high is below low/open/close.")
            if bar.low > bar.open or bar.low > bar.close:
                raise ValueError(f"Row {row_number}: low is above open/close.")
            bars.append(bar)
            spreads.append(_parse_float(normalised.get("spread"), row_number, "spread"))
            yields.append(_parse_float(normalised.get("us10y"), row_number, "us10y"))
            if normalised.get("event"):
                events.append(timestamp)
            high_value = _parse_float(
                normalised.get("multi_year_high"), row_number, "multi_year_high"
            )
            if high_value is not None:
                multi_year_high = high_value
    if not bars:
        raise ValueError("The replay CSV contains no data rows.")
    timestamps = [bar.timestamp for bar in bars]
    if timestamps != sorted(timestamps):
        raise ValueError("Replay bars must be in ascending timestamp order.")
    return ReplayBarData(
        bars=tuple(bars),
        spreads=tuple(spreads),
        yields=tuple(yields),
        events=tuple(events),
        multi_year_high=multi_year_high,
    )


def replay_symbol(
    symbol: str,
    data: ReplayBarData,
    *,
    timeframe_minutes: int = 5,
    broker_offset_hours: float = 0.0,
    assumed_spread: float | None = None,
    warmup_bars: int = 100,
) -> ReplayReport:
    """Replay every detector for one symbol over the supplied bars."""
    normalised = str(symbol or "").strip().upper()
    if normalised not in PLAYBOOK_SYMBOLS:
        raise ValueError(f"Unknown replay symbol {symbol!r}.")
    if timeframe_minutes < 1:
        raise ValueError("timeframe_minutes must be >= 1.")
    if not math.isfinite(float(broker_offset_hours)):
        raise ValueError("broker_offset_hours must be finite.")
    if assumed_spread is not None and (
        not math.isfinite(assumed_spread) or assumed_spread < 0.0
    ):
        raise ValueError("assumed_spread must be a finite non-negative number.")

    missing, orphan = registry_completeness()
    if missing or orphan:
        raise RuntimeError(
            f"Detector registry is incomplete (missing={missing}, orphan={orphan})."
        )

    start = max(0, min(int(warmup_bars), len(data.bars)))
    counts: dict[str, dict[str, int]] = {}
    reasons: dict[str, dict[str, int]] = {}
    evaluated = 0

    for index in range(start, len(data.bars)):
        window = data.bars[:index + 1]
        current = data.bars[index]
        # A broker-timed bar maps back to UTC by subtracting the broker offset.
        utc_epoch = int(current.timestamp - broker_offset_hours * 3600)
        utc_now = datetime.fromtimestamp(utc_epoch, timezone.utc)
        spread = data.spreads[index]
        if spread is None:
            spread = assumed_spread
        feed = tuple(
            value for value in data.yields[:index + 1] if value is not None
        )
        external = {"US10Y": feed} if feed else {}
        events = tuple(
            HypothesisEvent(timestamp=event)
            for event in data.events
            if event <= current.timestamp
        )
        context = HypothesisContext(
            symbol=normalised,
            bars=window,
            utc_now=utc_now,
            spread=spread,
            atr=atr_from_bars(window),
            external_feeds=external,
            events=events,
            multi_year_high=data.multi_year_high,
            timeframe_minutes=timeframe_minutes,
            broker_offset_hours=broker_offset_hours,
        )
        evaluated += 1
        for signal in evaluate_symbol(context):
            bucket = counts.setdefault(
                signal.hypothesis_id,
                {"buy": 0, "sell": 0, "wait": 0, "missing_inputs": 0},
            )
            if signal.signal == SIGNAL_BUY:
                bucket["buy"] += 1
            elif signal.signal == SIGNAL_SELL:
                bucket["sell"] += 1
            else:
                bucket["wait"] += 1
            if not signal.inputs_ready:
                bucket["missing_inputs"] += 1
            reason_bucket = reasons.setdefault(signal.hypothesis_id, {})
            reason_bucket[signal.reason] = reason_bucket.get(signal.reason, 0) + 1

    audits = []
    for hypothesis_id in sorted(counts):
        bucket = counts[hypothesis_id]
        top = tuple(
            sorted(reasons[hypothesis_id], key=reasons[hypothesis_id].get, reverse=True)[:3]
        )
        audits.append(
            HypothesisAudit(
                hypothesis_id=hypothesis_id,
                buy=bucket["buy"],
                sell=bucket["sell"],
                wait=bucket["wait"],
                missing_inputs=bucket["missing_inputs"],
                top_reasons=top,
            )
        )
    return ReplayReport(
        symbol=normalised,
        bars_loaded=len(data.bars),
        bars_evaluated=evaluated,
        timeframe_minutes=timeframe_minutes,
        broker_offset_hours=float(broker_offset_hours),
        audits=tuple(audits),
    )


def format_replay(report: ReplayReport) -> str:
    lines = [
        "RESEARCH SIGNAL AUDIT — ADVISORY ONLY",
        REPLAY_DISCLAIMER,
        f"Validation stage: {report.validation_stage}",
        f"Symbol: {report.symbol} | bars loaded: {report.bars_loaded} | "
        f"bars evaluated: {report.bars_evaluated} | "
        f"timeframe: M{report.timeframe_minutes} | "
        f"broker UTC offset: {report.broker_offset_hours:+.1f}h",
        "",
        f"{'hypothesis':44} {'BUY':>6} {'SELL':>6} {'WAIT':>7} {'MISSING':>8}",
    ]
    for row in report.audits:
        lines.append(
            f"{row.hypothesis_id:44} {row.buy:6d} {row.sell:6d} "
            f"{row.wait:7d} {row.missing_inputs:8d}"
        )
        for reason in row.top_reasons:
            lines.append(f"    - {reason}")
    lines.append("")
    lines.append(
        "Reminder: a tick-data backtest followed by walk-forward validation and "
        "an explicit human approval is still required before any hypothesis "
        "could ever be promoted. No detector is a runtime strategy id."
    )
    return "\n".join(lines)
