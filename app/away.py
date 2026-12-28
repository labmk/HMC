"""Apps a restored HMC knows and this host does not run yet (docs/architecture.md).

A snapshot of HMC lists apps that ran on the old host. Here nothing of them exists: no pod, no
data, no router. Kept as installed they would block their own installation ("already in HMC"), so
`put_away` moves what the old host deployed into `away_apps` and takes the app off the list.
Everything a person decided stays where it is, under the app's name: who may open it, its
settings, its tile. The install then picks the row up: the same instance name and display name,
the operator's own deployment settings, and the data from an opened copy (offsite.restorable).

What belonged to the old host only is dropped: the enrolments in its backup and monitoring
services, whose ids mean nothing in new ones."""
from __future__ import annotations

import json
import time

from . import db, overrides

# Never taken from the old host: which host folders, devices and shared directories an app uses is
# that machine's layout, and a path missing here would refuse the whole deployment.
HOST_KEYS = ("host", "shared")


def _product(app: str, m: dict, product: str | None) -> str | None:
    """The catalogue's product for a deployed app, None when the App Store cannot install it. An
    app installed before instances has no product recorded; its image says which one it is."""
    from . import catalogue           # late: catalogue imports ops, which this module serves
    if product in catalogue.NAMES or app in catalogue.NAMES:
        return product or app
    entry = catalogue.entry_of(app)
    if entry:
        return entry[0]["product"]
    repo = (m.get("image") or "").rpartition(":")[0].rpartition("/")[2]
    return repo if repo in catalogue.NAMES else None


def put_away(con) -> list[str]:
    """After a restore: every app HMC deployed on the old host and can install here."""
    out = []
    for r in con.execute("SELECT o.app, o.manifest, o.baseline, a.product, a.name, a.label FROM app_ops o "
                         "LEFT JOIN apps a ON a.app=o.app WHERE o.manifest IS NOT NULL ORDER BY o.app").fetchall():
        m = json.loads(r["manifest"])
        product = _product(r["app"], m, r["product"])
        if not product:
            continue
        own = overrides.delta(json.loads(r["baseline"]), m) if r["baseline"] else {}
        own = {k: v for k, v in own.items() if k not in HOST_KEYS}
        con.execute("INSERT OR REPLACE INTO away_apps(app, product, name, label, overrides, port, at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (r["app"], product, r["name"] or r["app"], r["label"], json.dumps(own),
                     ((m.get("ports") or [{}])[0]).get("host"), int(time.time())))
        con.execute("DELETE FROM apps WHERE app=?", (r["app"],))
        con.execute("UPDATE app_ops SET manifest=NULL, baseline=NULL, baseline_from=NULL, pending=NULL "
                    "WHERE app=?", (r["app"],))
        out.append(r["app"])
    con.execute("DELETE FROM service_enroll")
    con.execute("DELETE FROM system_backup")
    return out


def rows(con, product: str | None = None) -> list[dict]:
    out = [dict(r) for r in con.execute("SELECT * FROM away_apps ORDER BY app")]
    return [r for r in out if product in (None, r["product"])]


def get(con, app: str) -> dict | None:
    r = con.execute("SELECT * FROM away_apps WHERE app=?", (app,)).fetchone()
    return dict(r) if r else None


def shown(row: dict) -> str | None:
    """The display name the install gives it; None where the app's own name is the right one."""
    return row["label"] or (row["name"] if row["app"] != row["product"] else None)


def back(con, app: str) -> None:
    con.execute("DELETE FROM away_apps WHERE app=?", (app,))


def drop(con, who: str, app: str) -> bool:
    """An administrator does not want it here: what HMC kept for it goes, as at an uninstall."""
    from . import access, appstate, central, keys
    if not get(con, app):
        return False
    back(con, app)
    central.delete_app_holdings(con, app)
    access.forget(con, app)
    keys.forget(con, app)
    appstate.forget(con, app)
    con.execute("DELETE FROM reveal WHERE app=?", (app,))
    con.execute("DELETE FROM app_ops WHERE app=?", (app,))
    db.audit(con, who, "away-drop", app)
    return True


def apply(row: dict, m: dict) -> dict:
    """`m`, a new install's manifest, with the settings the operator had made on the old host. The
    data was written under them: without hmtree's database path it starts on an empty one."""
    own = json.loads(row["overrides"])
    if not own:
        return m
    out = overrides.compose(m, own, m)
    mine = (m.get("ports") or [{}])[0]
    if mine.get("host") and out.get("ports"):       # HMC routes to the port it chose here
        out["ports"] = [{**p, "host": mine["host"]} if p.get("container") == mine.get("container") else p
                        for p in out["ports"]]
    return out


def attention_items(con) -> list[dict]:
    from . import attention
    left = rows(con)
    if not left:
        return []
    names = ", ".join(r["app"] for r in left)
    return [attention._item(
        "away", "yellow", f"Restored, but not running on this host yet: {names}.", "/_hmc/registry/catalogue",
        "Restored apps", "Not installed on this host",
        "HMC was restored from a snapshot. Install each app from the App Store: with the off-host copy "
        "opened, its data comes back before its first start.",
        [attention.fact("Apps", names)])]
