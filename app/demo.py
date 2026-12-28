"""A demo HMC (docs/architecture.md, Demo): one administrator and two people whose password is
public, put back to a kept start state on a schedule.

**What makes one.** The installer's `--demo` sets HMC_DEMO, and the first admin writes INSTANCE
into the settings table. From then on that row decides, never the environment: a demo stays one
without the variable, and a production HMC does not become one with it. No button, call or flag
removes the row, and restore.py refuses a demo's snapshot anywhere: its passwords are public.

**Who does what.** HMC cannot reset itself: the reset replaces its database and its apps. The
host does it (install/hmc-demo-reset, a root timer), and the two talk through files in HMC's data
directory: demo.json from here (the schedule, a request, the admin's own passphrase hash, all of
which outlive a reset), demo-state.json from there."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import secrets
import time
from pathlib import Path

from . import config, db

INSTANCE = "demo.instance"
ADMIN = "admin"
PEOPLE = (("demo1", "Demo 1"), ("demo2", "Demo 2"))
PASSWORD = "demo@hmc"                   # shown on the sign-in page: it protects nothing
FIXED = "the people of a demo are fixed: one administrator, demo1 and demo2"
SCRIPT = Path(__file__).resolve().parent.parent / "install/hmc-demo-reset"


def _script():
    """The host's script as a module, for its schedule: one implementation of when a reset is due."""
    loader = importlib.machinery.SourceFileLoader("hmc_demo_reset", str(SCRIPT))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("hmc_demo_reset", loader))
    loader.exec_module(mod)
    return mod


HOST = _script()
EVERY = HOST.EVERY


def on(con) -> bool:
    if con.execute("SELECT 1 FROM settings WHERE key=?", (INSTANCE,)).fetchone():
        return True
    return os.environ.get("HMC_DEMO") == "1" and not con.execute("SELECT 1 FROM users WHERE is_admin=1").fetchone()


def fixed(con, handle: str) -> bool:
    """demo1 and demo2 of a demo: their password and passkeys stay as they are."""
    return handle in dict(PEOPLE) and on(con)


# --- the two files -------------------------------------------------------------

def _file() -> Path:
    return config.DATA / "demo.json"


def _wish(**kw) -> dict:
    """Merge into demo.json (None removes a key) and return it."""
    doc = {k: v for k, v in {**HOST.read_json(_file()), **kw}.items() if v is not None}
    HOST.write_json(_file(), doc, 0o600)
    return doc


def state() -> dict:
    """What System, Demo and the sign-in page show. `waiting`: the action the host has not taken yet."""
    doc, host = HOST.read_json(_file()), HOST.read_json(config.DATA / "demo-state.json")
    s = HOST.schedule(doc)
    req = doc.get("request") if isinstance(doc.get("request"), dict) else {}
    return {"every": s["every"], "at": s["at"], "kept_at": host.get("kept_at"), "last_reset": host.get("last_reset"),
            "next_reset": int(HOST.next_slot(time.time(), s)) if host.get("kept_at") else None,
            "error": host.get("error") or "",
            "waiting": req.get("action", "") if req.get("id") != host.get("handled") else ""}


def set_schedule(con, actor: str, every, at) -> str | None:
    if isinstance(every, bool) or every not in EVERY:
        return f"every: hours, one of {', '.join(map(str, EVERY))}"
    if not isinstance(at, str) or not HOST.AT.fullmatch(at):
        return "at: a time, HH:MM"
    _wish(every=every, at=at)
    db.audit(con, actor, "demo-schedule", "hmc", f"every {every} h at {at}")
    return None


def ask(con, actor: str, action: str) -> str | None:
    """Hand the host a reset or a keep; its timer takes it within a minute."""
    if action not in HOST.ACTIONS:
        return f"unknown action {action!r}"
    if state()["waiting"]:
        return "the host has not taken the last request yet"
    if action == "keep" and _installing():
        return "an app is being installed or updated; keep the state after it"
    _wish(request={"id": secrets.token_hex(8), "action": action})
    db.audit(con, actor, f"demo-{action}", "hmc")
    return None


def remember(con, handle: str, pw_hash: str) -> None:
    """The administrator's own passphrase outlives a reset (`restore_admin`)."""
    if handle == ADMIN and on(con):
        _wish(admin_hash=pw_hash)


def restore_admin(con) -> None:
    """At start: a reset brought back the passphrase of the kept state."""
    stored = HOST.read_json(_file()).get("admin_hash")
    if on(con) and isinstance(stored, str) and stored.startswith("scrypt$"):
        con.execute("UPDATE users SET pw_hash=?, epoch=epoch+1 WHERE handle=? AND is_admin=1 AND pw_hash<>?",
                    (stored, ADMIN, stored))


# --- setup and the tick ---------------------------------------------------------

def begin(con) -> None:
    """Just before the first admin: this HMC is a demo for good, and its two people exist."""
    from . import accounts, onboard
    onboard._put(con, ADMIN, INSTANCE, "1")
    for handle, display in PEOPLE:
        con.execute("INSERT OR IGNORE INTO users(handle, display, pw_hash, is_admin, passkeys_off, created) "
                    "VALUES (?,?,?,0,1,?)",
                    (handle, display, accounts.hash_passphrase(PASSWORD), int(time.time())))
        db.audit(con, ADMIN, "create-user", handle, "demo")


def timezone() -> str:
    """The host's, as the installer read it; the household gets it at setup. UTC for one the
    household cannot choose: a server image names it Etc/UTC."""
    from . import pages
    name = os.environ.get("HMC_DEMO_TZ", "")
    return name if name in dict(pages._zones()) else "UTC"


def _installing() -> bool:
    from . import catalogue, ops
    return catalogue._running.locked() or bool(ops.running())


def tick() -> None:
    """Every five minutes: each app opened to the three people, the household's timezone for the
    schedule, and the first start state once the setup's apps are in."""
    from . import access, attention, onboard, registry
    con = db.connect()
    try:
        if not onboard._get(con, INSTANCE):
            return
        for row in registry.enrolled(con):
            for handle, lvl in ((ADMIN, "admin"), *((h, "user") for h, _ in PEOPLE)):
                if (lvl == "user" and access.admins_only(row)) or con.execute(
                        "SELECT 1 FROM access WHERE app=? AND handle=?", (row["app"], handle)).fetchone():
                    continue
                access.set_level(con, "hmc", row, handle, lvl if lvl in access.options(row) else "on")
        tz = getattr(attention._household_tz(con), "key", "")
        if tz != HOST.read_json(_file()).get("tz", ""):
            _wish(tz=tz)
        s = state()
        if not s["kept_at"] and not s["waiting"] and not s["error"] and onboard.step(con) == "done" and not _installing():
            ask(con, "hmc", "keep")
    finally:
        con.close()
