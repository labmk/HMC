"""The guided first setup (S8 Part C, docs/architecture.md; hmkit blocks/onboarding.md §1c) and the
last-admin recovery code (solution §19, REQUIREMENTS G15).

**The flow.** Page one is the first admin (`/_hmc/setup`, no session; accounts.py owns it). Its
answer shows the recovery code once and sends the person to sign in. Every later page is an
admin page, one decision each, each with a Skip, each reachable afterwards from General
settings: the host policy passphrase, the household refs, the alarm chat, the AI key; the
last, our apps (catalogue.py), is Operations' deploy afterwards. Where the
flow got to is the `setup.flow` setting: the name of the next page, or `done`. Nothing else
is a gate: an admin who leaves the flow can use HMC, and the launcher sends them back to the
page they left until they finish or skip it.

**The cutover** (onboarding.md §1c, hmtree 2.5.0): an instance that ran before this release has
no `setup.flow`, and "unset" must not read as "not started" or every sign-in on a live HMC
lands on page one. `cutover()` runs once per start, before anything can create an admin, and
writes the marker only when it is missing: `done` where an admin already exists, else `admin`.
The marker is written once and read in one place (`step()`).

**The recovery code** replaces the env lever (HMC_ADMIN_USER/HMC_ADMIN_HASH). 125 random bits
as 25 Crockford base32 characters; HMC keeps only the SHA-256 (a hash of a value that
cannot be guessed needs no salt or stretching). Using it at `/_hmc/recover` re-creates or
re-enables an admin with a new passphrase, ends that account's sessions, and replaces the code.
Wrong codes go through the sign-in throttle under a name no person can have.
"""
from __future__ import annotations

import hashlib
import secrets
import time

from . import accounts, db, demo

# the signed-in pages, in order; declarations last, the web twin of the installer TUI's import
# page (docs/architecture.md)
STEPS = ("policy", "household", "location", "alarm", "ai", "sizing", "apps", "modules", "declarations")
# After a restore (restore.py) only the pages about THIS host are asked: the household, alarm and
# AI answers came back with the snapshot, the agent's passphrase and the deployed apps did not;
# sizing is asked again because the host is new and the restored tier may not fit it.
HOST_STEPS = ("policy", "sizing", "apps")
FLOW = "setup.flow"
RESTORED = "setup.restored"
RECOVERY = "recovery.hash"
RECOVER_THROTTLE = "~recovery"                   # '~' is not a handle character
_B32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"         # Crockford: no I, L, O, U
_READ_AS = str.maketrans({"O": "0", "I": "1", "L": "1"})
WRONG_CODE = "That recovery code does not match."


def _get(con, key: str):
    return con.execute("SELECT value, at FROM settings WHERE key=?", (key,)).fetchone()


def _put(con, actor: str, key: str, value: str) -> None:
    con.execute("INSERT INTO settings(key, value, at, by) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at, by=excluded.by",
                (key, value, int(time.time()), actor))


# --- the flow ----------------------------------------------------------------

def cutover(con) -> None:
    """Once per instance: the marker for an HMC that predates the flow (module docstring)."""
    if _get(con, FLOW) is None:
        _put(con, "system", FLOW, "done" if accounts.has_admin(con) else "admin")


def step(con) -> str:
    """'admin', one of STEPS, or 'done'. A value this release does not know (a later one
    removed a page, say) reads as done: never a page that cannot be drawn."""
    row = _get(con, FLOW)
    value = row["value"] if row else "admin"
    return value if value == "admin" or value in STEPS else "done"


def advance(con, actor: str, from_: str) -> str:
    """Mark `from_` answered or skipped and return the next page. Only moves forward: a page
    submitted twice (two tabs, a back button) does not rewind the flow."""
    order = ("admin",) + (HOST_STEPS if _get(con, RESTORED) else STEPS) + ("done",)
    now = step(con)
    if from_ not in order or now not in order:   # a page a restored flow does not ask
        return now
    if order.index(from_) >= order.index(now):
        _put(con, actor, FLOW, order[order.index(from_) + 1])
        db.audit(con, actor, "setup-step", from_)
    return step(con)


def finish(con, actor: str) -> None:
    _put(con, actor, FLOW, "done")


def restored(con, actor: str) -> None:
    """After a restore: the flow restarts at the host's own pages (HOST_STEPS)."""
    _put(con, actor, RESTORED, "1")
    _put(con, actor, FLOW, HOST_STEPS[0])


# --- the recovery code -----------------------------------------------------------

def _norm(code: str) -> str:
    return "".join(c for c in (code or "").upper().translate(_READ_AS) if c in _B32)


def _hash(code: str) -> str:
    return hashlib.sha256(_norm(code).encode()).hexdigest()


def new_recovery(con, actor: str) -> str:
    """Make, store (hash only) and return a new code. The old one stops working now."""
    raw = "".join(secrets.choice(_B32) for _ in range(25))
    _put(con, actor, RECOVERY, _hash(raw))
    db.audit(con, actor, "recovery-code-new", "hmc")
    return "-".join(raw[i:i + 5] for i in range(0, 25, 5))


def recovery_at(con) -> int | None:
    row = _get(con, RECOVERY)
    return row["at"] if row else None


def recovery_ok(con, code: str) -> bool:
    row = _get(con, RECOVERY)
    return bool(row) and len(_norm(code)) == 25 and secrets.compare_digest(row["value"], _hash(code))


def recover(con, code: str, handle: str, display: str, pw: str, address: str):
    """(new code, None) or (None, problem). Throttled like a sign-in; the code is checked
    before anything else is looked at, so a wrong code learns nothing about handles."""
    wait = accounts.throttled(con, RECOVER_THROTTLE, address)
    if wait:
        return None, f"Too many wrong codes. Try again in {max(1, int(wait + 0.999))} s."
    if not recovery_ok(con, code):
        accounts._fail(con, RECOVER_THROTTLE, address)
        return None, WRONG_CODE
    handle = accounts.norm(handle)
    problem = accounts.handle_problem(handle) or accounts.passphrase_problem(pw)
    if not problem and demo.on(con) and handle != demo.ADMIN:
        problem = demo.FIXED
    if problem:
        return None, problem
    con.execute("DELETE FROM throttle WHERE handle=? AND address=?", (RECOVER_THROTTLE, address))
    stored = accounts.hash_passphrase(pw)
    con.execute(
        "INSERT INTO users(handle, display, pw_hash, is_admin, created) VALUES (?,?,?,1,?) "
        "ON CONFLICT(handle) DO UPDATE SET pw_hash=excluded.pw_hash, is_admin=1, disabled=0, "
        "epoch=epoch+1", (handle, display.strip() or handle, stored, int(time.time())))
    demo.remember(con, handle, stored)
    con.execute("DELETE FROM refresh WHERE handle=?", (handle,))
    db.audit(con, "system", "recover-admin", handle, f"from={address}")
    return new_recovery(con, "system"), None
