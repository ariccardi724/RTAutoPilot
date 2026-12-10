@echo off
setlocal
cd /d "%~dp0"
if not exist "autopilot.py" (
    echo.
    echo   autopilot.py was not found next to this file.
    echo   You are probably opening it from inside the ZIP file, where Windows only copies this one file.
    echo   Close this window, right-click the ZIP, choose Extract All..., then run this file from the extracted folder.
    echo.
    pause
    exit /b 1
)
title RT Autopilot - Diagnose
set "PY="
if exist "python_path.txt" set /p PY=<python_path.txt
if not defined PY for /f "delims=" %%i in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if not defined PY for /f "delims=" %%i in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if not defined PY (
    echo Python 3 was not found. Run setup.bat first.
    pause
    exit /b 1
)
echo.
echo   Checking Autopilot. This takes about 20 seconds...
"%PY%" autopilot.py diagnose --recipe recipe.visit-start-by-name.json > diagnose_report.txt 2>&1
echo   Done. The report (no patient information) will open in Notepad.
start "" notepad diagnose_report.txt
