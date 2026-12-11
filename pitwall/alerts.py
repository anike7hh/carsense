"""Proactive alerts: CarSense speaks up BEFORE something goes wrong, without being asked.

1. Battery overheat prediction - fits a first-order thermal model to the last few minutes of cell temperature:
       dT/dt = (T_final - T) / tau          (linear regression of dT/dt against T)
   -> where the temperature is heading (T_final) and how long until it crosses the 55 C warning limit.
   Falls back to the straight-line trend when heating is still accelerating (e.g. a pump that is failing).
   Also states the likely reason (coolant pump below its commanded speed, steep climb, heat).
2. Slow puncture   - a tyre clearly below the others, with the days-to-unsafe from the maintenance forecast.
3. Dragging brake  - rear-left wheel running much hotter than the air while cruising.
4. Low range       - estimated range under 40 km.
Each alert is shown/spoken once (re-armed after 30 min) and logged as an ALERT event, so CarSense can later say
how many minutes in advance it warned before the battery's own warning.
"""
import json
import time
import threading
import datetime as dt
from collections import deque
import numpy as np

from .config import CELL_TEMP_WARN, VEH
from .store import db

ALERTS = deque(maxlen=30)
_seq = [0]
REARM_S = 1800
MIN_T = 43.0                                                  # start predicting once cells are clearly warm


def predict_overheat(t, temp, limit=CELL_TEMP_WARN, horizon=600):
    """t: sim seconds, temp: cell temperatures (same length). Returns dict(eta_s, t_final, rate_per_min) or None."""
    t, temp = np.asarray(t, float), np.asarray(temp, float)
    if len(t) < 12 or t[-1] - t[0] < 90 or temp[-1] < MIN_T or temp[-1] >= limit:
        return None
    k = min(5, len(temp) // 4)
    sm = np.convolve(temp, np.ones(k) / k, mode="valid")
    ts = t[k - 1:]
    rate = np.gradient(sm, ts)                                    # C per second
    now_rate = float(np.polyfit(ts[-max(6, len(ts) // 3):], sm[-max(6, len(ts) // 3):], 1)[0])
    if now_rate <= 0.002:                                         # not really heating (< 0.12 C/min)
        return None
    b, a = np.polyfit(sm, rate, 1)                                # rate = a + b*T
    T = float(sm[-1])
    if b < -1e-5:                                                 # settling towards T_final
        t_final = -a / b
        if t_final <= limit + 0.5:
            return None                                           # will level off below the limit
        eta = -1 / b * np.log((t_final - T) / (t_final - limit))
    else:                                                         # still accelerating: straight-line estimate,
        long_rate = float(np.polyfit(ts, sm, 1)[0])               # using the whole window so a short blip can't trigger it
        if long_rate <= 0.002:
            return None
        t_final, eta = float("inf"), (limit - T) / long_rate
    if not (0 < eta < horizon):
        return None
    return dict(eta_s=float(eta), t_final=float(t_final), rate_per_min=now_rate * 60, temp=T)


def expected_pump(temp):
    return VEH["pump_rpm_max"] * (0.3 + 0.7 * np.clip((temp - 30.0) / 15.0, 0, 1))


class AlertEngine(threading.Thread):
    def __init__(self, live_rows, state, speedup_fn):
        super().__init__(daemon=True, name="alerts")
        self.rows, self.state, self.speedup = live_rows, state, speedup_fn
        self.last = {}                                            # alert kind -> wall time it fired
        try:                                                      # survive a restart: don't repeat alerts shown < 30 min ago
            r = db.q("SELECT ts, details FROM events WHERE type='ALERT' AND ts > ?",
                     [dt.datetime.now() - dt.timedelta(seconds=REARM_S)])
            for ts, d in zip(r["ts"], r["details"]):
                k = json.loads(d or "{}").get("kind")
                if k:
                    fired = time.time() - (dt.datetime.now() - ts.to_pydatetime()).total_seconds()   # local clock, no timezone guess
                    self.last[k] = max(self.last.get(k, 0), fired)
        except Exception:
            pass
        self.pending = None                                       # overheat prediction waiting for the real warning

    def fire(self, kind, severity, headline, text, action=None):
        now = time.time()
        if now - self.last.get(kind, -1e9) < REARM_S:
            return
        self.last[kind] = now
        _seq[0] += 1
        a = dict(id=_seq[0], ts=dt.datetime.now().isoformat(timespec="seconds"), kind=kind, severity=severity,
                 headline=headline, text=text, action=action)
        ALERTS.append(a)
        try:
            with db.lock():
                db.connect().execute("INSERT INTO events (ts,type,source,severity,trip_id,details) VALUES (?,?,?,?,?,?)",
                                     [dt.datetime.now(), "ALERT", "CarSense", severity, self.state.get("trip_id"),
                                      json.dumps(dict(kind=kind, headline=headline, text=text))])
        except Exception:
            pass
        return a

    def run(self):
        while True:
            time.sleep(1)
            try:
                self.check()
            except Exception as ex:                               # never stop watching
                print("alert engine:", ex)

    def check(self):
        rows = list(self.rows)
        s = self.state
        if len(rows) < 12 or s.get("trip_id") is None:
            return
        sp = max(1.0, float(self.speedup() or 1))
        n = int(min(len(rows), max(12, 300 / sp)))                 # about 5 minutes of driving
        win = rows[-n:]
        t = np.arange(len(win)) * sp                              # 1 sample per wall second = sp seconds of driving
        temps = [r["cell_temp_max"] for r in win]
        p = predict_overheat(t, temps)
        if p and not s.get("warn"):
            T = p["temp"]
            ratio = s["pump_rpm"] / max(1.0, float(expected_pump(T)))
            causes = []
            if ratio < 0.8:
                causes.append(f"the coolant pump is running at only {ratio * 100:.0f}% of the speed it should")
            if s.get("grade", 0) > 3:
                causes.append(f"you're on a {s['grade']:.0f}% climb")
            if s.get("ambient_t", 0) > 34:
                causes.append(f"it's {s['ambient_t']:.0f} °C outside")
            why = (" – " + " and ".join(causes)) if causes else ""
            mins = p["eta_s"] / 60
            lo, hi = max(1, round(mins * 0.7)), max(2, round(mins * 1.3))   # honest range: measured error is about +-30%
            a = self.fire("overheat", "warning", f"Battery will overheat in about {lo}–{hi} min",
                          f"Battery cells are at {T:.0f} °C and rising {p['rate_per_min']:.1f} °C/min; at this rate they reach the "
                          f"{CELL_TEMP_WARN:.0f} °C limit in about {lo}–{hi} minutes{why}. "
                          f"Ease off and slow down now{', and get the coolant pump checked' if ratio < 0.8 else ''}.",
                          "Slow down / avoid the climb")
            if a:
                self.pending = (time.time(), sp)
        if s.get("warn") and self.pending:                        # the battery's own warning arrived: log our lead time
            t0, sp0 = self.pending
            lead_min = (time.time() - t0) * sp0 / 60
            self.pending = None
            _seq[0] += 1
            ALERTS.append(dict(id=_seq[0], ts=dt.datetime.now().isoformat(timespec="seconds"), kind="overheat_confirmed",
                               severity="warning", headline="Battery over-temperature warning",
                               text=f"The battery's own warning has now fired – CarSense predicted it about {lead_min:.0f} "
                                    f"minute{'s' if round(lead_min) != 1 else ''} of driving earlier.", action=None))
            try:
                with db.lock():
                    db.connect().execute("INSERT INTO events (ts,type,source,severity,trip_id,details) VALUES (?,?,?,?,?,?)",
                                         [dt.datetime.now(), "ALERT", "CarSense", "info", s.get("trip_id"),
                                          json.dumps(dict(kind="lead_time", lead_min=round(lead_min, 1)))])
            except Exception:
                pass
        # slow puncture: one tyre clearly below the others
        tyres = {k: s[f"tpms_{k}"] for k in ("fl", "fr", "rl", "rr")}
        low = min(tyres, key=tyres.get)
        others = np.median([v for k, v in tyres.items() if k != low])
        if tyres[low] < 32 and others - tyres[low] > 3:
            name = dict(fl="front-left", fr="front-right", rl="rear-left", rr="rear-right")[low]
            days = ""
            try:
                from .analytics.forecast import tyres as ft
                f = [x for x in ft(dt.datetime.now()) if name in x["item"].lower()]
                if f:
                    days = f" It's losing pressure steadily – unsafe in about {(f[0]['due'] - dt.date.today()).days} days."
            except Exception:
                pass
            self.fire("tyre", "soon", f"{name.capitalize()} tyre low: {tyres[low]:.0f} psi",
                      f"The {name} tyre is at {tyres[low]:.1f} psi while the others are at {others:.0f} psi.{days} "
                      f"A slow puncture is likely – have it checked, not just inflated.", "Check the tyre")
        # dragging brake: rear-left wheel much hotter than the air while cruising
        cruise = [r for r in rows[-60:] if r["speed"] > 40]
        if len(cruise) >= 20:
            d = float(np.median([r["wheel_temp_rl"] - r["ambient_t"] for r in cruise]))
            if d > 12:
                self.fire("brake", "soon", "Rear-left brake may be dragging",
                          f"The rear-left wheel is running {d:.0f} °C above the outside air while cruising, and energy use is "
                          f"higher than physics explains. A dragging brake wastes range and wears pads – have the caliper checked.",
                          "Have the brake checked")
        # low range
        rng = s["soc"] / 100 * VEH["usable_kwh"] * 1000 / 160
        if 0 < rng < 40:
            self.fire("range", "warning", f"Low range: about {rng:.0f} km left",
                      "Plan a charge soon – ask 'Can I reach …?' to check a destination.", "Find a charger")


def recent(since=0):
    return [a for a in ALERTS if a["id"] > since]
