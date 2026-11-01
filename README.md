# Forex Trading Desk

A Windows desktop application for monitoring MetaTrader 5 accounts, reviewing multi-timeframe forex signals, validating strategies against historical data, and managing trades you explicitly authorize.

> **Trading risk:** This software can place and manage live orders through MetaTrader 5. Automated risk limits cannot prevent losses from gaps, slippage, execution delays, or broker errors. Start with a demo account, understand the strategy, and supervise it. Historical or simulated performance does not predict future results.

## Get started

### Requirements

- Windows
- Python 3.13
- MetaTrader 5 desktop terminal installed and signed in to the account you intend to monitor
- A Finnhub token for forex headlines (optional; configure it in the app's **Settings**)

### Install and launch

1. Open this project folder in VS Code.
2. Create the virtual environment and install dependencies from PowerShell:

   ```powershell
   py -3.13 -m venv venv
   .\venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

3. Sign in to MetaTrader 5 and keep the terminal running.
4. Double-click **Start_Native_Desk.vbs** to launch the desktop app without a console, or **Start_Native_Desk.bat** to see startup diagnostics.
5. In **Account Info**, confirm the connected account. Review the settings and risk limits before starting automation; order authorization is session-only and requires a separate confirmation.

For detailed setup, operating behavior, and strategy-validation limitations, see [NATIVE_DESK_SETUP.md](./NATIVE_DESK_SETUP.md).

## Applications

- **Native Forex Trading Desk** — the primary desktop app and the only supported order-capable application.
- **Read-only dashboard** — launch **Start_Trading_Desk.bat** to open the separate Streamlit viewer. It does not start MetaTrader trading.
- `desktop_app.py`, `run_desk.py`, and `tray_desk.pyw` are compatibility launchers for the native desk. The retired standalone `live_trader.py` refuses to send orders.

The app's risk state, logs, and SQLite journal are stored under `%LOCALAPPDATA%\ForexTradingDesk`. API keys and credentials are not meant to be committed to this repository; configure the Finnhub token in the app. Local state, databases, logs, build outputs, and virtual environments are excluded by `.gitignore`.

## Development

Install the pinned dependencies as described above. Run the offline test suite with:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```

To build the native Windows executable, install the build dependency and run PyInstaller:

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\venv\Scripts\pyinstaller.exe --clean --noconfirm InstitutionalQuantDesk.spec
```

The executable is written to `dist\`.
