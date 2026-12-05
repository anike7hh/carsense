"""Drive-cycle generator: realistic city (stop-go) and highway speed profiles, 1 Hz.

Used when CARLA is not available. Produces target speed (km/h), road type and grade
for every second of a trip.
"""
import numpy as np


def _rate_limit(targets_kmh, acc, dec):
    """Turn a stepwise target-speed list into a smooth, physically possible profile."""
    out = np.zeros(len(targets_kmh))
    v = 0.0
    for k, t in enumerate(targets_kmh):
        tv = t / 3.6
        if tv > v:
            v = min(tv, v + acc)
        else:
            v = max(tv, v - dec)
        out[k] = v * 3.6
    return out


def city(rng, km, aggressive=False):
    tgt, dist = [], 0.0
    while dist < km * 1000:
        cruise = rng.uniform(25, 50) * (1.15 if aggressive else 1.0)
        n = int(rng.uniform(25, 70))
        tgt += [cruise] * n
        dist += cruise / 3.6 * n
        tgt += [0.0] * int(rng.uniform(8, 35))          # signal / traffic stop
    acc, dec = (3.0, 3.5) if aggressive else (1.4, 2.0)
    prof = _rate_limit(tgt + [0.0] * 15, acc, dec)
    return prof


def highway(rng, km, cruise, aggressive=False):
    n_est = int(km * 1000 / (cruise / 3.6))
    base = cruise + (10 if aggressive else 0)
    wander = np.cumsum(rng.normal(0, 0.4, n_est))
    wander = np.clip(wander - np.linspace(0, wander[-1], n_est), -6, 6)
    tgt = list(np.clip(base + wander, 50, 125))
    acc, dec = (2.5, 3.0) if aggressive else (1.0, 1.5)
    return _rate_limit(tgt, acc, dec)


def grade_profile(rng, n, hill=None, start=None):
    g = np.cumsum(rng.normal(0, 0.05, n))
    g = np.clip(g - np.linspace(0, g[-1], n), -1.5, 1.5)
    g -= g.mean()                               # trips start and end at similar altitude
    if hill:                                   # (start_frac, length_s, pct); start index overrides start_frac
        s = int(hill[0] * n) if start is None else start
        g[s:s + hill[1]] = hill[2]
        g[s + hill[1]:s + hill[1] + 200] = -hill[2] * 0.6
    return g


def make_trip(rng, plan, hwy_speed=80, aggressive=False, hill=None):
    """plan: list of (road_type, km). Returns dict of arrays at 1 Hz."""
    speeds, roads = [], []
    for road, km in plan:
        seg = city(rng, km, aggressive) if road == "city" else highway(rng, km, hwy_speed, aggressive)
        speeds.append(seg)
        roads += [road] * len(seg)
    v = np.concatenate(speeds)
    v[-1] = 0.0
    roads = np.array(roads)
    hw = np.where(roads == "highway")[0]
    start = int(hw[0]) + 60 if (hill and len(hw)) else None      # hills sit on the highway (ghat section)
    return dict(speed_kmh=v, road=roads, grade=grade_profile(rng, len(v), hill, start),
                hill_start=start if start is not None else (int(hill[0] * len(v)) if hill else None))
