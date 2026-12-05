"""DuckDB storage: warm tier (1 Hz history), events, logs, flight-recorder snapshots, trip ledger."""
import os
import threading
import duckdb
from ..config import DB_PATH, DATA_DIR, THREADS, DB_MEMORY

ENC_PATH = DATA_DIR / "carsense.duckdb"          # encrypted database (used when encryption is available)
ENCRYPTION = {"on": False, "reason": "not opened yet"}


def _open_encrypted(path):
    """AES-encrypted DuckDB file. Needs DuckDB >= 1.4 + its crypto extension (python -m pitwall.security --setup)."""
    from .. import security
    con = duckdb.connect(config={"threads": THREADS, "memory_limit": DB_MEMORY})
    if os.environ.get("CARSENSE_UNSAFE_CRYPTO_TEST") == "1":      # developer self-test only, never in the car
        con.execute("SET force_mbedtls_unsafe = 'true'")
    else:
        con.execute("LOAD httpfs")
    key = security.db_key().replace("'", "''")
    p = str(path).replace("'", "''")
    con.execute(f"ATTACH '{p}' AS car (ENCRYPTION_KEY '{key}')")
    con.execute("USE car")
    return con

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
CREATE TABLE IF NOT EXISTS frames (event_id BIGINT, ts TIMESTAMP, jpeg BLOB, lane_score DOUBLE, verdict VARCHAR, source VARCHAR);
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


def connect(path=None, fresh=False):
    """One shared connection per process (DuckDB allows a single writer process).
    CARSENSE_ENCRYPT: auto (default: encrypt when the crypto extension is installed) | 1 (required) | 0 (off)."""
    global _con
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    mode = os.environ.get("CARSENSE_ENCRYPT", "auto")
    if path is None:
        path = ENC_PATH if mode != "0" else DB_PATH
    if fresh:
        if _con is not None:
            _con.close()
            _con = None
        for f in {path, ENC_PATH, DB_PATH} | {x.with_name(x.name + ".wal") for x in (path, ENC_PATH, DB_PATH)}:   # + WAL
            if f.exists():
                f.unlink()
    if _con is None or fresh:
        _con = None
        if mode != "0" and path == ENC_PATH:
            try:
                _con = _open_encrypted(path)
                ENCRYPTION.update(on=True, reason="AES-256 (DuckDB database encryption)")
            except Exception as ex:
                if mode == "1":
                    raise
                ENCRYPTION.update(on=False, reason=f"encryption unavailable ({str(ex)[:90]}) - run: python -m pitwall.security --setup")
                path = DB_PATH
        if _con is None:
            _con = duckdb.connect(str(path), config={"threads": THREADS, "memory_limit": DB_MEMORY})
            if mode == "0":
                ENCRYPTION.update(on=False, reason="switched off (CARSENSE_ENCRYPT=0)")
        _con.execute(_SCHEMA)
    return _con


def lock():
    return _lock


def q(sql, params=None):
    """Run a read query and return a pandas DataFrame (thread-safe)."""
    with _lock:
        cur = connect().cursor()
        if ENCRYPTION["on"]:
            cur.execute("USE car")                 # a new cursor starts in the in-memory catalog
        return cur.execute(sql, params or []).df()
