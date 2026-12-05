"""Trip report card / eco-coach.

Score out of 100 = four parts x 25 points, all from the logged signals of the trip:
  Smoothness  - harsh accelerations (> 1.8 m/s^2) and harsh braking (< -2.2 m/s^2) per 10 km
  Speed       - extra air-drag energy from driving above 100 km/h (vs the same distance at 100)
  Climate     - AC/accessory energy used while standing still
  Efficiency  - this trip's Wh/km vs your own median for trips with a similar city/highway mix
Tip = the single biggest avoidable energy loss, converted into km of range per full charge.
"""
import re
import datetime as dt
import numpy as np
import pandas as pd

from ..config import VEH
from ..store import db
from .ledger import allocate

HARSH_ACC, HARSH_BRK, SPEED_LIMIT = 1.8, -2.2, 100.0


def _trip_stats(w):
    al = allocate(w)
    km = al["dist_km"].sum()
    # Distance from the odometer, like a real car. (Matters when the demo simulator runs faster than real time:
    # then speed x wall-clock time under-counts distance, while ratios such as Wh/km stay correct.)
    odo_km = float(w["odo"].iloc[-1] - w["odo"].iloc[0])
    f = odo_km / km if km > 0.05 and odo_km > 0.2 and 0.5 < odo_km / km < 60 else 1.0
    v = w["speed"].to_numpy()
    a = w["accel"].to_numpy()
    harsh_acc = int(((a > HARSH_ACC) & (np.r_[0, a[:-1]] <= HARSH_ACC)).sum())       # count events, not samples
    harsh_brk = int(((a < HARSH_BRK) & (np.r_[0, a[:-1]] >= HARSH_BRK)).sum())
    fast = v > SPEED_LIMIT
    speeding_wh = float((al["aero_wh"][fast] * (1 - (SPEED_LIMIT / np.maximum(v[fast], 1)) ** 2)).sum())
    still = v < 1
    # only stops longer than a minute count as "waiting with the AC on" - traffic-light stops are unavoidable
    run_id = np.cumsum(np.r_[1, (still[1:] != still[:-1]).astype(int)])
    run_len = pd.Series(run_id).map(pd.Series(run_id).value_counts()).to_numpy()
    long_stop = still & (run_len >= 60)
    idle_wh = float((al["hvac_wh"][long_stop] + al["aux_wh"][long_stop]).sum())
    brake_excess_wh = float(max(al["inertia_wh"].sum(), 0))      # acceleration energy not recovered by regen
    return dict(km=km * f, wh=float(al["measured_wh"].sum()) * f, harsh=harsh_acc + harsh_brk, harsh_acc=harsh_acc,
                harsh_brk=harsh_brk, speeding_wh=speeding_wh * f, idle_wh=idle_wh * f, brake_wh=brake_excess_wh * f,
                idle_min=float(still.sum() * w["ts"].diff().dt.total_seconds().fillna(1).clip(0, 2)[still].mean() / 60) if still.any() else 0.0,
                city_frac=float((w["road_type"] == "city").mean()), minutes=float((w["ts"].iloc[-1] - w["ts"].iloc[0]).total_seconds() / 60) * f)


def _baseline(now, city_frac):
    led = db.q("SELECT * FROM ledger WHERE start_ts > ?", [now - dt.timedelta(days=28)])
    if led.empty:
        return None, None
    led["whkm"] = led["measured_wh"] / led["distance_km"]
    sim = led[(led["city_frac"] - city_frac).abs() < 0.25]
    sim = sim if len(sim) >= 4 else led
    return float(sim["whkm"].median()), float((sim["inertia_wh"] / sim["distance_km"]).median())


def _choose(q, now):
    t = q.lower()
    led = db.q("SELECT trip_id, start_ts, end_ts FROM ledger ORDER BY start_ts")
    if led.empty:
        return [], ""
    if "yesterday" in t:
        d0 = dt.datetime.combine(now.date() - dt.timedelta(days=1), dt.time())
        sel = led[(led["start_ts"] >= d0) & (led["start_ts"] < d0 + dt.timedelta(days=1))]
        return list(sel["trip_id"]), "yesterday's driving"
    if "today" in t:
        d0 = dt.datetime.combine(now.date(), dt.time())
        sel = led[led["start_ts"] >= d0]
        if len(sel):
            return list(sel["trip_id"]), "today's driving"
    if re.search(r"week|lately|recent|overall|in general|more efficient|tips|habits|improve", t):
        sel = led[led["start_ts"] > now - dt.timedelta(days=7)]
        return list(sel["trip_id"]), "the last 7 days"
    last = led.iloc[-1]
    return [int(last["trip_id"])], f"your last trip ({pd.Timestamp(last['start_ts']):%a %d %b %H:%M})"


LINE_LABEL = {"hvac_wh": "AC / climate (hot weather)", "aero_wh": "air drag (higher speeds)", "roll_wh": "tyres (rolling resistance)",
              "grade_wh": "hills", "inertia_wh": "stop-go traffic", "aux_wh": "accessories", "unexplained_wh": "a likely fault, not your driving - CarSense suspects a dragging brake (ask 'Is anything wrong with my car?')"}


def _non_driving_cause(trips, now, city_frac):
    led = db.q("SELECT * FROM ledger WHERE start_ts > ?", [now - dt.timedelta(days=28)])
    cols = list(LINE_LABEL)
    per = led[cols].div(led["distance_km"], axis=0)
    sim = per[(led["city_frac"] - city_frac).abs() < 0.25]
    base = (sim if len(sim) >= 4 else per).median()
    mine = led[led["trip_id"].isin(trips)]
    cur = mine[cols].sum() / mine["distance_km"].sum()
    diff = (cur - base).sort_values(ascending=False)
    return LINE_LABEL[diff.index[0]], float(diff.iloc[0])


def trip_report(q="", now=None):
    now = now or dt.datetime.now()
    trips, label = _choose(q, now)
    if not trips:
        return dict(tool="trip_report", kind="info", headline="No finished trips to score yet",
                    text="Drive a trip first - I score each one when the ignition goes off.", data={}, evidence=[])
    ids = ",".join(str(int(i)) for i in trips)
    w = db.q(f"SELECT * FROM warm WHERE trip_id IN ({ids}) ORDER BY trip_id, ts")
    parts = [_trip_stats(g.reset_index(drop=True)) for _, g in w.groupby("trip_id") if len(g) > 30]
    if not parts:
        return dict(tool="trip_report", kind="info", headline="Trip too short to score", text="", data={}, evidence=[])
    S = {k: sum(p[k] for p in parts) for k in ("km", "wh", "harsh", "harsh_acc", "harsh_brk", "speeding_wh", "idle_wh", "brake_wh", "minutes")}
    city_frac = float(np.average([p["city_frac"] for p in parts], weights=[p["km"] for p in parts]))
    whkm = S["wh"] / S["km"]
    base, base_inertia = _baseline(now, city_frac)

    harsh_10 = S["harsh"] / S["km"] * 10
    smooth = 25 * max(0.0, 1 - harsh_10 / 4)
    speed = 25 * max(0.0, 1 - (S["speeding_wh"] / S["km"]) / 8)
    climate = 25 * max(0.0, 1 - (S["idle_wh"] / S["wh"]) * 8)
    eff = 25 * min(1.0, (base / whkm) ** 2) if base else 20.0
    score = round(smooth + speed + climate + eff)

    usable = VEH["usable_kwh"] * 1000
    gain = lambda saved_wh: usable / (whkm - saved_wh / S["km"]) - usable / whkm
    # braking advice only when there was actual harsh driving (at least ~1 harsh event per 10 km)
    brake_saving = max(0.0, S["brake_wh"] / S["km"] - (base_inertia or 0)) * S["km"] if harsh_10 >= 1.0 else 0.0
    options = [
        (brake_saving, f"Brake and accelerate more gently - {S['harsh_brk']} harsh stops and {S['harsh_acc']} hard launches. "
                       f"Anticipating traffic lets regen recover more."),
        (S["speeding_wh"], f"Keep highway speed at or below {SPEED_LIMIT:.0f} km/h - air drag rises with speed squared."),
        (S["idle_wh"], "Switch the AC to recirculate or off while parked or waiting - it drew power while the car stood still."),
    ]
    saved, tip = max(options, key=lambda o: o[0])
    if gain(saved) >= 1:
        tip_txt = f"Tip: {tip} That would add about {gain(saved):.0f} km per full charge."
    elif base and whkm > base * 1.08:
        # driving was fine - explain where the extra energy came from (Energy Ledger lines vs similar trips)
        cause, extra = _non_driving_cause(trips, now, city_frac)
        tip_txt = (f"Your driving itself was smooth; the extra energy came mostly from {cause} (+{extra:.0f} Wh/km vs similar trips)."
                   + (" Setting the AC to 24 °C or pre-cooling while plugged in would help - ask 'what if I set the AC to 24?'."
                      if cause.startswith("AC") else ""))
    else:
        tip_txt = "Tip: nothing big to fix - smooth, steady driving. Keep it up."
    grade = "Excellent" if score >= 85 else "Good" if score >= 70 else "Fair" if score >= 55 else "Needs work"
    cmp_txt = f" ({(whkm / base - 1) * 100:+.0f}% vs your usual {base:.0f} Wh/km for similar trips)" if base else ""
    txt = (f"{label[0].upper() + label[1:]}: {S['km']:.0f} km in {S['minutes']:.0f} min, {whkm:.0f} Wh/km{cmp_txt}. "
           f"{S['harsh']} harsh events, {S['speeding_wh'] / 1000:.2f} kWh lost to speeding, {S['idle_wh'] / 1000:.2f} kWh used while parked/waiting. "
           + tip_txt)
    rows = [dict(group="Smoothness (gentle accel & braking)", value=round(smooth), unit="/25", sub=f"{harsh_10:.1f} harsh events per 10 km", hl=False),
            dict(group="Speed (≤ 100 km/h)", value=round(speed), unit="/25", sub=f"{S['speeding_wh'] / S['km']:.1f} Wh/km lost", hl=False),
            dict(group="Climate (no AC waste when stopped)", value=round(climate), unit="/25", sub=f"{S['idle_wh'] / 1000:.2f} kWh while parked > 1 min", hl=False),
            dict(group="Efficiency vs your usual", value=round(eff), unit="/25", sub=f"{whkm:.0f} vs {base:.0f} Wh/km" if base else "", hl=False)]
    worst = min(rows, key=lambda r: r["value"])
    worst["hl"] = True
    return dict(tool="trip_report", kind="whatif", headline=f"Score {score}/100 · {grade}", sub=label, text=txt,
                action=tip.split(" - ")[0] if gain(saved) >= 1 else None,
                data=dict(rows=rows, title="Score breakdown (orange = where to improve)", max=25),
                evidence=["Accelerometer / VehSpd", "Energy Ledger", "HVAC_Pwr", f"{len(parts)} trip{'s' if len(parts) > 1 else ''}"])
