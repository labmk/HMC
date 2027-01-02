"""Central settings (S3, `docs/architecture.md` §C/§C2): refs an admin sets once,
holdings tying one app's setting to a ref.

**A holding is a binding, not a push** (contract 2.0, managed-only plan phase 7). Every app pulls
its values (`appstate.values`), which resolves a held key to the ref's value, so creating a holding
is a row and a household change reaches the app because its `app/state` version changes. `llm`
names a kind with several refs, which is why the choice is stored, not derived from the item's
`ref`. The `status`, `detail`, `fp` and `pushed_at` columns are left in the schema, unused.

**A secret is stored only sealed** (HMC#60). With `HMC_SECRETS_KEY` configured, `upsert_ref`
seals the value (vault.py, AES-256-GCM) into `refs.secret_enc`; without a key the value exists
only as a local variable for the one request that carries it and HMC keeps its fingerprint
(`fp`, first 12 hex of SHA-256, the contract's own rule). Nothing here writes a value or
`secret_enc` into a page, a redirect, a log line or the audit `detail`; only fingerprints do.

The ref kinds are fixed in `CATALOG`: a key per cloud provider, `llm/openai`, `llm/anthropic`,
`llm/gemini` (secret, contract 2.15; `PROVIDER_REF`), and the three
single-valued `hm/*` refs (`timezone`, `language`, `theme`), whose one field is `value`,
non-secret. S8b adds the `ai/*` purposes (models.py), whose value is an object, non-secret like
`hm/*`. `web.py` routes; `pages.py` renders. This module owns the model.
"""
from __future__ import annotations

import hashlib
import json
import time

from . import config, db, registry, vault

# The `ai/*` refs are S8b's purposes (contract 1.7 §10, models.py): non-secret, their
# `value` an object {backend, model, endpoint}, always pushable like `hm/*`.
AI_REFS = tuple(f"ai/{p}" for p in ("text.extract", "text.label", "text.ask", "embed.image", "embed.text",
                                    "ocr", "vision.describe", "vision.extract"))
# The household's key per cloud provider (contract 2.15): an app declares `llm` (OpenAI) or the
# provider's own ref, and calls that provider with the key HMC holds for it.
PROVIDER_REF = {"openai": "llm/openai", "anthropic": "llm/anthropic", "gemini": "llm/gemini"}
CATALOG = tuple(PROVIDER_REF.values()) + ("hm/timezone", "hm/language", "hm/theme", "hm/location", "ai/costs") + AI_REFS
# Refs HMC holds for an app on its own, at install, enroll and update, because no admin has a
# choice to make: the household's home (contract 1.35), the catalogue's costs (1.42) and the
# household theme. The theme joined in 2.70.1: hmbi stayed on the old household
# theme after it moved to light, because only an admin's per-app link carried hm/theme and only hmart
# had one. "The general theme" is the household's, so every app that declares it follows it.
# The OpenAI key (`llm`, matched to llm/openai, the one llm ref), timezone and language joined in
# 4.02.0 (docs/architecture.md): an app's page no longer draws an item with a central ref, so
# the per-app chooser that bound them is gone and HMC Settings is the one place to set them.
# ai/<purpose> stays with Models (models.link), which already binds it from HMC Settings.
# The Anthropic and Google keys joined with contract 2.15, each held by its own ref. Contract 2.21
# withdrew every provider key from the apps: the gateway (`aigate`) calls with them, so an app never
# holds one, whatever contract it declares (`withheld`).
HELD = ("hm/location", "ai/costs", "hm/theme", "hm/timezone", "hm/language")


def fp(secret: str) -> str:
    """contract/spec.md §6: first 12 hex of SHA-256 over the UTF-8 value —
    enough to tell versions apart, useless to recover one."""
    return hashlib.sha256(secret.encode()).hexdigest()[:12]


def kind_of(ref_id: str) -> str:
    return ref_id.split("/", 1)[0]


def is_secret_ref(ref_id: str) -> bool:
    return kind_of(ref_id) == "llm"


def withheld(setting_ref: str | None) -> bool:
    """True for a setting naming a provider key (`llm`, `llm/*`): contract 2.21, it stays unset."""
    return bool(setting_ref) and kind_of(setting_ref) == "llm"


def get_ref(con, ref_id: str):
    return con.execute("SELECT * FROM refs WHERE id=?", (ref_id,)).fetchone()


def all_refs(con):
    return con.execute("SELECT * FROM refs ORDER BY id").fetchall()


def ref_fields(row) -> dict:
    """The non-secret fields HMC stores for a ref."""
    if not row or not row["fields_json"]:
        return {}
    try:
        return json.loads(row["fields_json"])
    except ValueError:
        return {}


def holdings_for_ref(con, ref_id: str):
    return con.execute("SELECT * FROM holdings WHERE ref=? ORDER BY app, key", (ref_id,)).fetchall()


def holdings_for_app(con, app: str):
    return con.execute("SELECT * FROM holdings WHERE app=? ORDER BY key", (app,)).fetchall()


def holding(con, app: str, key: str):
    return con.execute("SELECT * FROM holdings WHERE app=? AND key=?", (app, key)).fetchone()


def eligible_refs(con, setting_ref: str):
    """A setting's `ref` names a kind (`llm`, matched against every ref of
    that kind) or, for the three `hm/*` singletons, an exact id (spec.md §6,
    C2: "llm matches llm/*; hm/timezone matches only itself")."""
    if withheld(setting_ref):
        return []
    row = get_ref(con, setting_ref)
    return [row] if row else []


def ai_override(con, app: str, ref_id: str):
    """One app's own value for an `ai/<purpose>` ref (docs/architecture.md), its own row or else what
    Automatic gives it (models.settle), or None: the household row applies. Only `ai/*` refs resolve per app; every other ref is the same for all."""
    if not ref_id.startswith("ai/"):
        return None
    r = con.execute("SELECT value_json, 0 AS n FROM ai_overrides WHERE app=:a AND purpose=:p UNION ALL "
                    "SELECT value_json, 1 FROM ai_auto WHERE app=:a AND purpose=:p ORDER BY n LIMIT 1",
                    {"a": app, "p": ref_id[3:]}).fetchone()
    return json.loads(r["value_json"]) if r else None


def ref_value(ref_row, ref_id: str):
    """What an app holding this ref reads right now, or None if HMC does not hold it. A secret
    ref yields the stored value when it opens under the configured key AND its fingerprint still
    equals `secret_fp` (a blob that opens to something else, say a restored older row, is not
    served under the central name). With no key, or nothing stored, the admin retypes it."""
    if is_secret_ref(ref_id):
        if not ref_row:
            return None
        opened = vault.open_(ref_id, ref_row["secret_enc"])
        if opened is not None and fp(opened) == ref_row["secret_fp"]:
            return opened
        return None
    return ref_fields(ref_row).get("value")


def stored_state(ref_row) -> str:
    """For display: "stored" (a sealed value is held), "not-stored" (no key is
    configured, typed values are dropped) or "not-stored-yet" (a key
    is configured, the fingerprint is set, but nothing sealed: type it once)."""
    if not ref_row or not ref_row["secret_fp"]:
        return "none"
    if ref_row["secret_enc"] and vault.open_(ref_row["id"], ref_row["secret_enc"]) is not None:
        return "stored"
    return "not-stored-yet" if config.SECRETS_KEY else "not-stored"


def forget_secret(con, actor: str, ref_id: str) -> None:
    """Drop the sealed value, keep the fingerprint: holdings stay as they are and read nothing
    until the value is typed again."""
    con.execute("UPDATE refs SET secret_enc=NULL WHERE id=?", (ref_id,))
    ref = get_ref(con, ref_id)
    db.audit(con, actor, "ref-forget", ref_id, f"fp={(ref['secret_fp'] if ref else None) or '-'}")


def upsert_ref(con, actor: str, ref_id: str, fields: dict, secret: str | None) -> None:
    """Create or update a ref. Nothing is sent to any app: every holding of it reads the new
    value from its next `app/state`, which changes version with it."""
    if ref_id not in CATALOG:
        raise ValueError(f"unknown ref {ref_id!r}")
    if "value" in fields:
        from . import pages
        fields = {**fields, "value": pages.current_choice(ref_id, fields["value"])}
    now = int(time.time())
    existing = get_ref(con, ref_id)
    secret_fp = existing["secret_fp"] if existing else None
    secret_set_at = existing["secret_set_at"] if existing else None
    secret_enc = existing["secret_enc"] if existing else None   # kept when no new secret is given
    if secret:
        secret_fp, secret_set_at, secret_enc = fp(secret), now, vault.seal(ref_id, secret)
    con.execute(
        "INSERT INTO refs(id, kind, fields_json, secret_fp, secret_set_at, secret_enc, updated_at) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET fields_json=excluded.fields_json, secret_fp=excluded.secret_fp, "
        "secret_set_at=excluded.secret_set_at, secret_enc=excluded.secret_enc, "
        "updated_at=excluded.updated_at",
        (ref_id, kind_of(ref_id), json.dumps(fields), secret_fp, secret_set_at, secret_enc, now))
    db.audit(con, actor, "ref-set", ref_id, f"fp={secret_fp or '-'}")


def create_holding(con, actor: str, app: str, key: str, ref_id: str) -> None:
    """The admin chooses "use central `<ref_id>`" for one setting: the binding row, status `ok`
    (the column is no health any more). The app reads the household value from `app/state`."""
    con.execute(
        "INSERT INTO holdings(app, key, ref, fp, status, detail, pushed_at) VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(app, key) DO UPDATE SET ref=excluded.ref, fp=NULL, status='ok', detail='', pushed_at=NULL",
        (app, key, ref_id, None, "ok", "", None))
    db.audit(con, actor, "config-write", app, f"keys={key}")


def hold_household(con, actor: str, app: str) -> dict:
    """The deploy flow's half of the refs in `HELD` (docs/architecture.md, contract 1.35,
    1.42): every instance setting an app declares as `ref: hm/location`, `ref: ai/costs` or
    `ref: hm/theme` is held by HMC, at install, enroll and each update, so an app learns where
    home is, what a model's job costs and the household's look without an admin choosing it.
    A setting already held is left as it is. The items come from the stored contract.
    Returns {"app/key": "ok"} for each holding made."""
    from . import appstate, modelcat       # modelcat reads central; imported here, not at the top
    row = registry.get(con, app)
    items = appstate.declared(json.loads(row["contract"])) if row and row["state"] == "enrolled" else None
    held = [(s["key"], s["ref"]) for s in items or []
            if s.get("ref") in HELD and s.get("layer") == "instance"]
    if any(r == "ai/costs" for _, r in held):
        modelcat.push_costs(con, actor)    # current before it is held: an update may move a price
    made = {}
    for k, r in held:
        if not holding(con, app, k):
            create_holding(con, actor, app, k, r)
            made[f"{app}/{k}"] = "ok"
    return made


def hold_all(con) -> None:
    """At start: every enrolled app holds what `HELD` names, so an app enrolled before a ref
    joined `HELD` follows the household without waiting for its next update. One app that
    cannot be read is skipped, never a failed start. A provider key an app held before contract
    2.21 is released here (`withheld`)."""
    for h in con.execute("SELECT app, key FROM holdings WHERE ref LIKE 'llm%'").fetchall():
        release_holding(con, "hmc", h["app"], h["key"])
    for row in con.execute("SELECT app FROM apps WHERE state='enrolled'").fetchall():
        try:
            hold_household(con, "hmc", row["app"])
        except Exception as e:
            print(f"hmc: {row['app']}: household values not held ({e})", flush=True)


def holds_value(con, ref_id: str) -> bool:
    """True when an app holding `ref_id` would read a value now, without the admin typing it."""
    return ref_value(get_ref(con, ref_id), ref_id) is not None


def release_holding(con, actor: str, app: str, key: str) -> None:
    """Back to a literal: delete the binding. The value the app reads is then HMC's stored one."""
    con.execute("DELETE FROM holdings WHERE app=? AND key=?", (app, key))
    db.audit(con, actor, "config-write", app, f"keys={key} release")


def delete_app_holdings(con, app: str) -> None:
    """Unenroll: HMC forgets the mapping. The app releases every HMC-owned
    key itself on its next start without `managed_by` (contract §6); nothing
    is called from here."""
    con.execute("DELETE FROM holdings WHERE app=?", (app,))
    con.execute("DELETE FROM ai_overrides WHERE app=?", (app,))
    con.execute("DELETE FROM ai_auto WHERE app=?", (app,))
