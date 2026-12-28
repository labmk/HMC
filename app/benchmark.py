"""Measuring local cost (docs/architecture.md): a job that times each Ollama row of the
catalogue on a fixed invented sample and reads the host's power over the run.

HMC times the Ollama rows itself (option 1 on HMC#339): it reaches Ollama
over HTTP. The image and OCR models (SigLIP2, CLIP, PP-OCR, Tesseract) run inside the apps, and
HMC has neither their runtime nor their files, so an app that declares `admin.benchmark` (contract
1.50, HMC#364) times one job of each purpose in its `ai.benchmark` on the model it runs now, and
HMC reads the watts around that call as it does around Ollama's. One app per model: the first
enrolled one that answers for it. A model no app runs now keeps "not measured".

One job is one sample of the row's first function at the typical size the cost column assumes
(modelcat.TOKENS): the prompt is about that many tokens and the answer is capped at that many.
A warm-up call loads the model first, so the time is a job's, not a cold start's. Watts are the
RAPL package counters (agent `host_power`) over the timed call: the whole CPU package, so
anything else running counts too, and the page says so. A host without RAPL uses the declared
`ai.host_watts`; with neither, the row keeps "not measured". The sample is invented here and
never household data."""
from __future__ import annotations

import base64
import importlib.util
import json
import struct
import time
import urllib.error
import urllib.request
import zlib

from . import agent, config, jobs, modelcat, models, registry, routing, settings

_spec = importlib.util.spec_from_file_location("hmc_benchmark_contract", config.KIT / "tools/hmcontract.py")
_contract = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_contract)

WARM_PREDICT = 4            # tokens of the warm-up answer: it only loads the model
CALL_MAX_S = 600            # one generate call; a CPU model on a long prompt takes minutes

# An invented supplier and its lines: the shape of a document an app extracts from.
_LINES = ("Kestrel Lamp Works, 14 Juniper Row, Brightwell. Invoice 4471-B, dated 2031-03-02. "
          "Item: brass desk lamp, quantity 2, unit price 48.50, VAT 19 percent. "
          "Item: linen shade, quantity 3, unit price 12.20. Delivery by courier, two parcels. ")


def sample(purpose: str) -> tuple[str, int]:
    """(prompt, answer cap): about TOKENS[purpose] tokens in (4 characters a token), capped at
    its tokens out."""
    tin, tout = modelcat.TOKENS.get(purpose, (300, 40))
    ask = {"text.label": "Give one short label for this document.",
           "text.ask": "Which items were bought, and what did they cost in total?",
           "vision.describe": "Describe this picture in two sentences.",
           "vision.extract": "Read every word in this picture."}.get(
        purpose, "Extract supplier, invoice number, date and every item as JSON.")
    body = (_LINES * (tin * 4 // len(_LINES) + 1))[:tin * 4]
    return (ask if purpose.startswith("vision.") else f"{ask}\n\n{body}"), tout


def picture() -> str:
    """A 128 x 128 PNG drawn here (bands and a square), base64: the vision rows' sample."""
    w = h = 128
    rows = b""
    for y in range(h):
        row = bytearray([0])
        for x in range(w):
            inside = 40 <= x < 88 and 40 <= y < 88
            row += bytes((200, 60, 40) if inside else ((y * 2) % 256, 120, (x * 2) % 256))
        rows += bytes(row)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
    return base64.b64encode(png).decode()


def generate(endpoint: str, model: str, prompt: str, predict: int, image: str | None, timeout: float) -> dict:
    body = {"model": model, "prompt": prompt, "stream": False,
            "options": {"num_predict": predict, "temperature": 0, "seed": 1}}
    if image:
        body["images"] = [image]
    req = urllib.request.Request(endpoint.rstrip("/") + "/api/generate", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read(1 << 22))
    except urllib.error.HTTPError as e:
        raise jobs.Failure(f"{model}: Ollama answered HTTP {e.code}.") from None
    except (OSError, ValueError) as e:
        raise jobs.Failure(f"{model}: no answer from Ollama ({type(e).__name__}).") from None


def energy(who: str) -> dict | None:
    """{zone: (energy_uj, max_uj)} from the agent, or None: no RAPL, or an agent without the verb."""
    try:
        doms = agent.call(who, "host_power").get("domains") or []
    except agent.Error:
        return None
    return {d["zone"]: (d["energy_uj"], d["max_uj"]) for d in doms} or None


def joules(before: dict | None, after: dict | None) -> float | None:
    """Energy between two readings, summed over the packages; a counter that wrapped adds its
    range. None unless both readings name the same packages."""
    if not before or not after or set(before) != set(after):
        return None
    total = 0
    for z, (e0, top) in before.items():
        e1 = after[z][0]
        total += e1 - e0 if e1 >= e0 else e1 + top - e0
    return total / 1e6


_held = models.held


def timed_apps(con) -> list[tuple[str, str, str]]:
    """(app, route url, purpose) for every purpose an enrolled app times itself (contract 1.50)."""
    out = []
    for row in registry.enrolled(con):
        doc = routing.contract(row)
        rel = (doc.get("admin") or {}).get("benchmark")
        if isinstance(rel, str) and rel:
            out += [(row["app"], row["upstream"] + rel.lstrip("/"), p) for p in (doc.get("ai") or {}).get("benchmark", [])]
    return out


def _watts(j, took, declared):
    if j is not None and took > 0:
        return round(j / took, 1), "RAPL, whole CPU package"
    if declared:
        return float(declared), "declared host figure"
    return None, ""


def in_apps(ctx, declared) -> list[dict]:
    """Ask each app that times a purpose to run one job of it, watts read around the call. The app
    names the model it ran, so a row is filled only for a model the catalogue lists."""
    con, who = ctx.con, ctx.job["actor"]
    listed = {(r["backend"], r["model"]) for r in con.execute("SELECT backend, model FROM models_catalogue WHERE removed_at IS NULL")}
    out, done = [], set()
    targets = timed_apps(con)
    for i, (app, url, purpose) in enumerate(targets):
        ctx.progress(f"Measuring {purpose} in {app}", i, len(targets))
        e0 = energy(who)
        st, reply = routing._call("POST", url, ctx.issue(routing.GOVERNOR), json.dumps({"purpose": purpose}).encode(),
                                  "application/json", timeout=CALL_MAX_S)
        e1 = energy(who)
        ctx.check()
        if st != 200 or _contract.benchmark_errors(reply, purpose):
            out.append({"app": app, "purpose": purpose, "skipped": f"the app answered HTTP {st}" if st != 200
                        else "the answer failed the pinned contract checks"})
            continue
        key = (reply["backend"], reply["model"])
        if key in done or key not in listed:
            out.append({"app": app, "purpose": purpose, "model": reply["model"],
                        "skipped": "measured already" if key in done else "not in the catalogue"})
            continue
        done.add(key)
        took = float(reply["s_per_job"])
        watts, source = _watts(joules(e0, e1), took, declared)
        out.append({"model": reply["model"], "backend": reply["backend"], "purpose": purpose, "app": app,
                    "s_per_job": round(took, 2), "watts": watts, "watts_source": source})
    return out


def run(ctx):
    con, who = ctx.con, ctx.job["actor"]
    endpoint = settings.get("ai.ollama", con)
    declared = settings.get("ai.host_watts", con)
    if not endpoint and not timed_apps(con):
        raise jobs.Failure("No Ollama endpoint is set (Settings, Models, AI sizing), and no app times its own models.")
    rows, have = [], None
    if endpoint:
        have, why = models.ollama_models(endpoint)
        if have is None and not timed_apps(con):
            raise jobs.Failure(f"Ollama at {endpoint}: {why}.")
        rows = [(r["model"], json.loads(r["review_purposes_json"] or r["purposes_json"])) for r in
                con.execute("SELECT model, purposes_json, review_purposes_json FROM models_catalogue "
                            "WHERE backend='ollama' AND removed_at IS NULL ORDER BY rowid")]
    out = []
    for i, (model, purposes) in enumerate(rows):
        ctx.progress(f"Measuring {model}", i, len(rows))
        if have is None:
            out.append({"model": model, "skipped": f"Ollama at {endpoint}: {why}"})
            continue
        if not _held(model, have):
            out.append({"model": model, "skipped": "not pulled on this Ollama"})
            continue
        purpose = purposes[0] if purposes else "text.extract"
        prompt, predict = sample(purpose)
        image = picture() if purpose.startswith("vision.") else None
        generate(endpoint, model, "Say ok.", WARM_PREDICT, image, CALL_MAX_S)
        ctx.check()
        e0 = energy(who)
        t0 = time.monotonic()
        answer = generate(endpoint, model, prompt, predict, image, CALL_MAX_S)
        took = time.monotonic() - t0
        e1 = energy(who)
        ctx.check()
        watts, source = _watts(joules(e0, e1), took, declared)
        out.append({"model": model, "purpose": purpose, "s_per_job": round(took, 2), "watts": watts,
                    "watts_source": source, "tokens_out": answer.get("eval_count"),
                    "tokens_in": answer.get("prompt_eval_count")})
    out += in_apps(ctx, declared)
    ctx.progress("Measured", len(out), len(out))
    return {"endpoint": endpoint, "at": time.strftime("%Y-%m-%d"), "rows": out}


def publish(ctx, result):
    """Write each measured row; a skipped one keeps what it had."""
    for r in result["rows"]:
        if "skipped" in r:
            continue
        ctx.con.execute("UPDATE models_catalogue SET s_per_job=?, watts=?, watts_source=?, cost_measured_at=? "
                        "WHERE model=? AND backend=?",
                        (r["s_per_job"], r["watts"], r["watts_source"], result["at"], r["model"], r.get("backend", "ollama")))
