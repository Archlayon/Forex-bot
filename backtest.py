import os

os.environ["OPENBLAS_NUM_THREADS"] = "1"

import backtrader as bt
import MetaTrader5 as mt5
import pandas as pd

# 1. Initialize MT5 and fetch data
if not mt5.initialize():  # type: ignore[attr-defined]
    print("initialize() failed")
    quit()

symbol = "EURUSD"
timeframe = mt5.TIMEFRAME_H1  # type: ignore[attr-defined]
num_bars = 1000
rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, num_bars)  # type: ignore[attr-defined]
mt5.shutdown()  # type: ignore[attr-defined]

# Convert to Pandas DataFrame
df = pd.DataFrame(rates)
df['time'] = pd.to_datetime(df['time'], unit='s')
df = df.set_index('time')
df = df[['open', 'high', 'low', 'close', 'tick_volume']] # Backtrader needs these columns
df = df.rename(columns={'tick_volume': 'volume'})

# 2. Define a Simple Moving Average Crossover Strategy
class SmaCross(bt.Strategy):
    params = (('pfast', 10), ('pslow', 30),)

    def __init__(self):
        sma1 = bt.indicators.SMA(period=self.params.pfast)  # type: ignore[attr-defined]
        sma2 = bt.indicators.SMA(period=self.params.pslow)  # type: ignore[attr-defined]
        self.crossover = bt.indicators.CrossOver(sma1, sma2)  # type: ignore[attr-defined]

    def next(self):
        if not self.position:
            if self.crossover > 0:
                self.buy()
        elif self.crossover < 0:
            self.close()

# 3. Run the Backtest
cerebro = bt.Cerebro()
cerebro.addstrategy(SmaCross)

# Load data into Backtrader feed format
data = bt.feeds.PandasData(dataname=df)  # type: ignore[call-arg]
cerebro.adddata(data)

cerebro.broker.setcash(10000.0)
print(f"Starting Portfolio Value: {cerebro.broker.getvalue():.2f}")

cerebro.run()

print(f"Final Portfolio Value: {cerebro.broker.getvalue():.2f}")