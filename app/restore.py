"""Restore HMC from one of its own snapshots, before the first admin (HMC#34, docs/architecture.md;
hmkit blocks/onboarding.md §1c page 4: restore comes before anything writes).

The source is a file `backup.snapshot()` made: one put back into `<data>/backups` (restic restores
`backups/` and `keys/` together), or one uploaded on the page: a fresh host has no zerobyte yet, so
HMC comes first and the apps follow, each with its data (away.py, offsite.restorable).

**Nothing is written until the file passed every check**, and the copy happens under
`SETUP_LOCK`, the lock the first-admin form takes too: the copy replaces the whole database, so
an admin created between the check and the copy would vanish without a word.

**Sealed secrets** (HMC#60, vault.py) open only under the key that sealed them. Given the old
`HMC_SECRETS_KEY`, each is opened with it and sealed again under this host's key; without it they
stay "type it once". The key is an argument, never stored and never logged.
"""
from __future__ import annotations

import base64
import binascii
import sqlite3
import threading
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import accounts, away, backup, config, db, demo, onboard, vault

# Held by every write that can create the first admin, and by the restore (module docstring).
SETUP_LOCK = threading.Lock()
MAX_BYTES = 512 * 1024 * 1024
NEEDS = {"users", "settings", "apps", "refs"}
# Settings that describe the old host. Without them this host's own values hold: an app here answers on
# an address the old `net.local_hosts` does not name, and HMC refused to install every one.
OF_THE_HOST = ("net.local_hosts", "ops.upstream", "hmc.update.last", "space.last", "space.job")


class Refused(ValueError):
    """The file or the request cannot be restored; the message is for the page."""


def folder() -> Path:
    return config.DATA / "backups"


def offered() -> list[dict]:
    """Snapshots in `<data>/backups`, newest first: name, size in bytes, mtime."""
    out = []
    for p in folder().glob(backup.DAILY):
        st = p.stat()
        out.append({"name": p.name, "size": st.st_size, "at": int(st.st_mtime)})
    return sorted(out, key=lambda x: x["name"], reverse=True)


def named(name: str) -> Path:
    """A snapshot by name, only from `backups/` (the name is never a path)."""
    p = folder() / name
    if "/" in name or name not in {x["name"] for x in offered()}:
        raise Refused("No such snapshot in the backups folder.")
    return p


def key_from(raw: str) -> bytes | None:
    """The old secrets key as typed (base64 of 32 bytes, as config reads it), None when empty.
    Its whole line from the environment file is taken too: that line is what people keep."""
    raw = (raw or "").strip().removeprefix("HMC_SECRETS_KEY=").strip()
    if not raw:
        return None
    for decode in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            key = decode(raw + "=" * (-len(raw) % 4))
        except (binascii.Error, ValueError):
            continue
        if len(key) == 32:
            return key
    raise Refused("The secrets key is not base64 of 32 bytes (as in HMC_SECRETS_KEY).")


def check(path: Path) -> dict:
    """What the file holds, or Refused in words. Opened read-only: a refused file is not touched."""
    try:
        if path.stat().st_size > MAX_BYTES:
            raise Refused("The file is larger than any HMC snapshot should be.")
        with open(path, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                raise Refused("This is not an HMC snapshot: not an SQLite file.")
        src = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    except OSError as e:
        raise Refused("The snapshot could not be read.") from e
    try:
        src.row_factory = sqlite3.Row
        if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise Refused("The snapshot is damaged (SQLite integrity check failed).")
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not NEEDS <= tables:
            raise Refused("This SQLite file is not an HMC snapshot (its tables are not HMC's).")
        if src.execute("SELECT 1 FROM settings WHERE key=?", (demo.INSTANCE,)).fetchone():
            raise Refused("This is the snapshot of a demo, and a demo does not become a production HMC: "
                          "its passwords are public.")
        admins = [r[0] for r in src.execute(
            "SELECT handle FROM users WHERE is_admin=1 AND disabled=0 ORDER BY handle")]
        if not admins:
            raise Refused("The snapshot has no enabled administrator, so nobody could sign in.")
        return {"admins": admins,
                "people": src.execute("SELECT count(*) FROM users").fetchone()[0],
                "apps": src.execute("SELECT count(*) FROM apps").fetchone()[0]}
    except sqlite3.DatabaseError as e:
        raise Refused("The snapshot is damaged or not an SQLite database.") from e
    finally:
        src.close()


# Every column that holds a sealed value: (table, column, the name it was sealed under)
SEALED = (("refs", "secret_enc", lambda r: r["id"]),
          ("app_values", "secret_enc", lambda r: f"appval:{r['app']}:{r['key']}"),
          ("app_keys", "blob", lambda r: f"appkey:{r['app']}:{r['what']}"),
          ("reveal", "blob", lambda r: f"reveal:{r['app']}:{r['handle']}"),
          ("job_secrets", "sealed", lambda r: r["name"]),
          ("webos_tvs", "key", lambda r: f"webos:{r['id']}"),
          ("troubleshoot_forge", "token_enc", lambda r: "troubleshoot/forge"))


def _reseal(con, old: bytes | None) -> tuple[int, int]:
    """(opened, sealed) over everything HMC keeps sealed: each value opened with this host's key
    or the old one, and sealed again under this host's key where it is set."""
    opened = total = 0
    there = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, column, ref_of in SEALED:
        if table not in there:      # webos.py makes its own on first use
            continue
        for row in con.execute(f"SELECT rowid AS n, * FROM {table} WHERE {column} IS NOT NULL").fetchall():
            total, ref = total + 1, ref_of(row)
            secret = vault.open_(ref, row[column])
            if secret is None and old:
                try:
                    raw = base64.b64decode(row[column][len(vault.PREFIX):], validate=True)
                    secret = AESGCM(old).decrypt(raw[:12], raw[12:], ref.encode()).decode()
                except (binascii.Error, ValueError, InvalidTag):
                    secret = None
            if secret is None:
                continue
            opened += 1
            if config.SECRETS_KEY:
                con.execute(f"UPDATE {table} SET {column}=? WHERE rowid=?", (vault.seal(ref, secret), row["n"]))
    return opened, total


def untrusted(con) -> list[str]:
    """Apps whose manifest trusts other signing keys than this HMC's (HMC#157). A deployed app
    carries HMC's JWKS in `<PREFIX>_HMC_JWKS`; restic restores `keys/` with `backups/`, but a
    snapshot uploaded on its own comes without `keys/`, HMC makes a new key, and every such app
    answers HMC with 401: snapshots, governance, sign-in through HMC. Named, not repaired: the
    old key is what fixes it, and only the operator's backup has it."""
    import json
    from . import tokens
    kid = tokens.load_signer().kid
    out = []
    for app, m in con.execute("SELECT app, manifest FROM app_ops WHERE manifest IS NOT NULL ORDER BY app"):
        try:
            env = (json.loads(m).get("env") or {})
        except ValueError:
            continue
        for k, v in env.items():
            if not k.endswith("_HMC_JWKS"):
                continue
            try:
                kids = {x.get("kid") for x in json.loads(v).get("keys") or []}
            except (ValueError, AttributeError):
                kids = set()
            if kid not in kids:
                out.append(app)
            break
    return out


def restore(path: Path, old_key: bytes | None, actor_note: str) -> dict:
    """Copy the checked snapshot over the empty database. Refused while an admin exists."""
    info = check(path)
    with SETUP_LOCK:
        con = db.connect()
        try:
            if demo.on(con):
                raise Refused("This HMC is installed as a demo; nothing is restored into one.")
            if accounts.has_admin(con):
                raise Refused("An administrator exists already: restore is offered only before the first one.")
            src = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
            try:
                src.backup(con)
            finally:
                src.close()
        finally:
            con.close()
        db.init()   # a snapshot from an older HMC gets this release's columns
        con = db.connect()
        try:
            onboard.restored(con, "system")
            con.executemany("DELETE FROM settings WHERE key=?", [(k,) for k in OF_THE_HOST])
            opened, sealed = _reseal(con, old_key)
            waiting = away.put_away(con)
            lost = untrusted(con)       # what the App Store cannot install, so kept as it was
            db.audit(con, "system", "restore", path.name,
                     actor_note + (f"; signing key not trusted by {', '.join(lost)}" if lost else ""))
        finally:
            con.close()
        accounts.setup_code_used()
    return {**info, "secrets_opened": opened, "secrets_sealed": sealed, "untrusted": lost,
            "waiting": waiting}
