@echo off
setlocal
cd /d "%~dp0"
set "PYTHON=%~dp0venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Could not find the project virtual environment:
    echo "%PYTHON%"
    echo.
    echo Follow the Python 3.13 setup steps in README.md first.
    pause
    exit /b 1
)
if not exist "%~dp0mt5_gateway_readonly_check.py" (
    echo Could not find mt5_gateway_readonly_check.py beside this launcher.
    pause
    exit /b 1
)
"%PYTHON%" "%~dp0mt5_gateway_readonly_check.py"
set "RESULT=%ERRORLEVEL%"
echo.
pause
exit /b %RESULT%
