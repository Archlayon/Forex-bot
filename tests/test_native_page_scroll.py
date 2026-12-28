import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from native_desk import NativeDesk


class ScrollWidget:
    def __init__(self, master, first=0.0, last=1.0):
        self.master = master
        self.first = first
        self.last = last
        self.scroll_calls = []

    def yview(self):
        return self.first, self.last

    def yview_scroll(self, units, _what):
        self.scroll_calls.append(units)


class PageButton:
    def __init__(self, exists):
        self.exists = exists
        self.configure_calls = []

    def winfo_exists(self):
        return self.exists

    def configure(self, **kwargs):
        self.configure_calls.append(kwargs)


@unittest.skipIf(sys.platform != "win32", "GUI tests require Windows")
class NativePageScrollTests(unittest.TestCase):
    def make_desk(self, pointer_widget, page_container, page_canvas):
        desk = NativeDesk.__new__(NativeDesk)
        desk.root = SimpleNamespace(
            winfo_containing=lambda _x, _y: pointer_widget
        )
        desk.page_container = page_container
        desk.active_page_scroll_canvas = page_canvas
        return desk

    def test_mousewheel_scrolls_nested_table_under_trackpad_pointer(self):
        root = object()
        page = ScrollWidget(root)
        nested_table = ScrollWidget(page, 0.25, 0.75)
        page_canvas = ScrollWidget(page, 0.0, 0.5)
        desk = self.make_desk(nested_table, page, page_canvas)

        result = desk._on_page_mousewheel(
            SimpleNamespace(delta=120, x_root=100, y_root=200)
        )

        self.assertEqual(result, "break")
        self.assertEqual(nested_table.scroll_calls, [-3])
        self.assertEqual(page_canvas.scroll_calls, [])

    def test_mousewheel_falls_back_to_page_scroll_when_child_fits(self):
        root = object()
        page = ScrollWidget(root)
        non_scrollable_child = ScrollWidget(page)
        page_canvas = ScrollWidget(page, 0.0, 0.6)
        desk = self.make_desk(non_scrollable_child, page, page_canvas)

        result = desk._on_page_mousewheel(
            SimpleNamespace(delta=-40, x_root=100, y_root=200)
        )

        self.assertEqual(result, "break")
        self.assertEqual(page_canvas.scroll_calls, [1])

    def test_mousewheel_is_ignored_outside_app_page(self):
        outside = ScrollWidget(None, 0.0, 0.5)
        page = ScrollWidget(None)
        page_canvas = ScrollWidget(page, 0.0, 0.5)
        desk = self.make_desk(outside, page, page_canvas)

        result = desk._on_page_mousewheel(
            SimpleNamespace(delta=-120, x_root=100, y_root=200)
        )

        self.assertIsNone(result)
        self.assertEqual(page_canvas.scroll_calls, [])

    def test_market_context_update_does_not_rebuild_the_active_page(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.market_context = mock.Mock()
        desk.selected_symbol = "EURUSD"
        desk.last_cycle = SimpleNamespace(
            reports=(
                SimpleNamespace(
                    analysis=SimpleNamespace(
                        symbol="EURUSD",
                        reason="Trend is mixed.",
                    ),
                    challenge=SimpleNamespace(reasons=("Wait for confirmation.",)),
                    memory_review=SimpleNamespace(message="No relevant trades."),
                    agent_verdict=SimpleNamespace(rationale="No action."),
                    lot_note="Not available.",
                    simulation=SimpleNamespace(message="No historical scenario."),
                ),
            )
        )
        desk._show_page = mock.Mock()

        desk._update_market_context()

        desk.market_context.configure.assert_called_once()
        desk._show_page.assert_not_called()

    def test_market_context_update_handles_missing_memory_review(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.market_context = mock.Mock()
        desk.selected_symbol = "EURUSD"
        desk.last_cycle = SimpleNamespace(
            reports=(
                SimpleNamespace(
                    analysis=SimpleNamespace(
                        symbol="EURUSD",
                        reason="No aligned entry signal.",
                    ),
                    challenge=SimpleNamespace(reasons=()),
                    memory_review=None,
                    agent_verdict=None,
                    lot_note="Not available.",
                    simulation=SimpleNamespace(message="No historical scenario."),
                ),
            )
        )

        desk._update_market_context()

        desk.market_context.configure.assert_called_once()
        self.assertIn(
            "Memory critic: Not evaluated for this signal.",
            desk.market_context.configure.call_args.kwargs["text"],
        )
        self.assertIn(
            "Agent committee: Not evaluated for this signal.",
            desk.market_context.configure.call_args.kwargs["text"],
        )

    def test_stopping_strategy_playback_ignores_destroyed_page_button(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.strategy_playing = True
        desk.strategy_playback_after_id = None
        desk.strategy_play_button = PageButton(exists=False)

        desk._stop_strategy_playback()

        self.assertFalse(desk.strategy_playing)
        self.assertEqual(desk.strategy_play_button.configure_calls, [])


if __name__ == "__main__":
    unittest.main()
