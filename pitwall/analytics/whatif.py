"""What-if range simulator: change one thing about how the car is driven and recompute the
energy with the same road-load physics the Energy Ledger uses.

Supported changes
  speed   - highway cruising speed (air drag ~ v^2; AC/accessory energy per km ~ 1/v)
  ac      - AC set-point or AC off (HVAC power ~ outside temp - set-point)
  tyres   - tyre pressure (rolling resistance Crr ~ p^-0.4)
  load    - extra passengers / luggage (rolling, hills and acceleration ~ mass)

Range = usable battery energy / Wh per km. We start from the MEASURED Wh/km of your recent
driving and add only the physics-predicted change, so the baseline is real, not modelled.
"""
import re
import datetime as dt
import numpy as np
import pandas as pd

from ..config import VEH
from ..store import db
from .ledger import allocate, LINES

AC_SETPOINT_NOW = 21.0      # matches the vehicle model; a real car would read this from VHAL


def _hvac_power(amb, setpoint):
    return np.clip(150.0 * (amb - setpoint), 200.0, 1600.0)


def parse_change(q):
    """Read what the driver wants to change from the question text."""
    t = q.lower()
    nums = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)", t)]
    if re.search(r"\bac\b|air ?con|climate|a/c|cooling", t):
        if re.search(r"\boff\b|without|no ac|switch(ed)? off|turn(ed)? off", t):
            return dict(param="ac", new=None)
        temp = re.search(r"(\d{2})\s*(°|deg|degree|c\b)", t) or re.search(r"(?:to|at)\s*(\d{2})\b", t)
        return dict(param="ac", new=float(temp.group(1)) if temp else 24.0)
    if re.search(r"tyre|tire|pressure|inflat|psi", t):
        p = re.search(r"(\d{2}(?:\.\d)?)\s*psi", t) or re.search(r"(?:to|at)\s*(\d{2}(?:\.\d)?)\b", t)
        return dict(param="tyres", new=float(p.group(1)) if p else VEH["p_ref"])
    if re.search(r"passenger|people|person|friends|family|kg|luggage|load|heavier|weight", t):
        kg = re.search(r"(\d+)\s*kg", t)
        ppl = re.search(r"(\d+|one|two|three|four)\s*(extra\s*)?(passenger|people|person|friend)", t)
        words = dict(one=1, two=2, three=3, four=4)
        if kg:
            extra = float(kg.group(1))
        elif ppl:
            n = ppl.group(1)
            extra = 70.0 * (float(n) if n.isdigit() else words[n])
        else:
            extra = 140.0
        return dict(param="load", new=extra)
    # speed: "at 80 instead of 95", "slow down to 70", "drive at 100"
    sp = re.search(r"(?:at|to|drive|drove|driving|cruise|cruising|keep(?:ing)? it at)\s*(\d{2,3})\s*(?:km/?h|kmph|kph)?", t)
    old = re.search(r"(?:instead of|rather than|than|from)\s*(\d{2,3})", t)
    if sp or re.search(r"slow(er)? down|drive slower|speed|faster", t):
        new = float(sp.group(1)) if sp else (float(nums[0]) if nums else 80.0)
        return dict(param="speed", new=new, old=float(old.group(1)) if old else None)
    return dict(param="speed", new=float(nums[0]) if nums else 80.0, old=None)


def what_if(q="", start=None, end=None, change=None):
    end = end or dt.datetime.now()
    start = start or end - dt.timedelta(days=14)
    ch = change or parse_change(q)
    w = db.q("SELECT * FROM warm WHERE ts BETWEEN ? AND ? ORDER BY ts", [start, end])
    if len(w) < 600:
        return dict(tool="what_if", kind="info", headline="Not enough recent driving",
                    text="I need at least a few trips in the last two weeks to simulate a change.", data={}, evidence=[])
    al = allocate(w)
    km = al["dist_km"].sum()
    hwy = (w["road_type"] == "highway").to_numpy()
    measured = al["measured_wh"].sum() / km                     # what the car really used
    usable = VEH["usable_kwh"] * 1000
    delta_wh, now_label, new_label, extra = 0.0, "", "", ""

    if ch["param"] == "speed":
        cruise = w.loc[hwy & (w["speed"] > 50), "speed"]
        v_old = ch.get("old") or float(cruise.mean())
        v_new = ch["new"]
        k = v_new / v_old
        hw = al[hwy].sum()
        # highway air drag scales with v^2; time-based loads (AC, accessories) per km scale with 1/v
        delta_wh = hw["aero_wh"] * (k * k - 1) + (hw["hvac_wh"] + hw["aux_wh"]) * (1 / k - 1)
        hwy_km = hw["dist_km"]
        mins = (hwy_km / v_new - hwy_km / v_old) * 60 / max(km / 100, 1e-6)      # per 100 km driven
        now_label, new_label = f"Highway at {v_old:.0f} km/h (your average)" if not ch.get("old") else f"Highway at {v_old:.0f} km/h", \
            f"Highway at {v_new:.0f} km/h"
        extra = (f" Trade-off: about {abs(mins):.0f} min {'longer' if mins > 0 else 'shorter'} per 100 km "
                 f"({hwy_km / km * 100:.0f}% of your driving is highway).")
        why = "Air drag grows with the square of speed, so small speed changes matter a lot on the highway."
    elif ch["param"] == "ac":
        amb = w["ambient_t"].to_numpy()
        dts = w["ts"].diff().dt.total_seconds().fillna(1.0).clip(0, 2).to_numpy()
        new_p = np.zeros(len(w)) if ch["new"] is None else _hvac_power(amb, ch["new"])
        old_p = w["hvac_pwr"].to_numpy()
        delta_wh = float(((new_p - old_p) * dts / 3600).sum())
        now_label = f"AC as now (~{AC_SETPOINT_NOW:.0f} °C, avg {old_p.mean() / 1000:.1f} kW)"
        new_label = "AC off" if ch["new"] is None else f"AC set to {ch['new']:.0f} °C (avg {new_p.mean() / 1000:.1f} kW)"
        why = "AC energy is drawn per hour, so it costs most in slow city traffic."
        extra = f" Average outside temperature in this period: {amb.mean():.0f} °C."
    elif ch["param"] == "tyres":
        w2 = w.copy()
        for c in ("tpms_fl", "tpms_fr", "tpms_rl", "tpms_rr"):
            w2[c] = ch["new"]
        delta_wh = float(allocate(w2)["roll_wh"].sum() - al["roll_wh"].sum())
        p_now = w[["tpms_fl", "tpms_fr", "tpms_rl", "tpms_rr"]].iloc[-200:].mean()
        low = p_now.idxmin()
        now_label = f"Tyres as now ({low[-2:].upper()} at {p_now[low]:.1f} psi)"
        new_label = f"All tyres at {ch['new']:.0f} psi"
        why = "Under-inflated tyres flex more, raising rolling resistance (Crr ~ p^-0.4)."
    else:  # load
        m = VEH["mass"]
        f = (m + ch["new"]) / m
        tot = al.sum()
        delta_wh = (tot["roll_wh"] + max(tot["grade_wh"], 0) + max(tot["inertia_wh"], 0)) * (f - 1)
        now_label, new_label = "Load as usual", f"+{ch['new']:.0f} kg ({ch['new'] / 70:.0f} extra people)"
        why = "Extra mass raises rolling resistance and the energy needed to accelerate and climb."

    new_whkm = measured + delta_wh / km
    r_now, r_new = usable / measured, usable / new_whkm
    gain = r_new - r_now
    sign = "+" if gain >= 0 else "−"
    txt = (f"{new_label}: about {sign}{abs(gain):.0f} km of range ({r_now:.0f} → {r_new:.0f} km), "
           f"energy use {measured:.0f} → {new_whkm:.0f} Wh/km. {why}{extra}")
    rows = [dict(group=now_label, value=round(r_now), unit="km", sub=f"{measured:.0f} Wh/km"),
            dict(group=new_label, value=round(r_new), unit="km", sub=f"{new_whkm:.0f} Wh/km")]
    return dict(tool="what_if", kind="whatif", headline=f"{sign}{abs(gain):.0f} km range", sub=new_label, text=txt,
                data=dict(rows=rows, change=ch), evidence=["Road-load physics", "Trip ledger", "BMS V·I",
                                                           f"{km:.0f} km of recent driving"])
