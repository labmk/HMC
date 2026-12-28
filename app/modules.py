"""Modules (hm#325 step 3, docs/architecture.md D, E): backup, monitoring and updates, on demand.

A module is a set of catalogue products and the folds that drive them. The setting `modules`
(settings.py) lists the ones on. On: its products are installed if HMC runs none of their apps,
and its folds show. Off: its folds are hidden and nothing is removed; an app's data goes only by
its own Remove, and a job already scheduled still runs.

Every write of the setting comes through `save`, so the setup page, the setup API, System, the
settings config and declarations apply all install the same way.
"""
from __future__ import annotations

import threading
import time

from . import catalogue, db, onboard, settings

# (name, title, what it is, products in install order). mktxp and unpoller are not here: they
# need a MikroTik router or a UniFi controller, so they stay a manual install. Nor is
# smartctl-exporter: its entry names this host's disks (/dev/sda, /dev/nvme0), and on another host
# the module's install failed on the missing devices (Part D VM pair, 2026-11-08); a host installs
# it with its own `host.devices`. `updates` installs nothing: it is HMC's own release watch
# (updates.py, Part E).
MODULES = (
    ("backup", "Backup", "Restic backups of every app's data, with off-site copies.", ("zerobyte",)),
    ("monitoring", "Monitoring", "Grafana dashboards and alerts, with host and container metrics.",
     ("grafana", "node-exporter", "podman-exporter")),
    ("updates", "Updates", "Each app's newest release and one Alarm per release.",
     ()),
)
NAMES = tuple(m[0] for m in MODULES)

# The modules a host has been offered, as a raw settings row (selfupdate.LAST's way: not a
# setting, so neither the settings page nor the declarations export carries it). A module added
# later is new to a host that saved its choice before it existed: homesrv saved backup,monitoring
# under 2.35.0, and `updates` starting off would hide the app updates 2.35.0 showed. Absent, the
# row reads as 2.35.0's pair: a host older than that saved nothing and gets every module anyway.
OFFERED = "modules.offered"
FIRST = ("backup", "monitoring")


def on(con=None) -> set[str]:
    return {n for n in settings.get("modules", con).split(",") if n}


def installs(prods) -> str:
    return f"Installs {', '.join(prods)}." if prods else "Installs nothing."


def offered(con) -> set[str]:
    row = con.execute("SELECT value FROM settings WHERE key=?", (OFFERED,)).fetchone()
    return set(row["value"].split(",")) - {""} if row else set(FIRST)


def _mark_offered(con) -> None:
    con.execute("INSERT INTO settings(key, value, at, by) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at, by=excluded.by",
                (OFFERED, ",".join(NAMES), int(time.time()), "hmc"))


def migrate(con) -> None:
    """At startup: a host set up before modules existed gets every module, and one that saved its
    choice before a module existed gets that module, so an upgrade hides nothing it showed.
    Nothing is installed: what it runs is what its operator chose. A fresh host (setup not done)
    is left to the setup's Modules page. Audited as actor `hmc`."""
    if onboard.step(con) != "done":
        return
    if settings.source("modules", con)[1] == "default":
        settings.put(con, "hmc", "modules", ",".join(NAMES))
    else:
        new = [n for n in NAMES if n not in offered(con) and n not in on(con)]
        if new:
            settings.put(con, "hmc", "modules", ",".join(n for n in NAMES if n in on(con) or n in new))
    if offered(con) != set(NAMES):
        _mark_offered(con)


def missing(con, name: str) -> list[str]:
    """The module's products HMC runs none of the apps of."""
    here = catalogue.taken(con)
    found = catalogue.entries()
    prods = next(m[3] for m in MODULES if m[0] == name)
    return [p for p in prods if p in found
            and not any(a["name"] in here for a in found[p]["apps"])]


def _install(products: list[str], who: str) -> None:
    def body():
        for p in products:
            catalogue.install_waiting(p, who)
    threading.Thread(target=body, name="modules-install", daemon=True).start()


def save(con, who: str, value: str) -> list[str]:
    """Write the setting (checked by settings.check) and start the install of what a module
    turned on is missing. Returns those products; an unchanged value writes nothing."""
    value = settings.check("modules", value)
    before = on(con)
    _mark_offered(con)      # whoever saves has seen every module
    # An unchanged value writes nothing, except over the default: "none" chosen on a fresh host's
    # setup page wrote nothing, and the next start's migrate read it as a host from before modules
    if value == settings.get("modules", con) and settings.source("modules", con)[1] != "default":
        return []
    settings.put(con, who, "modules", value)
    if "updates" in on(con) - before:
        from . import attention     # late: attention reads this module
        attention.UPDATES["at"] = 0.0   # the next tick looks, not one UPDATES_EVERY later
    todo = [p for n in NAMES if n in on(con) - before for p in missing(con, n)]
    if todo:
        db.audit(con, who, "modules-install", ",".join(todo), "")
        _install(todo, who)
    return todo
