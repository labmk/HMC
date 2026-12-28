"""The sync board (contract 1.66 §4, HMC#545): one photo-library policy per person.

Operator, 2026-12-03 (hmobile#294): a board of rows chosen over modes, the three modes kept as
presets that fill it, and one setting per account shared by its devices. HMC is the one store;
a device reads it before every run and the photo app reads it from app state (§4 App state), so
neither keeps its own copy as the authority.

`since` per row is the activation baseline: a row acts only on changes made at or after it, and
it moves whenever the value does, so turning a row off and on again never replays an earlier
delete. Writes are conditional (`If-Match` on `revision`): two devices saving at once get a 412,
never a silent merge of one person's choice into the other's.
"""
from __future__ import annotations

import json
import re
import time

from app import instances, routing

ROWS = ("new_items", "new_albums", "album_contents", "deleted_items", "deleted_albums")
VALUES = ("off", "to_hmfoto", "to_device", "both")
PRESETS = {
    "equal":          ({"new_items": "to_hmfoto", "new_albums": "both", "album_contents": "both",
                        "deleted_items": "both", "deleted_albums": "both"}, None),
    "hmfoto_primary": ({"new_items": "to_hmfoto", "new_albums": "both", "album_contents": "both",
                        "deleted_items": "to_device", "deleted_albums": "to_device"}, 30),
    "device_primary": ({"new_items": "to_hmfoto", "new_albums": "to_hmfoto", "album_contents": "to_hmfoto",
                        "deleted_items": "to_hmfoto", "deleted_albums": "to_hmfoto"}, None),
}
DEVICE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
RUN_KINDS = ("sync", "force", "check")
RUN_COUNTS = ("uploaded", "deleted", "freed", "freed_bytes", "failed")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS sync_boards (
        handle   TEXT PRIMARY KEY,
        revision INTEGER NOT NULL,
        updated  INTEGER NOT NULL,
        sync     INTEGER NOT NULL,
        rows     TEXT NOT NULL,
        cleanup  TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS sync_devices (
        handle   TEXT NOT NULL,
        device   TEXT NOT NULL,
        name     TEXT NOT NULL,
        last_run TEXT,
        seen     INTEGER NOT NULL,
        PRIMARY KEY (handle, device))""",
]


def _now() -> int:
    return int(time.time())


def init(con) -> None:
    for stmt in SCHEMA:
        con.execute(stmt)


def photo_app(con, handle: str | None = None) -> tuple[str | None, dict]:
    """(app, its `photo_sync`) for the enrolled app that declares one, else (None, {}). Several
    (hmeme and hmfoto share an image, but only the photo profile declares it): the first by name,
    so the answer never depends on enrolment order. With `handle`, that person's instance of its
    product (HMC#670: a photo library per person), the first when they reach none."""
    rows = con.execute("SELECT * FROM apps WHERE state='enrolled' "
                       "AND json_type(contract, '$.photo_sync')='object' ORDER BY app").fetchall()
    if not rows:
        return None, {}
    r = (instances.resolve(con, rows[0]["app"], handle, rows) if handle else None) or rows[0]
    return r["app"], json.loads(r["contract"])["photo_sync"]


def allowed(decl: dict) -> dict:
    """Each row's allowed values from the app's declared directions; `off` always. `new_items`
    never allows `to_device` (spec §4): an item made in the photo app is not copied onto a phone."""
    out = {}
    for row in ROWS:
        dirs = {d for d in (decl.get("rows") or {}).get(row) or [] if d in ("to_hmfoto", "to_device")}
        if row == "new_items":
            dirs.discard("to_device")
        out[row] = ["off"] + [d for d in ("to_hmfoto", "to_device") if d in dirs] + (["both"] if len(dirs) == 2 else [])
    return out


def clamp(value: str, ok: list[str]) -> str:
    """A preset's value inside what the row allows: `both` keeps the one allowed direction."""
    if value in ok:
        return value
    if value == "both":
        return next((d for d in ("to_hmfoto", "to_device") if d in ok), "off")
    return "off"


def _stored(con, handle: str) -> dict:
    r = con.execute("SELECT * FROM sync_boards WHERE handle=?", (handle,)).fetchone()
    if not r:
        return {"revision": 0, "updated": None, "sync": False, "rows": {},
                "cleanup": {"after_days": None, "keep_favourites": True, "since": None}}
    return {"revision": r["revision"], "updated": r["updated"], "sync": bool(r["sync"]),
            "rows": json.loads(r["rows"]), "cleanup": json.loads(r["cleanup"])}


def _preset_of(rows: dict, cleanup: dict, ok: dict) -> str:
    for name, (values, days) in PRESETS.items():
        if cleanup["after_days"] == days and all(rows[r]["value"] == clamp(values[r], ok[r]) for r in ROWS):
            return name
    return "custom"


def read(con, handle: str) -> dict:
    """The Board of spec §4. A stored value the photo app no longer allows reads `off`: a row it
    cannot carry out must not look on."""
    app, decl = photo_app(con, handle)
    ok = allowed(decl)
    st = _stored(con, handle)
    rows = {}
    for row in ROWS:
        cur = st["rows"].get(row) or {"value": "off", "since": None}
        value = cur["value"] if cur["value"] in ok[row] else "off"
        rows[row] = {"value": value, "allowed": ok[row], "since": routing.iso(cur["since"]) if value != "off" and cur["since"] else None}
    cl = st["cleanup"]
    devices = [{"device": d["device"], "name": d["name"], "last_run": json.loads(d["last_run"]) if d["last_run"] else None,
                "seen": routing.iso(d["seen"])}
               for d in con.execute("SELECT * FROM sync_devices WHERE handle=? ORDER BY seen DESC, device", (handle,))]
    return {"revision": st["revision"], "updated": routing.iso(st["updated"]) if st["updated"] else None,
            "app": app, "sync": st["sync"], "preset": _preset_of(rows, cl, ok), "rows": rows,
            "cleanup": {"after_days": cl["after_days"], "keep_favourites": cl["keep_favourites"],
                        "since": routing.iso(cl["since"]) if cl["since"] else None},
            "devices": devices}


def save(con, handle: str, if_match: str | None, body) -> tuple[int, dict]:
    """(status, answer) of `PUT sync-board`: 428 without If-Match, 412 with the current Board on a
    stale one, 400 on a value refused (nothing written), 200 with the fresh Board."""
    if if_match is None:
        return 428, {"error": "If-Match: the revision this change was made from"}
    m = re.fullmatch(r'\s*"?(\d+)"?\s*', if_match)
    if not m:
        return 400, {"error": "If-Match: a quoted integer revision"}
    if not isinstance(body, dict):
        return 400, {"error": "a JSON object"}
    unknown = set(body) - {"preset", "sync", "rows", "cleanup"}
    if unknown:
        return 400, {"error": f"unknown key: {sorted(unknown)[0]}"}
    ok = allowed(photo_app(con, handle)[1])
    st = _stored(con, handle)
    if int(m.group(1)) != st["revision"]:
        return 412, {"error": "the board changed since it was read", "current": read(con, handle)}
    now = _now()
    rows = {r: dict(st["rows"].get(r) or {"value": "off", "since": None}) for r in ROWS}
    cleanup = dict(st["cleanup"])
    want, days = {}, cleanup["after_days"]
    if "preset" in body:
        if body["preset"] not in PRESETS:
            return 400, {"error": "preset: one of " + ", ".join(PRESETS)}
        values, days = PRESETS[body["preset"]]
        want = {r: clamp(values[r], ok[r]) for r in ROWS}
    sync = st["sync"]
    if "sync" in body:
        if not isinstance(body["sync"], bool):
            return 400, {"error": "sync: true or false"}
        sync = body["sync"]
    if not isinstance(body.get("rows", {}), dict):
        return 400, {"error": "rows: {<row>: <value>}"}
    for row, value in body.get("rows", {}).items():
        if row not in ROWS:
            return 400, {"error": f"rows: unknown row {row!r}"}
        if value not in ok[row]:
            return 400, {"error": f"rows.{row}: one of " + ", ".join(ok[row])}
        want[row] = value
    keep = cleanup["keep_favourites"]
    if "cleanup" in body:
        c = body["cleanup"]
        if not isinstance(c, dict) or set(c) - {"after_days", "keep_favourites"}:
            return 400, {"error": "cleanup: {after_days, keep_favourites}"}
        if "after_days" in c:
            d = c["after_days"]
            if d is not None and (type(d) is not int or not 1 <= d <= 3650):
                return 400, {"error": "cleanup.after_days: null or 1 to 3650"}
            days = d
        if "keep_favourites" in c:
            if not isinstance(c["keep_favourites"], bool):
                return 400, {"error": "cleanup.keep_favourites: true or false"}
            keep = c["keep_favourites"]
    for row, value in want.items():
        if value != rows[row]["value"]:
            rows[row] = {"value": value, "since": now if value != "off" else None}
    if days != cleanup["after_days"]:
        cleanup["since"] = now if days is not None else None
    cleanup.update(after_days=days, keep_favourites=keep)
    con.execute("INSERT INTO sync_boards (handle, revision, updated, sync, rows, cleanup) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(handle) DO UPDATE SET revision=excluded.revision, updated=excluded.updated, "
                "sync=excluded.sync, rows=excluded.rows, cleanup=excluded.cleanup",
                (handle, st["revision"] + 1, now, int(sync), json.dumps(rows), json.dumps(cleanup)))
    con.commit()
    return 200, read(con, handle)


def report(con, handle: str, device: str, body) -> tuple[int, dict]:
    """`PUT sync-board/devices/<device>`: the device's name and last run, the caller's own."""
    if not DEVICE.match(device or ""):
        return 400, {"error": "device: 1 to 64 of A-Z a-z 0-9 . _ -"}
    if not isinstance(body, dict):
        return 400, {"error": "a JSON object"}
    name = body.get("name", "")
    if not isinstance(name, str) or len(name) > 80:
        return 400, {"error": "name: at most 80 characters"}
    run = body.get("last_run")
    if run is not None:
        if (not isinstance(run, dict) or run.get("kind") not in RUN_KINDS or not isinstance(run.get("finished"), str)
                or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", run["finished"])
                or any(type(run.get(k, 0)) is not int or run.get(k, 0) < 0 for k in RUN_COUNTS)
                or set(run) - {"kind", "finished", *RUN_COUNTS}):
            return 400, {"error": "last_run: {kind, finished, uploaded, deleted, freed, freed_bytes, failed}"}
        run = {"kind": run["kind"], "finished": run["finished"], **{k: run.get(k, 0) for k in RUN_COUNTS}}
    now = _now()
    prev = con.execute("SELECT last_run FROM sync_devices WHERE handle=? AND device=?", (handle, device)).fetchone()
    kept = json.dumps(run) if run is not None else (prev["last_run"] if prev else None)
    con.execute("INSERT INTO sync_devices (handle, device, name, last_run, seen) VALUES (?,?,?,?,?) "
                "ON CONFLICT(handle, device) DO UPDATE SET name=excluded.name, last_run=excluded.last_run, seen=excluded.seen",
                (handle, device, name, kept, now))
    con.commit()
    return 200, {"device": device, "name": name, "last_run": json.loads(kept) if kept else None, "seen": routing.iso(now)}


def for_app(con, app: str) -> dict:
    """App state's `sync_boards` (spec §4): every saved board whose person's photo instance is
    `app` (HMC#670), without `allowed` or devices."""
    out = {}
    for r in con.execute("SELECT handle FROM sync_boards ORDER BY handle"):
        b = read(con, r["handle"])
        if b["app"] != app:
            continue
        out[r["handle"]] = {"revision": b["revision"], "sync": b["sync"],
                            "rows": {k: {"value": v["value"], "since": v["since"]} for k, v in b["rows"].items()},
                            "cleanup": b["cleanup"]}
    return out
