"""Question -> tool call -> answer.

1. Normalise: resolve time words ("yesterday", "last two weeks") into real dates.
2. Route: a fast intent matcher handles common questions in milliseconds.
   Anything else goes to the on-device SLM (Qwen2.5-0.5B via llama.cpp) which must
   output a JSON tool call that matches a grammar - it cannot invent tools.
3. Run the tool (all numbers come from the database) and return an answer card.
"""
import re
import json
import time
import datetime as dt

from ..analytics import tools as T
from ..report import report_card
T.TOOLS["service_report"] = report_card
from ..config import MODEL_PATH, THREADS, ROOT, LLM_PORT

WORDNUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "a": 1, "couple": 2, "few": 3}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


# ------------------------------------------------------------------ time parsing
def parse_period(text, now, default_days=7):
    """Return (start, end) datetimes for a phrase like 'yesterday' or 'last 2 weeks'."""
    t = text.lower()
    day0 = dt.datetime.combine(now.date(), dt.time())
    if "yesterday" in t:
        return day0 - dt.timedelta(days=1), day0 - dt.timedelta(seconds=1)
    if "today" in t:
        return day0, now
    m = re.search(r"(?:last|past|previous|over the last|in the last)\s+(\d+|\w+)?\s*(day|week|month)s?", t)
    if m:
        n = m.group(1)
        n = int(n) if n and n.isdigit() else WORDNUM.get(n, 1)
        unit = {"day": 1, "week": 7, "month": 30}[m.group(2)]
        return day0 - dt.timedelta(days=n * unit), now        # whole days: from midnight
    if "this month" in t:                         # drivers mean "the past month", not "since the 1st"
        return day0 - dt.timedelta(days=30), now
    if "this week" in t:
        return day0 - dt.timedelta(days=now.weekday()), now
    for i, wd in enumerate(WEEKDAYS):
        if re.search(rf"\b(on )?(last )?{wd}\b", t):
            back = (now.weekday() - i) % 7 or 7
            d = day0 - dt.timedelta(days=back)
            return d, d + dt.timedelta(hours=23, minutes=59, seconds=59)
    m = re.search(r"(\d{1,2})\s*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", t)
    if m:
        d = dt.datetime.strptime(f"{m.group(1)} {m.group(2)} {now.year}", "%d %b %Y")
        return d, d + dt.timedelta(hours=23, minutes=59, seconds=59)
    return day0 - dt.timedelta(days=default_days), now


def two_windows(text, now):
    """For 'why has X changed over the last two weeks': B = that period, A = the period before it."""
    b0, b1 = parse_period(text, now, default_days=14)
    span = b1 - b0
    return b0 - span, b0, b0, b1


# ------------------------------------------------------------------ fast path
SIGNAL_WORDS = [
    (r"cell temp|battery temp|pack temp|(battery|pack|cell)\w*\b.*\b(hot|heat|warm|cool|cold)|(hot|heat|warm)\w*\b.*\b(battery|pack|cell)", "cell_temp_max"), (r"coolant temp", "coolant_temp"), (r"pump", "pump_rpm"),
    (r"tyre|tire|pressure", "tpms_rl"), (r"speed", "speed"), (r"current|amps", "pack_i"), (r"voltage", "pack_v"),
    (r"outside|ambient", "ambient_t"), (r"\bac\b|air ?con|hvac", "hvac_pwr"), (r"charge|soc|battery level", "soc"),
    (r"wheel temp|brake temp", "wheel_temp_rl"),
]


def _signal(t):
    for pat, sig in SIGNAL_WORDS:
        if re.search(pat, t):
            return sig
    return None


def _agg(t):
    if re.search(r"max|highest|peak|top|hottest|fastest", t):
        return "max"
    if re.search(r"min|lowest|coldest|slowest", t):
        return "min"
    if re.search(r"current|now|latest|right now", t):
        return "last"
    return "avg"


from .graphs import want_graph, highlight_mode, WHEN, ACROSS, ASK, CHANGE
PLOT_WORDS = "|".join((ASK, WHEN, ACROSS, CHANGE))
PERIOD_WORDS = r"yesterday|today|this week|(last|past|previous|over the last|in the last)\s+(\d+|\w+)?\s*(day|week|month)s?|few days"


WHAT_IF = (r"what if|what would happen|would (i|it|that) (gain|save|get|lose|help|improve)|how much (more )?(range|km|battery)"
           r".*(would|will|could|if|by|with)|if i (drove|drive|set|turn|switch|kept|keep|carry|inflat|slow|went)|instead of|"
           r"slow(ing)? down to|(gain|save|lose) .*\b(if|by|with)\b|with (\d+|one|two|three|four) (extra )?(passenger|people)")


COACH = (r"(last|latest|previous|this|today'?s|yesterday'?s|my) (trip|drive|journey|commute)\b.*\b(how|score|rate|feedback|was|go)|"
         r"how (was|did|is) (my|the) (last |latest )?(trip|drive|driving|journey|commute)|rate my|score my|driving score|"
         r"(drive|driving) (more )?(efficient|economical|smooth)|eco.?(driving|tips|coach)|driving (tips|habits|style)|"
         r"how can i (drive|save|improve)|am i a (good|bad|efficient)|"
         r"how (well|efficiently|smoothly|economically) (did|do|am) i (drive|driving)|did i drive (well|smoothly|efficiently|economically)|"
         r"(score|rate|grade|judge) (my |yesterday'?s |today'?s |the |this )?(driving|trip|drive|journey|commute)")
TRIP = (r"can (i|we) (make it|reach|get to|go to|drive to|do|make)\b|can (i|we) .*\d+\s*(km|kms|kilomet)|"
        r"(drive|go|travel|cover|manage) \d+\s*(km|kms|kilomet).*\?|"
        r"will (i|we|my car|the (car|battery)) (make it|reach|get|last)|"
        r"enough (charge|battery|range) (to|for)|is my (charge|battery) enough|(reach|get to) .* (on|with) (this|my|the current) charge")
FORECAST = (r"go(es)? flat|need (to )?(fix|replac|repair|servic|attention)|fix soon|maintenance|service (due|soon|needed)|"
            r"predict|forecast|costing me|cost(s)? me|how much (money|is .* costing|does .* cost)|wasting|upcoming|"
            r"(break|fail|wear out) (next|soon)|going to (break|fail)|how (long|many days) (until|till|before)|when will|"
            r"(become|get|go|turn) (dangerous|unsafe|critical|flat)|likely to (fail|break|overheat)|fail again|"
            r"\b(replac\w*|repair\w*)\b|(spare )?parts?\b.*(replac|repair|fix|chang|wear|need)|wear(ing)? out|worn|"
            r"(have|need|going) to (fix|change)|\b(get|have)\b.*\b(fixed|repaired|replaced|serviced)\b|anything (to|i should) (fix|check)|"
            r"what (needs|should i) (fix|check|repair|replace)|due for (a )?service|next service")


SERVICE = (r"service (report|sheet|summary|record)|(maintenance|health|vehicle|car|diagnostic|repair|inspection) report|"
           r"report (for|to) (the |my )?(mechanic|garage|service|workshop|technician|dealer)|"
           r"(for|to|show|tell|give|send)( it)? (to )?(the |my )?(mechanic|garage|workshop|technician|service cent)|\bprint|\bpdf\b|job card|"
           r"(generate|make|create|prepare|export|download) (a |the |me a |my )?(full |one.page )?report")


def fast_route(q, now):
    t = q.lower()
    if re.search(SERVICE, t):
        return "service_report", dict(q=q, now=now)
    if re.search(COACH, t) and not re.search(r"city|highway|urban|town|expressway", t):
        return "trip_report", dict(q=q, now=now)
    if re.search(TRIP, t):
        return "can_i_make_it", dict(q=q, now=now)
    if re.search(WHAT_IF, t):
        return "what_if", dict(q=q, start=now - dt.timedelta(days=14), end=now)
    if re.search(FORECAST, t):
        return "forecast", dict(q=q, now=now)
    if re.search(r"(compare|vs\.?|versus|difference|between).*(city|highway|urban)|(city|highway).*(vs\.?|versus|compare|or)", t):
        s, e = parse_period(t, now, 28)
        return "compare", dict(start=s, end=e)
    if re.search(r"(before|leading up|led to|lead to|cause[ds]?|prior to).*(overheat|over-?temp|hot|warning|alert)|what happened before", t):
        return "before_event", dict(type="BMS_OVERTEMP")
    if re.search(r"(did|have) you (warn|alert)|(your|carsense|recent|any|past) (alerts?|warnings? from you)|what (did|have) you warn", t):
        s, e = parse_period(t, now, 7)
        return "events", dict(type="ALERT", start=s, end=e)
    if re.search(r"adas|disengag|lane (assist|keep)|autopilot|self.?driv", t):
        s, e = parse_period(t, now, 7)
        return "events", dict(type="ADAS_DISENGAGE", start=s, end=e, plot=bool(re.search(ASK + "|" + ACROSS, t)))
    if re.search(r"\b(range|mileage|km per charge)\b", t) and not re.search(r"\bwhy\b|how come|caus|reason|explain|reduc|drop|decreas|worse|fell|fall|shrink|less|lower", t) and \
            (want_graph(t) or re.search(r"(range|mileage)\b.*\b(over|history|past|last|previous|each|every|per)\b", t)) and \
            not re.search(r"(left|now|remaining|right now|current)", t):
        s, e = parse_period(t, now, 28)
        return "range_trend", dict(start=s, end=e)
    if re.search(r"(range|mileage|km per charge).*(reduc|drop|less|lower|decreas|down|worse|fall|fell)|why.*(range|mileage)", t):
        a0, a1, b0, b1 = two_windows(t, now)
        return "ledger_explain", dict(a_start=a0, a_end=a1, b_start=b0, b_end=b1)
    if re.search(r"(efficien|consumption|wh/km|energy use|fuel).*(drop|worst|largest|biggest|when|spike|jump|best|lowest|chang|getting|trend)"
                 r"|(when|which day|what day).*(efficien|consumption|energy use)", t):
        s, e = parse_period(t, now, 28)
        best = re.search(r"best|most efficient|lowest", t) and not re.search(r"worst|drop|least efficient", t)
        return "trend", dict(start=s, end=e, find="best" if best else "max_drop")
    if re.search(r"anomal|unusual|hidden|anything wrong|something wrong|health|check.*(car|vehicle)|brake.*(drag|problem|issue)|is my car ok", t):
        return "anomalies", {}
    if re.search(r"\bdtc|trouble code|fault code|error code", t):
        s, e = parse_period(t, now, 30)
        return "events", dict(type="DTC", start=s, end=e)
    if re.search(r"\blogs?\b|qnx|error message|service log", t):
        s, e = parse_period(t, now, 30)
        return "search_logs", dict(text=re.sub(r"show|search|find|logs?|for|the|me", " ", t), start=s, end=e)
    if re.search(r"how far|range (left|now|remaining)|battery (level|status|left)|current range|^range\??$|how much (charge|battery)", t):
        return "status", {}
    sig = _signal(t)
    if sig and re.search(r"average|avg|mean|max|min|highest|lowest|peak|hottest|coldest|top|what (was|is)|current|" + PLOT_WORDS, t):
        s, e = parse_period(t, now, 28 if re.search(WHEN, t) else 7)    # "when ...?" with no period: search all history
        return "query", dict(signal=sig, agg=_agg(t), start=s, end=e, plot=want_graph(t), highlight=highlight_mode(t), highlight_q=t)
    return None, None


# ------------------------------------------------------------------ SLM path
# The SLM only chooses WHICH tool (and event/signal). Dates are parsed from the question by
# deterministic code. Output is a tiny grammar-locked line like "events ADAS_DISENGAGE"
# (3-6 tokens) - fast on 2 ARM cores and impossible to get syntactically wrong.
GRAMMAR = r"""
root   ::= "service_report" | "trip_report" | "trip_check" | "maintenance_forecast" | "what_if" | "range_why" | "range_trend" | "worst_day" | "city_vs_highway" | "adas_events" | "overheat_events" | "fault_codes" | "before_warning" | "health_check" | "battery_now" | "search_logs" | "value " signal " " agg
signal ::= "speed" | "cell_temp_max" | "pump_rpm" | "tpms_rl" | "pack_i" | "soc" | "ambient_t" | "hvac_pwr"
agg    ::= "avg" | "max" | "min" | "last"
"""

SYSTEM = """You sort a driver's question about their electric car into one label. Reply with the label only.
range_why = WHY range or battery use got worse; causes of higher energy use
range_trend = a CHART or history of the range per day over a period (no "why")
worst_day = WHICH DAY efficiency was worst or consumption jumped
city_vs_highway = compare city/town driving with highway/expressway driving
adas_events = lane assist, ADAS, autopilot or self-driving switching off
overheat_events = list battery over-temperature warnings
fault_codes = diagnostic trouble codes, DTCs, error codes
before_warning = what happened BEFORE, or what CAUSED, a battery overheating warning
health_check = is anything wrong, hidden problems, unusual behaviour, check the car
battery_now = charge level or range left right now
search_logs = search the system, service or QNX logs
value <signal> <avg|max|min|last> = a single number for one signal
what_if = WHAT WOULD HAPPEN to range IF the driver changed something (speed, AC, tyre pressure, passengers)
maintenance_forecast = WHEN something WILL need fixing in future, upcoming maintenance, or what a fault is COSTING
trip_check = CAN the car REACH a place or distance on the current charge
trip_report = HOW WELL the driver drove a trip, a driving score, or tips to drive more efficiently
service_report = make, print or share a REPORT or document about the car for a mechanic or service centre"""

# Worded differently from the test sets on purpose (no answer leakage).
EXAMPLES = [
    ("why is the car using more battery than it used to", "range_why"),
    ("what is eating my range", "range_why"),
    ("battery dying quicker than last month, why", "range_why"),
    ("plot how many km a full charge gave me each day", "range_trend"),
    ("show how my energy use per km changed this month", "worst_day"),
    ("which day was my driving least economical", "worst_day"),
    ("is the expressway cheaper to drive than town", "city_vs_highway"),
    ("does stop-go traffic cost me more energy than the motorway", "city_vs_highway"),
    ("did lane keep turn off on the way home", "adas_events"),
    ("list the autopilot dropouts this week", "adas_events"),
    ("were there battery temperature warnings this week", "overheat_events"),
    ("how often did the pack overheat this month", "overheat_events"),
    ("list any fault codes stored", "fault_codes"),
    ("are there error codes in the ECU", "fault_codes"),
    ("why did the battery warning light come on", "before_warning"),
    ("walk me through the moments leading up to the overheat alert", "before_warning"),
    ("what triggered the pack temperature warning", "before_warning"),
    ("something feels off with the car, can you check it", "health_check"),
    ("run a diagnosis on my vehicle", "health_check"),
    ("is my EV in good shape", "health_check"),
    ("how hot did the pack get today", "value cell_temp_max max"),
    ("what was the outside temperature on average this week", "value ambient_t avg"),
    ("lowest tyre pressure this week", "value tpms_rl min"),
    ("what is my charge right now", "battery_now"),
    ("how many km can I still drive", "battery_now"),
    ("find errors in the system logs", "search_logs"),
    ("grep the service log for brake messages", "search_logs"),
    ("would keeping it at 90 on the expressway help my range", "what_if"),
    ("if I turned the air conditioning down a bit how far could I go", "what_if"),
    ("how many km do I lose with the whole family in the car", "what_if"),
    ("how many days until my tyres need air", "maintenance_forecast"),
    ("what is going to break next on this car", "maintenance_forecast"),
    ("how much money is that brake problem wasting", "maintenance_forecast"),
    ("is my battery enough to get to Tumkur", "trip_check"),
    ("will I make it 120 km on this charge", "trip_check"),
    ("give me feedback on this morning's commute", "trip_report"),
    ("am I a battery friendly driver", "trip_report"),
    ("I'm taking the car in tomorrow, put together everything the workshop should know", "service_report"),
    ("write up the car's problems so I can hand it to the service guy", "service_report"),
]

LABEL_TO_TOOL = {"service_report": "service_report", "trip_report": "trip_report", "trip_check": "can_i_make_it", "maintenance_forecast": "forecast", "what_if": "what_if", "range_why": "ledger_explain", "range_trend": "range_trend", "worst_day": "trend", "city_vs_highway": "compare",
                 "adas_events": "events ADAS_DISENGAGE", "overheat_events": "events BMS_OVERTEMP",
                 "fault_codes": "events DTC", "before_warning": "before_event", "health_check": "anomalies",
                 "battery_now": "status", "search_logs": "search_logs"}

VEHICLE_WORDS = re.compile(
    r"car|vehicle|\bev\b|batter|range|charge|driv|trip|km|speed|tyre|tire|brake|temp|hot|cool|heat|warn|alert|adas|lane|"
    r"autopilot|efficien|econom|consum|energy|mileage|motor|pump|log|dtc|code|fault|error|city|highway|expressway|town|"
    r"road|\bac\b|air ?con|fuel|health|wrong|problem|issue|unusual|anomal|drain|power|engine|ecu|can bus|soc|qnx|"
    r"service|mechanic|garage|workshop|report|diagnos|ghat|hill|how far|\bwh\b|wh/km|"
    r"repair|replac|fix|part|maint|wear|worn|broken|break|fail|noise|sound|smell|vibrat|leak|puncture|pressure|"
    r"wheel|pad|disc|caliper|coolant|cell|pack|gear|wiper|light|dashboard|cluster|seat|door|window|horn|"
    r"journey|commute|parked|pdf|print", re.I)

_llm = None


def slm_available():
    return MODEL_PATH.exists() and STATUS["state"] != "failed"


def warm_up():
    """Load the model and pre-compute the prompt prefix so the first real question is fast."""
    if slm_available():
        try:
            slm_route("why is my range lower", dt.datetime.now())
        except Exception as ex:
            print("SLM warm-up failed:", ex)
            if "0xc000001d" in str(ex) or "illegal" in str(ex).lower():
                print("  -> Your CPU can't run this llama-cpp-python build. Use llama-server instead: see README section 2.")
        else:
            print(f"SLM ready ({STATUS['backend']}).")


class ServerBackend:
    """Runs the model in llama.cpp's official llama-server as a SEPARATE PROCESS.
    Works on any x86/ARM CPU (it picks CPU features at runtime) and a model crash can never
    take CarSense down. Used automatically when llama-server is found in ./llama.cpp/ or on PATH."""

    def __init__(self, exe):
        import subprocess, atexit
        self.url = f"http://127.0.0.1:{LLM_PORT}"
        self.proc = subprocess.Popen(
            [str(exe), "-m", str(MODEL_PATH), "--host", "127.0.0.1", "--port", str(LLM_PORT),
             "-c", "2048", "-t", str(THREADS)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        atexit.register(self.proc.terminate)
        t0 = time.time()
        while time.time() - t0 < 180:                      # model load can take ~20 s
            if self.proc.poll() is not None:
                code = self.proc.returncode
                hint = " - install the Microsoft Visual C++ Redistributable (x64)" if code in (-1073741515, 3221225781) else ""
                raise RuntimeError(f"llama-server exited with code {code}{hint}")
            try:
                if self._get("/health").get("status") == "ok":
                    return
            except Exception:
                pass
            time.sleep(0.5)
        raise RuntimeError("llama-server did not become ready in 180 s")

    def _get(self, path):
        import urllib.request
        with urllib.request.urlopen(self.url + path, timeout=2) as r:
            return json.loads(r.read())

    def create_chat_completion(self, messages, grammar, temperature, max_tokens):
        import urllib.request
        # Qwen2.5 chat format (ChatML); identical prefix every call -> server reuses its KV cache
        prompt = "".join(f"<|im_start|>{m['role']}\n{m['content']}<|im_end|>\n" for m in messages) + "<|im_start|>assistant\n"
        body = json.dumps(dict(prompt=prompt, grammar=grammar, n_predict=max_tokens, temperature=temperature,
                               cache_prompt=True, stop=["<|im_end|>"])).encode()
        req = urllib.request.Request(self.url + "/completion", data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            content = json.loads(r.read())["content"]
        return {"choices": [{"message": {"content": content}}]}


def _find_server():
    import shutil
    for cand in (ROOT / "llama.cpp" / "llama-server.exe", ROOT / "llama.cpp" / "llama-server"):
        if cand.exists():
            return cand
    found = [f for f in (ROOT / "llama.cpp").glob("**/llama-server*") if f.suffix.lower() in (".exe", "")] \
        if (ROOT / "llama.cpp").exists() else []
    return found[0] if found else shutil.which("llama-server")


STATUS = {"state": "off", "backend": None, "error": None}
_load_lock = __import__("threading").Lock()


def _load():
    global _llm
    with _load_lock:                     # never start the model twice (warm-up and a question at the same time)
        return _load_locked()


def _load_locked():
    global _llm
    if _llm is None:
        STATUS.update(state="loading", error=None)
        try:
            exe = _find_server()
            if exe:
                _llm = (ServerBackend(exe), GRAMMAR)
                STATUS["backend"] = "llama-server"
            else:
                from llama_cpp import Llama, LlamaGrammar
                _llm = (Llama(model_path=str(MODEL_PATH), n_ctx=2048, n_threads=THREADS, n_batch=256, verbose=False),
                        LlamaGrammar.from_string(GRAMMAR, verbose=False))
                STATUS["backend"] = "llama-cpp-python"
            STATUS["state"] = "ready"
        except Exception as ex:
            STATUS.update(state="failed", error=str(ex)[:160])
            raise
    return _llm


def _messages(q):
    m = [{"role": "system", "content": SYSTEM}]
    for uq, ans in EXAMPLES:                      # identical prefix every call -> KV cache reused
        m += [{"role": "user", "content": uq}, {"role": "assistant", "content": ans}]
    return m + [{"role": "user", "content": q}]


def slm_route(q, now):
    if not VEHICLE_WORDS.search(q):               # cheap off-topic gate: no model call needed
        return None, None, "off-topic (no vehicle words)"
    llm, grammar = _load()
    out = llm.create_chat_completion(messages=_messages(q), grammar=grammar, temperature=0.0, max_tokens=10)
    raw = out["choices"][0]["message"]["content"].strip()
    label = raw.split()[0] if raw else ""
    tool_line = LABEL_TO_TOOL.get(label, "query " + " ".join(raw.split()[1:]) if label == "value" else "unknown")
    return _args_for(tool_line, q, now) + (raw,)


def _args_for(raw, q, now):
    """Turn the SLM's tool line into a call. Dates always come from the question text."""
    parts = raw.split()
    tool = parts[0] if parts else "unknown"
    if tool == "unknown":
        return None, None
    if tool == "ledger_explain":
        a0, a1, b0, b1 = two_windows(q, now)
        return tool, dict(a_start=a0, a_end=a1, b_start=b0, b_end=b1)
    if tool == "what_if":
        return tool, dict(q=q, start=now - dt.timedelta(days=14), end=now)
    if tool == "forecast":
        return tool, dict(q=q, now=now)
    if tool in ("can_i_make_it", "trip_report", "service_report"):
        return tool, dict(q=q, now=now)
    if tool in ("trend", "compare", "range_trend"):
        s, e = parse_period(q, now, 28)
        return tool, dict(start=s, end=e)
    if tool == "events":
        ev = parts[1] if len(parts) > 1 else "ADAS_DISENGAGE"
        s, e = parse_period(q, now, 7 if ev == "ADAS_DISENGAGE" else 30)
        return tool, dict(type=ev, start=s, end=e)
    if tool == "before_event":
        return tool, dict(type="BMS_OVERTEMP")
    if tool == "query":
        s, e = parse_period(q, now, 28 if re.search(WHEN, q.lower()) else 7)
        return tool, dict(signal=parts[1] if len(parts) > 1 else "speed", agg=parts[2] if len(parts) > 2 else "avg",
                          start=s, end=e, plot=want_graph(q), highlight=highlight_mode(q), highlight_q=q)
    if tool == "search_logs":
        s, e = parse_period(q, now, 30)
        return tool, dict(text=q, start=s, end=e)
    return tool, {}


# ------------------------------------------------------------------ main entry
def ask(q, now=None, force_slm=False, sid=None):
    from . import followup as FU
    now = now or dt.datetime.now()
    t0 = time.perf_counter()
    route, raw, fu_note = "fast", None, None
    fu = None if force_slm else FU.resolve(sid, q, now, parse_period, two_windows, _signal, _agg, want_graph, highlight_mode)
    if fu:
        tool, args, fu_note = fu
        route = "followup"
    else:
        tool, args = (None, None) if force_slm else fast_route(q, now)
    if tool is None and STATUS["state"] == "loading":
        route, raw = "none", "model still loading"
    elif tool is None:
        if slm_available():
            route = "slm"
            try:
                tool, args, raw = slm_route(q, now)
            except Exception as ex:   # never crash the car UI
                tool, raw = None, f"error: {ex}"
        else:
            route = "none"
    # Generic "data from the past few days" -> daily summary chart instead of "I'm not sure"
    if tool is None and raw != "model still loading" and re.search(PERIOD_WORDS, q.lower()) and \
            re.search(r"data|summary|overview|report|stats|statistic|driv|trip|car|vehicle|happen|journey", q.lower()):
        s0, e0 = parse_period(q, now, 7)
        tool, args, route = "daily_summary", dict(start=s0, end=e0, plot=want_graph(q)), "fast"
    t_route = time.perf_counter()
    if tool is None and raw == "model still loading":
        res = dict(tool="none", kind="info", headline="AI model is still starting",
                   text="The on-device language model takes about 30 seconds to load after start-up. "
                        "Common questions (the buttons) work right away - please try this one again in a few seconds.",
                   data={}, evidence=[])
    elif tool is None:
        res = dict(tool="none", kind="info", headline="I'm not sure what you mean",
                   text="I can answer questions about this car's own data. Try: 'What will I need to fix soon?', "
                        "'Why has my range reduced over the last two weeks?', 'Can I reach Mysore?', 'How was my last trip?', "
                        "'Is anything wrong with my car?' or 'Make a service report for my mechanic'.",
                   data={}, evidence=[])
    else:
        res = T.TOOLS[tool](**args)
    t1 = time.perf_counter()
    if fu_note and tool:
        res["followup"] = dict(of=FU.CTX[sid]["q"], how=fu_note)
    if tool:
        FU.remember(sid, (FU.CTX[sid]["q"] + " · " + q) if fu_note else q, tool, args, res)
    res["meta"] = dict(route=route, tool=tool, args={k: (v.isoformat(timespec="minutes") if isinstance(v, dt.datetime) else v)
                                                     for k, v in (args or {}).items()},
                       slm_raw=raw, ms_route=round((t_route - t0) * 1000, 1), ms_total=round((t1 - t0) * 1000, 1))
    return res
