MT5 DEMO CONNECTION CHECK (READ-ONLY)

Purpose
This checks a real MetaTrader 5 terminal connection from Windows. It reads the terminal/account identity and quotes for EURUSD, GBPUSD, USDJPY and XAUUSD. It does not simulate trades, send orders, close positions, log in, switch accounts, or change Market Watch.

Run it
1. Open MetaTrader 5 on the Windows PC and select the DEMO account yourself. Keep the terminal open and connected.
2. Double-click run_mt5_demo_check.cmd. It selects an installed 64-bit Python 3.10–3.14, versions supported by the current MetaTrader5 package.
3. If the package is missing, the launcher asks whether to install it from PyPI for the Windows user. Type Y only if you want that install; type N to leave Python unchanged. If no compatible Python is installed, it reports the default Python's version and bitness.
4. Share the JSON result in chat if you want help reading it. The account login is masked to its last four digits.

The check refuses to proceed on non-Windows, declined/failed package install, missing connection/account, non-demo account, or an account identity change during the check. A connected demo account may still report no quotes if symbols are unavailable or the market is closed. If multiple broker symbol suffixes match (for example EURUSD and EURUSD.a), it reports them without choosing one.

No credentials are requested or saved. If you choose Y, the launcher installs the MetaQuotes MetaTrader5 Python connector into the user site of the Python selected by `py -3`; it does not install anything if you choose N. The checker only calls MT5 initialize/terminal/account/symbol/quote reads, then disconnects its Python API session. It contains no order_send, order_check, login, or symbol_select call. It does not change the Forex-bot source or lift its execution safety gates.

This is a genuine Windows terminal connection check, not an order test. The Windows run itself has not been verified from this Linux workspace.
