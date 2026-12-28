"""The origin's certificate (HMC#454, docs/architecture.md): what Traefik serves for HMC's
origin, when it expires, and on a self-signed install its renewal.

The host agent reads and renews (`origin.status`, `origin.renew`); renewing also rewrites the
trust bundle the apps' pods mount, so a call from an app to HMC keeps passing its TLS check.
The check runs hourly on the five-minute loop (`backup.loop`), never on a page read, and the
light reads the cached answer. Expiry is watched for every certificate, public or not (operator,
2026-11-15: "monitored same as real ones"); only a self-signed one is HMC's to renew, from a
button or on its own `RENEW_DAYS` before it expires.
"""
from __future__ import annotations

import sqlite3
import time
import urllib.parse

from . import agent, config, db
from . import settings as hmcset

CHECK_EVERY = 3600
WARN_DAYS = 30           # attention turns yellow
RED_DAYS = 7             # ... and red
RENEW_DAYS = 30          # a self-signed certificate renews on its own from here (origin.auto_renew)

# The last origin.status and when; `renewed` is the last renewal's record for the fold.
STATE: dict = {"at": 0.0, "data": None, "error": "", "renewed": None}


def host() -> str:
    """The origin's DNS name, or "" for an IP or `localhost` origin (the agent takes only names)."""
    h = urllib.parse.urlsplit(config.ORIGIN).hostname or ""
    return h if "." in h and not h.replace(".", "").isdigit() else ""


def check(now: float | None = None) -> None:
    """Ask the agent and keep the answer; a failure keeps the previous one and says why."""
    h = host()
    if not h:
        STATE.update(at=time.time() if now is None else now, data=None, error="The origin is not a DNS name.")
        return
    try:
        data = agent.call("hmc", "origin.status", host=h)
    except agent.Error as e:
        STATE["error"] = str(e)[:200]
        return
    STATE.update(at=time.time() if now is None else now, data=data, error="")


def renew(actor: str) -> str:
    """One renewal, audited as `origin-renew`, then a fresh check. Returns the line the page shows.
    Raises agent.Error when the agent refuses (not self-signed, not this name)."""
    try:
        out = agent.call(actor, "origin.renew", host=host())
    finally:
        check()
    con = db.connect()
    try:
        db.audit(con, actor, "origin-renew", host(), f"not_after={out['not_after']} served={str(out['served']).lower()} "
                 f"restarted={','.join(out.get('restarted', []))}",
                 result="ok" if out["served"] else "fail")
        con.commit()
    finally:
        con.close()
    STATE["renewed"] = {"at": int(time.time()), "by": actor, "served": out["served"]}
    apps = ", ".join(out.get("restarted", [])) or "none"
    return (("Renewed; Traefik serves the new certificate." if out["served"]
             else "Renewed, but Traefik still served the old certificate; check again in a minute.")
            + f" Restarted: {apps}.")


def certificate(data: dict | None) -> dict | None:
    """The certificate that counts: the one served, else hmc-install's file."""
    return (data or {}).get("served") or (data or {}).get("own")


def days_left(data: dict | None, now: float | None = None) -> float | None:
    c = certificate(data)
    return None if not c else (c["not_after"] - (time.time() if now is None else now)) / 86400


def due(con, now: float | None = None) -> bool:
    data = STATE["data"]
    left = days_left(data, now)
    return bool(data and data["managed"] and left is not None and left <= RENEW_DAYS
                and hmcset.get("origin.auto_renew", con) == "on")


def tick(now: float | None = None) -> None:
    """One pass of the five-minute loop: the hourly check, then a renewal when one is due. A
    failed renewal is retried at the next check, an hour later, not every five minutes."""
    now = time.time() if now is None else now
    if now - STATE["at"] < CHECK_EVERY:
        return
    check(now)
    try:
        con = db.connect(create=False)
    except sqlite3.OperationalError:
        return
    try:
        if not due(con, now):
            return
    finally:
        con.close()
    try:
        renew("system")
    except agent.Error as e:
        STATE["error"] = f"Automatic renewal failed: {e}"[:200]


def view() -> dict:
    """What the Certificate fold and the API read, from the cache."""
    data = STATE["data"]
    c = certificate(data)
    return {"checked_at": STATE["at"] or None, "error": STATE["error"] or (data or {}).get("error", ""),
            "host": host(), "cert": c, "days_left": days_left(data),
            "public": bool((data or {}).get("served") and data["served"]["public"]),
            "managed": bool(data and data["managed"]), "trust": (data or {}).get("trust"),
            "renewed": STATE["renewed"]}


def attention_items(con, now: float | None = None) -> list[dict]:
    """Expiry within WARN_DAYS (red within RED_DAYS or past it), and a trust bundle that no longer
    holds the self-signed certificate (an app's call to HMC would fail). Read from the cache."""
    from . import attention
    item, fact = attention._item, attention.fact
    data = STATE["data"]
    left = days_left(data, now)
    out = []
    if left is not None and left <= WARN_DAYS:
        c = certificate(data)
        until = time.strftime("%Y-%m-%d", time.localtime(c["not_after"]))
        when = "has expired" if left < 0 else f"expires in {int(left)} days"
        how = (" HMC renews it on its own." if data["managed"] and hmcset.get("origin.auto_renew", con) == "on"
               else " Renew it on System." if data["managed"] else " Its issuer renews it.")
        out.append(item(f"origin:expiry@{c['not_after']}", "red" if left <= RED_DAYS else "yellow",
                        f"The certificate for {host()} {when}.{how}", "/_hmc/system/certificate", host(),
                        "Certificate expiring", f"It {when}.{how}",
                        [fact("Expires", until), fact("Issuer", c["issuer"])]))
    trust = (data or {}).get("trust") or {}
    if data and data["managed"] and trust.get("present") and not trust.get("current"):
        out.append(item("origin:trust", "yellow", "The apps' trust bundle does not hold the current certificate.",
                        "/_hmc/system/certificate", host(), "Apps cannot check HMC's certificate",
                        "Renew the certificate on System; that rewrites the bundle.", []))
    return out
