"""Fail-closed, offline market CSV qualification and import.

This module validates metadata and the CSV contract used by research_engine;
qualification is a data-integrity label, not evidence of strategy performance or
trading readiness. It performs no network access or simulation.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sys
from dataclasses import asdict, dataclass
from datetime import datetime
from numbers import Real
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:  # Support both package imports and the offline folder's direct test style.
    from .research_engine import Bar, DataValidationError, load_csv
except ImportError:  # pragma: no cover - exercised by direct script invocation
    from research_engine import Bar, DataValidationError, load_csv


class QualificationError(ValueError):
    """Raised when input is malformed or its declared semantics are unsupported."""


def _nonempty_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise QualificationError(f"{name} must be a non-empty string")
    if value != value.strip():
        raise QualificationError(f"{name} must not have surrounding whitespace")
    return value


def _finite_nonnegative(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise QualificationError(f"{name} must be a finite non-negative number")
    try:
        normalized = float(value)
    except (OverflowError, ValueError, TypeError) as exc:
        raise QualificationError(
            f"{name} must be a finite non-negative number"
        ) from exc
    if not math.isfinite(normalized) or normalized < 0:
        raise QualificationError(f"{name} must be a finite non-negative number")
    return normalized


@dataclass(frozen=True)
class CostAssumption:
    value: float
    basis: str

    @classmethod
    def from_mapping(cls, value: Any, name: str) -> "CostAssumption":
        if not isinstance(value, Mapping) or set(value) != {"value", "basis"}:
            raise QualificationError(f"{name} must contain exactly value and basis")
        amount = _finite_nonnegative(value["value"], f"{name}.value")
        basis = _nonempty_text(value["basis"], f"{name}.basis")
        return cls(amount, basis)


@dataclass(frozen=True)
class SpreadAssumption:
    method: str  # "column" (full bid/ask width per bar) or "fixed" (same units)
    basis: str
    fixed_value: float | None = None

    @classmethod
    def from_mapping(cls, value: Any) -> "SpreadAssumption":
        if not isinstance(value, Mapping) or set(value) != {"method", "basis", "fixed_value"}:
            raise QualificationError(
                "spread must contain exactly method, basis, and fixed_value"
            )
        method = value["method"]
        if method not in ("column", "fixed"):
            raise QualificationError("spread.method must be 'column' or 'fixed'")
        basis = _nonempty_text(value["basis"], "spread.basis")
        raw_fixed = value["fixed_value"]
        if method == "column":
            if raw_fixed is not None:
                raise QualificationError("spread.fixed_value must be null for column mode")
            fixed = None
        else:
            if raw_fixed is None:
                raise QualificationError("fixed spread requires an explicit fixed_value")
            fixed = _finite_nonnegative(raw_fixed, "spread.fixed_value")
        return cls(method, basis, fixed)


@dataclass(frozen=True)
class DatasetMetadata:
    source: str
    instrument: str
    timestamp_timezone: str
    price_side: str
    cadence_seconds: int
    spread: SpreadAssumption
    slippage_per_fill: CostAssumption
    commission_per_unit_per_side: CostAssumption

    @classmethod
    def from_mapping(cls, value: Any) -> "DatasetMetadata":
        expected = {
            "source",
            "instrument",
            "timestamp_timezone",
            "price_side",
            "cadence_seconds",
            "spread",
            "slippage_per_fill",
            "commission_per_unit_per_side",
        }
        if not isinstance(value, Mapping) or set(value) != expected:
            missing = sorted(expected - set(value)) if isinstance(value, Mapping) else sorted(expected)
            extra = sorted(set(value) - expected) if isinstance(value, Mapping) else []
            raise QualificationError(
                f"metadata keys must be exact; missing={missing}, extra={extra}"
            )

        source = _nonempty_text(value["source"], "source")
        instrument = _nonempty_text(value["instrument"], "instrument")
        zone_name = _nonempty_text(value["timestamp_timezone"], "timestamp_timezone")
        # Require an unambiguous IANA name, rather than an abbreviation like EST.
        if zone_name != "UTC" and "/" not in zone_name:
            raise QualificationError(
                "timestamp_timezone must be UTC or an IANA region such as America/New_York"
            )
        try:
            ZoneInfo(zone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise QualificationError(f"unknown IANA timestamp_timezone: {zone_name}") from exc
        price_side = value["price_side"]
        if price_side != "midpoint":
            raise QualificationError(
                "unsupported price_side: only midpoint OHLC is supported; bid/ask inputs are not converted"
            )
        cadence = value["cadence_seconds"]
        if isinstance(cadence, bool) or not isinstance(cadence, int) or cadence <= 0:
            raise QualificationError("cadence_seconds must be a positive integer")
        return cls(
            source=source,
            instrument=instrument,
            timestamp_timezone=zone_name,
            price_side=price_side,
            cadence_seconds=cadence,
            spread=SpreadAssumption.from_mapping(value["spread"]),
            slippage_per_fill=CostAssumption.from_mapping(
                value["slippage_per_fill"], "slippage_per_fill"
            ),
            commission_per_unit_per_side=CostAssumption.from_mapping(
                value["commission_per_unit_per_side"],
                "commission_per_unit_per_side",
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "instrument": self.instrument,
            "timestamp_timezone": self.timestamp_timezone,
            "price_side": self.price_side,
            "cadence_seconds": self.cadence_seconds,
            "spread": asdict(self.spread),
            "slippage_per_fill": asdict(self.slippage_per_fill),
            "commission_per_unit_per_side": asdict(
                self.commission_per_unit_per_side
            ),
        }


@dataclass(frozen=True)
class CadenceAnomaly:
    earlier_timestamp: str
    later_timestamp: str
    observed_seconds: float
    expected_seconds: int
    kind: str  # "gap" or "short_interval"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ImportAudit:
    status: str  # "qualified" or "exploratory"
    sha256: str
    csv_path: str
    metadata: dict[str, Any]
    bar_count: int
    first_timestamp: str
    last_timestamp: str
    cadence_anomalies: tuple[CadenceAnomaly, ...]
    qualification_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "sha256": self.sha256,
            "csv_path": self.csv_path,
            "metadata": self.metadata,
            "bar_count": self.bar_count,
            "first_timestamp": self.first_timestamp,
            "last_timestamp": self.last_timestamp,
            "cadence_anomalies": [item.to_dict() for item in self.cadence_anomalies],
            "qualification_reasons": list(self.qualification_reasons),
        }


@dataclass(frozen=True)
class ImportResult:
    audit: ImportAudit
    bars: tuple[Bar, ...]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_and_validate_timestamps(path: Path, metadata: DatasetMetadata) -> tuple[str, ...]:
    zone = ZoneInfo(metadata.timestamp_timezone)
    normalized: list[str] = []
    try:
        with path.open("r", newline="", encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream)
            for line_no, row in enumerate(reader, start=2):
                raw = row.get("timestamp")
                if not isinstance(raw, str) or "T" not in raw:
                    raise QualificationError(
                        f"CSV line {line_no}: timestamp must be ISO-8601 with a T separator"
                    )
                try:
                    timestamp = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
                except ValueError as exc:
                    raise QualificationError(
                        f"CSV line {line_no}: timestamp is not valid ISO-8601"
                    ) from exc
                if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                    raise QualificationError(
                        f"CSV line {line_no}: timestamp must include an explicit UTC offset"
                    )
                # Convert the represented instant into the declared zone first.
                # Applying zone.utcoffset to a datetime carrying a different
                # tzinfo can misclassify the repeated hour at DST transitions.
                expected_offset = timestamp.astimezone(zone).utcoffset()
                if timestamp.utcoffset() != expected_offset:
                    raise QualificationError(
                        f"CSV line {line_no}: timestamp offset disagrees with declared zone {metadata.timestamp_timezone}"
                    )
                normalized.append(timestamp.isoformat())
    except (OSError, UnicodeError, csv.Error) as exc:
        raise QualificationError(f"could not read CSV timestamps: {exc}") from exc
    return tuple(normalized)


def import_market_csv(
    csv_path: str | Path, metadata: DatasetMetadata | Mapping[str, Any]
) -> ImportResult:
    """Validate and import a strict research_engine CSV without running a strategy.

    Cadence gaps/irregular intervals remain inspectable as exploratory data, but
    prevent the stronger "qualified" label. Unsupported semantics and malformed
    bars raise QualificationError/DataValidationError and are never imported.
    """
    metadata_mapping = (
        metadata.to_dict() if isinstance(metadata, DatasetMetadata) else metadata
    )
    # Re-parse even dataclass instances so direct construction cannot bypass gates.
    metadata = DatasetMetadata.from_mapping(metadata_mapping)
    path = Path(csv_path)
    if not path.is_file():
        raise QualificationError(f"CSV path is not a regular file: {path}")
    digest_before = _sha256(path)

    # Match the engine's exact, headed schema and require cost semantics to agree.
    try:
        with path.open("r", newline="", encoding="utf-8-sig") as stream:
            header = next(csv.reader(stream), None)
    except (OSError, UnicodeError, csv.Error) as exc:
        raise QualificationError(f"could not read CSV header: {exc}") from exc
    if header not in (
        ["timestamp", "open", "high", "low", "close"],
        ["timestamp", "open", "high", "low", "close", "spread"],
    ):
        raise DataValidationError(
            "CSV header must be timestamp,open,high,low,close[,spread] in engine order"
        )
    has_spread_column = len(header) == 6
    if has_spread_column != (metadata.spread.method == "column"):
        raise QualificationError(
            "spread metadata method must match CSV: column requires spread column; fixed requires no spread column"
        )

    try:
        bars = load_csv(
            path,
            fixed_spread=(
                metadata.spread.fixed_value if metadata.spread.method == "fixed" else None
            ),
        )
    except (DataValidationError, OSError, UnicodeError) as exc:
        raise DataValidationError(str(exc)) from exc
    timestamp_strings = _read_and_validate_timestamps(path, metadata)
    if len(timestamp_strings) != len(bars):
        raise QualificationError("CSV changed or timestamp/bar row counts disagree")

    anomalies: list[CadenceAnomaly] = []
    expected = metadata.cadence_seconds
    for i in range(1, len(bars)):
        interval = (bars[i].timestamp - bars[i - 1].timestamp).total_seconds()
        if interval != expected:
            anomalies.append(
                CadenceAnomaly(
                    earlier_timestamp=bars[i - 1].timestamp.isoformat(),
                    later_timestamp=bars[i].timestamp.isoformat(),
                    observed_seconds=interval,
                    expected_seconds=expected,
                    kind="gap" if interval > expected else "short_interval",
                )
            )

    digest_after = _sha256(path)
    if digest_before != digest_after:
        raise QualificationError("CSV changed during validation; refusing import")

    reasons: list[str] = []
    if len(bars) < 2:
        reasons.append("at least two bars are required to verify cadence")
    if anomalies:
        reasons.append(
            f"{len(anomalies)} interval(s) do not match declared cadence; review gaps/irregular sampling"
        )
    status = "qualified" if not reasons else "exploratory"
    audit = ImportAudit(
        status=status,
        sha256=digest_after,
        csv_path=str(path.resolve()),
        metadata=metadata.to_dict(),
        bar_count=len(bars),
        first_timestamp=bars[0].timestamp.isoformat(),
        last_timestamp=bars[-1].timestamp.isoformat(),
        cadence_anomalies=tuple(anomalies),
        qualification_reasons=tuple(reasons),
    )
    return ImportResult(audit=audit, bars=bars)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline CSV market-data qualification; no simulation or network access."
    )
    parser.add_argument("csv", help="headed ISO-8601 midpoint OHLC CSV")
    parser.add_argument("metadata_json", help="strict metadata JSON sidecar")
    parser.add_argument("--require-qualified", action="store_true")
    parser.add_argument("--report", help="write audit JSON to this path (stdout otherwise)")
    args = parser.parse_args(argv)
    if args.report:
        report_target = Path(args.report).resolve()
        protected_inputs = {Path(args.csv).resolve(), Path(args.metadata_json).resolve()}
        if report_target in protected_inputs:
            sys.stderr.write(
                json.dumps({"status": "rejected", "error": "report path must not overwrite an input"})
                + "\n"
            )
            return 2
    try:
        with open(args.metadata_json, encoding="utf-8") as stream:
            metadata = DatasetMetadata.from_mapping(json.load(stream))
        result = import_market_csv(args.csv, metadata)
        rendered = json.dumps(result.audit.to_dict(), indent=2, sort_keys=True) + "\n"
        if args.report:
            Path(args.report).write_text(rendered, encoding="utf-8")
        else:
            sys.stdout.write(rendered)
        if args.require_qualified and result.audit.status != "qualified":
            return 3
        return 0
    except (OSError, json.JSONDecodeError, QualificationError, DataValidationError) as exc:
        message = json.dumps({"status": "rejected", "error": str(exc)}, sort_keys=True)
        if args.report:
            Path(args.report).write_text(message + "\n", encoding="utf-8")
        else:
            sys.stderr.write(message + "\n")
        return 2


if __name__ == "__main__":  # pragma: no cover - CLI covered by function-level tests
    raise SystemExit(_main())
