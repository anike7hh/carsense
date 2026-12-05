#!/usr/bin/env bash
# CarSense - one-click demo for Linux/macOS
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then python3 -m venv .venv; . .venv/bin/activate; pip install -r requirements.txt; else . .venv/bin/activate; fi
(sleep 4; (xdg-open http://localhost:8000 || open http://localhost:8000) >/dev/null 2>&1) &
python -m pitwall.app
