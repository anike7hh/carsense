#!/usr/bin/env bash
# CarSense - one-click demo for Linux/macOS
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
if [ ! -f .venv/carsense_v4.ok ]; then                 # one-time update for this version (needs internet once)
  pip install -U -r requirements.txt && python -m pitwall.security --setup && touch .venv/carsense_v4.ok
fi
(sleep 4; (xdg-open http://localhost:8000 || open http://localhost:8000) >/dev/null 2>&1) &
python -m pitwall.app
