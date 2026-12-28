"""Widgets (contract 2.22, hmkit spec.md §4 Widgets and §11 `widgets`; HMC#673).

Every card the person's apps offer, and HMC's own, for one surface, so a phone, a Mac desktop or
a TV makes one request per refresh and never learns an app's API. Every app is read at once, as
the person, together with the badges and Grafana's alerts (lastread.py): one that is late sends its
last good cards, at most a day old and marked `stale`, and its answer waits for the next request.

Sensitivity is applied here, never left to a client: `room` shows room cards only (a device
always reads room), `lock` masks a private card to its title and role, `home` shows everything.
An app's `role`, `starts` and `places` (2.29) pass through; HMC's own cards name no role.
"""
from __future__ import annotations

import functools
import time

from . import access, attention, badges, catalogue, db, home, lastread, routing

KEEP = 24 * 3600
SURFACES = ("home", "lock", "room")
SHOWN = {"home": ("room", "personal", "private"), "lock": ("room", "personal", "private"), "room": ("room",)}
SEEN: dict = {}            # (handle, app, language) -> (unix time, [card]): the person's last good read
ALERTS: dict = {}          # ("hmc", "grafana") -> (unix time, [name])
ALERTS_KEEP = 900


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _cards(b) -> list | None:
    """The cards of a §11 body, or None for any other shape: HMC never shows part of one."""
    return b["cards"] if not catalogue._reader().widgets_errors(b) else None


def _fetch(r, token: str, lang: str | None):
    st, b = routing._call("GET", routing.route(r, "widgets"), token, None, None, lastread.CALL,
                          max_reply=1048576, headers={"Accept-Language": lang} if lang else None)
    return _cards(b) if st == 200 else None


def _firing() -> list[str]:
    con = db.connect()
    try:
        return _alerts(con)
    finally:
        con.close()


def _ops(items: list, firing: list[str]) -> dict:
    """hmc.ops: the light of HMC's Attention (health, operations, backups) and Grafana's firing
    alerts when HMC holds Grafana's key. One sentence each, never a secret."""
    found = [i for i in items if not i["ack"]]
    rank = {"red": "bad", "yellow": "warn"}
    rows = [{"text": (i.get("subject") or i["text"])[:80], "level": rank.get(i["severity"], "warn")} for i in found]
    rows += [{"text": a[:80], "level": "bad"} for a in firing]
    level = "bad" if any(r["level"] == "bad" for r in rows) else "warn" if rows else "ok"
    text = "All well" if not rows else f"{len(rows)} waiting" + (f", {len(firing)} alerts firing" if firing else "")
    return {"id": "hmc.ops", "app": None, "title": {"en": "House", "ru": "Дом"}, "template": "status",
            "data": {"level": level, "text": text, "items": rows[:6]}, "sensitivity": "private", "refresh": 900}


def _alerts(con) -> list[str]:
    """Names of Grafana's firing alerts, or [] when Grafana is not HMC's or does not answer."""
    from . import services
    try:
        svc = services.service(con, "monitoring")
        if not svc:
            return []
        b = services._gf(con, svc, "GET", "api/prometheus/grafana/api/v1/alerts", timeout=3) or {}
    except Exception:
        return []
    out = []
    for a in (b.get("data") or {}).get("alerts") or []:
        if str(a.get("state", "")).lower() in ("alerting", "firing"):
            lab = a.get("labels") or {}
            out.append(str((a.get("annotations") or {}).get("summary") or lab.get("alertname") or "alert"))
    return sorted(set(out))


def own(con, issue, handle: str, is_admin: bool, now: float) -> list:
    """HMC's own cards: what waits for the person, and for an admin Attention and the house."""
    alerts = lastread.Reads("alerts", ALERTS, {("hmc", "grafana"): _firing}, now) if is_admin else None
    found = attention.items(con, now) if is_admin else []
    snap = badges.snapshot(con, issue, handle, is_admin, now, found, quick=True)
    out = [{"id": "hmc.badges", "app": None, "title": {"en": "Waiting for you", "ru": "Ждёт вас"},
            "template": "stat", "data": {"value": str(snap["total"])}, "sensitivity": "personal", "refresh": 900}]
    if is_admin:
        n = attention.summary(found)
        out.append({"id": "hmc.attention", "app": None, "title": {"en": "Attention", "ru": "Внимание"},
                    "template": "stat", "data": {"value": str(n["red"] + n["yellow"])},
                    "sensitivity": "personal", "refresh": 900})
        out.append(_ops(found, alerts.results(ALERTS_KEEP)[("hmc", "grafana")][2] or []))
    return out


def _mask(c: dict, surface: str) -> dict:
    if surface == "lock" and c["sensitivity"] == "private":
        return {**{k: v for k, v in c.items() if k not in ("starts", "places")}, "data": {}, "masked": True}
    return c


def snapshot(con, issue, handle: str, is_admin: bool, surface: str = "home", lang: str | None = None,
             now: float | None = None) -> dict:
    """GET widgets for this person on one surface (spec.md §4 Widgets)."""
    now = time.time() if now is None else now
    rows = {r["app"]: r for r in access.visible(con, handle)}
    order = {k: i for i, k in enumerate(home.stored(con, handle)["order"])}
    declared = sorted((r for r in rows.values() if routing.route(r, "widgets")),
                      key=lambda r: (order.get(r["app"], len(order)), r["app"]))
    token, tongue = issue(handle), (lang or "")[:16]
    read = lastread.Reads("widgets", SEEN, {(handle, r["app"], tongue): functools.partial(_fetch, r, token, lang)
                                            for r in declared}, now)
    cards = [] if surface == "room" else own(con, issue, handle, is_admin, now)
    apps = []
    for (_, app, _), (state, at, use) in read.results(KEEP).items():
        apps.append({"app": app, "state": state, "as_of": None if at is None else _iso(at)})
        for c in use or []:
            cards.append({**c, "app": app})
    shown = [_mask(c, surface) for c in cards if c["sensitivity"] in SHOWN[surface]]
    return {"as_of": _iso(now), "surface": surface, "cards": shown, "apps": apps}
