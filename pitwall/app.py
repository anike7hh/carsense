"""CarSense - main entry point.

    python -m pitwall.app            # demo: history + live simulator + collectors + UI on http://localhost:8000
    python -m pitwall.app --no-sim   # collectors + UI only (real CAN bus / ESP32 rig / separate simulator)
    python -m pitwall.app --regen    # regenerate the 4-week history first
"""
import argparse
import datetime as dt
import os
import time

import pandas as pd

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import ROOT, CAN_INTERFACE, MODEL_PATH
from .store import db
from .llm import router
from . import voice, security
from .collectors.collectors import CanCollector, SomeIpCollector, LogCollector, VhalCollector, STATE, LIVE_1HZ, VHAL_STATE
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
    sid: str | None = None              # per-screen id, so follow-up questions know the previous answer


@app.get("/")
def index():
    # never cache the page, so updates show up without a hard refresh
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store, max-age=0"})


PIN_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CarSense - Service PIN</title><style>body{font-family:"Segoe UI",Arial;background:#F7F4FC;color:#1D0F33;display:grid;place-items:center;height:100vh;margin:0}
form{background:#fff;padding:28px 32px;border-radius:18px;text-align:center;border-top:4px solid #4B0082;box-shadow:0 20px 50px rgba(75,0,130,.18)}
input{font-size:24px;width:170px;text-align:center;letter-spacing:8px;padding:9px;border-radius:10px;border:1.5px solid #D9CDEA;background:#FBF9FE;color:#1D0F33}
button{margin-top:14px;font-size:16px;padding:10px 20px;border:0;border-radius:10px;background:linear-gradient(135deg,#4B0082,#7B2FBE);color:#fff;font-weight:700}
p{color:#DC2626;min-height:18px}</style></head><body>
<form onsubmit="go(event)"><h3>🔒 Service report – enter service PIN</h3><input id="p" type="password" inputmode="numeric" autofocus><br>
<button>Unlock</button><p id="m"></p></form><script>async function go(e){e.preventDefault();
const r=await (await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pin:document.getElementById('p').value})})).json();
if(r.ok)location.reload();else document.getElementById('m').textContent=r.error}</script></body></html>"""


def _svc(request: Request):
    return security.is_service(request.cookies.get(security.COOKIE))


@app.get("/report")
def service_report(request: Request):
    if not _svc(request):                         # service data needs the service PIN
        return HTMLResponse(PIN_PAGE, status_code=401, headers={"Cache-Control": "no-store"})
    from .report import build
    return HTMLResponse(build(), headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/api/frame/{event_id}")
def frame(event_id: int):
    """One low-resolution camera frame kept for an ADAS event (stored encrypted, deleted after 30 days)."""
    from . import camera
    jpg = camera.frame_jpeg(event_id)
    if jpg is None:
        return JSONResponse(dict(error="no frame"), status_code=404)
    from fastapi.responses import Response
    return Response(jpg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/login")
def login(body: dict):
    tok, msg = security.login(str(body.get("pin", "")))
    if not tok:
        return JSONResponse(dict(ok=False, error=msg), status_code=401)
    r = JSONResponse(dict(ok=True))
    r.set_cookie(security.COOKIE, tok, httponly=True, samesite="strict", max_age=security.SESSION_HOURS * 3600)
    return r


@app.post("/api/logout")
def logout(request: Request):
    security.logout(request.cookies.get(security.COOKIE))
    r = JSONResponse(dict(ok=True))
    r.delete_cookie(security.COOKIE)
    return r


@app.get("/api/session")
def session(request: Request):
    return dict(service=_svc(request))


@app.post("/api/pin")
def change_pin(body: dict, request: Request):
    if not _svc(request):
        return JSONResponse(dict(ok=False, error="Service PIN required"), status_code=401)
    try:
        security.set_pin(str(body.get("pin", "")))
    except ValueError as ex:
        return JSONResponse(dict(ok=False, error=str(ex)), status_code=400)
    return dict(ok=True)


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
    return JSONResponse(router.ask(body.q, force_slm=body.force_slm, sid=body.sid))


@app.get("/api/live")
def live():
    keys = ["speed", "soc", "cell_temp_max", "coolant_temp", "pump_rpm", "tpms_fl", "tpms_fr", "tpms_rl", "tpms_rr",
            "ambient_t", "hvac_pwr", "pack_i", "wheel_temp_rl"]
    hist = list(LIVE_1HZ)[-120:]
    from . import alerts as AL
    return dict(alerts=AL.recent()[-5:], state={k: round(float(STATE[k]), 1) for k in keys}, road=STATE["road_type"], trip=STATE["trip_id"],
                warn=STATE["warn"], frames=STATE["frames"],
                series=dict(cell=[round(r["cell_temp_max"], 1) for r in hist], pump=[round(r["pump_rpm"]) for r in hist],
                            speed=[round(r["speed"]) for r in hist]),
                sys=dict(rss_mb=rss_mb(), uptime_s=round(time.time() - _started), can=CAN_INTERFACE,
                         slm=router.slm_available(), model=MODEL_PATH.name,
                         slm_state=router.STATUS["state"], slm_backend=router.STATUS["backend"], slm_error=router.STATUS["error"],
                         asr=voice.available(), asr_state=voice.STATUS["state"], asr_model=voice.STATUS["model"],
                         asr_error=voice.STATUS["error"], encrypted=db.ENCRYPTION["on"], enc_info=db.ENCRYPTION["reason"],
                         can_read_only=True,
                         vhal=dict(live=bool(VHAL_STATE["last"] and time.time() - VHAL_STATE["last"] < 3),
                                   props=len(VHAL_STATE["values"]), agree=all(VHAL_STATE["check"].values()) if VHAL_STATE["check"] else None,
                                   ac_set=VHAL_STATE["values"].get("ac_set_c"), gear=VHAL_STATE["values"].get("gear"),
                                   range=VHAL_STATE["values"].get("range_km"), ac_on=VHAL_STATE["values"].get("ac_on"))))


@app.get("/api/control")
def get_control():
    return load_control()


@app.post("/api/control")
def set_control(body: dict, request: Request):
    if not _svc(request):                         # fault injection = service/demo rig only
        return JSONResponse(dict(error="Service PIN required"), status_code=401)
    if body.get("reset"):
        return save_control(dict(defaults(), speedup=load_control()["speedup"],
                                 adas_disengage=load_control()["adas_disengage"]))
    return save_control(body)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-sim", action="store_true")
    ap.add_argument("--regen", action="store_true")
    ap.add_argument("--keep-history", action="store_true", help="don't refresh the simulated history on a new day")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    db.connect()
    if db.ENCRYPTION["on"]:                       # remove the old unencrypted copy, if an earlier version left one
        for f in (db.DB_PATH, db.DB_PATH.with_name(db.DB_PATH.name + ".wal")):
            if f.exists():
                f.unlink()
                print(f"Removed old unencrypted file {f.name}")
    empty = db.q("SELECT count(*) n FROM warm")["n"][0] == 0
    if not empty and db.q("SELECT count(*) n FROM frames")["n"][0] == 0 and \
            db.q("SELECT count(*) n FROM events WHERE type='ADAS_DISENGAGE'")["n"][0] > 0:
        empty = True                              # history from an older version without camera frames -> rebuild once
    stale = False
    if not empty and not a.keep_history:
        # Demo history is anchored to "yesterday" (3 ADAS events, rain, faded lines...). On a new day, rebuild it
        # so questions like "ADAS disengagements from yesterday" keep matching the story.
        try:                                      # labels are written only by the history generator
            last = db.q("SELECT max(start_ts) t FROM labels")["t"][0]
            stale = last is not None and pd.Timestamp(last).date() < dt.date.today() - dt.timedelta(days=1)
        except Exception:
            stale = False
    if a.regen or empty or stale:
        from .sim.scenario import generate
        print("New day - refreshing the simulated 4-week history so it ends yesterday ..." if stale and not (a.regen or empty)
              else "Generating 4 weeks of simulated driving history ...")
        generate(dt.date.today() - dt.timedelta(days=1), verbose=False)
    from . import camera
    camera.purge()                                # camera frames older than 30 days are deleted
    for c in (CanCollector(), SomeIpCollector(), LogCollector(), VhalCollector()):
        c.start()
    from .alerts import AlertEngine                  # proactive alerts: CarSense speaks up before trouble
    AlertEngine(LIVE_1HZ, STATE, lambda: load_control().get("speedup", 1)).start()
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
    print(f"Storage: {'ENCRYPTED - ' if db.ENCRYPTION['on'] else 'not encrypted - '}{db.ENCRYPTION['reason']}")
    if not security.PIN_FILE.exists():
        security._pin_record()
        print(f"Service-mode PIN: {security.DEFAULT_PIN}  (change it in Service mode or: python -m pitwall.security --set-pin NNNN)")
    print(f"CarSense running on http://{a.host}:{a.port}  (model file: {MODEL_PATH.name if MODEL_PATH.exists() else 'none - fast path only'})")
    import uvicorn
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
