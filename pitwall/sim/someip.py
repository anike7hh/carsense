"""Minimal SOME/IP wire format (AUTOSAR header) over UDP - enough to carry ADAS and
navigation events exactly as a real Ethernet ECU would put them on the wire.

Header (16 bytes, big-endian):
  Service ID (2) | Method/Event ID (2) | Length (4) | Client ID (2) | Session ID (2)
  Protocol ver (1) | Interface ver (1) | Message type (1) | Return code (1)
"""
import struct

SVC_ADAS, SVC_NAV = 0x1001, 0x1002
EVT_ADAS_STATE, EVT_ROAD_TYPE = 0x8001, 0x8001
MSG_NOTIFICATION = 0x02

ADAS_REASONS = ["NONE", "DRIVER_OVERRIDE", "RAIN_LANE_CONF_LOW", "FADED_LANE_MARKINGS"]
ROAD_TYPES = ["city", "highway"]

_session = 0


def pack(service, event, payload: bytes) -> bytes:
    global _session
    _session = (_session + 1) & 0xFFFF
    return struct.pack(">HHIHHBBBB", service, event, 8 + len(payload), 0x0001, _session, 1, 1, MSG_NOTIFICATION, 0) + payload


def unpack(data: bytes):
    service, event, length, client, session, pv, iv, mt, rc = struct.unpack(">HHIHHBBBB", data[:16])
    return dict(service=service, event=event, session=session, msg_type=mt, payload=data[16:8 + length])


def adas_event(state: int, reason: str, speed_kmh: float, rain: bool) -> bytes:
    return pack(SVC_ADAS, EVT_ADAS_STATE,
                struct.pack(">BBHB", state, ADAS_REASONS.index(reason), int(speed_kmh * 10), 1 if rain else 0))


def decode_adas(payload: bytes):
    state, reason, spd, rain = struct.unpack(">BBHB", payload[:5])
    return dict(state=state, reason=ADAS_REASONS[reason], speed_kmh=spd / 10, weather="rain" if rain else "clear")


def road_event(road: str) -> bytes:
    return pack(SVC_NAV, EVT_ROAD_TYPE, struct.pack(">B", ROAD_TYPES.index(road)))


def decode_road(payload: bytes):
    return ROAD_TYPES[payload[0]]
