@echo off
setlocal
cd /d "%~dp0"
if not exist "requirements.txt" (
    echo.
    echo   requirements.txt was not found next to this file.
    echo   You are probably opening it from inside the ZIP file, where Windows only copies this one file.
    echo   Close this window, right-click the ZIP, choose Extract All..., then run this file from the extracted folder.
    echo.
    pause
    exit /b 1
)
title RT Autopilot - Setup
echo.
echo   Setting up Raintree Autopilot. This can take 5 to 15 minutes.
echo   Leave this window open until it says Setup finished.
echo.

rem ---------- 1. Find or install Python
set "PY="
for /f "delims=" %%i in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if not defined PY for /f "delims=" %%i in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if defined PY if not exist "%PY%" set "PY="
if defined PY goto have_python

echo   [1/4] Installing Python...
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PY=%LocalAppData%\Programs\Python\Python312\python.exe"
if defined PY goto have_python
echo.
echo   Python could not be installed automatically. Your laptop may block installs.
echo   Ask IT to install Python 3.12 for you, then run this setup again.
echo.
pause
exit /b 1

:have_python
echo   [1/4] Python is ready.
"%PY%" -c "import sys;open('python_path.txt','w').write(sys.executable)"

rem ---------- 2. Add-ons
echo   [2/4] Installing the add-ons Autopilot needs...
"%PY%" -m pip install --user --upgrade pip >nul 2>&1
"%PY%" -m pip install --user -r requirements.txt
if not errorlevel 1 goto addons_ok
echo.
echo   The add-ons did not install. Check the internet connection and run setup again.
pause
exit /b 1
:addons_ok

rem ---------- 3. Ollama for rewording (optional)
echo.
set "OLL=%LocalAppData%\Programs\Ollama\ollama.exe"
set "MODEL=%USERPROFILE%\.ollama\models\manifests\registry.ollama.ai\library\llama3.1\8b"
if not exist "%OLL%" goto ask_ollama
if not exist "%MODEL%" goto ask_ollama
echo   [3/4] Ollama and the rewording model are already installed. Nothing to download.
goto shortcuts
:ask_ollama
choice /c YN /m "  [3/4] Install Ollama so notes can be reworded on this laptop (about a 5 GB download)"
if errorlevel 2 goto skip_ollama
if not exist "%OLL%" winget install -e --id Ollama.Ollama --accept-package-agreements --accept-source-agreements
if not exist "%OLL%" goto ollama_failed
"%OLL%" list >nul 2>&1
if errorlevel 1 start "" /min "%OLL%" serve
timeout /t 5 >nul
echo   Downloading the rewording model. This is the slow part...
"%OLL%" pull llama3.1:8b
if errorlevel 1 goto ollama_failed
goto shortcuts
:ollama_failed
echo   Ollama did not finish installing. Everything else will still work;
echo   only the rewording steps will be skipped. You can run this setup again later.
goto shortcuts
:skip_ollama
echo   Skipped. The rewording steps will be skipped until Ollama is installed.

rem ---------- 4. Desktop shortcuts
:shortcuts
echo   [4/4] Adding shortcuts to your desktop...
powershell -NoProfile -Command "$d=[Environment]::GetFolderPath('Desktop'); $w=New-Object -ComObject WScript.Shell; foreach($n in 'Start visit','Test visit (dry run)','Test visit (step by step)'){ $s=$w.CreateShortcut((Join-Path $d ('Raintree ' + $n + '.lnk'))); $s.TargetPath=(Join-Path '%CD%' ($n + '.bat')); $s.WorkingDirectory='%CD%'; $s.Save() }"

set "PYW=%PY:python.exe=pythonw.exe%"
if not exist "%PYW%" set "PYW=%PY%"
powershell -NoProfile -Command "$d=[Environment]::GetFolderPath('Desktop'); $w=New-Object -ComObject WScript.Shell; $s=$w.CreateShortcut((Join-Path $d 'Raintree Autopilot.lnk')); $s.TargetPath='%PYW%'; $s.Arguments='\"%CD%\autopilot_app.pyw\"'; $s.WorkingDirectory='%CD%'; $s.IconLocation='%CD%\Raintree_Autopilot.ico'; $s.Save()"

echo.
echo   Setup finished.
echo   Open the Raintree Autopilot app from your desktop.
echo   Start with Test only, then Run on its own.
echo.
pause
