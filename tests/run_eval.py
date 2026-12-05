"""Accuracy + latency evaluation against the simulator's ground-truth labels.

    python tests/run_eval.py            # uses SLM automatically if the model file exists
    python tests/run_eval.py --fast-only
Prints a summary and writes data/eval_results.csv - numbers for the slides.
"""
import argparse, json, sys, time, statistics, datetime as dt, os
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pandas as pd
from pitwall.store import db
from pitwall.llm import router
from pitwall.app import rss_mb


def truth():
    lab = db.q("SELECT * FROM labels")
    # largest planted change in efficiency = the day hot weather + faster highway driving begin
    drop_day = pd.Timestamp(lab[lab.fault == "HOT_WEATHER_AC"]["start_ts"].iloc[0]).strftime("%d %b")
    y = (dt.datetime.now() - dt.timedelta(days=1)).date()
    adas_y = len(lab[(lab.fault == "ADAS_DISENGAGE") & (pd.to_datetime(lab.start_ts).dt.date == y)])
    return dict(drop_day=drop_day, adas_y=adas_y)


def check(kind, r, T):
    t, h = (r.get("text") or "").lower(), (r.get("headline") or "")
    if kind == "range_cause":
        return "ac" in t and "drag" in t and r.get("tool") == "ledger_explain"
    if kind == "drop_day":
        return T["drop_day"] in h
    if kind == "adas_yesterday":
        return h.startswith(str(T["adas_y"]))
    if kind == "pump_cause":
        return "pump" in t
    if kind == "compare":
        return "city" in t and "highway" in t
    if kind == "brake":
        return "brake" in t
    if kind == "dtc":
        return "P0A7E" in r.get("text", "") or "1 diagnostic" in t or "p0a7e" in json.dumps(r.get("data", {})).lower()
    if kind == "max_temp":                     # must find the overheat (warning limit 55 C), not just any warm day
        import re as _re
        m = _re.search(r"(\d+(?:\.\d+)?)\s*°C", h)
        return bool(m) and 55.0 <= float(m.group(1)) < 70
    if kind == "pump_log":
        return "pump" in json.dumps(r.get("data", {})).lower()
    d = json.dumps(r.get("data", {}), ensure_ascii=False).lower()
    if kind == "whatif":
        return "km" in t and r.get("kind") == "whatif"
    if kind == "fc_tyre":
        return "rear-left" in t and "psi" in t
    if kind == "fc_brake":
        return "₹" in (r.get("text", "") + r.get("headline", ""))
    if kind == "fc_pump":
        return "pump" in (t + h.lower() + d)
    if kind == "fc_any":
        return r.get("kind") == "forecast"
    if kind == "trip":
        return r.get("kind") == "whatif" and bool(h)
    if kind == "coach":
        return h.startswith("Score")
    if kind == "report":
        return "/report" in d
    if kind == "reject":
        return r.get("tool") == "none"
    return r.get("tool") != "none"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fast-only", action="store_true")
    ap.add_argument("--force-slm", action="store_true", help="send every question through the SLM (measures SLM accuracy/latency)")
    a = ap.parse_args()
    if a.fast_only:
        router.MODEL_PATH = Path("/nonexistent")
        router.slm_available = lambda: False
    db.connect()
    T = truth()
    if router.slm_available():                 # warm-up: load model once (cold start reported separately)
        t0 = time.perf_counter(); router.warm_up(); cold = time.perf_counter() - t0
    else:
        cold = None
    for name in ("questions.json", "questions_holdout.json", "questions_features.json"):
        evaluate(name, a, T, cold)


def evaluate(name, a, T, cold):
    qs = json.loads((Path(__file__).parent / name).read_text())
    print(f"\n---------------- {name} ----------------")
    rows = []
    for item in qs:
        r = router.ask(item["q"], force_slm=a.force_slm)
        m = r["meta"]
        ok_tool = (m["tool"] == item["tool"]) if item["tool"] else m["tool"] is None
        ok = ok_tool and check(item["check"], r, T)
        rows.append(dict(q=item["q"], expected=item["tool"], got=m["tool"], route=m["route"], ok_tool=ok_tool, correct=ok,
                         ms=m["ms_total"], headline=r["headline"]))
        print(f"{'✔' if ok else '✘'} {m['route']:4} {m['ms_total']:7.1f} ms  {str(m['tool']):15} {item['q']}")
    df = pd.DataFrame(rows)
    out = Path(os.environ.get("PITWALL_DATA", Path(__file__).resolve().parent.parent / "data")) / (
        ("eval_results_slm" if a.force_slm else "eval_results") + ("_holdout" if "holdout" in name else "_features" if "features" in name else "") + ".csv")
    df.to_csv(out, index=False)
    lat = df["ms"]
    print(f"\n================ CarSense evaluation: {name} ================")
    print(f"questions            : {len(df)}")
    print(f"tool-call accuracy   : {df.ok_tool.mean() * 100:.0f}%")
    print(f"answer accuracy      : {df.correct.mean() * 100:.0f}%  (checked against simulator ground truth)")
    print(f"fast-path share      : {(df.route == 'fast').mean() * 100:.0f}%")
    print(f"latency p50 / p95    : {lat.median():.0f} ms / {lat.quantile(0.95):.0f} ms   (max {lat.max():.0f} ms)")
    if (df.route == "slm").any():
        s = df[df.route == "slm"]["ms"]
        print(f"SLM-path latency p50 : {s.median():.0f} ms (p95 {s.quantile(0.95):.0f} ms)")
    if cold:
        print(f"SLM cold load        : {cold:.1f} s")
    print(f"process RAM (RSS)    : {rss_mb()} MB")
    for f, label in (("/sys/fs/cgroup/memory.peak", "cgroup peak RAM     "), ("/sys/fs/cgroup/memory.max", "cgroup RAM limit    ")):
        try:
            v = open(f).read().strip()
            print(f"{label} : {int(v) / 1e6:.0f} MB" if v.isdigit() else f"{label} : {v}")
        except OSError:
            pass
    try:
        print(f"cgroup CPU limit     : {open('/sys/fs/cgroup/cpu.max').read().strip()}  (quota/period)")
    except OSError:
        pass
    print(f"mode                 : {'SLM for every question' if a.force_slm else 'fast path + SLM fallback' if router.slm_available() else 'fast path only'}")
    print(f"results              : {out}")


if __name__ == "__main__":
    main()
