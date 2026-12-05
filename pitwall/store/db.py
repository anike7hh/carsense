"""DuckDB storage: warm tier (1 Hz history), events, logs, flight-recorder snapshots, trip ledger."""
import threading
import duckdb
from ..config import DB_PATH, DATA_DIR, THREADS, DB_MEMORY

SIGNALS = [
    "speed", "accel", "grade", "accel_pedal", "brake_pedal", "motor_torque",
    "pack_v", "pack_i", "soc", "cell_temp_max", "coolant_temp", "pump_rpm",
    "tpms_fl", "tpms_fr", "tpms_rl", "tpms_rr", "wheel_temp_rl",
    "steer_torque", "wiper", "ambient_t", "hvac_pwr", "aux_pwr", "odo",
]

# Human-friendly names -> column, unit
SIGNAL_INFO = {
    "speed": ("Vehicle speed", "km/h"), "accel": ("Acceleration", "m/s²"),
    "grade": ("Road grade", "%"), "accel_pedal": ("Accelerator pedal", "%"),
    "brake_pedal": ("Brake pedal", "%"), "motor_torque": ("Motor torque", "Nm"),
    "pack_v": ("Battery voltage", "V"), "pack_i": ("Battery current", "A"),
    "soc": ("State of charge", "%"), "cell_temp_max": ("Max cell temperature", "°C"),
    "coolant_temp": ("Coolant temperature", "°C"), "pump_rpm": ("Coolant pump speed", "rpm"),
    "tpms_fl": ("Tyre pressure FL", "psi"), "tpms_fr": ("Tyre pressure FR", "psi"),
    "tpms_rl": ("Tyre pressure RL", "psi"), "tpms_rr": ("Tyre pressure RR", "psi"),
    "wheel_temp_rl": ("Rear-left wheel temperature", "°C"), "steer_torque": ("Steering torque", "Nm"),
    "wiper": ("Wiper state", ""), "ambient_t": ("Outside temperature", "°C"),
    "hvac_pwr": ("AC / heater power", "W"), "aux_pwr": ("Accessory power", "W"), "odo": ("Odometer", "km"),
}

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS warm (
  ts TIMESTAMP, trip_id INTEGER, road_type VARCHAR,
  {", ".join(f"{s} DOUBLE" for s in SIGNALS)}
);
CREATE SEQUENCE IF NOT EXISTS ev_seq START 1;
CREATE TABLE IF NOT EXISTS events (
  id BIGINT DEFAULT nextval('ev_seq'), ts TIMESTAMP, type VARCHAR, source VARCHAR,
  severity VARCHAR, trip_id INTEGER, details VARCHAR
);
CREATE TABLE IF NOT EXISTS logs (ts TIMESTAMP, source VARCHAR, level VARCHAR, text VARCHAR);
CREATE TABLE IF NOT EXISTS snapshots (
  event_id BIGINT, ts TIMESTAMP, {", ".join(f"{s} DOUBLE" for s in SIGNALS)}
);
CREATE TABLE IF NOT EXISTS ledger (
  trip_id INTEGER, start_ts TIMESTAMP, end_ts TIMESTAMP, distance_km DOUBLE, city_frac DOUBLE,
  avg_speed DOUBLE, avg_ambient DOUBLE, avg_tpms DOUBLE, avg_hvac DOUBLE,
  roll_wh DOUBLE, aero_wh DOUBLE, grade_wh DOUBLE, inertia_wh DOUBLE,
  hvac_wh DOUBLE, aux_wh DOUBLE, modelled_wh DOUBLE, measured_wh DOUBLE, unexplained_wh DOUBLE
);
CREATE TABLE IF NOT EXISTS ledger_road (
  trip_id INTEGER, road_type VARCHAR, distance_km DOUBLE, measured_wh DOUBLE,
  roll_wh DOUBLE, aero_wh DOUBLE, grade_wh DOUBLE, inertia_wh DOUBLE, hvac_wh DOUBLE, aux_wh DOUBLE
);
CREATE TABLE IF NOT EXISTS labels (start_ts TIMESTAMP, end_ts TIMESTAMP, fault VARCHAR, detail VARCHAR);
"""

_lock = threading.RLock()
_con = None


def connect(path=DB_PATH, fresh=False):
    """One shared connection per process (DuckDB allows a single writer process)."""
    global _con
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if fresh:
        if _con is not None:
            _con.close()
            _con = None
        for f in (path, path.with_name(path.name + ".wal")):   # also drop the write-ahead log
            if f.exists():
                f.unlink()
    if _con is None or fresh:
        _con = duckdb.connect(str(path), config={"threads": THREADS, "memory_limit": DB_MEMORY})
        _con.execute(_SCHEMA)
    return _con


def lock():
    return _lock


def q(sql, params=None):
    """Run a read query and return a pandas DataFrame (thread-safe)."""
    with _lock:
        cur = connect().cursor()
        return cur.execute(sql, params or []).df()
