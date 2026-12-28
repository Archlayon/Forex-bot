# Offline CSV market-data qualification

`data_qualification.py` is a fail-closed, local-only importer for the CSV contract consumed by `research_engine.load_csv`. It validates explicit metadata, input semantics, OHLC bars, timestamp ordering/timezone offsets and cadence; computes a SHA-256 of the exact input bytes; and returns the imported `Bar` objects with an audit report. It does not access a network, broker, MT5, orders, strategy evaluation, parameter search or holdout data.

## Supported input

CSV headers must be exactly one of:

```text
timestamp,open,high,low,close,spread
```

or, when a fixed spread is declared:

```text
timestamp,open,high,low,close
```

Rows must be ordered, have no duplicate timestamps, contain positive finite OHLC midpoint values with consistent high/low geometry, and use ISO-8601 timestamps with a `T` separator and explicit UTC offset (for example `2025-01-02T03:04:00+03:00` or `2025-01-02T00:04:00Z`). Prices and spread use absolute price units; a `spread` column means full bid/ask width, not half-spread. Timestamps must agree in offset with the declared IANA timezone at each timestamp. `UTC` and region names such as `Africa/Kampala` and `America/New_York` are accepted; abbreviations such as `EST` are rejected as ambiguous.

Only midpoint OHLC is supported. Bid-side/ask-side bars, tick data, timezone-naive timestamps, inferred units and alternative headers are rejected rather than converted or guessed. In particular, fixed-EST bid/ask HistData is not supported by this importer; it must not be relabeled midpoint or silently timezone-converted.

## Required metadata JSON

All fields are required, extra fields are rejected. Source and cost `basis` fields are declarations supplied by the caller; the utility does not independently verify their truth.

```json
{
  "source": "Vendor name, export identifier, or local provenance note",
  "instrument": "EURUSD",
  "timestamp_timezone": "UTC",
  "price_side": "midpoint",
  "cadence_seconds": 60,
  "spread": {
    "method": "column",
    "basis": "Vendor-provided full bid/ask width per bar",
    "fixed_value": null
  },
  "slippage_per_fill": {
    "value": 0.00002,
    "basis": "Explicit documented assumption and its source"
  },
  "commission_per_unit_per_side": {
    "value": 0.0,
    "basis": "Explicitly assumed zero; reason/source"
  }
}
```

Use `spread.method: "column"` only with a `spread` CSV column and `fixed_value: null`. Use `spread.method: "fixed"` only without that column, and provide a finite non-negative `fixed_value` in the same absolute price units. The spread `basis` must state its provenance/assumption. Slippage is per fill in price units; commission is per unit, per side, in the engine's accounting units. These values are explicit research assumptions, not broker-calibrated costs. Known zero values are accepted as declared assumptions, but must not be mistaken for realistic deployable costs.

## Qualification meanings

- **`qualified`** means the input meets this utility's narrow data-integrity checks: explicit supported semantics/cost assumptions, valid engine-compatible bars, at least two observations, and every observed UTC interval equals the declared cadence.
- **`exploratory`** means the CSV and metadata are importable, but cadence cannot be demonstrated (one bar) or one or more intervals differ from the declared cadence. Every long interval is reported as a `gap`; shorter intervals are reported separately. The tool does not infer weekend/session closures or fill missing bars. Review these before any later use.
- **Rejected** inputs (raised `QualificationError` or `DataValidationError`) include missing/unknown metadata, unsupported price-side/timezone semantics, schema/cost-mode mismatch, invalid timestamps, ordering or OHLC failures. Rejected data is not returned as bars.

The status does **not** certify vendor provenance, instrument identity, timezone intent where distinct zones share the same offset, price correctness, completeness outside the observed intervals, cost realism, suitability for a strategy, or trading readiness. It sets no minimum history length beyond two rows and does not establish a holdout or deployability. The SHA-256 identifies the bytes audited; retain the audit report with the source file and metadata.

## Python use

```python
from data_qualification import DatasetMetadata, import_market_csv

metadata = DatasetMetadata.from_mapping(metadata_dict)
result = import_market_csv("prices.csv", metadata)
print(result.audit.to_dict())
# result.bars contains validated research_engine.Bar instances.
# Do not proceed on status == "exploratory" without reviewing the report.
```

## Command line

From `research/offline`:

```sh
python data_qualification.py prices.csv metadata.json --report audit.json
python data_qualification.py prices.csv metadata.json --require-qualified
```

The default command emits the audit JSON to stdout. `--report` writes it to the requested path. `--require-qualified` exits with status 3 when the import is exploratory; malformed/unsupported input exits with status 2 and emits a rejection. The tool never modifies the CSV or metadata file intentionally.
