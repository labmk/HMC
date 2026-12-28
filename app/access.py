"""App access: one level per person per enrolled app, `off` / `user` / `admin`
(docs/architecture.md §A). HMC's row is the only copy and is edited only here (contract 2.0): an app reads
its people from `GET app/state` and the token's `apps` claim, so nothing is sent to it and a level
is applied the moment it is stored (managed-only plan, phase 7).
"""
from __future__ import annotations

import json
import time

from . import db, registry, vault
from .accounts import BACKUP_ADMIN

LEVELS = ("off", "user", "admin")
# HM apps only HMC's administrators may open. ChatOps runs the house (stops apps, restarts the
# host), so a level a member was given there counts for nothing. A catalogue app says so itself
# (`people: admins`); an HM app's document has no such field, so HMC names the product here.
ADMIN_PRODUCTS = frozenset({"hmchatops"})


def people_kind(row) -> str | None:
    """A catalogue app's `people` (S7a D3): `role`, `onoff` or `admins` when it has a People
    column, else None. Only the product's routed app (served at `/<app>/`) has one: a person
    reaches the product there, and a sidecar (Prometheus, MongoDB) is nobody's to open. An
    entry app without a path (Resilio, UniFi on their own hostnames) gets a link tile instead."""
    if row["state"] != "adapter" or not row["base_path"]:
        return None
    kind = json.loads(row["contract"]).get("people")
    return kind if kind in ("role", "onoff", "admins") else None


def options(row) -> tuple[str, ...]:
    """The levels a People column offers. `on` is stored as `user`: the OIDC `groups` claim
    then reads `user`, which an on/off product maps to its one role."""
    kind = people_kind(row) if row["state"] == "adapter" else "role"
    return ("off", "on") if kind in ("onoff", "admins") else LEVELS


def admins_only(row) -> bool:
    """An app only HMC's administrators may open (zerobyte, Files, HMChatOps): nobody else is
    offered a level."""
    if row["state"] == "adapter":
        return people_kind(row) == "admins"
    return (row["product"] or row["app"]) in ADMIN_PRODUCTS


def columns(con) -> list:
    """The People columns: every enrolled app, then catalogue apps with a People column."""
    return registry.enrolled(con) + [r for r in registry.adapters(con) if people_kind(r)]


def _is_admin(con, handle: str) -> bool:
    r = con.execute("SELECT is_admin FROM users WHERE handle=?", (handle,)).fetchone()
    return bool(r and r["is_admin"])


def adapter_level(con, row, handle: str) -> str | None:
    """'admin' or 'user' for a catalogue app when HMC's record grants it, else None. `admins`
    (zerobyte) counts only while the person is an HMC admin: removing the admin removes it."""
    kind = people_kind(row)
    lvl = level(con, row["app"], handle)
    if not kind or lvl == "off" or (kind == "admins" and not _is_admin(con, handle)):
        return None
    return lvl


def _barred(con) -> set:
    """The enrolled apps whose grants count only for an HMC administrator."""
    return {r["app"] for r in registry.enrolled(con) if admins_only(r)}


def rows(con) -> dict:
    barred = _barred(con)
    return {(r["app"], r["handle"]): r for r in con.execute("SELECT * FROM access")
            if r["app"] not in barred or _is_admin(con, r["handle"])}


def level(con, app: str, handle: str) -> str:
    r = con.execute("SELECT level FROM access WHERE app=? AND handle=?", (app, handle)).fetchone()
    if not r or (r["level"] != "off" and app in _barred(con) and not _is_admin(con, handle)):
        return "off"
    return r["level"]


def claim(con, handle: str) -> dict:
    """The token's `apps` claim (contract 1.65 §3): each enrolled app this person may open, with
    the level. An app that pulls reads its own entry instead of keeping accounts."""
    barred = set() if _is_admin(con, handle) else _barred(con)
    return {r["app"]: r["level"] for r in con.execute(
        "SELECT a.app, a.level FROM access a JOIN apps p ON p.app=a.app WHERE a.handle=? "
        "AND a.level IN ('user','admin') AND a.applied=1 AND p.state='enrolled' ORDER BY a.app", (handle,))
        if r["app"] not in barred}


def visible(con, handle: str) -> list:
    """No grant, no app: listed only when the level is user/admin. No call to the app at view time."""
    admin = _is_admin(con, handle)
    full = [r for r in registry.enrolled(con)
            if (admin or not admins_only(r))
            and con.execute("SELECT 1 FROM access WHERE app=? AND handle=? AND level<>'off' "
                            "AND applied=1", (r["app"], handle)).fetchone()]
    # S7a D3: a catalogue app has no state to read, so HMC's record is the grant; `tile: false` keeps
    # a column (Ollama has none anyway) but never a tile.
    cat = [r for r in registry.adapters(con)
           if json.loads(r["contract"]).get("tile", True) and adapter_level(con, r, handle)]
    return sorted(full + cat, key=lambda r: r["app"])


def _store(con, app: str, handle: str, lvl: str, problem: str | None) -> None:
    con.execute("INSERT INTO access(app, handle, level, applied, error, at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(app, handle) DO UPDATE SET level=excluded.level, "
                "applied=excluded.applied, error=excluded.error, at=excluded.at",
                (app, handle, lvl, int(problem is None), problem or "", int(time.time())))


def _fields(app: str, person: str, lvl: str, problem: str | None = None) -> dict:
    """An access event's `fields`: whose level on which app became what. The bare detail
    ("user") read as nothing once out of its row."""
    f = {"app": app, "person": person, "level": lvl, "detail": lvl + (f" failed: {problem}" if problem else "")}
    if problem:
        f["problem"] = problem
    return f


def set_level(con, actor: str, row, handle: str, lvl: str) -> str | None:
    """The People dropdown. HMC's row is the level, applied at once: the app reads it from
    `app/state` and the token's `apps` claim (contract 2.0), and nothing is sent to it."""
    if lvl not in options(row):
        return f"unknown level {lvl!r}"
    person = con.execute("SELECT sign_in FROM users WHERE handle=?", (handle,)).fetchone()
    if lvl != "off" and person and not person["sign_in"]:
        return "this person does not sign in"     # apps see them in `household`, not as a user
    if lvl != "off" and admins_only(row) and not _is_admin(con, handle):
        return f"{row['name']} is for HMC administrators only"
    if row["state"] == "adapter":
        return _set_adapter(con, actor, row, handle, lvl)
    _store(con, row["app"], handle, lvl, None)
    db.audit(con, actor, "access", f"{row['app']}:{handle}", lvl, fields=_fields(row["app"], handle, lvl))
    return None


def _set_adapter(con, actor: str, row, handle: str, lvl: str) -> str | None:
    """A catalogue app (S7a D3): nothing to push. OIDC sign-in reads the level as the `groups`
    claim at the next sign-in, forwardAuth at the next request; a product with its own sign-in
    only gains or loses the tile."""
    lvl = "user" if lvl == "on" else lvl
    _store(con, row["app"], handle, lvl, None)
    db.audit(con, actor, "access", f"{row['app']}:{handle}", lvl, fields=_fields(row["app"], handle, lvl))
    return None


def _reveal_ref(app: str, handle: str) -> str:
    return f"reveal:{app}:{handle}"


def keep_reveal(con, app: str, handle: str, passphrase: str, account: str | None = None,
                note: str | None = None) -> bool:
    """Seal the hmadmin passphrase for `handle`'s next Apps page. False without a secrets key:
    then it is lost, as a passphrase nobody saw must not sit in the database in clear. A
    catalogue app's admin secret (S7a D2) comes with its own `account` and `note`."""
    blob = vault.seal(_reveal_ref(app, handle), passphrase)
    if not blob:
        return False
    con.execute("INSERT OR REPLACE INTO reveal(app, handle, blob, at, account, note) VALUES (?,?,?,?,?,?)",
                (app, handle, blob, int(time.time()), account, note))
    return True


def take_reveals(con, handle: str) -> list[dict]:
    """Every passphrase kept for `handle`, opened and deleted: shown once (onboarding.md §4)."""
    out = []
    for r in con.execute("SELECT r.app, r.blob, r.account, r.note, a.name FROM reveal r "
                         "LEFT JOIN apps a ON a.app=r.app WHERE r.handle=? ORDER BY r.at", (handle,)).fetchall():
        pw = vault.open_(_reveal_ref(r["app"], handle), r["blob"])
        if pw:
            out.append({"app": r["app"], "name": r["name"] or r["app"], "passphrase": pw,
                        "account": r["account"] or BACKUP_ADMIN, "note": r["note"] or ""})
    con.execute("DELETE FROM reveal WHERE handle=?", (handle,))
    return out


def forget(con, app: str) -> None:
    con.execute("DELETE FROM access WHERE app=?", (app,))
