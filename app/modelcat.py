"""The model catalogue and its three ratings (docs/architecture.md#339).

One row per model HMC can run or a held key reaches, rated three ways so the household can
compare them side by side: **capability** per function (the measured figure with its metric and
date, else "unmeasured"), **privacy** ("on this host", "cloud, key held", "off") and **cost per
1000 jobs** in the household currency (`ai.currency`). This module only reads and rates; it
changes nothing an app reads (Part B does that). `app/catalogue.py` is the app
catalogue (what HMC can deploy), a different thing.

Cost:
 - cloud: price per million tokens x the typical tokens of one job of that function (`TOKENS`,
   stated on the page: a guess the household can read and correct in its head, not a meter);
 - local: seconds per job x watts x price per kWh / 3.6e6, for 1000 jobs. A row without both
   measurements says "not measured", never 0 (a free model is a claim, an unmeasured one is not).
A stored price is in the currency it was entered in. A currency change does not convert it (no
exchange rate is guessed): the row says so and asks for a new price.
"""
from __future__ import annotations

import json
import re
import time

from . import central, db, models, settings

CURRENCY_SYMBOLS = {"EUR": "€", "USD": "$"}
# Typical tokens of one cloud job, (in, out), per function. Only functions a cloud row can serve.
# Why constants: a price per million tokens means nothing to a household until it is turned into
# "a document" or "a label"; these are the round figures that turn it, and the page prints them.
TOKENS = {
    "text.extract": (1500, 400), "text.label": (300, 40), "text.ask": (2500, 300),
    "vision.describe": (1000, 150), "vision.extract": (1500, 600),
}
PRICE_PER = 1_000_000                 # tokens a stored price is per
SEEDED = "2026-11-06"                 # the date the seeded cloud prices are an estimate as of
MEASURED = "2026-10-08"               # the S8b measurement (models.py constants, docs/architecture.md)
PROVIDER_OF = {"openai": "openai", "anthropic": "anthropic", "gemini": "gemini"}


LOWER_IS_BETTER = {"CER"}            # every other metric (P@10, tok/s) is better higher


def rank(cap: dict | None) -> tuple:
    """Sort key for one capability, best first: measured before unmeasured, then by the first
    figure in the value in the metric's direction ("0.71 en / 0.70 ru" sorts by 0.71)."""
    m = re.search(r"\d+(?:\.\d+)?", (cap or {}).get("value", ""))
    if not m:
        return (1, 0.0)
    v = float(m.group())
    return (0, v if cap["metric"] in LOWER_IS_BETTER else -v)


def _cap(metric: str, value: str, *purposes: str) -> dict:
    return {p: {"metric": metric, "value": value} for p in purposes}


_TEXT = ("text.extract", "text.label", "text.ask")
# model, backend, purposes, capability {purpose: {metric, value}}, price in/out (cloud, USD per
# million tokens: an estimate as of SEEDED, editable on the page), s/job, measured_at.
# s/job is a column of the row, so it is seeded only where a constant measures it (SigLIP2).
SEED = [
    (models.SIGLIP2, "onnx", ["embed.image"], _cap("P@10", "0.71 en / 0.70 ru", "embed.image"),
     None, None, models.EMBED_S_PER_ITEM, MEASURED),
    (models.CLIP, "onnx", ["embed.image"], _cap("P@10", "0.65 en / 0.08 ru", "embed.image"),
     None, None, None, MEASURED),
    (models.PPOCR, "onnx", ["ocr"], _cap("CER", "0.23", "ocr"), None, None, None, MEASURED),
    (models.TESSERACT, "onnx", ["ocr"], _cap("CER", "0.39", "ocr"), None, None, None, MEASURED),
    (models.QWEN3, "ollama", list(_TEXT), _cap("tok/s", "8.4-9.1", *_TEXT), None, None, None, MEASURED),
    (models.QWEN25, "ollama", list(_TEXT), _cap("tok/s", "4.1", *_TEXT), None, None, None, MEASURED),
    (models.VLM, "ollama", ["vision.describe"], {}, None, None, None, ""),
    (models.BGE_M3, "ollama", ["embed.text"], {}, None, None, None, ""),
    (models.CLOUD_TEXT, "openai", list(_TEXT), {}, 0.40, 1.60, None, ""),
    (models.CLOUD_VISION, "openai", ["vision.describe", "vision.extract"], {}, 2.00, 8.00, None, ""),
]


def init(con) -> None:
    """The table, and the rows the code knows. Seeding never touches what the household owns
    (price, as-of, s/job, watts): those are written once, at the row's first insert. What the
    code measured (purposes, capability, date) is refreshed, so a corrected figure reaches an
    installation that already has the row."""
    con.execute("""CREATE TABLE IF NOT EXISTS models_catalogue (
        model TEXT NOT NULL, backend TEXT NOT NULL,
        purposes_json TEXT NOT NULL DEFAULT '[]', capability_json TEXT NOT NULL DEFAULT '{}',
        price_in REAL, price_out REAL, price_unit TEXT NOT NULL DEFAULT '', price_as_of TEXT NOT NULL DEFAULT '',
        s_per_job REAL, watts REAL, watts_source TEXT NOT NULL DEFAULT '', measured_at TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (model, backend))""")
    # Part D: the date of the cost measurement, apart from measured_at (the capability's date,
    # which the seed refreshes at every start).
    if "cost_measured_at" not in {r[1] for r in con.execute("PRAGMA table_info(models_catalogue)")}:
        con.execute("ALTER TABLE models_catalogue ADD COLUMN cost_measured_at TEXT NOT NULL DEFAULT ''")
    # docs/architecture.md: an applied review's functions win over the seed's, which the
    # loop below keeps refreshing in purposes_json. NULL: never reviewed.
    if "review_purposes_json" not in {r[1] for r in con.execute("PRAGMA table_info(models_catalogue)")}:
        con.execute("ALTER TABLE models_catalogue ADD COLUMN review_purposes_json TEXT")
    # docs/architecture.md 3: a removed row is kept, dated, and hidden, so the seed's INSERT OR
    # IGNORE below does not bring it back at the next start and a review does not propose it again.
    if "removed_at" not in {r[1] for r in con.execute("PRAGMA table_info(models_catalogue)")}:
        con.execute("ALTER TABLE models_catalogue ADD COLUMN removed_at TEXT")
    # HMC#713: cached prompt tokens per million; NULL, they cost what other input costs.
    for col in ("price_cache_read", "price_cache_write"):
        if col not in {r[1] for r in con.execute("PRAGMA table_info(models_catalogue)")}:
            con.execute(f"ALTER TABLE models_catalogue ADD COLUMN {col} REAL")
    for model, backend, purposes, cap, p_in, p_out, s_job, at in SEED:
        priced = p_in is not None
        con.execute(
            "INSERT OR IGNORE INTO models_catalogue(model, backend, purposes_json, capability_json, price_in, "
            "price_out, price_unit, price_as_of, s_per_job, measured_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (model, backend, json.dumps(purposes), json.dumps(cap), p_in, p_out,
             f"USD per {PRICE_PER // 1_000_000}M tokens" if priced else "", SEEDED if priced else "", s_job, at))
        con.execute("UPDATE models_catalogue SET purposes_json=?, capability_json=?, measured_at=? "
                    "WHERE model=? AND backend=?", (json.dumps(purposes), json.dumps(cap), at, model, backend))
    from . import retire   # HMC#491: a model's end date and replacement
    retire.init(con)
    from . import modeltest
    modeltest.init(con)


# --- the arithmetic (pure) ------------------------------------------------------------------

def unit_currency(unit: str) -> str:
    """The currency a stored price is in: the first word of its unit ("USD per 1M tokens")."""
    return unit.split()[0] if unit.split() else ""


def local_cost(s_per_job, watts, kwh_price) -> tuple[float | None, str]:
    """(cost of 1000 jobs, "") or (None, why). Measurements first: with no s/job or no watts the
    answer is "not measured" whatever the tariff says."""
    if not s_per_job or not watts:
        return None, "not measured"
    if not kwh_price:
        return None, "not set"
    return s_per_job * watts * kwh_price / 3.6e6 * 1000, ""


def cloud_cost(price_in, price_out, unit: str, purpose: str, currency: str) -> tuple[float | None, str]:
    """(cost of 1000 jobs, "") or (None, why): the price is per million tokens, in the currency
    it was entered in; a different currency is never converted."""
    if price_in is None or price_out is None:
        return None, "no price"
    cur = unit_currency(unit)
    if cur != currency:
        return None, f"priced in {cur or 'no currency'}: enter a price in {currency}"
    tokens = TOKENS.get(purpose)
    if not tokens:
        return None, "not priced for this function"
    return (price_in * tokens[0] + price_out * tokens[1]) / PRICE_PER * 1000, ""


def overview_cost(row: dict, purpose: str, currency: str) -> str:
    """The cost of 1000 jobs as the overview prints it. Unlike `cost`, a cloud price entered in
    another currency is still priced, in that currency and named, never converted: the overview
    is there to show what a choice costs, and "enter a price in EUR" told the operator nothing
   . The ranking keeps `cost`, which compares like with like only."""
    amount, why = row["cost"].get(purpose, (None, "not offered"))
    if amount is not None:
        return money(amount, currency)
    if row["cloud"] and row["price_in"] is not None and row["price_out"] is not None and purpose in TOKENS:
        other = row["price_currency"] or "?"
        ti, to = TOKENS[purpose]
        return money((row["price_in"] * ti + row["price_out"] * to) / PRICE_PER * 1000, other) + f" ({other})"
    return why


def money(amount: float, currency: str) -> str:
    sym = CURRENCY_SYMBOLS.get(currency, currency + " ")
    return f"{sym}{amount:.2f}" if amount >= 1 else f"{sym}{amount:.3g}"


def parse_price(text: str) -> float:
    """A price per million tokens: a decimal number (a comma is a decimal comma), 0 to 1000."""
    try:
        v = float(text.strip().replace(",", "."))
    except ValueError:
        raise ValueError("a price per million tokens, like 0.40") from None
    if not 0 <= v <= 1000:
        raise ValueError("a price between 0 and 1000 per million tokens")
    return v


# --- the rows -------------------------------------------------------------------------------

def held_providers(con) -> frozenset:
    """The cloud providers HMC holds a key for (central.PROVIDER_REF); whether a key is held is
    read from its fingerprint, the key itself is never opened here."""
    return frozenset(p for p, rid in central.PROVIDER_REF.items()
                     if (central.get_ref(con, rid) or {"secret_fp": None})["secret_fp"])


def privacy(backend: str, held: frozenset) -> str:
    if backend in models.CLOUD:
        return "cloud, key held" if PROVIDER_OF.get(backend) in held else "off"
    return "off" if backend == "none" else "on this host"


def model_id(backend: str, model: str) -> str:
    """A catalogue row's stable id for clients (hm-menu items, HMC#408): `<backend>:<model>`, any
    character outside [A-Za-z0-9._:-] as `~`, so it is one path segment. Matched by recomputing it
    over the rows, never decoded."""
    return re.sub(r"[^A-Za-z0-9._:-]", "~", f"{backend}:{model}")


def view(con) -> dict:
    """{currency, kwh_price, kwh_as_of, rows}: every catalogue row with its three ratings. A cloud
    row whose provider has no held key stays listed, `key` saying "no key"."""
    cur = settings.get("ai.currency", con)
    kwh = settings.get("ai.kwh_price", con)
    held = held_providers(con)
    from . import modeltest
    rows, tested = [], modeltest.results(con)
    for r in con.execute("SELECT * FROM models_catalogue WHERE removed_at IS NULL ORDER BY rowid"):
        purposes = json.loads(r["review_purposes_json"] or r["purposes_json"])
        cap = json.loads(r["capability_json"])
        cloud = r["backend"] in models.CLOUD
        out = {"model": r["model"], "backend": r["backend"], "purposes": purposes, "cloud": cloud,
               "privacy": privacy(r["backend"], held),
               "key": "no key" if cloud and PROVIDER_OF.get(r["backend"]) not in held else "",
               "price_in": r["price_in"], "price_out": r["price_out"], "price_unit": r["price_unit"],
               "price_as_of": r["price_as_of"], "price_currency": unit_currency(r["price_unit"]),
               "s_per_job": r["s_per_job"], "watts": r["watts"], "watts_source": r["watts_source"],
               "cost_measured_at": r["cost_measured_at"], "measured_at": r["measured_at"], "capability": {}, "cost": {}, "rank": {}}
        for p in purposes:
            c, at = cap.get(p), r["measured_at"]
            if got := tested.get((r["model"], r["backend"], p)):        # the model test says more than a speed
                c = {"metric": "% right", "value": f"{got['score'] * 100:.0f}"}
                at = time.strftime("%Y-%m-%d", time.localtime(got["at"]))
            out["rank"][p] = rank(c if at else None)
            out["capability"][p] = f"{c['value']} {c['metric']}, {at}" if c and at else "unmeasured"
            out["cost"][p] = (cloud_cost(r["price_in"], r["price_out"], r["price_unit"], p, cur) if cloud
                              else local_cost(r["s_per_job"], r["watts"], float(kwh) if kwh else None))
        rows.append(out)
    return {"currency": cur, "kwh_price": kwh, "kwh_as_of": settings.get("ai.kwh_price_as_of", con),
            "rows": rows}


def costs_value(con) -> dict:
    """The `ai/costs` ref (hmkit contract 1.42 §10): one job's cost per model and function, so an
    app can say what a piece of work will cost before it runs (HMCrunchy).
    Unlike the page's per-1000 figures this is per job, and a cloud price is given in the currency
    it was entered in, named, as the overview does: nothing is converted. Unmeasured is null with
    the reason, never 0."""
    v = view(con)
    cur, kwh = v["currency"], float(v["kwh_price"]) if v["kwh_price"] else None
    out: dict = {}
    for r in v["rows"]:
        if r["backend"] == "none":
            continue
        per = {}
        for p in r["purposes"]:
            if r["cloud"]:
                tokens = TOKENS.get(p)
                if r["price_in"] is None or r["price_out"] is None or not tokens:
                    per[p] = {"cloud": True, "per_job": None, "why": "no price" if tokens else "not priced for this function"}
                else:
                    per[p] = {"cloud": True, "currency": r["price_currency"] or cur,
                              "per_job": (r["price_in"] * tokens[0] + r["price_out"] * tokens[1]) / PRICE_PER}
            elif not r["s_per_job"] or not r["watts"]:
                per[p] = {"cloud": False, "per_job": None, "why": "not measured"}
            else:
                kwh_job = r["s_per_job"] * r["watts"] / 3.6e6
                per[p] = {"cloud": False, "s_per_job": r["s_per_job"], "kwh_per_job": kwh_job,
                          **({"currency": cur, "per_job": kwh_job * kwh} if kwh
                             else {"per_job": None, "why": "no kWh price set"})}
        out[f"{r['backend']}/{r['model']}"] = per
    return {"as_of": v["kwh_as_of"] or SEEDED, "currency": cur, "kwh_price": kwh, "models": out}


def push_costs(con, actor: str) -> None:
    """Upsert `ai/costs` only when a figure changed: after a price, the kWh price or a measurement
    is saved. The apps holding it read the new value from `app/state`."""
    value = costs_value(con)
    if central.ref_fields(central.get_ref(con, "ai/costs")).get("value") != value:
        central.upsert_ref(con, actor, "ai/costs", {"value": value}, None)


def cost_text(cost: tuple[float | None, str], currency: str) -> str:
    amount, why = cost
    return money(amount, currency) if amount is not None else why


# --- editing prices -------------------------------------------------------------------------

def save_prices(con, actor: str, form: dict) -> list[str]:
    """Store the cloud prices the form changed: fields `in:<model>`, `out:<model>`, `asof:<model>`.
    A price is stored in the household currency of now, dated today unless the form gives another
    date. A row left blank is left alone (a row priced in another currency shows blank, and stays
    so until a price is typed). Returns the models changed; raises ValueError, storing nothing."""
    cur = settings.get("ai.currency", con)
    today = time.strftime("%Y-%m-%d")
    changes = []
    for r in con.execute("SELECT * FROM models_catalogue WHERE removed_at IS NULL AND backend IN (%s)" % ",".join("?" * len(models.CLOUD)),
                         tuple(sorted(models.CLOUD))):
        m = r["model"]
        raw_in, raw_out = form.get(f"in:{m}", "").strip(), form.get(f"out:{m}", "").strip()
        if not raw_in and not raw_out:
            continue
        if not raw_in or not raw_out:
            raise ValueError(f"{m}: give both the input and the output price")
        try:
            p_in, p_out = parse_price(raw_in), parse_price(raw_out)
            asof = settings.check("ai.kwh_price_as_of", form.get(f"asof:{m}", ""))
        except ValueError as exc:
            raise ValueError(f"{m}: {exc}") from None
        same = (p_in, p_out) == (r["price_in"], r["price_out"]) and unit_currency(r["price_unit"]) == cur
        if same and (not asof or asof == r["price_as_of"]):
            continue
        if not asof or (asof == r["price_as_of"] and not same):
            asof = today        # a new price with the old date would claim the old moment
        changes.append((m, r["backend"], p_in, p_out, asof))
    for m, backend, p_in, p_out, asof in changes:
        con.execute("UPDATE models_catalogue SET price_in=?, price_out=?, price_unit=?, price_as_of=?, "
                    "price_cache_read=NULL, price_cache_write=NULL "
                    "WHERE model=? AND backend=?", (p_in, p_out, f"{cur} per {PRICE_PER // 1_000_000}M tokens", asof, m, backend))
        db.audit(con, actor, "model-price-set", m, f"{p_in:g}/{p_out:g} {cur} per 1M tokens as of {asof}")
    return [c[0] for c in changes]


# --- adding and removing (docs/architecture.md 3, 4) --------------------------------------

def users(con, backend: str, model: str) -> list[str]:
    """Who uses the model now: "household: <function>" and "<app>: <function>"; empty when no one."""
    out = []
    for p, row in models.current(con).items():
        v = row["value"] or {}
        if (v.get("backend"), v.get("model")) == (backend, model):
            out.append(f"household: {p}")
    for (a, p), o in sorted(models.overrides(con).items()):
        v = o["value"] or {}
        if (v.get("backend"), v.get("model")) == (backend, model):
            out.append(f"{a}: {p}")
    for p, row in models.current(con).items():
        out += [f"{a}: {p}" for a, v in sorted(row["apps"].items()) if (v["backend"], v["model"]) == (backend, model)]
    return out


def remove(con, actor: str, backend: str, model: str) -> None:
    """Hide a model from the catalogue. Refused while the household or an app uses it: a purpose
    must first be pointed at another model, or it would keep running one nobody can see."""
    row = con.execute("SELECT removed_at FROM models_catalogue WHERE backend=? AND model=?",
                      (backend, model)).fetchone()
    if not row or row["removed_at"]:
        raise LookupError(f"{model} is not in the catalogue.")
    who = users(con, backend, model)
    if who:
        raise ValueError(f"{model} is in use ({'; '.join(who)}). Choose another model there first.")
    con.execute("UPDATE models_catalogue SET removed_at=? WHERE backend=? AND model=?",
                (time.strftime("%Y-%m-%d"), backend, model))
    db.audit(con, actor, "models.catalogue-remove", model, backend)


ADDABLE = ("ollama", "openai", "anthropic", "gemini")   # what HMC connects
PROVIDER_NAME = {"openai": "OpenAI", "anthropic": "Anthropic", "gemini": "Google"}
ADD_FUNCTIONS = ("text.extract", "text.label", "text.ask", "vision.describe", "vision.extract")


def add(con, actor: str, backend: str, model: str, purposes: list[str], price_in: str = "",
        price_out: str = "", *, cloud_ids=None, ollama_have=None, exists=None) -> str:
    """Put a model into the catalogue by hand, checked as a review's new model is
    (docs/architecture.md 4): a cloud model its provider's key lists, an Ollama model held or in the
    Ollama library. A removed model comes back with the functions given. The network checks are
    the keyword arguments' defaults, read only when not given (tests pass them). Returns a line for
    the flash; raises ValueError storing nothing."""
    from . import house, modelreview
    model = (model or "").strip()
    if backend not in ADDABLE:
        raise ValueError("Choose where the model runs: " + ", ".join(ADDABLE) + ".")
    if not modelreview.NAME.fullmatch(model):
        raise ValueError("A model name is letters, digits and . _ : / -, like qwen3:8b or gpt-4.1-mini.")
    fns = [p for p in ADD_FUNCTIONS if p in (purposes or [])]
    if not fns:
        raise ValueError("Tick at least one function the model serves.")
    old = con.execute("SELECT removed_at FROM models_catalogue WHERE backend=? AND model=?",
                      (backend, model)).fetchone()
    if old and not old["removed_at"]:
        raise ValueError(f"{model} is already in the catalogue.")
    price = None
    if backend in models.CLOUD:
        who = PROVIDER_NAME[backend]
        if price_in.strip() or price_out.strip():
            if not (price_in.strip() and price_out.strip()):
                raise ValueError("Give both the input and the output price, or neither.")
            price = (parse_price(price_in), parse_price(price_out))
        if cloud_ids is None:
            key = house.key(con, backend)
            if not key:
                raise ValueError(f"No {who} key is held: set it in Settings, AI tokens first.")
            cloud_ids = modelreview.LISTS[backend](key)
            if cloud_ids is None:
                raise ValueError(f"{who} did not list the models the key reaches; try again.")
        if model not in cloud_ids:
            raise ValueError(f"The {who} key does not list {model}.")
    else:
        if ollama_have is None:
            ollama_have, _ = models.ollama_models(settings.get("ai.ollama", con))
        held = ollama_have is not None and modelreview._held(model, ollama_have)
        if not held and not (exists or modelreview.in_registry)(model):
            raise ValueError(f"{model} is neither on this host's Ollama nor in the Ollama library.")
    if old:
        con.execute("UPDATE models_catalogue SET removed_at=NULL, review_purposes_json=? "
                    "WHERE backend=? AND model=?", (json.dumps(fns), backend, model))
    else:
        con.execute("INSERT INTO models_catalogue(model, backend, purposes_json, review_purposes_json) "
                    "VALUES (?,?,?,?)", (model, backend, json.dumps(fns), json.dumps(fns)))
    if price:
        cur = settings.get("ai.currency", con)
        con.execute("UPDATE models_catalogue SET price_in=?, price_out=?, price_unit=?, price_as_of=?, "
                    "price_cache_read=NULL, price_cache_write=NULL "
                    "WHERE backend=? AND model=?", (*price, f"{cur} per {PRICE_PER // 1_000_000}M tokens",
                                                     time.strftime("%Y-%m-%d"), backend, model))
    db.audit(con, actor, "models.catalogue-add", model, f"{backend}: {', '.join(fns)}" + (" (back)" if old else ""))
    return f"{model} added" + (" back" if old else "") + "."
