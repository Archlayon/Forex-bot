MT5 gateway read-only check

Purpose
This checks the Forex Trading Desk's actual MT5DemoGateway.read_snapshot path against the MT5 terminal that is already running on this Windows PC. It is a code-level read-only connection/quote check, not a simulated trade.

Install
1. Copy the two files in this bundle into the root of the Forex Trading Desk source folder, beside mt5_demo.py and Start_Native_Desk.bat. Do not replace any existing project files.
2. The project venv must already be installed as described in the project's README (Python 3.13, then requirements.txt and requirements-windows.txt). This checker imports the project's own gateway and dependencies.
3. Sign in to the intended MT5 demo account and keep the terminal open.
4. Double-click run_mt5_gateway_readonly_check.cmd.

What it does
- Calls MT5DemoGateway.read_snapshot for EURUSD, GBPUSD, USDJPY and XAUUSD.
- Reads the current account mode/server/currency and the gateway's quote snapshots.
- Does not pass a login or password, switch the account, send orders, close positions, or print account login, balances, equity, position IDs, or tickets.
- The existing gateway may make the requested symbols visible in Market Watch while reading.

What it does not prove
- It does not run the native desktop application's full automation cycle.
- It does not test order submission, fills, safety guards, crash recovery, or readiness for demo/live trading.
- A CONNECTED_DEMO_READ_ONLY result proves only that this project's gateway connected to a demo terminal and returned the requested ticks at check time.

If sharing the JSON output, review it first. It intentionally omits account login and balance/equity fields.
