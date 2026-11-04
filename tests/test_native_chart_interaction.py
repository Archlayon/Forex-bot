import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from desk_agents import Candle
from native_desk import NativeDesk


class ChartCanvas:
    def __init__(self, width=1000):
        self.width = width
        self.operations = []

    def winfo_width(self):
        return self.width

    def winfo_height(self):
        return 300

    def delete(self, *_args):
        self.operations.clear()

    def create_line(self, *args, **kwargs):
        self.operations.append(("line", args, kwargs))

    def create_rectangle(self, *args, **kwargs):
        self.operations.append(("rectangle", args, kwargs))

    def create_text(self, *args, **kwargs):
        self.operations.append(("text", args, kwargs))


@unittest.skipIf(sys.platform != "win32", "GUI tests require Windows")
class NativeChartInteractionTests(unittest.TestCase):
    def make_desk(self, *, count=65, offset=0, total=300):
        desk = NativeDesk.__new__(NativeDesk)
        desk.chart = ChartCanvas()
        desk.chart_candles = tuple(range(total))
        desk.chart_visible_bars = count
        desk.chart_offset = offset
        desk.chart_cursor = None
        desk.chart_drag_start = None
        desk._draw_chart = mock.Mock()
        return desk

    def test_zoom_keeps_the_bar_under_the_pointer_near_its_position(self):
        desk = self.make_desk()
        old_count = desk.chart_visible_bars
        old_start = len(desk.chart_candles) - old_count
        fraction = 0.3
        x = round(10 + fraction * (desk.chart.winfo_width() - 68))
        old_anchor = old_start + fraction * old_count

        desk._change_chart_zoom(0.8, x)

        new_start = len(desk.chart_candles) - desk.chart_offset - desk.chart_visible_bars
        new_fraction = (old_anchor - new_start) / desk.chart_visible_bars
        self.assertEqual(desk.chart_visible_bars, 52)
        self.assertAlmostEqual(new_fraction, fraction, delta=0.02)
        desk._draw_chart.assert_called_once()

    def test_mouse_wheel_zooms_in_and_returns_break(self):
        desk = self.make_desk()

        result = desk._on_chart_wheel(SimpleNamespace(delta=120, x=400))

        self.assertEqual(result, "break")
        self.assertLess(desk.chart_visible_bars, 65)

    def test_drag_pans_to_older_bars_and_clamps_to_available_history(self):
        desk = self.make_desk(count=50, offset=10, total=100)

        desk._on_chart_drag_start(SimpleNamespace(x=400, y=100))
        desk._on_chart_drag(SimpleNamespace(x=220, y=100))

        self.assertEqual(desk.chart_offset, 20)
        desk._on_chart_drag(SimpleNamespace(x=-10000, y=100))
        self.assertEqual(desk.chart_offset, 50)

    def test_live_reset_restores_default_zoom_and_latest_bars(self):
        desk = self.make_desk(count=24, offset=100)

        desk._reset_chart_view()

        self.assertEqual(desk.chart_visible_bars, 65)
        self.assertEqual(desk.chart_offset, 0)
        self.assertIsNone(desk.chart_cursor)
        desk._draw_chart.assert_called_once()

    def test_hover_shows_candle_details_and_keeps_history_in_place_on_refresh(self):
        candles = tuple(
            Candle(
                timestamp=1_760_000_000 + index * 900,
                open=1.1 + index * 0.0001,
                high=1.1002 + index * 0.0001,
                low=1.0998 + index * 0.0001,
                close=1.1001 + index * 0.0001,
            )
            for index in range(100)
        )
        desk = self.make_desk(count=20, offset=5, total=100)
        desk._draw_chart = NativeDesk._draw_chart.__get__(desk)
        desk.chart_summary = mock.Mock()
        desk.chart_cursor = (10 + 5.5 * (932 / 20), 100)
        report = SimpleNamespace(
            analysis=SimpleNamespace(symbol="EURUSD", signal="BUY"),
            snapshot=SimpleNamespace(candles_by_timeframe={"M15": candles}),
        )
        desk.selected_symbol = "EURUSD"
        desk.chart_timeframe = "M15"
        desk.last_cycle = SimpleNamespace(reports=(report,))

        desk._draw_chart()

        self.assertIn(f"C {candles[80].close:g}", desk.chart_summary.configure.call_args.kwargs["text"])
        self.assertTrue(any(operation[0] == "line" for operation in desk.chart.operations))

        report.snapshot.candles_by_timeframe["M15"] = candles + (
            Candle(1_760_000_000 + 100 * 900, 1.11, 1.12, 1.10, 1.115),
        )
        desk._draw_chart()

        self.assertEqual(desk.chart_offset, 6)


if __name__ == "__main__":
    unittest.main()
