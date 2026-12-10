@echo off
setlocal
cd /d "%~dp0"
if not exist "autopilot_app.pyw" (
    echo.
    echo   autopilot_app.pyw was not found next to this file.
    echo   You are probably opening it from inside the ZIP file, where Windows only copies this one file.
    echo   Close this window, right-click the ZIP, choose Extract All..., then run this file from the extracted folder.
    echo.
    pause
    exit /b 1
)
set "PY="
if exist "python_path.txt" set /p PY=<python_path.txt
if not defined PY for /f "delims=" %%i in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if not defined PY for /f "delims=" %%i in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if not defined PY (
    echo Python 3 not found. Run setup.bat first.
    pause
    exit /b 1
)
echo Starting Autopilot with its messages shown here (this window stays open).
echo If Autopilot doesn't open, the error is shown below: take a screenshot of it for Claude.
echo.
"%PY%" "%CD%\autopilot_app.pyw"
echo.
echo Autopilot has closed.
pause
