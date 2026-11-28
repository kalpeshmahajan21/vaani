@echo off
rem Vaani desktop hotkey. Double-click to start; keep this window open; close it to stop.
cd /d "%~dp0"
title Vaani hotkey

where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install Python 3.12 or newer from python.org ^(tick "Add to PATH"^).
  pause
  exit /b 1
)

python -c "import numpy, sounddevice, google.genai, sarvamai, openai, dotenv, pydantic" >nul 2>nul
if errorlevel 1 (
  echo Some packages are missing. Installing them once from requirements-hotkey.txt...
  python -m pip install -r requirements-hotkey.txt
  if errorlevel 1 (
    echo The install failed. See the message above.
    pause
    exit /b 1
  )
)

python hotkey.py %*
echo.
echo Vaani hotkey stopped.
pause
