"""Host secret reads in HMC's audit trail (HMC#295).

hm's auditd rules log every read of the host's secret files (`/cnfg/pods/.env`, Vaultwarden's
key and config, zerobyte's database) by a logged-in person under the key `hm-secret`. The agent
reads them (`host.secret_reads`, agent/hmc_agent.py) and this module turns each into one audit
event, `host.secret_read`, on the five-minute loop: actor `host:<login name>`, target the file,
`fields` the program, the login uid, the record's time and serial. The viewer filters them
(what = `host.secret_read`) and a read in the last day is a yellow attention item.

The cursor (`host.secret_reads.cursor`, "<epoch>:<serial>") is HMC's: it moves only after the
events are written, so a failed write asks for the same records again rather than losing them.
"""
from __future__ import annotations

import sqlite3
import time

from . import agent, db

CURSOR = "host.secret_reads.cursor"
ACTION = "host.secret_read"
WINDOW = 86400          # the attention item covers the last day
PAGES = 10              # at most this many agent calls a pass; the rest waits five minutes


def _cursor(con) -> str:
    r = con.execute("SELECT value FROM settings WHERE key=?", (CURSOR,)).fetchone()
    return r["value"] if r else ""


def _save(con, value: str) -> None:
    con.execute("INSERT INTO settings(key, value, at, by) VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE "
                "SET value=excluded.value, at=excluded.at, by=excluded.by", (CURSOR, value, int(time.time()), "hmc"))


def store(con, events: list[dict]) -> int:
    for e in events:
        db.audit(con, f"host:{e['user']}", ACTION, e["file"], result="ok" if e["success"] else "fail",
                 kind="user", ts=int(e["at"]),
                 fields={"file": e["file"], "user": e["user"], "auid": e.get("auid"), "comm": e.get("comm"),
                         "serial": e["serial"], "success": e["success"]})
    return len(events)


def collect(con) -> int:
    """Fetch what the agent has after the cursor and write it; how many events were written."""
    n = 0
    for _ in range(PAGES):
        out = agent.call("hmc", "host.secret_reads", after=_cursor(con))
        con.execute("BEGIN")
        try:
            n += store(con, out.get("events") or [])
            if out.get("last"):
                _save(con, out["last"])
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        if not out.get("more"):
            break
    return n


def tick() -> None:
    try:
        con = db.connect(create=False)
    except sqlite3.OperationalError:
        return
    try:
        collect(con)
    except agent.Error as e:
        print(f"hmc: host secret reads not collected: {e}", flush=True)
    finally:
        con.close()


def attention_items(con, now: float | None = None) -> list[dict]:
    """Yellow while a secret was read in the last day. The key carries the newest event, so an
    acknowledged item comes back with the next read."""
    now = time.time() if now is None else now
    rows = con.execute("SELECT id, target, actor FROM audit WHERE action=? AND ts>=? ORDER BY id DESC",
                       (ACTION, int(now - WINDOW))).fetchall()
    if not rows:
        return []
    who = rows[0]["actor"].split(":", 1)[-1]
    text = (f"{rows[0]['target']} was read on the host by {who}" if len(rows) == 1 else
            f"{len(rows)} host secret reads in the last day; the latest {rows[0]['target']} by {who}")
    # HMC#332: the header a client shows (contract 1.27), never parsed out of `text`
    reason = f"Read by {who} in the last day." if len(rows) == 1 else f"{len(rows)} reads in the last day; the latest by {who}."
    return [{"key": f"secret-read:{rows[0]['id']}", "severity": "yellow", "text": text + ".",
             "href": f"/_hmc/audit?what={ACTION}", "subject": rows[0]["target"],
             "status": "Secret read on the host", "reason": reason,
             "facts": [{"label": "Read by", "value": who}, {"label": "Reads in the last day", "value": str(len(rows))}]}]
