"""AI models by purpose (S8b, `docs/architecture.md` Part C, contract 1.6 §10).

An app asks for a purpose, never a model. Each purpose is a central ref of kind `ai`
(`ai/text.extract`, ...), held through `central` like `hm/*`: its value is
`{backend, model, endpoint}`, never a secret (a cloud backend's key is its provider's `llm/*` ref, central.PROVIDER_REF).
HMC also stores, beside the value, `local_only`: a purpose marked so refuses a cloud backend
at save. That rule is HMC's, not the app's: privacy is decided once for the household.

The **tier** is the switch over the rows (`full`, `light`, `external`, `off`): choosing
one rewrites every row from `TIERS`; a row saved by hand that differs from its tier's row is
shown as "custom". **Sizing** proposes a tier from the host's facts (agent `host_facts`) and
what an Ollama endpoint holds (`/api/tags`). `none` is a backend of every purpose: the
feature is off, not broken, so a household on a small box still gets working apps.

**Automatic** (contract 2.37) is a mark beside a row's value, as `local_only` is: `settle` keeps the value
at the cheapest model that passed the model test for what the app reads (modelreview.live), so every
reader of a row still finds a backend and a model. A tier puts the rows it gives to a cloud on Automatic;
a model a person picks takes the mark away.

The **engine** (S7a D5b, `docs/architecture.md`): a local tier with no endpoint deploys the
catalogue's Ollama as `ai`, and the models the tier names are pulled through `/api/pull`, the
progress held here for the Models fold.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from . import appstate, central, db, registry, settings

PURPOSES = ("text.extract", "text.label", "text.ask", "embed.image", "embed.text", "ocr", "vision.describe",
            "vision.extract")
JOBS = {
    "text.extract": "structured JSON out of text",
    "text.label": "short labels out of OCR text",
    "text.ask": "questions answered over the app's own data",
    "embed.image": "picture search vectors",
    "embed.text": "document search vectors",
    "ocr": "text out of an image",
    "vision.describe": "a description of an image, prose",
    "vision.extract": "structured data out of a picture: rows, dates, links",
}
# What a model answers in words or JSON, which the model test covers: these may be on Automatic and have a ladder.
ANSWERED = ("text.extract", "text.label", "text.ask", "vision.extract", "vision.describe")
BACKENDS = ("none", "onnx", "ollama", "openai", "anthropic", "gemini")
CLOUD = frozenset({"openai", "anthropic", "gemini"})
# Default on for what reads pictures, off for the text purposes (plan, Decisions).
# vision.extract is off: the local VLM read a chart's names and lost its
# lines, so documents go to a cloud model; captions (vision.describe) stay local.
# embed.text is not local only (contract 1.62): a household with no local engine may choose a cloud
# embedding. Its tier default is `bge-m3` on Ollama in `full` and `none` in every other tier
#: the other tiers do not size an embedding model alongside the text one.
LOCAL_ONLY = frozenset({"vision.describe", "embed.image", "ocr"})
REF = {p: f"ai/{p}" for p in PURPOSES}

QWEN3 = "qwen3:30b-a3b-instruct-2507-q4_K_M"   # measured 2026-10-08: 8.4-9.1 tok/s, 19.1 GB
QWEN25 = "qwen2.5:7b-instruct"                 # production before S8b: 4.1 tok/s, 8Gi cap
VLM = "qwen2.5vl:7b"                           # overnight batch only; not measured yet (Part E)
BGE_M3 = "bge-m3"                              # embed.text on Ollama, `full` tier only; unmeasured
SIGLIP2 = "siglip2-vit-b16"                    # P@10 0.71 en / 0.70 ru
CLIP = "clip-vit-b32"                          # P@10 0.65 en / 0.08 ru
PPOCR = "ppocrv5-eslav"                        # CER 0.23
TESSERACT = "tesseract-eng-rus"                # CER 0.39
CLOUD_TEXT = "gpt-4.1-mini"
CLOUD_VISION = "gpt-6.1-sol"                   # vision.extract in every tier but off

TIER_NAMES = ("full", "light", "external", "off")
# What each tier needs, in the words the sizing page shows.
TIER_NEEDS = {
    "full": "Ollama, 28 GiB cap; an OpenAI key for vision.extract",
    "light": "Ollama, 8 GiB cap; an OpenAI key for vision.extract",
    "external": "no local engine; an OpenAI key",
    "off": "nothing beyond the apps",
}
RESERVE_GB = 8          # kept for the apps and the OS before a tier is proposed
FULL_FROM_GB = 28       # of available - reserve: the 24 GiB cap and its headroom
LIGHT_FROM_GB = 10      # of available - reserve: the 8 GiB cap and its headroom
EMBED_S_PER_ITEM = 0.166   # SigLIP2, 4 threads, homesrv 2026-10-08

_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")


def _row(backend: str, model: str | None = None, endpoint: str | None = None) -> dict:
    """§10's value. `none` takes no model: null, not "" (hmcontract.purpose_errors)."""
    return {"backend": backend, "model": model if backend != "none" else None,
            "endpoint": endpoint if backend == "ollama" else None}


def tier_rows(tier: str, ollama: str = "", local_only: dict | None = None) -> dict:
    """{purpose: value} for a tier. A cloud row on a `local_only` purpose becomes `none`,
    which is why `vision.describe` is `none` below `full`."""
    lo = local_only if local_only is not None else {p: p in LOCAL_ONLY for p in PURPOSES}
    ep = ollama or None
    if tier == "full":
        text = _row("ollama", QWEN3, ep)
        rows = {"embed.image": _row("onnx", SIGLIP2), "embed.text": _row("ollama", BGE_M3, ep), "ocr": _row("onnx", PPOCR),
                "vision.describe": _row("ollama", VLM, ep), "vision.extract": _row("openai", CLOUD_VISION)}
    elif tier == "light":
        text = _row("ollama", QWEN25, ep)
        rows = {"embed.image": _row("onnx", SIGLIP2), "embed.text": _row("none"), "ocr": _row("onnx", PPOCR),
                "vision.describe": _row("none"), "vision.extract": _row("openai", CLOUD_VISION)}
    elif tier == "external":
        text = _row("openai", CLOUD_TEXT)
        rows = {"embed.image": _row("onnx", SIGLIP2), "embed.text": _row("none"), "ocr": _row("onnx", PPOCR),
                "vision.describe": _row("none"), "vision.extract": _row("openai", CLOUD_VISION)}
    elif tier == "off":
        text = _row("none")
        rows = {"embed.image": _row("onnx", CLIP), "embed.text": _row("none"), "ocr": _row("onnx", TESSERACT),
                "vision.describe": _row("none"), "vision.extract": _row("none")}
    else:
        raise ValueError(f"unknown tier {tier!r}")
    for p in ("text.extract", "text.label", "text.ask"):
        rows[p] = dict(text)
    for p, v in rows.items():
        if v["backend"] in CLOUD and lo.get(p):
            rows[p] = _row("none")
    return {p: rows[p] for p in PURPOSES}


def check(purpose: str, backend: str, model: str, endpoint: str, local_only: bool, con=None) -> dict:
    """The value to store for one row, or ValueError naming what is wrong."""
    if purpose not in PURPOSES:
        raise ValueError(f"unknown purpose {purpose!r}")
    if backend not in BACKENDS:
        raise ValueError(f"{purpose}: choose one of the listed backends")
    if backend in CLOUD and local_only:
        raise ValueError(f"{purpose} is local only: {backend} is a cloud backend")
    if backend == "none":
        return _row("none")
    model = model.strip()
    if not _MODEL.match(model):
        raise ValueError(f"{purpose}: name the model (letters, digits and ._:/@+-)")
    ep = None
    if backend == "ollama":
        ep = endpoint.strip().rstrip("/") or settings.get("ai.ollama", con) or ""
        if not ep:
            raise ValueError(f"{purpose}: Ollama needs an endpoint (set it under Models or on this row)")
        ep = settings.check("ai.ollama", ep)
    return _row(backend, model, ep)


def current(con) -> dict:
    """{purpose: {"value": dict|None, "local_only": bool, "auto": bool, "apps": {app: value}}} from the refs
    table. `apps`: who follows the household and gets another model from Automatic (`settle`)."""
    out, kinds = {}, {}
    for r in con.execute("SELECT * FROM ai_auto"):
        kinds.setdefault(r["purpose"], {})[r["app"]] = json.loads(r["value_json"])
    for p in PURPOSES:
        f = central.ref_fields(central.get_ref(con, REF[p]))
        out[p] = {"value": f.get("value"), "local_only": bool(f.get("local_only", p in LOCAL_ONLY)),
                  "auto": bool(f.get("auto")), "apps": kinds.get(p, {})}
    return out


def given(rows: dict, own: dict, app: str, purpose: str) -> dict | None:
    """The value an app gets: its own row, what Automatic gives it, else the household's.
    rows: current(); own: overrides()."""
    o = own.get((app, purpose))
    return o["value"] if o else rows[purpose]["apps"].get(app, rows[purpose]["value"])


def reads(con) -> dict:
    """{app: kind} of the enrolled apps that declare `ai.reads` (contract 2.37)."""
    out = {}
    for r in registry.enrolled(con):
        try:
            kind = (json.loads(r["contract"]).get("ai") or {}).get("reads")
        except (ValueError, TypeError, AttributeError):
            continue
        if isinstance(kind, str):
            out[r["app"]] = kind
    return out


def tier(con) -> str:
    return settings.get("ai.tier", con)


def custom(con, rows: dict | None = None) -> set[str]:
    """Purposes whose stored value differs from the household tier's row."""
    t = tier(con)
    if not t:
        return set()
    rows = rows or current(con)
    want = tier_rows(t, settings.get("ai.ollama", con), {p: r["local_only"] for p, r in rows.items()})
    return {p for p in PURPOSES if rows[p]["value"] is not None and not rows[p]["auto"] and rows[p]["value"] != want[p]}


def declared(con) -> dict:
    """{purpose: [app, ...]}: who declares it in its contract document (`ai.purposes`),
    read from the document stored at enroll and recheck, so no admin token is needed."""
    out: dict[str, list[str]] = {p: [] for p in PURPOSES}
    for r in registry.enrolled(con):
        try:
            purposes = (json.loads(r["contract"]).get("ai") or {}).get("purposes") or []
        except (ValueError, TypeError, AttributeError):
            continue
        for p in purposes:
            if p in out:
                out[p].append(r["app"])
    out[OWN].append(HMC)
    return out


# HMC's own requests (house checks, place prices, the catalogue review) read one purpose like an
# app does, so the By purpose table has an HMC row whose own choice wins over the household's
# ("how can I change it to another provider than OpenAI").
HMC, OWN = "hmc", "text.extract"


def own(con) -> dict:
    """The model HMC's own requests use: its own row, else the household's `text.extract`."""
    o = central.ai_override(con, HMC, REF[OWN])
    return o if o is not None else ((current(con)[OWN] or {}).get("value") or {})


def unlinked(con, decl: dict | None = None) -> dict:
    """{purpose: [app, ...]}: apps declaring a purpose that HMC does not hold for them yet."""
    decl = decl or declared(con)
    held = {(h["app"], h["ref"]) for p in PURPOSES for h in central.holdings_for_ref(con, REF[p])}
    return {p: [a for a in apps if a != HMC and (a, REF[p]) not in held] for p, apps in decl.items()}


def save(con, actor: str, values: dict, local_only: dict, auto=()) -> None:
    """Store the rows that changed. values/local_only: {purpose: ...}, already checked; auto: the
    purposes of `values` on Automatic, every other one is a person's choice. The apps holding a purpose read it from `app/state` (contract 2.0)."""
    now = current(con)
    for p in PURPOSES:
        if p not in values:
            continue
        if now[p]["value"] == values[p] and now[p]["local_only"] == local_only[p] and now[p]["auto"] == (p in auto):
            continue
        central.upsert_ref(con, actor, REF[p], {"value": values[p], "local_only": local_only[p],
                                                **({"auto": True} if p in auto else {})}, None)


def settle(con, actor: str = HMC) -> list[str]:
    """Give every row on Automatic the cheapest model that passed the test, among those a held key or this
    server reaches, and an app that reads another kind of paper the one that passed for that kind. With
    no such model a row keeps the one it has, or its tier's when local only refuses that. Nothing but rows on
    Automatic changes. Returns "who: purpose model" lines. Run after a change of a model, a key or the
    feed and on the daily loop's tick, which also meets an app installed since."""
    from . import modelreview, modeltest     # both import this module
    rows, own, decl, kinds = current(con), overrides(con), declared(con), reads(con)
    picks: dict[bool, dict] = {}

    def pick(p: str, app: str, lo: bool, now: dict | None) -> dict:
        if lo not in picks:
            picks[lo] = modelreview.recommended(con, {q: lo for q in ANSWERED})
        for f in (modeltest.named(p, kinds.get(app, modeltest.DOCUMENTS)), p):
            if f in picks[lo]:
                backend, model = picks[lo][f]
                if now and (now["backend"], now["model"]) == (backend, model):
                    return now                    # its own endpoint stays
                if backend != "ollama" or settings.get("ai.ollama", con):
                    return check(p, backend, model, "", lo, con)
        if now and not (lo and now["backend"] in CLOUD):
            return now
        t = tier(con)
        return tier_rows(t, settings.get("ai.ollama", con), {q: lo for q in PURPOSES})[p] if t else _row("none")

    out, follow = [], {}
    for p in ANSWERED:
        r = rows[p]
        if r["auto"]:
            v = pick(p, "", r["local_only"], r["value"])
            if v != r["value"]:
                save(con, actor, {p: v}, {p: r["local_only"]}, {p})
                out.append(f"household: {p} {v['model'] or '-'}")
            for a in decl[p]:
                if (a, p) not in own and kinds.get(a) and (mine := pick(p, a, r["local_only"], v)) != v:
                    follow[a, p] = mine
    for (a, p), o in own.items():
        if o["auto"] and (v := pick(p, a, o["local_only"], o["value"])) != o["value"]:
            set_override(con, actor, a, p, v, o["local_only"], True)
            out.append(f"{a}: {p} {v['model'] or '-'}")
    had = {(a, p): v for p in PURPOSES for a, v in rows[p]["apps"].items()}
    for k in had.keys() - follow.keys():
        con.execute("DELETE FROM ai_auto WHERE app=? AND purpose=?", k)
    for (a, p), v in follow.items():
        if had.get((a, p)) != v:
            con.execute("INSERT OR REPLACE INTO ai_auto(app, purpose, value_json) VALUES (?,?,?)", (a, p, json.dumps(v)))
            db.audit(con, actor, "ai-auto", f"{a}/{p}", f"{v['backend']} {v['model'] or '-'}")
            out.append(f"{a}: {p} {v['model'] or '-'}")
    return out


def overrides(con) -> dict:
    """{(app, purpose): {"value", "local_only", "auto", "set_by", "set_at"}}: apps' own rows (Part B)."""
    return {(r["app"], r["purpose"]): {"value": json.loads(r["value_json"]), "local_only": bool(r["local_only"]),
                                       "auto": bool(r["auto"]), "set_by": r["set_by"], "set_at": r["set_at"]}
            for r in con.execute("SELECT * FROM ai_overrides ORDER BY app, purpose")}


def set_override(con, actor: str, app: str, purpose: str, value: dict, local_only: bool,
                 auto: bool = False) -> None:
    """One app's own row for a purpose, read by that app alone. value: check()'s, made with this
    `local_only`, which wins for the app over the household's. Only an app declaring the purpose
    takes one."""
    if app not in declared(con).get(purpose, []):
        raise ValueError(f"{app} does not declare {purpose}")
    con.execute("INSERT INTO ai_overrides(app, purpose, value_json, local_only, auto, set_by, set_at) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(app, purpose) DO UPDATE SET value_json=excluded.value_json, local_only=excluded.local_only, "
                "auto=excluded.auto, set_by=excluded.set_by, set_at=excluded.set_at",
                (app, purpose, json.dumps(value), int(local_only), int(auto), actor, int(time.time())))
    db.audit(con, actor, "ai-override-set", f"{app}/{purpose}",
             f"{value['backend']} {value['model'] or '-'}{' local only' if local_only else ''}{' automatic' if auto else ''}")


def clear_override(con, actor: str, app: str, purpose: str) -> None:
    """Back to the household row: the override goes and the app reads the household value."""
    if con.execute("DELETE FROM ai_overrides WHERE app=? AND purpose=?", (app, purpose)).rowcount:
        db.audit(con, actor, "ai-override-clear", f"{app}/{purpose}", "")


def apply_tier(con, actor: str, name: str, ollama: str | None = None) -> None:
    """The switch: rewrite every row from `name`, keeping each row's `local_only`, with Automatic on the ones
    a cloud answers, and the
    household's ladder from the tier's preset (HMC#658)."""
    if name not in TIER_NAMES:
        raise ValueError(f"choose one of {', '.join(TIER_NAMES)}")
    if ollama is not None and ollama != settings.get("ai.ollama", con):
        settings.put(con, actor, "ai.ollama", ollama)
    if name != tier(con):
        settings.put(con, actor, "ai.tier", name)
    rows = current(con)
    lo = {p: r["local_only"] for p, r in rows.items()}
    want = tier_rows(name, settings.get("ai.ollama", con), lo)
    save(con, actor, want, lo, {p for p in ANSWERED if want[p]["backend"] in CLOUD})
    from . import ladder     # it imports this module
    ladder.apply_preset(con, actor, name)
    settle(con, actor)


def attention_items(con) -> list[dict]:
    """HMC#511: an app installed after the models were set declared a purpose
    that nothing gave it, since `link` runs only on an admin's Models save; the person learned it from
    the app's errors. One item per app and purpose: with the purpose set here, its button gives the app
    the household's model at once (`give`); without, it opens the Models page. It clears itself when
    the app holds the purpose or is removed."""
    from . import attention, pages     # both import this module; imported here
    rows = current(con)
    names = {r["app"]: r["label"] or r["name"] or r["app"] for r in registry.enrolled(con)}
    out = []
    for p, apps in unlinked(con).items():
        for a in apps:
            name, set_, what = names.get(a, a), rows[p]["value"] is not None, pages.MODEL_TITLES.get(p, p)
            text = (f"{name} needs a model for {what} and HMC has not given it one yet." if set_
                    else f"{name} needs a model for {what} and none is set on the Models page.")
            item = attention._item(f"model-missing:{a}:{p}", "yellow" if set_ else "red", text,
                                   "/_hmc/settings/models", name, "Model not given",
                                   "HMC holds one: give it." if set_ else "Set one on the Models page.",
                                   [attention.fact("Function", what), attention.fact("App", name)])
            if set_:
                item["give"] = {"action": "/_hmc/admin/models/give", "app": a, "purpose": p,
                                "label": f"Give {name} the model"}
            out.append(item)
    return out


def give(con, actor: str, app: str, purpose: str) -> str:
    """One app, one purpose (HMC#511): the household's model bound to the app's setting for it, as a
    Models save does for every app. "ok", or why nothing was bound."""
    if purpose not in PURPOSES or app not in declared(con).get(purpose, []):
        return "failed: the app does not declare this purpose"
    if current(con)[purpose]["value"] is None:
        return "needs_value"
    out = link(con, actor, purposes=(purpose,), only=app)
    return next(iter(out.values()), "ok: already held")


def link(con, actor: str, purposes=PURPOSES, only: str | None = None) -> dict:
    """Hold each set purpose for every app that declares it and does not hold it yet: the
    app's setting whose `ref` is `ai/<purpose>` (§10: exactly one) becomes HMC's. An explicit
    admin action (a Models save, a tier, sizing), never a recheck: recheck invents no mapping
    (C2). An app with no such setting is reported, not skipped silently. {"app/key": "ok"}."""
    results = {}
    todo = {p: [a for a in apps if only is None or a == only] for p, apps in unlinked(con).items() if p in purposes}
    rows = current(con)
    for p, apps in todo.items():
        if rows[p]["value"] is None:
            continue
        for a in apps:
            app_row = registry.get(con, a)
            items = appstate.declared(json.loads(app_row["contract"])) if app_row else None
            key = next((s["key"] for s in items or []
                        if s.get("ref") == REF[p] and s.get("layer") == "instance"), None)
            if not key:
                results[f"{a}/{REF[p]}"] = "failed: no setting for it in the app's schema"
                continue
            central.create_holding(con, actor, a, key, REF[p])
            results[f"{a}/{key}"] = "ok"
    return results


# --- sizing -----------------------------------------------------------------

def ollama_models(endpoint: str, timeout: float = 3.0) -> tuple[list[str] | None, str]:
    """(model names, "") from Ollama's `/api/tags`, or (None, why) when it does not answer."""
    if not endpoint:
        return None, "no endpoint set"
    try:
        with urllib.request.urlopen(endpoint.rstrip("/") + "/api/tags", timeout=timeout) as r:
            doc = json.loads(r.read(1 << 20))
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except (OSError, ValueError) as e:
        return None, f"no answer ({type(e).__name__})"
    names = [m.get("name") for m in (doc.get("models") or []) if isinstance(m, dict) and m.get("name")]
    return sorted(names), ""


def held(model: str, have) -> bool:
    """Ollama lists an untagged pull as `name:latest`: `bge-m3` pulled is `bge-m3:latest` in
    `/api/tags`, so a bare-name test re-pulled it on every Apply and called it missing (2.86.1)."""
    return model in have or f"{model}:latest" in have


def propose(facts: dict | None, has_key: bool, ollama: str | None = None) -> tuple[str, str]:
    """(tier, why): the largest tier that fits `available - 8 GB`. With `ollama` given and
    empty there is no engine to run a local tier on, whatever the memory."""
    fallback = "external" if has_key else "off"
    avail = (facts or {}).get("mem_available")
    if not avail:
        return fallback, "the host's memory could not be read"
    fit = avail / 1e9 - RESERVE_GB
    gb = f"{avail / 1e9:.0f} GB available, {max(fit, 0):.0f} GB after the {RESERVE_GB} GB reserve"
    local = "full" if fit >= FULL_FROM_GB else "light" if fit >= LIGHT_FROM_GB else None
    if not local:
        return fallback, gb + ": too little for a local engine"
    if ollama == "":
        return fallback, gb + f", enough for {local}, but no Ollama endpoint is set"
    return local, gb


def rank(name: str) -> int:
    return TIER_NAMES.index(name) if name in TIER_NAMES else len(TIER_NAMES)


# --- the engine (S7a D5b) --------------------------------------------------------

ENGINE_APP, ENGINE_PRODUCT, ENGINE_PORT = "ai", "ollama", 11434
LOCAL_TIERS = ("full", "light")
# The light tier's cap (TIER_NEEDS) and one loaded model: it has no embedding model to keep
# beside the text one. Full keeps the catalogue's 28Gi and two.
LIGHT_PATCH = {ENGINE_APP: {"limits": {"memory": "8Gi"}, "env": {"OLLAMA_MAX_LOADED_MODELS": "1", "LLAMA_ARG_CACHE_RAM": "1024"}}}
ENGINE_WAIT_S = 600      # a first start after the image pull; ai's took ~5 min (op 55)
PULL_READ_S = 300        # between two lines of `/api/pull`; Ollama sends one per chunk
_engine = threading.Lock()
_state_lock = threading.Lock()
_state: dict = {"engine": "", "pulls": {}}


def needs(tier: str) -> list[str]:
    """The Ollama models a tier's rows name."""
    return sorted({v["model"] for v in tier_rows(tier, "-").values() if v["backend"] == "ollama"})


def engine_endpoint(con) -> str:
    """Where the catalogue's Ollama answers (deployed, or deployable because `ai` is no one's
    yet), or "" when this HMC cannot run one: the entry is missing or `ai` is someone else's."""
    from . import catalogue      # catalogue imports ops, which this module must not need at import
    doc = catalogue.entries().get(ENGINE_PRODUCT)
    if not doc or not doc.get("deploy") or doc.get("blocked_by"):
        return ""
    row = registry.get(con, ENGINE_APP)
    if ENGINE_APP in catalogue.taken(con) and not (row and row["state"] == "adapter"):
        return ""
    return f"http://{settings.get('ops.upstream', con)}:{ENGINE_PORT}"


def engine_state() -> dict:
    """{"engine": line, "pulls": {model: {state, status, completed, total, error}}, "running"}."""
    with _state_lock:
        return {"engine": _state["engine"], "pulls": {m: dict(p) for m, p in _state["pulls"].items()},
                "running": _engine.locked()}


def _note(engine: str | None = None, model: str | None = None, **pull) -> None:
    with _state_lock:
        if engine is not None:
            _state["engine"] = engine
        if model is not None:
            _state["pulls"].setdefault(model, {}).update(pull)


def start_engine(tier: str, endpoint: str, who: str) -> bool:
    """Deploy Ollama if this HMC should, then pull what the tier lacks, on one thread.
    False when nothing is to be done (not a local tier) or one is already running."""
    if tier not in LOCAL_TIERS or not endpoint:
        return False
    if not _engine.acquire(blocking=False):
        return False

    def body():
        try:
            run_engine(tier, endpoint, who)
        except Exception as e:      # the fold must not show a pull running forever
            _note(engine=f"internal error: {e!r}")
        finally:
            _engine.release()
    threading.Thread(target=body, name="ai-engine", daemon=True).start()
    return True


def _audit(who: str, action: str, target: str, detail: str) -> None:
    con = db.connect()
    try:
        db.audit(con, who, action, target, detail[:300])
    finally:
        con.close()


def run_engine(tier: str, endpoint: str, who: str) -> None:
    from . import catalogue
    with _state_lock:
        _state["engine"], _state["pulls"] = "", {}
    con = db.connect()
    try:
        deploy = ENGINE_APP not in catalogue.taken(con) and endpoint == engine_endpoint(con)
    finally:
        con.close()
    # An Ollama already answering there (a hand one HMC does not know) is used, not replaced.
    if deploy and ollama_models(endpoint)[0] is None:
        _note(engine="deploying Ollama (the image is about 3 GB)")
        line = catalogue.install_waiting(ENGINE_PRODUCT, who, LIGHT_PATCH if tier == "light" else None)
        _note(engine=line)
        if not catalogue.installed(line):
            return
    deadline = time.monotonic() + ENGINE_WAIT_S
    while True:
        tags, why = ollama_models(endpoint)
        if tags is not None:
            break
        if time.monotonic() > deadline:
            _note(engine=f"Ollama at {endpoint} does not answer: {why}")
            return
        time.sleep(5)
    missing = [m for m in needs(tier) if not held(m, tags)]
    for m in missing:
        _note(model=m, state="waiting")
    for m in missing:
        _note(model=m, state="pulling", status="starting")
        err = pull(endpoint, m, lambda st, done, total, m=m: _note(
            model=m, status=st, completed=done, total=total))
        _note(model=m, state="failed" if err else "done", error=err)
        _audit(who, "ai-pull", m, f"failed: {err}" if err else "pulled")
    apply_threads(endpoint, who)


def threads_auto() -> int:
    """Half the host's cores: the model gets them, the apps keep the rest."""
    return max(1, (os.cpu_count() or 2) // 2)


def threads(con) -> int:
    """The thread count every local model runs with: the operator's, else `threads_auto`."""
    v = settings.get("ai.threads", con)
    return int(v) if v else threads_auto()


def _post(endpoint: str, path: str, body: dict, timeout: float = 30) -> dict:
    req = urllib.request.Request(endpoint.rstrip("/") + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def set_threads(endpoint: str, model: str, n: int) -> tuple[bool, str]:
    """Write `num_thread` into the model's own defaults under its own name: (changed, why not). Ollama reads no thread count from its environment, and a request that names
    one reloads the model when it differs (563 s for the 30B on a busy host, 2026-11-28), so it is
    the model's default and no app sends it. A model whose default changes loads once more on its
    next request; writing the same value again changes nothing and reloads nothing."""
    try:
        shown = _post(endpoint, "/api/show", {"model": model})
        have = re.search(r"^num_thread\s+(\d+)", shown.get("parameters") or "", re.M)
        if have and int(have.group(1)) == n:
            return False, ""
        out = _post(endpoint, "/api/create", {"model": model, "from": model, "parameters": {"num_thread": n},
                                              "stream": False}, timeout=PULL_READ_S)
        return (True, "") if out.get("status") == "success" else (False, str(out.get("error") or out)[:200])
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except (OSError, ValueError) as e:
        return False, f"Ollama did not answer ({type(e).__name__})"


def apply_threads(endpoint: str, who: str) -> None:
    """Every model the endpoint holds gets the household's thread count; each change is audited."""
    if not endpoint:
        return
    con = db.connect()
    try:
        n = threads(con)
    finally:
        con.close()
    tags, _ = ollama_models(endpoint)
    for m in tags or ():
        changed, err = set_threads(endpoint, m, n)
        if changed or err:
            _audit(who, "ai-threads", m, f"failed: {err}" if err else f"{n} threads")


def pull(endpoint: str, model: str, progress) -> str:
    """Ollama's streamed `/api/pull`; `progress(status, completed, total)` per line.
    Returns "" on success, else Ollama's error or why the stream broke."""
    req = urllib.request.Request(endpoint.rstrip("/") + "/api/pull",
                                 data=json.dumps({"model": model, "stream": True}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=PULL_READ_S) as r:
            for raw in r:
                if not raw.strip():
                    continue
                doc = json.loads(raw)
                if doc.get("error"):
                    return str(doc["error"])[:200]
                progress(str(doc.get("status", ""))[:80], doc.get("completed"), doc.get("total"))
                if doc.get("status") == "success":
                    return ""
    except urllib.error.HTTPError as e:
        try:
            return str(json.loads(e.read(4096)).get("error") or f"HTTP {e.code}")[:200]
        except ValueError:
            return f"HTTP {e.code}"
    except (OSError, ValueError) as e:
        return f"the pull broke off ({type(e).__name__})"
    return "the stream ended before success"
