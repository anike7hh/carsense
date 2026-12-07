# CarSense – on-device vehicle assistant (Tata Elxsi Teliport S4 · Case Study 5)

An in-car assistant that records the vehicle's data, explains *why* things happened using
physics (the **Energy Ledger**), and answers natural-language questions in under 2 s,
fully offline, within 2 GB RAM / 2 ARM cores, and with no way to write to the vehicle bus.

Team: Amrutha S Bhat · Aniketh S · Pavan K Menon – NMIT Bengaluru

---

## 0. Run on a Raspberry Pi (the in-car computer)

**Hardware:** Raspberry Pi 5 or Pi 4 (4 GB recommended; 2 GB works with a 1.4 GB cap), 32 GB+ microSD,
official power supply. Optional: monitor/touchscreen, USB mic, ESP32 knob node, MCP2515 CAN HAT.
Pi 3 / Pi Zero are not supported (too little RAM, 32-bit).

1. Flash **Raspberry Pi OS (64-bit)** with Raspberry Pi Imager (set Wi-Fi, user and SSH in the Imager settings).
2. Copy this repo to the Pi (`git clone …` or a USB stick) and run:
   ```bash
   cd pitwall
   sudo ./deploy/pi/install.sh          # ~15-30 min (compiles llama.cpp, downloads the model once: 1.5B on a Pi 5 with 4 GB+, else 0.5B)
   # sudo ./deploy/pi/install.sh --no-llm   # 3-minute install without the language model
   ```
3. Open **http://localhost:8000** on the Pi, or **http://&lt;pi-ip&gt;:8000** from a laptop/phone on the same Wi-Fi.
   For a car-like full-screen display: `./deploy/pi/kiosk.sh` (add it to the desktop autostart).

What the installer sets up (and why):

| Piece | What it does |
|---|---|
| `vcan.service` | Creates `vcan0`, a Linux **SocketCAN** bus. It's the same interface a real CAN HAT gives (`can0`), so the code doesn't change when real hardware arrives |
| `pitwall-sim.service` | The "rest of the car": virtual ECUs sending DBC-encoded frames on `vcan0`, SOME/IP events and QNX-style logs. Pinned to cores 0–1 |
| `pitwall.service` | CarSense itself (collectors, storage, Energy Ledger, SLM, UI), **receive-only** on the bus |
| `pitwall.slice` | Kernel-enforced budget: **cores 2–3 only, 200% CPU, 2 GB RAM, no swap**. This is the case-study constraint, provable live |

Everything starts automatically at boot and needs **no internet** after installation.

Proof and numbers for judges:
```bash
./deploy/pi/check.sh       # services, live CAN frames (candump), cores/RAM limits and current usage
./deploy/pi/benchmark.sh   # accuracy + latency + peak RAM measured INSIDE the 2-core/2 GB slice -> data/pi_benchmark.txt
candump vcan0              # watch the raw CAN traffic
```
ESP32 knob node: plug it into the Pi's USB and run `.venv/bin/python -m pitwall.bridge_esp32 --port /dev/ttyUSB0`
(add your user to the `dialout` group once: `sudo usermod -aG dialout $USER`).
Real CAN bus later: enable the HAT overlay, then `./deploy/pi/use-can-hat.sh` switches CarSense to `can0` in **listen-only** mode.

### Pi + laptop, fully offline (laptop = the car's screen, mic and speaker)
1. Once, with internet: flash **Raspberry Pi OS Lite (64-bit)** (hostname `carsense`, your user, Wi-Fi, SSH on), then on the Pi:
   `git clone https://github.com/anike7hh/carsense && cd carsense && sudo PITWALL_MODEL_SIZE=1.5b ./deploy/pi/install.sh`
2. Every time after that: Ethernet cable laptop ↔ Pi, power the Pi, wait ~1 min, double-click **`connect_pi.bat`**
   (sets the Pi's clock from the laptop, restarts CarSense, opens a secure tunnel so the 🎙 mic works, opens the browser).

## 1. Quick start on a laptop (development, ₹0)

Needs **Python 3.11** (3.10–3.12 fine). Windows, Linux or macOS.

```bash
git clone <your-repo-url> pitwall && cd pitwall
python -m venv .venv
# Windows: .venv\Scripts\activate      Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python -m pitwall.app
```
Open **http://localhost:8000**. The first start generates 4 weeks of simulated driving history (~10 s).

Or double-click `run_demo.bat` (Windows) / run `./run_demo.sh` (Linux/macOS).

Try the five case-study questions (they're buttons in the UI). Switch to **Service** mode (top right)
to see the tool call behind each answer and the **fault-injection panel**.

## 2. Turn on the on-device language model (optional but recommended)

Measured on GitHub ARM64 (2 cores / 2 GB), 20 held-out questions: fast path + Qwen2.5-1.5B = **90 %** correct,
model answers in ~0.6 s (p95 ~1.0 s), peak RAM 1.3 GB. With Qwen2.5-0.5B: 60 %. Fast path alone: 35 % on new phrasings.

1. Download **qwen2.5-1.5b-instruct-q4_k_m.gguf** (~1.1 GB) from
   `https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF` and put it in a folder `models/`.
   (Lighter option: `qwen2.5-0.5b-instruct-q4_k_m.gguf` from `Qwen/Qwen2.5-0.5B-Instruct-GGUF` - faster but much less accurate.)
2. Install a runtime for the model - **either** option:
   * **Option A (recommended on Windows, works on any CPU, nothing to compile):** download the official
     **`llama-<version>-bin-win-cpu-x64.zip`** from https://github.com/ggml-org/llama.cpp/releases (latest release → Assets),
     create a folder **`llama.cpp`** inside this project and extract the zip into it (so `llama.cpp\llama-server.exe` exists).
     CarSense finds it automatically and runs the model in a **separate process** (a model crash can't take CarSense down).
     If it reports a missing DLL, install the Microsoft Visual C++ Redistributable (x64).
   * **Option B (Linux/Pi, or if it works on your CPU):** `pip install llama-cpp-python`
     (Windows/macOS prebuilt: add `--extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu`).
     If you get *Windows Error 0xc000001d* ("illegal instruction"), that build doesn't suit your CPU – use Option A.
3. Restart `python -m pitwall.app` – after ~20-30 s the header chip shows **SLM qwen2.5-1.5b ✓**.

### Proactive alerts & follow-up questions
* **CarSense speaks up on its own** (`pitwall/alerts.py`): it fits a first-order thermal model to the last ~5 min of
  cell temperature and warns *before* the battery's own over-temperature warning – with the likely cause (weak coolant
  pump, steep climb, heat). Also slow-puncture, dragging-brake and low-range alerts. Shown as alert cards, spoken if 🔊 is on.
  `python tests/test_alerts.py`: 10/10 simulated overheats predicted ~5 min ahead, 0 false alarms in 15 normal drives,
  recorded ghat trip predicted ~5 min before the warning, 0 false alarms in the other 61 recorded trips.
* **Follow-ups** (`pitwall/llm/followup.py`): "and last month?", "why?", "how do I fix it?", "how much will it cost?",
  "show me a graph", "what about Coorg?", "only on the highway?" – understood from the previous answer (kept in memory per
  screen, never stored). `python tests/test_followup.py` (18 dialogues).

### Privacy & safety
* **Service-mode PIN** – Driver mode is open; Service mode (fault panel, service report) needs a PIN (default **2468**,
  change it with 🔑 in Service mode). Stored as a salted PBKDF2 hash, 5 wrong tries → 60 s lock-out, leaving Service mode locks it.
* **Encrypted history** – the database is AES-encrypted on disk (DuckDB encryption). `run_demo.bat` installs the
  crypto extension once (`python -m pitwall.security --setup`); the header chip shows **🔒 Encrypted**.
  Key: `data/keys/db.key` (owner-only) or env `CARSENSE_DB_KEY`; in a production car it would be sealed in the TPM.
* **Read-only CAN** – the collector's bus object has no send path, and on real hardware the CAN controller runs
  LISTEN-ONLY (`deploy/pi/use-can-hat.sh`), so it cannot even ACK a frame.
* **No cloud / isolation (Pi)** – `pitwall.service` runs with no privileges, a read-only system and a kernel firewall
  that allows only this device and the local network (`deploy/pi/check.sh` prints the systemd exposure score).
* **Camera** – only one 320×180 frame per ADAS disengagement is kept (no video), inside the encrypted database,
  deleted after 30 days. A lane-visibility check (OpenCV edges + Hough lines, ~1 ms) confirms or questions the ADAS
  reason. Simulated dashcam by default; a real camera with `CARSENSE_CAMERA=0` (or a video file path). `python tests/test_camera.py`.
* **Android Vehicle HAL** – `pitwall/vhal.py` reads VHAL properties (AOSP property IDs, e.g. PERF_VEHICLE_SPEED
  0x11600207, TIRE_PRESSURE 0x17600309, HVAC_TEMPERATURE_SET 0x15600503) forwarded as JSON VehiclePropValues over a
  local socket. Adds cluster range / AC set-point / gear and cross-checks speed, outside temperature and tyre pressure
  against CAN. In the demo the simulator plays the Android side (shown as "emulated"). `python tests/test_vhal.py`.
* Proof: `python tests/test_security.py` (16 checks; also runs in the GitHub ARM workflow).

### Offline voice input (push-to-talk 🎙)
Speech is recognised **on the device** by whisper.cpp – the audio never leaves the car.
1. From https://github.com/ggml-org/whisper.cpp/releases (latest → Assets) download the Windows file ending in
   **`bin-x64.zip`**, make a folder **`whisper.cpp`** in this project and extract it there (so a `whisper-server.exe` is inside).
2. From https://huggingface.co/ggerganov/whisper.cpp/tree/main download **`ggml-tiny.en.bin`** (75 MB) into `models/`.
   Measured on 2 ARM cores: 0.8 s typical / 1.4 s p95, 95% correct. (base.en: same accuracy but 1.6 s typical and occasional
   7–15 s loops on short commands – not recommended.)
3. Restart – the header chip shows **Voice tiny.en ✓**. Tap 🎙, ask, and stop talking: it sends after 1.3 s of silence.
   (The microphone only works when the page is opened as http://127.0.0.1:8000 or localhost.)
4. Benchmark: `python tests/bench_voice.py` (speaks 10 questions in 2 synthetic voices with espeak-ng; also runs in the GitHub ARM workflow).
On the Pi, `install.sh` builds whisper.cpp and downloads tiny.en automatically (skip with `NO_VOICE=1`).

## 3. Measure the numbers for the slides

```bash
python -m pitwall.sim.scenario      # fresh, clean history (stop the app first - DuckDB allows one writer)
python tests/run_eval.py            # accuracy vs ground truth, latency p50/p95, RAM
python tests/run_eval.py --force-slm   # every question through the SLM
```
Three question sets: `questions.json` (used while building – partly tuned), `questions_holdout.json` (never tuned),
`questions_features.json` (the 5 new features; 2 fast-path rules were fixed after seeing it, the SLM examples were not).

### Free ARM64 benchmark (2 cores / 2 GB) – GitHub Actions
Push this repo to a **public** GitHub repository. The workflow `.github/workflows/arm-benchmark.yml`
runs on GitHub's free ARM64 runners, downloads the model, and runs the evaluation inside a Docker
container limited to `--cpus=2 --memory=2g`. Open *Actions → ARM64 benchmark → artifact* to get
`benchmark.txt`. Those are your measured ARM numbers.

### ARM emulator demo (QEMU) on your laptop
With Docker Desktop installed (it includes QEMU):
```bash
docker build --platform linux/arm64 -t pitwall-arm -f deploy/Dockerfile .
docker run --platform linux/arm64 --cpus=2 --memory=2g -p 8000:8000 pitwall-arm
```
This is emulated ARM, so it's slower. Use it to show "runs on ARM", and take timing numbers from the GitHub runner.

## 4. Physical knob demo with an ESP32 (optional, ~₹0–100)

* Flash `firmware/esp32_knob/esp32_knob.ino` (Arduino IDE, board "ESP32 Dev Module"; libraries OneWire + DallasTemperature).
* Wiring: 10k potentiometer → GPIO34 (tyre pressure) · DS18B20 → GPIO4 with 4.7k pull-up (or LM35 → GPIO35, set `USE_DS18B20 0`)
  · push button GPIO15 → GND (ADAS disengage) · optional 12 V PC-fan tach → GPIO27 (pump rpm).
* Run the app, then in a second terminal: `python -m pitwall.bridge_esp32 --port COM5` (Linux: `/dev/ttyUSB0`).
* Turn the knob down → "Why has my range reduced?" now includes the tyre. Warm the sensor with your fingers (the bridge amplifies
  ×3) → over-temperature warning → "What happened before the battery overheating warning?".

## 5. Demo script (also for the 3-minute video)

1. Show Wi-Fi off, the header chips (offline, CAN frames, RAM).
2. Ask "Compare energy consumption between city and highway driving."
3. Ask "Why has my driving range reduced over the last two weeks?" → Energy Ledger breakdown.
4. Ask "Is anything wrong with my car?" → hidden dragging brake found from unexplained energy.
5. Service mode → **Overheat scenario** (or warm the ESP32 sensor) → warning chip → ask
   "What happened before the battery overheating warning?" → flight-recorder timeline.
6. Press **ADAS disengage** (or the ESP32 button) → "Show ADAS disengagements today".
7. "What if I drive at 80 instead of 95 on the highway?" · "Can I reach Mysore?" · "What will I need to fix soon?"
8. ×5 + **Aggressive driver** → after the trip: "How was my last trip?" → score /100 + tip.
9. "Make a service report for my mechanic" (or 📄 in Service mode) → printable A4 page → Save as PDF.
10. **🚗 Drive-safe** on → answers shrink to headline + one sentence while moving; **🔊 Speak** reads them with an offline voice.

## 6. How the code maps to the architecture

| Module | Files |
|---|---|
| Vehicle physics (road load, battery, thermal) | `pitwall/sim/physics.py` |
| Drive cycles, 4-week scenario + fault labels | `pitwall/sim/drive.py`, `pitwall/sim/scenario.py` |
| Live simulator → CAN (DBC) + SOME/IP + QNX logs | `pitwall/sim/live.py`, `pitwall/sim/someip.py`, `dbc/pitwall.dbc` |
| Collectors (CAN, SOME/IP, logs), hot ring, flight recorder | `pitwall/collectors/collectors.py` |
| Storage (DuckDB warm/events/logs/snapshots/ledger) | `pitwall/store/db.py` |
| Energy Ledger | `pitwall/analytics/ledger.py` |
| Tools: query, events, trend, compare, ledger_explain, before_event, anomalies, search_logs, status | `pitwall/analytics/tools.py` |
| What-if, maintenance forecast, trip planner, eco-coach | `pitwall/analytics/whatif.py`, `forecast.py`, `planner.py`, `coach.py` |
| One-click service report (printable A4, offline) | `pitwall/report.py` → `/report` |
| Offline speech-to-text (whisper.cpp, push-to-talk) | `pitwall/voice.py`, `/api/voice`, `tests/bench_voice.py` |
| Router: time parsing, fast path, SLM + grammar | `pitwall/llm/router.py` |
| Web UI + API | `pitwall/app.py`, `pitwall/ui/static/index.html` |
| ESP32 knob node + serial bridge | `firmware/esp32_knob/`, `pitwall/bridge_esp32.py` |
| Evaluation, ARM benchmark | `tests/`, `.github/workflows/arm-benchmark.yml`, `deploy/Dockerfile` |
| Raspberry Pi deployment (services, 2-core/2 GB slice, vcan0, kiosk, CAN HAT) | `deploy/pi/` |

## 7. Configuration
The CAN interface is auto-detected: `can0` or `vcan0` if present (Pi/Linux, SocketCAN), otherwise python-can's in-process
virtual bus (laptop). Override with `PITWALL_CAN_IF` / `PITWALL_CAN_CH`. Other variables: `PITWALL_MODEL` (GGUF path),
`PITWALL_DATA` (data folder), `PITWALL_THREADS` (default 2), `PITWALL_DB_MEMORY` (default 256MB).

Safety: CarSense only **receives** CAN frames. On a real SocketCAN interface, run it in listen-only mode:
`sudo ip link set can0 type can bitrate 500000 listen-only on`.
