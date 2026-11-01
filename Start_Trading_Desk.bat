@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=%~dp0venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Could not find the project Python environment:
    echo "%PYTHON%"
    echo.
    echo Open this folder in VS Code and select its venv Python interpreter.
    pause
    exit /b 1
)

"%PYTHON%" -m streamlit --version >nul 2>&1
if errorlevel 1 (
    echo Streamlit is not available in the project Python environment.
    echo Repair the environment from VS Code before starting the dashboard.
    pause
    exit /b 1
)

echo Starting the read-only dashboard in your web browser.
echo This launcher does not start InstitutionalQuantDesk.exe or live_trader.py.
echo Close this window to stop the dashboard.
echo.

"%PYTHON%" -m streamlit run "%~dp0dashboard.py" --server.address=127.0.0.1 --server.port=8501 --server.headless=false --browser.gatherUsageStats=false
if errorlevel 1 (
    echo.
    echo The dashboard stopped with an error. Read the message above.
    pause
)
