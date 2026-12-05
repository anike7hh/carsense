#!/usr/bin/env bash
# Full-screen in-car display on the Pi's monitor/touchscreen. Add this script to the desktop autostart
# (Raspberry Pi OS: Preferences -> Raspberry Pi Configuration, or ~/.config/autostart) for a car-like boot.
until curl -s localhost:8000 >/dev/null; do sleep 1; done
B=$(command -v chromium-browser || command -v chromium)
exec "$B" --kiosk --noerrdialogs --disable-infobars --incognito http://localhost:8000
