"""One-click service report: a printable A4 page for the mechanic, built on the device from the car's own data.

Reuses the same tools the chat uses (fault codes, flight recorder, hidden-fault detector, maintenance forecast,
Energy Ledger), so every number in the report matches what CarSense says in the chat.
Open /report in the browser and press "Save as PDF" (the browser's own print-to-PDF - works offline).
"""
import html
import json
import datetime as dt
import pandas as pd

from .config import VEH, RUPEES_PER_KWH
from .store import db
from .analytics import tools as T
from .analytics import forecast as F
from .analytics.ledger import LINES, LINE_NAMES

E = html.escape


# ------------------------------------------------------------------ tiny SVG line chart (no libraries, prints cleanly)
def svg_lines(xs, series, w=680, h=200, xlab="", marks=(), hline=None, xticks=()):
    """series = [(label, values, colour, axis)], axis 'l' or 'r' (two y-axes allowed)."""
    pad_l, pad_r, pad_t, pad_b = 46, 46, 14, 44
    W, H = w - pad_l - pad_r, h - pad_t - pad_b
    xs = list(xs)
    x0, x1 = min(xs), max(xs) if max(xs) != min(xs) else min(xs) + 1
    X = lambda x: pad_l + (x - x0) / (x1 - x0) * W
    out = [f'<svg viewBox="0 0 {w} {h}" width="100%" xmlns="http://www.w3.org/2000/svg" font-family="Arial" font-size="10">',
           f'<rect x="{pad_l}" y="{pad_t}" width="{W}" height="{H}" fill="none" stroke="#ccc"/>']
    for ax in ("l", "r"):
        vals = [v for _, s, _, a in series if a == ax for v in s if v is not None]
        if hline and ax == "l":
            vals.append(hline[0])
        if not vals:
            continue
        lo, hi = min(vals), max(vals)
        if hi - lo < 1e-9:
            hi = lo + 1
        lo, hi = lo - (hi - lo) * 0.05, hi + (hi - lo) * 0.08
        Y = lambda v, lo=lo, hi=hi: pad_t + H - (v - lo) / (hi - lo) * H
        for k in range(5):
            v = lo + (hi - lo) * k / 4
            x = pad_l - 4 if ax == "l" else pad_l + W + 4
            out.append(f'<text x="{x}" y="{Y(v) + 3:.1f}" text-anchor="{"end" if ax == "l" else "start"}" fill="#555">{v:.0f}</text>')
            if ax == "l":
                out.append(f'<line x1="{pad_l}" x2="{pad_l + W}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="#eee"/>')
        if hline and ax == "l":
            out.append(f'<line x1="{pad_l}" x2="{pad_l + W}" y1="{Y(hline[0]):.1f}" y2="{Y(hline[0]):.1f}" stroke="#d33" stroke-dasharray="4 3"/>'
                       f'<text x="{pad_l + W - 2}" y="{Y(hline[0]) - 3:.1f}" text-anchor="end" fill="#d33">{E(hline[1])}</text>')
        for lab, s, col, a in series:
            if a != ax:
                continue
            pts = " ".join(f"{X(x):.1f},{Y(v):.1f}" for x, v in zip(xs, s) if v is not None)
            out.append(f'<polyline points="{pts}" fill="none" stroke="{col}" stroke-width="1.8"/>')
    for x, lab in marks:
        out.append(f'<line x1="{X(x):.1f}" x2="{X(x):.1f}" y1="{pad_t}" y2="{pad_t + H}" stroke="#e67e00" stroke-dasharray="3 3"/>'
                   f'<text x="{X(x) + 3:.1f}" y="{pad_t + 10}" fill="#e67e00">{E(lab)}</text>')
    for x, lab in xticks:
        out.append(f'<text x="{X(x):.1f}" y="{pad_t + H + 12}" text-anchor="middle" fill="#555">{E(lab)}</text>')
    out.append(f'<text x="{pad_l + W}" y="{pad_t + H + 26}" text-anchor="end" fill="#555">{E(xlab)}</text>')
    lx = pad_l                                            # legend, top-left above the plot
    for lab, _, col, a in series:
        txt = lab + (" (right axis)" if a == "r" else "")
        out.append(f'<rect x="{lx}" y="{h - 9}" width="10" height="3" fill="{col}"/>'
                   f'<text x="{lx + 13}" y="{h - 5}" fill="{col}">{E(txt)}</text>')
        lx += 22 + 5.5 * len(txt)
    out.append("</svg>")
    return "".join(out)


def _badge(status):
    c = {"urgent": "#c62828", "soon": "#e67e00", "ok": "#2e7d32"}[status]
    return f'<span class="badge" style="background:{c}">{status.upper()}</span>'


# ------------------------------------------------------------------ data gathering
def gather(now=None):
    now = now or dt.datetime.now()
    last = db.q("SELECT * FROM warm ORDER BY ts DESC LIMIT 1")
    if last.empty:
        return None
    r = last.iloc[0]
    since = now - dt.timedelta(days=28)
    led = db.q("SELECT * FROM ledger WHERE start_ts > ? ORDER BY start_ts", [since])
    items = F.tyres(now) + F.brakes(now) + F.cooling(now)
    items.sort(key=lambda i: (F.RANK[i["status"]], i["due"]))
    dtc = db.q("SELECT ts, details FROM events WHERE type='DTC' ORDER BY ts DESC")
    adas = db.q("SELECT ts, details FROM events WHERE type='ADAS_DISENGAGE' AND ts > ? ORDER BY ts", [since])
    over = db.q("SELECT count(*) n FROM events WHERE type='BMS_OVERTEMP'")["n"][0]
    return dict(now=now, last=r, led=led, items=items, dtc=dtc, adas=adas, overtemp=int(over),
                before=T.before_event() if over else None, anom=T.anomalies() if len(led) > 8 else None, status=T.status())


# ------------------------------------------------------------------ HTML
CSS = """
*{box-sizing:border-box} body{font-family:Arial,Helvetica,sans-serif;color:#111;background:#f2f2f2;margin:0}
.page{max-width:820px;margin:16px auto;background:#fff;padding:28px 34px;box-shadow:0 1px 6px rgba(0,0,0,.15)}
h1{font-size:22px;margin:0} h2{font-size:15px;margin:22px 0 8px;padding-bottom:4px;border-bottom:2px solid #4B0082;color:#4B0082}
.meta{display:grid;grid-template-columns:repeat(4,1fr);gap:6px 14px;font-size:12px;margin-top:12px}
.meta b{display:block;font-size:14px} .muted{color:#666;font-size:11px}
table{width:100%;border-collapse:collapse;font-size:12px} td,th{border-bottom:1px solid #ddd;padding:5px 6px;text-align:left;vertical-align:top}
th{background:#f5f5f5} .badge{color:#fff;font-size:10px;font-weight:bold;padding:2px 6px;border-radius:3px;white-space:nowrap}
.box{border:1px solid #ddd;border-left:4px solid #c62828;padding:8px 12px;font-size:12.5px;margin:6px 0}
.box.soon{border-left-color:#e67e00} .box.ok{border-left-color:#2e7d32}
ol.todo{font-size:13px;padding-left:20px} ol.todo li{margin:4px 0} .chk{display:inline-block;width:12px;height:12px;border:1px solid #333;margin-right:6px;vertical-align:-1px}
.bar{height:12px;background:#1565c0;display:inline-block;vertical-align:middle}
.top{display:flex;justify-content:space-between;align-items:flex-start}
.btn{background:#4B0082;color:#fff;border:0;padding:9px 14px;border-radius:6px;font-size:13px;cursor:pointer}
.sig{display:grid;grid-template-columns:1fr 1fr;gap:30px;margin-top:26px;font-size:12px} .sig div{border-top:1px solid #333;padding-top:4px}
@media print{body{background:#fff}.page{box-shadow:none;margin:0;max-width:none;padding:0}.noprint{display:none}
 h2{break-after:avoid} .keep{break-inside:avoid} @page{size:A4;margin:14mm}}
"""


def build(now=None):
    g = gather(now)
    if g is None:
        return "<p>No data recorded yet - drive first.</p>"
    now, r, led = g["now"], g["last"], g["led"]
    P = []
    km = float(led["distance_km"].sum()) if len(led) else 0.0
    whkm = float(led["measured_wh"].sum() / km) if km else 0.0
    n_urg = sum(i["status"] == "urgent" for i in g["items"])
    n_soon = sum(i["status"] == "soon" for i in g["items"])

    P.append(f"""<div class="top"><div><h1>CarSense · Vehicle Service Report</h1>
<div class="muted">Generated on the vehicle ({now:%d %b %Y, %H:%M}) from logged CAN, SOME/IP and system-log data · no cloud upload</div></div>
<button class="btn noprint" onclick="window.print()">Save as PDF / Print</button></div>
<div class="meta"><div>Odometer<b>{r['odo']:,.0f} km</b></div><div>Battery now<b>{r['soc']:.0f}%</b></div>
<div>Period covered<b>{pd.Timestamp(led['start_ts'].min()):%d %b} – {pd.Timestamp(led['start_ts'].max()):%d %b}</b></div>
<div>Trips / distance<b>{len(led)} · {km:,.0f} km</b></div>
<div>Avg consumption<b>{whkm:.0f} Wh/km</b></div><div>Fault codes<b>{len(g['dtc'])}</b></div>
<div>Over-temp warnings<b>{g['overtemp']}</b></div><div>Attention items<b style="color:#c62828">{n_urg} urgent · {n_soon} soon</b></div></div>""")

    # ---- recommended checks (the mechanic's to-do list)
    todo = []
    for i in g["items"]:
        todo.append((i["status"], i["headline"]))
    if g["anom"] and g["anom"].get("action") and not any("brake" in t.lower() for _, t in todo):
        todo.append(("soon", g["anom"]["action"]))
    P.append("<h2>1. Recommended checks</h2>")
    if todo:
        P.append('<ol class="todo">' + "".join(f'<li><span class="chk"></span>{_badge(s)} {E(t)}</li>' for s, t in todo) + "</ol>")
    else:
        P.append("<p>No issues found - routine service only.</p>")

    # ---- fault codes
    P.append("<h2>2. Diagnostic trouble codes</h2>")
    if len(g["dtc"]):
        rows = "".join(f"<tr><td>{pd.Timestamp(d.ts):%d %b %Y %H:%M}</td><td><b>{E(json.loads(d.details).get('code', ''))}</b></td>"
                       f"<td>{E(json.loads(d.details).get('text', ''))}</td></tr>" for d in g["dtc"].itertuples())
        P.append(f"<table><tr><th>Time</th><th>Code</th><th>Description</th></tr>{rows}</table>")
    else:
        P.append("<p>No stored fault codes.</p>")

    # ---- overheat flight recorder
    if g["before"] and g["before"].get("tool") == "before_event":
        b = g["before"]
        s = b["data"]["series"]
        chart = svg_lines(s["t"], [("Max cell temp °C", s["cell"], "#c62828", "l"), ("Coolant pump rpm", s["pump"], "#1565c0", "r")],
                          xlab="seconds before the warning (flight recorder)", hline=(55, "warning limit 55 °C"),
                          xticks=[(t, f"{t:.0f} s") for t in (-600, -450, -300, -150, 0) if min(s["t"]) <= t <= max(s["t"])])
        tl = "".join(f"<tr><td style='white-space:nowrap'>{E(p['t'])}</td><td>{E(p['desc'])}</td></tr>" for p in b["data"]["timeline"])
        P.append(f"""<div class="keep"><h2>3. Battery over-temperature event · {E(b['sub'])}</h2>{chart}
<table><tr><th>When</th><th>What the data shows</th></tr>{tl}</table>
<div class="box"><b>Likely cause:</b> {E(b['data']['cause'])}</div></div>""")
    else:
        P.append("<h2>3. Battery over-temperature events</h2><p>None recorded.</p>")

    # ---- hidden faults (Energy Ledger)
    P.append('<div class="keep"><h2>4. Hidden-fault check (Energy Ledger)</h2>')
    a = g["anom"]
    if a and a.get("kind") == "series":
        ser = a["data"]["series"]
        xs = list(range(len(ser)))
        start_day = a["data"]["highlight"][0]["day"]
        mk = [(i, "fault starts") for i, p in enumerate(ser) if p["day"] == start_day][:1]
        P.append(svg_lines(xs, [("Unexplained energy Wh/km per trip", [p["v"] for p in ser], "#6a1b9a", "l")],
                           xlab="each point = one trip", marks=mk,
                           xticks=[(i, ser[i]["day"]) for i in range(0, len(ser), max(1, len(ser) // 6))]))
        P.append(f'<div class="box soon"><b>{E(a["headline"])}.</b> {E(a["text"])}</div>')
    else:
        P.append("<p>Energy use matches the physics model - no hidden mechanical losses detected.</p>")
    P.append("</div>")

    # ---- maintenance forecast details
    P.append("<h2>5. Maintenance forecast</h2>")
    for i in g["items"]:
        extra = ""
        ch = i.get("chart")
        if ch and ch.get("series"):
            vals = [p["v"] for p in ch["series"]]
            fcs = ch.get("forecast", [])
            fc = [p["v"] for p in (fcs[1:] if fcs and fcs[0]["day"] == ch["series"][-1]["day"] else fcs)]
            xs = list(range(len(vals) + len(fc)))
            extra = svg_lines(xs, [("measured psi", vals + [None] * len(fc), "#1565c0", "l"),
                                   ("forecast", [None] * (len(vals) - 1) + [vals[-1]] + fc, "#e67e00", "l")],
                              h=170, xlab="dotted red = unsafe limit",
                              xticks=[(0, ch["series"][0]["day"]), (len(vals) - 1, ch["series"][-1]["day"] + " (last reading)"),
                                      (len(xs) - 1, (fcs or ch["series"])[-1]["day"])],
                              hline=(F.TYRE_UNSAFE, "unsafe 25 psi"))
        P.append(f'<div class="box {i["status"]} keep">{_badge(i["status"])} <b>{E(i["headline"])}</b><br>{E(i["text"])}{extra}</div>')
    if not g["items"]:
        P.append("<p>No worsening trends in tyres, brakes or cooling.</p>")

    # ---- tyres now
    P.append(f"""<h2>6. Tyre pressures (latest)</h2><table><tr><th>Front-left</th><th>Front-right</th><th>Rear-left</th><th>Rear-right</th><th>Spec</th></tr>
<tr>{''.join(f"<td{' style=color:#c62828;font-weight:bold' if r[c] < F.TYRE_SOON else ''}>{r[c]:.1f} psi</td>" for c in F.TYRES)}<td>{VEH['p_ref']:.0f} psi</td></tr></table>""")

    # ---- energy breakdown
    if km:
        per = {k: float(led[k].sum() / km) for k in LINES + ["unexplained_wh"]}
        mx = max(max(per.values()), 1)
        rows = "".join(f"<tr><td>{E(LINE_NAMES.get(k, 'Unexplained (possible fault)'))}</td><td style='width:55%'><span class='bar' style='width:{max(v, 0) / mx * 100:.0f}%;"
                       f"{'background:#6a1b9a' if k == 'unexplained_wh' else ''}'></span></td><td>{v:.0f} Wh/km</td></tr>" for k, v in per.items())
        cost = led["measured_wh"].sum() / 1000 * RUPEES_PER_KWH
        P.append(f"""<div class="keep"><h2>7. Where the energy went (last 28 days)</h2><table>{rows}</table>
<p class="muted">Total {led['measured_wh'].sum() / 1000:.0f} kWh ≈ ₹{cost:,.0f} at ₹{RUPEES_PER_KWH:g}/kWh. Modelled from road-load physics; 'unexplained' = measured − modelled.</p></div>""")

    # ---- ADAS
    P.append("<h2>8. Driver-assist (ADAS) disengagements, last 28 days</h2>")
    if len(g["adas"]):
        reasons = pd.Series([json.loads(d).get("reason") for d in g["adas"]["details"]]).value_counts()
        P.append("<table><tr><th>Reason</th><th>Count</th></tr>" + "".join(
            f"<tr><td>{E(T.REASONS.get(k, k))}</td><td>{v}</td></tr>" for k, v in reasons.items()) + "</table>")
        fr = db.q("SELECT e.ts, e.details, f.jpeg, f.verdict, f.lane_score FROM events e JOIN frames f ON f.event_id = e.id "
                  "WHERE e.type='ADAS_DISENGAGE' ORDER BY e.ts DESC LIMIT 4")
        if len(fr):
            import base64
            cells = "".join(
                f"<td style='border:0;width:25%'><img src='data:image/jpeg;base64,{base64.b64encode(bytes(x.jpeg)).decode()}' "
                f"style='width:100%;border-radius:4px'><br><span class='muted'>{pd.Timestamp(x.ts):%d %b %H:%M} · "
                f"{E(T.REASONS.get(json.loads(x.details).get('reason'), ''))}<br>camera: lanes {E(x.verdict)} ({x.lane_score:.0f}/100)</span></td>"
                for x in fr.itertuples())
            P.append(f"<p class='muted' style='margin:8px 0 2px'>Front-camera frames kept at each disengagement (320×180, deleted after 30 days):</p>"
                     f"<table><tr>{cells}</tr></table>")
        if reasons.get("FADED_LANE_MARKINGS", 0) + reasons.get("RAIN_LANE_CONF_LOW", 0) >= 3:
            P.append('<p class="muted">Recurring low lane-confidence: inspect/clean the front camera and windscreen area.</p>')
    else:
        P.append("<p>None.</p>")

    P.append("""<div class="sig"><div>Technician / date</div><div>Work done</div></div>
<p class="muted" style="margin-top:18px">CarSense runs entirely on the vehicle (Raspberry Pi-class computer, small language model + physics models).
Figures are computed from logged signals; forecasts are trend extrapolations - confirm by inspection.</p>""")
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CarSense Service Report {now:%d %b %Y}</title><style>{CSS}</style></head><body><div class="page">{''.join(P)}</div></body></html>"""


def report_card(q="", now=None):
    """Chat answer for 'make a service report' - a link card to the printable page."""
    g = gather(now)
    if g is None:
        return dict(tool="service_report", kind="info", headline="No data yet", text="Drive first, then ask again.", data={}, evidence=[])
    n_urg = sum(i["status"] == "urgent" for i in g["items"])
    n_soon = sum(i["status"] == "soon" for i in g["items"])
    first = g["items"][0]["headline"] if g["items"] else "nothing urgent"
    return dict(tool="service_report", kind="report", headline="Service report ready",
                sub=f"{n_urg} urgent · {n_soon} soon",
                text=f"I've prepared a one-page report for your mechanic: {len(g['dtc'])} fault code(s), {g['overtemp']} over-temperature event(s) "
                     f"with the flight-recorder timeline, the hidden-fault check and the maintenance forecast. Top item: {first}.",
                data=dict(url="/report"), action=None,
                evidence=["Fault codes", "Flight recorder", "Energy Ledger", "14-day trends"])
