"""Energy Ledger: split every trip's battery energy into physical loss lines.

For each 1 Hz sample we recompute road-load forces from the logged signals
(speed, acceleration, grade, tyre pressure, ambient temperature), allocate the
traction energy to each force, and compare the modelled total with the energy
actually measured from the battery (V x I). The difference is 'unexplained'
energy - the hidden-fault detector watches it.
"""
import numpy as np
import pandas as pd
from ..config import VEH, G
from ..store import db

LINES = ["roll_wh", "aero_wh", "grade_wh", "inertia_wh", "hvac_wh", "aux_wh"]
LINE_NAMES = {
    "roll_wh": "Rolling resistance (tyres)", "aero_wh": "Aerodynamic drag (speed)",
    "grade_wh": "Hills / grade", "inertia_wh": "Acceleration & braking",
    "hvac_wh": "AC / heater", "aux_wh": "Accessories", "unexplained_wh": "Unexplained",
}


def crr_vec(p):
    return VEH["crr0"] * (np.maximum(p, 10.0) / VEH["p_ref"]) ** -0.4


def allocate(df: pd.DataFrame) -> pd.DataFrame:
    """Per-sample energy allocation (Wh). df must contain warm-table columns."""
    m = VEH["mass"]
    dts = df["ts"].diff().dt.total_seconds().fillna(1.0).clip(0.0, 2.0).to_numpy()
    v1 = df["speed"].to_numpy() / 3.6
    a = df["accel"].to_numpy()
    vm = np.maximum(v1 - 0.5 * a * dts, 0.0)
    moving = vm > 0.05
    th = np.arctan(df["grade"].to_numpy() / 100.0)
    p_mean = df[["tpms_fl", "tpms_fr", "tpms_rl", "tpms_rr"]].mean(axis=1).to_numpy()
    rho = 101325.0 / (287.05 * (df["ambient_t"].to_numpy() + 273.15))
    f = {
        "roll_wh": np.where(moving, m * G * crr_vec(p_mean) * np.cos(th), 0.0),
        "aero_wh": 0.5 * rho * VEH["cda"] * vm * vm,
        "grade_wh": np.where(moving, m * G * np.sin(th), 0.0),
        "inertia_wh": m * a,
    }
    p_wheel = sum(f.values()) * vm
    factor = np.where(p_wheel >= 0, 1.0 / VEH["eta"], VEH["regen"])
    out = pd.DataFrame(index=df.index)
    for k, force in f.items():
        out[k] = force * vm * factor * dts / 3600.0
    out["hvac_wh"] = df["hvac_pwr"].to_numpy() * dts / 3600.0
    out["aux_wh"] = df["aux_pwr"].to_numpy() * dts / 3600.0
    out["measured_wh"] = df["pack_v"].to_numpy() * df["pack_i"].to_numpy() * dts / 3600.0
    out["dist_km"] = vm * dts / 1000.0
    return out


ROAD_COLS = ["trip_id", "road_type", "distance_km", "measured_wh"] + LINES


def road_rows(warm: pd.DataFrame) -> pd.DataFrame:
    """Per trip AND road type (city/highway) energy split - makes 'compare city vs highway' instant."""
    out = []
    for tid, g in warm.groupby("trip_id", sort=True):
        g = g.sort_values("ts")
        al = allocate(g)
        al["road_type"] = g["road_type"].values
        for rt, a in al.groupby("road_type"):
            out.append(dict(trip_id=int(tid), road_type=rt, distance_km=float(a["dist_km"].sum()),
                            measured_wh=float(a["measured_wh"].sum()), **{k: float(a[k].sum()) for k in LINES}))
    return pd.DataFrame(out, columns=ROAD_COLS)


def ledger_rows(warm: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for tid, g in warm.groupby("trip_id", sort=True):
        g = g.sort_values("ts")
        al = allocate(g)
        dist = al["dist_km"].sum()
        if dist < 0.2:
            continue
        r = dict(trip_id=int(tid), start_ts=g["ts"].iloc[0], end_ts=g["ts"].iloc[-1], distance_km=dist,
                 city_frac=float(al.loc[g["road_type"] == "city", "dist_km"].sum() / dist),
                 avg_speed=float(g.loc[g["speed"] > 1, "speed"].mean()), avg_ambient=float(g["ambient_t"].mean()),
                 avg_tpms=float(g[["tpms_fl", "tpms_fr", "tpms_rl", "tpms_rr"]].mean(axis=1).mean()),
                 avg_hvac=float(g["hvac_pwr"].mean()))
        for k in LINES:
            r[k] = float(al[k].sum())
        r["modelled_wh"] = sum(r[k] for k in LINES)
        r["measured_wh"] = float(al["measured_wh"].sum())
        r["unexplained_wh"] = r["measured_wh"] - r["modelled_wh"]
        rows.append(r)
    return pd.DataFrame(rows)


COLS = ["trip_id", "start_ts", "end_ts", "distance_km", "city_frac", "avg_speed", "avg_ambient", "avg_tpms",
        "avg_hvac"] + LINES + ["modelled_wh", "measured_wh", "unexplained_wh"]


def rebuild_ledger():
    con = db.connect()
    warm = db.q("SELECT * FROM warm ORDER BY ts")
    led = ledger_rows(warm)
    rr = road_rows(warm)
    with db.lock():
        con.execute("DELETE FROM ledger")
        con.execute("DELETE FROM ledger_road")
        con.register("ld", led[COLS])
        con.execute("INSERT INTO ledger SELECT * FROM ld")
        con.unregister("ld")
        con.register("lr", rr)
        con.execute("INSERT INTO ledger_road SELECT * FROM lr")
        con.unregister("lr")
    return led


def add_trip(trip_id: int):
    """Compute and store the ledger row for one finished trip (live mode)."""
    con = db.connect()
    g = db.q("SELECT * FROM warm WHERE trip_id = ? ORDER BY ts", [trip_id])
    led = ledger_rows(g)
    if led.empty:
        return None
    rr = road_rows(g)
    with db.lock():
        con.execute("DELETE FROM ledger WHERE trip_id = ?", [trip_id])
        con.execute("DELETE FROM ledger_road WHERE trip_id = ?", [trip_id])
        con.register("ld", led[COLS])
        con.execute("INSERT INTO ledger SELECT * FROM ld")
        con.unregister("ld")
        con.register("lr", rr)
        con.execute("INSERT INTO ledger_road SELECT * FROM lr")
        con.unregister("lr")
    return led.iloc[0].to_dict()
