"""Reviewing the catalogue (docs/architecture.md): a job that asks the household's cloud model
which functions each model serves, and which popular models are worth adding.

Why: a picker lists the catalogue rows declaring its function, and the seed fixed those
declarations in code, so Images: structured extraction offered gpt-6.1-sol alone (operator,
2026-11-12). The review reclassifies what HMC can connect: the Ollama endpoint's models, the
Ollama library, and the models the OpenAI and Anthropic keys reach. The review runs on HMC's own
model (models.own, its row in By purpose) when that is a cloud model with its key held, else on
OpenAI's strongest held model as before. Gemini models come from the model feed and by hand (modelcat.add); the review does not
propose them.

The model proposes, a person accepts (hmkit blocks/llm.md). The job stores a proposal; nothing
reaches the catalogue until Apply. Every entry is checked first: a connectable backend, a plain
name, the five model functions only, a cloud model its provider's key lists, an Ollama model held or
present in the registry. A function a model is set to, for the household or an app, is never
removed. The image-search and OCR rows run inside the apps and are not reviewed.

What the review recommends per function is measured, not asked: the models that could serve it take
the model test (modeltest.py), and the cheapest that passes is the pick. A version is left out of the
test when the catalogue has a newer one of its line (modelnew.parse) for the function that is not
known to cost more, and a version older than one held is not proposed.

The schedule (`ai.review_auto`, `ai.review_every`) enqueues the same job in a calendar slot at
04:00: Monday, the 1st, the 1st of a quarter. The first tick only arms it, so an update does not
call a paid model on start, and a household with no cloud model to review with is skipped."""
from __future__ import annotations

import datetime
import json
import re
import sqlite3
import time
import urllib.error
import urllib.request

from . import db, house, jobs, ladder, modelcat, models, modeltest, settings

REVIEWED = ("text.extract", "text.label", "text.ask", "vision.describe", "vision.extract")
BACKENDS = ("ollama", "openai", "anthropic")   # what the review proposes
MAX_NEW = 8                            # new models per review: a picker stays one screen
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")
CALL_S = 300                           # the reviewer's answer
HOUR = 4                               # the slot's local hour
LAST = "ai.review_last"                # when the schedule last enqueued (or was armed), epoch s
DONE = "ai.review_done"                # the job whose proposal was applied or discarded
OPENAI_MODELS = "https://api.openai.com/v1/models"
ANTHROPIC_MODELS = "https://api.anthropic.com/v1/models?limit=1000"
GEMINI_MODELS = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000"
REGISTRY = "https://registry.ollama.ai/v2/{repo}/manifests/{tag}"
# Not a chat model: what the key lists besides them, which the review cannot use.
NOT_CHAT = re.compile(r"embed|tts|whisper|dall-e|audio|realtime|transcribe|moderation|image|search|babbage|davinci|codex")

SYSTEM = (
    "You keep a household server's catalogue of AI models. Each model serves some of these functions; a picker "
    "offers a model only for the functions listed for it. For each catalogue model given, list every function it "
    "does well enough for a household: a vision function only if the model reads images, extraction only if it "
    "returns reliable structured JSON. Then propose at most 8 popular models worth adding that are not in the "
    "catalogue: Ollama library models that run on a CPU server with about 24 GB of memory for models, OpenAI "
    "models from the given list of models the OpenAI key can use, and Anthropic (Claude) models from the given "
    "list the Anthropic key can use; none from a provider whose list is empty. Use exact Ollama library names "
    "with a tag and exact model ids. Give one short reason per model. For each OpenAI or Anthropic model, give "
    "its list price in US dollars per million input "
    "tokens and per million output tokens; null when you do not know it, and null for Ollama models."
)
SCHEMA = {
    "type": "object",
    "properties": {"models": {"type": "array", "items": {
        "type": "object",
        "properties": {"model": {"type": "string"}, "backend": {"type": "string", "enum": list(BACKENDS)},
                       "functions": {"type": "array", "items": {"type": "string", "enum": list(REVIEWED)}},
                       "reason": {"type": "string"},
                       "price_in": {"type": ["number", "null"]}, "price_out": {"type": ["number", "null"]}},
        "required": ["model", "backend", "functions", "reason", "price_in", "price_out"]}}},
    "required": ["models"],
}
DEADLINE = 90 * 60                     # seconds: the test of a local model takes minutes per job


def reviewer(con):
    """(label, ask) of the model that reviews, or None: HMC's own model when it is a cloud one whose
    key is held, else OpenAI with the household's cloud model for pictures (sol by default), the
    strongest one HMC holds."""
    own = house.cloud(con, models.own(con), CALL_S)
    if own:
        return own
    key = house.openai_key(con)
    if not key:
        return None
    v = (models.current(con)["vision.extract"] or {}).get("value") or {}
    m = v["model"] if v.get("backend") == "openai" and v.get("model") else models.CLOUD_VISION
    return (m, lambda s, u, sc, k=key, m=m: house._openai(k, m, s, u, sc, CALL_S))


def reviewer_name(con) -> str:
    """The reviewing model's name for a page, empty when there is none."""
    r = reviewer(con)
    return r[0] if r else ""


def _get(url: str, headers: dict, timeout: float = 20) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(4 << 20)
    except urllib.error.HTTPError as e:
        return e.code, b""
    except (urllib.error.URLError, OSError):
        return 0, b""


def openai_models(key: str) -> list[str] | None:
    """The chat models the key lists, or None when OpenAI does not answer."""
    status, body = _get(OPENAI_MODELS, {"Authorization": f"Bearer {key}"})
    if status != 200:
        return None
    try:
        ids = [m.get("id") for m in json.loads(body).get("data", []) if isinstance(m, dict)]
    except ValueError:
        return None
    return sorted(i for i in ids if isinstance(i, str) and not NOT_CHAT.search(i))


def anthropic_models(key: str) -> list[str] | None:
    """The Claude models the key lists, or None when Anthropic does not answer."""
    status, body = _get(ANTHROPIC_MODELS, {"x-api-key": key, "anthropic-version": "2023-06-01"})
    if status != 200:
        return None
    try:
        ids = [m.get("id") for m in json.loads(body).get("data", []) if isinstance(m, dict)]
    except ValueError:
        return None
    return sorted(i for i in ids if isinstance(i, str))


def gemini_models(key: str) -> list[str] | None:
    """The Gemini models the key lists that answer generateContent, or None when Google does not
    answer. Google names them `models/<id>`; the id is the part after it."""
    status, body = _get(GEMINI_MODELS, {"x-goog-api-key": key})
    if status != 200:
        return None
    try:
        rows = [m for m in json.loads(body).get("models", []) if isinstance(m, dict)]
    except ValueError:
        return None
    return sorted(m["name"].removeprefix("models/") for m in rows if isinstance(m.get("name"), str)
                  and "generateContent" in (m.get("supportedGenerationMethods") or []))


LISTS = {"openai": openai_models, "anthropic": anthropic_models, "gemini": gemini_models}


def in_registry(model: str) -> bool:
    """Whether the Ollama library has this name and tag (a manifest answers 200)."""
    name, _, tag = model.partition(":")
    repo = name if "/" in name else f"library/{name}"
    status, _ = _get(REGISTRY.format(repo=repo, tag=tag or "latest"),
                     {"Accept": "application/vnd.docker.distribution.manifest.v2+json"})
    return status == 200


_held = models.held


def catalogue(con) -> dict:
    """{(model, backend): purposes} with a review's purposes over the seed's."""
    return {(r["model"], r["backend"]): json.loads(r["review_purposes_json"] or r["purposes_json"])
            for r in con.execute("SELECT model, backend, purposes_json, review_purposes_json FROM models_catalogue "
                                 "WHERE removed_at IS NULL")}


def removed(con) -> set[tuple[str, str]]:
    """{(model, backend)} the household removed (docs/architecture.md 3): never proposed again."""
    return {(r["model"], r["backend"]) for r in con.execute(
        "SELECT model, backend FROM models_catalogue WHERE removed_at IS NOT NULL")}


def in_use(con) -> set[tuple[str, str, str]]:
    """{(model, backend, purpose)} set for the household or an app: a review never takes these away."""
    out = set()
    for p, row in models.current(con).items():
        v = row["value"] or {}
        if v.get("model"):
            out.add((v["model"], v["backend"], p))
    for (_, p), o in models.overrides(con).items():
        v = o["value"] or {}
        if v.get("model"):
            out.add((v["model"], v["backend"], p))
    return out


def prices(con) -> dict[tuple[str, str], tuple[float, float]]:
    """{(model, backend): (in, out)} of the priced cloud rows."""
    return {(r["model"], r["backend"]): (r["price_in"], r["price_out"]) for r in con.execute(
        "SELECT model, backend, price_in, price_out FROM models_catalogue WHERE removed_at IS NULL "
        "AND price_in IS NOT NULL AND price_out IS NOT NULL")
        if r["backend"] in modelcat.PROVIDER_OF}


def retiring(con) -> set[tuple[str, str]]:
    """{(model, backend)} with a shutdown date: never the newer version a recommendation moves to."""
    return {(r["model"], r["backend"]) for r in con.execute(
        "SELECT model, backend FROM models_catalogue WHERE COALESCE(retires_on, '')<>''")}


def unpriced(con) -> set[tuple[str, str]]:
    """{(model, backend)} of the cloud rows without a price: the only rows a review may price."""
    return {(r["model"], r["backend"]) for r in con.execute(
        "SELECT model, backend FROM models_catalogue WHERE removed_at IS NULL AND (price_in IS NULL OR price_out IS NULL)")
        if r["backend"] in modelcat.PROVIDER_OF}


def _price(m: dict) -> list[float] | None:
    """[in, out] USD per million tokens when the answer gives both in modelcat's range, else None."""
    try:
        p = [float(m.get("price_in")), float(m.get("price_out"))]
    except (TypeError, ValueError):
        return None
    return p if all(0 < v <= 1000 for v in p) else None


def _newer(model: str, backend: str, rows) -> list[str]:
    """The models of `rows` ({(model, backend)}) that are a newer version of `model`'s line, newest first."""
    from . import modelnew      # late: it imports this module
    p = modelnew.parse(backend, model)
    if not p:
        return []
    line = [(q[1], m) for m, b in rows if b == backend and (q := modelnew.parse(b, m)) and q[0] == p[0] and q[1] > p[1]]
    return [m for _, m in sorted(line, reverse=True)]


def candidates(con, after: dict, listed: dict, have: list[str] | None, price: dict, lo: dict, used: set,
               now: int | None = None) -> tuple[list[dict], dict]:
    """([{model, backend, function, price}] the test takes, {(model, backend, function): why one is left
    out}). after: {(model, backend): functions} once the proposal is applied; listed: {provider: the
    ids its key lists, or None}; used: `in_use`. A model no key reaches, or not pulled, is not a choice
    and is not mentioned."""
    now, ending, out, why = now or int(time.time()), retiring(con), [], {}
    limit = {b: ladder.over(con, b, now) for b in listed}
    for (m, b), fns in after.items():
        for p in (p for p in REVIEWED if p in fns):
            w, k = {"model": m, "backend": b, "function": p, "price": None}, (m, b, p)
            if b == "ollama":
                if have and _held(m, have):
                    out.append(w)
                    if not lo.get(p) and k not in used:
                        why[k] = "runs on this server: tested when the function uses it or is local only"
                continue
            if lo.get(p) or m not in (listed.get(b) or ()) or (m, b) in ending:
                continue
            mine = price.get((m, b))
            rows = [r for r, ps in after.items() if p in ps and r not in ending and r[0] in (listed.get(b) or ())]
            if any(not (mine and (n := price.get((x, b))) and (n[0] > mine[0] or n[1] > mine[1])) for x in _newer(m, b, rows)):
                continue
            out.append({**w, "price": mine})
            if not mine:
                why[k] = "no price"
            elif limit.get(b):
                why[k] = "its provider is at the monthly limit"
    return out, why


def check(answer: dict, cat: dict, have: list[str] | None, openai_ids: list[str] | None, used: set,
          exists=in_registry, bare: set = frozenset(), gone: set = frozenset(),
          anthropic_ids: list[str] | None = None) -> dict:
    """The model's answer, checked, as {changes, dropped}. Pure apart from `exists` (the registry).
    `openai_ids`, `anthropic_ids`: what each key lists, None without a key or an answer.
    `bare`: the catalogue rows without a price (`unpriced`). A new cloud model, or one of those,
    carries the reviewer's price estimate; a price the household holds is never proposed over.
    Why: an applied review added gpt-4o and three more as rows without a price, so the overview
    said "no price" for every function of each."""
    changes, dropped, new = [], [], 0
    seen, listed = set(), {"openai": openai_ids, "anthropic": anthropic_ids}
    for m in (answer.get("models") or [])[:60]:
        if not isinstance(m, dict):
            continue
        model, backend = str(m.get("model") or "").strip(), m.get("backend")
        why = str(m.get("reason") or "")[:200]
        price = _price(m) if backend in listed else None
        fns = [f for f in (m.get("functions") or []) if f in REVIEWED]
        key = (model, backend)
        if key in seen:
            continue
        seen.add(key)
        if backend not in BACKENDS or not NAME.fullmatch(model):
            dropped.append({"model": model[:80], "backend": str(backend)[:20], "why": "not a model HMC can connect"})
            continue
        if backend in listed and listed[backend] is None:
            who = modelcat.PROVIDER_NAME[backend]
            dropped.append({"model": model, "backend": backend, "why": f"no {who} key, or it did not answer"})
            continue
        if backend == "ollama" and have is None:
            dropped.append({"model": model, "backend": backend, "why": "no Ollama endpoint answers"})
            continue
        if key in gone:
            dropped.append({"model": model, "backend": backend, "why": "removed by the household; Add brings it back"})
            continue
        old = cat.get(key)
        if old is None:
            if backend in listed and model not in listed[backend]:
                dropped.append({"model": model, "backend": backend, "why": "the key does not list it"})
                continue
            if backend == "ollama" and not _held(model, have) and not exists(model):
                dropped.append({"model": model, "backend": backend, "why": "not in the Ollama library"})
                continue
            if newer := _newer(model, backend, cat):
                dropped.append({"model": model, "backend": backend, "why": f"older than {newer[0]}, which the catalogue has"})
                continue
            if not fns:
                continue
            if new >= MAX_NEW:
                dropped.append({"model": model, "backend": backend, "why": f"more than {MAX_NEW} new models"})
                continue
            new += 1
            changes.append({"model": model, "backend": backend, "new": True, "purposes": fns,
                            "add": fns, "remove": [], "kept": [], "reason": why, "price": price})
            continue
        other = [p for p in old if p not in REVIEWED]     # embed.image, ocr: not the reviewer's
        kept = [p for p in old if p in REVIEWED and p not in fns and (model, backend, p) in used]
        want = other + [p for p in REVIEWED if p in fns or p in kept]
        add = [p for p in want if p not in old]
        remove = [p for p in old if p not in want]
        price = price if key in bare else None
        if add or remove or price:
            changes.append({"model": model, "backend": backend, "new": False, "purposes": want,
                            "add": add, "remove": remove, "kept": kept, "reason": why, "price": price})
    return {"changes": changes, "dropped": dropped}


# --- the job ------------------------------------------------------------------------------

def run(ctx):
    con = ctx.con
    picked = reviewer(con)
    if not picked:
        raise jobs.Failure("No cloud model to review with: set HMC's row in Models, By purpose to a cloud "
                           "model, or hold an OpenAI key (Settings, AI tokens).")
    who, asker = picked
    ctx.progress("Reading what HMC can connect", 0, 4)
    have, _ = models.ollama_models(settings.get("ai.ollama", con))
    key = house.openai_key(con)
    openai_ids = openai_models(key) if key else None
    if key and openai_ids is None:
        raise jobs.Failure("OpenAI did not list the models the key reaches.")
    held = house.key(con, "anthropic")
    anthropic_ids = anthropic_models(held) if held else None
    gem = house.key(con, "gemini")
    listed = {"openai": openai_ids, "anthropic": anthropic_ids, "gemini": gemini_models(gem) if gem else None}
    cat = catalogue(con)
    rows = models.current(con)
    lo = {p: rows[p]["local_only"] for p in REVIEWED}
    ask = {"functions": {p: models.JOBS[p] for p in REVIEWED},
           "catalogue": [{"model": m, "backend": b, "functions": [p for p in ps if p in REVIEWED]}
                         for (m, b), ps in cat.items() if b in BACKENDS],
           "ollama_held": have or [], "openai_available": (openai_ids or [])[:120],
           "anthropic_available": (anthropic_ids or [])[:120]}
    ctx.progress(f"Asking {who}", 1, 4)
    try:
        answer = asker(SYSTEM, json.dumps(ask), SCHEMA)
    except house.Unavailable as e:
        raise jobs.Failure(f"{who} did not answer: {e}") from None
    ctx.check()
    ctx.progress("Checking the answer", 2, 4)
    used = in_use(con)
    out = check(answer, cat, have, openai_ids, used, bare=unpriced(con), gone=removed(con), anthropic_ids=anthropic_ids)
    after = {**cat, **{(c["model"], c["backend"]): c["purposes"] for c in out["changes"]}}
    price = {**{(c["model"], c["backend"]): c["price"] for c in out["changes"] if c["price"]}, **prices(con)}
    wanted, why = candidates(con, after, listed, have, price, lo, used)
    take = [w for w in wanted if (w["model"], w["backend"], w["function"]) not in why]
    left, spent = modeltest.run(ctx, take, {"openai": key, "anthropic": held, "gemini": gem}, settings.get("ai.ollama", con), 3, 4)
    watts = {r["model"]: r["watts"] for r in modelcat.view(con)["rows"] if r["backend"] == "ollama"}
    kwh, cur = settings.get("ai.kwh_price", con), settings.get("ai.currency", con)

    def local_cost(m: str, seconds: float) -> str | None:
        amount, _ = modelcat.local_cost(seconds, watts.get(m), float(kwh) if kwh else None)
        return None if amount is None else modelcat.money(amount, cur)
    recommend = modeltest.recommend(wanted, modeltest.results(con), {**why, **left}, local_cost)
    ctx.progress("Proposed", 4, 4)
    return {"at": time.strftime("%Y-%m-%d"), "reviewer": who, **out, "recommend": recommend, "spent": round(spent, 2)}


def publish(ctx, result):
    """Nothing: the proposal waits for Apply (module docstring)."""


# --- the proposal -------------------------------------------------------------------------

def _meta(con, key: str) -> str | None:
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def _put(con, key: str, value: str) -> None:
    con.execute("INSERT INTO settings(key, value, at, by) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at, by=excluded.by",
                (key, value, int(time.time()), "hmc"))


def pending(con) -> dict | None:
    """The newest finished review's job while it proposes changes and was neither applied nor discarded."""
    row = con.execute("SELECT * FROM jobs WHERE kind='modelreview' AND state='succeeded' "
                      "ORDER BY created DESC, rowid DESC LIMIT 1").fetchone()
    job = jobs.view(row)
    if not job or job["id"] == _meta(con, DONE) or not (job["result"] or {}).get("changes"):
        return None
    return job


def newest(con) -> dict | None:
    """The newest finished review's job, applied or not: its recommendations stay shown."""
    return jobs.view(con.execute("SELECT * FROM jobs WHERE kind='modelreview' AND state='succeeded' "
                                 "ORDER BY created DESC, rowid DESC LIMIT 1").fetchone())


def recommended(con, view: dict) -> dict:
    """{function: (backend, model)}: the newest review's pick per function, while the catalogue
    lists that model for it (an unapplied proposal's new model is not marked). The by-purpose
    table marks it; choosing it stays a person's act (hmkit blocks/llm.md)."""
    job = newest(con)
    listed = {(r["backend"], r["model"]): r["purposes"] for r in view["rows"]}
    out = {}
    for p, rec in ((job or {}).get("result") or {}).get("recommend", {}).items():
        if not rec.get("tested") or not rec["pick"]:       # an opinion of an older review, or nothing passed
            continue
        key = (rec["pick"]["backend"], rec["pick"]["model"])
        if p in listed.get(key, ()):
            out[p] = key
    return out


def apply(con, actor: str, jid: str) -> int:
    """Write the proposal of job `jid` into the catalogue. Returns the models changed."""
    job = pending(con)
    if not job or job["id"] != jid:
        raise ValueError("This proposal is no longer open.")
    used, cat, n = in_use(con), catalogue(con), 0
    gone = removed(con)
    for c in job["result"]["changes"]:
        key = (c["model"], c["backend"])
        if key in gone:         # removed after the review ran: Add brings it back, not a proposal
            continue
        # In use now, though not when the review ran: still never removed.
        want = c["purposes"] + [p for p in cat.get(key, []) if p not in c["purposes"] and (*key, p) in used]
        if key not in cat:
            con.execute("INSERT OR IGNORE INTO models_catalogue(model, backend, purposes_json, review_purposes_json) "
                        "VALUES (?,?,?,?)", (c["model"], c["backend"], json.dumps(want), json.dumps(want)))
        else:
            con.execute("UPDATE models_catalogue SET review_purposes_json=? WHERE model=? AND backend=?",
                        (json.dumps(want), *key))
        if c.get("price"):          # only where no price is held: the household's own price wins
            con.execute("UPDATE models_catalogue SET price_in=?, price_out=?, price_unit=?, price_as_of=? "
                        "WHERE model=? AND backend=? AND (price_in IS NULL OR price_out IS NULL)",
                        (*c["price"], f"USD per {modelcat.PRICE_PER // 1_000_000}M tokens",
                         job["result"]["at"], *key))
        n += 1
    _put(con, DONE, jid)
    db.audit(con, actor, "models.review-applied", jid, f"{n} models")
    return n


def discard(con, actor: str, jid: str) -> None:
    job = pending(con)
    if not job or job["id"] != jid:
        raise ValueError("This proposal is no longer open.")
    _put(con, DONE, jid)
    db.audit(con, actor, "models.review-discarded", jid)


# --- the schedule -------------------------------------------------------------------------

def slot_start(every: str, now: float) -> float:
    """The start of the current period at 04:00 local: Monday (weekly), the 1st (monthly), the
    1st of January, April, July or October (quarterly). Calendar slots, like space.slot_start."""
    t = datetime.datetime.fromtimestamp(now)
    day = t.date()
    if every == "weekly":
        day -= datetime.timedelta(days=day.weekday())
    elif every == "quarterly":
        day = day.replace(month=(day.month - 1) // 3 * 3 + 1, day=1)
    else:
        day = day.replace(day=1)
    start = datetime.datetime.combine(day, datetime.time(HOUR))
    if start > t:      # before 04:00 on the slot's day: the previous period
        return slot_start(every, (start - datetime.timedelta(days=1)).timestamp())
    return start.timestamp()


def next_at(auto: str, every: str, now: float) -> float | None:
    """When the scheduled review comes next; None when it is off."""
    if auto != "on":
        return None
    # A little more than one period on, and back to the start of that one.
    ahead = {"weekly": 7, "quarterly": 93}.get(every, 32)
    return slot_start(every, slot_start(every, now) + ahead * 86400 + 7200)


def due(auto: str, every: str, last: float | None, now: float) -> bool:
    """`last` None means never armed: not due (the tick arms it)."""
    return auto == "on" and last is not None and last < slot_start(every, now)


def tick(now: float | None = None) -> None:
    now = time.time() if now is None else now
    try:
        con = db.connect(create=False)
    except sqlite3.OperationalError:
        return
    try:
        auto, every = settings.get("ai.review_auto", con), settings.get("ai.review_every", con)
        raw = _meta(con, LAST)
        last = float(raw) if raw else None
        if auto == "on" and last is None:
            _put(con, LAST, str(now))
        elif due(auto, every, last, now) and reviewer(con):
            _put(con, LAST, str(now))       # before: a failure waits for the next slot
            try:
                jobs.enqueue(con, "modelreview", "catalogue", jobs.SCHEDULED, {})
            except ValueError:
                pass                        # one is already queued or running
    finally:
        con.close()


def attention_items(con) -> list[dict]:
    """A proposal waiting for Apply, and a scheduled review that failed (until a later one runs)."""
    from . import attention
    out = []
    job = pending(con)
    if job:
        n = len(job["result"]["changes"])
        out.append(attention._item(f"modelreview:{job['id']}", "yellow",
                                   f"The catalogue review proposes {n} model changes.", "/_hmc/admin/tasks/modelreview",
                                   "Models", "Review waiting", "Apply or discard it on the review page.",
                                   [attention.fact("Reviewed by", job["result"].get("reviewer", ""))]))
    last = jobs.view(con.execute("SELECT * FROM jobs WHERE kind='modelreview' ORDER BY created DESC, rowid DESC "
                                 "LIMIT 1").fetchone())
    if last and last["state"] == "failed" and last["actor"] == jobs.SCHEDULED:
        out.append(attention._item(f"modelreview-failed:{last['id']}", "yellow",
                                   "The scheduled catalogue review failed.", "/_hmc/admin/tasks/modelreview",
                                   "Models", "Review failed", last["error"] or ""))
    return out
