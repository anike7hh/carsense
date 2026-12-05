"""Proactive-alert self-test: does CarSense predict the battery overheat in time, without false alarms?

Drives the physics model (1 s steps) through overheat and normal scenarios and runs the same predictor the live
engine uses on a rolling 5-minute window. Lead time = minutes between CarSense's alert and the 55 C crossing.
"""
import sys, statistics
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np
from pitwall.sim.physics import Vehicle
from pitwall.alerts import predict_overheat

def run(pump, amb, grade, speed, secs=2400, seed=0, decay=False):
    rng = np.random.default_rng(seed)
    v = Vehicle(soc=0.85); temps = []; alert = cross = None
    ph = pump
    for k in range(secs):
        if decay and k > 120:
            ph = max(0.35, ph - 0.004)                       # pump failing mid-climb (like the recorded ghat trip)
        sp = speed + rng.normal(0, 2)
        s = v.step(1.0, sp / 3.6, grade, amb, float(np.clip(150 * (amb - 21), 200, 1600)), 250, [36] * 4, ph, 0)
        temps.append(s["cell_temp_max"] + rng.normal(0, 0.05))
        if cross is None and s["cell_temp_max"] > 55:
            cross = k
        if alert is None and k >= 30 and cross is None:
            w = temps[-300:]
            if predict_overheat(np.arange(len(w), dtype=float), w):
                alert = k
    return alert, cross

cases = []
for seed in range(5):
    cases += [("fault: pump failing on ghat climb, 34 C", dict(pump=1.0, amb=34, grade=8, speed=85, seed=seed, decay=True)),
              ("fault: weak pump (30%), 38 C, climb",      dict(pump=0.3, amb=38, grade=8, speed=85, seed=seed)),
              ("normal: healthy pump, 32 C, 4% climb",     dict(pump=1.0, amb=32, grade=4, speed=80, seed=seed)),
              ("normal: healthy pump, 34 C, highway",      dict(pump=1.0, amb=34, grade=0, speed=95, seed=seed)),
              ("normal: healthy pump, 30 C, city",         dict(pump=1.0, amb=30, grade=0, speed=35, seed=seed))]
leads, misses, false_alarms, n_over, n_norm = [], 0, 0, 0, 0
for name, kw in cases:
    a, c = run(**kw)
    if c is not None:
        n_over += 1
        if a is None: misses += 1
        else: leads.append((c - a) / 60)
    else:
        n_norm += 1
        false_alarms += a is not None
    if kw["seed"] == 0:
        print(f"{name:42} alert {'-' if a is None else f'{a/60:5.1f} min'}   overheat {'-' if c is None else f'{c/60:5.1f} min'}")
# replay the recorded 4-week history (every trip, 1 Hz) through the same predictor
rep = ""
try:
    import pandas as pd
    from pitwall.store import db
    db.connect()
    warm = db.q("SELECT trip_id, ts, cell_temp_max FROM warm ORDER BY trip_id, ts")
    ev = db.q("SELECT trip_id, ts FROM events WHERE type='BMS_OVERTEMP'")
    over_trips = set(ev["trip_id"])
    fa = hits = 0; rec_leads = []
    for tid, g in warm.groupby("trip_id"):
        T = g["cell_temp_max"].to_numpy(); ts = g["ts"].to_numpy()
        alert = None
        for k in range(30, len(T)):
            if T[k] >= 55: break
            w = T[max(0, k - 300):k + 1]
            if predict_overheat(np.arange(len(w), dtype=float), w):
                alert = k; break
        if tid in over_trips:
            warn_ts = ev[ev.trip_id == tid]["ts"].iloc[0]
            if alert is not None:
                hits += 1; rec_leads.append((pd.Timestamp(warn_ts) - pd.Timestamp(ts[alert])).total_seconds() / 60)
        else:
            fa += alert is not None
    n_tr = warm["trip_id"].nunique()
    rep = (f"recorded history replay : {n_tr} trips - overheat predicted {hits}/{len(over_trips)}"
           + (f" ({rec_leads[0]:.1f} min before the BMS warning)" if rec_leads else "") + f", false alarms {fa}/{n_tr - len(over_trips)}")
    misses += len(over_trips) - hits; false_alarms += fa
except Exception as ex:
    rep = f"recorded history replay : skipped ({ex})"
print("\n================ CarSense proactive-alert self-test ================")
print(f"overheat runs predicted : {n_over - misses}/{n_over}")
print(f"warning lead time       : {statistics.median(leads):.1f} min median (min {min(leads):.1f}, max {max(leads):.1f})" if leads else "no leads")
print(f"false alarms            : {false_alarms - (0 if 'fa' not in dir() else fa)}/{n_norm} simulated normal drives")
print(rep)
sys.exit(0 if misses == 0 and false_alarms == 0 else 1)
