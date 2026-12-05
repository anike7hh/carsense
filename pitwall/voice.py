"""Offline speech-to-text for push-to-talk questions (whisper.cpp, runs on the device - no audio leaves the car).

Uses whisper.cpp's official `whisper-server` as a separate process (same idea as llama-server: picks CPU
features at runtime, and a crash can never take CarSense down). Falls back to `whisper-cli` per request.

Setup (once):  put the whisper.cpp release files in ./whisper.cpp/  and a model in ./models/
               ggml-tiny.en.bin (75 MB, fastest, Pi 4)  or  ggml-base.en.bin (142 MB, more accurate, laptop / Pi 5)
"""
import io
import os
import re
import json
import time
import wave
import shutil
import tempfile
import threading
import subprocess
import urllib.request
from pathlib import Path

from .config import ROOT, THREADS

ASR_PORT = int(os.environ.get("CARSENSE_ASR_PORT", "8082"))
# Vehicle vocabulary nudges the recogniser towards the words drivers will actually say
PROMPT = ("CarSense, my EV, range, battery, Wh/km, ADAS, lane assist, disengagement, coolant pump, overheating warning, "
          "tyre pressure, city and highway, Mysore, Hosur, Tumkur, Chikmagalur, ghat road, service report, mechanic.")
STATUS = {"state": "off", "backend": None, "error": None, "model": None}
_lock = threading.Lock()
_srv = None


def model_path():
    env = os.environ.get("CARSENSE_ASR_MODEL")
    if env:
        return Path(env)
    # tiny.en first: measured on 2 ARM cores it answers in 0.8 s (p95 1.4 s) at the same 95% accuracy as base.en,
    # while base.en sometimes loops on short commands (p95 7.7 s). base.en only if chosen via CARSENSE_ASR_MODEL.
    for name in ("ggml-tiny.en.bin", "ggml-tiny.en-q5_1.bin", "ggml-base.en.bin", "ggml-base.en-q5_1.bin"):
        if (ROOT / "models" / name).exists():
            return ROOT / "models" / name
    return None


def _find(exe_name):
    d = ROOT / "whisper.cpp"
    for cand in (d / f"{exe_name}.exe", d / exe_name):
        if cand.exists():
            return cand
    found = [f for f in d.glob(f"**/{exe_name}*") if f.suffix.lower() in (".exe", "")] if d.exists() else []
    return found[0] if found else shutil.which(exe_name)


def available():
    return model_path() is not None and (_find("whisper-server") or _find("whisper-cli")) is not None \
        and STATUS["state"] != "failed"


class _Server:
    def __init__(self, exe, model):
        import atexit
        self.url = f"http://127.0.0.1:{ASR_PORT}"
        self.proc = subprocess.Popen([str(exe), "-m", str(model), "--host", "127.0.0.1", "--port", str(ASR_PORT),
                                      "-t", str(THREADS), "-nt", "-bo", "1", "-sns", "--prompt", PROMPT],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        atexit.register(self.proc.terminate)
        t0 = time.time()
        while time.time() - t0 < 60:
            if self.proc.poll() is not None:
                code = self.proc.returncode
                hint = " - install the Microsoft Visual C++ Redistributable (x64)" if code in (-1073741515, 3221225781) else ""
                raise RuntimeError(f"whisper-server exited with code {code}{hint}")
            try:
                urllib.request.urlopen(self.url + "/", timeout=1).read()
                return
            except Exception:
                time.sleep(0.3)
        raise RuntimeError("whisper-server did not start in 60 s")

    def transcribe(self, wav, secs):
        b = "----carsense" + str(time.time_ns())
        parts = []
        for k, v in (("response_format", "json"), ("temperature", "0.0"), ("best_of", "1"), ("audio_ctx", str(audio_ctx(secs)))):
            parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="q.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode()
                     + wav + b"\r\n")
        parts.append(f"--{b}--\r\n".encode())
        req = urllib.request.Request(self.url + "/inference", data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={b}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read()).get("text", "")


class _Cli:
    def __init__(self, exe, model):
        self.exe, self.model = exe, model

    def transcribe(self, wav, secs):
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            f.write(wav)
        try:
            out = subprocess.run([str(self.exe), "-m", str(self.model), "-f", f.name, "-t", str(THREADS), "-nt", "-np", "-bo", "1", "-sns",
                                  "-ac", str(audio_ctx(secs)), "--prompt", PROMPT], capture_output=True, text=True, timeout=60)
            return out.stdout
        finally:
            os.unlink(f.name)


def load():
    global _srv
    with _lock:
        if _srv is None:
            m = model_path()
            STATUS.update(state="loading", error=None, model=m.name if m else None)
            try:
                if m is None:
                    raise RuntimeError("no speech model in ./models (ggml-tiny.en.bin or ggml-base.en.bin)")
                exe = _find("whisper-server")
                if exe:
                    _srv, STATUS["backend"] = _Server(exe, m), "whisper-server"
                else:
                    exe = _find("whisper-cli")
                    if not exe:
                        raise RuntimeError("whisper.cpp not found in ./whisper.cpp")
                    _srv, STATUS["backend"] = _Cli(exe, m), "whisper-cli"
                STATUS["state"] = "ready"
            except Exception as ex:
                STATUS.update(state="failed", error=str(ex)[:160])
                raise
    return _srv


def audio_ctx(secs):
    """Whisper always encodes a 30 s window (1500 frames) - most of it silence for a 3 s question.
    Encoding only what was said (50 frames per second + margin) makes recognition several times faster."""
    return int(min(1500, max(256, (secs + 1.0) * 50 + 64)))


def _speech_level(wav):
    """RMS level of the recording (0..1); lets us ignore silence instead of transcribing noise."""
    try:
        import numpy as np
        with wave.open(io.BytesIO(wav)) as w:
            a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(float) / 32768
        return float(np.sqrt((a ** 2).mean())) if len(a) else 0.0, len(a) / 16000
    except Exception:
        return 1.0, 0.0


# Car-domain vocabulary: words a small speech model mishears (place names, acronyms) -> the word the driver meant
FIXES = [(r"\bmy ?(sore|sword|source|sorrow|surah|sure)\b|\bmysuru\b", "Mysore"),
         (r"\b(a does|aid of|eight of|a das|a dass|ada's|adas's|ev's)\b(?= disengage)", "ADAS"),
         (r"\bthe matter( re)? ?over ?(heating|keeping|eating)\b", "the battery overheating"),
         (r"\bover ?eating\b", "overheating")]


def _dedupe(t):
    """Whisper sometimes loops ('How was my last trip? How was my last trip? ...') - keep one copy."""
    m = re.match(r"^(.{6,}?)[\s,.]*(\1[\s,.!?]*)+$", t, re.I)
    if m:
        return m.group(1).strip(" ,")
    return t


def clean(text):
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text or "")       # [BLANK_AUDIO], (engine noise) ...
    t = re.sub(r"\s+", " ", t).strip().strip('"')
    t = _dedupe(t)
    for pat, word in FIXES:
        t = re.sub(pat, word, t, flags=re.I)
    if len(t) > 30 and t.lower().rstrip(".") in PROMPT.lower():                  # model echoed the vocabulary prompt on silence
        return ""
    return t


def trim_silence(wav, margin=0.25):
    """Cut the silence before and after the question (the browser waits 1.3 s of silence before sending).
    Shorter audio = faster, and trailing silence is what makes Whisper repeat itself."""
    try:
        import numpy as np
        with wave.open(io.BytesIO(wav)) as w:
            rate = w.getframerate()
            a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        win = int(rate * 0.03)
        n = len(a) // win
        if n < 5:
            return wav
        e = np.sqrt((a[:n * win].astype(float).reshape(n, win) ** 2).mean(1)) / 32768
        thr = max(0.01, 0.1 * float(np.percentile(e, 95)))
        idx = np.where(e > thr)[0]
        if not len(idx):
            return wav
        s0 = max(0, (idx[0] * win) - int(margin * rate))
        s1 = min(len(a), (idx[-1] + 1) * win + int(margin * rate))
        b = io.BytesIO()
        with wave.open(b, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(a[s0:s1].tobytes())
        return b.getvalue()
    except Exception:
        return wav


def transcribe(wav: bytes):
    t0 = time.perf_counter()
    wav = trim_silence(wav)
    level, secs = _speech_level(wav)
    if level < 0.004:
        return dict(text="", ms=0, error="I didn't hear anything - hold the mic button and speak a little louder.")
    text = clean(load().transcribe(wav, secs))
    return dict(text=text, ms=round((time.perf_counter() - t0) * 1000), seconds=round(secs, 1),
                error=None if text else "Sorry, I couldn't make that out - please try again.")


def warm_up():
    try:
        load()
    except Exception:
        pass
