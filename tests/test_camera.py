"""Camera event-snapshot self-test: lane-visibility check accuracy, speed and storage size.

    python tests/test_camera.py
Frames come from the simulated dashcam (clear / faded markings / rain) with a different random seed from the one used
while tuning; a real camera works the same way (CARSENSE_CAMERA=0 or a video file).
"""
import sys, time, statistics
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np, cv2
from pitwall import camera
from pitwall.store import db

rng = np.random.default_rng(2024)
expect = {"clear": "clearly visible", "faded": "not visible|faint", "rain": "not visible|faint"}
ok, ms, kb = 0, [], []
N = 50
for cond, want in expect.items():
    hits = 0
    for _ in range(N):
        img = camera.render(cond, rng)
        t = time.perf_counter(); r = camera.lane_check(img); ms.append((time.perf_counter() - t) * 1000)
        kb.append(len(cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70])[1]) / 1024)
        hits += r["verdict"] in want.split("|")
    ok += hits
    print(f"{cond:6} frames: lane verdict correct {hits}/{N}")
print(f"\n================ CarSense camera self-test ================")
print(f"lane-visibility accuracy : {ok / (3 * N) * 100:.0f}%  ({3 * N} frames, clear / faded / rain)")
print(f"check time per frame     : {statistics.median(ms):.1f} ms median ({max(ms):.1f} ms max)")
print(f"stored per event         : {statistics.mean(kb):.1f} kB (320x180 JPEG) - no video is kept")
try:
    db.connect()
    n_ev = db.q("SELECT count(*) n FROM events WHERE type='ADAS_DISENGAGE'")["n"][0]
    n_fr = db.q("SELECT count(*) n FROM frames")["n"][0]
    print(f"ADAS events with a frame : {n_fr}/{n_ev}   (database encrypted: {db.ENCRYPTION['on']})")
except Exception as ex:
    print("database not checked:", ex)
sys.exit(0 if ok / (3 * N) >= 0.9 else 1)
