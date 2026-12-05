"""Android VHAL adapter self-test: property IDs match AOSP VehicleProperty.aidl, values decode to CarSense units."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pitwall import vhal as V

AOSP = dict(PERF_VEHICLE_SPEED=0x11600207, PERF_ODOMETER=0x11600204, EV_BATTERY_LEVEL=0x11600309, RANGE_REMAINING=0x11600308,
            ENV_OUTSIDE_TEMPERATURE=0x11600703, TIRE_PRESSURE=0x17600309, HVAC_TEMPERATURE_SET=0x15600503,
            HVAC_AC_ON=0x15200505, GEAR_SELECTION=0x11400400)
ok = [V.P[k] == v for k, v in AOSP.items()]
print(f"property IDs match AOSP     : {sum(ok)}/{len(ok)}")
cases = [(V.value(V.P["PERF_VEHICLE_SPEED"], 0, 25.0), ("speed_kmh", 90.0)),
         (V.value(V.P["TIRE_PRESSURE"], 0x8, 28.0 * V.KPA_PER_PSI), ("tyre_rl_psi", 28.0)),
         (V.value(V.P["EV_BATTERY_LEVEL"], 0, 34000), ("battery_kwh", 34.0)),
         (V.value(V.P["HVAC_AC_ON"], 1, True), ("ac_on", True)),
         (V.value(V.P["GEAR_SELECTION"], 0, 0x0008), ("gear", "D"))]
dec = [V.decode(pv)[0] == want[0] and (abs(V.decode(pv)[1] - want[1]) < 1e-6 if isinstance(want[1], float) else V.decode(pv)[1] == want[1])
       for pv, want in cases]
print(f"values decoded correctly    : {sum(dec)}/{len(dec)}")
bad = V.decode(dict(V.value(V.P["PERF_VEHICLE_SPEED"], 0, 25.0), status=1))     # UNAVAILABLE must be ignored
print(f"unavailable values ignored  : {'yes' if bad is None else 'NO'}")
n, t = sum(ok) + sum(dec) + (bad is None), len(ok) + len(dec) + 1
print(f"\n================ CarSense VHAL self-test: {n}/{t} passed ================")
sys.exit(0 if n == t else 1)
