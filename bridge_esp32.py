"""ESP32 knob bridge: USB serial -> simulator fault inputs -> real CAN frames.

    python -m pitwall.bridge_esp32 --port COM5            (Windows)
    python -m pitwall.bridge_esp32 --port /dev/ttyUSB0    (Linux)

Warming the temperature sensor with your fingers (or a hair-dryer) raises the
'battery' temperature. --gain amplifies small real changes so a few degrees of
hand warmth can reach the 55 degC over-temperature threshold safely - no heater needed.
"""
import argparse
import time
import serial

from .sim.live import save_control, load_control


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", required=True)
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--gain", type=float, default=3.0, help="temperature amplification around the starting value")
    ap.add_argument("--base", type=float, default=30.0, help="battery temperature shown when the sensor is at room temp")
    a = ap.parse_args()
    ser = serial.serial_for_url(a.port, a.baud, timeout=1)   # also accepts loop:// for testing
    room, adas0 = None, None
    print(f"Listening on {a.port}. Turn the knob / warm the sensor / press the button.")
    last = 0
    while True:
        line = ser.readline().decode(errors="ignore").strip()
        if not line.startswith("PW,"):
            continue
        vals = dict(kv.split("=") for kv in line[3:].split(","))
        upd = dict(ext_tyre_rl=float(vals["tyre"]))
        t = float(vals["temp"])
        if t == t:                                   # not NaN
            room = t if room is None else room
            upd["ext_cell_temp"] = round(a.base + (t - room) * a.gain, 1)
        rpm = float(vals["rpm"])
        if rpm > 0:
            upd["ext_pump_rpm"] = rpm
        adas = int(vals["adas"])
        if adas0 is None:
            adas0 = adas
        elif adas != adas0:
            upd["adas_disengage"] = load_control()["adas_disengage"] + (adas - adas0)
            adas0 = adas
        if time.time() - last > 0.2:
            save_control(upd)
            last = time.time()
            print(f"\rtyre RL {upd['ext_tyre_rl']:5.1f} psi | battery {upd.get('ext_cell_temp', '-')} °C | pump {rpm:.0f} rpm | ADAS presses {adas}   ", end="")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        save_control(dict(ext_tyre_rl=None, ext_cell_temp=None, ext_pump_rpm=None))
        print("\nBridge stopped, simulator back to its own values.")
