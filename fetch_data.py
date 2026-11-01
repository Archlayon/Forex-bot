import MetaTrader5 as mt5
import pandas as pd

# Initialize connection to MetaTrader 5
if not mt5.initialize():
    print("initialize() failed, error code =", mt5.last_error())
    quit()

# Set symbol and timeframe (e.g., EURUSD on 1-hour timeframe)
symbol = "EURUSD"
timeframe = mt5.TIMEFRAME_H1
num_bars = 100

# Fetch historical rates
rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, num_bars)

# Shutdown connection
mt5.shutdown()

# Convert data into a pandas DataFrame
if rates is not None:
    rates_frame = pd.DataFrame(rates)
    # Convert time in seconds to datetime format
    rates_frame['time'] = pd.to_datetime(rates_frame['time'], unit='s')
    
    print(f"Successfully fetched {len(rates_frame)} bars for {symbol}!")
    print(rates_frame.head())
else:
    print(f"Failed to fetch data for {symbol}")