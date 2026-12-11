"""The tools the router (or the SLM) can call. Every number comes from the database.

Each tool returns a dict:
  {tool, headline, text, kind, data, evidence, action?}
'kind' tells the UI how to draw the card (bars, list, timeline, compare, value).
"""
import json
import datetime as dt
import numpy as np
import pandas as pd

from ..config import VEH, CELL_TEMP_WARN
from ..store import db
from ..store.db import SIGNAL_INFO
from .ledger import LINES, LINE_NAMES, allocate, crr_vec
from ..llm.graphs import pick_marks


def _ts(x):
    return pd.Timestamp(x).to_pydatetime() if x is not None else None


def _fmt_day(t):
    return pd.Timestamp(t).strftime("%a %d %b")


def _fmt_time(t):
    return pd.Timestamp(t).strftime("%d %b %H:%M")


def data_range():
    r = db.q("SELECT min(ts) a, max(ts) b FROM warm")
    return r["a"][0], r["b"][0]


# ---------------------------------------------------------------- query
def query(signal, agg="avg", start=None, end=None, road_type=None, plot=False, highlight=None, highlight_q=""):
    if signal not in SIGNAL_INFO:
        return _fail(f"I don't know the signal '{signal}'.")
    name, unit = SIGNAL_INFO[signal]
    where, p = ["ts BETWEEN ? AND ?"], [_ts(start), _ts(end)]
    if road_type:
        where.append("road_type = ?"); p.append(road_type)
    if signal == "speed":
        where.append("speed > 1")
    w = " AND ".join(where)
    if agg in ("max", "min"):
        df = db.q(f"SELECT ts, {signal} v FROM warm WHERE {w} ORDER BY {signal} {'DESC' if agg == 'max' else 'ASC'} LIMIT 1", p)
        if df.empty:
            return _nodata(start, end)
        v, when = df["v"][0], df["ts"][0]
        txt = f"{'Highest' if agg == 'max' else 'Lowest'} {name.lower()}: {v:.1f} {unit} on {_fmt_time(when)}."
    elif agg == "last":
        df = db.q(f"SELECT ts, {signal} v FROM warm WHERE {w} ORDER BY ts DESC LIMIT 1", p)
        if df.empty:
            return _nodata(start, end)
        v, when = df["v"][0], df["ts"][0]
        txt = f"Latest {name.lower()}: {v:.1f} {unit} ({_fmt_time(when)})."
    else:
        df = db.q(f"SELECT avg({signal}) v, count(*) n FROM warm WHERE {w}", p)
        if df["n"][0] == 0:
            return _nodata(start, end)
        v = df["v"][0]
        txt = f"Average {name.lower()} from {_fmt_day(start)} to {_fmt_day(end)}: {v:.1f} {unit}."
    res = dict(tool="query", kind="value", headline=f"{v:.1f} {unit}", text=txt,
               data=dict(value=float(v), unit=unit, signal=signal), evidence=[signal, f"{_fmt_day(start)}–{_fmt_day(end)}"])
    # Time-series view only when the question asks for it (see llm/graphs.py)
    if plot:
        span_h = (pd.Timestamp(end) - pd.Timestamp(start)).total_seconds() / 3600
        mode = highlight or {"max": "max", "min": "min"}.get(agg, "both")
        fn = "max" if mode in ("max", "rise", "start_rise") and agg != "avg" else "min" if mode in ("min", "fall", "start_fall") and agg != "avg" else \
             {"max": "max", "min": "min"}.get(agg, "avg")
        if span_h > 48:
            bucket, fmt, per = "date_trunc('day', ts)", "%d %b", "daily"
        else:
            bucket, fmt, per = "time_bucket(INTERVAL 15 MINUTE, ts)", "%d %b %H:%M", "15-minute"
        ser = db.q(f"SELECT {bucket} b, {fn}({signal}) v FROM warm WHERE {w} GROUP BY 1 ORDER BY 1", p)
        if len(ser) >= 2:
            days = [pd.Timestamp(b).strftime(fmt) for b in ser["b"]]
            vals = [round(float(x), 1) for x in ser["v"]]
            marks = [dict(day=days[i], label=lab) for i, lab in pick_marks(days, vals, mode)]
            stat = dict(max="peak", min="lowest", avg="average")[fn]
            res.update(kind="series", data=dict(series=[dict(day=d, v=v) for d, v in zip(days, vals)], highlight=marks,
                                                unit=f"{per} {stat} · {name} ({unit})", value=float(v)))
            m0 = marks[0]
            res["text"] = txt + f" Chart: {per} {stat} values ({len(vals)} points); {m0['label']}: {m0['day']}."
            if "when" in str(highlight_q).lower() or mode in ("fall", "rise", "start_fall", "start_rise"):
                val = dict(zip(days, vals))[m0["day"]]
                res["headline"] = f"{m0['day']}: {val} {unit}"
                res["sub"] = m0["label"]
                res["text"] = f"{name}: {m0['label']} on {m0['day']} ({val} {unit}). " + txt
    return res


# ---------------------------------------------------------------- events
EVENT_NAMES = {"ADAS_DISENGAGE": "ADAS disengagement", "BMS_OVERTEMP": "battery over-temperature warning", "DTC": "diagnostic trouble code",
               "ALERT": "CarSense alert"}
REASONS = {"RAIN_LANE_CONF_LOW": "lane lines not visible in rain", "DRIVER_OVERRIDE": "driver took over (steering input)",
           "FADED_LANE_MARKINGS": "faded lane markings"}


def events(type="ADAS_DISENGAGE", start=None, end=None, plot=False):
    df = db.q("SELECT e.id, e.ts, e.type, e.source, e.details, e.trip_id, f.lane_score, f.verdict FROM events e "
              "LEFT JOIN frames f ON f.event_id = e.id WHERE e.type = ? AND e.ts BETWEEN ? AND ? ORDER BY e.ts",
              [type, _ts(start), _ts(end)])
    name = EVENT_NAMES.get(type, type)
    period = _fmt_day(start) if pd.Timestamp(start).date() == pd.Timestamp(end).date() else f"{_fmt_day(start)} – {_fmt_day(end)}"
    if df.empty:
        return dict(tool="events", kind="list", headline=f"No {name}s", text=f"No {name}s recorded for {period}.",
                    data=dict(items=[]), evidence=["event log", period])
    items = []
    for _, r in df.iterrows():
        d = json.loads(r["details"] or "{}")
        if type == "ADAS_DISENGAGE":
            desc = f"{REASONS.get(d.get('reason'), d.get('reason'))} at {d.get('speed_kmh', 0):.0f} km/h"
        elif type == "DTC":
            desc = f"{d.get('code')} – {d.get('text')}"
        elif type == "ALERT":
            desc = d.get("headline") or (f"predicted the overheat {d['lead_min']:.0f} min before the battery warning" if "lead_min" in d else "alert")
        else:
            desc = ", ".join(f"{k}={v}" for k, v in d.items())
        it = dict(time=pd.Timestamp(r["ts"]).strftime("%d %b %H:%M"), desc=desc, raw=d)
        if type == "ADAS_DISENGAGE" and isinstance(r["verdict"], str):
            it.update(frame=int(r["id"]), lane=f"camera: lane lines {r['verdict']} ({r['lane_score']:.0f}/100)")
            it["desc"] = desc + f" · {it['lane']}"
        items.append(it)
    n = len(items)
    txt = f"{n} {name}{'s' if n != 1 else ''} on {period}."
    if type == "ADAS_DISENGAGE":
        reasons = pd.Series([i["raw"].get("reason") for i in items]).value_counts()
        top = reasons.index[0]
        if reasons.iloc[0] > 1:
            txt += f" Most common cause: {REASONS.get(top, top)} ({reasons.iloc[0]} of {n})."
        elif n > 1:
            txt += " Causes: " + "; ".join(REASONS.get(r, r) for r in reasons.index) + "."
        cam = [i for i in items if "lane" in i]
        if cam:                                   # does the front camera agree with what the ADAS reported?
            lane_reason = [i for i in cam if i["raw"].get("reason") in ("RAIN_LANE_CONF_LOW", "FADED_LANE_MARKINGS")]
            agree = sum("not visible" in i["lane"] or "faint" in i["lane"] for i in lane_reason)
            clear_override = sum("clearly visible" in i["lane"] for i in cam if i["raw"].get("reason") == "DRIVER_OVERRIDE")
            parts = []
            if lane_reason:
                parts.append(f"the front camera confirms the lane lines were hard to see in {agree} of {len(lane_reason)} lane-related cases")
            if clear_override:
                parts.append(f"in {clear_override} driver take-over{'s' if clear_override > 1 else ''} the lanes were clearly visible, "
                             f"so lane assist was working and the driver chose to steer")
            if parts:
                txt += " Camera check: " + "; ".join(parts) + "."
                if lane_reason and agree < len(lane_reason):
                    txt += " Where the camera saw clear lines but ADAS reported low confidence, have the camera calibration checked."
    data = dict(items=items)
    days = pd.date_range(pd.Timestamp(start).normalize(), pd.Timestamp(end).normalize(), freq="D")
    if plot and len(days) >= 2:                          # per-day count chart, only when asked for
        cnt = pd.to_datetime(df["ts"]).dt.normalize().value_counts()
        series = [dict(day=d.strftime("%d %b"), v=int(cnt.get(d, 0))) for d in days]
        busiest = max(series, key=lambda x: x["v"])
        data.update(series=series, highlight=[dict(day=busiest["day"], label="busiest day")], unit=f"{name}s per day")
    return dict(tool="events", kind="list", headline=f"{n} {name}{'s' if n != 1 else ''}", text=txt,
                data=data, evidence=(["SOME/IP ADAS events", "Front camera (event frames)", "Wiper", "SteerTorque", period] if type == "ADAS_DISENGAGE"
                          else ["event log", period]))


# ---------------------------------------------------------------- energy ledger
def _window(start, end):
    led = db.q("SELECT * FROM ledger WHERE start_ts BETWEEN ? AND ?", [_ts(start), _ts(end)])
    if led.empty or led["distance_km"].sum() < 1:
        return None
    km = led["distance_km"].sum()
    per = {k: led[k].sum() / km for k in LINES + ["unexplained_wh", "measured_wh"]}
    hw = db.q("SELECT avg(speed) s FROM warm WHERE road_type='highway' AND speed > 40 AND ts BETWEEN ? AND ?", [_ts(start), _ts(end)])["s"][0]
    tp = db.q("SELECT avg(tpms_fl) fl, avg(tpms_fr) fr, avg(tpms_rl) rl, avg(tpms_rr) rr, avg(ambient_t) amb, avg(hvac_pwr) hv, "
              "avg(wheel_temp_rl - ambient_t) wt FROM warm WHERE ts BETWEEN ? AND ? AND speed > 1", [_ts(start), _ts(end)]).iloc[0]
    return dict(per=per, km=km, trips=len(led), hwy=hw, tyres=tp[["fl", "fr", "rl", "rr"]].to_dict(), amb=tp["amb"], hvac=tp["hv"], wheel_dt=tp["wt"])


def ledger_explain(a_start, a_end, b_start, b_end):
    A, B = _window(a_start, a_end), _window(b_start, b_end)
    if not A or not B:
        return _fail("I don't have enough driving data in one of the two periods to compare.")
    usable = VEH["usable_kwh"] * 1000
    ra, rb = usable / A["per"]["measured_wh"], usable / B["per"]["measured_wh"]
    keys = LINES + ["unexplained_wh"]
    diff = {k: B["per"][k] - A["per"][k] for k in keys}
    total = B["per"]["measured_wh"] - A["per"]["measured_wh"]
    pos = {k: v for k, v in diff.items() if v > 0.3}
    pos_sum = sum(pos.values()) or 1.0
    causes = sorted(pos.items(), key=lambda kv: -kv[1])
    bars, sentences = [], []
    for k, v in causes:
        share = v / pos_sum
        bars.append(dict(label=LINE_NAMES[k], key=k, wh_km=round(v, 1), share=round(share * 100)))
        if k == "hvac_wh":
            sentences.append(f"the AC is working harder in hotter weather (outside {A['amb']:.0f}→{B['amb']:.0f} °C, AC {A['hvac'] / 1000:.1f}→{B['hvac'] / 1000:.1f} kW)")
        elif k == "aero_wh":
            sentences.append(f"faster highway driving adds air drag, which grows with speed² ({A['hwy']:.0f}→{B['hwy']:.0f} km/h average)")
        elif k == "roll_wh":
            worst = min(B["tyres"], key=B["tyres"].get)
            sentences.append(f"the {worst.upper()} tyre is under-inflated ({B['tyres'][worst]:.1f} psi vs 36), raising rolling resistance")
        elif k == "unexplained_wh":
            sentences.append(f"{v:.0f} Wh/km is not explained by physics – the rear-left wheel runs {B['wheel_dt'] - A['wheel_dt']:.0f} °C hotter than before, a possible dragging brake")
        elif k == "inertia_wh":
            sentences.append("more hard acceleration and braking")
        elif k == "grade_wh":
            sentences.append("more hill climbing")
    # actionable fix: tyres back to spec
    action = None
    p_now = np.array(list(B["tyres"].values()))
    if p_now.min() < VEH["p_ref"] - 2:
        roll_fixed = B["per"]["roll_wh"] * VEH["crr0"] / float(np.mean(crr_vec(p_now)))
        saved = B["per"]["roll_wh"] - roll_fixed
        gain = usable / (B["per"]["measured_wh"] - saved) - rb
        if gain >= 5:                     # only suggest it when it's worth the driver's time
            action = f"Inflate tyres to 36 psi: about +{gain:.0f} km range"
    if "unexplained_wh" in pos and pos["unexplained_wh"] > 8:
        action = (action + " · " if action else "") + "Have the rear-left brake checked"
    txt = (f"Your estimated range fell from {ra:.0f} km to {rb:.0f} km ({(rb - ra) / ra * 100:+.0f}%). "
           f"Energy use rose {total:+.0f} Wh/km. Main causes: " + "; ".join(f"{s} ({b['share']}%)" for s, b in zip(sentences, bars)) + ".")
    return dict(tool="ledger_explain", kind="bars", headline=f"Range {ra:.0f} → {rb:.0f} km", sub=f"{(rb - ra) / ra * 100:+.0f}%",
                text=txt, action=action, data=dict(bars=bars, a=A["per"], b=B["per"], range_a=ra, range_b=rb),
                evidence=["BMS V·I", "HVAC_Pwr", "VehSpd", "TPMS ×4", "WheelTemp_RL", f"{A['trips'] + B['trips']} trips"])


# ---------------------------------------------------------------- trend
def trend(metric="wh_per_km", start=None, end=None, find="max_drop"):
    led = db.q("SELECT * FROM ledger WHERE start_ts BETWEEN ? AND ? ORDER BY start_ts", [_ts(start), _ts(end)])
    if len(led) < 3:
        return _nodata(start, end)
    led["day"] = pd.to_datetime(led["start_ts"]).dt.normalize()
    daily = led.groupby("day")[LINES + ["unexplained_wh", "measured_wh", "distance_km"]].sum()
    today = pd.Timestamp(dt.date.today())
    if len(daily) > 6 and daily.index[-1] >= today:   # today isn't finished yet - judge trends on complete days only
        daily = daily[daily.index < today]
    per = daily.div(daily["distance_km"], axis=0)
    s = per["measured_wh"]
    if find == "best":
        return _best_day(s, led, per)
    # Change-point: the day consumption STEPPED UP and stayed up (mean of the 5 days from that day vs the 5 days before).
    # Far more robust than the single worst day, which jumps around with weather and traffic noise.
    K = 5
    cand = {}
    for i in range(min(3, len(s) - 1), len(s) - 1):
        b, a = s.iloc[max(0, i - K):i].mean(), s.iloc[i:i + K].mean()
        cand[s.index[i]] = (a / b - 1, b, a, i)
    if not cand:
        return _nodata(start, end)
    day = max(cand, key=lambda d: cand[d][0])
    jump, b_avg, a_avg, i = cand[day]
    prev = per.iloc[max(0, i - K):i].mean()
    after = per.iloc[i:i + K].mean()
    d = (after - prev)[LINES + ["unexplained_wh"]].sort_values(ascending=False)
    top, second = d.index[0], d.index[1]
    ev = db.q("SELECT type FROM events WHERE ts::DATE = ?", [day.date()])
    extra = ""
    if "BMS_OVERTEMP" in set(ev["type"]):
        extra = " A battery over-temperature warning also happened that day."
    txt = (f"The largest efficiency drop began on {_fmt_day(day)}: energy use stepped up from {b_avg:.0f} Wh/km (the {K} days before) "
           f"to {a_avg:.0f} Wh/km ({jump * 100:+.0f}%) and stayed there. Main cause: {LINE_NAMES[top]} (+{d[top]:.0f} Wh/km), then "
           f"{LINE_NAMES[second]} (+{d[second]:.0f} Wh/km).{extra}")
    series = [dict(day=i.strftime("%d %b"), v=round(float(v), 1)) for i, v in s.items()]
    return dict(tool="trend", kind="series", headline=f"Biggest drop: {_fmt_day(day)}", sub=f"{jump * 100:+.0f}% Wh/km",
                text=txt, data=dict(series=series, highlight=[dict(day=day.strftime("%d %b"), label="efficiency drop starts")],
                                    unit="energy use per day (Wh/km) - higher = less efficient"),
                evidence=["Trip ledger", "BMS V·I", "Grade (IMU)", f"{len(per)} days"])


def _best_day(s, led, per):
    day = s.idxmin()
    txt = (f"Your most efficient day was {_fmt_day(day)}: {s[day]:.0f} Wh/km, vs {s.mean():.0f} Wh/km on average "
           f"({(s[day] / s.mean() - 1) * 100:+.0f}%).")
    series = [dict(day=i.strftime("%d %b"), v=round(float(v), 1)) for i, v in s.items()]
    return dict(tool="trend", kind="series", headline=f"Most efficient: {_fmt_day(day)}", sub=f"{s[day]:.0f} Wh/km", text=txt,
                data=dict(series=series, highlight=[dict(day=day.strftime("%d %b"), label="most efficient")],
                          unit="energy use per day (Wh/km) - lower = more efficient"),
                evidence=["Trip ledger", "BMS V·I", f"{len(per)} days"])


# ---------------------------------------------------------------- compare
def compare(metric="wh_per_km", group_by="road_type", start=None, end=None):
    g = db.q("SELECT r.road_type, sum(r.distance_km) dist_km, sum(r.measured_wh) measured_wh, "
             + ", ".join(f"sum(r.{k}) {k}" for k in LINES) +
             " FROM ledger_road r JOIN ledger l USING (trip_id) WHERE l.start_ts BETWEEN ? AND ? GROUP BY 1",
             [_ts(start), _ts(end)]).set_index("road_type")
    if g.empty:
        return _nodata(start, end)
    per = g.div(g["dist_km"], axis=0)
    rows = []
    for rt in ("city", "highway"):
        if rt in per.index:
            rows.append(dict(group=rt, wh_km=round(per.loc[rt, "measured_wh"], 1), km=round(g.loc[rt, "dist_km"], 0),
                             parts={LINE_NAMES[k]: round(per.loc[rt, k], 1) for k in LINES}))
    if len(rows) < 2:
        return _fail("I only have one kind of driving in that period.")
    c, h = rows
    hi, lo = (c, h) if c["wh_km"] > h["wh_km"] else (h, c)
    pc, ph = c["parts"], h["parts"]
    txt = (f"City driving used {c['wh_km']:.0f} Wh/km and highway {h['wh_km']:.0f} Wh/km – {hi['group']} costs "
           f"{(hi['wh_km'] / lo['wh_km'] - 1) * 100:.0f}% more. On the highway, air drag dominates ({ph['Aerodynamic drag (speed)']:.0f} vs "
           f"{pc['Aerodynamic drag (speed)']:.0f} Wh/km in the city). In the city, stop-go braking ({pc['Acceleration & braking']:.0f} Wh/km) "
           f"and AC running per slow kilometre ({pc['AC / heater']:.0f} vs {ph['AC / heater']:.0f} Wh/km) add up.")
    return dict(tool="compare", kind="compare", headline=f"City {c['wh_km']:.0f} vs Highway {h['wh_km']:.0f} Wh/km", text=txt,
                data=dict(rows=rows), evidence=["BMS V·I", "Road type (SOME/IP nav)", "VehSpd", f"{c['km'] + h['km']:.0f} km"])


# ---------------------------------------------------------------- before_event
def before_event(type="BMS_OVERTEMP", seconds=600, which="last"):
    ev = db.q("SELECT * FROM events WHERE type = ? ORDER BY ts DESC", [type])
    if ev.empty:
        return _fail(f"No {EVENT_NAMES.get(type, type)} found in the stored history.")
    e = ev.iloc[0]
    t0 = pd.Timestamp(e["ts"])
    snap = db.q("SELECT * FROM snapshots WHERE event_id = ? ORDER BY ts", [int(e["id"])])
    if snap.empty:
        snap = db.q("SELECT * FROM warm WHERE ts BETWEEN ? AND ? ORDER BY ts", [t0 - pd.Timedelta(seconds=seconds), t0])
    snap = snap[(snap["ts"] >= t0 - pd.Timedelta(seconds=seconds)) & (snap["ts"] <= t0) & (snap["cell_temp_max"] > 1)].reset_index(drop=True)
    rel = (snap["ts"] - t0).dt.total_seconds()
    pts = []

    def first(mask):
        idx = np.where(mask)[0]
        return int(idx[0]) if len(idx) else None

    k = first((snap["grade"] > 3).to_numpy())
    if k is not None:
        pts.append((rel[k], f"{'already on a' if k == 0 else 'start of a'} steep climb ({snap['grade'][k]:.0f}% grade) at {snap['speed'][k]:.0f} km/h, {snap['ambient_t'][k]:.0f} °C outside"))
    k = first((snap["pack_i"].rolling(10, min_periods=1).mean() > 90).to_numpy())
    if k is not None:
        pts.append((rel[k], f"battery current high and sustained ({snap['pack_i'].iloc[k:].mean():.0f} A average)"))
    pump = snap["pump_rpm"].to_numpy()
    temp = snap["cell_temp_max"].to_numpy()
    # physics check: the pump controller should command more flow as cells heat up
    expected = VEH["pump_rpm_max"] * (0.3 + 0.7 * np.clip((temp - 30.0) / 15.0, 0, 1))
    k = first((pump < 0.8 * expected) & (temp > 35))     # only meaningful once cooling is actually needed
    pump_fault = k is not None
    if pump_fault:
        pts.append((rel[k], f"coolant pump falls behind: {pump[k]:.0f} rpm vs {expected[k]:.0f} rpm the controller should deliver at "
                            f"{temp[k]:.0f} °C (ends at {pump[-1]:.0f} rpm, {pump[-1] / expected[-1] * 100:.0f}% of required)"))
    k = first(temp > CELL_TEMP_WARN - 4)
    if k is not None:
        pts.append((rel[k], f"max cell temperature passes {temp[k]:.0f} °C"))
    al = db.q("SELECT ts, details FROM events WHERE type='ALERT' AND ts BETWEEN ? AND ? AND details LIKE '%overheat%' ORDER BY ts LIMIT 1",
              [t0 - pd.Timedelta(seconds=seconds), t0])
    if len(al):
        pts.append(((pd.Timestamp(al["ts"].iloc[0]) - t0).total_seconds(), "CARSENSE ALERT to the driver: " + json.loads(al["details"].iloc[0])["headline"].lower()))
    pts.append((0.0, f"{EVENT_NAMES.get(type, type).upper()} ({temp[-1]:.1f} °C)" if len(temp) else type))
    pts.sort(key=lambda x: x[0])
    def lab(t):
        if t <= -seconds + 1:
            return f"≥{seconds // 60} min before"
        return f"{int(t)} s" if t < 0 else "0 s"
    timeline = [dict(t=lab(t), desc=d) for t, d in pts]
    cause = ("High load on a hot climb while the coolant pump slowed down instead of speeding up – likely a coolant pump fault. "
             "Book a service visit." if pump_fault else "Sustained high battery load in hot conditions.")
    lead = db.q("SELECT details FROM events WHERE type='ALERT' AND ts BETWEEN ? AND ? AND details LIKE '%lead_min%'",
                [t0 - pd.Timedelta(minutes=1), t0 + pd.Timedelta(minutes=10)])
    if len(lead):
        cause += f" CarSense had warned about it {json.loads(lead['details'].iloc[0])['lead_min']:.0f} min of driving in advance."
    txt = f"On {_fmt_time(t0)}: " + "; ".join(f"{p['t']}: {p['desc']}" for p in timeline) + f". {cause}"
    return dict(tool="before_event", kind="timeline", headline=f"Before the {EVENT_NAMES.get(type, type)}", sub=_fmt_time(t0),
                text=txt, action="Book coolant pump inspection" if pump_fault else None,
                data=dict(timeline=timeline, cause=cause,
                          series=dict(t=rel.round(0).tolist(), cell=temp.round(1).tolist(), pump=pump.round(0).tolist())),
                evidence=["Flight-recorder snapshot", "BMS_CellTempMax", "Coolant_PumpRpm", "BMS_PackI", "Grade"])


# ---------------------------------------------------------------- anomalies (hidden fault detector)
def anomalies(start=None, end=None):
    led = db.q("SELECT * FROM ledger ORDER BY start_ts")
    led["unx_km"] = led["unexplained_wh"] / led["distance_km"]
    n0 = max(8, len(led) // 3)
    mu, sd = led["unx_km"][:n0].mean(), led["unx_km"][:n0].std()
    k_, h_ = 0.5 * sd, 5 * sd
    s, alarm = 0.0, None
    for i, r in led.iterrows():
        s = max(0.0, s + (r["unx_km"] - mu) - k_)
        if s > h_ and alarm is None:
            alarm = i
    if alarm is None:
        return dict(tool="anomalies", kind="value", headline="No hidden faults", text="Energy use matches the physics model on every trip – nothing unusual.",
                    data={}, evidence=["Trip ledger", f"{len(led)} trips"])
    after = led.loc[alarm:]
    onset = led.loc[max(0, alarm - 6):alarm]
    first_bad = onset[onset["unx_km"] > mu + 2 * sd]
    start_t = first_bad["start_ts"].iloc[0] if len(first_bad) else led.loc[alarm, "start_ts"]
    extra = after["unx_km"].mean() - mu
    wt = db.q("SELECT avg(CASE WHEN ts < ? THEN wheel_temp_rl - ambient_t END) b, avg(CASE WHEN ts >= ? THEN wheel_temp_rl - ambient_t END) a "
              "FROM warm WHERE speed > 30", [start_t, start_t]).iloc[0]
    txt = (f"Since {_fmt_day(start_t)} the car uses about {extra:.0f} Wh/km more than physics explains (flagged after "
           f"{alarm - led.index[led['start_ts'] == start_t][0] + 1 if len(first_bad) else 1} trips). The rear-left wheel now runs "
           f"{wt['a'] - wt['b']:.0f} °C hotter than before – this pattern matches a dragging brake.")
    series = [dict(day=pd.Timestamp(t).strftime("%d %b"), v=round(float(v), 1)) for t, v in zip(led["start_ts"], led["unx_km"])]
    return dict(tool="anomalies", kind="series", headline="Possible dragging brake (rear-left)", sub=f"+{extra:.0f} Wh/km unexplained",
                text=txt, action="Have the rear-left brake caliper checked",
                data=dict(series=series, highlight=[dict(day=pd.Timestamp(start_t).strftime("%d %b"), label="fault starts")], unit="Wh/km unexplained"),
                evidence=["Measured vs modelled energy", "CUSUM", "WheelTemp_RL", f"{len(led)} trips"])


# ---------------------------------------------------------------- logs
def search_logs(text="", start=None, end=None):
    words = [w for w in text.lower().replace(",", " ").split() if len(w) > 2]
    df = db.q("SELECT * FROM logs WHERE ts BETWEEN ? AND ? AND level <> 'INFO' OR (ts BETWEEN ? AND ? AND source <> 'vcu') ORDER BY ts DESC",
              [_ts(start), _ts(end), _ts(start), _ts(end)])
    if df.empty:
        return _nodata(start, end)
    df["score"] = df["text"].str.lower().apply(lambda t: sum(w in t for w in words)) if words else 1
    hits = df[df["score"] > 0].sort_values(["score", "ts"], ascending=False).head(6)
    if hits.empty:
        hits = df.head(5)
    items = [dict(time=pd.Timestamp(r["ts"]).strftime("%d %b %H:%M"), desc=f"[{r['level']}] {r['text']}") for _, r in hits.iterrows()]
    return dict(tool="search_logs", kind="list", headline=f"{len(items)} matching log entries", text=f"Found {len(items)} relevant system log entries.",
                data=dict(items=items), evidence=["QNX slog2", "service logs"])


# ---------------------------------------------------------------- daily summary (generic period questions)
def daily_summary(start=None, end=None, plot=False):
    led = db.q("SELECT * FROM ledger WHERE start_ts BETWEEN ? AND ? ORDER BY start_ts", [_ts(start), _ts(end)])
    if led.empty:
        return _nodata(start, end)
    led["day"] = pd.to_datetime(led["start_ts"]).dt.normalize()
    g = led.groupby("day").agg(km=("distance_km", "sum"), wh=("measured_wh", "sum"), trips=("trip_id", "count"))
    g["whkm"] = g["wh"] / g["km"]
    series = [dict(day=d.strftime("%d %b"), v=round(float(v), 1)) for d, v in g["whkm"].items()]
    worst = g["whkm"].idxmax()
    ev = db.q("SELECT type, count(*) n FROM events WHERE ts BETWEEN ? AND ? GROUP BY 1", [_ts(start), _ts(end)])
    evtxt = ", ".join(f"{r.n} {EVENT_NAMES.get(r.type, r.type)}{'s' if r.n != 1 else ''}" for r in ev.itertuples()) or "no warnings or events"
    tot_whkm = g["wh"].sum() / g["km"].sum()
    txt = (f"{_fmt_day(g.index[0])} – {_fmt_day(g.index[-1])}: {int(g['trips'].sum())} trips, {g['km'].sum():.0f} km, "
           f"average {tot_whkm:.0f} Wh/km. Least efficient day: {_fmt_day(worst)} ({g.loc[worst, 'whkm']:.0f} Wh/km). "
           f"Events: {evtxt}.")
    return dict(tool="daily_summary", kind="series" if plot else "value", headline=f"{g['km'].sum():.0f} km · {tot_whkm:.0f} Wh/km",
                sub=f"{int(g['trips'].sum())} trips", text=txt,
                data=dict(series=series, highlight=[dict(day=worst.strftime("%d %b"), label="least efficient")],
                          unit="energy use per day (Wh/km)") if plot else {},
                evidence=["Trip ledger", "BMS V·I", "event log", f"{len(g)} days"])


# ---------------------------------------------------------------- status
def status():
    r = db.q("SELECT * FROM warm ORDER BY ts DESC LIMIT 1")
    if r.empty:
        return _fail("No data yet.")
    r = r.iloc[0]
    led = db.q("SELECT sum(measured_wh)/sum(distance_km) w FROM ledger WHERE start_ts > (SELECT max(start_ts) FROM ledger) - INTERVAL 7 DAY")
    whkm = led["w"][0]
    rng = r["soc"] / 100 * VEH["usable_kwh"] * 1000 / whkm
    txt = (f"Battery {r['soc']:.0f}% – about {rng:.0f} km of range at your recent average of {whkm:.0f} Wh/km. "
           f"Cell temperature {r['cell_temp_max']:.0f} °C. Tyres {r['tpms_fl']:.0f}/{r['tpms_fr']:.0f}/{r['tpms_rl']:.0f}/{r['tpms_rr']:.0f} psi.")
    ev = ["BMS_SoC", "Trip ledger (7 days)", "TPMS"]
    try:                                         # Android VHAL adds what CAN doesn't carry (cluster range, AC set-point)
        from ..collectors.collectors import VHAL_STATE
        v = VHAL_STATE["values"]
        if "range_km" in v:
            txt += f" The instrument cluster shows {v['range_km']:.0f} km (Android VHAL)"
            txt += f"; AC set to {v['ac_set_c']:.0f} °C." if "ac_set_c" in v else "."
            ev.append("Android VHAL")
    except Exception:
        pass
    return dict(tool="status", kind="value", headline=f"{rng:.0f} km range", sub=f"{r['soc']:.0f}% battery", text=txt,
                data=dict(value=float(rng)), evidence=ev)


# ---------------------------------------------------------------- range over time (chart)
def range_trend(start=None, end=None):
    """Estimated full-charge range per day = usable battery energy / that day's measured Wh/km."""
    led = db.q("SELECT * FROM ledger WHERE start_ts BETWEEN ? AND ? ORDER BY start_ts", [_ts(start), _ts(end)])
    if len(led) < 2:
        return _nodata(start, end)
    led["day"] = pd.to_datetime(led["start_ts"]).dt.normalize()
    g = led.groupby("day")[["measured_wh", "distance_km"]].sum()
    g = g[g["distance_km"] > 1]
    usable = VEH["usable_kwh"] * 1000
    rng = usable / (g["measured_wh"] / g["distance_km"])
    if len(rng) < 2:
        return _nodata(start, end)
    series = [dict(day=d.strftime("%d %b"), v=round(float(v))) for d, v in rng.items()]
    lo, hi = rng.idxmin(), rng.idxmax()
    n = max(1, min(5, len(rng) // 3))
    first, last = rng.iloc[:n].mean(), rng.iloc[-n:].mean()
    chg = (last / first - 1) * 100
    trend = "about the same" if abs(chg) < 3 else ("lower" if chg < 0 else "higher")
    txt = (f"Estimated full-charge range per day from {_fmt_day(g.index[0])} to {_fmt_day(g.index[-1])}: "
           f"{first:.0f} km at the start, {last:.0f} km recently ({chg:+.0f}%, {trend}). "
           f"Best day {_fmt_day(hi)} ({rng[hi]:.0f} km), lowest {_fmt_day(lo)} ({rng[lo]:.0f} km). "
           f"Range here = {VEH['usable_kwh']:.0f} kWh usable battery / that day's measured energy use."
           + (" Ask 'why?' to see what caused the change." if abs(chg) >= 3 else ""))
    return dict(tool="range_trend", kind="series", headline=f"Range {first:.0f} \u2192 {last:.0f} km", sub=f"{chg:+.0f}%",
                text=txt, data=dict(series=series, highlight=[dict(day=lo.strftime("%d %b"), label="lowest range")],
                                    unit="estimated full-charge range per day (km)"),
                evidence=["Trip ledger", "BMS V\u00b7I", f"{len(rng)} days"])


def _nodata(start, end):
    a, b = data_range()
    return _fail(f"I have no driving data for that period. My history covers {_fmt_day(a)} to {_fmt_day(b)}.")


def _fail(msg):
    return dict(tool="none", kind="info", headline="Can't answer that", text=msg, data={}, evidence=[])


from .whatif import what_if
from .forecast import forecast
from .planner import can_i_make_it
from .coach import trip_report

TOOLS = dict(range_trend=range_trend, trip_report=trip_report, can_i_make_it=can_i_make_it, forecast=forecast, what_if=what_if, daily_summary=daily_summary, query=query, events=events, ledger_explain=ledger_explain, trend=trend, compare=compare,
             before_event=before_event, anomalies=anomalies, search_logs=search_logs, status=status)
