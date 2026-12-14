@echo off
chcp 65001 >nul
title Audio Extractor
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

echo ============================================
echo            Audio Extractor
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [X] Python not found. Install it from python.org and tick "Add Python to PATH".
  pause
  exit /b 1
)

where ffmpeg >nul 2>nul
if errorlevel 1 echo [!] ffmpeg not found. Run:  winget install Gyan.FFmpeg
where deno >nul 2>nul
if errorlevel 1 echo [!] Deno not found - needed for YouTube. Run:  winget install DenoLand.Deno

if not exist ".venv\Scripts\python.exe" (
  echo [*] First run: creating virtual environment and installing packages...
  python -m venv .venv
  if errorlevel 1 goto :error
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
  if errorlevel 1 goto :error
)

echo [*] Checking for yt-dlp updates...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -U "yt-dlp[default]"
if errorlevel 1 echo [!] Could not update yt-dlp - continuing with current version.

echo.
echo [*] Starting server... the browser will open automatically.
echo [*] Keep this window open. Close it (or press Ctrl+C) to stop.
echo.
start "" cmd /c "timeout /t 3 /nobreak >nul & start http://127.0.0.1:5000"
".venv\Scripts\python.exe" app.py

echo.
echo Server stopped.
pause
exit /b 0

:error
echo.
echo [X] Setup failed. Check your internet connection and the messages above.
pause
exit /b 1
