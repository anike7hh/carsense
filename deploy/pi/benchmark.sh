#!/usr/bin/env bash
# Runs the accuracy/latency evaluation INSIDE the same 2-core / 2 GB slice CarSense runs in.
# (Stops the live service for a minute because the database allows one writer.)
set -e
DIR="$(cd "$(dirname "$0")/../.." && pwd)"
sudo systemctl stop pitwall-sim.service pitwall.service
for mode in "" "--force-slm"; do                      # normal routing, then the SLM alone on every question
  sudo systemd-run --quiet --wait --pipe --slice=pitwall.slice --uid="$USER" -p WorkingDirectory="$DIR" \
       -E PITWALL_THREADS=2 -E PYTHONUNBUFFERED=1 "$DIR/.venv/bin/python" -u tests/run_eval.py $mode | tee -a "$DIR/data/pi_benchmark.txt"
done
echo "CPU: $(grep -m1 -i 'model' /proc/cpuinfo | cut -d: -f2) | $(cat /proc/device-tree/model 2>/dev/null | tr -d '\0')" | tee -a "$DIR/data/pi_benchmark.txt"
sudo systemctl start pitwall.service pitwall-sim.service
echo "Saved to data/pi_benchmark.txt"
