"""Camera feed -> event snapshots (never video).

When ADAS disengages, CarSense keeps ONE low-resolution frame (320x180 JPEG, ~10 kB) from the front camera and
measures whether the lane lines were actually visible (classical computer vision, ~5 ms, no neural network):
  grey -> road region -> edges (Canny) -> straight segments (Hough) -> keep lane-like slopes -> visibility score 0-100
That lets CarSense CONFIRM or QUESTION the reason the ADAS reported ("lane confidence low" vs. what the camera saw).

Privacy: only event frames are stored, inside the encrypted database, at low resolution, and deleted after 30 days.

Source:  CARSENSE_CAMERA=0 (webcam / Pi camera index) or =path/to/dashcam.mp4 ; default = simulated dashcam frames.
"""
import os
import datetime as dt
import numpy as np
import cv2

from .store import db

W, H = 320, 180
RETENTION_DAYS = 30
CAM = os.environ.get("CARSENSE_CAMERA", "sim")


# ------------------------------------------------------------------ simulated dashcam (stands in for the camera ECU)
def render(condition="clear", rng=None, phase=None):
    """Synthetic forward-camera frame. condition: clear | faded (worn markings) | rain (wet glass, low light)."""
    rng = rng if rng is not None else np.random.default_rng()
    img = np.zeros((H, W, 3), np.float32)
    hz = int(H * 0.42)                                                      # horizon
    sky = np.linspace(205, 150, hz)[:, None, None] * np.array([1.0, 0.97, 0.9])
    img[:hz] = sky
    img[hz:] = np.array([92, 92, 96])                                       # asphalt
    img[hz:] += rng.normal(0, 7, (H - hz, W, 1))                            # texture
    vx = W / 2 + rng.normal(0, 6)
    lane = np.zeros((H, W), np.float32)
    phase = rng.random() if phase is None else phase
    for x_bottom, dashed in ((W * 0.08, False), (W * 0.92, True)):
        for y in range(hz + 2, H):
            t = (y - hz) / (H - hz)                                         # 0 at horizon, 1 at bottom
            x = vx + (x_bottom - vx) * t
            half = max(0.6, 3.2 * t)
            if dashed and ((np.log(t + 0.05) * 3.2 + phase * 6.28) % 2.0) < 0.9:
                continue
            lane[y, int(max(0, x - half)):int(min(W, x + half + 1))] = 1.0
    strength = {"clear": 150.0, "faded": 45.0, "rain": 10.0}[condition]
    if condition == "faded":                                                # worn paint: broken, patchy
        lane *= (rng.random((H, W)) > 0.55)
    img += (lane * strength)[..., None]
    if condition == "rain":
        img = img * 0.62 + 30                                               # dark, low contrast
        img = cv2.GaussianBlur(img, (0, 0), 2.2)                            # wet windscreen
        for _ in range(140):                                                # droplets
            x, y, r = rng.integers(0, W), rng.integers(0, H), int(rng.integers(1, 4))
            cv2.circle(img, (int(x), int(y)), r, (175, 178, 185), -1)
    return np.clip(img, 0, 255).astype(np.uint8)


def _grab_real():
    src = int(CAM) if CAM.isdigit() else CAM
    cap = cv2.VideoCapture(src)
    try:
        ok, frame = cap.read()
        return cv2.resize(frame, (W, H), interpolation=cv2.INTER_AREA) if ok else None
    finally:
        cap.release()


def capture(reason="", rain=False, rng=None):
    if CAM != "sim":
        f = _grab_real()
        if f is not None:
            return f, "camera"
    cond = "rain" if rain or reason == "RAIN_LANE_CONF_LOW" else "faded" if reason == "FADED_LANE_MARKINGS" else "clear"
    return render(cond, rng), "simulated dashcam"


# ------------------------------------------------------------------ lane-visibility check
def lane_check(img):
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    roi = g[int(H * 0.5):, :]                                               # road in front of the car
    roi = cv2.equalizeHist(roi) if roi.std() > 25 else roi                  # don't amplify noise in murky frames
    edges = cv2.Canny(cv2.GaussianBlur(roi, (5, 5), 0), 60, 160)
    segs = cv2.HoughLinesP(edges, 1, np.pi / 180, threshold=18, minLineLength=14, maxLineGap=6)
    left = right = 0.0
    for x1, y1, x2, y2 in (segs.reshape(-1, 4) if segs is not None else []):
        if x2 == x1:
            continue
        slope = (y2 - y1) / (x2 - x1)
        if 0.25 < abs(slope) < 4:                                           # lane lines lean in towards the horizon
            length = float(np.hypot(x2 - x1, y2 - y1))
            if slope < 0 and x1 < W / 2:
                left += length
            elif slope > 0 and x1 > W / 2:
                right += length
    expect = roi.shape[0] * 1.6                                             # a clearly painted line gives about this much
    score = round(100 * (min(1, left / expect) + min(1, right / expect)) / 2)
    verdict = "clearly visible" if score >= 55 else "faint" if score >= 20 else "not visible"
    return dict(score=score, verdict=verdict)


# ------------------------------------------------------------------ storage
def store(event_id, ts, img, source):
    chk = lane_check(img)
    ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70])
    with db.lock():
        db.connect().execute("INSERT INTO frames VALUES (?,?,?,?,?,?)",
                             [int(event_id), ts, jpg.tobytes(), float(chk["score"]), chk["verdict"], source])
    return chk


def on_adas_event(event_id, ts, reason="", rain=False, rng=None):
    img, source = capture(reason, rain, rng)
    return store(event_id, ts, img, source)


def purge(now=None):
    now = now or dt.datetime.now()
    with db.lock():
        db.connect().execute("DELETE FROM frames WHERE ts < ?", [now - dt.timedelta(days=RETENTION_DAYS)])


def frame_jpeg(event_id):
    r = db.q("SELECT jpeg FROM frames WHERE event_id = ?", [int(event_id)])
    return bytes(r["jpeg"][0]) if len(r) else None
