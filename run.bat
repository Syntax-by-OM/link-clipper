@echo off
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python is not installed. Get it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
  pause
  exit /b 1
)
where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo ffmpeg is not installed. Open a terminal and run:  winget install Gyan.FFmpeg
  echo Then close this window and double-click run.bat again.
  pause
  exit /b 1
)
if not exist .venv python -m venv .venv
call .venv\Scripts\activate
pip install -q -U -r requirements.txt
start "" http://127.0.0.1:5000
echo ClipKit is running at http://127.0.0.1:5000  - close this window to stop.
python app.py
pause
