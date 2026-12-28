"""Task tokens and the relay (contract 1.37, hmkit spec.md §4 "Task tokens and the relay").

An app that declares `task_tokens: true` asks, with the person's own token while they confirm a
task, for a task token: `hmt_` + 32 random bytes base64url, shown once, kept as sha256 only. With
it, `relay/<app>/<path>` reaches one of the task's `sources` as the person, through a token HMC
mints per call, until `expires`. Apps never call each other (hmkit blocks/federation.md); this is
the one way an app reads another app's data, or writes into it, when the person is not there.

What a task may reach is narrower than the person: never the source's `admin.*`, `events` or
`classify` routes, and a write only where the source's views declare that action, so a relay
call is something the person could have pressed in a generic client.
"""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
import time

from . import access, accounts, db, registry

PREFIX = "hmt_"
WINDOW_MIN, WINDOW_MAX = 60, 604800
LABEL_MAX = 200
VIEWS_TTL = 60          # s: a source's views are read again after this, so a new action is relayed soon
_views: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()


def _iso(t: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def public(row) -> dict:
    return {"id": row["id"], "app": row["app"], "sources": json.loads(row["sources"]), "label": row["label"],
            "created": _iso(row["created"]), "expires": _iso(row["expires"])}


def declared_profile(con: sqlite3.Connection, app: str) -> tuple | None:
    """The profile fields (contract 2.3) an enrolled app declares, else None: no `profile` key."""
    row = registry.get(con, app)
    fields = _doc(row).get("profile") if row and row["state"] == "enrolled" else None
    return tuple(f for f in fields if isinstance(f, str)) if isinstance(fields, list) else None


def _doc(row) -> dict:
    try:
        doc = json.loads(row["contract"] or "{}")
    except ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


def create(con: sqlite3.Connection, handle: str, body) -> tuple[dict | None, str]:
    """(Task with its token, "") or (None, why it is refused)."""
    if not isinstance(body, dict):
        return None, "expected a JSON object"
    app, src, win, label = body.get("app"), body.get("sources"), body.get("window"), body.get("label")
    row = registry.get(con, app) if isinstance(app, str) else None
    if not row or row["state"] != "enrolled" or _doc(row).get("task_tokens") is not True:
        return None, "app: not an enrolled app declaring task_tokens"
    if not isinstance(src, list) or not src or not all(isinstance(x, str) for x in src) or len(set(src)) != len(src):
        return None, "sources: a non-empty list of distinct apps"
    if app in src:
        return None, "sources: names the calling app"
    for name in src:
        r = registry.get(con, name)
        d = _doc(r) if r else {}
        if not r or r["state"] != "enrolled" or not ((d.get("sync") or {}).get("url") or d.get("views")) \
                or access.level(con, name, handle) == "off":
            return None, f"sources: {name} is not an app you may reach that declares sync or views"
    if not isinstance(win, int) or isinstance(win, bool) or not WINDOW_MIN <= win <= WINDOW_MAX:
        return None, f"window: seconds, {WINDOW_MIN} to {WINDOW_MAX}"
    if not isinstance(label, str) or not label.strip() or len(label) > LABEL_MAX:
        return None, f"label: 1 to {LABEL_MAX} characters"
    token, tid, now = PREFIX + secrets.token_urlsafe(32), "t" + secrets.token_hex(8), int(time.time())
    con.execute("INSERT INTO task_tokens(id, hash, handle, app, sources, label, created, expires) VALUES (?,?,?,?,?,?,?,?)",
                (tid, accounts._h(token), handle, app, json.dumps(src), label.strip(), now, now + win))
    db.audit(con, handle, "task_token.create", tid, f"{app} -> {','.join(src)} until {_iso(now + win)}")
    out = public(con.execute("SELECT * FROM task_tokens WHERE id=?", (tid,)).fetchone())
    return {**out, "token": token}, ""


def listing(con: sqlite3.Connection, handle: str) -> list[dict]:
    rows = con.execute("SELECT * FROM task_tokens WHERE handle=? AND revoked_at IS NULL AND expires>=? "
                       "ORDER BY created DESC, rowid DESC", (handle, int(time.time()))).fetchall()
    return [public(r) for r in rows]


def revoke(con: sqlite3.Connection, handle: str, tid: str) -> bool:
    cur = con.execute("UPDATE task_tokens SET revoked_at=? WHERE id=? AND handle=? AND revoked_at IS NULL",
                      (int(time.time()), tid, handle))
    if cur.rowcount:
        db.audit(con, handle, "task_token.revoke", tid)
    return bool(cur.rowcount) or con.execute("SELECT 1 FROM task_tokens WHERE id=? AND handle=?",
                                             (tid, handle)).fetchone() is not None


def live(con: sqlite3.Connection, token: str):
    """The task a token names while it may be used, else None: unknown, revoked, past `expires`
    (no leeway, spec.md), or its person disabled since."""
    if not token.startswith(PREFIX):
        return None
    row = con.execute("SELECT * FROM task_tokens WHERE hash=? AND revoked_at IS NULL", (accounts._h(token),)).fetchone()
    if not row or time.time() > row["expires"] or not accounts.active(con, row["handle"]):
        return None
    return row


def governed(doc: dict, rel: str) -> bool:
    """The source's admin.*, events, classify and file routes, or anything under them."""
    adm = doc.get("admin") or {}
    routes = [v for v in adm.values() if isinstance(v, str)] + [(adm.get("access") or {}).get("url")] \
        + [doc.get("events"), doc.get("classify"), doc.get("file")]
    return any(isinstance(r, str) and r and (rel == r.strip("/") or rel.startswith(r.strip("/") + "/")) for r in routes)


def bad_path(rel: str) -> bool:
    return rel.startswith("/") or "//" in rel or ":" in rel or ".." in rel.split("/") or "\\" in rel


def _actions(x):
    """Every (method, path) a views document lets a client send: actions, choice creates and prepares (§13)."""
    if isinstance(x, dict):
        if isinstance(x.get("method"), str) and isinstance(x.get("path"), str):
            yield x["method"], x["path"]
        if isinstance(x.get("create"), dict) and isinstance(x.get("path"), str):
            yield "POST", x["path"]
        if isinstance(x.get("prepare"), str):
            yield "POST", x["prepare"]
        for v in x.values():
            yield from _actions(v)
    elif isinstance(x, list):
        for v in x:
            yield from _actions(v)


def declared(views: dict, method: str, rel: str) -> bool:
    for m, path in _actions(views):
        pat = "/".join("[^/]+" if seg == "{id}" else re.escape(seg) for seg in path.strip("/").split("/"))
        if m == method and re.fullmatch(pat, rel):
            return True
    return False


def views_of(row, token: str) -> dict:
    """The source's views, read as the person and kept for VIEWS_TTL; {} when it declares none."""
    rel = _doc(row).get("views")
    if not isinstance(rel, str) or not rel:
        return {}
    with _lock:
        hit = _views.get(row["app"])
        if hit and time.monotonic() - hit[0] < VIEWS_TTL:
            return hit[1]
    st, body = registry.fetch_json(row["upstream"] + rel.lstrip("/"), token)
    views = body if st == 200 and isinstance(body, dict) else {}
    if views:
        with _lock:
            _views[row["app"]] = (time.monotonic(), views)
    return views
