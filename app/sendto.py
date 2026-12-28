"""Send to (HMC#670 phase 4): a person sends items of one instance to another instance of the
same product, and a person of that instance takes them in.

The sender names items by uri, all of one instance, and the instance to send to. HMC checks each
item through the source's `resolve` as the sender, so nobody sends what they cannot see, and keeps
the uris and labels, not the bytes. The recipients are the target's admins (else everyone granted
on it); each gets an Attention item. The first to accept takes the copies: HMC fetches each item
from the source's `file` route and delivers it to the target as the recipient, under a receipt
that hangs from the source item's, so the source uri stays known. One way, a copy, no live link.
A sender who is a recipient takes the copies at once. Refused, cancelled and accepted sends stay
listed for both sides.
"""
from __future__ import annotations

import json
import time

from . import access, db, instances, registry, routing

MAX = 20                        # items in one send: an accept copies them inside one request
NOTE_MAX = 300
OPEN_MAX = 10                   # a sender's open sends at once
STATES = ("open", "accepted", "refused", "cancelled")


def _label(row) -> str:
    return row["label"] or row["name"] or row["app"]


def targets(con, source: str) -> list[dict]:
    """The other instances of `source`'s product that take uploads: [{app, label}]."""
    product = instances.product_of(con, source)
    return [{"app": r["app"], "label": _label(r)} for r in instances.of_product(con, product)
            if r["app"] != source and r["state"] == "enrolled" and routing.route(r, "ingest")]


def recipients(con, target: str) -> list[str]:
    """Who may take a send in: the target's admins, else everyone granted on it."""
    rows = con.execute("SELECT handle, level FROM access WHERE app=? AND level != 'off' ORDER BY handle",
                       (target,)).fetchall()
    admins = [r["handle"] for r in rows if r["level"] == "admin"]
    return admins or [r["handle"] for r in rows]


def get(con, sid) -> dict | None:
    try:
        r = con.execute("SELECT * FROM sends WHERE id=?", (int(sid),)).fetchone()
    except (TypeError, ValueError):
        return None
    if not r:
        return None
    d = dict(r)
    d["items"] = json.loads(d["items"])
    d["result"] = json.loads(d["result"]) if d["result"] else None
    return d


def visible(con, s: dict, handle: str) -> bool:
    return handle == s["sender"] or handle in recipients(con, s["target"])


def create(con, issue, handle: str, uris: list, to: str, note: str = "") -> tuple[dict | None, str | None]:
    """(send, None) or (None, why). Every uri is checked as the sender before anything is kept."""
    note = (note or "").strip()
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
        return None, "Name the items to send."
    uris = list(dict.fromkeys(uris))
    if len(uris) > MAX:
        return None, f"Up to {MAX} items at once."
    if len(note) > NOTE_MAX:
        return None, f"A note up to {NOTE_MAX} characters."
    found = [routing.URI.match(u) for u in uris]
    if not all(found) or len({m.group(1) for m in found}) != 1:
        return None, "The items must be hm:// items of one app."
    source = registry.get(con, found[0].group(1))
    if not source or not routing.route(source, "file"):
        return None, f"{found[0].group(1)} cannot hand out its items."
    if to not in {t["app"] for t in targets(con, source["app"])}:
        return None, f"{to} is not another instance of {_label(source)} that takes uploads."
    if not recipients(con, to):
        return None, f"Nobody is granted on {to} to take the items in."
    if con.execute("SELECT COUNT(*) FROM sends WHERE sender=? AND state='open'", (handle,)).fetchone()[0] >= OPEN_MAX:
        return None, f"{OPEN_MAX} sends are waiting already."
    items = []
    for u in uris:
        st, b = routing.resolve(con, issue, handle, u)
        if st != 200:
            return None, f"{u}: not found" if st == 404 else f"{u}: {_label(source)} did not answer"
        items.append({"uri": u, "label": b["label"]})
    cur = con.execute("INSERT INTO sends(at, sender, source, target, items, note, state) VALUES (?,?,?,?,?,?,'open')",
                      (int(time.time()), handle, source["app"], to, json.dumps(items), note))
    db.audit(con, handle, "send.create", to, f"from {source['app']}, {len(items)} item(s)")
    s = get(con, cur.lastrowid)
    if handle in recipients(con, to):
        s = accept(con, issue, s["id"], handle) or s
    return s, None


def _source_receipt(con, sender: str, source: str, item: dict, sha: str | None) -> int:
    """The receipt the copy hangs from, as Copy existing writes one: the source item's own, if any."""
    row = con.execute("SELECT id FROM receipts WHERE app=? AND uri=? AND result='added' ORDER BY id DESC",
                      (source, item["uri"])).fetchone()
    if row:
        return row["id"]
    return con.execute("INSERT INTO receipts(at, handle, sha256, app, uri, label, via, result, detail) "
                       "VALUES (?,?,?,?,?,?,'ui','added','Send to')",
                       (int(time.time()), sender, sha, source, item["uri"], item["label"])).lastrowid


def _copy(con, issue, s: dict, source, who: str, item: dict) -> str:
    """One item: copied, pending (the target retries it later), had (the target holds it), gone (the sender can no longer see it),
    skipped (its bytes could not be fetched, or the target does not take this file) or failed."""
    if routing.resolve(con, issue, s["sender"], item["uri"])[0] != 200:
        return "gone"
    picks = [{"app": s["target"], "hint": None}]
    sid = routing._fetch_item(con, issue, {"uri": item["uri"], "handle": who, "sha256": None}, source, picks)
    if not sid:
        return "skipped"
    sha = con.execute("SELECT sha256 FROM ingest_spool WHERE id=?", (sid,)).fetchone()["sha256"]
    try:
        [rid] = routing.send(con, issue, who, sid, picks, via="send",
                             parent=_source_receipt(con, s["sender"], s["source"], item, sha))
    except Exception as exc:
        routing.finish_spool(con, sid)
        db.audit(con, routing.GOVERNOR, "send.copy", item["uri"], type(exc).__name__)
        return "failed"
    row = con.execute("SELECT result, detail FROM receipts WHERE id=?", (rid,)).fetchone()
    if row["result"] == "refused" and (row["detail"] or "").startswith(("HTTP 413", "HTTP 415")):
        return "skipped"
    return {"delivered": "copied", "duplicate": "had", "pending": "pending"}.get(row["result"], "failed")


def accept(con, issue, sid, who: str) -> dict | None:
    """Copy an open send into its target as `who`, a recipient; the send, or None when `who`
    cannot take it or it is not open."""
    s = get(con, sid)
    if not s or s["state"] != "open" or who not in recipients(con, s["target"]):
        return None
    source = registry.get(con, s["source"])
    target = registry.get(con, s["target"])
    if not source or not target or not routing.route(source, "file") or not routing.route(target, "ingest") \
            or access.level(con, s["source"], s["sender"]) == "off":
        tally = {"failed": len(s["items"])}
    else:
        tally = {}
        for item in s["items"]:
            outcome = _copy(con, issue, s, source, who, item)
            tally[outcome] = tally.get(outcome, 0) + 1
    con.execute("UPDATE sends SET state='accepted', by=?, decided=?, result=? WHERE id=?",
                (who, int(time.time()), json.dumps(tally, sort_keys=True), s["id"]))
    db.audit(con, who, "send.accept", s["target"], json.dumps({"send": s["id"], **tally}, sort_keys=True))
    return get(con, s["id"])


def refuse(con, sid, who: str) -> dict | None:
    s = get(con, sid)
    if not s or s["state"] != "open" or who not in recipients(con, s["target"]):
        return None
    con.execute("UPDATE sends SET state='refused', by=?, decided=? WHERE id=?", (who, int(time.time()), s["id"]))
    db.audit(con, who, "send.refuse", s["target"], f"send {s['id']}")
    return get(con, s["id"])


def cancel(con, sid, who: str) -> dict | None:
    s = get(con, sid)
    if not s or s["state"] != "open" or who != s["sender"]:
        return None
    con.execute("UPDATE sends SET state='cancelled', by=?, decided=? WHERE id=?", (who, int(time.time()), s["id"]))
    db.audit(con, who, "send.cancel", s["target"], f"send {s['id']}")
    return get(con, s["id"])


def mine(con, handle: str) -> list[dict]:
    """The person's sends, both ways, newest first."""
    out = []
    for r in con.execute("SELECT id FROM sends ORDER BY id DESC LIMIT 200"):
        s = get(con, r["id"])
        if visible(con, s, handle):
            out.append(s)
        if len(out) >= 30:
            break
    return out


def view(con, s: dict, handle: str) -> dict:
    """A send as the API answers it, with what this person may do with it."""
    names = {r["app"]: _label(r) for r in registry.all_apps(con)}
    can = []
    if s["state"] == "open":
        if handle in recipients(con, s["target"]):
            can += ["accept", "refuse"]
        if handle == s["sender"]:
            can.append("cancel")
    return {"id": str(s["id"]), "sender": s["sender"], "from": s["source"], "from_label": names.get(s["source"], s["source"]),
            "to": s["target"], "to_label": names.get(s["target"], s["target"]), "items": s["items"],
            "note": s["note"], "state": s["state"], "by": s["by"], "result": s["result"], "can": can}


def attention_items(con) -> list[dict]:
    """One yellow item per open send and recipient, shown to that recipient only."""
    from . import attention
    names = {r["app"]: _label(r) for r in registry.all_apps(con)}
    out = []
    for r in con.execute("SELECT id FROM sends WHERE state='open' ORDER BY id"):
        s = get(con, r["id"])
        u = con.execute("SELECT display FROM users WHERE handle=?", (s["sender"],)).fetchone()
        who = (u["display"] if u else "") or s["sender"]
        n = len(s["items"])
        for h in recipients(con, s["target"]):
            if h == s["sender"]:
                continue
            i = attention._item(
                f"send:{s['id']}/{h}", "yellow",
                f"{who} sends {n} item{'s' if n != 1 else ''} from {names.get(s['source'], s['source'])} "
                f"to {names.get(s['target'], s['target'])}.",
                f"/_hmc/send/{s['id']}", who, "Sends you items",
                s["note"] or "Accept to copy them in, or refuse.",
                [attention.fact("From", names.get(s["source"], s["source"])),
                 attention.fact("To", names.get(s["target"], s["target"])), attention.fact("Items", n)])
            i["handle"] = h
            out.append(i)
    return out
