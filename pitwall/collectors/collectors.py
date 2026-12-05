"""Collectors: CAN (SocketCAN/python-can + DBC decode), SOME/IP (UDP), QNX log tail.

The CAN collector keeps a 10 Hz HOT ring buffer (last ~11 min in RAM), writes 1 Hz
averages to the WARM table, freezes flight-recorder snapshots around warnings, and
computes the Energy Ledger row when a trip ends.
"""
import json
import socket
import threading
import time
import datetime as dt
from collections import deque

import can
import cantools
import pandas as pd

from ..config import DBC_PATH, CAN_INTERFACE, CAN_CHANNEL, SOMEIP_HOST, SOMEIP_PORT, QNX_LOG_PATH, DTC_OVERTEMP
from ..sim import someip
from ..store import db
from ..analytics import ledger

DBC_TO_COL = dict(VehSpd="speed", Accel="accel", Grade="grade", AccelPedal="accel_pedal", BrakePedal="brake_pedal",
                  MotorTorque="motor_torque", Odometer="odo", PackV="pack_v", PackI="pack_i", SoC="soc",
                  CellTempMax="cell_temp_max", CoolantTemp="coolant_temp", PumpRpm="pump_rpm", WheelTempRL="wheel_temp_rl",
                  TpmsFL="tpms_fl", TpmsFR="tpms_fr", TpmsRL="tpms_rl", TpmsRR="tpms_rr", SteerTorque="steer_torque",
                  Wiper="wiper", AmbientT="ambient_t", HvacPwr="hvac_pwr", AuxPwr="aux_pwr")

STATE = {c: 0.0 for c in db.SIGNALS}
STATE.update(trip_id=None, road_type="city", frames=0, warn=0, ts=None)
HOT = deque(maxlen=10 * 660)          # 10 Hz x 11 min
LIVE_1HZ = deque(maxlen=180)          # for the UI gauges


class ReadOnlyBus:
    """CarSense may only LISTEN to the vehicle bus. This wrapper has no working send path, so no code in
    CarSense (or a prompt-injected model) can ever put a frame on the car's network. On real hardware the CAN
    controller is also set to listen-only (deploy/pi/use-can-hat.sh), so even the chip cannot transmit or ACK."""

    def __init__(self, bus):
        self._bus = bus

    def recv(self, timeout=None):
        return self._bus.recv(timeout=timeout)

    def send(self, *a, **k):
        raise PermissionError("CarSense is read-only on the vehicle bus - transmitting is not allowed")

    send_periodic = send

    def shutdown(self):
        self._bus.shutdown()


class CanCollector(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="can-collector")
        self.dbc = cantools.database.load_file(str(DBC_PATH))
        self.bus = ReadOnlyBus(can.Bus(interface=CAN_INTERFACE, channel=CAN_CHANNEL, receive_own_messages=False))
        self.ids = {m.frame_id for m in self.dbc.messages}
        self.second_buf, self.warm_buf, self.pending_snaps = [], [], []
        self.cur_second = None
        self.stop_flag = threading.Event()

    def run(self):
        while not self.stop_flag.is_set():
            msg = self.bus.recv(timeout=0.5)
            now = dt.datetime.now()
            if msg is not None and msg.arbitration_id in self.ids:
                self.handle(msg, now)
            self.tick(now)

    def handle(self, msg, now):
        dec = self.dbc.decode_message(msg.arbitration_id, msg.data)
        STATE["frames"] += 1
        self.seen = getattr(self, "seen", set()) | {msg.arbitration_id}
        for k, v in dec.items():
            if k in DBC_TO_COL:
                STATE[DBC_TO_COL[k]] = float(v)
        if "TripCounter" in dec:
            tid = int(dec["TripCounter"])
            if STATE["trip_id"] is not None and tid != STATE["trip_id"]:
                self.flush(force=True)
                prev = STATE["trip_id"]
                threading.Thread(target=ledger.add_trip, args=(prev,), daemon=True).start()
            STATE["trip_id"] = tid
        if "OverTempWarn" in dec:
            w = int(dec["OverTempWarn"])
            if w and not STATE["warn"]:
                self.on_warning(now)
            STATE["warn"] = w
        if msg.arbitration_id == self.dbc.get_message_by_name("VCU_Drive").frame_id and len(self.seen) == len(self.ids):
            # one hot sample per 10 Hz cycle, only once every message type has been received
            STATE["ts"] = now
            HOT.append({"ts": now, **{c: STATE[c] for c in db.SIGNALS}})
            self.second_buf.append({c: STATE[c] for c in db.SIGNALS})

    def tick(self, now):
        sec = now.replace(microsecond=0)
        if self.cur_second is None:
            self.cur_second = sec
        if sec > self.cur_second and self.second_buf and STATE["trip_id"] is not None:
            row = pd.DataFrame(self.second_buf).mean().to_dict()
            row.update(ts=self.cur_second, trip_id=STATE["trip_id"], road_type=STATE["road_type"])
            self.warm_buf.append(row)
            LIVE_1HZ.append(row)
            self.second_buf = []
            self.cur_second = sec
            if len(self.warm_buf) >= 5:
                self.flush()
        for snap in list(self.pending_snaps):
            if now >= snap[1] + dt.timedelta(seconds=60):
                rows = [r for r in HOT if snap[1] - dt.timedelta(seconds=600) <= r["ts"] <= snap[1] + dt.timedelta(seconds=60)]
                if rows:
                    df = pd.DataFrame(rows)
                    df.insert(0, "event_id", snap[0])
                    with db.lock():
                        con = db.connect()
                        con.register("s", df[["event_id", "ts"] + db.SIGNALS])
                        con.execute("INSERT INTO snapshots SELECT * FROM s")
                        con.unregister("s")
                self.pending_snaps.remove(snap)

    def flush(self, force=False):
        if not self.warm_buf:
            return
        df = pd.DataFrame(self.warm_buf)[["ts", "trip_id", "road_type"] + db.SIGNALS]
        self.warm_buf = []
        with db.lock():
            con = db.connect()
            con.register("wb", df)
            con.execute("INSERT INTO warm SELECT * FROM wb")
            con.unregister("wb")

    def on_warning(self, now):
        details = json.dumps(dict(dtc=DTC_OVERTEMP, cell_temp=round(STATE["cell_temp_max"], 1)))
        with db.lock():
            con = db.connect()
            con.execute("INSERT INTO events (ts,type,source,severity,trip_id,details) VALUES (?,?,?,?,?,?)",
                        [now, "BMS_OVERTEMP", "CAN", "warning", STATE["trip_id"], details])
            eid = con.execute("SELECT max(id) FROM events").fetchone()[0]
            con.execute("INSERT INTO events (ts,type,source,severity,trip_id,details) VALUES (?,?,?,?,?,?)",
                        [now, "DTC", "DIAG", "warning", STATE["trip_id"], json.dumps(dict(code=DTC_OVERTEMP, text="Battery pack over temperature"))])
        # snapshot written 60 s later so it includes what happened after the warning;
        # write the pre-event part immediately so questions can be answered right away
        rows = [r for r in HOT if r["ts"] >= now - dt.timedelta(seconds=600)]
        if rows:
            df = pd.DataFrame(rows)
            df.insert(0, "event_id", eid)
            with db.lock():
                con.register("s", df[["event_id", "ts"] + db.SIGNALS])
                con.execute("INSERT INTO snapshots SELECT * FROM s")
                con.unregister("s")
        self.pending_snaps.append((eid, now))

    def stop(self):
        self.stop_flag.set()


class SomeIpCollector(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="someip-collector")
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((SOMEIP_HOST, SOMEIP_PORT))
        self.sock.settimeout(0.5)

    def run(self):
        while True:
            try:
                data, _ = self.sock.recvfrom(1500)
            except socket.timeout:
                continue
            m = someip.unpack(data)
            if m["service"] == someip.SVC_NAV:
                STATE["road_type"] = someip.decode_road(m["payload"])
            elif m["service"] == someip.SVC_ADAS:
                d = someip.decode_adas(m["payload"])
                now = dt.datetime.now()
                with db.lock():
                    eid = db.connect().execute("INSERT INTO events (ts,type,source,severity,trip_id,details) VALUES (?,?,?,?,?,?) RETURNING id",
                                               [now, "ADAS_DISENGAGE", "SOME/IP", "info", STATE["trip_id"],
                                                json.dumps(dict(reason=d["reason"], speed_kmh=d["speed_kmh"], weather=d["weather"]))]).fetchone()[0]
                try:                                     # keep ONE front-camera frame for this event + lane-visibility check
                    from .. import camera
                    camera.on_adas_event(eid, now, d["reason"], d["weather"] == "rain")
                except Exception as ex:
                    print("camera snapshot failed:", ex)


VHAL_STATE = {"props": 0, "last": None, "values": {}, "check": {}}


class VhalCollector(threading.Thread):
    """Android Automotive VHAL properties (forwarded by an Android-side service, JSON VehiclePropValues over a
    local socket). Adds data CAN doesn't carry and cross-checks the values that both paths report."""
    def __init__(self):
        super().__init__(daemon=True, name="vhal-collector")
        from .. import vhal
        self.v = vhal
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((vhal.VHAL_HOST, vhal.VHAL_PORT))
        self.sock.settimeout(0.5)

    def run(self):
        while True:
            try:
                data, _ = self.sock.recvfrom(8192)
            except socket.timeout:
                continue
            for line in data.decode(errors="ignore").splitlines():
                try:
                    r = self.v.decode(json.loads(line))
                except ValueError:
                    continue
                if r:
                    VHAL_STATE["values"][r[0]] = r[1]
                    VHAL_STATE["props"] += 1
            VHAL_STATE["last"] = time.time()
            v = VHAL_STATE["values"]
            # data-integrity cross-check: two independent paths (CAN vs Android VHAL) must agree
            chk = {}
            if "speed_kmh" in v:
                chk["speed"] = abs(v["speed_kmh"] - STATE["speed"]) < 3
            if "ambient_c" in v:
                chk["ambient"] = abs(v["ambient_c"] - STATE["ambient_t"]) < 1
            if "tyre_rl_psi" in v:
                chk["tyre_rl"] = abs(v["tyre_rl_psi"] - STATE["tpms_rl"]) < 1
            VHAL_STATE["check"] = chk


class LogCollector(threading.Thread):
    """Tails the QNX slog2-style log file (in a real car: forwarded over vsock)."""
    def __init__(self):
        super().__init__(daemon=True, name="log-collector")

    def run(self):
        QNX_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        QNX_LOG_PATH.touch()
        with open(QNX_LOG_PATH) as f:
            f.seek(0, 2)
            while True:
                line = f.readline()
                if not line:
                    time.sleep(0.5)
                    continue
                try:
                    ts, src, level, text = line.rstrip("\n").split(" ", 3)
                    with db.lock():
                        db.connect().execute("INSERT INTO logs VALUES (?,?,?,?)",
                                             [dt.datetime.fromisoformat(ts), src.split("[")[0], level, f"{src}: {text}"])
                except ValueError:
                    pass
