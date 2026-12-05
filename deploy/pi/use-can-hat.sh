#!/usr/bin/env bash
# Switch from the simulator to a REAL CAN bus (MCP2515 HAT on can0) in LISTEN-ONLY mode.
# Prerequisite (once): add to /boot/firmware/config.txt
#   dtparam=spi=on
#   dtoverlay=mcp2515-can0,oscillator=12000000,interrupt=25     (check your HAT's crystal: 8/12/16 MHz)
set -e
sudo ip link set can0 down 2>/dev/null || true
sudo ip link set can0 type can bitrate 500000 listen-only on     # hardware cannot transmit: AI can never write to the car
sudo ip link set can0 up
sudo systemctl disable --now pitwall-sim.service
sudo sed -i 's/PITWALL_CAN_CH=vcan0/PITWALL_CAN_CH=can0/' /etc/systemd/system/pitwall.service
sudo systemctl daemon-reload && sudo systemctl restart pitwall.service
ip -details link show can0 | grep -o "LISTEN-ONLY" && echo "CarSense now listens to the real bus on can0 (listen-only)."
