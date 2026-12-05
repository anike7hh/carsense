"""Privacy & safety self-test - proves the claims on the security slide.

    python tests/test_security.py          (run after the history exists: python -m pitwall.sim.scenario)
Checks: service PIN + lock-out, session cookie, encrypted database file, read-only CAN, no cloud endpoints.
"""
import ast, json, sys, time, tempfile, threading, urllib.request, urllib.error
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import duckdb
from pitwall import security
from pitwall.store import db

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def http(method, path, body=None, cookie=None):
    req = urllib.request.Request(f"http://127.0.0.1:8099{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **({"Cookie": cookie} if cookie else {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode(), r.headers.get("Set-Cookie", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), ""


def main():
    db.connect()
    # isolated PIN file so the test never touches the real PIN
    security.PIN_FILE = Path(tempfile.mkdtemp()) / "pin.json"
    security.set_pin("2468")
    import uvicorn
    from pitwall import app as A
    srv = uvicorn.Server(uvicorn.Config(A.app, host="127.0.0.1", port=8099, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(50):
        if srv.started:
            break
        time.sleep(0.1)

    print("---- 1. Service mode needs a PIN")
    st, body, _ = http("GET", "/report")
    check("service report locked without PIN", st == 401 and "PIN" in body, f"HTTP {st}")
    st, _, _ = http("POST", "/api/control", {"pump_health": 0.2})
    check("fault injection locked without PIN", st == 401, f"HTTP {st}")
    st, body, _ = http("POST", "/api/login", {"pin": "0000"})
    check("wrong PIN rejected", st == 401, json.loads(body)["error"])
    for _ in range(4):
        st, body, _ = http("POST", "/api/login", {"pin": "1111"})
    st, body, _ = http("POST", "/api/login", {"pin": "2468"})
    check("5 wrong PINs -> locked out (even the right PIN is refused)", st == 401 and ("Locked" in body or "try again" in body),
          json.loads(body)["error"])
    security._fails.update(n=0, until=0.0)                     # skip the 60 s wait in the test
    st, body, cookie = http("POST", "/api/login", {"pin": "2468"})
    ck = cookie.split(";")[0]
    check("correct PIN opens Service mode", st == 200 and security.COOKIE in ck)
    check("session cookie is HttpOnly + SameSite=Strict", "httponly" in cookie.lower() and "samesite=strict" in cookie.lower())
    st, body, _ = http("GET", "/report", cookie=ck)
    check("service report opens with the session", st == 200 and "Service Report" in body, f"HTTP {st}")
    http("POST", "/api/logout", {}, cookie=ck)
    st, _, _ = http("GET", "/report", cookie=ck)
    check("leaving Service mode locks it again", st == 401, f"HTTP {st}")
    raw = security.PIN_FILE.read_text()
    check("PIN stored only as salted PBKDF2 hash", "2468" not in raw and json.loads(raw)["n"] >= 100_000)

    print("---- 2. Driving history encrypted on disk")
    path = db.ENC_PATH
    check("database encryption active", db.ENCRYPTION["on"], db.ENCRYPTION["reason"])
    if db.ENCRYPTION["on"]:
        data = path.read_bytes()
        leaks = [w for w in (b"P0A7E", b"DRIVER_OVERRIDE", b"coolant pump", b"BMS_OVERTEMP", b"JFIF") if w in data]   # JFIF = camera JPEG
        check("no readable vehicle data in the file", not leaks, f"{len(data) / 1e6:.0f} MB scanned, leaks: {leaks or 'none'}")
        try:
            duckdb.connect(str(path), read_only=True).execute("SELECT count(*) FROM warm").fetchone()
            check("file cannot be opened without the key", False)
        except Exception:
            check("file cannot be opened without the key", True)

    print("---- 3. CAN bus is read-only for CarSense")
    from pitwall.collectors.collectors import CanCollector, ReadOnlyBus
    import can
    col = CanCollector()
    check("collector's bus is the read-only wrapper", isinstance(col.bus, ReadOnlyBus))
    try:
        col.bus.send(can.Message(arbitration_id=0x100, data=b"\x00"))
        check("transmit attempt is blocked", False)
    except PermissionError:
        check("transmit attempt is blocked", True)
    bad = []
    for f in (ROOT / "pitwall").rglob("*.py"):
        if "sim" in f.relative_to(ROOT / "pitwall").parts or f.name == "bridge_esp32.py":
            continue                                           # the simulator plays the OTHER ECUs of the car
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "Message" and getattr(node.func.value, "id", "") == "can":
                    bad.append(f"{f.name}:{node.lineno} builds a CAN frame")
    check("no CarSense code builds CAN frames to send", not bad, "; ".join(bad) or "scanned all modules outside the simulator")

    print("---- 4. No cloud: the only network addresses in the code are on this device")
    import re
    hosts = set()
    for f in (ROOT / "pitwall").rglob("*.py"):
        for h in re.findall(r"https?://([A-Za-z0-9.\-]+)", f.read_text(encoding="utf-8")):
            hosts.add(h)
    html = (ROOT / "pitwall" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    hosts |= set(re.findall(r"(?:src|href)=\"https?://([A-Za-z0-9.\-]+)", html))
    outside = sorted(h for h in hosts if h not in ("127.0.0.1", "localhost", "www.w3.org"))   # w3.org = SVG namespace name, not fetched
    check("no external hosts in code or UI", not outside, f"hosts: {sorted(hosts)}")

    srv.should_exit = True
    n_ok = sum(RESULTS)
    print(f"\n================ CarSense security self-test: {n_ok}/{len(RESULTS)} passed ================")
    sys.exit(0 if n_ok == len(RESULTS) else 1)


if __name__ == "__main__":
    main()
