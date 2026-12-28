"""The audit trail as structured events (HMC#76, docs/architecture.md).

Every `db.audit()` call lands here. One event, one schema (`SCHEMA`, version `V`): the row goes
into the `audit` table and the same object, as one JSON line, into
`<HMC_DATA>/audit/audit-YYYY-MM.jsonl` (append-only, 0600). The file is what survives a database
restore and what any log tool can ship; the table is what the viewer and the API filter. Both are
built by `event()` from the stored row, so a line and its row cannot disagree.

`fields` carries key names, fingerprints and statuses only, never a secret value: the callers
already write `fp=` and never the text (security.md rows 38 and 39), and `detail` becomes
`fields.detail` unchanged.

The request (client address, request id) is not passed through every call site: the HTTP
middleware sets `CTX` and every audit in that request reads it. A background job has none.
"""
from __future__ import annotations

import calendar
import contextvars
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone

from . import config

V = 1
SCHEMA = ("v", "id", "ts", "actor", "actor_kind", "action", "target", "result", "op", "args_hash",
          "src", "request_id", "hmc_version", "fields")
KINDS = ("user", "token", "agent", "system")
RESULTS = ("ok", "fail", "denied")
SYSTEM_ACTORS = ("system", "hmc")       # restore, recover-admin, self-update, routing.GOVERNOR

# {"src": address, "request_id": id[, "op": id]}; set per request by web.guard, and for an
# operation's thread by ops.run_in_thread.
CTX: contextvars.ContextVar[dict | None] = contextvars.ContextVar("hmc_audit_ctx", default=None)

COLUMNS = [("actor_kind", "TEXT"), ("result", "TEXT"), ("op", "TEXT"), ("args_hash", "TEXT"),
           ("src", "TEXT"), ("request_id", "TEXT"), ("hmc_version", "TEXT"), ("fields_json", "TEXT")]


def actor_kind(actor: str) -> str:
    if actor.startswith("token:"):
        return "token"
    if actor.startswith("agent:"):      # S9 (HMC#66) names its agents so
        return "agent"
    return "system" if actor in SYSTEM_ACTORS else "user"


def infer_result(action: str, detail: str) -> str:
    """For a call site that does not say: the action names and details HMC has always written
    say `refused`/`failed` in words. A refusal is `denied`, a failure `fail`, the rest `ok`."""
    a, d = action.lower(), (detail or "").lower()
    if "refused" in a or d.startswith(("refused", "denied")) or " refused:" in d:
        return "denied"
    if "fail" in a or d.startswith("fail") or " failed" in d or "failed:" in d:
        return "fail"
    return "ok"


def rfc3339(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def event(row) -> dict:
    """The schema object for a stored row (sqlite3.Row or dict)."""
    r = dict(row)
    try:
        fields = json.loads(r.get("fields_json") or "{}")
    except ValueError:
        fields = {"detail": r.get("fields_json")}
    if not isinstance(fields, dict):
        fields = {"value": fields}
    return {"v": V, "id": r["id"], "ts": rfc3339(r["ts"]), "actor": r["actor"],
            "actor_kind": r.get("actor_kind") or actor_kind(r["actor"]), "action": r["action"],
            "target": r["target"], "result": r.get("result") or infer_result(r["action"], r.get("detail", "")),
            "op": r.get("op"), "args_hash": r.get("args_hash"), "src": r.get("src"),
            "request_id": r.get("request_id"), "hmc_version": r.get("hmc_version"), "fields": fields}


def line(row) -> str:
    return json.dumps(event(row), separators=(",", ":"), ensure_ascii=False, sort_keys=False)


def directory():
    return config.DATA / "audit"


def file_for(ts: int):
    return directory() / time.strftime("audit-%Y-%m.jsonl", time.gmtime(ts))


def append(text: str, ts: int) -> None:
    """One line, O_APPEND, 0600. A full disk must not stop the action it records: the row is in
    the table already, and the journal says the file missed it."""
    try:
        d = directory()
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(file_for(ts), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (text + "\n").encode())
        finally:
            os.close(fd)
    except OSError as e:
        print(f"hmc: audit file not written ({e})", flush=True)


def write(con: sqlite3.Connection, actor: str, action: str, target: str, detail: str = "", *,
          result: str | None = None, op: str | None = None, args_hash: str | None = None,
          fields: dict | None = None, kind: str | None = None, ts: int | None = None) -> int:
    ctx = CTX.get() or {}
    if result is not None and result not in RESULTS:
        raise ValueError(f"audit result {result!r}")
    f = dict(fields or {})
    if detail and "detail" not in f:
        f["detail"] = detail
    row = {"ts": int(time.time()) if ts is None else ts, "actor": actor, "action": action, "target": target, "detail": detail,
           "actor_kind": kind or actor_kind(actor), "result": result or infer_result(action, detail),
           "op": op or ctx.get("op"), "args_hash": args_hash, "src": ctx.get("src"), "request_id": ctx.get("request_id"),
           "hmc_version": config.VERSION, "fields_json": json.dumps(f, separators=(",", ":"), ensure_ascii=False)}
    cols = ", ".join(row)
    cur = con.execute(f"INSERT INTO audit({cols}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    row["id"] = cur.lastrowid
    append(line(row), row["ts"])
    return row["id"]


def backfill(con: sqlite3.Connection) -> int:
    """Rows written before HMC#76 get the schema: `fields={"detail": …}`, kind and result
    inferred. Their op, args_hash, src, request_id and version stay null: nobody recorded them."""
    rows = con.execute("SELECT id, actor, action, detail FROM audit WHERE fields_json IS NULL").fetchall()
    for r in rows:
        con.execute("UPDATE audit SET fields_json=?, actor_kind=?, result=? WHERE id=?",
                    (json.dumps({"detail": r["detail"]} if r["detail"] else {}, ensure_ascii=False),
                     actor_kind(r["actor"]), infer_result(r["action"], r["detail"]), r["id"]))
    return len(rows)


# --- reading -------------------------------------------------------------------------------

_REL = re.compile(r"^(\d{1,6})([mhdw])$")
_UNIT = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


def parse_time(s: str | None, end: bool = False, now: float | None = None) -> int | None:
    """`1d`/`12h`/`30m`/`2w` back from now, epoch seconds, a date (UTC; `end` takes the end of
    that day) or RFC 3339. Empty is None. ValueError names what it could not read."""
    s = (s or "").strip()
    if not s:
        return None
    now = time.time() if now is None else now
    m = _REL.match(s)
    if m:
        return int(now - int(m[1]) * _UNIT[m[2]])
    if s.isdigit():
        return int(s)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        day = calendar.timegm(time.strptime(s, "%Y-%m-%d"))
        return day + 86400 if end else day
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{s!r} is not a time: use 1d, 12h, a date or RFC 3339") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


FILTERS = ("since", "until", "actor", "action", "target", "result")


def _like(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def query(con: sqlite3.Connection, f: dict, before: int | None = None, after: int | None = None,
          limit: int = 100, newest_first: bool = True) -> list:
    """Rows matching the filters. `actor` and `result` match exactly, `action` and `target`
    by prefix (`agent.` is every agent verb, `hmtrip` every hmtrip target). ValueError on a
    time it cannot read or a result that is not one of RESULTS."""
    where, a = [], []
    since, until = parse_time(f.get("since")), parse_time(f.get("until"), end=True)
    if since is not None:
        where.append("ts>=?"), a.append(since)
    if until is not None:
        where.append("ts<?"), a.append(until)
    if f.get("actor"):
        where.append("actor=?"), a.append(f["actor"].strip())
    for col in ("action", "target"):
        if f.get(col):
            where.append(f"{col} LIKE ? ESCAPE '\\'"), a.append(_like(f[col].strip()))
    if f.get("result"):
        if f["result"] not in RESULTS:
            raise ValueError(f"result is one of {', '.join(RESULTS)}")
        where.append("result=?"), a.append(f["result"])
    if before is not None:
        where.append("id<?"), a.append(before)
    if after is not None:
        where.append("id>?"), a.append(after)
    sql = "SELECT * FROM audit" + (" WHERE " + " AND ".join(where) if where else "")
    sql += f" ORDER BY id {'DESC' if newest_first else 'ASC'} LIMIT ?"
    return con.execute(sql, (*a, limit)).fetchall()


# --- retention -------------------------------------------------------------------------------

def _month_start(ts: float, back: int) -> tuple[int, str]:
    """(epoch, "YYYY-MM") of the first day of the month `back` months before ts's (UTC)."""
    t = time.gmtime(ts)
    y, m = divmod(t.tm_year * 12 + t.tm_mon - 1 - back, 12)
    return calendar.timegm((y, m + 1, 1, 0, 0, 0)), f"{y:04d}-{m + 1:02d}"


def prune(con: sqlite3.Connection, now: float | None = None) -> tuple[int, int]:
    """Rows and monthly files older than `audit.retain_months` whole months go. (rows, files).
    A prune that removed something is itself an audit event; one that removed nothing is not
    (it runs every five minutes)."""
    from . import settings
    months = int(settings.get("audit.retain_months", con))
    cut, month = _month_start(time.time() if now is None else now, months)
    rows = con.execute("DELETE FROM audit WHERE ts<?", (cut,)).rowcount
    files = 0
    d = directory()
    if d.is_dir():
        for p in sorted(d.glob("audit-*.jsonl")):
            if re.fullmatch(r"audit-\d{4}-\d{2}\.jsonl", p.name) and p.name[6:13] < month:
                p.unlink()
                files += 1
    if rows or files:
        write(con, "system", "audit.prune", "audit", f"rows={rows} files={files}",
              fields={"rows": rows, "files": files, "retain_months": months, "before": month})
    return rows, files


def tick() -> None:
    from . import db
    if not db.path().exists():
        return
    con = db.connect(create=False)
    try:
        prune(con)
    finally:
        con.close()
