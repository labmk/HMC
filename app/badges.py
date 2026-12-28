"""Badges (hmkit contract 1.51, spec.md §4 Badges and §11 `badge`; hmkit#398, hmobile#192).

What waits for one person, per Home tile and in all, so a phone puts the same numbers on its
tiles and on its app icon without adding two routes itself. A tile's count is the person's open,
unacknowledged Attention items about that app plus the app's own `badge` items, and an item both
name (an Attention item whose `badge` is the app's id) is counted once, under attention.

Nothing is stored but the last good read of each app per person (`SEEN`), so a late app reads as
`stale` with that read instead of as 0; HMC restarting forgets it, and the row is then `failed`,
which is true. Reading badges changes nothing: no acknowledgement here, and an app's badge GET
marks nothing read (§11).
"""
from __future__ import annotations

import functools
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import access, attention, lastread, routing

DEADLINE = routing.SEARCH_DEADLINE   # spec §4: search's deadline; a late app is stale, never waited on
KEEP = 24 * 3600                     # a stale read older than this is no read at all: `failed`
ID_MAX = 5000
ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")   # spec §11: the app's own id
SEEN: dict = {}                      # (handle, app) -> (unix time, [id]): the person's last good read
_LOCK = threading.Lock()


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _items(b) -> list | None:
    """The ids of a §11 body, or None for any other shape: HMC never counts part of one."""
    if not isinstance(b, dict) or set(b) != {"items"} or not isinstance(b["items"], list):
        return None
    ids = b["items"]
    if len(ids) > ID_MAX or len(set(map(str, ids))) != len(ids):
        return None
    if not all(isinstance(x, str) and ID.match(x) for x in ids):
        return None
    return ids


def _read(apps: list, token: str, deadline: float) -> dict:
    """{app: [id] or None}, every app at once; one past the deadline is None."""
    if not apps:
        return {}
    pool = ThreadPoolExecutor(max_workers=min(8, len(apps)))
    futs = {pool.submit(routing._call, "GET", routing.route(r, "badge"), token, None, None, deadline,
                        max_reply=1048576): r["app"] for r in apps}
    out = {}
    try:
        for fut in as_completed(futs, timeout=deadline + 0.5):
            try:
                st, b = fut.result()
            except Exception:
                st, b = 0, None
            out[futs[fut]] = _items(b) if st == 200 else None
    except TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return out


def _quick(apps: list, handle: str, token: str, now: float) -> dict:
    """`_read` that prefers an app's last count to waiting for it (lastread.py)."""
    def ask(r):
        st, b = routing._call("GET", routing.route(r, "badge"), token, None, None, lastread.CALL, max_reply=1048576)
        return _items(b) if st == 200 else None
    got = lastread.Reads("badges", SEEN, {(handle, r["app"]): functools.partial(ask, r) for r in apps}, now)
    return {app: ids if state == "ok" else None for (_, app), (state, _, ids) in got.results(KEEP).items()}


def snapshot(con, issue: routing.Issue, handle: str, is_admin: bool, now: float | None = None,
             found: list | None = None, deadline: float = DEADLINE, quick: bool = False) -> dict:
    """GET badges for this person. `found` is Attention's items when the caller has them; `quick`
    is the widgets feed's total, which takes an app's last count over waiting for it."""
    now = time.time() if now is None else now
    open_: dict = {}
    if is_admin:                 # Attention is the admin's: anyone else has none, a true 0
        for i in attention.for_user(attention.items(con, now) if found is None else found, handle):
            if not i["ack"]:
                open_.setdefault(i["key"], i)
    rows = {r["app"]: r for r in access.visible(con, handle)}
    declared = [r for r in rows.values() if routing.route(r, "badge")]
    token = issue(handle) if declared else ""
    read = _quick(declared, handle, token, now) if quick else _read(declared, token, deadline)
    out, total, complete = [], 0, True
    for app in sorted(rows):
        att = [i for i in open_.values() if i.get("app") == app]
        has = app in {r["app"] for r in declared}
        if not has and not att:
            continue
        row = {"app": app, "state": "ok", "attention": len(att), "incoming": 0, "as_of": _iso(now)}
        if has:
            ids = read.get(app)
            with _LOCK:
                if ids is not None:
                    SEEN[(handle, app)] = (now, ids)
                    at = now
                else:
                    at, ids = SEEN.get((handle, app), (None, None))
                    if at is not None and now - at > KEEP:
                        at, ids = None, None
            if read.get(app) is None:
                row["state"] = "failed" if ids is None else "stale"
            covered = {i["badge"] for i in att if i.get("badge")}
            row["incoming"] = None if ids is None else len(set(ids) - covered)
            row["as_of"] = None if at is None else _iso(at)
        row["count"] = row["attention"] + (row["incoming"] or 0)
        complete = complete and row["state"] == "ok"
        total += row["count"]
        out.append(row)
    shown = {r["app"] for r in out}
    hmc = sum(1 for i in open_.values() if i.get("app") not in shown)
    return {"as_of": _iso(now), "complete": complete, "total": total + hmc, "hmc": {"attention": hmc},
            "apps": out}

