"""Privacy & safety controls.

1. Service-mode PIN  - Driver mode is open; Service mode (fault panel, raw signals, service report) needs a PIN.
                       PIN stored only as a salted PBKDF2 hash; 5 wrong tries -> 60 s lock-out; session cookie is
                       HttpOnly + SameSite=Strict and expires after 8 h.
2. Encrypted storage - the driving-history database is AES-encrypted on disk (DuckDB database encryption).
                       Key: env CARSENSE_DB_KEY, else a random 256-bit key in data/keys/db.key readable only by the
                       CarSense user. (In a production car the key would be sealed in the TPM / secure element.)
3. Read-only CAN     - see collectors.ReadOnlyBus (software) + listen-only CAN controller (deploy/pi/use-can-hat.sh).

    python -m pitwall.security --setup        one-time (online) install of DuckDB's crypto extension
    python -m pitwall.security --set-pin 1234 change the service PIN
"""
import os
import sys
import json
import time
import hmac
import secrets
import hashlib
import threading

from .config import DATA_DIR

KEY_DIR = DATA_DIR / "keys"
PIN_FILE = KEY_DIR / "service_pin.json"
DEFAULT_PIN = os.environ.get("CARSENSE_PIN", "2468")
SESSION_HOURS = 8
MAX_TRIES, LOCK_S = 5, 60
COOKIE = "cs_service"

_sessions, _fails, _lock = {}, {"n": 0, "until": 0.0}, threading.Lock()


def _private(path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ------------------------------------------------------------------ PIN
def _hash(pin, salt, n=200_000):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), n).hex()


def set_pin(pin):
    if not (pin.isdigit() and 4 <= len(pin) <= 8):
        raise ValueError("PIN must be 4-8 digits")
    KEY_DIR.mkdir(parents=True, exist_ok=True)
    salt = secrets.token_hex(16)
    PIN_FILE.write_text(json.dumps(dict(salt=salt, n=200_000, hash=_hash(pin, salt))))
    _private(PIN_FILE)
    with _lock:
        _sessions.clear()                       # changing the PIN logs everyone out


def _pin_record():
    if not PIN_FILE.exists():
        set_pin(DEFAULT_PIN)
    return json.loads(PIN_FILE.read_text())


def login(pin):
    """Returns (token or None, message)."""
    with _lock:
        now = time.time()
        if now < _fails["until"]:
            return None, f"Too many wrong PINs - try again in {int(_fails['until'] - now) + 1} s."
        r = _pin_record()
        if hmac.compare_digest(_hash(str(pin), r["salt"], r["n"]), r["hash"]):
            _fails.update(n=0, until=0.0)
            tok = secrets.token_urlsafe(32)
            _sessions[tok] = now + SESSION_HOURS * 3600
            return tok, "ok"
        _fails["n"] += 1
        if _fails["n"] >= MAX_TRIES:
            _fails.update(n=0, until=now + LOCK_S)
            return None, f"Wrong PIN. Locked for {LOCK_S} s."
        return None, f"Wrong PIN ({MAX_TRIES - _fails['n']} tries left)."


def logout(tok):
    with _lock:
        _sessions.pop(tok or "", None)


def is_service(tok):
    with _lock:
        exp = _sessions.get(tok or "")
        if exp and exp > time.time():
            return True
        _sessions.pop(tok or "", None)
        return False


# ------------------------------------------------------------------ database key
def db_key():
    env = os.environ.get("CARSENSE_DB_KEY")
    if env:
        return env
    KEY_DIR.mkdir(parents=True, exist_ok=True)
    f = KEY_DIR / "db.key"
    if not f.exists():
        f.write_text(secrets.token_hex(32))     # 256-bit
        _private(f)
    return f.read_text().strip()


def setup():
    import duckdb
    c = duckdb.connect()
    c.execute("INSTALL httpfs")                 # provides DuckDB's OpenSSL crypto (needed to WRITE encrypted files)
    c.execute("LOAD httpfs")
    print("DuckDB crypto extension installed - the CarSense database will be stored encrypted.")


if __name__ == "__main__":
    if "--setup" in sys.argv:
        setup()
    elif "--set-pin" in sys.argv:
        set_pin(sys.argv[sys.argv.index("--set-pin") + 1])
        print("Service PIN changed.")
    else:
        print(__doc__)
