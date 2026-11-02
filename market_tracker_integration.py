"""Read-only connector for LuxAlgo Market Trackers' published CFTC COT data."""

from __future__ import annotations

import importlib
import math
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlparse


TRACKER_DATA_ROOT = (
    "https://raw.githubusercontent.com/LuxAlgo/market-trackers-data/main"
)
COT_DATASET = "cot-reports"
CURRENCY_MARKETS = {
    "EUR": ("EURO FX",),
    "GBP": ("BRITISH POUND",),
    "JPY": ("JAPANESE YEN",),
    "AUD": ("AUSTRALIAN DOLLAR",),
    "CAD": ("CANADIAN DOLLAR",),
    "CHF": ("SWISS FRANC",),
    "NZD": ("NEW ZEALAND DOLLAR",),
    "USD": ("U.S. DOLLAR INDEX", "US DOLLAR INDEX"),
}


class MarketTrackerError(RuntimeError):
    pass


@dataclass(frozen=True)
class CotPositioning:
    report_date: str
    currency: str
    market_name: str
    noncommercial_long: int
    noncommercial_short: int
    net_position: int
    open_interest: int
    net_percent_open_interest: float
    source_url: str


@dataclass(frozen=True)
class MarketTrackerSnapshot:
    generated_at: str
    dataset_rows: int
    stale: bool
    positions: tuple[CotPositioning, ...]


def _tracker_reader() -> Any:
    if getattr(sys, "frozen", False):
        try:
            return importlib.import_module("market_trackers_data")
        except ImportError as error:
            raise MarketTrackerError(
                f"The bundled Market Trackers reader could not be loaded: {error}"
            ) from error
    application_root = Path(__file__).resolve().parent
    package_root = application_root / "market-trackers" / "python"
    if not package_root.is_dir():
        raise MarketTrackerError(
            "LuxAlgo Market Trackers Python reader is unavailable. "
            "Restore the market-trackers checkout next to the app."
        )
    if str(package_root) not in sys.path:
        sys.path.insert(0, str(package_root))
    try:
        return importlib.import_module("market_trackers_data")
    except ImportError as error:
        raise MarketTrackerError(
            f"Could not load the LuxAlgo Market Trackers reader: {error}"
        ) from error


def fetch_currency_positioning() -> MarketTrackerSnapshot:
    reader = _tracker_reader()
    try:
        manifest = reader.load_manifest(TRACKER_DATA_ROOT)
        datasets = manifest.get("datasets")
        dataset_info = datasets.get(COT_DATASET) if isinstance(datasets, dict) else None
        if not isinstance(dataset_info, dict):
            raise MarketTrackerError(
                f"The Market Trackers manifest does not contain {COT_DATASET}."
            )
        export_directory = dataset_info.get("exportDir")
        if not isinstance(export_directory, str) or not export_directory:
            raise MarketTrackerError("The COT dataset export path is missing.")
        dataset_rows = int(dataset_info.get("rows", 0) or 0)
        if dataset_rows == 0:
            return MarketTrackerSnapshot(
                generated_at=str(manifest.get("generatedAt", "Unknown")),
                dataset_rows=0,
                stale=bool(dataset_info.get("stale", True)),
                positions=(),
            )
        latest_url = f"{TRACKER_DATA_ROOT}/{export_directory.strip('/')}/latest.json"
        try:
            rows = reader.load_snapshot(latest_url)
        except HTTPError as error:
            if error.code != 404:
                raise
            rows = reader.load_snapshot(TRACKER_DATA_ROOT, dataset=COT_DATASET)
    except MarketTrackerError:
        raise
    except Exception as error:
        raise MarketTrackerError(f"Could not fetch CFTC positioning data: {error}") from error

    latest_by_currency: dict[str, CotPositioning] = {}
    if not isinstance(rows, list):
        raise MarketTrackerError("The COT latest feed has an invalid shape.")
    for row in rows:
        if not isinstance(row, dict):
            continue
        market_name = row.get("marketName")
        report_date = row.get("reportDate")
        if not isinstance(market_name, str) or not isinstance(report_date, str):
            continue
        try:
            if date.fromisoformat(report_date).isoformat() != report_date:
                continue
        except ValueError:
            continue
        normalized_market = market_name.upper()
        currency = next(
            (
                code
                for code, aliases in CURRENCY_MARKETS.items()
                if any(alias in normalized_market for alias in aliases)
            ),
            None,
        )
        if currency is None:
            continue
        try:
            long = int(row["nonCommercialLong"])
            short = int(row["nonCommercialShort"])
            open_interest = int(row["openInterest"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if min(long, short, open_interest) < 0:
            continue
        provenance = row.get("provenance")
        source_url = (
            provenance.get("sourceUrl")
            if isinstance(provenance, dict)
            else None
        )
        if not isinstance(source_url, str):
            source_url = ""
        source = urlparse(source_url)
        if source.scheme != "https" or source.hostname != "publicreporting.cftc.gov":
            source_url = ""
        net = long - short
        percent = 100 * net / open_interest if open_interest else 0.0
        if not math.isfinite(percent):
            continue
        position = CotPositioning(
            report_date=report_date,
            currency=currency,
            market_name=market_name,
            noncommercial_long=long,
            noncommercial_short=short,
            net_position=net,
            open_interest=open_interest,
            net_percent_open_interest=percent,
            source_url=source_url,
        )
        current = latest_by_currency.get(currency)
        if current is None or report_date > current.report_date:
            latest_by_currency[currency] = position
    positions = list(latest_by_currency.values())
    positions.sort(
        key=lambda item: (
            -int(item.report_date.replace("-", "")),
            item.currency,
        )
    )
    return MarketTrackerSnapshot(
        generated_at=str(manifest.get("generatedAt", "Unknown")),
        dataset_rows=int(dataset_info.get("rows", len(rows)) or 0),
        stale=bool(dataset_info.get("stale", False)),
        positions=tuple(positions),
    )
