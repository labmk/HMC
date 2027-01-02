"""The model feed (HMC#512): new cloud models, prices and retirements from a published file.

No provider publishes end dates as a feed or an API, so before this a retirement reached HMC only
as a pasted notice (retire.py) and a new model or a price only with an HMC release (modelcat.SEED).
The feed is `models.json` in the `hmmodels` repo (schema hm-models/1, its README); HMC reads it by
URL (`ai.model_feed`, by default that repo on GitHub, empty = off), once a day on the tick loop and on Save.

A changed file (its sha256 differs from the last applied one):
 - adds a model the catalogue lacks, with the feed's functions and price;
 - updates a price whose `as_of` is newer than the row's, so a household's own later price stays;
 - takes the results of the model test in `tests` (modeltest.take), which replace the cloud results held;
 - notes each `retires_on` through retire.note, as a pasted notice does, so Needs attention and
   the switch on the day run unchanged. A feed replacement is used only when the row has none:
   the person's choice wins.
It never removes a model, revives one the household removed, or clears a date: a model missing from
the feed, or with `retires_on` null, says nothing. Only a
function on Automatic follows the results (models.settle); every other choice stays.
A failed fetch is shown on the Models page, not alerted.
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.request

from . import config, db, modelcat, models, modelreview, modeltest, retire, settings

KEY = "ai.model_feed"
STATE = "ai.model_feed_state"     # JSON: version, sha, fetched (epoch s), error, changed
SCHEMA = "hm-models/1"
EVERY = 86400                     # one fetch a day; the tick runs every few minutes
LIMIT = 1_000_000                 # bytes read: the file is a few kB
BACKENDS = ("openai", "anthropic", "gemini")   # the cloud backends HMC connects (modelcat.ADDABLE minus ollama)
ACTOR = retire.ACTOR


def state(con) -> dict:
    row = con.execute("SELECT value FROM settings WHERE key=?", (STATE,)).fetchone()
    try:
        return json.loads(row["value"]) if row else {}
    except ValueError:
        return {}


def _save(con, s: dict) -> None:
    con.execute("INSERT INTO settings(key, value, at, by) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at, by=excluded.by",
                (STATE, json.dumps(s), int(time.time()), ACTOR))


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": f"HMC/{config.VERSION}",
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("the feed is larger than 1 MB")
    return raw


def parse(raw: bytes) -> dict:
    """The document, checked enough to apply safely; hmmodels' own CI checks the rest."""
    try:
        doc = json.loads(raw)
    except ValueError:
        raise ValueError("the feed is not JSON") from None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise ValueError(f"the feed is not {SCHEMA}")
    if not isinstance(doc.get("models"), list):
        raise ValueError("the feed has no models list")
    for m in doc["models"]:
        if not (isinstance(m, dict) and isinstance(m.get("provider"), str) and isinstance(m.get("id"), str)
                and isinstance(m.get("functions"), list)):
            raise ValueError("a feed model lacks provider, id or functions")
    return doc


def _price(m: dict) -> tuple | None:
    p = m.get("price")
    if not isinstance(p, dict):
        return None
    try:
        p_in, p_out, cur, at = float(p["in"]), float(p["out"]), str(p["currency"]), str(p["as_of"])
    except (KeyError, TypeError, ValueError):
        return None
    if cur not in modelcat.CURRENCY_SYMBOLS or not settings._DATE.match(at):
        return None
    return p_in, p_out, f"{cur} per {modelcat.PRICE_PER // 1_000_000}M tokens", at


def _cache_price(m: dict) -> tuple:
    """(cache read, cache write) per million tokens, None where the feed does not say."""
    return tuple(float(v) if isinstance(v := m["price"].get(k), (int, float)) and not isinstance(v, bool) and v >= 0
                 else None for k in ("cache_read", "cache_write"))


def apply(con, doc: dict) -> list[str]:
    """Apply one feed document; returns a line per change (empty: nothing changed)."""
    lines = []
    ours = [m for m in doc["models"] if m["provider"] in BACKENDS and modelreview.NAME.fullmatch(m["id"])]
    for m in ours:
        backend, model = m["provider"], m["id"]
        row = con.execute("SELECT * FROM models_catalogue WHERE backend=? AND model=?", (backend, model)).fetchone()
        if row and row["removed_at"]:
            continue                  # the household removed it; the feed does not bring it back
        price = _price(m)
        if not row:
            fns = [p for p in modelcat.ADD_FUNCTIONS if p in m["functions"]]
            if not fns:
                continue
            con.execute("INSERT INTO models_catalogue(model, backend, purposes_json, review_purposes_json) "
                        "VALUES (?,?,?,?)", (model, backend, json.dumps(fns), json.dumps(fns)))
            db.audit(con, ACTOR, "models.catalogue-add", model, f"{backend}: {', '.join(fns)} (model feed)")
            lines.append(f"{model} added")
        if price and (not row or price[3] > (row["price_as_of"] or "")):
            con.execute("UPDATE models_catalogue SET price_in=?, price_out=?, price_unit=?, price_as_of=?, "
                        "price_cache_read=?, price_cache_write=? WHERE backend=? AND model=?",
                        (*price, *_cache_price(m), backend, model))
            if row:
                db.audit(con, ACTOR, "models.price", model, f"{price[0]} / {price[1]} {price[2]} as of {price[3]} (model feed)")
                lines.append(f"{model} price as of {price[3]}")
    for m in ours:                    # after the adds: a replacement may be a model added above
        on = m.get("retires_on")
        if not on:
            continue
        backend, model = m["provider"], m["id"]
        row = retire._row(con, backend, model)
        if not row:
            continue
        before = (row["retires_on"], row["replacement"])
        rep = None if row["replacement"] else (m.get("replacement") or None)
        try:
            retire.note(con, ACTOR, backend, model, on, rep)
        except ValueError:
            retire.note(con, ACTOR, backend, model, on)   # the replacement is not usable here: date only
        after = retire._row(con, backend, model)
        if (after["retires_on"], after["replacement"]) != before:
            lines.append(f"{model} shuts down on {on}")
    return lines


def poll(con, now: float | None = None, force: bool = False, get=fetch) -> dict:
    """Fetch and apply when due (or forced). Returns the stored state."""
    now = time.time() if now is None else now
    url = settings.get(KEY, con)
    s = state(con)
    if not url or (not force and s.get("fetched") is not None and now - s["fetched"] < EVERY):
        return s
    s["fetched"] = int(now)
    try:
        raw = get(url)
        doc = parse(raw)
        sha = hashlib.sha256(raw).hexdigest()
        known = sorted(modeltest.EXAM)
        if sha != s.get("sha") or s.get("known") != known:      # applied by an HMC that did not know a test in it
            lines = apply(con, doc)
            if isinstance(doc.get("tests"), list):
                s["tests"] = modeltest.take(con, doc["tests"])
            else:
                s.setdefault("tests", 0)
            s.update(sha=sha, known=known, version=str(doc.get("version", "")), changed=lines)
        s["error"] = ""
    except Exception as exc:      # an unreachable or malformed feed changes nothing
        s["error"] = str(exc) or type(exc).__name__
    _save(con, s)
    return s


def tick(force: bool = False) -> None:
    """The daily poll on the tick loop, then the rows on Automatic (models.settle), which a new result, key
    or app may move; force=True is Save and fetch (its own connection: it runs
    in a worker thread)."""
    try:
        con = db.connect(create=False)
    except Exception:
        return
    try:
        poll(con, force=force)
        models.settle(con)
    finally:
        con.close()
