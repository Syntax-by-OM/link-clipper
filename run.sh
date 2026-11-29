#!/usr/bin/env bash
# One-click start for macOS / Linux
cd "$(dirname "$0")"
command -v python3 >/dev/null || { echo "Install Python 3 first: https://www.python.org/downloads/"; exit 1; }
command -v ffmpeg >/dev/null || { echo "Install ffmpeg first:  mac: brew install ffmpeg   linux: sudo apt install ffmpeg"; exit 1; }
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -U -r requirements.txt
( sleep 2; (open http://127.0.0.1:5000 || xdg-open http://127.0.0.1:5000) >/dev/null 2>&1 ) &
echo "ClipKit is running at http://127.0.0.1:5000  (press Ctrl+C to stop)"
python app.py
