import os
import json
import pandas as pd

def generate_performance_audit():
    log_file = "trade_history.csv"
    feedback_file = "strategy_feedback.json"

    print("==================================================")
    print("      QUANT DESK: TRADE AUDIT & PERFORMANCE REPORT")
    print("==================================================\n")

    # 1. Audit Historical Strategy Registry & Benchmarks
    if os.path.exists(feedback_file):
        with open(feedback_file, "r") as f:
            registry = json.load(f)
        print("--- Historical Strategy Benchmarks & Parameters ---")
        for symbol, data in registry.items():
            if isinstance(data, dict):
                best_val = data.get("best_final_value", 10000.0)
                params = data.get("best_params", {})
                profit = best_val - 10000.0
                print(f"Symbol: {symbol}")
                print(f"  -> Historical Backtest Best Value: {best_val:.2f} (P/L: {profit:+.2f})")
                print(f"  -> Active Gated Parameters: {params}")
        print("-" * 50 + "\n")
    else:
        print("⚠️ No strategy registry ('strategy_feedback.json') found.\n")

    # 2. Audit All Trades & Procedures Taken
    if os.path.exists(log_file):
        df_trades = pd.read_csv(log_file)
        total_events = len(df_trades)
        print(f"--- Live Audit Trail ({total_events} recorded events) ---")
        
        if not df_trades.empty:
            for idx, row in df_trades.iterrows():
                timestamp = row.get("Timestamp", "N/A")
                symbol = row.get("Symbol", "N/A")
                event = row.get("Event", "N/A")
                volume = row.get("Volume", 0.0)
                price = row.get("Price", 0.0)
                ticket = row.get("Ticket", 0)
                comment = row.get("Comment", "N/A")

                print(f"[{timestamp}] {symbol} | Action: {event} | Vol: {volume} | Price: {price} | Ticket: {ticket}")
                print(f"  └─ Procedure / Reason: {comment}\n")
        else:
            print("Trade log is currently empty (no trades executed yet).")
        print("-" * 50)
    else:
        print(
            "⚠️ No legacy trade_history.csv found. "
            "The supported native desk records trades in its local SQLite journal."
        )

if __name__ == "__main__":
    generate_performance_audit()