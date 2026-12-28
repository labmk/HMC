"""Space (HMC#338, docs/architecture.md): what the disk holds, and cleaning that is safe to do.

The host agent measures and removes (`space.report`, `space.clean`); it classifies at the moment of
the call and HMC only names classes, so a stale page or a forged request cannot point at an image
that is in use. This module is the HMC half: the settings the agent is given, the job on the
five-minute loop (`backup.loop`), the cached measurement the attention light reads, and the
last-cleanup record.

Two kinds of class. SAFE ones (dangling, old_images, journal) are what the scheduled job runs.
MANUAL ones (unused_images, stopped_containers) throw away something a person may want back, so
they are only ever run from a button with a typed word, and the job never sends `manual`
. Volumes and app data are reported, never cleaned: no agent verb deletes data.

Measuring walks the store and `du`s every app, so nothing here runs on a page read: the page and
the light read the last measurement, which a background thread refreshes.
"""
from __future__ import annotations

import datetime
import json
import sqlite3
import threading
import time

from . import agent, db
from . import settings as hmcset

SAFE = ("dangling", "old_images", "journal")
MANUAL = ("unused_images", "stopped_containers")
LABEL = {"dangling": "Untagged images", "old_images": "Old unused images", "journal": "Journal beyond its limit",
         "unused_images": "All unused images", "stopped_containers": "Stopped containers"}
# One line each, shown beside the button: what a person gives up by pressing it.
CONSEQUENCE = {
    "dangling": "No effect.",
    "old_images": "Newest tags kept for rollback.",
    "journal": "Oldest log archives go.",
    "unused_images": "Rollback needs a pull; dev builds go.",
    "stopped_containers": "Their logs and layers go."}
LAST = "space.last"            # the settings table row holding the last cleanup, as JSON
JOB = "space.job"              # ... and when the job last ran (or was armed), epoch seconds
MEASURE_EVERY = 3600           # the quick look: stores, filesystems, candidates
SIZES_EVERY = 86400            # the slow one adds `du` of every app's data
CLEAN_HOUR = 3                 # the job runs in the night, after the first tick past this hour

# The last measurement (the agent's space.report) and when; `sizes_at` is when the per-app
# `du` last ran, since a quick look carries the previous sizes over.
REPORT: dict = {"at": 0.0, "sizes_at": 0.0, "data": None, "error": ""}
_busy = threading.Lock()
RUNNING: dict = {"name": None}


def fmt_bytes(n) -> str:
    if n is None:
        return "unknown"
    n = float(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "kB") or n >= 10 else f"{n:.1f} {unit}"
        n /= 1000
    return ""


def params(con) -> dict:
    """The thresholds the agent classifies with; the agent checks them again."""
    return {"image_days": int(hmcset.get("space.image_days", con)),
            "keep_tags": int(hmcset.get("space.keep_tags", con)),
            "journal_max": hmcset.get("space.journal_max", con)}


# --- the schedule -------------------------------------------------------------------

def slot_start(auto: str, now: float) -> float:
    """The start of the current period: the latest 03:00 local (daily), or the latest Sunday 03:00
    (weekly). A run is due when the last one is before it. Calendar slots, not 'a day since the
    last run', so the job stays in the night instead of drifting by a tick each day."""
    t = datetime.datetime.fromtimestamp(now)
    start = datetime.datetime.combine(t.date(), datetime.time(CLEAN_HOUR))
    if start > t:
        start -= datetime.timedelta(days=1)
    if auto == "weekly":
        start -= datetime.timedelta(days=(start.weekday() + 1) % 7)     # Monday is 0, Sunday 6
    return start.timestamp()


def due(auto: str, last: float | None, now: float) -> bool:
    """`last` None means never armed: not due (the tick arms it, so an update that brings this
    feature does not clean the first minute it runs)."""
    if auto not in ("daily", "weekly") or last is None:
        return False
    return last < slot_start(auto, now)


def next_at(auto: str, now: float) -> float | None:
    """When the scheduled cleanup comes next; None when it is off."""
    if auto not in ("daily", "weekly"):
        return None
    period = datetime.timedelta(days=1 if auto == "daily" else 7)
    return (datetime.datetime.fromtimestamp(slot_start(auto, now)) + period).timestamp()


def _meta(con, key: str):
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def _put(con, key: str, value: str) -> None:
    con.execute("INSERT INTO settings(key, value, at, by) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at, by=excluded.by",
                (key, value, int(time.time()), "hmc"))


def job_at(con) -> float | None:
    v = _meta(con, JOB)
    try:
        return float(v) if v is not None else None
    except ValueError:
        return None


def last(con) -> dict | None:
    try:
        v = json.loads(_meta(con, LAST) or "null")
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def failed(rec: dict | None) -> int:
    """How many things the last cleanup could not do (a refused agent call counts as one)."""
    if not rec:
        return 0
    return (1 if rec.get("error") else 0) + sum(c.get("failed", 0) for c in (rec.get("classes") or {}).values())


# --- doing it -------------------------------------------------------------------------

def measure(full: bool = True, now: float | None = None) -> None:
    """Ask the agent for the report and keep it. A quick look (`full` False) skips the per-app
    `du` and carries the previous sizes over. A failure keeps the previous report and says why."""
    con = db.connect()
    try:
        p = params(con)
    finally:
        con.close()
    try:
        data = agent.call("hmc", "space.report", sizes=full, **p)
    except agent.Error as e:
        REPORT["error"] = str(e)[:200]
        return
    now = time.time() if now is None else now
    if full:
        REPORT["sizes_at"] = now
    elif REPORT["data"]:
        data["apps"], data["volumes"] = REPORT["data"]["apps"], REPORT["data"]["volumes"]
    REPORT.update(at=now, data=data, error="")


def run_clean(actor: str, classes: list[str], manual: bool = False) -> dict:
    """One real cleanup: the agent call, the audit event `space-clean` (classes, bytes and counts,
    never an id) and the record the System page shows as 'Last cleanup'. The scheduled job passes
    manual False and only SAFE classes."""
    now = int(time.time())
    con = db.connect()
    try:
        try:
            out = agent.call(actor, "space.clean", classes=classes, dry_run=False, manual=manual, **params(con))
            rec = {"at": now, "by": actor, "classes": out["classes"], "truncated": bool(out.get("truncated")),
                   "error": ""}
        except agent.Error as e:
            rec = {"at": now, "by": actor, "classes": {}, "truncated": False, "error": str(e)[:200]}
        cs = rec["classes"].values()
        total = {k: sum(c.get(k, 0) for c in cs) for k in ("removed", "bytes", "kept_in_use", "failed")}
        bad = failed(rec)
        db.audit(con, actor, "space-clean", ",".join(classes),
                 f"classes={','.join(classes)} dry_run=false manual={str(manual).lower()} removed={total['removed']} "
                 f"bytes={total['bytes']} kept_in_use={total['kept_in_use']} failed={total['failed']}"
                 + (" agent refused" if rec["error"] else ""),
                 result="fail" if bad else "ok",
                 fields={"classes": classes, "dry_run": False, "manual": manual, "truncated": rec["truncated"],
                         "per_class": {k: {n: c.get(n, 0) for n in total} for k, c in rec["classes"].items()}})
        _put(con, LAST, json.dumps(rec))
    finally:
        con.close()
    measure(full=False)
    return rec


def spawn(name: str, fn, background: bool = True) -> bool:
    """Run `fn` as the one background job (a clean takes minutes, a measurement a minute). False
    when another is running."""
    if not _busy.acquire(blocking=False):
        return False
    RUNNING["name"] = name

    def go():
        try:
            fn()
        except Exception as e:      # a worker thread must not die silently with the lock held
            print(f"hmc: space {name} failed: {e}", flush=True)
        finally:
            RUNNING["name"] = None
            _busy.release()
    if background:
        threading.Thread(target=go, daemon=True, name=f"space-{name}").start()
    else:
        go()
    return True


def start_clean(actor: str, classes: list[str], manual: bool, background: bool = True) -> bool:
    return spawn("clean", lambda: run_clean(actor, classes, manual), background)


def start_measure(background: bool = True) -> bool:
    return spawn("measure", lambda: measure(True), background)


def tick(now: float | None = None, background: bool = True) -> None:
    """One pass of the five-minute loop: the scheduled safe cleanup when `space.auto` says it is
    due, else the hourly measurement. The cleanup is marked as run BEFORE it starts, so a failure
    waits for the next slot (and shows as an attention item) instead of retrying every five minutes."""
    now = time.time() if now is None else now
    try:
        con = db.connect(create=False)
    except sqlite3.OperationalError:
        return
    try:
        auto = hmcset.get("space.auto", con)
        ran = job_at(con)
        if auto != "off" and ran is None:
            _put(con, JOB, str(now))
        elif due(auto, ran, now):
            if start_clean("system", list(SAFE), False, background):
                _put(con, JOB, str(now))
        elif now - REPORT["at"] >= MEASURE_EVERY:
            full = now - REPORT["sizes_at"] >= SIZES_EVERY
            spawn("measure", lambda: measure(full, now), background)
    finally:
        con.close()


# --- what the pages and the light read -----------------------------------------------------

def percent(fs: dict) -> int:
    """df's Use%: used over used plus what a normal user can still write."""
    total = fs["used"] + fs["avail"]
    return round(100 * fs["used"] / total) if total else 0


def freeable(data: dict | None) -> int:
    """Bytes the safe image classes would free: what the attention text promises."""
    c = (data or {}).get("candidates") or {}
    return sum((c.get(k) or {}).get("bytes", 0) for k in ("dangling", "old_images"))


def view(con) -> dict:
    """Everything the Space fold and the menu read, from the cache and the database."""
    data = REPORT["data"]
    out = {"measured_at": REPORT["at"] or None, "sizes_at": REPORT["sizes_at"] or None,
           "error": REPORT["error"], "running": RUNNING["name"], "last": last(con), "data": data,
           "next": next_at(hmcset.get("space.auto", con), time.time()),
           "filesystems": [], "stores": [], "apps": [], "volumes": [], "journal": None, "candidates": {}}
    if data:
        out["filesystems"] = [{**f, "percent": percent(f)} for f in data["filesystems"]]
        out["stores"] = data["stores"]
        out["apps"] = sorted(data["apps"], key=lambda a: -(a["bytes"] or 0))
        out["volumes"] = data["volumes"]
        out["journal"] = data["journal"]
        out["candidates"] = data["candidates"]
    return out


def attention_items(con, now: float | None = None) -> list[dict]:
    """A filesystem at or above `space.warn_percent` (clears below it), and a cleanup that could
    not finish (clears when a later one does). Read from the cache: nothing is measured here."""
    from . import attention
    item, fact = attention._item, attention.fact
    out = []
    data = REPORT["data"]
    warn = int(hmcset.get("space.warn_percent", con))
    for fs in (data or {}).get("filesystems", []):
        pct = percent(fs)
        if pct < warn:
            continue
        free = freeable(data)
        # the stores and the journal live on the root filesystem; saying so of another mount
        # (the backups disk) would promise space a cleanup there cannot give
        extra = f", {fmt_bytes(free)} of images can be freed" if fs["mount"] == "/" and free else ""
        out.append(item(f"space:{fs['mount']}", "yellow", f"{fs['mount']} is {pct} % full{extra}.",
                        "/_hmc/system/space", fs["mount"], "Disk filling up", f"It is {pct} % full{extra}.",
                        [fact("Used", f"{pct} %"), fact("Free", fmt_bytes(fs["avail"]))]
                        + ([fact("Can be freed", fmt_bytes(free))] if fs["mount"] == "/" and free else [])))
    rec = last(con)
    if rec and failed(rec):
        why = rec.get("error") or next((c["error"] for c in rec["classes"].values() if c.get("error")),
                                       f"{failed(rec)} could not be removed")
        out.append(item(f"space:clean@{rec['at']}", "yellow", f"The last space cleanup did not finish: {why}.",
                        "/_hmc/system/space", "HMC", "Cleanup failed", f"{why}.",
                        [fact("Failures", failed(rec))]))
    return out
