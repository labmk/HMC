"""The AI gateway (contract 2.21, spec.md §10 The gateway, The ladder, Embeddings; docs/architecture.md).

An app declaring `ai.gateway` sends `POST /_hmc/ai/run` with its app key: a purpose, a job and
the input. HMC resolves the purpose as App state hands it to that app (its own row, else the
household's), attaches the provider's key, which never leaves HMC, calls the model and keeps one
`ai_call` row: never the prompt or the output. Settings › AI tokens draws the rows as a bar per
provider and month.

The ladder (`ladder`): a request starts at its rung (`next`: one above the job's highest) and, while
an answer is unusable or the provider fails, tries the next rung in the same request. Every attempt
is one row. A rung is skipped, with the reason in the answer, when it is empty, local only, without
a key, over its provider's monthly limit, or a model this job already used.

Embeddings (`embed`, `POST /_hmc/ai/embed`): the `embed.text` purpose's Ollama or OpenAI model turns
texts into unit vectors, one metered row, no ladder: a vector from another model is not comparable
with the ones the app keeps.

The local engine has one line (`ailane`): a request waits there for its turn, and one that did not
start in time is refused as busy (contract 2.31). Busy is no attempt: no row, no rung, no job state.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import json
import math
import re
import secrets
import time
import urllib.error
import urllib.request

from . import ailane, central, house, inflow, ladder, modelcat, models, settings

TIMEOUT = 600            # seconds HMC waits on a provider; a long statement read takes minutes
KEEP_OTHER = "10m"       # how long a local model other than the text one stays loaded: it leaves first
MAX_OUT = 32_000         # output tokens asked of a cloud model, its thinking included
EFFORT = "medium"        # Anthropic's thinking depth: left out, Sonnet 5.5 takes `high` and can think past MAX_OUT
_EFFORT = re.compile(r"claude-(?:[a-z]+-[5-9]|(?:opus|sonnet)-4-[6-9])(?!\d)")   # models that take one; older ones answer 400
WHY_MAX = 200            # characters of a failure's reason kept in its row
BODY_MAX = 32 << 20      # the request body, page images included
KEEP_DAYS = 400          # rows older than this are summed into ai_month
RUNGS = ladder.RUNGS + ("next",)
FORMATS = ("json", "text")
OLLAMA_CTX = 8192         # the window every app asks Ollama for, so one loaded model serves them all
ENDPOINTS = {"openai": "https://api.openai.com/v1/chat/completions",
             "anthropic": "https://api.anthropic.com/v1/messages",
             "gemini": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"}
EMBED_URL = "https://api.openai.com/v1/embeddings"
EMBED_PURPOSES = ("embed.text",)
EMBED_MAX = 64            # texts in one embed request


class Refused(Exception):
    """An answer to the app: `status` and a body."""
    def __init__(self, status: int, body: dict, after: int | None = None):
        super().__init__(body.get("why") or body.get("error"))
        self.status, self.body = status, body
        self.headers = {"Retry-After": str(after)} if after else {}


class _Retry(Exception):
    """A provider's 429 or 5xx: worth one more try."""


class _Slow(_Retry):
    """No answer within TIMEOUT. The local engine is not asked again: it would be as slow, for
    another ten minutes of everyone's line."""


def resolve(con, app: str, purpose: str) -> dict | None:
    """The purpose's value as App state hands it to `app`: its own row, else the household's. An
    inflow run's instance (HMC#507) gets the run's local model, whatever either row says."""
    if inflow.member(con, app):
        return inflow.model(con, purpose)
    own = central.ai_override(con, app, models.REF[purpose])
    return own if own is not None else (models.current(con)[purpose] or {}).get("value")


def check(con, app: str, contract: dict, req) -> tuple[str, str, str, dict]:
    """(purpose, job, rung, input) from a request body, or Refused."""
    if not isinstance(req, dict):
        raise Refused(400, {"error": "body is one JSON object"})
    purpose, job, rung = req.get("purpose"), req.get("job"), req.get("rung") or "basic"
    inp = req.get("input")
    if purpose not in models.PURPOSES:
        raise Refused(400, {"error": "purpose: one of " + ", ".join(models.PURPOSES)})
    if purpose not in ((contract.get("ai") or {}).get("purposes") or []):
        raise Refused(403, {"error": f"{app} does not declare {purpose}"})
    if not isinstance(job, str) or not 1 <= len(job) <= 128:
        raise Refused(400, {"error": "job: 1 to 128 characters"})
    if rung not in RUNGS:
        raise Refused(400, {"error": "rung: one of " + ", ".join(RUNGS)})
    if not isinstance(inp, dict) or not isinstance(inp.get("prompt"), str) or not inp["prompt"]:
        raise Refused(400, {"error": "input.prompt is required"})
    if inp.get("format", "json") not in FORMATS or not isinstance(inp.get("system", ""), str):
        raise Refused(400, {"error": "input.format: json or text; input.system: text"})
    try:
        images = [base64.b64decode(i, validate=True) for i in inp.get("images") or []]
    except (binascii.Error, TypeError, ValueError):
        raise Refused(400, {"error": "input.images: base64 strings"}) from None
    return purpose, job, rung, {"system": inp.get("system") or "", "prompt": inp["prompt"],
                                "images": images, "format": inp.get("format", "json")}


def _mime(b: bytes) -> str:
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:4] == b"GIF8":
        return "image/gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _call(backend: str, value: dict, key: str | None, inp: dict, endpoint: str) -> tuple[str, dict, dict]:
    """(url, headers, body) for one provider."""
    m, sysp, prompt, imgs, js = value["model"], inp["system"], inp["prompt"], inp["images"], inp["format"] == "json"
    b64 = [base64.b64encode(b).decode() for b in imgs]
    if backend == "ollama":
        msgs = ([{"role": "system", "content": sysp}] if sysp else []) + [
            {"role": "user", "content": prompt, **({"images": b64} if b64 else {})}]
        return (endpoint.rstrip("/") + "/api/chat", {}, {"model": m, "stream": False, "messages": msgs,
                **({"format": "json"} if js else {}), "options": {"num_ctx": OLLAMA_CTX, "temperature": 0.1}})
    if backend == "openai":
        content = [{"type": "text", "text": prompt}] + [
            {"type": "image_url", "image_url": {"url": f"data:{_mime(b)};base64,{s}"}} for b, s in zip(imgs, b64)]
        msgs = ([{"role": "system", "content": sysp}] if sysp else []) + [{"role": "user", "content": content}]
        return (ENDPOINTS["openai"], {"Authorization": f"Bearer {key}"}, {"model": m, "messages": msgs,
                "max_completion_tokens": MAX_OUT, **({"response_format": {"type": "json_object"}} if js else {})})
    if backend == "anthropic":
        content = [{"type": "image", "source": {"type": "base64", "media_type": _mime(b), "data": s}}
                   for b, s in zip(imgs, b64)] + [{"type": "text", "text": prompt}]
        return (ENDPOINTS["anthropic"], {"x-api-key": key, "anthropic-version": "2023-06-01"},
                {"model": m, "max_tokens": MAX_OUT, **({"system": sysp} if sysp else {}),
                 **({"output_config": {"effort": EFFORT}} if _EFFORT.match(m) else {}),
                 "messages": [{"role": "user", "content": content}]})
    if backend == "gemini":
        parts = [{"text": prompt}] + [{"inline_data": {"mime_type": _mime(b), "data": s}} for b, s in zip(imgs, b64)]
        gen = {"maxOutputTokens": MAX_OUT, **({"responseMimeType": "application/json"} if js else {})}
        return (ENDPOINTS["gemini"].format(model=m), {"x-goog-api-key": key},
                {"contents": [{"role": "user", "parts": parts}], "generationConfig": gen,
                 **({"systemInstruction": {"parts": [{"text": sysp}]}} if sysp else {})})
    raise Refused(409, {"error": "no_model", "why": f"{backend} is not called through the gateway"})


def _read(backend: str, out: dict) -> tuple[str, bool, int, int]:
    """(text, cut at the output limit, tokens in, tokens out) of a provider's answer."""
    if backend == "openai":
        c = (out.get("choices") or [{}])[0]
        u = out.get("usage") or {}
        return ((c.get("message") or {}).get("content") or "", c.get("finish_reason") == "length",
                u.get("prompt_tokens", 0), u.get("completion_tokens", 0))
    if backend == "anthropic":
        if out.get("stop_reason") == "refusal":
            return "", False, 0, 0
        u = out.get("usage") or {}
        text = "".join(b.get("text", "") for b in out.get("content") or [] if b.get("type") == "text")
        return (text, out.get("stop_reason") == "max_tokens",
                u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0),
                u.get("output_tokens", 0))
    if backend == "gemini":
        c = (out.get("candidates") or [{}])[0]
        u = out.get("usageMetadata") or {}
        text = "".join(p.get("text", "") for p in (c.get("content") or {}).get("parts") or [] if not p.get("thought"))
        return (text, c.get("finishReason") == "MAX_TOKENS", u.get("promptTokenCount", 0),
                u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0))
    return ((out.get("message") or {}).get("content") or "", out.get("done_reason") == "length",
            out.get("prompt_eval_count", 0), out.get("eval_count", 0))


def _cached(backend: str, out: dict) -> tuple[int, int]:
    """(read from, written to) the provider's prompt cache: a part of the tokens in `_read` counts."""
    u = out.get("usage") or {}
    if backend == "anthropic":
        return u.get("cache_read_input_tokens") or 0, u.get("cache_creation_input_tokens") or 0
    if backend == "openai":
        return (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0, 0
    if backend == "gemini":
        return (out.get("usageMetadata") or {}).get("cachedContentTokenCount") or 0, 0
    return 0, 0


def _unfence(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else ""
        s = s.rsplit("```", 1)[0]
    return s.strip()


def _json(s: str) -> tuple[str, str]:
    """(the JSON in an answer, why there is none). A sentence before or after the object is dropped: the
    answer is paid for, and asking a stronger model again costs several times that. Broken JSON is not
    searched for an object inside it, and of two objects nobody knows which one is meant."""
    try:
        json.loads(s)
        return s, ""
    except ValueError as e:
        why = f"not JSON: {getattr(e, 'msg', 'unreadable')}, character {getattr(e, 'pos', 0)} of {len(s)}"
    at = min((i for i in (s.find("{"), s.find("[")) if i >= 0), default=-1)
    if at < 0:
        return s, "not JSON: no object in it"
    try:
        _, end = json.JSONDecoder().raw_decode(s, at)
    except ValueError as e:
        return s, f"not JSON: {getattr(e, 'msg', 'unreadable')}, character {getattr(e, 'pos', 0)} of {len(s)}"
    return (s, why) if "{" in s[end:] else (s[at:end], "")


def _post(url: str, headers: dict, body: dict) -> dict:
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        why = f"HTTP {e.code}" + (f": {house._why(e)}" if house._why(e) else "")
        if e.code == 429 or e.code >= 500:
            raise _Retry(why) from None
        raise Refused(502, {"error": "provider", "why": why}) from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        slow = isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError)
        raise (_Slow if slow else _Retry)(str(getattr(e, "reason", e))[:300]) from None


def _home(con, app: str) -> str:
    """The local text model, the one that stays loaded; "" when text is not read here."""
    value = (inflow.model(con, "text.extract") if inflow.member(con, app)
             else (models.current(con)["text.extract"] or {}).get("value")) or {}
    return value.get("model") or "" if value.get("backend") == "ollama" else ""


def _engine(con, app: str, url: str, headers: dict, body: dict, key: tuple,
            wait: float) -> tuple[dict | None, str, int, int]:
    """(answer or None, why not, ms at the model, ms in line) of one provider call. The local
    engine is asked in its turn; the time in line is no part of the call's."""
    chat, local = url.endswith("/api/chat"), url.endswith(("/api/chat", "/api/embed"))
    if local:
        home = body["model"] == _home(con, app)
        body = body if home else {**body, "keep_alive": KEEP_OTHER}
        turn = ailane.of(url.rsplit("/api/", 1)[0]).turn(body["model"], chat, home, key, wait)
    else:
        turn = contextlib.nullcontext(0)
    out, why = None, ""
    try:
        with turn as waited:
            t0 = time.monotonic()
            for _ in (1, 2):
                try:
                    out = _post(url, headers, body)
                    break
                except _Retry as e:
                    why = str(e)
                    if local and isinstance(e, _Slow):
                        break
                except Refused as e:
                    why = e.body.get("why", "")
                    break
            return out, why, int((time.monotonic() - t0) * 1000), int(waited * 1000)
    except ailane.Busy as e:
        raise Refused(503, {"error": "busy", "why": str(e)}, after=e.after) from None


def cost(con, backend: str, model: str, tin: int, tout: int, ms: int, read: int = 0,
         write: int = 0) -> tuple[float | None, str]:
    """(amount, currency) of one call, or (None, why): a cloud model by the catalogue's price per
    million tokens, a local one by seconds times the catalogue's watts times the kWh price. `read`
    and `write` are the cached part of `tin`, at the input price where the catalogue has none."""
    row = con.execute("SELECT price_in, price_out, price_cache_read, price_cache_write, price_unit, watts FROM models_catalogue "
                      "WHERE backend=? AND model=? AND removed_at IS NULL", (backend, model)).fetchone()
    if not row:
        return None, ""
    if backend in models.CLOUD:
        if row["price_in"] is None or row["price_out"] is None:
            return None, ""
        p_read, p_write = (row["price_in"] if row[k] is None else row[k] for k in ("price_cache_read", "price_cache_write"))
        return (row["price_in"] * (tin - read - write) + p_read * read + p_write * write
                + row["price_out"] * tout) / modelcat.PRICE_PER, modelcat.unit_currency(row["price_unit"])
    kwh = settings.get("ai.kwh_price", con)
    if not row["watts"] or not kwh:
        return None, ""
    return ms / 1000 * row["watts"] * float(kwh) / 3.6e6, settings.get("ai.currency", con)


def meter(con, app: str, purpose: str, job: str, rung: str, backend: str, model: str, tin: int, tout: int,
          amount: float | None, currency: str, outcome: str, ms: int, why: str = "", read: int = 0, write: int = 0,
          eval_ms: int | None = None, load_ms: int | None = None, wait_ms: int | None = None) -> str:
    run = "r_" + secrets.token_hex(8)
    now = int(time.time())
    con.execute("INSERT INTO ai_call (run, at, app, purpose, job, rung, backend, model, tokens_in, tokens_out, "
                "cost, currency, outcome, ms, why, tokens_cache_read, tokens_cache_write, eval_ms, load_ms, wait_ms) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run, now, app, purpose, job, rung, backend, model, tin, tout, amount, currency, outcome, ms,
                 why[:WHY_MAX] or None, read, write, eval_ms, load_ms, wait_ms))
    fold(con, now)
    return run


def fold(con, now: int) -> None:
    """Rows older than KEEP_DAYS are summed into ai_month and dropped."""
    cut = now - KEEP_DAYS * 86400
    if not con.execute("SELECT 1 FROM ai_call WHERE at < ? LIMIT 1", (cut,)).fetchone():
        return
    con.execute("INSERT INTO ai_month (month, app, backend, model, calls, tokens_in, tokens_out, cost, currency, "
                "tokens_cache_read, tokens_cache_write) SELECT strftime('%Y-%m', at, 'unixepoch'), app, backend, model, COUNT(*), SUM(tokens_in), "
                "SUM(tokens_out), SUM(cost), COALESCE(currency, ''), SUM(tokens_cache_read), SUM(tokens_cache_write) FROM ai_call WHERE at < ? "
                "GROUP BY 1, app, backend, model, COALESCE(currency, '') "
                "ON CONFLICT(month, app, backend, model, currency) DO UPDATE SET calls = calls + excluded.calls, "
                "tokens_in = tokens_in + excluded.tokens_in, tokens_out = tokens_out + excluded.tokens_out, "
                "tokens_cache_read = tokens_cache_read + excluded.tokens_cache_read, "
                "tokens_cache_write = tokens_cache_write + excluded.tokens_cache_write, "
                "cost = COALESCE(cost, 0) + COALESCE(excluded.cost, 0)", (cut,))
    con.execute("DELETE FROM ai_call WHERE at < ?", (cut,))


class _Failed(Exception):
    def __init__(self, status: int, outcome: str, why: str):
        super().__init__(why)
        self.status, self.outcome, self.why = status, outcome, why


def _engine_ms(out: dict) -> dict:
    """Ollama's own answer and model load time, in ms; empty when the reply has none."""
    return {k: int(out[f]) // 10**6 for k, f in (("eval_ms", "eval_duration"), ("load_ms", "load_duration"))
            if isinstance(out.get(f), int)}


def _attempt(con, app: str, purpose: str, job: str, rung: str, value: dict, key: str | None, inp: dict,
             wait: float) -> dict:
    """One rung's call, metered: the 200 body's fields, or _Failed."""
    backend, model = value["backend"], value["model"]
    url, headers, body = _call(backend, value, key, inp, value.get("endpoint") or models.engine_endpoint(con))
    out, why, ms, waited = _engine(con, app, url, headers, body, (app, purpose, job), wait)
    label = f"{backend}/{model}"
    if out is None:
        meter(con, app, purpose, job, rung, backend, model, 0, 0, None, "", "error", ms, why or "no answer", wait_ms=waited)
        raise _Failed(502, "error", f"{label}: {why or 'no answer'}")
    text, cut, tin, tout = _read(backend, out)
    read, write = _cached(backend, out) if tin else (0, 0)
    amount, currency = cost(con, backend, model, tin, tout, ms, read, write)
    text = _unfence(text)
    bad = ("cut at the output limit" if cut else "empty answer" if not text else "")
    if not bad and inp["format"] == "json":
        text, bad = _json(text)
    r = meter(con, app, purpose, job, rung, backend, model, tin, tout, amount, currency, "unusable" if bad else "ok", ms,
              bad, read, write, wait_ms=waited, **(_engine_ms(out) if backend == "ollama" else {}))
    if bad:
        raise _Failed(422, "unusable", f"{label}: {bad}")
    return {"output": text, "run": r, "rung": rung, "model": label, "usage": {"in": tin, "out": tout},
            "cost": {"amount": round(amount, 6), "currency": currency} if amount is not None else None}


def _skip(con, value: dict | None, lo: bool, used: list[str], now: int) -> str:
    """Why a rung is not tried, or ""."""
    if ladder.empty(value):
        return "empty"
    b = value["backend"]
    if b in models.CLOUD and lo:
        return "local_only"
    if f"{b}/{value['model']}" in used:
        return "same_model"
    if b in models.CLOUD and ladder.over(con, b, now):
        return "over_limit"
    return ""


def run(con, app: str, contract: dict, req, wait: float = ailane.WAIT) -> dict:
    """One gateway request: from its rung up the ladder until an answer is usable, every attempt
    metered; the answer, or Refused. `wait`: seconds in the local engine's line."""
    purpose, job, rung, inp = check(con, app, contract, req)
    basic = resolve(con, app, purpose) or {}
    if basic.get("backend") in ("none", "onnx", None) or not basic.get("model"):
        raise Refused(409, {"error": "no_model", "why": f"{purpose} is off" if basic.get("backend") in ("none", None)
                            else f"{purpose} runs inside the app ({basic['backend']})"})
    now = int(time.time())
    member = inflow.member(con, app)      # one local model, no rung above it, no cloud (HMC#507)
    steps = ladder.rungs(con, app, purpose, basic) if purpose in ladder.LADDERED and not member else [basic, None, None]
    lo = member or ladder.local_only(con, app, purpose)
    # `next` continues the job; a named rung starts it afresh, so a model is not skipped as used.
    reached, used = ladder.job(con, app, purpose, job, now) if rung == "next" else (-1, [])
    start = (reached + 1 if reached >= 0 else 1) if rung == "next" else ladder.RUNGS.index(rung)
    attempts, skipped, failed = [], [], None
    for i in range(start, len(ladder.RUNGS)):
        name, value = ladder.RUNGS[i], steps[i]
        why = _skip(con, value, lo, used, now)
        key = None
        if not why and value["backend"] in models.CLOUD:
            key = house.key(con, value["backend"])
            why = "" if key else "no_key"
        if why:
            skipped.append({"rung": name, "reason": why})
            continue
        reached, label = max(reached, i), f"{value['backend']}/{value['model']}"
        used = used + [label] if label not in used else used
        try:
            got = _attempt(con, app, purpose, job, name, value, key, inp, wait)
        except _Failed as f:
            attempts.append({"rung": name, "model": label, "outcome": f.outcome, "why": f.why})
            failed = f
            continue
        attempts.append({"rung": name, "model": label, "outcome": "ok", "why": ""})
        ladder.job_put(con, app, purpose, job, reached, used, now)
        nxt = next((ladder.RUNGS[k] for k in range(i + 1, len(ladder.RUNGS)) if not ladder.empty(steps[k])), None)
        return {**got, "attempts": attempts, "skipped": skipped, "next": nxt}
    if reached >= 0:
        ladder.job_put(con, app, purpose, job, reached, used, now)
    if failed is None:
        top = "past best" if start >= len(ladder.RUNGS) else "every remaining rung is skipped"
        raise Refused(409, {"error": "ladder_end", "why": f"{purpose}: {top}", "skipped": skipped})
    body = {"error": "unusable" if failed.status == 422 else "provider", "why": failed.why,
            "model": attempts[-1]["model"], "attempts": attempts, "skipped": skipped, "next": None}
    raise Refused(failed.status, body)


def months(con, now: int, n: int = 13) -> dict:
    """{provider: [{"month", "calls", "in", "out", "cost", "currency"}]} for the last `n` months,
    oldest first, zero-filled: the bars Settings › AI tokens draws. `ollama` is the local engine."""
    import datetime as dt
    d = dt.date.fromtimestamp(now).replace(day=1)
    span = []
    for _ in range(n):
        span.insert(0, f"{d:%Y-%m}")
        d = (d - dt.timedelta(days=1)).replace(day=1)
    got: dict[tuple[str, str], dict] = {}
    rows = con.execute(
        "SELECT strftime('%Y-%m', at, 'unixepoch') AS m, backend, COUNT(*) AS calls, SUM(tokens_in) AS i, "
        "SUM(tokens_out) AS o, SUM(cost) AS c, MAX(COALESCE(currency, '')) AS cur FROM ai_call GROUP BY 1, 2 "
        "UNION ALL SELECT month, backend, SUM(calls), SUM(tokens_in), SUM(tokens_out), SUM(cost), MAX(currency) "
        "FROM ai_month GROUP BY 1, 2").fetchall()
    for r in rows:
        g = got.setdefault((r["backend"], r["m"]), {"calls": 0, "in": 0, "out": 0, "cost": None, "currency": ""})
        g["calls"] += r["calls"]
        g["in"] += r["i"] or 0
        g["out"] += r["o"] or 0
        if r["c"] is not None:
            g["cost"] = (g["cost"] or 0) + r["c"]
        g["currency"] = g["currency"] or r["cur"] or ""
    out = {}
    for b in sorted({b for b, _ in got}):
        out[b] = [{"month": m, **got.get((b, m), {"calls": 0, "in": 0, "out": 0, "cost": None, "currency": ""})}
                  for m in span]
    return out


def split(con, now: int) -> list[dict]:
    """This calendar month's calls per provider, app and rung: the table under the bars."""
    return [dict(r) for r in con.execute(
        "SELECT backend, app, rung, COUNT(*) AS calls, SUM(tokens_in + tokens_out) AS tokens, SUM(cost) AS cost, "
        "MAX(COALESCE(currency, '')) AS currency, SUM(outcome <> 'ok') AS failed FROM ai_call WHERE at >= ? "
        "GROUP BY backend, app, rung ORDER BY backend, app, CASE rung WHEN 'basic' THEN 0 WHEN 'advanced' THEN 1 ELSE 2 END",
        (ladder.month_start(now),))]


def _unit(vec) -> list[float]:
    v = [float(x) for x in vec]
    n = math.sqrt(sum(x * x for x in v))
    if not v or not math.isfinite(n) or n == 0:
        raise ValueError("an empty or zero vector")
    return [x / n for x in v]


def embed(con, app: str, contract: dict, req, wait: float = ailane.WAIT) -> dict:
    """One embeddings request: the purpose's model turns `input.texts` into unit vectors, metered as
    one row at rung `basic`; the answer, or Refused."""
    if not isinstance(req, dict):
        raise Refused(400, {"error": "body is one JSON object"})
    purpose, job, inp = req.get("purpose"), req.get("job"), req.get("input")
    if purpose not in EMBED_PURPOSES:
        raise Refused(400, {"error": "purpose: " + ", ".join(EMBED_PURPOSES)})
    if purpose not in ((contract.get("ai") or {}).get("purposes") or []):
        raise Refused(403, {"error": f"{app} does not declare {purpose}"})
    if not isinstance(job, str) or not 1 <= len(job) <= 128:
        raise Refused(400, {"error": "job: 1 to 128 characters"})
    texts = inp.get("texts") if isinstance(inp, dict) else None
    if (not isinstance(texts, list) or not 1 <= len(texts) <= EMBED_MAX
            or not all(isinstance(t, str) and t for t in texts)):
        raise Refused(400, {"error": f"input.texts: 1 to {EMBED_MAX} non-empty strings"})
    value = resolve(con, app, purpose) or {}
    backend, model = value.get("backend"), value.get("model")
    if backend in ("none", "onnx", None) or not model:
        raise Refused(409, {"error": "no_model", "why": f"{purpose} is off" if backend in ("none", None)
                            else f"{purpose} runs inside the app ({backend})"})
    if backend == "ollama":
        url, headers = (value.get("endpoint") or models.engine_endpoint(con)).rstrip("/") + "/api/embed", {}
    elif backend == "openai":
        key = house.key(con, backend)
        if not key:
            raise Refused(502, {"error": "provider", "why": "no OpenAI key is held"})
        url, headers = EMBED_URL, {"Authorization": f"Bearer {key}"}
    else:
        raise Refused(409, {"error": "no_model", "why": f"{backend} serves no embeddings"})
    label = f"{backend}/{model}"
    out, why, ms, waited = _engine(con, app, url, headers, {"model": model, "input": texts}, (app, purpose, job), wait)
    long_ = out is None and (why.startswith("HTTP 413") or "context" in why.lower())
    vectors, tin = None, 0
    if out is not None:
        try:
            raw = ([d["embedding"] for d in sorted(out["data"], key=lambda d: d.get("index", 0))]
                   if backend == "openai" else out["embeddings"])
            if len(raw) != len(texts):
                raise ValueError("not one vector per text")
            vectors = [_unit(v) for v in raw]
            tin = int((out.get("usage") or {}).get("prompt_tokens") or 0) if backend == "openai" \
                else int(out.get("prompt_eval_count") or 0)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as e:
            why = f"not one vector per text ({e})"
    if vectors is None:
        meter(con, app, purpose, job, "basic", backend, model, 0, 0, None, "", "error", ms, why or "no answer", wait_ms=waited)
        if long_:
            raise Refused(413, {"error": "too_long", "why": f"{label}: {why}"})
        raise Refused(502, {"error": "provider", "why": f"{label}: {why or 'no answer'}"})
    amount, currency = cost(con, backend, model, tin, 0, ms)
    r = meter(con, app, purpose, job, "basic", backend, model, tin, 0, amount, currency, "ok", ms, wait_ms=waited,
              **(_engine_ms(out) if backend == "ollama" else {}))
    return {"vectors": vectors, "run": r, "model": label, "usage": {"in": tin, "out": 0},
            "cost": {"amount": round(amount, 6), "currency": currency} if amount is not None else None}
