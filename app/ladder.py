"""The model ladder (contract 2.20, spec.md §10 The ladder; docs/architecture.md).

Each purpose an app reads through the gateway has three rungs. `basic` is the purpose's value
(`models`, an app's own row first); `advanced` and `best` are kept here, the household's under
scope "" and an app's own under its name. A rung with no row follows the household's; a row whose
backend is `none` is an empty rung: the ladder ends below it.

Per job (an app's work item, a document's hash) HMC keeps the highest rung tried and the models
used, so `rung: next` needs no state in the app and a model already tried is not called twice.
A job not touched for JOB_DAYS is forgotten.

A household's monthly limit per cloud provider skips that provider's rungs once the month's
metered cost reaches it, and raises an attention item.
"""
from __future__ import annotations

import datetime as dt
import json
import time

from . import central, db, modelnew, models

RUNGS = ("basic", "advanced", "best")
UPPER = ("advanced", "best")
# The purposes a model writes an answer for; embeddings and OCR run in the app and have no ladder.
LADDERED = ("text.extract", "text.label", "text.ask", "vision.extract", "vision.describe")
JOB_DAYS = 30
# The rungs a preset fills above basic, per provider: a reading purpose gets a mid model and the
# provider's top one; labels get a small model and no best (plan, The ladder).
PRESETS = {
    "anthropic": {"read": ("claude-sonnet-5-6", "claude-opus-5-6"), "label": ("claude-haiku-5-5", None)},
    "openai": {"read": ("gpt-6.2-sol", "gpt-6.3-astra"), "label": ("gpt-6-luna", None)},
    "gemini": {"read": ("gemini-4-hydrogen", "gemini-4-carbon"), "label": ("gemini-3.5-flash-lite", None)},
}
PROVIDERS = ("anthropic", "openai", "gemini")     # a preset takes the first whose key is held


def provider(con) -> str | None:
    return next((p for p in PROVIDERS if (central.get_ref(con, central.PROVIDER_REF[p]) or {"secret_fp": None})["secret_fp"]), None)


def preset(tier: str, prov: str | None, local_only: dict, newest=lambda prov, m: m) -> dict:
    """{purpose: {"advanced": value, "best": value}} for a tier: above any local basic, the cloud
    provider whose key is held. `off`, no key, or a local-only purpose: empty rungs. newest: the
    catalogue's newest model of a preset's line (modelnew.newest), so a release needs no HMC change."""
    out = {}
    for p in LADDERED:
        pair = (None, None) if tier == "off" or not prov or local_only.get(p) else \
            PRESETS[prov]["label" if p == "text.label" else "read"]
        out[p] = {r: models._row(prov, newest(prov, m)) if m else models._row("none") for r, m in zip(UPPER, pair)}
    return out


def household(con) -> dict:
    """{purpose: {rung: value | None}}: the household's upper rungs, None where never set."""
    out = {p: {r: None for r in UPPER} for p in LADDERED}
    for row in con.execute("SELECT purpose, rung, value_json FROM ai_rung WHERE scope=''"):
        if row["purpose"] in out:
            out[row["purpose"]][row["rung"]] = json.loads(row["value_json"])
    return out


def own(con) -> dict:
    """{(app, purpose, rung): value}: apps' own upper rungs."""
    return {(r["scope"], r["purpose"], r["rung"]): json.loads(r["value_json"])
            for r in con.execute("SELECT scope, purpose, rung, value_json FROM ai_rung WHERE scope<>''")}


def set_rung(con, actor: str, scope: str, purpose: str, rung: str, value: dict | None) -> None:
    """One upper rung. scope "" is the household; an app's None means it follows the household's.
    value: models.check()'s."""
    if purpose not in LADDERED or rung not in UPPER:
        raise ValueError(f"{purpose} has no rung {rung}")
    old = con.execute("SELECT value_json FROM ai_rung WHERE scope=? AND purpose=? AND rung=?",
                      (scope, purpose, rung)).fetchone()
    if value is None:
        if old and con.execute("DELETE FROM ai_rung WHERE scope=? AND purpose=? AND rung=?", (scope, purpose, rung)).rowcount:
            db.audit(con, actor, "ai-rung-clear", f"{scope or 'household'}/{purpose}/{rung}", "")
        return
    if old and json.loads(old["value_json"]) == value:
        return
    con.execute("INSERT INTO ai_rung(scope, purpose, rung, value_json, set_by, set_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(scope, purpose, rung) DO UPDATE SET value_json=excluded.value_json, "
                "set_by=excluded.set_by, set_at=excluded.set_at",
                (scope, purpose, rung, json.dumps(value), actor, int(time.time())))
    db.audit(con, actor, "ai-rung-set", f"{scope or 'household'}/{purpose}/{rung}",
             f"{value['backend']} {value.get('model') or '-'}")


def apply_preset(con, actor: str, tier: str) -> None:
    """The household's upper rungs from a tier's preset, as a tier rewrites the basic rows."""
    lo = {p: r["local_only"] for p, r in models.current(con).items()}
    for p, rungs in preset(tier, provider(con), lo, lambda b, m: modelnew.newest(con, b, m)).items():
        for r, v in rungs.items():
            set_rung(con, actor, "", p, r, v)


def seed(con) -> None:
    """At start: a household with a tier and no ladder yet gets its tier's preset once. Clearing a
    rung stores an empty one, so this never refills a ladder a person emptied."""
    t = models.tier(con)
    if t and not con.execute("SELECT 1 FROM ai_rung WHERE scope='' LIMIT 1").fetchone():
        apply_preset(con, "hmc", t)


def local_only(con, app: str, purpose: str) -> bool:
    """The app's own row's flag where it has one, else the household's."""
    o = models.overrides(con).get((app, purpose))
    return o["local_only"] if o else models.current(con)[purpose]["local_only"]


def rungs(con, app: str, purpose: str, basic: dict | None) -> list[dict | None]:
    """[basic, advanced, best] as this app gets them: its own rung, else the household's."""
    hh = household(con).get(purpose) or {}
    mine = own(con)
    return [basic] + [mine.get((app, purpose, r), hh.get(r)) for r in UPPER]


def empty(v: dict | None) -> bool:
    return not v or v.get("backend") in ("none", "onnx", None) or not v.get("model")


# --- per job ----------------------------------------------------------------

def job(con, app: str, purpose: str, job_id: str, now: int) -> tuple[int, list[str]]:
    """(index of the highest rung tried, models used) for a job, (-1, []) for one HMC does not
    know. Jobs not touched for JOB_DAYS are forgotten here."""
    con.execute("DELETE FROM ai_job WHERE at < ?", (now - JOB_DAYS * 86400,))
    row = con.execute("SELECT rung, models_json FROM ai_job WHERE app=? AND purpose=? AND job=?",
                      (app, purpose, job_id)).fetchone()
    return (RUNGS.index(row["rung"]), json.loads(row["models_json"])) if row else (-1, [])


def job_put(con, app: str, purpose: str, job_id: str, reached: int, used: list[str], now: int) -> None:
    con.execute("INSERT INTO ai_job(app, purpose, job, rung, models_json, at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(app, purpose, job) DO UPDATE SET rung=excluded.rung, models_json=excluded.models_json, "
                "at=excluded.at", (app, purpose, job_id, RUNGS[reached], json.dumps(used), now))


# --- monthly limits ----------------------------------------------------------

def limits(con) -> dict:
    """{backend: amount}: the household's monthly limit per cloud provider, in that provider's
    price currency."""
    return {r["backend"]: r["amount"] for r in con.execute("SELECT backend, amount FROM ai_limit")}


def set_limit(con, actor: str, backend: str, amount: float | None) -> None:
    if backend not in models.CLOUD:
        raise ValueError(f"{backend} is not a cloud provider")
    if amount is None:
        if con.execute("DELETE FROM ai_limit WHERE backend=?", (backend,)).rowcount:
            db.audit(con, actor, "ai-limit-clear", backend, "")
        return
    if amount < 0:
        raise ValueError("a limit is zero or more")
    if limits(con).get(backend) == amount:
        return
    con.execute("INSERT INTO ai_limit(backend, amount, set_by, set_at) VALUES (?,?,?,?) ON CONFLICT(backend) "
                "DO UPDATE SET amount=excluded.amount, set_by=excluded.set_by, set_at=excluded.set_at",
                (backend, amount, actor, int(time.time())))
    db.audit(con, actor, "ai-limit-set", backend, f"{amount:g}")


def month_start(now: int) -> int:
    d = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    return int(dt.datetime(d.year, d.month, 1, tzinfo=dt.timezone.utc).timestamp())


def spent(con, now: int) -> dict:
    """{backend: (cost, currency)} metered this calendar month (UTC)."""
    return {r["backend"]: (r["c"] or 0.0, r["cur"] or "") for r in con.execute(
        "SELECT backend, SUM(cost) AS c, MAX(COALESCE(currency, '')) AS cur FROM ai_call WHERE at >= ? GROUP BY backend",
        (month_start(now),))}


def over(con, backend: str, now: int) -> bool:
    lim = limits(con).get(backend)
    return lim is not None and spent(con, now).get(backend, (0.0, ""))[0] >= lim


def attention_items(con, now: int | None = None) -> list[dict]:
    """A provider at its monthly limit: its rungs are skipped until the month turns or the limit
    rises (Settings › AI tokens)."""
    from . import attention, modelcat, pages
    now = now or int(time.time())
    got, out = spent(con, now), []
    for b, lim in sorted(limits(con).items()):
        cost, cur = got.get(b, (0.0, ""))
        if cost < lim:
            continue
        name = pages.SPEND_NAMES.get(b, b)
        out.append(attention._item(
            f"ai-limit:{b}", "yellow", f"{name} reached its monthly limit; HMC skips its models until the month turns.",
            "/_hmc/settings/ai-tokens#ai-limits", name, "Monthly limit reached", "Raise the limit or wait for the month.",
            [attention.fact("Spent", modelcat.money(cost, cur)), attention.fact("Limit", modelcat.money(lim, cur))]))
    return out
