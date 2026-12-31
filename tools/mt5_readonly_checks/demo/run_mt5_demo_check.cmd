@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
where py >nul 2>&1
if errorlevel 1 (
  echo Python Launcher was not found. Install Python for Windows, then try again.
  pause
  exit /b 2
)
set "PYARG="
for %%V in (3.14 3.13 3.12 3.11 3.10) do (
  if not defined PYARG (
    py -%%V-64 -c "import sys, struct; print(sys.version.split()[0], struct.calcsize('P') * 8)" >nul 2>&1
    if not errorlevel 1 set "PYARG=-%%V-64"
  )
)
if not defined PYARG (
  echo This check requires an installed 64-bit Python 3.10 through 3.14.
  echo Default Python found on this PC:
  py -3 -c "import sys, struct; print(sys.executable); print(sys.version.split()[0], struct.calcsize('P') * 8, 'bit')"
  pause
  exit /b 5
)
echo Using compatible 64-bit Python:
py !PYARG! -c "import sys, struct; print(sys.executable); print(sys.version.split()[0], struct.calcsize('P') * 8, 'bit')"
py !PYARG! -c "import MetaTrader5" >nul 2>&1
if errorlevel 1 (
  echo MetaTrader5 is missing from the selected 64-bit Python.
  choice /C YN /M "Install MetaTrader5 from PyPI for this Windows user now?"
  if errorlevel 2 (
    echo Skipped. No package was installed.
    pause
    exit /b 2
  )
  py !PYARG! -m pip install --user MetaTrader5
  if errorlevel 1 (
    echo Installation failed. No MT5 check was run.
    echo Check the Python and pip output above for index or network errors.
    pause
    exit /b 3
  )
  py !PYARG! -c "import MetaTrader5" >nul 2>&1
  if errorlevel 1 (
    echo The package still cannot be imported by this 64-bit Python.
    pause
    exit /b 4
  )
)
py !PYARG! mt5_demo_check.py %*
set "CHECK_CODE=%ERRORLEVEL%"
echo.
echo Read-only check finished with code %CHECK_CODE%.
echo No trades were sent and no account was changed.
pause
exit /b %CHECK_CODE%
