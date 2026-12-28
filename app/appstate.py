"""App state (contract 2.0, hmkit spec.md §4 App state; docs/architecture.md 2 and 7).

Every enrolled app **pulls**: HMC is the one store of its values and people, and the app reads
them with its app key from `GET /_hmc/api/app/state`, holding the request open (`wait`) so a
change reaches it at once. Nothing is pushed into an app, and the app has no admin routes for HMC
to call: the Settings page reads and writes these rows directly (`registry/{app}/settings/schema`
and `.../config` in web.py), and People's level is HMC's `access` row.

**The app key** (`hma_` + 43 base64url) is minted at every install and Update and reaches the
pod through the agent's `<app>-hmc` secret (agent `resources.hmc_key`). HMC keeps its SHA-256
only. The key before stays valid until the new one is first used, because the pod that holds it
keeps serving while the Update starts the new one.

**Secrets** are sealed (vault.py) under `appval:<app>:<key>`. Without `HMC_SECRETS_KEY` a secret
is refused, not dropped: an app that pulls has no other copy (D5).
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time

from . import access, config, db, profile, vault

KEY_PREFIX = "hma_"
WAIT_MAX = 55
TYPES = {"string": str, "url": str, "enum": str, "secret": str, "bool": bool, "int": int,
         "purpose": dict, "location": dict, "costs": dict}

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS app_api_keys (
        app       TEXT PRIMARY KEY,
        hash      TEXT NOT NULL,
        prev_hash TEXT,
        at        INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS app_values (
        app        TEXT NOT NULL,
        key        TEXT NOT NULL,
        value_json TEXT,
        secret_enc TEXT,
        set_by     TEXT NOT NULL,
        set_at     INTEGER NOT NULL,
        PRIMARY KEY (app, key))""",
]


def init(con) -> None:
    for stmt in SCHEMA:
        con.execute(stmt)
    # A level is HMC's row and applied at once (contract 2.0); one left unapplied by a push that
    # failed under 1.x would otherwise hide the app from its person for good.
    con.execute("UPDATE access SET applied=1, error='' WHERE applied=0 AND level<>'off' AND app IN "
                "(SELECT app FROM apps WHERE state='enrolled')")


# ------------------------------------------------------------ who pulls
# What the gateway calls for an app (aigate._call): every generative purpose, on any of these.
GATEWAY_BACKENDS = ["ollama", "openai", "anthropic", "gemini"]


def declared(doc) -> list[dict] | None:
    """The document's `settings`, or None for a document that declares none. A generative purpose
    of an app on the gateway (contract 2.27 §10) takes every provider the gateway calls, whatever
    `choices` an older document lists: HMC makes the call, so the app has no say in who answers."""
    s = doc.get("settings") if isinstance(doc, dict) else None
    if not isinstance(s, list):
        return None
    gw = bool((doc.get("ai") or {}).get("gateway"))
    return [{**x, "choices": GATEWAY_BACKENDS} if gw and x.get("type") == "purpose"
            and str(x.get("ref") or "").startswith(("ai/text.", "ai/vision.")) else x
            for x in s if isinstance(x, dict) and x.get("key")]


def placed(items: list[dict], place: str | None) -> list[dict]:
    """The items an app's page draws in one section (docs/architecture.md): `plugins` a secret,
    `app` the rest (contract 2.28: an item is never placed among the plugins); None every drawn item. An item
    with a central `ref` (llm, ai/…, hm/…) is drawn in neither: HMC Settings holds that value, and
    a copy on the app's page was a second place to change it."""
    drawn = [x for x in items if not x.get("ref")]
    if place is None:
        return drawn
    return [x for x in drawn if (x.get("type") == "secret") == (place == "plugins")]


def pulls(row) -> bool:
    return bool(row) and declared(json.loads(row["contract"])) is not None


# ------------------------------------------------------------ the app key
def with_key(m: dict) -> dict:
    """An HM app's manifest with its app key slot: `<PREFIX>_HMC_URL` and `resources.hmc_key`, the
    prefix the one beside `_HMC_JWKS`. Every HM app gets it, pulling or not, so the Update that
    brings a 1.65 image finds the key already in the pod. A catalogue app (no JWKS) is unchanged."""
    jw = [k for k in (m.get("env") or {}) if k.endswith("_HMC_JWKS")]
    if not jw:
        return m
    prefix = jw[0][:-len("_HMC_JWKS")]
    return {**m, "env": {**m["env"], f"{prefix}_HMC_URL": config.ORIGIN},
            "resources": {**(m.get("resources") or {}), "hmc_key": {"env": f"{prefix}_HMC_APP_KEY"}}}


def key_for(app: str, m: dict) -> dict:
    """The apply request's `app_key`, minted now, when the manifest has the slot; else {}."""
    if not (m.get("resources") or {}).get("hmc_key"):
        return {}
    con = db.connect()
    try:
        return {"app_key": mint(con, app)}
    finally:
        con.close()


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def mint(con, app: str) -> str:
    """A new key for `app`; the one before stays valid until this one is first used."""
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    con.execute("INSERT INTO app_api_keys(app, hash, prev_hash, at) VALUES (?,?,NULL,?) "
                "ON CONFLICT(app) DO UPDATE SET prev_hash=app_api_keys.hash, hash=excluded.hash, at=excluded.at",
                (app, _hash(key), int(time.time())))
    db.audit(con, "hmc", "app-key", app, "minted")
    return key


def app_of(con, header: str) -> str | None:
    """The app a `Bearer hma_...` header names, or None."""
    if not header.startswith("Bearer " + KEY_PREFIX):
        return None
    h = _hash(header[7:])
    r = con.execute("SELECT app, hash FROM app_api_keys WHERE hash=? OR prev_hash=?", (h, h)).fetchone()
    if not r:
        return None
    if r["hash"] == h:
        con.execute("UPDATE app_api_keys SET prev_hash=NULL WHERE app=? AND prev_hash IS NOT NULL", (r["app"],))
    return r["app"]


def forget(con, app: str) -> None:
    con.execute("DELETE FROM app_api_keys WHERE app=?", (app,))
    con.execute("DELETE FROM app_values WHERE app=?", (app,))


# ------------------------------------------------------------ values
def _sealed_ref(app: str, key: str) -> str:
    return f"appval:{app}:{key}"


def value_error(item: dict, v) -> str | None:
    if v is None:
        return None
    t = item.get("type")
    want = TYPES.get(t)
    if want is None:
        return f"{item['key']}: unknown type {t!r}"
    if want is int and isinstance(v, bool) or not isinstance(v, want):
        return f"{item['key']}: not a {t}"
    if t == "enum" and v not in (item.get("choices") or []):
        return f"{item['key']}: one of {item.get('choices')}"
    if t == "url" and v and not v.startswith(("http://", "https://")):
        return f"{item['key']}: an http(s) URL"
    if t == "purpose" and v.get("backend") not in (*(item.get("choices") or []), "none"):
        return f"{item['key']}: backend {v.get('backend')!r} is not one of {item.get('choices')}"
    return None


def _stored(con, app: str) -> dict:
    out = {}
    for r in con.execute("SELECT key, value_json, secret_enc FROM app_values WHERE app=?", (app,)):
        if r["secret_enc"] is not None:
            out[r["key"]] = vault.open_(_sealed_ref(app, r["key"]), r["secret_enc"])
        elif r["value_json"] is not None:
            out[r["key"]] = json.loads(r["value_json"])
    return out


def values(con, app: str, items: list[dict]) -> dict:
    """Every declared key: a household value it is held on, else HMC's stored value, else the
    item's default, else None."""
    from . import central, registry, routing
    held = {h["key"]: h["ref"] for h in central.holdings_for_app(con, app)}
    stored = _stored(con, app)
    regions = routing.speaks(registry.get(con, app), 28)
    out = {}
    for s in items:
        k = s["key"]
        if central.withheld(s.get("ref")):
            out[k] = None
            continue
        v = None
        if k in held:
            rid = held[k]
            v = central.ai_override(con, app, rid)
            if v is None:
                v = central.ref_value(central.get_ref(con, rid), rid)
            # A household value the item cannot take (a purpose's backend outside its `choices`)
            # is not served: the app keeps its own value or default, and Attention says so
            # (`refused`). Under 1.x the app refused the push; with pulling, HMC is the one to check.
            if v is not None and value_error(s, v):
                v = None
            # an app before contract 2.28 refuses a Location field it does not know
            if held[k] == "hm/location" and isinstance(v, dict) and "region" in v and not regions:
                v = {f: x for f, x in v.items() if f != "region"}
        if v is None:
            v = stored.get(k)
        out[k] = s.get("default") if v is None else v
    return out


def refused(con) -> list[tuple[str, str, str, str]]:
    """(app, key, ref, problem) for every holding whose household value its item cannot take."""
    from . import central, registry
    out = []
    for row in registry.enrolled(con):
        items = {s["key"]: s for s in declared(json.loads(row["contract"])) or []}
        for h in central.holdings_for_app(con, row["app"]):
            item = items.get(h["key"])
            if not item:
                continue
            v = central.ai_override(con, row["app"], h["ref"])
            if v is None:
                v = central.ref_value(central.get_ref(con, h["ref"]), h["ref"])
            err = value_error(item, v) if v is not None else None
            if err:
                out.append((row["app"], h["key"], h["ref"], err))
    return out


def store(con, actor: str, app: str, items: list[dict], changes: dict) -> str | None:
    """Write `changes` ({key: value}) all or none. The problem, or None."""
    decl = {s["key"]: s for s in items}
    for k, v in changes.items():
        if k not in decl:
            return f"{k}: not a declared setting"
        err = value_error(decl[k], v)
        if err:
            return err
        if decl[k]["type"] == "secret" and v and not config.SECRETS_KEY:
            return f"{k}: HMC has no secrets key (HMC_SECRETS_KEY), so it cannot keep a secret"
    now = int(time.time())
    for k, v in changes.items():
        secret = decl[k]["type"] == "secret"
        enc = vault.seal(_sealed_ref(app, k), v) if secret and v else None
        con.execute("INSERT INTO app_values(app, key, value_json, secret_enc, set_by, set_at) VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(app, key) DO UPDATE SET value_json=excluded.value_json, "
                    "secret_enc=excluded.secret_enc, set_by=excluded.set_by, set_at=excluded.set_at",
                    (app, k, None if secret else json.dumps(v), enc, actor, now))
    db.audit(con, actor, "config-write", app, f"keys={','.join(sorted(changes))}")
    return None


# ------------------------------------------------------------ state
def people(con, app: str) -> list[dict]:
    return [{"handle": r["handle"], "display": r["display"], "email": r["email"] or None, "level": r["level"]}
            for r in con.execute(
                "SELECT u.handle, u.display, u.email, a.level FROM access a JOIN users u ON u.handle=a.handle "
                "WHERE a.app=? AND a.level IN ('user','admin') AND u.disabled=0 ORDER BY u.handle", (app,))
            if access.level(con, app, r["handle"]) != "off"]


def household(con, born: bool = False) -> list[dict]:
    """contract 2.1: every enabled person, whatever their level here, so an app can name whom a
    person's connection concerns; `sign_in` false for one who never signs in (a child). `born`
    (2.11): the app declares `birth_date` in `profile`, so each entry carries it, None while unset."""
    out = []
    for r in con.execute("SELECT handle, display, sign_in FROM users WHERE disabled=0 ORDER BY handle"):
        d = {"handle": r["handle"], "display": r["display"], "sign_in": bool(r["sign_in"])}
        if born:
            d["birth_date"] = profile.read(con, r["handle"], ("birth_date",))["birth_date"]
        out.append(d)
    return out


def state(con, row) -> dict:
    doc = json.loads(row["contract"])
    items = declared(doc) or []
    born = isinstance(doc, dict) and "birth_date" in (doc.get("profile") or [])
    body = {"settings": values(con, row["app"], items), "people": people(con, row["app"]),
            "household": household(con, born)}
    from app import syncboard
    if isinstance(doc, dict) and isinstance(doc.get("photo_sync"), dict):
        # The photo app gates every board-driven action on these (contract 1.66 §4, §17); being
        # in the hashed body, a save wakes its held `wait` like any other change.
        body["sync_boards"] = syncboard.for_app(con, row["app"])
    from app import routing, sendto
    if routing.route(row, "file"):
        # Contract 2.24: the other instances its items can be sent to, so the app offers Send to
        # only where it leads somewhere (HMC#670 phase 4).
        body["siblings"] = sendto.targets(con, row["app"])
    v = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    return {"version": v, **body}
