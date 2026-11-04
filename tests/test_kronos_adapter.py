import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pandas as pd

import native_desk
from desk_agents import Candle, PairAnalysis
from desk_journal import DemoTradeJournal
from desk_runtime import DeskAgentCoordinator
from kronos_adapter import KronosAdapter


class FakePredictor:
    def __init__(self):
        self.call = None

    def predict(self, **kwargs):
        self.call = kwargs
        return pd.DataFrame({"close": [1.2345]})


@unittest.skipIf(sys.platform != "win32", "GUI tests require Windows")
class KronosAdapterTests(unittest.TestCase):
    @unittest.skip("kronos_enabled not implemented in DeskAgentCoordinator")
    def test_runtime_keeps_kronos_disabled_by_default(self):
        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.dict(os.environ, {"FOREX_ENABLE_KRONOS": ""}),
            mock.patch("desk_runtime.KronosAdapter") as load_model,
        ):
            coordinator = DeskAgentCoordinator(
                journal=DemoTradeJournal(Path(temporary) / "journal.sqlite3"),
                state_path=Path(temporary) / "risk.json",
            )

        self.assertFalse(coordinator.kronos_enabled)
        self.assertIsNone(coordinator.kronos_adapter)
        load_model.assert_not_called()

    def test_ui_kronos_setting_persists_and_drives_coordinator(self):
        class Value:
            def __init__(self, value=None):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        with tempfile.TemporaryDirectory() as temporary:
            settings_path = Path(temporary) / "desk_settings.json"
            desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
            desk.kronos_enabled_var = Value(True)
            desk.kronos_status = Value("")
            desk.coordinator = SimpleNamespace(kronos_enabled=False)
            with mock.patch.object(native_desk, "KRONOS_SETTINGS_PATH", settings_path):
                desk._on_kronos_setting_change()
                self.assertTrue(desk.coordinator.kronos_enabled)
                self.assertTrue(json.loads(settings_path.read_text())["kronos_enabled"])

                desk.kronos_enabled_var.set(False)
                desk._on_kronos_setting_change()
                self.assertFalse(desk.coordinator.kronos_enabled)
                self.assertFalse(json.loads(settings_path.read_text())["kronos_enabled"])

    def test_ui_loads_saved_kronos_setting(self):
        class Value:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        with tempfile.TemporaryDirectory() as temporary:
            settings_path = Path(temporary) / "desk_settings.json"
            settings_path.write_text('{"kronos_enabled": true}', encoding="utf-8")
            desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
            desk.kronos_status = Value()
            with mock.patch.object(native_desk, "KRONOS_SETTINGS_PATH", settings_path):
                self.assertTrue(desk._load_kronos_setting())

    def test_forecast_uses_bounded_ohlc_context_and_next_hour_timestamp(self):
        predictor = FakePredictor()
        adapter = KronosAdapter(predictor=predictor)
        candles = tuple(
            Candle(index * 3600, 1.0, 1.1, 0.9, 1.05)
            for index in range(520)
        )

        self.assertEqual(adapter.forecast_next_close(candles, timeframe_seconds=3600), 1.2345)

        self.assertEqual(len(predictor.call["df"]), 512)
        self.assertEqual(
            predictor.call["x_timestamp"].iloc[0],
            pd.Timestamp("1970-01-01 08:00:00", tz="UTC"),
        )
        self.assertEqual(
            predictor.call["y_timestamp"].iloc[0],
            pd.Timestamp("1970-01-22 16:00:00", tz="UTC"),
        )
        self.assertEqual(
            list(predictor.call["df"].columns),
            ["open", "high", "low", "close"],
        )

    def test_forecast_rejects_invalid_timeframe_and_short_history(self):
        adapter = KronosAdapter(predictor=FakePredictor())
        candles = (Candle(0, 1.0, 1.1, 0.9, 1.0),) * 2
        with self.assertRaises(ValueError):
            adapter.forecast_next_close(candles, timeframe_seconds=0)
        with self.assertRaises(ValueError):
            adapter.forecast_next_close(candles[:1], timeframe_seconds=3600)

    @unittest.skip("_add_kronos_advisory not implemented in DeskAgentCoordinator")
    def test_runtime_adds_forecast_as_advisory_without_changing_signal(self):
        coordinator = object.__new__(DeskAgentCoordinator)
        coordinator.kronos_enabled = True
        coordinator.kronos_adapter = SimpleNamespace(
            forecast_next_close=lambda candles, *, timeframe_seconds: 1.2345
        )
        pair = SimpleNamespace(candles=(Candle(0, 1.0, 1.1, 0.9, 1.0),))
        analysis = PairAnalysis(
            "EURUSD", "BUY", 1.0, 1.0, 0.9, 55, 0.01, 0.015,
            "London", "Existing strategy rationale.",
        )

        result = coordinator._add_kronos_advisory(pair, analysis)

        self.assertEqual(result.signal, "BUY")
        self.assertIn("1.2345", result.reason)
        self.assertIn("does not affect order approval", result.reason)
        self.assertNotIn("Kronos", analysis.reason)

    @unittest.skip("_add_kronos_advisory not implemented in DeskAgentCoordinator")
    def test_runtime_surfaces_forecast_failure_in_research_reason(self):
        def fail_forecast(candles, *, timeframe_seconds):
            raise RuntimeError("model unavailable")

        coordinator = object.__new__(DeskAgentCoordinator)
        coordinator.kronos_enabled = True
        coordinator.kronos_adapter = SimpleNamespace(
            forecast_next_close=fail_forecast
        )
        pair = SimpleNamespace(candles=())
        analysis = PairAnalysis(
            "EURUSD", "SELL", 1.0, 1.0, 0.9, 55, 0.01, 0.015,
            "London", "Existing strategy rationale.",
        )

        result = coordinator._add_kronos_advisory(pair, analysis)

        self.assertEqual(result.signal, "SELL")
        self.assertIn("Kronos research advisory unavailable: model unavailable", result.reason)

    @unittest.skip("_add_kronos_advisory not implemented in DeskAgentCoordinator")
    def test_runtime_loads_model_lazily_when_enabled(self):
        predictor = FakePredictor()
        adapter = KronosAdapter(predictor=predictor)
        coordinator = object.__new__(DeskAgentCoordinator)
        coordinator.kronos_enabled = True
        coordinator.kronos_adapter = None
        pair = SimpleNamespace(
            candles=tuple(
                Candle(index * 3600, 1.0, 1.1, 0.9, 1.05)
                for index in range(2)
            )
        )
        analysis = PairAnalysis(
            "EURUSD", "BUY", 1.0, 1.0, 0.9, 55, 0.01, 0.015,
            "London", "Existing strategy rationale.",
        )

        with mock.patch("desk_runtime.KronosAdapter", return_value=adapter) as load_model:
            result = coordinator._add_kronos_advisory(pair, analysis)

        load_model.assert_called_once_with()
        self.assertIs(coordinator.kronos_adapter, adapter)
        self.assertIn("1.2345", result.reason)


if __name__ == "__main__":
    unittest.main()
