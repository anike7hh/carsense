"""Follow-up conversation self-test: two- and three-turn dialogues, checked against what the answer must contain."""
import sys, json, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pitwall.store import db
from pitwall.llm import router

DIALOGS = [
    (["Why has my driving range reduced over the last two weeks?", "and over the last month?"], "ledger_explain", lambda r: "Range" in r["headline"]),
    (["Why has my driving range reduced over the last two weeks?", "how do I fix it?"], "forecast", lambda r: "brake" in json.dumps(r).lower()),
    (["When did fuel efficiency show the largest drop?", "why?"], "ledger_explain", lambda r: "Wh/km" in r["text"]),
    (["What was the highest battery temperature in the last 2 weeks?", "why?"], "before_event", lambda r: "pump" in r["text"]),
    (["What was the highest battery temperature in the last 2 weeks?", "and the coolant pump?"], "query", lambda r: "rpm" in r["headline"]),
    (["What was the highest battery temperature in the last 2 weeks?", "show me a graph"], "query", lambda r: r["kind"] == "series"),
    (["What was my average speed last week?", "only on the highway?"], "query", lambda r: r["meta"]["args"].get("road_type") == "highway"),
    (["Show all ADAS disengagement events from yesterday.", "what about last week?"], "events", lambda r: "ADAS" in r["headline"]),
    (["Show all ADAS disengagement events from yesterday.", "show me that as a chart"], "events", lambda r: True),
    (["Is anything wrong with my car?", "how much will it cost?"], "forecast", lambda r: "₹" in json.dumps(r, ensure_ascii=False)),
    (["Is anything wrong with my car?", "is it serious?"], "forecast", lambda r: r["kind"] == "forecast"),
    (["What happened before the battery overheating warning?", "what should I do?"], "forecast", lambda r: "pump" in json.dumps(r).lower()),
    (["Can I reach Mysore?", "what about Coorg?"], "can_i_make_it", lambda r: "coorg" in json.dumps(r).lower() or "250" in r["text"]),
    (["Can I reach Mysore?", "and back?"], "can_i_make_it", lambda r: "290" in r["text"] or "round" in r["text"].lower() or "back" in r["text"].lower()),
    (["What will I need to fix soon?", "why?"], "anomalies", lambda r: "brake" in r["text"].lower()),
    (["Why has my driving range reduced over the last two weeks?", "and last month?", "how do I fix it?"], "forecast", lambda r: "brake" in json.dumps(r).lower()),
    # must NOT be treated as follow-ups (new, complete questions)
    (["Is anything wrong with my car?", "Compare energy consumption between city and highway driving."], "compare", lambda r: True),
    (["Can I reach Mysore?", "What's the capital of France?"], None, lambda r: True),
]

def main():
    db.connect()
    ok = 0
    for turns, want, chk in DIALOGS:
        sid = uuid.uuid4().hex
        for q in turns:
            r = router.ask(q, sid=sid)
        good = r["meta"]["tool"] == want and chk(r)
        ok += good
        print(f"{'✔' if good else '✘'} {' → '.join(turns):100} -> {r['meta']['tool']} ({r['meta']['route']}) {r['headline'][:40]}")
    print(f"\n================ CarSense follow-up self-test: {ok}/{len(DIALOGS)} dialogues correct ================")
    sys.exit(0 if ok == len(DIALOGS) else 1)

if __name__ == "__main__":
    main()
