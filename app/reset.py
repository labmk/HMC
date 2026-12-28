"""Reset data (contract 1.20 §15, HMC#296): empty a declared part of an app's data, never
without a snapshot taken just before.

HMC's half: list the scopes with their counts (`GET <reset>`), then on a typed confirm take
the snapshot (`POST <backup>`) and reset against its id (`POST <reset>`). Both calls carry the
PERSON's hm-access token, never the governor's own (`sub: hmc`): a reset is a person's
decision, the app refuses the governor on it, and both audit lines name that person. A failed
snapshot means no reset is sent at all. The app checks the snapshot's freshness itself; HMC
taking it first is what makes the check pass, not what makes the reset safe.

Web only: the phone does not offer it (§15), so there is no JSON route for it."""
import json

from . import db, registry

SNAPSHOT_TIMEOUT = 300      # the same budget ops.snapshot gives a pre-update snapshot


def routes(row) -> tuple[str, str] | None:
    """(reset url, backup url) for an enrolled app that declares both, else None. §15: an app
    that cannot take a snapshot cannot offer a reset, so `admin.reset` alone is not offered."""
    if not row or row["state"] != "enrolled":
        return None
    adm = (json.loads(row["contract"]).get("admin") or {})
    reset, backup = adm.get("reset"), adm.get("backup")
    if not (isinstance(reset, str) and reset and isinstance(backup, str) and backup):
        return None
    return row["upstream"] + reset.lstrip("/"), row["upstream"] + backup.lstrip("/")


def scopes(row, token: str) -> tuple[list[dict] | None, str]:
    """(scopes, error). Read on every view: the counts are shown before the person confirms,
    so they must be the app's current ones (§15), never a cached copy."""
    url = routes(row)
    if not url:
        return None, "the app declares no admin.reset"
    status, body = registry.fetch_json(url[0], token)
    if status in (401, 403):
        return None, "you are not this app's admin"
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("scopes"), list):
        return None, f"the app answered {status or (body or {}).get('error', 'nothing')}"
    good = [s for s in body["scopes"] if isinstance(s, dict) and isinstance(s.get("key"), str)
            and isinstance(s.get("counts"), dict)]
    return good, ""


def run(con, actor: str, row, token: str, scope: str, confirm: str) -> tuple[dict | None, str]:
    """(outcome, error). The outcome is the audit row's fields: scope, snapshot, removed.
    The typed confirm is checked here too, so a mistyped id takes no snapshot either."""
    url = routes(row)
    if not url:
        return None, "the app declares no admin.reset"
    app = row["app"]
    if confirm.strip() != app:
        return None, f"type {app} to confirm"
    if not scope:
        return None, "choose what to reset"
    status, snap = registry.fetch_json(url[1], token, method="POST", body={}, timeout=SNAPSHOT_TIMEOUT)
    if status != 201 or not isinstance(snap, dict) or not isinstance(snap.get("id"), str):
        why = (snap or {}).get("error") if isinstance(snap, dict) else None
        db.audit(con, actor, "app.reset.snapshot", app, f"scope={scope} status={status}",
                 result="fail", fields={"scope": scope, "status": status, "error": why or ""})
        return None, f"the snapshot failed ({why or status}); nothing was reset"
    sid = snap["id"]
    db.audit(con, actor, "app.reset.snapshot", app, f"scope={scope} snapshot={sid}",
             result="ok", fields={"scope": scope, "snapshot": sid})
    status, body = registry.fetch_json(url[0], token, method="POST",
                                       body={"scope": scope, "confirm": app, "snapshot": sid})
    if status != 200 or not isinstance(body, dict):
        why = (body or {}).get("error") if isinstance(body, dict) else None
        db.audit(con, actor, "app.reset", app, f"scope={scope} snapshot={sid} status={status}",
                 result="fail", fields={"scope": scope, "snapshot": sid, "status": status, "error": why or ""})
        return None, f"the app refused the reset ({why or status}); snapshot {sid} was taken"
    removed = body.get("removed") if isinstance(body.get("removed"), dict) else {}
    fields = {"scope": scope, "snapshot": sid, "removed": removed}
    fields["audit"] = db.audit(con, actor, "app.reset", app, f"scope={scope} snapshot={sid} removed="
                               + ",".join(f"{k}:{v}" for k, v in removed.items()), result="ok", fields=fields)
    return fields, ""


def outcome(con, app: str, audit_id: str) -> dict | None:
    """A finished reset, read back from its audit line: the page after the redirect shows what
    the record says, so a reload neither repeats the reset nor loses the snapshot id."""
    if not audit_id.isdigit():
        return None
    r = con.execute("SELECT actor, ts, fields_json FROM audit WHERE id=? AND action='app.reset' "
                    "AND target=? AND result='ok'", (int(audit_id), app)).fetchone()
    if not r:
        return None
    f = json.loads(r["fields_json"] or "{}")
    return {"actor": r["actor"], "at": r["ts"], "scope": f.get("scope", ""),
            "snapshot": f.get("snapshot", ""), "removed": f.get("removed") or {}}
