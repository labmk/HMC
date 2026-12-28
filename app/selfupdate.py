"""HMC's own update (S8 Part D, docs/architecture.md): HMC asks the agent, the agent does it.

The agent pulls the tag, pins it by digest in hmc.yaml, restarts HMC and rolls back if the new
one does not answer with its version and a green health in 90 s (agent/hmc_agent.py,
`self_update`). The request that starts it is the last thing the old HMC does; the outcome is
read by the NEXT HMC to start, which is the new one on green and the old one on red. That is
`check_at_start`: it records the outcome once (audit, and an alarm when it was not green) and
keeps the last one for the attention light, which shows a rolled back or failed update red
until a later update succeeds.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

from . import agent, config, db, ops

LAST = "hmc.update.last"
FINAL = ("ok", "rolled_back", "failed")


def tag_key(t: str):
    m = re.fullmatch(r"v(\d+)", t)
    return (1, int(m.group(1)), t) if m else (0, 0, t)


def current_tag() -> str:
    return "v" + config.VERSION.replace(".", "")


def newer(tags: list[str]) -> list[str]:
    """Release tags above the running version, newest first. Anything else (latest, a branch)
    is not offered: an update goes to a number, so its rollback has one to come back from."""
    mine = tag_key(current_tag())
    return [t for t in tags if tag_key(t)[0] == 1 and tag_key(t) > mine]


def last(con) -> dict | None:
    row = con.execute("SELECT value FROM settings WHERE key=?", (LAST,)).fetchone()
    try:
        return json.loads(row["value"]) if row else None
    except ValueError:
        return None


def record(con, st: dict | None) -> bool:
    """Keep a finished update once. True when it was new."""
    if not st or st.get("state") not in FINAL:
        return False
    seen = last(con)
    if seen and seen.get("updated") == st.get("updated"):
        return False
    keep = {k: st.get(k) for k in ("state", "kind", "from", "to", "by", "detail", "updated", "version")}
    # HMC#472: a limits change runs in the same unit; its audit and alarm say so
    what = "limits" if st.get("kind") == "limits" else "update"
    con.execute("INSERT INTO settings(key, value, at, by) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at, by=excluded.by",
                (LAST, json.dumps(keep), int(time.time()), "hmc"))
    db.audit(con, "hmc", f"hmc-{what}-{st['state'].replace('_', '-')}", st.get("to") or "-",
             (st.get("detail") or "")[:200])
    if st["state"] != "ok":
        ops.alarm(f"HMC {what} to {st.get('to')} {st['state'].replace('_', ' ')}: {st.get('detail')}")
    elif st.get("by") == "auto-update":     # autoupdate.py: a green automatic one is told too
        ops.alarm(f"HMC: updated on its own, {(st.get('from') or '').rpartition(':')[2]} to {st.get('to')}.")
    return True


def check_at_start(tries: int = 18, pause: float = 10.0) -> None:
    """The agent restarts itself right after a green update, so it may not answer for a few
    seconds; a host without the agent (tests, a dev run) gives up quietly. The new HMC is also up
    before the agent has judged it (90 s for a green health), so an update still under way is
    asked about again: its outcome is the one to record."""
    for _ in range(tries):
        try:
            st = agent.call("hmc", "hmc_status").get("update")
        except agent.Unreachable:
            time.sleep(pause)
            continue
        except agent.Error:
            return                       # not installed by hmc-install: nothing to report
        if st and st.get("state") not in FINAL:
            time.sleep(pause)
            continue
        con = db.connect()
        try:
            record(con, st)
        finally:
            con.close()
        return


def start_check() -> None:
    if not os.path.exists(agent.SOCK):
        return                           # no agent on this host (tests, a dev run)
    threading.Thread(target=check_at_start, daemon=True, name="hmc-update-check").start()
