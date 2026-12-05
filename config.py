"""Central configuration: vehicle parameters, paths, thresholds."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("PITWALL_DATA", ROOT / "data"))
DB_PATH = DATA_DIR / "pitwall.duckdb"
DBC_PATH = ROOT / "dbc" / "pitwall.dbc"
CONTROL_PATH = DATA_DIR / "sim_control.json"     # live fault panel -> simulator
QNX_LOG_PATH = DATA_DIR / "qnx_slog2.log"         # mock QNX system log
def _default_model():
    """Qwen2.5-1.5B (90% held-out accuracy on ARM, ~0.6 s) if present, else the lighter 0.5B (60%, ~0.35 s)."""
    for name in ("qwen2.5-1.5b-instruct-q4_k_m.gguf", "qwen2.5-0.5b-instruct-q4_k_m.gguf"):
        if (ROOT / "models" / name).exists():
            return ROOT / "models" / name
    return ROOT / "models" / "qwen2.5-1.5b-instruct-q4_k_m.gguf"


MODEL_PATH = Path(os.environ.get("PITWALL_MODEL") or _default_model())
LLM_PORT = int(os.environ.get("PITWALL_LLM_PORT", "8081"))   # llama-server (separate process), if used

SIM_STATE_PATH = DATA_DIR / "sim_state.json"     # next trip number, handed from history -> live simulator


def _detect_can():
    """Raspberry Pi / Linux: use the kernel CAN interface if one exists (real HAT 'can0' or virtual 'vcan0').
    Anywhere else (Windows/macOS laptop): python-can's in-process virtual bus."""
    if os.environ.get("PITWALL_CAN_IF"):
        return os.environ["PITWALL_CAN_IF"], os.environ.get("PITWALL_CAN_CH", "vcan0")
    for ch in ("can0", "vcan0"):
        if Path(f"/sys/class/net/{ch}").exists():
            return "socketcan", ch
    return "virtual", "pitwall"


CAN_INTERFACE, CAN_CHANNEL = _detect_can()

# Edge resource budget (Pi: whole service is also capped by systemd to 2 cores / 2 GB)
THREADS = int(os.environ.get("PITWALL_THREADS", "2"))
DB_MEMORY = os.environ.get("PITWALL_DB_MEMORY", "256MB")

SOMEIP_HOST = "127.0.0.1"
SOMEIP_PORT = int(os.environ.get("PITWALL_SOMEIP_PORT", "30490"))

# Vehicle model (compact EV, 1500 kg)
VEH = dict(
    mass=1500.0,        # kg
    cda=0.66,           # Cd*A, m^2 (Cd 0.30 x A 2.2)
    crr0=0.010,         # rolling resistance coefficient at reference pressure
    p_ref=36.0,         # psi, recommended tyre pressure
    eta=0.90,           # battery -> wheel efficiency (traction)
    regen=0.65,         # fraction of braking power recovered
    usable_kwh=40.0,    # usable battery energy
    r_int=0.05,         # pack internal resistance, ohm
    c_th=2.0e4,         # thermal capacity of hottest module, J/K
    ha_nom=35.0,        # cell->coolant heat transfer at full pump, W/K
    pump_rpm_max=3000.0,
)
G = 9.81

RUPEES_PER_KWH = float(os.environ.get("PITWALL_RUPEES_PER_KWH", "8"))   # home charging tariff, for cost estimates
CELL_TEMP_WARN = 55.0   # degC -> BMS over-temperature warning
DTC_OVERTEMP = "P0A7E"  # Hybrid/EV battery pack over temperature
