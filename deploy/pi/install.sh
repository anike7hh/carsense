#!/usr/bin/env bash
# CarSense - Raspberry Pi installer (Raspberry Pi OS 64-bit Bookworm or newer; Pi 4 or Pi 5)
#   sudo ./deploy/pi/install.sh            full install incl. on-device SLM (needs internet ONCE)
#   sudo ./deploy/pi/install.sh --no-llm   skip the language model (fast path only, quick install)
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
DIR="$(cd "$(dirname "$0")/../.." && pwd)"
USR="${SUDO_USER:-pi}"
NO_LLM=0; [ "${1:-}" = "--no-llm" ] && NO_LLM=1
ARCH=$(uname -m); CORES=$(nproc); MEM_MB=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo)
echo "== CarSense installer: $ARCH, $CORES cores, ${MEM_MB} MB RAM, repo $DIR, user $USR"
[ "$ARCH" = "aarch64" ] || echo "!! Not a 64-bit ARM OS - use Raspberry Pi OS (64-bit)."
[ "$CORES" -ge 4 ] || echo "!! Fewer than 4 cores - edit AllowedCPUs in pitwall.slice."
# Budget: 2 GB, but leave room for the OS on a 2 GB Pi
if [ "$MEM_MB" -ge 3500 ]; then MEM=2G; else MEM=1400M; echo "!! 2 GB Pi detected - capping CarSense at 1.4 GB"; fi

echo "== 1/6 system packages"
apt-get update -qq
apt-get install -y -qq python3-venv python3-dev build-essential cmake can-utils curl >/dev/null

echo "== 2/6 python environment"
sudo -u "$USR" python3 -m venv "$DIR/.venv"
sudo -u "$USR" "$DIR/.venv/bin/pip" install -q --upgrade pip
sudo -u "$USR" "$DIR/.venv/bin/pip" install -q -r "$DIR/requirements.txt"
sudo -u "$USR" "$DIR/.venv/bin/python" -m pitwall.security --setup   # crypto for the encrypted database

if [ "$NO_LLM" -eq 0 ]; then
  echo "== 3/6 llama.cpp (compiles on the Pi: ~10 min on Pi 5, ~25 min on Pi 4)"
  sudo -u "$USR" env CMAKE_ARGS="-DGGML_NATIVE=ON" "$DIR/.venv/bin/pip" install -q llama-cpp-python
  # 1.5B: 90% held-out accuracy, needs ~1.3 GB and a Pi 5 for <2 s answers. 0.5B: lighter, less accurate.
  PI_MODEL=$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || echo unknown)
  if [ "$MEM_MB" -ge 3500 ] && echo "$PI_MODEL" | grep -q "Pi 5"; then SIZE=1.5b; else SIZE=0.5b; fi
  SIZE="${PITWALL_MODEL_SIZE:-$SIZE}"
  echo "== 4/6 model: Qwen2.5-${SIZE} Instruct Q4_K_M (one-time download) for: $PI_MODEL"
  sudo -u "$USR" mkdir -p "$DIR/models"
  M="$DIR/models/qwen2.5-${SIZE}-instruct-q4_k_m.gguf"
  [ -s "$M" ] || sudo -u "$USR" curl -L --fail -o "$M" \
    "https://huggingface.co/Qwen/Qwen2.5-${SIZE^^}-Instruct-GGUF/resolve/main/qwen2.5-${SIZE}-instruct-q4_k_m.gguf"
else
  echo "== 3-4/6 skipping SLM (--no-llm)"
fi

if [ "${NO_VOICE:-0}" != "1" ]; then
  echo "== 4b/6 offline voice input: whisper.cpp + tiny.en speech model (75 MB)  (skip with NO_VOICE=1)"
  apt-get install -y -qq git espeak-ng >/dev/null
  [ -d "$DIR/ext/whisper.cpp" ] || sudo -u "$USR" git clone -q --depth 1 https://github.com/ggml-org/whisper.cpp "$DIR/ext/whisper.cpp"
  sudo -u "$USR" bash -c "cd '$DIR/ext/whisper.cpp' && cmake -B build -DCMAKE_BUILD_TYPE=Release -DWHISPER_BUILD_TESTS=OFF >/dev/null && \
    cmake --build build -j4 --target whisper-server whisper-cli >/dev/null"
  sudo -u "$USR" ln -sfn "$DIR/ext/whisper.cpp/build/bin" "$DIR/whisper.cpp"
  A="$DIR/models/ggml-tiny.en.bin"
  [ -s "$A" ] || sudo -u "$USR" curl -L --fail -o "$A" "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-tiny.en.bin"
fi

echo "== 5/6 four weeks of simulated driving history"
sudo -u "$USR" bash -c "cd '$DIR' && .venv/bin/python -m pitwall.sim.scenario | tail -1"

# Raspberry Pi kernels ship with the cgroup memory controller off -> the 2 GB limit would not be enforced
CMD=/boot/firmware/cmdline.txt; [ -f $CMD ] || CMD=/boot/cmdline.txt
if [ -f $CMD ] && ! grep -q "cgroup_enable=memory" $CMD; then
  sed -i '1 s/$/ cgroup_enable=memory/' $CMD; NEED_REBOOT=1
  echo "!! enabled the memory controller for the 2 GB limit - reboot once after install (sudo reboot)"
fi
echo "== 6/6 system services (vcan0 bus, CarSense in a 2-core/${MEM} slice, simulator)"
for f in vcan.service pitwall.slice pitwall.service pitwall-sim.service; do
  sed -e "s|@DIR@|$DIR|g" -e "s|@USER@|$USR|g" -e "s|@MEM@|$MEM|g" "$DIR/deploy/pi/$f" > "/etc/systemd/system/$f"
done
systemctl daemon-reload
systemctl enable --now vcan.service pitwall.service pitwall-sim.service
sleep 5
IP=$(hostname -I | awk '{print $1}')
echo
echo "CarSense is running and will start automatically on every boot."
echo "  On the Pi's screen : http://localhost:8000      (full-screen: deploy/pi/kiosk.sh)"
echo "  From a laptop/phone: http://$IP:8000  (same Wi-Fi / hotspot)"
echo "  Health check       : ./deploy/pi/check.sh"
echo "  Benchmark (in caps): ./deploy/pi/benchmark.sh"
