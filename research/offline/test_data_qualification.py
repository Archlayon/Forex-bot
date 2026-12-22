import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from .data_qualification import (
        DatasetMetadata,
        QualificationError,
        import_market_csv,
    )
    from .research_engine import DataValidationError
except ImportError:
    from data_qualification import DatasetMetadata, QualificationError, import_market_csv
    from research_engine import DataValidationError


BASE = datetime(2025, 1, 1, tzinfo=timezone.utc)


def metadata(**changes):
    result = {
        "source": "synthetic unit-test fixture",
        "instrument": "EURUSD",
        "timestamp_timezone": "UTC",
        "price_side": "midpoint",
        "cadence_seconds": 60,
        "spread": {
            "method": "column",
            "basis": "synthetic per-bar fixture spread",
            "fixed_value": None,
        },
        "slippage_per_fill": {"value": 0.00001, "basis": "synthetic explicit test assumption"},
        "commission_per_unit_per_side": {
            "value": 0.00001,
            "basis": "synthetic explicit test assumption",
        },
    }
    result.update(changes)
    return result


def csv_text(times=None, rows=None, header="timestamp,open,high,low,close,spread"):
    if rows is None:
        if times is None:
            times = [BASE, BASE + timedelta(minutes=1), BASE + timedelta(minutes=2)]
        rows = [
            f"{timestamp.isoformat()},1.1000,1.1010,1.0990,1.1005,0.0002"
            for timestamp in times
        ]
    return header + "\n" + "\n".join(rows) + "\n"


class ImportQualificationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = Path(self.tempdir.name) / "prices.csv"
        self.path.write_text(csv_text(), encoding="utf-8")

    def test_valid_midpoint_csv_is_qualified_and_hash_is_exact_file_hash(self):
        result = import_market_csv(self.path, metadata())
        expected_hash = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.assertEqual(result.audit.status, "qualified")
        self.assertEqual(result.audit.sha256, expected_hash)
        self.assertEqual(result.audit.bar_count, 3)
        self.assertEqual(len(result.bars), 3)
        self.assertEqual(result.bars[0].spread, 0.0002)
        self.assertEqual(result.audit.cadence_anomalies, ())
        self.assertEqual(result.audit.qualification_reasons, ())

    def test_dst_repeated_hour_uses_instant_to_validate_zone_offset(self):
        times = [
            datetime.fromisoformat("2024-11-03T01:30:00-04:00"),
            datetime.fromisoformat("2024-11-03T01:30:00-05:00"),
        ]
        self.path.write_text(csv_text(times=times), encoding="utf-8")
        result = import_market_csv(
            self.path, metadata(timestamp_timezone="America/New_York", cadence_seconds=3600)
        )
        self.assertEqual(result.audit.status, "qualified")
        invalid = [times[0], datetime.fromisoformat("2024-11-03T02:30:00-04:00")]
        self.path.write_text(csv_text(times=invalid), encoding="utf-8")
        with self.assertRaisesRegex(QualificationError, "offset disagrees"):
            import_market_csv(
                self.path, metadata(timestamp_timezone="America/New_York", cadence_seconds=3600)
            )

    def test_gap_is_importable_but_only_exploratory_and_reported(self):
        self.path.write_text(
            csv_text(times=[BASE, BASE + timedelta(minutes=1), BASE + timedelta(minutes=4)]),
            encoding="utf-8",
        )
        result = import_market_csv(self.path, metadata())
        self.assertEqual(result.audit.status, "exploratory")
        self.assertEqual(len(result.audit.cadence_anomalies), 1)
        anomaly = result.audit.cadence_anomalies[0]
        self.assertEqual(anomaly.kind, "gap")
        self.assertEqual(anomaly.observed_seconds, 180)
        self.assertEqual(anomaly.expected_seconds, 60)

    def test_short_interval_is_reported_as_exploratory(self):
        self.path.write_text(
            csv_text(times=[BASE, BASE + timedelta(seconds=30)]), encoding="utf-8"
        )
        result = import_market_csv(self.path, metadata())
        self.assertEqual(result.audit.status, "exploratory")
        self.assertEqual(result.audit.cadence_anomalies[0].kind, "short_interval")

    def test_one_bar_cannot_establish_cadence(self):
        self.path.write_text(csv_text(times=[BASE]), encoding="utf-8")
        result = import_market_csv(self.path, metadata())
        self.assertEqual(result.audit.status, "exploratory")
        self.assertIn("at least two bars", result.audit.qualification_reasons[0])

    def test_engine_rejects_unordered_duplicate_or_invalid_ohlc(self):
        for timestamps in (
            [BASE + timedelta(minutes=1), BASE],
            [BASE, BASE],
        ):
            with self.subTest(timestamps=timestamps):
                self.path.write_text(csv_text(times=timestamps), encoding="utf-8")
                with self.assertRaises(DataValidationError):
                    import_market_csv(self.path, metadata())

        self.path.write_text(
            csv_text(rows=[
                f"{BASE.isoformat()},1.1,1.0,1.0,1.1,0.0002",
                f"{(BASE + timedelta(minutes=1)).isoformat()},1.1,1.1,1.0,1.1,0.0002",
            ]),
            encoding="utf-8",
        )
        with self.assertRaises(DataValidationError):
            import_market_csv(self.path, metadata())

    def test_naive_non_iso_or_declared_zone_mismatch_rejected(self):
        self.path.write_text(
            "timestamp,open,high,low,close,spread\n"
            "2025-01-01T00:00:00,1.1,1.1,1.1,1.1,0.0002\n",
            encoding="utf-8",
        )
        with self.assertRaises(DataValidationError):
            import_market_csv(self.path, metadata())

        self.path.write_text(
            "timestamp,open,high,low,close,spread\n"
            "2025-01-01 00:00:00+00:00,1.1,1.1,1.1,1.1,0.0002\n",
            encoding="utf-8",
        )
        with self.assertRaises(QualificationError):
            import_market_csv(self.path, metadata())

        self.path.write_text(
            csv_text(times=[datetime(2025, 1, 1, tzinfo=timezone(timedelta(hours=3))),
                            datetime(2025, 1, 1, 0, 1, tzinfo=timezone(timedelta(hours=3)))]),
            encoding="utf-8",
        )
        with self.assertRaises(QualificationError):
            import_market_csv(self.path, metadata())

    def test_bid_ask_and_abbreviated_timezone_are_unsupported(self):
        with self.assertRaisesRegex(QualificationError, "only midpoint"):
            import_market_csv(self.path, metadata(price_side="bid"))
        with self.assertRaisesRegex(QualificationError, "IANA region"):
            import_market_csv(self.path, metadata(timestamp_timezone="EST"))

    def test_cost_and_semantics_metadata_are_mandatory(self):
        incomplete = metadata()
        del incomplete["slippage_per_fill"]
        with self.assertRaisesRegex(QualificationError, "metadata keys must be exact"):
            DatasetMetadata.from_mapping(incomplete)

        unknown_cost = metadata()
        unknown_cost["commission_per_unit_per_side"] = {"value": None, "basis": "unknown"}
        with self.assertRaisesRegex(QualificationError, "finite non-negative"):
            DatasetMetadata.from_mapping(unknown_cost)

        blank_basis = metadata()
        blank_basis["spread"]["basis"] = "  "
        with self.assertRaisesRegex(QualificationError, "non-empty"):
            DatasetMetadata.from_mapping(blank_basis)

        for side in ("bid", "ask", "unknown", ""):
            with self.subTest(side=side), self.assertRaises(QualificationError):
                DatasetMetadata.from_mapping(metadata(price_side=side))

    def test_spread_assumption_must_match_csv_schema(self):
        fixed_metadata = metadata(
            spread={"method": "fixed", "basis": "explicit test value", "fixed_value": 0.0003}
        )
        with self.assertRaisesRegex(QualificationError, "must match CSV"):
            import_market_csv(self.path, fixed_metadata)

        self.path.write_text(
            csv_text(
                header="timestamp,open,high,low,close",
                rows=[
                    f"{BASE.isoformat()},1.1,1.101,1.099,1.1005",
                    f"{(BASE + timedelta(minutes=1)).isoformat()},1.1,1.101,1.099,1.1005",
                ],
            ),
            encoding="utf-8",
        )
        imported = import_market_csv(self.path, fixed_metadata)
        self.assertEqual(imported.audit.status, "qualified")
        self.assertTrue(all(bar.spread == 0.0003 for bar in imported.bars))

    def test_metadata_rejects_invalid_cadence_cost_and_unexpected_keys(self):
        for bad_cadence in (0, -60, 1.5, True):
            with self.subTest(cadence=bad_cadence), self.assertRaises(QualificationError):
                DatasetMetadata.from_mapping(metadata(cadence_seconds=bad_cadence))
        with self.assertRaises(QualificationError):
            DatasetMetadata.from_mapping(metadata(extra="not allowed"))
        with self.assertRaises(QualificationError):
            DatasetMetadata.from_mapping(
                metadata(slippage_per_fill={"value": -1, "basis": "bad"})
            )
        with self.assertRaises(QualificationError):
            DatasetMetadata.from_mapping(
                metadata(slippage_per_fill={"value": 10**5000, "basis": "overflow"})
            )

    def test_direct_dataclass_construction_cannot_bypass_metadata_gates(self):
        forged = DatasetMetadata.from_mapping(metadata())
        object.__setattr__(forged, "price_side", "bid")
        with self.assertRaisesRegex(QualificationError, "only midpoint"):
            import_market_csv(self.path, forged)

    def test_csv_header_requires_engine_column_order(self):
        self.path.write_text(
            "open,timestamp,high,low,close,spread\n1.1,2025-01-01T00:00:00+00:00,1.1,1.1,1.1,0.0002\n",
            encoding="utf-8",
        )
        with self.assertRaises(DataValidationError):
            import_market_csv(self.path, metadata())

    def test_audit_json_is_serializable_and_contains_cost_metadata(self):
        result = import_market_csv(self.path, metadata())
        output = json.loads(json.dumps(result.audit.to_dict()))
        self.assertEqual(output["metadata"]["spread"]["method"], "column")
        self.assertEqual(output["metadata"]["commission_per_unit_per_side"]["value"], 0.00001)
        self.assertEqual(len(output["sha256"]), 64)


if __name__ == "__main__":
    unittest.main()
