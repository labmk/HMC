"""Scoped API tokens for machine callers (docs/architecture.md, C1).

A token is `hmc_` + 32 random bytes, base64url: shown once, at creation, and
stored as sha256 only (the same `accounts._h` as a refresh token). It is
accepted on `/_hmc/api/ops/*` and `/_hmc/api/audit` (scope `audit.read`) and nowhere else, and a person's session is not
accepted there: a key that can restart pods must not also be a login, and a
login must not be a key. Failures are counted in `throttle` under the token's
prefix and the caller's address, like a wrong passphrase.
"""
from __future__ import annotations

import re
import secrets
import sqlite3
import time

from . import accounts, db

# apps.install (S7a Part D1): deploying a new product is more than updating one HMC runs.
# apps.remove (S7a Part F): uninstall stops a service and forgets it; apps.update does not imply it.
# audit.read (HMC#76): GET /_hmc/api/audit, the trail as JSONL; it opens nothing under /ops/.
# host.read, host.power (docs/architecture.md Part A): GET /_hmc/api/ops/host, and its reboot,
# shutdown, restart_hmc and cancel; what hmctl did as root on the host itself.
# readings (contract 2.32): an app's waiting documents, their content included, for an agent that reads
# them in place of a model. It opens nothing else, and no other scope opens it.
# agents (docs/operations.md): list, start and stop agent sessions on the host. Its own scope:
# a session is a root coding agent, more than any app operation.
SCOPES = ("apps.read", "apps.update", "apps.restart", "apps.install", "apps.remove", "audit.read",
          "host.read", "host.power", "agents", "readings")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
PREFIX = "hmc_"


def throttle_key(token: str) -> str:
    """What failures are counted under. Lower case because `throttled` folds
    case; only the first 12 characters, so a long junk header cannot fill the table."""
    return "tok:" + token[:12].lower()


def create(con: sqlite3.Connection, actor: str, name: str, scopes: list[str]) -> str:
    """The token text, once. ValueError says why a request is refused."""
    name = (name or "").strip()
    if not NAME.match(name):
        raise ValueError("Name: letters, digits, dot, dash or underscore, up to 40.")
    bad = [s for s in scopes if s not in SCOPES]
    if bad:
        raise ValueError(f"Unknown scope: {bad[0]}")
    if not scopes:
        raise ValueError("Pick at least one scope.")
    if con.execute("SELECT 1 FROM api_tokens WHERE name=?", (name,)).fetchone():
        raise ValueError(f"A token named {name} exists (revoked ones keep their name).")
    token = PREFIX + secrets.token_urlsafe(32)
    ordered = " ".join(s for s in SCOPES if s in scopes)
    con.execute("INSERT INTO api_tokens(name, hash, scopes, created_by, created_at) VALUES (?,?,?,?,?)",
                (name, accounts._h(token), ordered, actor, int(time.time())))
    db.audit(con, actor, "api_token.create", name, ordered)
    return token


def listing(con: sqlite3.Connection) -> list:
    return con.execute("SELECT * FROM api_tokens ORDER BY id").fetchall()


def edit_scopes(con: sqlite3.Connection, actor: str, token_id: int, scopes: list[str]) -> bool:
    """Change an active token's scopes in place: the text the caller holds keeps working, so a
    widened hmctl needs no new token on the host. False for an unknown or revoked token;
    ValueError for a refused set, as in `create`."""
    bad = [s for s in scopes if s not in SCOPES]
    if bad:
        raise ValueError(f"Unknown scope: {bad[0]}")
    if not scopes:
        raise ValueError("Pick at least one scope, or revoke the token.")
    row = con.execute("SELECT name, scopes FROM api_tokens WHERE id=? AND revoked_at IS NULL",
                      (token_id,)).fetchone()
    if not row:
        return False
    ordered = " ".join(s for s in SCOPES if s in scopes)
    if ordered != row["scopes"]:
        con.execute("UPDATE api_tokens SET scopes=? WHERE id=?", (ordered, token_id))
        db.audit(con, actor, "api_token.scopes", row["name"], f"{row['scopes']} -> {ordered}")
    return True


def revoke(con: sqlite3.Connection, actor: str, token_id: int) -> bool:
    row = con.execute("SELECT name FROM api_tokens WHERE id=? AND revoked_at IS NULL", (token_id,)).fetchone()
    if not row:
        return False
    con.execute("UPDATE api_tokens SET revoked_at=? WHERE id=?", (int(time.time()), token_id))
    db.audit(con, actor, "api_token.revoke", row["name"])
    return True


def check(con: sqlite3.Connection, token: str | None, scope: str | None, address: str):
    """(row, status, error). status 0 = accepted. 401 unknown/revoked/not a
    token, 403 a real token without the scope, 429 throttled. A missing header
    is a 401 that is not counted: there is nothing to count it under. Scope
    None accepts any active token (the MCP endpoint, which checks per tool)."""
    if not token:
        return None, 401, "unauthenticated"
    key = throttle_key(token)
    if accounts.throttled(con, key, address) > 0:
        return None, 429, "too many failed attempts"
    row = con.execute("SELECT * FROM api_tokens WHERE hash=?", (accounts._h(token),)).fetchone() \
        if token.startswith(PREFIX) else None
    if not row or row["revoked_at"] is not None:
        accounts._fail(con, key, address)
        return None, 401, "unauthenticated"
    if scope is not None and scope not in row["scopes"].split():
        accounts._fail(con, key, address)
        return None, 403, f"token lacks scope {scope}"
    con.execute("DELETE FROM throttle WHERE handle=? AND address=?", (key, address))
    con.execute("UPDATE api_tokens SET last_used_at=? WHERE id=?", (int(time.time()), row["id"]))
    return row, 0, ""
