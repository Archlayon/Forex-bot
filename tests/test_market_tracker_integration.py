import unittest
from types import SimpleNamespace
from unittest.mock import patch

import market_tracker_integration as integration


def cot_row(report_date, market_name, long, short):
    return {
        "reportDate": report_date,
        "marketName": market_name,
        "nonCommercialLong": long,
        "nonCommercialShort": short,
        "openInterest": 1000,
        "provenance": {
            "sourceUrl": "https://publicreporting.cftc.gov/resource/example"
        },
    }


class MarketTrackerIntegrationTests(unittest.TestCase):
    def test_reads_latest_currency_positioning_and_keeps_newest_per_currency(self):
        manifest = {
            "generatedAt": "2026-09-07T15:00:00Z",
            "datasets": {
                "cot-reports": {
                    "exportDir": "cot/legacy-futures",
                    "rows": 500,
                    "stale": False,
                }
            },
        }
        rows = [
            cot_row(
                "2026-09-01",
                "EURO FX - CHICAGO MERCANTILE EXCHANGE",
                650,
                400,
            ),
            cot_row(
                "2026-09-08",
                "EURO FX - CHICAGO MERCANTILE EXCHANGE",
                700,
                350,
            ),
            cot_row(
                "2026-09-08",
                "BRITISH POUND STERLING - CHICAGO MERCANTILE EXCHANGE",
                450,
                500,
            ),
        ]
        reader = SimpleNamespace(
            load_manifest=lambda root: manifest,
            load_snapshot=lambda url: rows,
        )

        with patch.object(integration, "_tracker_reader", return_value=reader):
            snapshot = integration.fetch_currency_positioning()

        self.assertEqual(snapshot.dataset_rows, 500)
        self.assertFalse(snapshot.stale)
        self.assertEqual(
            [(row.currency, row.report_date) for row in snapshot.positions],
            [("EUR", "2026-09-08"), ("GBP", "2026-09-08")],
        )
        self.assertEqual(snapshot.positions[0].net_position, 350)
        self.assertEqual(snapshot.positions[0].net_percent_open_interest, 35)
        self.assertEqual(
            snapshot.positions[0].source_url,
            "https://publicreporting.cftc.gov/resource/example",
        )

    def test_empty_publisher_dataset_returns_empty_status_without_fetching_latest(self):
        reader = SimpleNamespace(
            load_manifest=lambda root: {
                "generatedAt": "2026-09-07T15:00:00Z",
                "datasets": {
                    "cot-reports": {
                        "exportDir": "cot/legacy-futures",
                        "rows": 0,
                        "stale": True,
                    }
                },
            },
            load_snapshot=lambda _url: self.fail("Empty dataset must not fetch a missing delta."),
        )

        with patch.object(integration, "_tracker_reader", return_value=reader):
            snapshot = integration.fetch_currency_positioning()

        self.assertEqual(snapshot.positions, ())
        self.assertEqual(snapshot.dataset_rows, 0)
        self.assertTrue(snapshot.stale)

    def test_invalid_row_counts_are_skipped_not_zero_filled(self):
        reader = SimpleNamespace(
            load_manifest=lambda _root: {
                "datasets": {
                    "cot-reports": {
                        "exportDir": "cot/legacy-futures",
                        "rows": 1,
                        "stale": False,
                    }
                }
            },
            load_snapshot=lambda _url: [
                cot_row(
                    "2026-09-08",
                    "EURO FX - CHICAGO MERCANTILE EXCHANGE",
                    "not-a-number",
                    300,
                )
            ],
        )

        with patch.object(integration, "_tracker_reader", return_value=reader):
            snapshot = integration.fetch_currency_positioning()

        self.assertEqual(snapshot.positions, ())


if __name__ == "__main__":
    unittest.main()
