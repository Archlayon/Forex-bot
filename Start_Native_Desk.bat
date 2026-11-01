@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=%~dp0venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Could not find the project Python environment:
    echo "%PYTHON%"
    pause
    exit /b 1
)

if not exist "%~dp0start_native_desk.py" (
    echo Could not find the native app launcher:
    echo "%~dp0start_native_desk.py"
    pause
    exit /b 1
)

"%PYTHON%" -c "import tkinter, MetaTrader5, pystray, PIL"
if errorlevel 1 (
    echo The native app needs Tkinter, MetaTrader5, pystray, and Pillow in the project Python environment.
    echo Check the error by running:
    echo "%PYTHON%" -c "import tkinter, MetaTrader5, pystray, PIL"
    pause
    exit /b 1
)

echo Starting Forex Trading Desk in the background.
echo Closing this console will not close the app.
echo Close the app window to minimize it to the system tray.
echo For no terminal window, double-click Start_Native_Desk.vbs instead.
echo.

"%PYTHON%" "%~dp0start_native_desk.py"
if errorlevel 1 (
    echo.
    echo The native desk could not start. Read the startup error above.
    pause
)
