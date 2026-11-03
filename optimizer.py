import os

os.environ["OPENBLAS_NUM_THREADS"] = "1"

import json

import backtrader as bt
import MetaTrader5 as mt5
import pandas as pd


def walk_forward_splits(total_bars: int, train_size: int, test_size: int):
    splits = []
    start = 0
    while start + train_size + test_size <= total_bars:
        train_end = start + train_size
        test_end = train_end + test_size
        splits.append((start, train_end, test_end))
        start += test_size
    return splits


def run_backtest(pfast: int, pslow: int):
    if not mt5.initialize():  # type: ignore[attr-defined]
        print("initialize() failed")
        return None

    symbol = "EURUSD"
    timeframe = mt5.TIMEFRAME_H1  # type: ignore[attr-defined]
    num_bars = 1000
    rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, num_bars)  # type: ignore[attr-defined]
    mt5.shutdown()  # type: ignore[attr-defined]

    if rates is None or len(rates) == 0:
        return None

    df = pd.DataFrame(rates)
    df['time'] = pd.to_datetime(df['time'], unit='s')
    df = df.set_index('time')
    df = df[['open', 'high', 'low', 'close', 'tick_volume']]
    df = df.rename(columns={'tick_volume': 'volume'})

    class SmaCross(bt.Strategy):
        params = (('pfast', pfast), ('pslow', pslow),)

        def __init__(self):
            sma1 = bt.indicators.SMA(period=self.params.pfast)  # type: ignore[attr-defined]
            sma2 = bt.indicators.SMA(period=self.params.pslow)  # type: ignore[attr-defined]
            self.crossover = bt.indicators.CrossOver(sma1, sma2)  # type: ignore[call-overload]

        def next(self):
            if not self.position:
                if self.crossover > 0:
                    self.buy()
            elif self.crossover < 0:
                self.close()

    cerebro = bt.Cerebro()
    cerebro.addstrategy(SmaCross)

    data = bt.feeds.PandasData(dataname=df)  # type: ignore[call-arg]
    cerebro.adddata(data)

    cerebro.broker.setcash(10000.0)
    cerebro.run()

    return cerebro.broker.getvalue()

# 4. Automated Optimization Loop with Feedback Export
if __name__ == "__main__":
    print("Starting Strategy Optimization Loop...\n")
    
    # Define ranges to test
    fast_periods = [5, 10, 15]
    slow_periods = [25, 30, 40, 50]
    
    best_result = -1
    best_params = None
    
    results_log = []

    for pfast in fast_periods:
        for pslow in slow_periods:
            if pfast >= pslow:
                continue # Fast period must be less than slow period
                
            print(f"Testing Fast MA: {pfast}, Slow MA: {pslow}...")
            final_val = run_backtest(pfast, pslow)
            
            if final_val is not None:
                profit_loss = final_val - 10000.0
                results_log.append({
                    "pfast": pfast, 
                    "pslow": pslow, 
                    "final_value": final_val, 
                    "profit": profit_loss
                })
                print(f" -> Final Value: {final_val:.2f} (P/L: {profit_loss:.2f})")
                
                if final_val > best_result:
                    best_result = final_val
                    best_params = (pfast, pslow)

    print("\n--- Optimization Complete ---")
    if best_params is not None:
        print(f"Best Parameters Found: Fast MA = {best_params[0]}, Slow MA = {best_params[1]}")
        print(f"Best Final Portfolio Value: {best_result:.2f}")

        # Export feedback log for AI evaluation
        feedback_data = {
            "best_params": {"pfast": best_params[0], "pslow": best_params[1]},
            "best_final_value": best_result,
            "results_history": results_log
        }

        with open("strategy_feedback.json", "w") as f:
            json.dump(feedback_data, f, indent=4)

        print("\nResults successfully saved to 'strategy_feedback.json'!")
    else:
        print("No valid parameter combinations were tested.")