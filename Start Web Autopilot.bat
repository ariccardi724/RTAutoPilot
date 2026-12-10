@echo off
setlocal
cd /d "%~dp0"
if not exist "bridge.py" (
    echo.
    echo   bridge.py was not found next to this file.
    echo   You are probably opening it from inside the ZIP file, where Windows only copies this one file.
    echo   Close this window, right-click the ZIP, choose Extract All..., then run this file from the extracted folder.
    echo.
    pause
    exit /b 1
)
title Raintree Autopilot - Web Bridge
set "PY="
if exist "python_path.txt" set /p PY=<python_path.txt
if not defined PY for /f "delims=" %%i in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if not defined PY for /f "delims=" %%i in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if not defined PY (
    echo Python 3 not found. Run setup.bat first.
    pause
    exit /b 1
)
echo Starting Raintree Autopilot Web Bridge on http://127.0.0.1:8765 ...
start "" cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8765"
"%PY%" bridge.py
pause
