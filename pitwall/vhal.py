"""Android Automotive Vehicle HAL (VHAL) source.

On a car running Android Automotive, the infotainment side exposes vehicle data as VHAL *properties*
(VehiclePropValue = prop id + areaId + timestamp + status + value). A small Android service subscribed through
CarPropertyManager forwards them to CarSense over a local socket (vsock / loopback) as JSON lines - no cloud.

Property IDs are built exactly like AOSP's VehicleProperty.aidl:  group | area | type | index.
CarSense uses them for data the CAN DBC doesn't carry (AC set-point, gear, range shown on the cluster) and to
CROSS-CHECK the CAN data (speed, outside temperature, tyre pressures from two independent paths must agree).
Here the simulator plays the Android side (pitwall/sim/live.py) - labelled "emulated" in the UI.
"""
import os

VHAL_HOST = "127.0.0.1"
VHAL_PORT = int(os.environ.get("CARSENSE_VHAL_PORT", "30510"))

SYSTEM = 0x10000000                                          # VehiclePropertyGroup.SYSTEM
GLOBAL, SEAT, WHEEL = 0x01000000, 0x05000000, 0x07000000     # VehicleArea
INT32, BOOLEAN, FLOAT = 0x00400000, 0x00200000, 0x00600000   # VehiclePropertyType


def prop(index, area, typ):
    return SYSTEM | area | typ | index


P = dict(
    PERF_VEHICLE_SPEED=prop(0x0207, GLOBAL, FLOAT),          # m/s        (0x11600207)
    PERF_ODOMETER=prop(0x0204, GLOBAL, FLOAT),               # km         (0x11600204)
    EV_BATTERY_LEVEL=prop(0x0309, GLOBAL, FLOAT),            # Wh         (0x11600309)
    RANGE_REMAINING=prop(0x0308, GLOBAL, FLOAT),             # m          (0x11600308)
    ENV_OUTSIDE_TEMPERATURE=prop(0x0703, GLOBAL, FLOAT),     # degC       (0x11600703)
    TIRE_PRESSURE=prop(0x0309, WHEEL, FLOAT),                # kPa/wheel  (0x17600309)
    HVAC_TEMPERATURE_SET=prop(0x0503, SEAT, FLOAT),          # degC/seat  (0x15600503)
    HVAC_AC_ON=prop(0x0505, SEAT, BOOLEAN),                  #            (0x15200505)
    GEAR_SELECTION=prop(0x0400, GLOBAL, INT32),              # VehicleGear(0x11400400)
)
NAME = {v: k for k, v in P.items()}
WHEEL_AREA = {0x1: "fl", 0x2: "fr", 0x8: "rl", 0x4: "rr"}    # VehicleAreaWheel: LEFT_FRONT, RIGHT_FRONT, LEFT_REAR, RIGHT_REAR
SEAT_ROW_1_LEFT = 0x0001
GEAR = {0x0001: "N", 0x0002: "R", 0x0004: "P", 0x0008: "D"}
AVAILABLE = 0                                                # VehiclePropertyStatus.AVAILABLE
KPA_PER_PSI = 6.894757


def value(prop_id, area, v):
    """Build a VehiclePropValue the way the Android forwarder sends it."""
    t = prop_id & 0x00FF0000
    key = "floatValues" if t == FLOAT else "int32Values"
    if t == BOOLEAN:
        v = int(bool(v))
    return dict(prop=prop_id, areaId=area, status=AVAILABLE, value={key: [v]})


def decode(pv):
    """VehiclePropValue -> (CarSense field, value in CarSense units) or None."""
    if pv.get("status", AVAILABLE) != AVAILABLE:
        return None
    name = NAME.get(pv.get("prop"))
    vals = pv.get("value", {})
    v = (vals.get("floatValues") or vals.get("int32Values") or [None])[0]
    if name is None or v is None:
        return None
    if name == "PERF_VEHICLE_SPEED":
        return "speed_kmh", v * 3.6
    if name == "PERF_ODOMETER":
        return "odo_km", v
    if name == "EV_BATTERY_LEVEL":
        return "battery_kwh", v / 1000
    if name == "RANGE_REMAINING":
        return "range_km", v / 1000
    if name == "ENV_OUTSIDE_TEMPERATURE":
        return "ambient_c", v
    if name == "TIRE_PRESSURE":
        w = WHEEL_AREA.get(pv.get("areaId"))
        return (f"tyre_{w}_psi", v / KPA_PER_PSI) if w else None
    if name == "HVAC_TEMPERATURE_SET":
        return "ac_set_c", v
    if name == "HVAC_AC_ON":
        return "ac_on", bool(v)
    if name == "GEAR_SELECTION":
        return "gear", GEAR.get(int(v), str(v))
    return None
