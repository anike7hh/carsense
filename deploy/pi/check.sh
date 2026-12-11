#!/usr/bin/env bash
# Quick proof for judges: services up, CAN traffic, and the 2-core / 2 GB budget enforced by the kernel.
echo "== services";  systemctl is-active vcan.service pitwall.service pitwall-sim.service | paste -sd' '
echo "== CAN bus (5 live frames on vcan0)"; timeout 3 candump -n 5 vcan0 || echo "no frames"
S=/sys/fs/cgroup/pitwall.slice
echo "== CarSense budget (kernel-enforced)"
echo "   CPU cores allowed : $(cat $S/cpuset.cpus.effective 2>/dev/null)"
echo "   CPU quota         : $(cat $S/cpu.max 2>/dev/null)   (200000 100000 = 2 cores)"
if [ -f $S/memory.max ]; then
  echo "   RAM limit         : $(( $(cat $S/memory.max) / 1048576 )) MB"
  echo "   RAM in use        : $(( $(cat $S/memory.current) / 1048576 )) MB   (peak $(( $(cat $S/memory.peak 2>/dev/null || echo 0) / 1048576 )) MB)"
else
  echo "   RAM limit         : NOT ENFORCED - memory controller off. Fix once: add cgroup_enable=memory to /boot/firmware/cmdline.txt and reboot"
fi
echo "== isolation (systemd exposure score, lower = safer; 10 = unprotected)"
systemd-analyze security pitwall.service 2>/dev/null | tail -1
echo "   CAN controller: $(ip -details link show can0 2>/dev/null | grep -o LISTEN-ONLY || echo 'vcan0 (simulator) - real HAT runs LISTEN-ONLY')"
echo "== network: $(ip -brief addr | grep -v '^lo' | awk '{print $1, $2}' | paste -sd' ')"
curl -s localhost:8000/api/live | python3 -c "import json,sys; d=json.load(sys.stdin); print(f\"== live: trip {d['trip']} {d['road']} {d['state']['speed']} km/h, cell {d['state']['cell_temp_max']} C, {d['frames']} CAN frames, SLM {'on' if d['sys']['slm'] else 'off'}\")"
