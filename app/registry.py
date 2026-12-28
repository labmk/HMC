"""The registry: enroll, recheck, unenroll, and HMC's calls into an app.

Enrollment is gated by TOOLING, the vendored hmkit `contract-check` and
`mount-check`, never by reading (hmkit governance.md: "a check done by reading
is a check done once"). S2 deploys by hand (docs/architecture.md): HMC gates, records
and prints the trust configuration and the route; the operator lands them in
the `hm` repo. `hmc-agent` takes that over in S6.

States: `pending` passed the gate, waiting for the app to announce
`managed_by: "hmc"`; `enrolled` announces it and is listed to people. Only
`enrolled` apps appear in /_hmc/api/apps.
"""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from . import config, db, settings

APP_NAME = re.compile(r"^[a-z][a-z0-9]{1,23}$")
# Paths under /_hmc/registry/ that are HMC's own pages, not an app's.
# "hmc": HMC's own monitoring row, scrape job and dashboard uid hmc-hmc (part 7)
RESERVED = frozenset({"enroll", "links", "hmc", "catalogue"})   # catalogue: /_hmc/registry/catalogue is the Apps catalogue
GOVERNOR = "hmc"
TOOLS = config.KIT / "tools"


def _run(tool: str, upstream: str, app: str) -> tuple[bool, dict | str]:
    try:
        out = subprocess.run([sys.executable, str(TOOLS / tool), upstream, "--base", f"/{app}", "--json"],
                             capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return False, f"{tool} timed out"
    try:
        report = json.loads(out.stdout)
    except ValueError:
        return False, (out.stdout + out.stderr).strip()[-2000:] or f"{tool} exited {out.returncode}"
    return out.returncode == 0, report


def fetch_json(url: str, token: str | None = None, method: str = "GET", body: dict | None = None,
               timeout: float = 10):
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None
    except (urllib.error.URLError, OSError, ValueError) as e:
        return 0, {"error": str(e)}


def normalise_upstream(url: str) -> str:
    return url.strip().rstrip("/") + "/"


def gate(app: str, upstream: str) -> tuple[bool, dict]:
    """Every check, in order, stopping at the first failure. Returns the report
    that is stored and shown either way."""
    report: dict = {"at": int(time.time())}
    if not APP_NAME.match(app):
        report["error"] = "app name: lowercase letters and digits, 2-24, starting with a letter"
        return False, report
    if app in RESERVED:
        report["error"] = f"{app!r} is one of HMC's own registry paths; the app needs another mount name"
        return False, report
    if not re.match(r"^https?://", upstream):
        report["error"] = "upstream must be an http(s) URL"
        return False, report
    # HMC calls the upstream with admin tokens: plain http only on homesrv's
    # own addresses, where it never leaves the machine (docs/architecture.md §A).
    parts = urlsplit(upstream)
    local = settings.local_hosts()   # read now, not at import: a saved change applies at once
    if parts.scheme == "http" and (parts.hostname or "").lower() not in local:
        report["error"] = (f"http:// is accepted only on this server ({', '.join(sorted(local))}); "
                           "another host must be https://")
        return False, report
    status, doc = fetch_json(upstream + ".well-known/hm-app.json")
    if status != 200 or not isinstance(doc, dict):
        report["error"] = f"no contract at {upstream}.well-known/hm-app.json (HTTP {status})"
        return False, report
    report["contract"] = doc
    if doc.get("app") != app:
        report["error"] = f"the contract names the app {doc.get('app')!r}, not {app!r}"
        return False, report
    if str(doc.get("contract", "")).split(".")[0] != "2":
        report["error"] = f"contract {doc.get('contract')!r}: this HMC governs major 2"
        return False, report
    if doc.get("anonymous") is not False:
        report["error"] = "anonymous access must be off to install (G12)"
        return False, report
    if (doc.get("sso") or {}).get("accepts") != "hm-access/1":
        report["error"] = "the app does not declare sso.accepts hm-access/1"
        return False, report
    for tool in ("contract-check", "mount-check"):
        ok, rep = _run(tool, upstream, app)
        report[tool] = rep
        if not ok:
            report["error"] = f"{tool} failed"
            return False, report
    return True, report


def rename(con: sqlite3.Connection, actor: str, app: str, label: str) -> bool:
    """HMC's name for the app, on the tile and every HMC page. Empty goes back
    to the name the app's contract gives. The app's own title is the app's."""
    row = get(con, app)
    if not row:
        return False
    label = " ".join(label.split())[:40] or None
    name = label or json.loads(row["contract"]).get("name") or app
    con.execute("UPDATE apps SET label=?, name=? WHERE app=?", (label, name, app))
    db.audit(con, actor, "rename", app, name)
    return True


def trust_config(app: str, jwks: dict) -> dict:
    prefix = f"HM{app.upper()}"
    return {f"{prefix}_HMC_JWKS": json.dumps(jwks, separators=(",", ":")),
            f"{prefix}_HMC_AUD": config.ORIGIN,
            f"{prefix}_MANAGED_BY": GOVERNOR,
            f"{prefix}_BASE_PATH": f"/{app}"}


def enroll(con: sqlite3.Connection, actor: str, app: str, upstream: str) -> tuple[bool, dict]:
    upstream = normalise_upstream(upstream)
    if con.execute("SELECT 1 FROM apps WHERE app=?", (app,)).fetchone():
        return False, {"error": f"{app} is already in the registry"}
    ok, report = gate(app, upstream)
    db.audit(con, actor, "enroll-gate", app, "pass" if ok else report.get("error", "fail"),
             result="ok" if ok else "fail")
    if not ok:
        return False, report
    doc = report["contract"]
    state = "enrolled" if doc.get("managed_by") == GOVERNOR else "pending"
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (app, doc.get("name") or app, upstream, doc.get("base_path") or f"/{app}",
                 json.dumps(doc), state, json.dumps(report), int(time.time())))
    db.audit(con, actor, "enroll", app, state)
    return True, report


def add_adapter(con: sqlite3.Connection, actor: str, app: str, name: str, upstream: str,
                base_path: str, descriptor: dict, auth_header: str | None) -> None:
    """A catalogue app (S7a Part D1): state `adapter`, never `enrolled`, so nothing that reads
    a full app's contract sees it; `contract` holds the entry's sign-in, not an hm-app.json."""
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at, "
                "auth_header) VALUES (?,?,?,?,?,?,?,?,?)",
                (app, name, upstream, base_path, json.dumps(descriptor), "adapter",
                 json.dumps({"catalogue": descriptor.get("adapter")}), int(time.time()), auth_header))
    db.audit(con, actor, "adapter", app, descriptor.get("adapter", ""))


def recheck(con: sqlite3.Connection, actor: str, app: str) -> tuple[bool, dict]:
    """The same gate again (R-54: at every update). Failing it takes an
    enrolled app back to `pending`, which drops it from people's app list.
    An adapter has no contract to check: its entry is the reviewed file."""
    row = get(con, app)
    if not row:
        return False, {"error": "not in the registry"}
    if row["state"] == "adapter":
        return True, {}
    ok, report = gate(app, row["upstream"])
    doc = report.get("contract") or json.loads(row["contract"])
    state = "enrolled" if ok and doc.get("managed_by") == GOVERNOR else "pending"
    con.execute("UPDATE apps SET contract=?, gate=?, state=?, name=? WHERE app=?",
                (json.dumps(doc), json.dumps(report), state, row["label"] or doc.get("name") or app, app))
    db.audit(con, actor, "recheck", app, state if ok else report.get("error", "fail"),
             result="ok" if ok else "fail")
    return ok, report


def unenroll(con: sqlite3.Connection, actor: str, app: str) -> bool:
    """HMC forgets the app. Its data and content permissions are the app's and
    are not touched (hmkit governance.md: the invariant)."""
    cur = con.execute("DELETE FROM apps WHERE app=?", (app,))
    from . import appstate
    appstate.forget(con, app)
    if cur.rowcount:
        db.audit(con, actor, "unenroll", app)
    return cur.rowcount == 1


def get(con: sqlite3.Connection, app: str):
    return con.execute("SELECT * FROM apps WHERE app=?", (app,)).fetchone()


def all_apps(con: sqlite3.Connection):
    return con.execute("SELECT * FROM apps ORDER BY app").fetchall()


def enrolled(con: sqlite3.Connection):
    return con.execute("SELECT * FROM apps WHERE state='enrolled' ORDER BY app").fetchall()


def adapters(con: sqlite3.Connection):
    return con.execute("SELECT * FROM apps WHERE state='adapter' ORDER BY app").fetchall()


def listing(row) -> dict:
    doc = json.loads(row["contract"])
    # `product` (HMC#670): the product an instance belongs to, so a client groups a product's instances
    return {"app": row["app"], "name": row["name"], "product": row["product"] or row["app"],
            "version": doc.get("version", ""),
            "base_path": row["base_path"], "icon": doc.get("icon"), "health": doc.get("health"),
            "badge": isinstance(doc.get("badge"), str) and bool(doc["badge"])}   # 1.51, spec §4


