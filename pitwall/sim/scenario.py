"""Generate 4 weeks of driving history with planted faults + ground-truth labels.

Phase A (days 0-13): baseline. Phase B (days 14-27): hotter weather (more AC),
faster highway cruising, and a slow puncture on the rear-left tyre.
Special days: aggressive driving (day 18), battery overheat on a hill with a weak
coolant pump (day 20), dragging rear-left brake (days 22-27, no warning raised),
three ADAS disengagements yesterday.

Run:  python -m pitwall.sim.scenario            (end date = yesterday)
"""
import argparse
import json
import datetime as dt
import numpy as np
import pandas as pd

from .physics import Vehicle
from .drive import make_trip
from ..store import db
from ..config import CELL_TEMP_WARN, DTC_OVERTEMP


def _ambient(rng, hour, hot):
    base = 29.0 if hot else 24.5
    return base + 4.0 * np.sin((hour - 9) / 24 * 2 * np.pi) + rng.normal(0, 0.8)


def _hvac(amb):
    return float(np.clip(150.0 * (amb - 21.0), 200.0, 1600.0))


def generate(end_date: dt.date, days=28, seed=7, verbose=True):
    rng = np.random.default_rng(seed)
    con = db.connect(fresh=True)
    veh = Vehicle()
    rows, events, logs, labels, snaps_req = [], [], [], [], []
    trip_id = 0
    start_date = end_date - dt.timedelta(days=days - 1)

    def label(t0, t1, fault, detail):
        labels.append(dict(start_ts=t0, end_ts=t1, fault=fault, detail=detail))

    label(dt.datetime.combine(start_date + dt.timedelta(days=14), dt.time()), dt.datetime.combine(end_date, dt.time(23, 59)),
          "HOT_WEATHER_AC", "ambient ~+4.5 degC, AC power up ~0.6 kW")
    label(dt.datetime.combine(start_date + dt.timedelta(days=14), dt.time()), dt.datetime.combine(end_date, dt.time(23, 59)),
          "HIGHWAY_SPEED_UP", "highway cruise 80 -> 88 km/h")
    label(dt.datetime.combine(start_date + dt.timedelta(days=14), dt.time()), dt.datetime.combine(end_date, dt.time(23, 59)),
          "SLOW_PUNCTURE_RL", "rear-left tyre loses 0.5 psi/day from 36 psi")
    label(dt.datetime.combine(start_date + dt.timedelta(days=22), dt.time()), dt.datetime.combine(end_date, dt.time(23, 59)),
          "DRAGGING_BRAKE_RL", "80 N residual brake drag, no warning")

    for d in range(days):
        date = start_date + dt.timedelta(days=d)
        phase_b = d >= 14
        hwy = 88 if phase_b else 80
        aggressive = d == 18
        rl = 36.0 - (0.5 * (d - 13) if phase_b else 0.0)
        drag = 80.0 if d >= 22 else 0.0
        weekend = date.weekday() >= 5
        if weekend:
            plan_day = [(10, [("city", 4), ("highway", 30), ("city", 3)]), (17, [("city", 7)])]
        else:
            plan_day = [(8, [("city", 6), ("highway", 15), ("city", 4)]),
                        (18, [("city", 4), ("highway", 15), ("city", 6)])]
            if d % 3 == 0:
                plan_day.append((20, [("city", 5)]))
        if aggressive:
            label(dt.datetime.combine(date, dt.time()), dt.datetime.combine(date, dt.time(23, 59)),
                  "AGGRESSIVE_DRIVING", "hard acceleration, +10 km/h on highway")
        if d == 20:
            plan_day = [(9, [("city", 5), ("highway", 32), ("city", 3)]),     # hill climb day (long ghat road)
                        (17, [("city", 3), ("highway", 32), ("city", 5)])]    # return trip, downhill

        if veh.soc < 0.45:                                    # overnight charge
            veh.soc = 0.92
        for hour, plan in plan_day:
            trip_id += 1
            hill = ((0.30, 1100, 8.0) if hour < 12 else (0.30, 1100, -8.0)) if d == 20 else None
            veh.extra_mass = float(rng.choice([0, 70, 70, 140, 210]))     # passengers
            veh.wind = float(rng.normal(0, 1.5))
            tr = make_trip(rng, plan, hwy, aggressive, hill)
            n = len(tr["speed_kmh"])
            t0 = dt.datetime.combine(date, dt.time(hour, int(rng.integers(0, 40))))
            veh.cell_t = veh.coolant_t = _ambient(rng, hour, phase_b) + 2
            veh.v = 0.0
            pump = 1.0
            warned = False
            # ADAS disengagements (highway only)
            hw_idx = np.where(tr["road"] == "highway")[0]
            adas_k = []
            if d == days - 1 and len(hw_idx) and hour < 12:
                adas_k = [(hw_idx[len(hw_idx) // 5], "RAIN_LANE_CONF_LOW"),
                          (hw_idx[len(hw_idx) // 2], "DRIVER_OVERRIDE")]
            elif d == days - 1 and len(hw_idx):
                adas_k = [(hw_idx[len(hw_idx) // 3], "FADED_LANE_MARKINGS")]
            elif len(hw_idx) and rng.random() < 0.35:
                adas_k = [(int(rng.choice(hw_idx)), str(rng.choice(["DRIVER_OVERRIDE", "FADED_LANE_MARKINGS", "RAIN_LANE_CONF_LOW"])))]
            adas_at = dict(adas_k)
            rain = d == days - 1 and hour < 12
            for k in range(n):
                ts = t0 + dt.timedelta(seconds=k)
                amb = _ambient(rng, hour + k / 3600, phase_b)
                hv = _hvac(amb)
                if d == 20 and hour < 12 and k > tr["hill_start"] + 120:
                    pump = max(0.35, pump - 0.004)          # pump degrading mid-climb
                tyres = [36.0 + rng.normal(0, 0.05), 36.0 + rng.normal(0, 0.05), rl + rng.normal(0, 0.05), 36.0 + rng.normal(0, 0.05)]
                s = veh.step(1.0, tr["speed_kmh"][k] / 3.6, tr["grade"][k], amb, hv, 250.0 + rng.normal(0, 10), tyres, pump, drag)
                s["steer_torque"] = rng.normal(0, 0.3) + (3.2 if adas_at.get(k) == "DRIVER_OVERRIDE" else 0.0)
                s["wiper"] = 1.0 if rain else 0.0
                rows.append(dict(ts=ts, trip_id=trip_id, road_type=tr["road"][k], **s))
                if k in adas_at:
                    reason = adas_at[k]
                    events.append(dict(ts=ts, type="ADAS_DISENGAGE", source="SOME/IP", severity="info", trip_id=trip_id,
                                       details=json.dumps(dict(reason=reason, speed_kmh=round(s["speed"], 1),
                                                               weather="rain" if rain else "clear"))))
                    logs.append(dict(ts=ts, source="adas_mgr", level="INFO",
                                     text=f"adas_mgr[311]: lane assist disengaged reason={reason} speed={s['speed']:.0f}km/h"))
                    label(ts, ts, "ADAS_DISENGAGE", reason)
                if s["cell_temp_max"] > CELL_TEMP_WARN and not warned:
                    warned = True
                    events.append(dict(ts=ts, type="BMS_OVERTEMP", source="CAN", severity="warning", trip_id=trip_id,
                                       details=json.dumps(dict(dtc=DTC_OVERTEMP, cell_temp=round(s["cell_temp_max"], 1)))))
                    events.append(dict(ts=ts, type="DTC", source="DIAG", severity="warning", trip_id=trip_id,
                                       details=json.dumps(dict(code=DTC_OVERTEMP, text="Battery pack over temperature"))))
                    logs.append(dict(ts=ts, source="bms_svc", level="WARN",
                                     text=f"bms_svc[412]: cell temp {s['cell_temp_max']:.1f}C exceeds limit {CELL_TEMP_WARN}C, derating"))
                    logs.append(dict(ts=ts - dt.timedelta(seconds=40), source="coolant_ctl", level="WARN",
                                     text=f"coolant_ctl[233]: pump speed {s['pump_rpm']:.0f} rpm below commanded 3000 rpm"))
                    snaps_req.append(ts)
                    label(ts - dt.timedelta(seconds=300), ts, "WEAK_COOLANT_PUMP", "pump flow fell to ~55% during hill climb")
                if warned and d == 20:
                    tr["speed_kmh"][k + 1:] = np.minimum(tr["speed_kmh"][k + 1:], 60)  # derate: driver slows
            logs.append(dict(ts=t0, source="vcu", level="INFO", text=f"vcu[101]: ignition on, trip {trip_id}"))
        if verbose:
            print(f"  day {d + 1:2d}/{days}  {date}  trips so far {trip_id}")

    warm = pd.DataFrame(rows)
    with db.lock():
        con.register("w", warm)
        con.execute("INSERT INTO warm SELECT ts, trip_id, road_type, " + ", ".join(db.SIGNALS) + " FROM w")
        con.unregister("w")
        if events:
            ev = pd.DataFrame(events)
            con.register("e", ev)
            con.execute("INSERT INTO events (ts,type,source,severity,trip_id,details) SELECT ts,type,source,severity,trip_id,details FROM e")
            con.unregister("e")
        con.register("l", pd.DataFrame(logs))
        con.execute("INSERT INTO logs SELECT ts, source, level, text FROM l")
        con.unregister("l")
        con.register("lb", pd.DataFrame(labels))
        con.execute("INSERT INTO labels SELECT start_ts, end_ts, fault, detail FROM lb")
        con.unregister("lb")
        # one camera frame per ADAS disengagement (event snapshot, never video)
        from .. import camera
        crng = np.random.default_rng(7)
        for r in con.execute("SELECT id, ts, details FROM events WHERE type='ADAS_DISENGAGE'").fetchall():
            d = json.loads(r[2])
            img, src = camera.capture(d.get("reason", ""), d.get("weather") == "rain", crng)
            chk = camera.lane_check(img)
            ok, jpg = __import__("cv2").imencode(".jpg", img, [1, 70])
            con.execute("INSERT INTO frames VALUES (?,?,?,?,?,?)", [r[0], r[1], jpg.tobytes(), float(chk["score"]), chk["verdict"], src])
        # CarSense's proactive alert, as it would have fired live on the overheat trip (same predictor, 1 Hz data)
        from ..alerts import predict_overheat
        for r in con.execute("SELECT trip_id, ts FROM events WHERE type='BMS_OVERTEMP'").fetchall():
            w = con.execute("SELECT ts, cell_temp_max FROM warm WHERE trip_id=? AND ts<? ORDER BY ts", [r[0], r[1]]).fetchall()
            temps = [x[1] for x in w]
            for k in range(30, len(temps)):
                win = temps[max(0, k - 300):k + 1]
                p = predict_overheat(np.arange(len(win), dtype=float), win)
                if p:
                    lead = (r[1] - w[k][0]).total_seconds() / 60
                    con.execute("INSERT INTO events (ts,type,source,severity,trip_id,details) VALUES (?,?,?,?,?,?)",
                                [w[k][0], "ALERT", "CarSense", "warning", r[0], json.dumps(dict(kind="overheat",
                                 headline=f"Battery will overheat in about {max(1, round(p['eta_s'] / 60 * 0.7))}–{max(2, round(p['eta_s'] / 60 * 1.3))} min",
                                 text=f"Cells at {p['temp']:.0f} °C rising {p['rate_per_min']:.1f} °C/min"))])
                    con.execute("INSERT INTO events (ts,type,source,severity,trip_id,details) VALUES (?,?,?,?,?,?)",
                                [r[1], "ALERT", "CarSense", "info", r[0], json.dumps(dict(kind="lead_time", lead_min=round(lead, 1)))])
                    break
        # flight-recorder snapshots for historical warnings (1 Hz history: +-120 s)
        for ts in snaps_req:
            eid = con.execute("SELECT id FROM events WHERE type='BMS_OVERTEMP' AND ts=?", [ts]).fetchone()[0]
            con.execute(f"""INSERT INTO snapshots SELECT {eid}, ts, {", ".join(db.SIGNALS)} FROM warm
                            WHERE ts BETWEEN ? - INTERVAL 600 SECOND AND ? + INTERVAL 60 SECOND""", [ts, ts])
    from ..analytics.ledger import rebuild_ledger
    rebuild_ledger()
    from ..config import SIM_STATE_PATH
    # the live car continues from where the history ends (tyre still leaking, brake still dragging, hot weather)
    SIM_STATE_PATH.write_text(json.dumps(dict(next_trip=trip_id + 1, tyre_rl=round(rl - 0.5, 1), brake_drag=drag, ambient=30.0,
                                              leak_psi_per_day=0.5, as_of=(end_date + dt.timedelta(days=1)).isoformat())))
    if verbose:
        n = con.execute("SELECT count(*) FROM warm").fetchone()[0]
        print(f"Done: {n:,} rows, {trip_id} trips, {len(events)} events -> {db.DB_PATH}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--end", help="last day of history (YYYY-MM-DD), default yesterday")
    ap.add_argument("--days", type=int, default=28)
    a = ap.parse_args()
    end = dt.date.fromisoformat(a.end) if a.end else dt.date.today() - dt.timedelta(days=1)
    generate(end, a.days)
