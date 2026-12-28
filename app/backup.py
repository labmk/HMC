"""HMC's own WAL-safe snapshot (hmkit non-negotiable: an app takes its own
consistent SQLite copy; restic then copies a file that is not being written).

Once a day, `HMC_DATA/backups/hmc-YYYYMMDD.sqlite` through SQLite's online
backup API, which is consistent under WAL where a file copy of a live database
is not. Seven are kept. The restic schedule `hmc` takes `backups/` and `keys/`,
never the live `hmc.sqlite`.

`loop` is also HMC's only periodic tick: the attention notifications ride on it (HMC#47).
"""
from __future__ import annotations

import asyncio
import sqlite3
import time

from . import config, db

KEEP = 7


def snapshot(now: float | None = None) -> str | None:
    """Today's snapshot, made if missing. Returns its name when one was made."""
    folder = config.DATA / "backups"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = time.strftime("hmc-%Y%m%d.sqlite", time.localtime(now))
    target = folder / name
    if target.exists():
        return None
    tmp = folder / (name + ".part")
    src = db.connect()
    try:
        # Nothing worth keeping before the first admin, and on a host being rebuilt an empty
        # snapshot of today would sort first on the restore page, above the one put back (HMC#34).
        if not src.execute("SELECT 1 FROM users WHERE is_admin=1 AND disabled=0").fetchone():
            return None
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    tmp.chmod(0o600)
    tmp.rename(target)
    for old in sorted(folder.glob(DAILY))[:-KEEP]:
        old.unlink()
    return name


# The daily snapshots only. `hmc-*.sqlite` also matched the hand-made `hmc-pre-v090.sqlite`
# copies, which sort after every date: the pruning counted them against the seven, and the
# attention light took one for the newest snapshot and showed red at 250 h (2026-10-07).
DAILY = "hmc-[0-9]*.sqlite"

# The last attempt's failure (unix time), None after a success: the attention light reads it
# (HMC#47, `backup:hmc`), with the exception's words for the item's reason.
LAST_ERROR: float | None = None
LAST_REASON: str = ""
# HMC's one periodic loop. Five minutes since HMC#47: the attention tick rides on it
# (notifications must go out with no admin present); snapshot() is once a day regardless.
INTERVAL = 300


async def loop(also=()) -> None:
    global LAST_ERROR, LAST_REASON
    while True:
        try:
            made = await asyncio.to_thread(snapshot)
            LAST_ERROR = None
            if made:
                print(f"hmc: snapshot {made}", flush=True)
        except Exception as e:          # never take the process down for a backup
            LAST_ERROR, LAST_REASON = time.time(), " ".join(str(e).split())[:200]
            print(f"hmc: snapshot failed: {e}", flush=True)
        for job in also:
            try:
                await asyncio.to_thread(job)
            except Exception as e:      # nor for anything else that rides on the loop
                print(f"hmc: {getattr(job, '__name__', 'tick')} failed: {e}", flush=True)
        await asyncio.sleep(INTERVAL)
