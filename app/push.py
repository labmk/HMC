"""Push to phones (contract 2.35, hmkit spec.md §4 Push; hmobile#8): a new Attention item reaches
an administrator's phone while the app is closed.

`loop` runs `tick` every EVERY seconds, apart from `backup.loop`: that one runs every five minutes,
and a push is due within half a minute of the item being derived. Sending keeps its own record
(`push_items`, `push_sent`), so Telegram failing or being unset never holds a push back.

A platform token never leaves this module: no answer, audit line, log or exception carries it. The
Apple key is write-only and lives beside the alarm bot's token (DATA/keys, 0600). It works only for
apps of its own Apple team.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import sqlite3
import threading
import time

from . import attention, central, config, db
from . import settings as hmcset

EVERY = 30
KEEP = 60 * 86400           # an installation without a PUT for this long is gone
RETRY_FOR = 86400           # an item older than this is news no more: a failed send stops here
# An occurrence ends when its item has been away this long. HMC's own reads (newer tags, waiting
# approvals) start empty at every restart, and an item back a minute later is the same one.
AWAY = 900
JWT_FOR = 45 * 60           # Apple refuses a token over an hour old, and a new one within 20 minutes
HOSTS = {"production": "https://api.push.apple.com", "development": "https://api.sandbox.push.apple.com"}
UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
TOKEN = re.compile(r"[0-9a-f]{64,200}")
TEN = re.compile(r"[A-Z0-9]{10}")
TOPIC = re.compile(r"[A-Za-z0-9.-]{3,155}")
CREDENTIAL = ("key", "key_id", "team_id", "topic")
FIELDS = ("platform", "token", "environment", "name")
_LOCK = threading.Lock()
_JWT: dict = {}
_SAID: dict = {"why": None}   # the failure last logged: an outage is one line, not one per pass


def init(con) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS push_installations (
        id          TEXT PRIMARY KEY,
        handle      TEXT NOT NULL,
        epoch       INTEGER NOT NULL,
        platform    TEXT NOT NULL,
        token       TEXT NOT NULL UNIQUE,
        environment TEXT NOT NULL,
        name        TEXT NOT NULL,
        since       REAL NOT NULL,
        updated     REAL NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS push_items (
        key      TEXT PRIMARY KEY,
        severity TEXT NOT NULL,
        opened   REAL NOT NULL,
        away     REAL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS push_sent (
        key TEXT NOT NULL,
        id  TEXT NOT NULL,
        at  REAL NOT NULL,
        PRIMARY KEY (key, id))""")
    con.execute("CREATE TABLE IF NOT EXISTS push_hour (at REAL NOT NULL, key TEXT NOT NULL)")


# --- the Apple key (write-only) -----------------------------------------------------------

def _path():
    return config.DATA / "keys" / "push-apns.json"


def credential() -> dict | None:
    try:
        c = json.loads(_path().read_text())
    except (OSError, ValueError):
        return None
    return c if isinstance(c, dict) and all(isinstance(c.get(k), str) for k in ("key", "key_id", "team_id", "topic")) else None


def shown() -> dict:
    """What a page or the API may say about the credential: never the key."""
    c = credential()
    return {"set": bool(c), **({"fp": central.fp(c["key"]), **{k: c[k] for k in ("key_id", "team_id", "topic")}} if c else {})}


def check(key: str, key_id: str, team_id: str, topic: str) -> tuple[dict | None, str]:
    """(credential, "") or (None, why). An empty key keeps the stored one."""
    old = credential()
    key = key.strip().replace("\r\n", "\n") or (old["key"] if old else "")
    key_id, team_id, topic = key_id.strip(), team_id.strip(), topic.strip()
    if not key:
        return None, "paste the text of the .p8 file"
    if not TEN.fullmatch(key_id):
        return None, "the Key ID is ten capital letters and digits"
    if not TEN.fullmatch(team_id):
        return None, "the Team ID is ten capital letters and digits"
    if not TOPIC.fullmatch(topic):
        return None, "the app's bundle id looks like com.example.app"
    c = {"key": key, "key_id": key_id, "team_id": team_id, "topic": topic}
    try:
        _sign(c, b"x")
    except Exception:           # the parser's own words may quote the input
        return None, "that is not an Apple .p8 key"
    return c, ""


def verify(c: dict, post=None) -> str:
    """"" when Apple takes the key for this app, else why. Asked with a token no phone has: Apple
    looks at the key first, so BadDeviceToken means the key passed."""
    status, reason = (post or _post_one)(c, "production", "0" * 64, _payload("HMC", "", None), {})
    if (status, reason) == (400, "BadDeviceToken"):
        return ""
    return f"Apple answered {status or 'nothing'}" + (f": {reason}" if reason else "")


def save(c: dict) -> None:
    keys = config.DATA / "keys"
    keys.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = _path().with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(json.dumps(c))
    os.replace(tmp, _path())


def forget() -> None:
    _path().unlink(missing_ok=True)


def _sign(c: dict, data: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    key = serialization.load_pem_private_key(c["key"].encode(), None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("not P-256")
    r, s = decode_dss_signature(key.sign(data, ec.ECDSA(hashes.SHA256())))
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def _jwt(c: dict, now: float) -> str:
    who = (central.fp(c["key"]), c["key_id"], c["team_id"])
    if _JWT.get("who") != who or now - _JWT["at"] > JWT_FOR:
        b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        head = b64(json.dumps({"alg": "ES256", "kid": c["key_id"]}).encode()) + "." + \
            b64(json.dumps({"iss": c["team_id"], "iat": int(now)}).encode())
        _JWT.update(who=who, at=now, text=head + "." + b64(_sign(c, head.encode())))
    return _JWT["text"]


# --- sending ------------------------------------------------------------------------------

def _payload(title: str, body: str, key: str | None) -> dict:
    out = {"aps": {"alert": {"title": title[:120], "body": body[:600]}, "sound": "default", "thread-id": "attention"}}
    return out | ({"hm": {"kind": "attention", "key": key}} if key else {})


def message(i: dict) -> dict:
    return _payload(i["subject"] or "HMC", ". ".join(x.rstrip(".") for x in (i["status"], i["reason"]) if x) or i["text"], i["key"])


def _post_one(c: dict, environment: str, token: str, payload: dict, headers: dict, client=None) -> tuple[int, str]:
    """(status, Apple's reason); 0 when nothing answered. The token is in the path, so an
    exception's text is never kept."""
    import httpx
    now = time.time()
    headers = {"authorization": "bearer " + _jwt(c, now), "apns-topic": c["topic"], "apns-push-type": "alert",
               "apns-priority": "10", "apns-expiration": str(int(now + RETRY_FOR)), **headers}
    own = client or httpx.Client(http2=True, timeout=10)
    try:
        r = own.post(f"{HOSTS[environment]}/3/device/{token}", json=payload, headers=headers)
        try:
            reason = str(r.json().get("reason") or "") if r.content else ""
        except (ValueError, AttributeError):
            reason = ""
        return r.status_code, reason[:80]
    except (httpx.HTTPError, OSError) as e:
        return 0, type(e).__name__
    finally:
        if client is None:
            own.close()


def _poster(c: dict):
    """One connection for a whole pass, as Apple asks: (send, close)."""
    import httpx
    client = httpx.Client(http2=True, timeout=10)
    return (lambda env, token, payload, headers: _post_one(c, env, token, payload, headers, client)), client.close


# --- installations ------------------------------------------------------------------------

def _live(con, now: float) -> list:
    """Installations whose person is active and has not changed the passphrase since (`epoch` moves
    with a new passphrase, a disabling and a lost admin role). The others go."""
    con.execute("DELETE FROM push_installations WHERE updated < ? OR NOT EXISTS (SELECT 1 FROM users u "
                "WHERE u.handle = push_installations.handle AND u.epoch = push_installations.epoch AND u.disabled = 0)",
                (now - KEEP,))
    con.execute("DELETE FROM push_sent WHERE id NOT IN (SELECT id FROM push_installations)")
    return con.execute("SELECT p.*, u.is_admin FROM push_installations p JOIN users u ON u.handle = p.handle "
                       "ORDER BY p.name, p.id").fetchall()


def _row(r) -> dict:
    return {"id": r["id"], "platform": r["platform"], "environment": r["environment"], "name": r["name"],
            "kinds": ["attention"] if r["is_admin"] else [],
            "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["updated"]))}


def listed(con, handle: str, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    return {"platforms": ["apns"] if credential() else [],
            "installations": [_row(r) for r in _live(con, now) if r["handle"] == handle]}


def register(con, user, iid: str, b, now: float | None = None) -> tuple[int, dict]:
    now = time.time() if now is None else now
    if not UUID.fullmatch(iid):
        return 400, {"error": "id: a lower-case UUID"}
    if not isinstance(b, dict) or set(b) != set(FIELDS) or not all(isinstance(v, str) for v in b.values()):
        return 400, {"error": "platform, token, environment and name, each a string"}
    token, name = b["token"].lower(), b["name"].strip()
    if b["platform"] != "apns":
        return 400, {"error": "platform: apns"}
    if b["environment"] not in HOSTS:
        return 400, {"error": "environment: production or development"}
    if not TOKEN.fullmatch(token):
        return 400, {"error": "token: 64 to 200 hex digits"}
    if not 1 <= len(name) <= 40:
        return 400, {"error": "name: 1 to 40 characters"}
    if not credential():
        return 409, {"error": "HMC holds no credential for apns"}
    with _LOCK:
        old = con.execute("SELECT * FROM push_installations WHERE id=?", (iid,)).fetchone()
        renewed = bool(old and old["handle"] == user["handle"])
        if not renewed:
            _track(con, attention.items(con), now)     # what is open now is not news to this phone
            con.execute("DELETE FROM push_sent WHERE id=?", (iid,))
        con.execute("DELETE FROM push_installations WHERE token=? AND id<>?", (token, iid))
        con.execute("INSERT OR REPLACE INTO push_installations(id, handle, epoch, platform, token, environment, name, "
                    "since, updated) VALUES (?,?,?,?,?,?,?,?,?)",
                    (iid, user["handle"], user["epoch"], "apns", token, b["environment"], name,
                     old["since"] if renewed else now, now))
    if not renewed:
        db.audit(con, user["handle"], "push-register", iid, f"name={name}")
    return 200, next(_row(r) for r in _live(con, now) if r["id"] == iid)


def remove(con, handle: str, iid: str) -> None:
    if con.execute("DELETE FROM push_installations WHERE id=? AND handle=?", (iid, handle)).rowcount:
        con.execute("DELETE FROM push_sent WHERE id=?", (iid,))
        db.audit(con, handle, "push-remove", iid)


# --- the pass -----------------------------------------------------------------------------

def _track(con, found: list[dict], now: float) -> dict:
    """{key: when this occurrence opened, or rose to red}."""
    rows = {r["key"]: r for r in con.execute("SELECT * FROM push_items")}
    current = {i["key"]: i["severity"] for i in found}
    for k, r in rows.items():
        if k in current:
            continue
        if r["away"] is None:
            con.execute("UPDATE push_items SET away=? WHERE key=?", (now, k))
        elif now - r["away"] > AWAY:
            con.execute("DELETE FROM push_items WHERE key=?", (k,))
            con.execute("DELETE FROM push_sent WHERE key=?", (k,))
    opened = {}
    for k, sev in current.items():
        r = rows.get(k)
        fresh = (r is None or (r["away"] is not None and now - r["away"] > AWAY)
                 or attention.RANK[sev] > attention.RANK[r["severity"]])
        opened[k] = now if fresh else r["opened"]
        if fresh:
            con.execute("DELETE FROM push_sent WHERE key=?", (k,))
        con.execute("INSERT OR REPLACE INTO push_items(key, severity, opened, away) VALUES (?,?,?,NULL)",
                    (k, sev, opened[k]))
    return opened


def run(con, now: float | None = None, send=None) -> list[tuple[str, str]]:
    """One pass: [(item key, installation id)] delivered. `send(environment, token, payload,
    headers) -> (status, reason)` is Apple by default."""
    now = time.time() if now is None else now
    c = credential()
    phones = _live(con, now) if c else []
    if not phones:
        return []
    with _LOCK:
        found = attention.items(con)
        opened = _track(con, found, now)
    if hmcset.quiet_now(now):
        return []
    con.execute("DELETE FROM push_hour WHERE at < ?", (now - 3600,))
    room = int(hmcset.get("attention.hour_max", con)) - con.execute("SELECT COUNT(*) FROM push_hour").fetchone()[0]
    sent = {(r["key"], r["id"]) for r in con.execute("SELECT key, id FROM push_sent")}
    counted = {r["key"] for r in con.execute("SELECT key FROM push_hour")}
    out, close, gone = [], None, set()
    try:
        for i in found:
            k = i["key"]
            if i["ack"] or now - opened[k] > RETRY_FOR:
                continue
            due = [p for p in phones if p["is_admin"] and p["since"] < opened[k] and (k, p["id"]) not in sent
                   and p["id"] not in gone and i.get("handle", p["handle"]) == p["handle"]]
            if not due or (k not in counted and room <= 0):
                continue
            if send is None:
                send, close = _poster(c)
            for p in due:
                status, reason = send(p["environment"], p["token"], message(i),
                                      {"apns-collapse-id": hashlib.sha256(k.encode()).hexdigest()[:64]})
                if status == 200:
                    con.execute("INSERT OR REPLACE INTO push_sent(key, id, at) VALUES (?,?,?)", (k, p["id"], now))
                    out.append((k, p["id"]))
                    if k not in counted:
                        counted.add(k)
                        room -= 1
                        con.execute("INSERT INTO push_hour(at, key) VALUES (?,?)", (now, k))
                elif status == 410 or (status, reason) == (400, "BadDeviceToken"):
                    # Only this token: the phone may have registered a new one since the pass began.
                    con.execute("DELETE FROM push_installations WHERE id=? AND token=?", (p["id"], p["token"]))
                    gone.add(p["id"])
                    db.audit(con, "hmc", "push-gone", p["id"], f"apns={status} {reason}")
                else:
                    _say(f"{status or 'no answer'} {reason}".strip())
                    if status in (0, 403, 429) or status >= 500:
                        return out      # Apple or the key, not this phone: the next pass tries again
        if out:
            _SAID["why"] = None
    finally:
        if close:
            close()
    return out


def _say(why: str) -> None:
    if _SAID["why"] != why:
        _SAID["why"] = why
        print(f"hmc: push not delivered: {why}", flush=True)


def test(con, user, now: float | None = None, send=None) -> tuple[int, str]:
    """Send test: one message to this person's own phones; (how many took it, why not)."""
    now = time.time() if now is None else now
    c = credential()
    mine = [p for p in _live(con, now) if p["handle"] == user["handle"]] if c else []
    if not mine:
        return 0, "no phone of yours is registered" if c else "set the key first"
    close = None
    if send is None:
        send, close = _poster(c)
    try:
        got = [send(p["environment"], p["token"], _payload("HMC", f"Test from {config.ORIGIN}", None), {}) for p in mine]
    finally:
        if close:
            close()
    bad = next((f"Apple answered {s or 'nothing'} {r}".strip() for s, r in got if s != 200), "")
    return sum(1 for s, _ in got if s == 200), bad


def tick(now: float | None = None) -> None:
    try:
        con = db.connect(create=False)
    except sqlite3.OperationalError:
        return
    try:
        run(con, now)
    finally:
        con.close()


async def loop() -> None:
    while True:
        await asyncio.sleep(EVERY)
        try:
            await asyncio.to_thread(tick)
        except Exception as e:          # never take the process down; the text could quote a token
            _say(f"internal error {type(e).__name__}")
