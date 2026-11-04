import sys
import unittest
from unittest import mock

if sys.platform == "win32":
    import MetaTrader5 as mt5


class MetaTraderDemoGatewayTests(unittest.TestCase):
    @unittest.skipIf(sys.platform != "win32", "MetaTrader5 is Windows-only")
    def test_mt5_initialize_and_shutdown(self):
        self.assertTrue(mt5.initialize())
        print("Connected to MT5 successfully!")
        print("MT5 package version:", mt5.__version__)
        mt5.shutdown()