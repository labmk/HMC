"""Devices (contract 2.22, hmkit spec.md §4 Devices; HMC#673): a screen nobody signs in on.

A TV, an e-paper panel or a photo frame pairs to one person with a code it shows, and from then
on reads that person's `room` widgets and one wallpaper source with a device token, and nothing
else: a person's token on a TV would show their private cards to whoever is in the room.

The device token is `hmd_` + 32 random bytes, base64url, kept as sha256 only, like an API token.
Between approval and the device's next poll the token waits in the pair row, at most for the
pair's ten minutes, and is deleted when the device takes it. A device reads as its person: a
person disabled or without access to an app is the same on their devices, at once.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import time

from . import accounts

KINDS = ("tv", "epaper", "frame", "other")
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L: read off a TV across a room
CODE_LEN = 8
PAIR_TTL = 600
POLL = 3
WAITING_MAX = 20            # open pairs at once: the pair call needs no token, so it is bounded
NAME_MAX = 40
PREFIX = "hmd_"


def init(con) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS device_pairs (
        pair    TEXT PRIMARY KEY,
        code    TEXT NOT NULL UNIQUE,
        name    TEXT NOT NULL,
        kind    TEXT NOT NULL,
        created INTEGER NOT NULL,
        expires INTEGER NOT NULL,
        state   TEXT NOT NULL DEFAULT 'waiting',
        token   TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS devices (
        id        TEXT PRIMARY KEY,
        hash      TEXT NOT NULL UNIQUE,
        name      TEXT NOT NULL,
        kind      TEXT NOT NULL,
        handle    TEXT NOT NULL,
        source    TEXT,
        created   INTEGER NOT NULL,
        last_seen INTEGER)""")


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _iso(t) -> str | None:
    return None if t is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def row(r) -> dict:
    return {"id": r["id"], "name": r["name"], "kind": r["kind"], "handle": r["handle"],
            "source": r["source"], "created": _iso(r["created"]), "last_seen": _iso(r["last_seen"])}


def _sweep(con, now: float) -> None:
    con.execute("DELETE FROM device_pairs WHERE expires < ?", (int(now) - PAIR_TTL,))


def start(con, name, kind, now: float | None = None) -> tuple[int, dict]:
    """POST devices/pair: a code for the screen to show. No token: bounded by WAITING_MAX."""
    now = time.time() if now is None else now
    name = name.strip() if isinstance(name, str) else ""
    if not 1 <= len(name) <= NAME_MAX or kind not in KINDS:
        return 400, {"error": f"name is 1 to {NAME_MAX} characters, kind one of {', '.join(KINDS)}"}
    _sweep(con, now)
    n = con.execute("SELECT COUNT(*) FROM device_pairs WHERE state='waiting' AND expires >= ?",
                    (int(now),)).fetchone()[0]
    if n >= WAITING_MAX:
        return 429, {"error": "too many pairings waiting; try again in a few minutes"}
    pair, code = secrets.token_urlsafe(18), "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
    con.execute("INSERT INTO device_pairs(pair, code, name, kind, created, expires) VALUES (?,?,?,?,?,?)",
                (pair, code, name, kind, int(now), int(now) + PAIR_TTL))
    return 201, {"pair": pair, "code": code, "expires": _iso(now + PAIR_TTL), "poll": POLL}


def poll(con, pair: str, origin: str, now: float | None = None) -> tuple[int, dict]:
    """GET devices/pair/<pair>: 202 waiting, 200 the token once, 410 refused, taken or expired."""
    now = time.time() if now is None else now
    r = con.execute("SELECT * FROM device_pairs WHERE pair=?", (pair,)).fetchone()
    if not r or r["expires"] < now or r["state"] in ("refused", "taken"):
        return 410, {"error": "this pairing is over; start again"}
    if r["state"] == "waiting":
        return 202, {"waiting": True}
    con.execute("UPDATE device_pairs SET state='taken', token=NULL WHERE pair=?", (pair,))
    return 200, {"token": r["token"], "origin": origin}


def approve(con, handle: str, code, source=None, now: float | None = None) -> tuple[int, dict]:
    """POST devices/approve as the person: the screen becomes their device."""
    now = time.time() if now is None else now
    code = code.strip().upper().replace(" ", "").replace("-", "") if isinstance(code, str) else ""
    r = con.execute("SELECT * FROM device_pairs WHERE code=? AND state='waiting' AND expires >= ?",
                    (code, int(now))).fetchone()
    if not r:
        return 404, {"error": "no pairing with this code; check the code on the screen"}
    token = PREFIX + base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    did = "d_" + secrets.token_hex(8)
    con.execute("INSERT INTO devices(id, hash, name, kind, handle, source, created) VALUES (?,?,?,?,?,?,?)",
                (did, _h(token), r["name"], r["kind"], handle, source or None, int(now)))
    con.execute("UPDATE device_pairs SET state='approved', token=? WHERE pair=?", (token, r["pair"]))
    return 200, row(con.execute("SELECT * FROM devices WHERE id=?", (did,)).fetchone())


def issue(con, handle: str, name: str, kind: str, source=None, now: float | None = None) -> tuple[dict, str]:
    """A device paired without a code, by an admin who reaches the screen another way (a TV
    HMC installed over developer mode). The token is answered once, here."""
    now = time.time() if now is None else now
    token = PREFIX + base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    did = "d_" + secrets.token_hex(8)
    con.execute("INSERT INTO devices(id, hash, name, kind, handle, source, created) VALUES (?,?,?,?,?,?,?)",
                (did, _h(token), name[:NAME_MAX], kind, handle, source or None, int(now)))
    return row(con.execute("SELECT * FROM devices WHERE id=?", (did,)).fetchone()), token


def authenticate(con, header: str | None, now: float | None = None):
    """(device row, the person) for `Authorization: Bearer hmd_...`, else None."""
    if not header or not header.startswith("Bearer " + PREFIX):
        return None
    r = con.execute("SELECT * FROM devices WHERE hash=?", (_h(header[7:].strip()),)).fetchone()
    if not r:
        return None
    user = accounts.active(con, r["handle"])
    if not user:
        return None
    now = time.time() if now is None else now
    if not r["last_seen"] or now - r["last_seen"] > 60:
        con.execute("UPDATE devices SET last_seen=? WHERE id=?", (int(now), r["id"]))
    return r, user


def listed(con, handle: str, is_admin: bool) -> list[dict]:
    q = "SELECT * FROM devices" + ("" if is_admin else " WHERE handle=?") + " ORDER BY created"
    return [row(r) for r in con.execute(q, () if is_admin else (handle,))]


def set_source(con, did: str, handle: str, is_admin: bool, source: str | None) -> bool:
    cur = con.execute("UPDATE devices SET source=? WHERE id=?" + ("" if is_admin else " AND handle=?"),
                      (source, did) if is_admin else (source, did, handle))
    return cur.rowcount == 1


def revoke(con, did: str, handle: str, is_admin: bool) -> bool:
    cur = con.execute("DELETE FROM devices WHERE id=?" + ("" if is_admin else " AND handle=?"),
                      (did,) if is_admin else (did, handle))
    return cur.rowcount == 1
