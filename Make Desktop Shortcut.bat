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
set "PYW=%PY:python.exe=pythonw.exe%"
if not exist "%PYW%" set "PYW=%PY%"
echo Making the "Raintree Autopilot" shortcuts (desktop and Start menu)...
echo.
"%PY%" -c "import sys, appicon; print(appicon.ensure_shortcuts(sys.argv[1], sys.argv[2]))" "%CD%" "%PYW%"
if errorlevel 1 (
    echo.
    echo The shortcut could not be made. Take a screenshot of this window for Claude.
) else (
    echo.
    echo The line above says whether the shortcut was made ("made" or "already right" = it is on your desktop).
    echo Double-click "Raintree Autopilot" on your desktop to start Autopilot.
)
echo.
pause
