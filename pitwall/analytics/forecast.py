"""Predictive maintenance: turn today's trends into dates and rupees.

  Tyres   - linear trend of each tyre's daily pressure -> days until it reaches the unsafe limit
  Brakes  - persistent unexplained energy (dragging brake) -> extra kWh and rupees per month
  Cooling - coolant pump that fell behind its commanded speed (from flight-recorder snapshots)
            + trend of daily peak cell temperature
"""
import re
import datetime as dt
import numpy as np
import pandas as pd

from ..config import VEH, RUPEES_PER_KWH, CELL_TEMP_WARN
from ..store import db

TYRE_SOON, TYRE_UNSAFE = 32.0, 25.0     # psi: "inflate soon" and "unsafe to drive"
TYRES = dict(tpms_fl="front-left", tpms_fr="front-right", tpms_rl="rear-left", tpms_rr="rear-right")
RANK = {"urgent": 0, "soon": 1, "ok": 2}


def _fit(y):
    """Least-squares slope per day and R^2."""
    x = np.arange(len(y), dtype=float)
    if len(y) < 3 or np.allclose(y, y[0]):
        return 0.0, 0.0
    k, c = np.polyfit(x, y, 1)
    pred = k * x + c
    ss = ((y - y.mean()) ** 2).sum()
    return float(k), float(1 - ((y - pred) ** 2).sum() / ss) if ss > 0 else 0.0


def tyres(now, days=14):
    d = db.q("SELECT date_trunc('day', ts) d, " + ", ".join(f"avg({c}) {c}" for c in TYRES) +
             " FROM warm WHERE ts > ? AND speed > 1 GROUP BY 1 ORDER BY 1", [now - dt.timedelta(days=days)])
    if len(d) < 4:
        return []
    out = []
    for col, name in TYRES.items():
        y = d[col].to_numpy()
        k, r2 = _fit(y)
        cur = float(y[-1])
        if k < -0.08 and r2 > 0.6:                       # a real, steady leak
            last_day = pd.Timestamp(d["d"].iloc[-1])
            days_left = (cur - TYRE_UNSAFE) / -k                 # counted from the last reading
            when = (last_day + pd.Timedelta(days=round(days_left))).date()
            days_left = (when - now.date()).days                  # ...reported from today
            status = "urgent" if cur < TYRE_SOON or days_left < 5 else "soon"
            n_fc = (pd.Timestamp(when) - last_day).days
            fc = [dict(day=(last_day + pd.Timedelta(days=i)).strftime("%d %b"), v=round(max(cur + k * i, TYRE_UNSAFE), 1))
                  for i in range(0, n_fc + 1)]
            fc[-1]["v"] = TYRE_UNSAFE                              # the forecast ends where the limit is reached
            out.append(dict(item=f"{name.capitalize()} tyre", status=status, due=when,
                            headline=f"{name.capitalize()} tyre: unsafe in ~{days_left:.0f} days ({when:%d %b})",
                            text=f"The {name} tyre is losing {-k:.1f} psi per day (trend fits {r2 * 100:.0f}% of the readings). "
                                 f"It is at {cur:.1f} psi now and will reach the unsafe {TYRE_UNSAFE:.0f} psi in about "
                                 f"{days_left:.0f} days ({when:%a %d %b}). A steady leak like this usually means a slow puncture - "
                                 f"have it checked, not just inflated.",
                            chart=dict(series=[dict(day=pd.Timestamp(t).strftime("%d %b"), v=round(float(v), 1)) for t, v in zip(d["d"], y)],
                                       forecast=fc, threshold=dict(v=TYRE_UNSAFE, label="unsafe"),
                                       highlight=[dict(day=fc[-1]["day"], label="reaches 25 psi")],
                                       unit=f"{name} tyre pressure (psi) · dotted = forecast")))
        elif cur < TYRE_SOON:
            out.append(dict(item=f"{name.capitalize()} tyre", status="soon", due=now.date(),
                            headline=f"{name.capitalize()} tyre low ({cur:.1f} psi)",
                            text=f"The {name} tyre is at {cur:.1f} psi; recommended is {VEH['p_ref']:.0f} psi."))
    return out


def brakes(now):
    led = db.q("SELECT * FROM ledger ORDER BY start_ts")
    if len(led) < 12:
        return []
    led["unx_km"] = led["unexplained_wh"] / led["distance_km"]
    n0 = max(8, len(led) // 3)
    mu, sd = led["unx_km"][:n0].mean(), led["unx_km"][:n0].std()
    recent = led[led["start_ts"] > now - dt.timedelta(days=5)]
    if recent.empty:
        return []
    extra = recent["unx_km"].mean() - mu
    if extra < 3 * sd / np.sqrt(max(len(recent), 1)) or extra < 5:
        return []
    km_day = led[led["start_ts"] > now - dt.timedelta(days=14)]["distance_km"].sum() / 14
    kwh_month = extra * km_day * 30 / 1000
    rupees = kwh_month * RUPEES_PER_KWH
    range_lost = VEH["usable_kwh"] * 1000 / (recent["measured_wh"].sum() / recent["distance_km"].sum() - extra) - \
        VEH["usable_kwh"] * 1000 / (recent["measured_wh"].sum() / recent["distance_km"].sum())
    return [dict(item="Rear-left brake", status="soon", due=now.date(), rupees=rupees,
                 headline=f"Dragging brake costing ~₹{rupees:.0f}/month",
                 text=f"About {extra:.0f} Wh/km more than physics explains on recent trips - a dragging rear-left brake. "
                      f"At your {km_day:.0f} km/day that is {kwh_month:.0f} kWh/month (~₹{rupees:.0f} at ₹{RUPEES_PER_KWH:g}/kWh) "
                      f"and about {range_lost:.0f} km of range per charge. Left alone, pads and disc wear faster and the "
                      f"wheel runs hot.")]


def cooling(now):
    out = []
    ev = db.q("SELECT id, ts FROM events WHERE type='BMS_OVERTEMP' AND ts > ? ORDER BY ts DESC", [now - dt.timedelta(days=30)])
    for e in ev.itertuples():
        s = db.q("SELECT cell_temp_max t, pump_rpm p FROM snapshots WHERE event_id = ? AND cell_temp_max > 35", [int(e.id)])
        if s.empty:
            continue
        expected = VEH["pump_rpm_max"] * (0.3 + 0.7 * np.clip((s["t"] - 30) / 15, 0, 1))
        ratio = float((s["p"] / expected).min())
        if ratio < 0.8:
            out.append(dict(item="Coolant pump", status="urgent", due=pd.Timestamp(e.ts).date(),
                            headline=f"Coolant pump inspection pending since {pd.Timestamp(e.ts):%d %b}",
                            text=f"On {pd.Timestamp(e.ts):%d %b} the pump delivered only {ratio * 100:.0f}% of the flow the "
                                 f"controller asked for, and the battery overheated. It can happen again on the next long, "
                                 f"hot climb - get the pump checked before a highway or ghat trip."))
            break
    pk = db.q("SELECT date_trunc('day', ts) d, max(cell_temp_max) t FROM warm WHERE ts > ? GROUP BY 1 ORDER BY 1",
              [now - dt.timedelta(days=14)])
    if len(pk) >= 5:
        k, r2 = _fit(pk["t"].to_numpy())
        if k > 0.3 and r2 > 0.5:
            out.append(dict(item="Battery temperature", status="soon", due=now.date(),
                            headline=f"Battery peaks rising {k:.1f} °C/day",
                            text=f"Daily peak cell temperature is rising by about {k:.1f} °C per day - check cooling."))
    return out


def forecast(q="", now=None):
    now = now or dt.datetime.now()
    t = q.lower()
    focus = "tyre" if re.search(r"tyre|tire|flat|puncture|pressure", t) else \
            "brake" if re.search(r"brake|drag|costing|cost me|money|rupee|₹|wast", t) else \
            "cool" if re.search(r"cool|pump|overheat|temperature", t) else None
    items = tyres(now) + brakes(now) + cooling(now)
    if focus:
        sel = [i for i in items if focus in i["item"].lower() or (focus == "cool" and "battery" in i["item"].lower())]
        if not sel:
            what = {"tyre": "tyres", "brake": "brakes", "cool": "cooling system"}[focus]
            return dict(tool="forecast", kind="value", headline=f"No {what} issues predicted",
                        text=f"Recent data shows no worsening trend for the {what}.", data={}, evidence=["14-day trends"])
        items = sel
    items.sort(key=lambda i: (RANK[i["status"]], i["due"]))
    if not items:
        return dict(tool="forecast", kind="value", headline="Nothing needs attention",
                    text="No worsening trends in tyres, brakes or cooling over the last two weeks.", data={},
                    evidence=["14-day trends", "Trip ledger", "Flight-recorder snapshots"])
    top = items[0]
    head = top["headline"] if (focus or len(items) == 1) else \
        f"{len(items)} things need attention · {sum(i['status'] == 'urgent' for i in items)} urgent"
    single = bool(focus) or len(items) == 1
    data = {} if single else dict(items=[dict(status=i["status"], title=i["headline"], desc=i["text"]) for i in items])
    if top.get("chart"):
        data.update(top["chart"])
    sub = {"urgent": "URGENT", "soon": "SOON", "ok": "OK"}[top["status"]] if single else None
    return dict(tool="forecast", kind="forecast", headline=head, sub=sub,
                text=top["text"] if single else f"Start with: {top['headline'][0].lower() + top['headline'][1:]}. Ranked by urgency, then due date.",
                action={"urgent": "Book a service visit", "soon": "Plan a check this week"}[top["status"]] if top["status"] != "ok" else None,
                data=data, evidence=["14-day trends (least squares)", "Trip ledger", "TPMS", "Flight-recorder snapshots"])
