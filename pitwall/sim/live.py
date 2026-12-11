"""Live vehicle simulator: drives continuously and puts REAL CAN frames (DBC-encoded),
SOME/IP UDP packets and QNX-style log lines on the wire - exactly what CarSense would
receive from a car. Faults can be injected live from the UI fault panel, a JSON file,
or physical knobs on an ESP32 (see pitwall/bridge_esp32.py).

Standalone:  python -m pitwall.sim.live --speedup 5
"""
import argparse
import os
import json
import socket
import threading
import time
import datetime as dt
import numpy as np
import can
import cantools

from .physics import Vehicle
from .drive import make_trip
from . import someip
from ..config import SIM_STATE_PATH, DBC_PATH, CONTROL_PATH, QNX_LOG_PATH, CAN_INTERFACE, CAN_CHANNEL, SOMEIP_HOST, SOMEIP_PORT, CELL_TEMP_WARN

DEFAULT_CONTROL = dict(ac_set=22.0, tyre_rl=36.0, ambient=29.0, ac_auto=True, pump_health=1.0, brake_drag=0.0, hill=False,
                       rain=False, aggressive=False, adas_disengage=0, adas_reason="DRIVER_OVERRIDE", speedup=1.0,
                       ext_cell_temp=None, ext_pump_rpm=None, ext_tyre_rl=None)


def defaults():
    """Factory defaults, overridden by the state the 4-week history ended in (so live data continues the story)."""
    c = dict(DEFAULT_CONTROL)
    try:
        st = json.loads(SIM_STATE_PATH.read_text())
        c.update({k: st[k] for k in ("tyre_rl", "brake_drag", "ambient") if k in st})
        if "as_of" in st:                                   # slow puncture continues day by day
            days = (dt.date.today() - dt.date.fromisoformat(st["as_of"])).days
            c["tyre_rl"] = round(max(st["tyre_rl"] - st.get("leak_psi_per_day", 0) * max(days, 0), 15.0), 1)
    except Exception:
        pass
    return c


_CTRL_LOCK = threading.Lock()


def load_control():
    c = defaults()
    for _ in range(3):                    # a writer may be replacing the file this instant - retry briefly
        try:
            c.update(json.loads(CONTROL_PATH.read_text()))
            break
        except FileNotFoundError:
            break
        except Exception:
            time.sleep(0.02)
    return c


def save_control(updates: dict):
    """Read-modify-write under a lock, then an atomic replace, so two changes at the same moment
    (two clicks, the ESP32 knobs and the UI) can never overwrite each other or leave a half-written file."""
    with _CTRL_LOCK:
        c = load_control()
        c.update({k: v for k, v in updates.items() if k in DEFAULT_CONTROL})
        CONTROL_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONTROL_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(c))
        os.replace(tmp, CONTROL_PATH)
    return c


class LiveSim(threading.Thread):
    def __init__(self, trip_start=1, speedup=None, seed=11):
        super().__init__(daemon=True, name="live-sim")
        self.db = cantools.database.load_file(str(DBC_PATH))
        self.bus = can.Bus(interface=CAN_INTERFACE, channel=CAN_CHANNEL, receive_own_messages=False)
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rng = np.random.default_rng(seed)
        self.veh = Vehicle(soc=0.85)
        self.trip = trip_start
        self.speedup_override = speedup
        self.stop_flag = threading.Event()
        self.ctrl = load_control()
        self.adas_seen = self.ctrl["adas_disengage"]
        self.warn = False
        self.pump_logged = False

    # --- output helpers
    def send(self, name, **sig):
        msg = self.db.get_message_by_name(name)
        clean = {}
        for s in msg.signals:
            v = float(sig.get(s.name, 0.0))
            lo, hi = s.minimum, s.maximum
            clean[s.name] = min(max(v, lo), hi) if lo is not None else v
        self.bus.send(can.Message(arbitration_id=msg.frame_id, data=msg.encode(clean, strict=False), is_extended_id=False))

    def someip(self, packet):
        try:
            self.udp.sendto(packet, (SOMEIP_HOST, SOMEIP_PORT))
        except OSError:
            pass

    def log(self, source, level, text):
        QNX_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(QNX_LOG_PATH, "a") as f:
            f.write(f"{dt.datetime.now().isoformat(timespec='seconds')} {source} {level} {text}\n")

    # --- main loop
    def run(self):
        while not self.stop_flag.is_set():
            hill = load_control()["hill"]
            plan = [("city", 1), ("highway", 20), ("city", 1)] if hill else [("city", 3), ("highway", 8), ("city", 2)]
            aggressive = bool(load_control().get("aggressive"))
            tr = make_trip(self.rng, plan, 85, aggressive=aggressive)
            self.log("vcu[101]", "INFO", f"ignition on, trip {self.trip}")
            self.drive(tr)
            self.park()                                   # trip over: gear to P (Android VHAL)
            self.log("vcu[101]", "INFO", f"ignition off, trip {self.trip}")
            self.trip += 1
            try:
                st = json.loads(SIM_STATE_PATH.read_text()) if SIM_STATE_PATH.exists() else {}
                st["next_trip"] = self.trip                # keep the rest (tyre leak, as_of ...)
                SIM_STATE_PATH.write_text(json.dumps(st))
            except OSError:
                pass
            time.sleep(3)

    def drive(self, tr):
        t_sim, k_tick, road = 0.0, 0, None
        n = len(tr["speed_kmh"])
        last = time.perf_counter()
        while t_sim < n - 1 and not self.stop_flag.is_set():
            if k_tick % 10 == 0:
                self.ctrl = load_control()
            c = self.ctrl
            speedup = self.speedup_override or float(c["speedup"])
            dt_sim = 0.1 * speedup
            t_sim += dt_sim
            i = min(int(t_sim), n - 1)
            frac = t_sim - int(t_sim)
            v_kmh = tr["speed_kmh"][i] * (1 - frac) + tr["speed_kmh"][min(i + 1, n - 1)] * frac
            grade = 8.0 if c["hill"] and v_kmh > 20 else tr["grade"][i]
            amb = float(c["ambient"])
            hv = float(np.clip(150.0 * (amb - 21.0), 200.0, 1600.0)) if c["ac_auto"] else 300.0
            rl = float(c["ext_tyre_rl"] if c["ext_tyre_rl"] is not None else c["tyre_rl"])
            s = self.veh.step(dt_sim, v_kmh / 3.6, grade, amb, hv, 250.0, [36.0, 36.0, rl, 36.0],
                              float(c["pump_health"]), float(c["brake_drag"]))
            if c["ext_cell_temp"] is not None:          # real sensor on the ESP32 rig
                s["cell_temp_max"] = float(c["ext_cell_temp"])
            if c["ext_pump_rpm"] is not None:
                s["pump_rpm"] = float(c["ext_pump_rpm"])

            # 10 Hz frames
            self.send("VCU_Drive", VehSpd=s["speed"], Accel=s["accel"], Grade=grade, AccelPedal=s["accel_pedal"], BrakePedal=s["brake_pedal"])
            self.send("VCU_Motor", MotorTorque=s["motor_torque"], Odometer=s["odo"], TripCounter=self.trip)
            warn = s["cell_temp_max"] > CELL_TEMP_WARN or (self.warn and s["cell_temp_max"] > CELL_TEMP_WARN - 3)
            self.send("BMS_Status", PackV=s["pack_v"], PackI=s["pack_i"], SoC=s["soc"], CellTempMax=s["cell_temp_max"], OverTempWarn=int(warn))
            self.send("TMS_Thermal", CoolantTemp=s["coolant_temp"], PumpRpm=s["pump_rpm"], WheelTempRL=s["wheel_temp_rl"])
            self.send("CHS_Steering", SteerTorque=self.rng.normal(0, 0.3), Wiper=1 if c["rain"] else 0)
            if k_tick % 10 == 0:                        # 1 Hz frames
                self.send("TPMS_Status", TpmsFL=36.0, TpmsFR=36.0, TpmsRL=rl, TpmsRR=36.0)
                self.send("HVAC_Status", AmbientT=amb, HvacPwr=hv, AuxPwr=250.0)
                self.vhal_tick(s, amb, rl, c)
            # SOME/IP: navigation road type on change, ADAS events on request
            if tr["road"][i] != road:
                road = tr["road"][i]
                self.someip(someip.road_event(road))
            if int(c["adas_disengage"]) != self.adas_seen:
                self.adas_seen = int(c["adas_disengage"])
                reason = "RAIN_LANE_CONF_LOW" if c["rain"] else c["adas_reason"]
                self.someip(someip.adas_event(0, reason, s["speed"], c["rain"]))
                self.log("adas_mgr[311]", "INFO", f"lane assist disengaged reason={reason} speed={s['speed']:.0f}km/h")
            # QNX-style logs
            if warn and not self.warn:
                self.log("bms_svc[412]", "WARN", f"cell temp {s['cell_temp_max']:.1f}C exceeds limit {CELL_TEMP_WARN}C, derating")
            self.warn = warn
            expected = 3000 * (0.3 + 0.7 * min(1, max(0, (s["cell_temp_max"] - 30) / 15)))
            if s["pump_rpm"] < 0.8 * expected and not self.pump_logged:
                self.pump_logged = True
                self.log("coolant_ctl[233]", "WARN", f"pump speed {s['pump_rpm']:.0f} rpm below commanded {expected:.0f} rpm")
            k_tick += 1
            # keep 10 Hz real time
            sleep = 0.1 - (time.perf_counter() - last)
            if sleep > 0:
                time.sleep(sleep)
            last = time.perf_counter()

    def vhal_tick(self, s, amb, rl, c):
        """Plays the Android Automotive side: forwards VHAL properties (VehiclePropValue JSON) at 1 Hz."""
        from .. import vhal as V
        P = V.P
        kpa = V.KPA_PER_PSI
        vals = [V.value(P["PERF_VEHICLE_SPEED"], 0, round(s["speed"] / 3.6, 3)),
                V.value(P["PERF_ODOMETER"], 0, round(s["odo"], 2)),
                V.value(P["EV_BATTERY_LEVEL"], 0, round(s["soc"] / 100 * 40000, 0)),
                V.value(P["RANGE_REMAINING"], 0, round(s["soc"] / 100 * 40000 / 150 * 1000, 0)),
                V.value(P["ENV_OUTSIDE_TEMPERATURE"], 0, round(amb, 1)),
                V.value(P["HVAC_TEMPERATURE_SET"], V.SEAT_ROW_1_LEFT, float(c.get("ac_set", 22.0))),
                V.value(P["HVAC_AC_ON"], V.SEAT_ROW_1_LEFT, bool(c["ac_auto"])),
                V.value(P["GEAR_SELECTION"], 0, 0x0008)]
        for area, psi in ((0x1, 36.0), (0x2, 36.0), (0x8, rl), (0x4, 36.0)):
            vals.append(V.value(P["TIRE_PRESSURE"], area, round(psi * kpa, 1)))
        msg = "\n".join(json.dumps(dict(v, timestamp=time.time_ns())) for v in vals).encode()
        try:
            self.udp.sendto(msg, (V.VHAL_HOST, V.VHAL_PORT))
        except OSError:
            pass

    def park(self):
        from .. import vhal as V
        pv = dict(V.value(V.P["GEAR_SELECTION"], 0, 0x0004), timestamp=time.time_ns())
        try:
            self.udp.sendto(json.dumps(pv).encode(), (V.VHAL_HOST, V.VHAL_PORT))
        except OSError:
            pass

    def stop(self):
        self.stop_flag.set()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--speedup", type=float, default=None)
    ap.add_argument("--trip", type=int, default=None, help="default: continue after the stored history")
    a = ap.parse_args()
    trip = a.trip
    if trip is None:
        try:
            trip = json.loads(SIM_STATE_PATH.read_text())["next_trip"]
        except Exception:
            trip = 1000
    sim = LiveSim(trip_start=trip, speedup=a.speedup)
    sim.start()
    print(f"Live simulator sending on {CAN_INTERFACE}:{CAN_CHANNEL}, SOME/IP to {SOMEIP_HOST}:{SOMEIP_PORT}. Ctrl+C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        sim.stop()
