"""Standalone experimental optimizer; not used by the native desk's strategy runtime."""

import os

os.environ["OPENBLAS_NUM_THREADS"] = "1"

import json
import random

import backtrader as bt
import MetaTrader5 as mt5
import pandas as pd

try:
    from rd_feedback import evaluate_hypothesis
except ImportError:
    evaluate_hypothesis = None


def run_backtest(symbol, pfast, pslow, mode, stop_param, rsi_period, rsi_upper):
    if not mt5.initialize():  # type: ignore[attr-defined]
        return None

    try:
        timeframe = mt5.TIMEFRAME_H1  # type: ignore[attr-defined]
        num_bars = 5000
        rates = mt5.copy_rates_from_pos(  # type: ignore[attr-defined]
            symbol, timeframe, 0, num_bars
        )
    finally:
        mt5.shutdown()  # type: ignore[attr-defined]

    if rates is None or len(rates) == 0:
        return None

    df = pd.DataFrame(rates)
    df['time'] = pd.to_datetime(df['time'], unit='s')
    df = df.set_index('time')
    df = df[['open', 'high', 'low', 'close', 'tick_volume']]
    df = df.rename(columns={'tick_volume': 'volume'})

    class EvolvingStrategy(bt.Strategy):
        params = (
            ('pfast', pfast), 
            ('pslow', pslow),
            ('mode', mode),
            ('stop_param', stop_param),
            ('rsi_period', rsi_period),
            ('rsi_upper', rsi_upper),
        )

        def __init__(self):
            sma1 = bt.indicators.SMA(period=self.params.pfast)  # type: ignore[attr-defined]
            sma2 = bt.indicators.SMA(period=self.params.pslow)  # type: ignore[attr-defined]
            self.crossover = bt.indicators.CrossOver(sma1, sma2)  # type: ignore[call-overload]
            self.rsi = bt.indicators.RSI(period=self.params.rsi_period)  # type: ignore[attr-defined]
            self.atr = bt.indicators.AverageTrueRange(period=14)  # type: ignore[attr-defined]
            self.highest_price = None

        def next(self):
            if self.position:
                current_price = self.data.close[0]
                if self.highest_price is None or current_price > self.highest_price:
                    self.highest_price = current_price

                if self.params.mode == 'pct':  # type: ignore[attr-defined]
                    drop = (self.highest_price - current_price) / self.highest_price
                    if drop >= self.params.stop_param:  # type: ignore[attr-defined]
                        self.close()
                        self.highest_price = None
                        return
                else:
                    atr_threshold = self.atr[0] * self.params.stop_param  # type: ignore[attr-defined]
                    if (self.highest_price - current_price) >= atr_threshold:
                        self.close()
                        self.highest_price = None
                        return

                if self.crossover < 0:
                    self.close()
                    self.highest_price = None

            elif not self.position:
                if self.crossover > 0 and self.rsi[0] < self.params.rsi_upper:  # type: ignore[attr-defined]
                    self.buy()
                    self.highest_price = self.data.close[0]

    cerebro = bt.Cerebro()
    cerebro.addstrategy(EvolvingStrategy)
    data = bt.feeds.PandasData(dataname=df)  # type: ignore[call-arg]
    cerebro.adddata(data)
    cerebro.broker.setcash(10000.0)
    
    cerebro.run()
    return cerebro.broker.getvalue()

def run_evolution_cycle():
    feedback_file = "strategy_feedback.json"
    
    if os.path.exists(feedback_file):
        with open(feedback_file, "r") as f:
            registry = json.load(f)
        print("Loaded existing strategy registry.")
    else:
        registry = {}
        print("Initializing fresh strategy registry.")

    symbols_config = {
        "USDJPY": {"mode": "pct", "stop_range": (0.003, 0.015)},
        "EURUSD": {"mode": "pct", "stop_range": (0.003, 0.015)},
        "GBPUSD": {"mode": "pct", "stop_range": (0.003, 0.015)},
        "XAUUSD": {"mode": "atr", "stop_range": (1.0, 3.5)}
    }

    print("\n--- Starting Autonomous Strategy Evolution & Gating Cycle ---\n")

    for symbol, config in symbols_config.items():
        print(f"\n[Evolving Strategy for {symbol}]")
        
        # Load current best or initialize baseline
        symbol_data = registry.get(symbol, {})
        current_best_val = symbol_data.get("best_final_value", 10000.0)
        best_params = symbol_data.get("best_params")

        # Generate random candidate parameters for this generation
        pfast = random.choice([5, 10, 15, 20, 25])
        pslow = random.choice([40, 50, 80, 100, 150, 200])
        
        if pfast >= pslow:
            pfast, pslow = 10, 50  # Safety fallback

        stop_param = round(random.uniform(config["stop_range"][0], config["stop_range"][1]), 4)
        rsi_upper = random.choice([65, 70, 75])
        rsi_period = 14

        print(f" -> Testing Candidate: Fast={pfast}, Slow={pslow}, Mode={config['mode'].upper()}, StopParam={stop_param}, RSI_Upper={rsi_upper}")

        # Run rigorous backtest
        final_val = run_backtest(symbol, pfast, pslow, config["mode"], stop_param, rsi_period, rsi_upper)

        if final_val is not None:
            profit = final_val - 10000.0
            print(f" -> Candidate Result: Final Value = {final_val:.2f} (P/L: {profit:+.2f})")

            # GATEKEEPER RULE: Must be strictly profitable AND beat the historical best
            hypothesis = (
                f"{symbol} pfast={pfast} pslow={pslow} mode={config['mode']} "
                f"stop={stop_param} rsi={rsi_period}/{rsi_upper}"
            )
            promoted = final_val > 10000.0 and final_val > current_best_val
            if evaluate_hypothesis is not None:
                hypothesis_result = evaluate_hypothesis(hypothesis, final_val, current_best_val)
                promoted = promoted and getattr(hypothesis_result, "accepted", False)

            if promoted:
                print(f" ✅ PROMOTED! New profitable strategy discovered and gated for {symbol}.")
                current_best_val = final_val
                best_params = {
                    "pfast": pfast,
                    "pslow": pslow,
                    "mode": config["mode"],
                    "stop_param": stop_param,
                    "rsi_period": rsi_period,
                    "rsi_upper": rsi_upper
                }
            else:
                print(" ❌ REJECTED. Candidate did not surpass profitability threshold. Keeping previous best.")

        registry[symbol] = {
            "best_final_value": current_best_val,
            "best_params": best_params
        }

    with open(feedback_file, "w") as f:
        json.dump(registry, f, indent=4)

    print("\nEvolution cycle complete. Registry updated securely.")

if __name__ == "__main__":
    run_evolution_cycle()