"""End-to-end voice benchmark: spoken question -> on-device speech recognition -> router -> answer.

Speech is synthesised with espeak-ng (robotic, two accents) so the test is repeatable on any machine;
real human speech is usually recognised BETTER than espeak's robot voice.
    python tests/bench_voice.py            # needs espeak-ng, whisper.cpp and a ggml model in ./models
"""
import io, sys, json, time, wave, subprocess, tempfile, statistics, os
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np
from pitwall.store import db
from pitwall.llm import router
from pitwall import voice

QUESTIONS = [
    ("Why has my driving range reduced over the last two weeks?", "ledger_explain"),
    ("When did fuel efficiency show the largest drop?", "trend"),
    ("Show all ADAS disengagement events from yesterday.", "events"),
    ("What happened before the battery overheating warning?", "before_event"),
    ("Compare energy consumption between city and highway driving.", "compare"),
    ("How far can I go?", "status"),
    ("Can I reach Mysore?", "can_i_make_it"),
    ("What will I need to fix soon?", "forecast"),
    ("How was my last trip?", "trip_report"),
    ("Make a service report for my mechanic.", "service_report"),
]
VOICES = ["en-us", "en-gb"]


def speak(text, v):
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        path = f.name
    subprocess.run(["espeak-ng", "-v", v, "-s", "155", "-w", path, text], check=True, capture_output=True)
    with wave.open(path) as w:
        rate, a = w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(float)
    os.unlink(path)
    n = int(len(a) * 16000 / rate)                                  # resample to 16 kHz
    a = np.interp(np.linspace(0, len(a) - 1, n), np.arange(len(a)), a)
    a = np.r_[np.zeros(4000), a, np.zeros(6000)]                     # a little silence before/after, like a real tap
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(a.astype(np.int16).tobytes())
    return b.getvalue(), n / 16000


def main():
    db.connect()
    if not voice.available():
        sys.exit("voice not available: need ./whisper.cpp and models/ggml-*.en.bin")
    t0 = time.perf_counter(); voice.load(); cold = time.perf_counter() - t0
    if router.slm_available():
        router.warm_up()
    rows = []
    for v in VOICES:
        for q, tool in QUESTIONS:
            wav, secs = speak(q, v)
            r = voice.transcribe(wav)
            t1 = time.perf_counter()
            a = router.ask(r["text"]) if r["text"] else dict(meta=dict(tool=None))
            ans_ms = (time.perf_counter() - t1) * 1000
            ok = a["meta"]["tool"] == tool
            rows.append(dict(voice=v, q=q, heard=r["text"], ok=ok, audio_s=secs, asr_ms=r["ms"], answer_ms=ans_ms))
            print(f"{'✔' if ok else '✘'} {v} asr {r['ms']:5.0f} ms + answer {ans_ms:5.0f} ms | heard: {r['text']}")
    asr = [r["asr_ms"] for r in rows]
    tot = [r["asr_ms"] + r["answer_ms"] for r in rows]
    p95 = lambda x: sorted(x)[max(0, int(round(0.95 * len(x))) - 1)]
    print(f"\n================ CarSense voice benchmark ================")
    print(f"speech model         : {voice.STATUS['model']} via {voice.STATUS['backend']} (cold start {cold:.1f} s)")
    print(f"spoken questions     : {len(rows)} ({len(QUESTIONS)} questions x {len(VOICES)} synthetic voices)")
    print(f"correct tool chosen  : {sum(r['ok'] for r in rows) / len(rows) * 100:.0f}%  (speech -> text -> router)")
    print(f"avg question length  : {statistics.mean(r['audio_s'] for r in rows):.1f} s of speech")
    print(f"speech-to-text p50/95: {statistics.median(asr):.0f} / {p95(asr):.0f} ms")
    print(f"end of speech->answer: {statistics.median(tot):.0f} / {p95(tot):.0f} ms (p50 / p95)")
    print(f"LLM mode             : {'fast path + SLM fallback' if router.slm_available() else 'fast path only'}")
    out = Path(os.environ.get("PITWALL_DATA", Path(__file__).resolve().parent.parent / "data")) / "voice_results.json"
    out.write_text(json.dumps(rows, indent=1))


if __name__ == "__main__":
    main()
