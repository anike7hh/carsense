"""CarSense - main entry point.

    python -m pitwall.app            # demo: history + live simulator + collectors + UI on http://localhost:8000
    python -m pitwall.app --no-sim   # collectors + UI only (real CAN bus / ESP32 rig / separate simulator)
    python -m pitwall.app --regen    # regenerate the 4-week history first
"""
import argparse
import datetime as dt
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import ROOT, CAN_INTERFACE, MODEL_PATH
from .store import db
from .llm import router
from . import voice
from .collectors.collectors import CanCollector, SomeIpCollector, LogCollector, STATE, LIVE_1HZ
from .sim.live import LiveSim, load_control, save_control, defaults

STATIC = ROOT / "pitwall" / "ui" / "static"
app = FastAPI(title="CarSense")
app.mount("/static", StaticFiles(directory=STATIC), name="static")
_started = time.time()


def rss_mb():
    try:
        import psutil
        return round(psutil.Process(os.getpid()).memory_info().rss / 1e6)
    except Exception:
        try:
            for line in open("/proc/self/status"):
                if line.startswith("VmRSS"):
                    return round(int(line.split()[1]) / 1000)
        except Exception:
            return None


class Ask(BaseModel):
    q: str
    force_slm: bool = False


@app.get("/")
def index():
    # never cache the page, so updates show up without a hard refresh
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/report")
def service_report():
    from .report import build
    return HTMLResponse(build(), headers={"Cache-Control": "no-store, max-age=0"})


@app.post("/api/voice")
async def voice_in(request: Request):
    """Push-to-talk: the browser sends a 16 kHz mono WAV; whisper.cpp turns it into text on this device."""
    wav = await request.body()
    if not voice.available():
        return JSONResponse(dict(text="", error="Voice input is not set up on this device (see README: offline voice)."))
    try:
        return JSONResponse(voice.transcribe(wav))
    except Exception as ex:
        return JSONResponse(dict(text="", error=f"Speech recogniser error: {ex}"))


@app.post("/api/ask")
def ask(body: Ask):
    return JSONResponse(router.ask(body.q, force_slm=body.force_slm))


@app.get("/api/live")
def live():
    keys = ["speed", "soc", "cell_temp_max", "coolant_temp", "pump_rpm", "tpms_fl", "tpms_fr", "tpms_rl", "tpms_rr",
            "ambient_t", "hvac_pwr", "pack_i", "wheel_temp_rl"]
    hist = list(LIVE_1HZ)[-120:]
    return dict(state={k: round(float(STATE[k]), 1) for k in keys}, road=STATE["road_type"], trip=STATE["trip_id"],
                warn=STATE["warn"], frames=STATE["frames"],
                series=dict(cell=[round(r["cell_temp_max"], 1) for r in hist], pump=[round(r["pump_rpm"]) for r in hist],
                            speed=[round(r["speed"]) for r in hist]),
                sys=dict(rss_mb=rss_mb(), uptime_s=round(time.time() - _started), can=CAN_INTERFACE,
                         slm=router.slm_available(), model=MODEL_PATH.name,
                         slm_state=router.STATUS["state"], slm_backend=router.STATUS["backend"], slm_error=router.STATUS["error"],
                         asr=voice.available(), asr_state=voice.STATUS["state"], asr_model=voice.STATUS["model"],
                         asr_error=voice.STATUS["error"]))


@app.get("/api/control")
def get_control():
    return load_control()


@app.post("/api/control")
def set_control(body: dict):
    if body.get("reset"):
        return save_control(dict(defaults(), speedup=load_control()["speedup"],
                                 adas_disengage=load_control()["adas_disengage"]))
    return save_control(body)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-sim", action="store_true")
    ap.add_argument("--regen", action="store_true")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    db.connect()
    empty = db.q("SELECT count(*) n FROM warm")["n"][0] == 0
    if a.regen or empty:
        from .sim.scenario import generate
        print("Generating 4 weeks of simulated driving history ...")
        generate(dt.date.today() - dt.timedelta(days=1), verbose=False)
    for c in (CanCollector(), SomeIpCollector(), LogCollector()):
        c.start()
    if not a.no_sim:
        tmax = db.q("SELECT coalesce(max(trip_id), 0) t FROM warm")["t"][0]
        save_control(dict(defaults(), adas_disengage=load_control()["adas_disengage"]))
        LiveSim(trip_start=int(tmax) + 1).start()
    if router.slm_available():
        import threading
        threading.Thread(target=router.warm_up, daemon=True, name="slm-warmup").start()
    if voice.available():
        import threading
        threading.Thread(target=voice.warm_up, daemon=True, name="asr-warmup").start()
    print(f"CarSense running on http://{a.host}:{a.port}  (model file: {MODEL_PATH.name if MODEL_PATH.exists() else 'none - fast path only'})")
    import uvicorn
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
