import ast
import unittest
from pathlib import Path

from streamlit.testing.v1 import AppTest


DASHBOARD_PATH = Path(__file__).resolve().parents[1] / "dashboard.py"


class DashboardTests(unittest.TestCase):
    def test_dashboard_renders_without_errors(self):
        app = AppTest.from_file(str(DASHBOARD_PATH), default_timeout=15).run()

        self.assertEqual(
            len(app.exception),
            0,
            "\n".join(str(exception.value) for exception in app.exception),
        )
        rendered_text = "\n".join(
            str(element.value)
            for collection_name in ("markdown", "subheader", "info", "caption")
            for element in getattr(app, collection_name)
        )
        self.assertIn("Trading team", rendered_text)
        self.assertIn("Open positions", rendered_text)
        self.assertIn("Entry checks", rendered_text)
        self.assertIn("does not query or initialize MT5", rendered_text)
        self.assertTrue(app.dataframe[0].value.empty)
        self.assertEqual(
            app.dataframe[1].value["Status"].tolist(),
            ["Not recorded", "Not recorded", "Not checked", "Not queried"],
        )

    def test_dashboard_does_not_open_a_broker_connection_or_send_orders(self):
        tree = ast.parse(DASHBOARD_PATH.read_text(encoding="utf-8"))
        imported_modules = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        called_attributes = {
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }

        self.assertNotIn("MetaTrader5", imported_modules)
        self.assertNotIn("mt5", imported_modules)
        self.assertNotIn("initialize", called_attributes)
        self.assertNotIn("order_send", called_attributes)


if __name__ == "__main__":
    unittest.main()
