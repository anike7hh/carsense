"""'Can I make it?' trip planner.

Energy needed = distance x (your own recent Wh/km for city and highway), with the highway part
re-scaled for the speed you plan to drive (air drag ~ v^2, AC/accessories per km ~ 1/v).
Compared with the energy in the battery right now, keeping a 10 % arrival reserve.
"""
import re
import datetime as dt
import numpy as np

from ..config import VEH
from ..store import db

RESERVE = 10.0          # % battery we want left on arrival
FAST_CHARGER_KW = 30.0  # for "charge for X minutes first"

# Approximate road distances from Bengaluru (km) - offline lookup, no maps or internet needed
PLACES = {
    "mysore": 145, "mysuru": 145, "tumkur": 70, "tumakuru": 70, "hosur": 40, "kolar": 70, "nandi hills": 60,
    "airport": 40, "kempegowda airport": 40, "electronic city": 25, "whitefield": 20, "chikmagalur": 245,
    "chikkamagaluru": 245, "coorg": 250, "madikeri": 250, "ooty": 270, "chennai": 345, "mangalore": 350,
    "mangaluru": 350, "hampi": 340, "hyderabad": 570, "pondicherry": 310, "puducherry": 310, "shimoga": 290,
    "shivamogga": 290, "hassan": 185, "mandya": 100, "ramanagara": 50, "channapatna": 60, "kanakapura": 55,
    "davangere": 265, "goa": 560, "kochi": 550, "wayanad": 280, "bandipur": 220, "sakleshpur": 220,
}
INTERCITY_HWY_SHARE = 0.85


def parse_trip(q):
    t = q.lower()
    km = re.search(r"(\d+(?:\.\d+)?)\s*(?:km|kms|kilomet)", t)
    place = next((p for p in sorted(PLACES, key=len, reverse=True) if p in t), None)
    dist = float(km.group(1)) if km else (PLACES[place] if place else None)
    if re.search(r"round ?trip|and back|return", t) and dist:
        dist *= 2
    if re.search(r"\bcity\b|town|traffic|within bangalore|in bangalore", t) and not re.search(r"highway|expressway", t):
        hwy = 0.1
    elif re.search(r"highway|expressway|motorway|intercity", t) or place:
        hwy = INTERCITY_HWY_SHARE
    else:
        hwy = 0.5
    sp = re.search(r"(?:at|averag\w*|cruis\w*|doing)\s*(\d{2,3})\s*(?:km/?h|kmph|kph)?", t)
    return dict(dist=dist, place=place, hwy=hwy, speed=float(sp.group(1)) if sp else None)


def _rates(now, days=14):
    """Measured Wh/km for city and highway + the parts that change with speed."""
    r = db.q("SELECT r.road_type, sum(r.distance_km) km, sum(r.measured_wh) wh, sum(r.aero_wh) aero, "
             "sum(r.hvac_wh + r.aux_wh) timed FROM ledger_road r JOIN ledger l USING (trip_id) "
             "WHERE l.start_ts > ? GROUP BY 1", [now - dt.timedelta(days=days)]).set_index("road_type")
    v = db.q("SELECT avg(speed) v FROM warm WHERE road_type='highway' AND speed > 50 AND ts > ?",
             [now - dt.timedelta(days=days)])["v"][0]
    return r, float(v)


def _whkm(r, v_cruise, v_plan, hwy_share):
    city = r.loc["city", "wh"] / r.loc["city", "km"]
    h = r.loc["highway"]
    k = v_plan / v_cruise
    hwy = (h["wh"] + h["aero"] * (k * k - 1) + h["timed"] * (1 / k - 1)) / h["km"]
    return hwy_share * hwy + (1 - hwy_share) * city


def can_i_make_it(q="", now=None):
    now = now or dt.datetime.now()
    trip = parse_trip(q)
    if not trip["dist"]:
        return dict(tool="can_i_make_it", kind="info", headline="How far is the trip?",
                    text="Tell me the distance or the place, e.g. 'Can I make 120 km on the highway?' or 'Can I reach Mysore?'",
                    data={}, evidence=[])
    r, v_cruise = _rates(now)
    if not {"city", "highway"} <= set(r.index):
        return dict(tool="can_i_make_it", kind="info", headline="Not enough recent driving",
                    text="I need some recent city and highway trips to estimate your energy use.", data={}, evidence=[])
    soc = float(db.q("SELECT soc FROM warm ORDER BY ts DESC LIMIT 1")["soc"][0])
    usable = VEH["usable_kwh"] * 1000
    d, hs = trip["dist"], trip["hwy"]

    def arrival(v):
        return soc - d * _whkm(r, v_cruise, v, hs) / usable * 100

    v_plan = trip["speed"] or round(v_cruise)
    arr = arrival(v_plan)
    where = trip["place"].title() if trip["place"] else f"{d:.0f} km"
    speeds = sorted({70, 80, 90, 100, int(v_plan)})
    rows = []
    for sp_ in speeds:
        a = arrival(sp_)
        lab = f"at {sp_} km/h" + (" (your usual)" if sp_ == round(v_cruise) and not trip["speed"] else "") + \
              (" (planned)" if trip["speed"] and sp_ == int(v_plan) else "")
        rows.append(dict(group=lab, value=max(round(a), 0), unit="%", hl=sp_ == int(v_plan),
                         sub=f"{_whkm(r, v_cruise, sp_, hs):.0f} Wh/km" + ("" if RESERVE - a < 0.5 else f" · short by {RESERVE - a:.0f}%")))

    need = d * _whkm(r, v_cruise, v_plan, hs) / usable * 100
    basis = (f" Based on your own recent energy use ({r.loc['city', 'wh'] / r.loc['city', 'km']:.0f} Wh/km city, "
             f"{r.loc['highway', 'wh'] / r.loc['highway', 'km']:.0f} Wh/km highway), keeping a {RESERVE:.0f}% reserve.")
    trip_txt = f"{where} ({d:.0f} km, about {hs * 100:.0f}% highway) needs about {need:.0f}% of the battery at {v_plan:.0f} km/h; you have {soc:.0f}%."
    action = None
    if arr >= RESERVE + 5:
        head = f"Yes - arrive with ~{arr:.0f}%"
        txt = f"{trip_txt} You'll arrive with about {arr:.0f}%."
    elif arr >= RESERVE:
        head = f"Yes, just - arrive with ~{arr:.0f}%"
        txt = f"{trip_txt} You'll arrive with about {arr:.0f}% - little margin."
        action = "Keep the AC moderate and avoid high speeds"
    else:
        ok_speeds = [s_ for s_ in range(60, int(v_plan) + 1, 5) if arrival(s_) >= RESERVE]
        if ok_speeds:
            vs = max(ok_speeds)
            head = f"Only if you slow to {vs} km/h"
            txt = (f"{trip_txt} At {v_plan:.0f} km/h you'd arrive with {max(arr, 0):.0f}%, below the {RESERVE:.0f}% reserve; "
                   f"at {vs} km/h you'd arrive with {arrival(vs):.0f}%.")
            action = f"Cruise at {vs} km/h or less on the highway"
            if all(not x["group"].startswith(f"at {vs} ") for x in rows):
                a_ = arrival(vs)
                rows.append(dict(group=f"at {vs} km/h", value=max(round(a_), 0), unit="%", sub=f"{_whkm(r, v_cruise, vs, hs):.0f} Wh/km"))
            for x in rows:
                x["hl"] = x["group"].startswith(f"at {vs} ")
                if x["hl"]:
                    x["group"] += " (recommended)"
            rows.sort(key=lambda x: int(x["group"].split()[1]))
        else:
            need_kwh = (RESERVE - arrival(60)) / 100 * usable / 1000
            mins = need_kwh / FAST_CHARGER_KW * 60
            head = f"No - charge ~{need_kwh:.0f} kWh first"
            txt = (f"{trip_txt} Even driving gently you'd run short, so add about {need_kwh:.0f} kWh "
                   f"(~{mins:.0f} min on a {FAST_CHARGER_KW:.0f} kW fast charger) before leaving.")
            action = f"Charge ~{mins:.0f} min on a fast charger before leaving"
    txt += basis
    if trip["place"]:
        txt += " Distance is an approximate road distance from Bengaluru."
    return dict(tool="can_i_make_it", kind="whatif", headline=head, sub=f"{where} · battery {soc:.0f}% now", text=txt,
                action=action, data=dict(rows=rows, title="Battery left on arrival"),
                evidence=["BMS SoC", "Your recent Wh/km (city/highway)", "Road-load physics", f"{d:.0f} km"])
