"""Follow-up conversation: understand short questions that depend on the previous answer.

    "Why has my range dropped?"  ->  "and last month?"        (same question, new period)
    "Max cell temp this week"    ->  "what about the coolant?" (same question, new signal)
    "When did efficiency drop?"  ->  "why?"                    (explain it with the Energy Ledger)
    "Is anything wrong?"         ->  "how do I fix it?"        (repair advice + cost for that fault)
    "ADAS events yesterday"      ->  "show me a graph"         (same data, chart)
    "Can I reach Mysore?"        ->  "what about Coorg?"        (same planner, new place)
Context is kept per screen (session id) in memory only - nothing is stored on disk.
"""
import re
import time

CTX = {}                    # session id -> last successful turn
MAX_AGE_S = 15 * 60

PERIOD = (r"yesterday|today|this (week|month)|(last|past|previous|over the last|in the last)\s+(\d+|\w+)?\s*(day|week|month)s?|"
          r"\b(mon|tues|wednes|thurs|fri|satur|sun)day\b|\d{1,2}\s*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)|week before|month before")
LEAD = r"^\s*(and|but|also|then|so|ok(ay)?|what about|how about|same for|and what about|and how about|now)\b"
WHY = r"^\s*(and )?(but )?why\b|what caused (it|that|this)|what('s| is) the (reason|cause)|explain (it|that|this|why)|how come\b"
FIX = (r"how (do|can|should) i (fix|solve|repair|stop|prevent|improve)|what (should|can) i do|is it (serious|dangerous|safe)|"
       r"how much (will|does|would) (it|that|this) cost|what will it cost|when should i (fix|get)|fix (it|that|this)\b|can i still drive")
GRAPH = r"(show|give|draw)( me)?( it| that| this)?( as| in)? (a |the )?(graph|chart|plot|trend)|^\s*(plot|chart|graph) (it|that|this)|as a (graph|chart)"
ROAD = r"\b(only )?(on|for|in) (the )?(highway|expressway|city|town)\b|^\s*(and )?(on )?(the )?(highway|city)\??\s*$"


def remember(sid, q, tool, args, res):
    if sid and tool:
        CTX[sid] = dict(q=q, tool=tool, args=dict(args or {}), t=time.time(), res_tool=res.get("tool"))
        if len(CTX) > 200:                                          # bounded memory
            for k in sorted(CTX, key=lambda k: CTX[k]["t"])[:50]:
                CTX.pop(k, None)


def _is_short_followup(t):
    words = len(re.findall(r"\w+", t))
    return words <= 9 and (re.search(LEAD, t) or re.search(WHY, t) or re.search(FIX, t) or re.search(GRAPH, t)
                           or re.fullmatch(r"\s*(" + PERIOD + r")\s*\??\s*", t) or re.search(ROAD, t))


def resolve(sid, q, now, parse_period, two_windows, signal_of, agg_of, want_graph, highlight_mode):
    """Return (tool, args, note) for a follow-up, or None to treat the question normally."""
    last = CTX.get(sid or "")
    if not last or time.time() - last["t"] > MAX_AGE_S:
        return None
    t = q.lower().strip()
    if not _is_short_followup(t):
        return None
    tool, args = last["tool"], dict(last["args"])
    prev = last["q"]

    # 1. "why?" -> explain with the Energy Ledger / flight recorder / hidden-fault detector
    if re.search(WHY, t):
        if tool == "query" and args.get("signal") in ("cell_temp_max", "coolant_temp", "pump_rpm"):
            return "before_event", dict(type="BMS_OVERTEMP"), "why that temperature"
        if tool == "forecast":
            return "anomalies", {}, "why it needs fixing"
        if tool in ("trend", "range_trend", "query", "status", "daily_summary", "compare", "what_if", "trip_report", "can_i_make_it"):
            a0, a1, b0, b1 = two_windows(prev + " " + t, now)
            return "ledger_explain", dict(a_start=a0, a_end=a1, b_start=b0, b_end=b1), "why energy use changed"
        if tool in ("before_event", "events", "anomalies", "ledger_explain"):
            return tool, args, "same explanation"
    # 2. "how do I fix it?" / "how much will it cost?" -> maintenance advice for that fault
    if re.search(FIX, t):
        focus = {"anomalies": "brake costing", "before_event": "coolant pump overheat", "ledger_explain": "brake costing"}.get(tool)
        if tool == "query" and args.get("signal") == "tpms_rl":
            focus = "tyre"
        if tool == "ledger_explain" and re.search(r"improve|stop|prevent", t):
            return "what_if", dict(q="what if I set the AC to 24", start=args.get("b_start"), end=args.get("b_end")), "what you can change"
        if tool == "trip_report":
            return "trip_report", dict(q=prev, now=now), "tips from your trip"
        if focus or tool == "forecast":
            return "forecast", dict(q=focus or prev, now=now), "repair advice"
    # 3. "show me a graph"
    if re.search(GRAPH, t) and tool in ("query", "events", "daily_summary"):
        args["plot"] = True
        if tool == "query":
            args["highlight"] = highlight_mode(prev)
            args["highlight_q"] = prev
        return tool, args, "as a chart"
    # 4. a different place for the trip planner
    if tool == "can_i_make_it":
        from ..analytics.planner import PLACES
        if any(p in t for p in PLACES) or re.search(r"\d+\s*(km|kms)", t) or re.search(r"and back|round ?trip|return", t):
            new_place = any(p in t for p in PLACES)
            base = re.sub(r"\b(" + "|".join(map(re.escape, PLACES)) + r")\b", "", prev.lower()) if new_place else prev
            return "can_i_make_it", dict(q=base + " " + t, now=now), "new destination"
    # 5. a different signal: "what about the coolant?"
    sig = signal_of(t)
    if sig and tool == "query":
        args["signal"] = sig
        if re.search(r"max|highest|peak|min|lowest|average|avg|now|current", t):
            args["agg"] = agg_of(t)
        if re.search(PERIOD, t):
            args["start"], args["end"] = parse_period(t, now, 7)
        return "query", args, "same question, different signal"
    # 6. road type: "only on the highway?"
    m = re.search(r"highway|expressway|city|town", t)
    if m and tool == "query":
        args["road_type"] = "highway" if m.group(0) in ("highway", "expressway") else "city"
        return "query", args, f"{args['road_type']} only"
    # 7. a different period: "and last month?", "what about yesterday?"
    if re.search(PERIOD, t):
        if tool == "ledger_explain":
            b0, b1 = parse_period(t, now, 14)
            if (b1 - b0).days > 14:                    # long period: compare its first half with its second half
                mid = b0 + (b1 - b0) / 2
                return tool, dict(a_start=b0, a_end=mid, b_start=mid, b_end=b1), "new period (first half vs second half)"
            a0, a1, b0, b1 = two_windows(t, now)
            return tool, dict(a_start=a0, a_end=a1, b_start=b0, b_end=b1), "new period"
        if "start" in args:
            args["start"], args["end"] = parse_period(t, now, 7)
            if tool == "what_if":
                args["q"] = prev
            return tool, args, "new period"
        if tool in ("trip_report",):
            return tool, dict(q=t, now=now), "new period"
    return None
