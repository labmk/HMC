"""Automatic updates (docs/architecture.md).

Every app HMC deploys, and HMC itself, takes a release on its own inside the update window
(`updates.window`, local time) unless it is opted out (`updates.off`, System > Operations >
Updates). Only what the updates module calls `update` (a minor or patch within the running
major, or any step of a catalogue entry with `latest`, updates.decide) goes on its own; a `hold`
(a major, a 0.x minor) still waits for a person to read its notes, and `floating` names no version to go to.

**A failed automatic update is rolled back automatically**, both ways it can fail:

- not running by the deadline: ops' own rollback, as a manual update has (§15);
- running but unhealthy: rolled back here too. A manual update only alarms, because the new image
  may have migrated data; for an automatic one nobody is there to decide, and the operator chose
  the old image back (2026-12-09). The snapshot taken first stays offered on the app's
  Operations fold, so data a migration changed can still be put back by hand.

Each outcome, green or not, goes to the alarm chat (ops.alarm). A release that failed is not
tried again in the window or after it (`TRIED`); a newer one is. HMC goes last, through the
agent's self_update (which rolls back on its own), and only when no other operation runs: the
restart interrupts every one (ops.running). Its outcome is told by the next HMC to start
(selfupdate.record).
"""
from __future__ import annotations

import json
import threading
import time

from . import agent, attention, db, modules, ops, selfupdate, settings, updates

BY = "auto-update"
TRIED = "updates.auto.tried"        # {app: tag} the last automatic try that did not end green
_run = threading.Lock()


def off(con) -> set[str]:
    return set(filter(None, settings.get("updates.off", con).split(",")))


def apps(con) -> list[tuple[str, str, bool]]:
    """(app, name, hm) for every app HMC deploys, the toggles' list: HMC and the HM apps first,
    then the catalogue's products, which other makers release."""
    from . import catalogue, registry
    names = {r["app"]: dict(r).get("label") or dict(r).get("name") or r["app"] for r in registry.all_apps(con)}
    rows = con.execute("SELECT app FROM app_ops WHERE manifest IS NOT NULL AND app != 'hmc' ORDER BY app")
    out = [(r["app"], names.get(r["app"], r["app"]), catalogue.entry_of(r["app"]) is None) for r in rows]
    return [("hmc", "HMC", True)] + [a for a in out if a[2]] + [a for a in out if not a[2]]


def values(con) -> dict:
    """The form's values: the window, then one switch per app (true = it updates on its own)."""
    skip = off(con)
    return {"window": settings.get("updates.window", con), **{a: a not in skip for a, *_ in apps(con)}}


def save(con, actor: str, body: dict) -> None:
    """{window?, <app>: bool...}; an app left out keeps its switch. ValueError names a bad value."""
    known = {a for a, *_ in apps(con)}
    bad = sorted(k for k in body if k != "window" and (k not in known or not isinstance(body[k], bool)))
    if bad:
        raise ValueError(f"window, or an app's true or false; not {', '.join(bad)}")
    window = settings.check("updates.window", str(body.get("window", settings.get("updates.window", con))))
    skip = (off(con) | {a for a, v in body.items() if v is False}) - {a for a, v in body.items() if v is True}
    value = settings.check("updates.off", ",".join(skip))
    for key, v in (("updates.window", window), ("updates.off", value)):
        if v != settings.get(key, con):
            settings.put(con, actor, key, v)


def tried(con) -> dict:
    row = con.execute("SELECT value FROM settings WHERE key=?", (TRIED,)).fetchone()
    try:
        return json.loads(row["value"]) if row else {}
    except ValueError:
        return {}


def _keep_tried(con, app: str, tag: str | None) -> None:
    t = tried(con)
    if tag:
        t[app] = tag
    else:
        t.pop(app, None)
    con.execute("INSERT INTO settings(key, value, at, by) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at, by=excluded.by",
                (TRIED, json.dumps(t, sort_keys=True), int(time.time()), BY))


def _running_tag(con, app: str) -> str:
    m = ops.settings(con, app)["manifest"] or {}
    return (m.get("image") or "").rpartition(":")[2]


def due(con, plan: dict) -> list[tuple[str, str, str]]:
    """(app, tag, how) to take now: an `update` row, not opted out, not the tag that failed last,
    and newer than the one running: the plan is up to UPDATES_EVERY old, so after an update by
    hand its newest can be the running version, or an older one."""
    skip, failed = off(con), tried(con)
    out = []
    for app, r in sorted(plan.items()):
        if r.get("decision") != "update" or r.get("stale") or app in skip or not r.get("newest"):
            continue
        if failed.get(app) == r["newest"] or not updates.newer(_running_tag(con, app), [r["newest"]]):
            continue
        out.append((app, r["newest"], r.get("how") or "update"))
    return out


def hmc_due(con) -> str | None:
    """HMC's tag to take now, by the same rule as an app's."""
    if "hmc" in off(con) or not attention.UPDATES.get("hmc_read"):
        return None
    got = updates.decide(selfupdate.current_tag(), attention.UPDATES.get("hmc") or [])
    if got["decision"] != "update":
        return None
    last = selfupdate.last(con) or {}
    if last.get("to") == got["newest"] and last.get("state") != "ok":
        return None                 # that one failed once already
    return got["newest"]


def one(app: str, tag: str, how: str, issue, jwks) -> tuple[str, str]:
    """Update one app and roll it back if it is not green. (state, detail) of the outcome."""
    try:
        op = ops.begin(app, how, BY)
    except ops.Busy as e:
        return "busy", str(e)
    try:
        if how == "refresh":
            ops.refresh(app, tag, BY, issue, jwks(), {}, op=op)
        else:
            ops.update(app, tag, BY, issue, op=op)
    except Exception as e:          # the row must not stay `running`
        ops._set(op, "failed", f"internal error: {e}")
    finally:
        ops._release(app)
    con = db.connect()
    try:
        row = con.execute("SELECT state, detail FROM ops WHERE id=?", (op,)).fetchone()
    finally:
        con.close()
    state, detail = row["state"], row["detail"] or ""
    if state != "unhealthy":
        return state, detail
    try:
        back = ops.begin(app, "rollback", BY)
    except ops.Busy as e:
        return "unhealthy", f"{detail}; not rolled back: {e}"
    try:
        ops.rollback(app, BY, op=back, note=f"automatic update to {tag} unhealthy, rolled back")
    except Exception as e:
        ops._set(back, "failed", f"internal error: {e}")
    finally:
        ops._release(app)
    con = db.connect()
    try:
        r = con.execute("SELECT state, detail FROM ops WHERE id=?", (back,)).fetchone()
    finally:
        con.close()
    return ("rolled_back" if r["state"] == "ok" else "failed"), f"{detail}; rollback: {r['detail']}"


def run(items: list, hmc_tag: str | None, issue, jwks, names: dict | None = None,
        products: dict | None = None) -> None:
    """The window's batch: one app after another, then HMC. A product's instances go together,
    the product's own name first as the canary (HMC#670): once one of them does not end green,
    the rest of that product wait for a person."""
    names, products = names or {}, products or {}
    held: set[str] = set()
    for app, tag, how in sorted(items, key=lambda i: (products.get(i[0], i[0]),
                                                      i[0] != products.get(i[0], i[0]), i[0])):
        product = products.get(app, app)
        if product in held:
            ops.alarm(f"HMC: {names.get(app, app)} not updated to {tag}: another instance of {product} failed it.")
            continue
        con = db.connect()
        try:
            was = _running_tag(con, app)
        finally:
            con.close()
        state, detail = one(app, tag, how, issue, jwks)
        if state == "busy":
            continue                # another operation runs: the next tick looks again
        con = db.connect()
        try:
            _keep_tried(con, app, None if state == "ok" else tag)
            con.commit()
        finally:
            con.close()
        name = names.get(app, app)
        if state != "ok":
            held.add(product)
        if state == "ok":
            ops.alarm(f"HMC: {name} updated on its own, {was} to {tag}.")
        else:
            ops.alarm(f"HMC: {name}'s automatic update {was} to {tag} {state.replace('_', ' ')}: {detail[:300]}")
    if hmc_tag and not ops.running():
        try:
            agent.call(BY, "hmc_update", tag=hmc_tag, by=BY)
        except agent.Error as e:
            ops.alarm(f"HMC: its automatic update to {hmc_tag} did not start: {e}")


def tick(issue, jwks, now: float | None = None, background: bool = True) -> list:
    """Inside the window, start the batch (in a thread: an update takes minutes and the loop
    has other work). Returns what it started, for the tests."""
    if not settings.inside(settings.get("updates.window"), now):
        return []
    if not _run.acquire(blocking=False):
        return []                   # the previous batch still runs
    try:
        con = db.connect(create=False)
    except Exception:
        _run.release()
        return []
    try:
        if "updates" not in modules.on(con):
            _run.release()
            return []
        items, hmc_tag = due(con, attention.UPDATES["plan"]), hmc_due(con)
        from . import registry
        rows = registry.all_apps(con)
        names = {r["app"]: dict(r).get("label") or dict(r).get("name") or r["app"] for r in rows}
        products = {r["app"]: dict(r).get("product") or r["app"] for r in rows}
    finally:
        con.close()
    if not items and not hmc_tag:
        _run.release()
        return []

    def body():
        try:
            run(items, hmc_tag, issue, jwks, names, products)
        finally:
            _run.release()
    if background:
        threading.Thread(target=body, name="hmc-auto-update", daemon=True).start()
    else:
        body()
    return items + ([("hmc", hmc_tag, "self")] if hmc_tag else [])
