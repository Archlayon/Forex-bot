import MetaTrader5 as mt5

# Initialize connection to MetaTrader 5
if not mt5.initialize():
    print("initialize() failed, error code =", mt5.last_error())
    quit()

# Print MetaTrader 5 version and connection status
print("Connected to MT5 successfully!")
print("MT5 package version:", mt5.__version__)

# Shutdown connection
mt5.shutdown()