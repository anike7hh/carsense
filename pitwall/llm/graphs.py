"""When to draw a graph, and which point to highlight - decided from the question's wording.

Graph only when the question:
  1. asks for one          - graph, plot, chart, visualise, "show me how X changed"
  2. is a WHEN question    - when / which day / what time ... (about a value over time)
  3. uses across-time words - throughout, across, each/every/per day, daily, day by day, hour by hour, over time
  4. asks about change     - "how has X changed", "is X getting worse/better", "trend"
"over the last two weeks" alone only names a period and does NOT trigger a graph.
"""
import re

ASK = r"\bgraph|\bplot|\bchart|visuali[sz]|show (me )?how .* (chang|vari|evolv)"
WHEN = r"\bwhen\b|which day|what day|which date|what date|what time|on which"
ACROSS = r"throughout|\bacross\b|each day|every day|per day|\bdaily\b|day by day|day-wise|daywise|hour by hour|hourly|over time"
CHANGE = r"how (has|have|did|is|was)\b.*\b(chang|vari|evolv|trend|behav)|getting (worse|better|higher|lower|hotter|colder)|\btrend\b"

MAX = r"\bmax|highest|hottest|\bpeak|\bmost\b|warmest|fastest|\btop\b|spike|biggest|largest|worst"
MIN = r"\bmin\b|minimum|lowest|coldest|least|slowest|\bdip\b|best"
FALL = r"\bfall|\bfell|\bdrop|decreas|declin|go(ing)? down|went down"
RISE = r"\brise|\brose|increas|jump|climb|go(ing)? up|went up"
START = r"\bstart|\bbegin|\bfirst\b"


def want_graph(q: str) -> bool:
    t = q.lower()
    return any(re.search(p, t) for p in (ASK, WHEN, ACROSS, CHANGE))


def highlight_mode(q: str) -> str:
    """'max' | 'min' | 'fall' | 'rise' | 'start_fall' | 'start_rise' | 'both'."""
    t = q.lower()
    if re.search(MIN, t):
        return "min"
    if re.search(FALL, t):
        return "start_fall" if re.search(START, t) else "fall"
    if re.search(RISE, t):
        return "start_rise" if re.search(START, t) else "rise"
    if re.search(MAX, t):
        return "max"
    return "both"


def pick_marks(days, values, mode):
    """Return [(index, label)] of points to highlight in a series."""
    n = len(values)
    if n == 0:
        return []
    imax = max(range(n), key=lambda i: values[i])
    imin = min(range(n), key=lambda i: values[i])
    if mode == "max":
        return [(imax, "peak")]
    if mode == "min":
        return [(imin, "lowest")]
    if mode in ("fall", "rise") and n >= 2:
        d = [values[i] - values[i - 1] for i in range(1, n)]
        k = (min if mode == "fall" else max)(range(len(d)), key=lambda i: d[i]) + 1
        return [(k, "biggest drop" if mode == "fall" else "biggest rise")]
    if mode in ("start_fall", "start_rise") and n >= 3:
        base = sum(values[:3]) / 3
        tol = max(abs(base) * 0.01, 1e-6)
        for i in range(n):
            if (mode == "start_fall" and values[i] < base - tol) or (mode == "start_rise" and values[i] > base + tol):
                return [(i, "started falling" if mode == "start_fall" else "started rising")]
        return [(imin if mode == "start_fall" else imax, "lowest" if mode == "start_fall" else "peak")]
    return [(imax, "peak"), (imin, "lowest")] if imax != imin else [(imax, "peak")]
