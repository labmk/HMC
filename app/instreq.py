"""Instance requests (HMC#670, operator: a person may ask for an instance, an admin approves).

A person names an installed HM product, an instance name, a display name and a note. The request
is an Attention item for the admins; its link opens the product's App Store page with the install
form filled from the request. Installing from it marks the request `approved`, and the install
(catalogue.install_one) gives the person `admin` on the new instance and marks it `done`. Refusing
closes it. The person sees their requests and their states on Account.
"""
from __future__ import annotations

import time

from . import catalogue, db, registry

NOTE_MAX = 300
DISPLAY_MAX = 40
OPEN_MAX = 3                    # a person's open requests at once


def products(con) -> list[str]:
    """The HM products a person may ask an instance of: the installed ones."""
    have = {catalogue.product_of(r) for r in registry.all_apps(con)}
    return [p for p in catalogue.NAMES if p in have]


def create(con, handle: str, product: str, name: str, display: str = "", note: str = "") -> tuple[int | None, str | None]:
    """(id, None) or (None, why). Validated like an install, so an approval cannot fail on the name."""
    name, display, note = (name or "").strip().lower(), (display or "").strip(), (note or "").strip()
    if product not in products(con):
        return None, f"{product}: not an installed HM app"
    errors = catalogue.instance_errors(con, product, name)
    if errors:
        return None, errors[0]
    if len(display) > DISPLAY_MAX or len(note) > NOTE_MAX:
        return None, f"display name up to {DISPLAY_MAX} characters, note up to {NOTE_MAX}"
    if con.execute("SELECT 1 FROM instance_requests WHERE name=? AND state IN ('open','approved')",
                   (name,)).fetchone():
        return None, f"{name}: already asked for"
    n = con.execute("SELECT COUNT(*) FROM instance_requests WHERE handle=? AND state='open'", (handle,)).fetchone()[0]
    if n >= OPEN_MAX:
        return None, f"{OPEN_MAX} requests are open already; wait for an answer"
    cur = con.execute("INSERT INTO instance_requests(handle, product, name, display, note, at) VALUES (?,?,?,?,?,?)",
                      (handle, product, name, display, note, int(time.time())))
    db.audit(con, handle, "instance.request", name, f"product={product}")
    return cur.lastrowid, None


def get(con, rid) -> dict | None:
    try:
        r = con.execute("SELECT * FROM instance_requests WHERE id=?", (int(rid),)).fetchone()
    except (TypeError, ValueError):
        return None
    return dict(r) if r else None


def mine(con, handle: str) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT * FROM instance_requests WHERE handle=? ORDER BY id DESC LIMIT 20", (handle,))]


def open_(con) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM instance_requests WHERE state='open' ORDER BY id")]


def decide(con, rid, who: str, state: str, name: str | None = None, display: str | None = None) -> dict | None:
    """approved or refused, from open; the request, or None when it is not open. An approval
    records the name and display the admin installed, which may differ from the asked ones."""
    r = get(con, rid)
    if not r or r["state"] != "open" or state not in ("approved", "refused"):
        return None
    r = {**r, "name": name or r["name"], "display": display if display is not None else r["display"]}
    con.execute("UPDATE instance_requests SET state=?, by=?, decided=?, name=?, display=? WHERE id=?",
                (state, who, int(time.time()), r["name"], r["display"], r["id"]))
    db.audit(con, who, f"instance.{state}", r["name"], f"for {r['handle']}")
    return {**r, "state": state}


def reopen(con, rid) -> None:
    """An approval whose install did not start is open again."""
    con.execute("UPDATE instance_requests SET state='open', by=NULL, decided=NULL WHERE id=? AND state='approved'",
                (int(rid),))


def asker(con, app: str) -> str | None:
    """The person whose approved request an install of `app` fulfils, marking it done."""
    r = con.execute("SELECT id, handle FROM instance_requests WHERE name=? AND state='approved'", (app,)).fetchone()
    if not r:
        return None
    con.execute("UPDATE instance_requests SET state='done' WHERE id=?", (r["id"],))
    return r["handle"]


def attention_items(con) -> list[dict]:
    """One yellow item per open request, for the admins; its link fills the install form."""
    from . import attention
    out = []
    for r in open_(con):
        u = con.execute("SELECT display FROM users WHERE handle=?", (r["handle"],)).fetchone()
        who = (u["display"] if u else "") or r["handle"]
        out.append(attention._item(
            f"instance:{r['id']}", "yellow", f"{who} asks for an instance of {r['product']}: {r['name']}.",
            f"/_hmc/registry/catalogue/{r['product']}?request={r['id']}", who, "Asks for an app",
            r["note"] or f"An instance of {r['product']} named {r['name']}.",
            [attention.fact("App", r["product"]), attention.fact("Name", r["name"])]
            + ([attention.fact("Display name", r["display"])] if r["display"] else [])))
    return out
