"""House checks (HMC#232, `docs/architecture.md` part 7b): the household's text model reads
what Prometheus scrapes that no HMC dashboard draws and proposes panels and alerts for this
house's own hardware; the operator accepts or rejects each.

What a product cannot know is which exporters a house runs: a SMART exporter, UniFi, a router,
a printer. HMC therefore draws none of it (part 7) and asks the model instead, per scrape job,
with everything Prometheus says about the job's families: type, HELP, how many series, one
example series' labels and its current value (values may be sent), and
what the House dashboard already draws. The model is the `text.extract` purpose, the local one
first; OpenAI only when the local one fails and its key is held sealed.

Nothing the model says is trusted: every query and alert condition is run against Prometheus
and dropped on an error or no data, a unit or a duration outside a plain pattern is replaced.
The proposals are then put to the model once more, all of them together, to choose the optimal
set: the operator is shown that set with one Accept, and everything else only under Advanced
("we cannot push the user to choose from 30 metrics"). A proposal is never
applied on its own. Accepted checks are drawn below the panels of the house's site board and
become `hmc-house-<id>` rules in the same folder (proposing checks and
the site board are one thing, the house's own monitoring), written by `services.apply_self` and
in its fingerprint, so the tick keeps them in step; a rejected one is remembered and not
proposed again."""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request

from . import central, db, models, vault

UID = "hmc-house"                       # the checks' board when the house has no site board of its own
FOLDER, FOLDER_UID = "HMC site", "hmc-site"
OLD_FOLDER_UID = "hmc-house"            # the checks' own folder until 2.99.0, removed on the next write
SILENT: dict[int, str] = {}  # accepted checks whose query returned nothing at the last write: id -> title
SKIP = re.compile(r"^(go_|process_|promhttp_|scrape_|up$|net_conntrack_|prometheus_|grafana_"
                  # a probe's own mechanics, proposed and rejected in the live run (2026-10-16)
                  r"|probe_ip_addr_hash$|probe_ip_protocol$|probe_icmp_reply_hop_limit$|probe_http_version$"
                  r"|probe_dns_lookup_time_seconds$|probe_http_redirects$|probe_http_uncompressed_body_length$"
                  # Go's zero time on a probe that does not verify the chain (insecure_skip_verify):
                  # an accepted "expires in < 7 days" fired on every host for good (homesrv, 2026-10-20)
                  r"|probe_ssl_last_chain_expiry_timestamp_seconds$)")
ZERO_TIME = -62135596800  # 0001-01-01 as a Unix time: what an exporter reports for a time it never set
BIG = 60                 # families above which a job is first narrowed by name and HELP
KEEP = 40                # what the narrowing keeps
CHUNK = 100              # names per narrowing request: 347 in one passed the local model's timeout
PICK = 12                # the optimal set's size at most: what one screen can be asked to accept
TIMEOUT = 900            # one model answer; qwen3 30b-a3b answered 23 families in 260 s on homesrv
KINDS = ("timeseries", "stat", "gauge")
_UNIT = re.compile(r"^[A-Za-z0-9_./%:-]{1,32}$")
_FOR = re.compile(r"^[1-9][0-9]{0,3}[smh]$")
OPENAI = "https://api.openai.com/v1/chat/completions"
ANTHROPIC = "https://api.anthropic.com/v1/messages"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MAX_OUT = 16_000          # a cloud answer's ceiling: the catalogue review is the longest

_run = threading.Lock()
_state_lock = threading.Lock()
_state = {"line": "", "at": None}

PROPOSE = (
    "You set up monitoring for one household's own hardware. You get the Prometheus metric families of one "
    "scrape job: name, type, HELP, how many series, one example series' labels and its current value. Propose "
    "the panels worth having on the household's House dashboard: device health, temperatures, fans, disks and "
    "their wear, power and batteries, network gear, links and clients, printers and their supplies. Skip "
    "software internals, build info and duplicates, and skip what the House dashboard already draws (listed "
    "after the families). Rules for the query: use only the metric names given, always with the job label "
    "shown, valid PromQL. A counter (type counter, or a name ending in _total) is drawn with rate() for "
    "bytes or packets and with increase(...[1d]) for errors and events; never rate() a lifetime value such "
    "as power-on time or a boot time. Unit is a Grafana unit id: celsius, percent (values 0 to 100), "
    "percentunit (values 0 to 1), bytes, bps, Bps, s, dtdurations, volt, watt, short. Kind is timeseries "
    "for something that moves, stat for a state or a count, gauge for a level with a known maximum. An alert "
    "is optional: its condition is a PromQL expression that returns series only when something is wrong, "
    "with a threshold that fits the example values (so it returns nothing now unless something already is "
    "wrong); for is a duration such as 10m. Reason is one short sentence why this matters for this house. "
    "At most 8 panels.")
NARROW = (
    "You set up monitoring for one household's own hardware. Below are the metric families one Prometheus "
    "scrape job exposes, name and HELP. Keep the ones that say something about the hardware's health or its "
    "use: temperatures, fans, disks, power, network links and devices, errors. At most {n}.")
PANELS = {"type": "object", "required": ["panels"], "properties": {"panels": {"type": "array", "items": {
    "type": "object", "required": ["title", "expr", "unit", "kind", "reason"], "properties": {
        "title": {"type": "string"}, "expr": {"type": "string"}, "legend": {"type": "string"},
        "unit": {"type": "string"}, "kind": {"type": "string", "enum": list(KINDS)},
        "alert": {"type": ["object", "null"], "properties": {
            "condition": {"type": "string"}, "for": {"type": "string"}, "summary": {"type": "string"}}},
        "reason": {"type": "string"}}}}}}
CHOOSE = (
    "You set up monitoring for one household's own hardware. Below are checks proposed for its House "
    "dashboard, one per line: id | source | title | unit | alert | why. Choose the set this household should "
    "have: the checks that tell a person something needs doing. Take first: whether a device or a service "
    "answers (probe success, link up), certificates expiring, temperatures, CPU and memory use, disk space, "
    "errors and failures; a check with an alert ahead of one without. Leave out: lifetime totals (bytes ever "
    "written, uptime), radio and protocol details, DNS lookup times, addresses and hashes, a second check "
    "that says what another already says. Fewer is better. At most {n}. Answer with the ids.")
IDS = {"type": "object", "required": ["keep"], "properties": {"keep": {"type": "array", "items": {"type": "integer"}}}}
NAMES = {"type": "object", "required": ["keep"], "properties": {"keep": {"type": "array", "items": {"type": "string"}}}}


class Unavailable(Exception):
    """The model could not be asked or answered nothing usable. `param`: the request field the
    API refused, when it named one."""

    def __init__(self, msg: str = "", param: str | None = None):
        super().__init__(msg)
        self.param = param


def note(line: str) -> None:
    with _state_lock:
        _state["line"], _state["at"] = line, int(time.time())


def state() -> dict:
    with _state_lock:
        return {**_state, "running": _run.locked()}


# --- the model -----------------------------------------------------------------------------

def _post(url: str, body: dict, headers: dict, timeout: float = TIMEOUT) -> dict:
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise Unavailable(f"HTTP {e.code}" + (f": {_why(e)}" if _why(e) else ""), param=_why(e, "param")) from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Unavailable(str(e)) from None


def _why(e: urllib.error.HTTPError, field: str = "message") -> str | None:
    """OpenAI's `error.message` (or `.param`): "HTTP 400" alone told the operator nothing
    (2026-11-12). Read once and kept on the exception; never the request, so never the key."""
    if not hasattr(e, "_hmc_err"):
        try:
            e._hmc_err = (json.loads(e.read(64 << 10) or b"{}").get("error") or {})
        except (ValueError, OSError, AttributeError):
            e._hmc_err = {}
    v = e._hmc_err.get(field) if isinstance(e._hmc_err, dict) else None
    return str(v)[:300] if v else None


def _ollama(endpoint: str, model: str, system: str, user: str, schema: dict, timeout: float = TIMEOUT) -> dict:
    r = _post(endpoint.rstrip("/") + "/api/chat", {
        "model": model, "stream": False, "format": schema, "options": {"num_ctx": 16384, "temperature": 0.2},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}, {}, timeout)
    return _json((r.get("message") or {}).get("content"))


def _openai(key: str, model: str, system: str, user: str, schema: dict, timeout: float = TIMEOUT) -> dict:
    body = {"model": model, "temperature": 0.2,
            "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema}},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    try:
        r = _post(OPENAI, body, {"Authorization": f"Bearer {key}"}, timeout)
    except Unavailable as e:
        # Reasoning models (gpt-6.1-sol) take only the default temperature and answer 400 to 0.2
        # (catalogue review, 2026-11-12); ask once more without it rather than keep a model list.
        if e.param != "temperature":
            raise
        body.pop("temperature")
        r = _post(OPENAI, body, {"Authorization": f"Bearer {key}"}, timeout)
    return _json(((r.get("choices") or [{}])[0].get("message") or {}).get("content"))


def _shaped(system: str, schema: dict) -> str:
    """A provider without OpenAI's schema-bound answer gets the schema in the instructions."""
    return f"{system}\n\nAnswer with one JSON object, nothing around it, matching this JSON schema:\n{json.dumps(schema)}"


def _unfence(s: str) -> str:
    s = (s or "").strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else ""
        s = s.rsplit("```", 1)[0]
    return s


def _anthropic(key: str, model: str, system: str, user: str, schema: dict, timeout: float = TIMEOUT) -> dict:
    r = _post(ANTHROPIC, {"model": model, "max_tokens": MAX_OUT, "system": _shaped(system, schema),
                          "messages": [{"role": "user", "content": user}]},
              {"x-api-key": key, "anthropic-version": "2023-06-01"}, timeout)
    if r.get("stop_reason") == "refusal":
        raise Unavailable("the model declined to answer")
    return _json(_unfence("".join(b.get("text", "") for b in r.get("content") or [] if b.get("type") == "text")))


def _gemini(key: str, model: str, system: str, user: str, schema: dict, timeout: float = TIMEOUT) -> dict:
    r = _post(GEMINI.format(model=model), {
        "systemInstruction": {"parts": [{"text": _shaped(system, schema)}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": MAX_OUT}},
        {"x-goog-api-key": key}, timeout)
    c = (r.get("candidates") or [{}])[0]
    return _json(_unfence("".join(p.get("text", "") for p in (c.get("content") or {}).get("parts") or []
                                  if not p.get("thought"))))


CLOUD_CALLS = {"openai": _openai, "anthropic": _anthropic, "gemini": _gemini}
NAMES = {"openai": "OpenAI", "anthropic": "Anthropic", "gemini": "Google"}


def cloud(con, value: dict, timeout: float = TIMEOUT):
    """(label, ask) for a cloud `value` whose provider's key is held, else None."""
    b, m = value.get("backend"), value.get("model")
    k = key(con, b) if b in CLOUD_CALLS and m else None
    if not k:
        return None
    return (f"{m} ({NAMES[b]})", lambda s, u, sc, f=CLOUD_CALLS[b], k=k, m=m: f(k, m, s, u, sc, timeout))


def _json(text) -> dict:
    try:
        d = json.loads(text or "")
    except ValueError:
        raise Unavailable("the answer is not JSON") from None
    if not isinstance(d, dict):
        raise Unavailable("the answer is not a JSON object")
    return d


def key(con, provider: str) -> str | None:
    """A cloud provider's key (central.PROVIDER_REF), only when it is stored sealed and still opens
    to its fingerprint."""
    rid = central.PROVIDER_REF[provider]
    ref = central.get_ref(con, rid)
    if not ref or not ref["secret_enc"] or not ref["secret_fp"]:
        return None
    opened = vault.open_(rid, ref["secret_enc"])
    return opened if opened is not None and central.fp(opened) == ref["secret_fp"] else None


def openai_key(con) -> str | None:
    return key(con, "openai")


def providers(con, timeout: float = TIMEOUT) -> list[tuple[str, object]]:
    """[(label, ask)] in the order to try: HMC's own model (models.own: its row in By purpose, else
    the household's text.extract), then OpenAI as the fallback of a local one (operator,
    2026-10-16). A cloud model of any provider whose key is held is asked alone. `timeout` per
    answer: a page button waits seconds, not the house check's quarter hour."""
    v = models.own(con)
    out, okey = [], openai_key(con)
    if v.get("backend") == "ollama" and v.get("endpoint") and v.get("model"):
        out.append((f"{v['model']} (local)",
                    lambda s, u, sc, ep=v["endpoint"], m=v["model"]: _ollama(ep, m, s, u, sc, timeout)))
    c = cloud(con, v, timeout)
    if c:
        out.append(c)
    elif okey and v.get("backend") in ("ollama", None, "none"):
        out.append((f"{models.CLOUD_TEXT} (OpenAI)",
                    lambda s, u, sc, k=okey, m=models.CLOUD_TEXT: _openai(k, m, s, u, sc, timeout)))
    return out


def ask(provs: list, system: str, user: str, schema: dict) -> tuple[dict, str]:
    errors = []
    for label, fn in provs:
        try:
            return fn(system, user, schema), label
        except Unavailable as e:
            errors.append(f"{label}: {e}")
    raise Unavailable("; ".join(errors) or "no text model: set text.extract under Settings, Models")


# --- what Prometheus holds -----------------------------------------------------------------

def _names(exprs) -> set[str]:
    return {w for x in exprs for w in re.findall(r"[a-zA-Z_:][a-zA-Z0-9_:]*", x)}


def _exprs(d: dict) -> list[str]:
    out = []
    for p in (d or {}).get("panels") or []:
        for q in [p] + (p.get("panels") or []):
            out += [t["expr"] for t in q.get("targets") or [] if isinstance(t.get("expr"), str)]
    return out


def _house_drawn(boards: list[dict]) -> list[str]:
    """What the house's own site boards already draw, so it is not proposed again."""
    out = []
    for d in boards:
        for p in d.get("panels") or []:
            for q in [p] + (p.get("panels") or []):
                for t in q.get("targets") or []:
                    if isinstance(t.get("expr"), str):
                        out.append(f"{q.get('title', '')}: {t['expr']}")
    return out[:80]


def candidates(con, svc: str, ds: str) -> dict[str, list[str]]:
    """{job: [family, ...]}: the jobs that are not HMC's own (an app it governs, itself, its
    probes, the edge, tunnel and container exporters HMC Infra draws), minus the families
    HMC's dashboards already draw and software internals."""
    from . import services
    by: dict[str, set] = {}
    for x in services._prom(con, svc, ds, 'count by (job, __name__) ({__name__=~".+"})'):
        m = x.get("metric") or {}
        if m.get("job") and m.get("__name__"):
            by.setdefault(m["job"], set()).add(m["__name__"])
    own = {r[0] for r in con.execute("SELECT app FROM apps")} | {services.SELF, "hmc-probe"}
    infra_only = {v for k, v in services.OPTIONAL.items() if k != "host"}
    drawn = _names(_exprs(services.infra(list(services.OPTIONAL), "x", [], "")))
    out = {}
    for job, fams in sorted(by.items()):
        if job in own or fams & infra_only:
            continue
        keep = sorted(f for f in fams if not SKIP.match(f) and f not in drawn)
        if keep:
            out[job] = keep
    return out


def describe(con, svc: str, ds: str, job: str, fams: list[str], meta: dict) -> list[str]:
    """One line per family: name [type] HELP | n series | e.g. {labels} = value."""
    from . import services
    lines = []
    for f in fams:
        h = (meta.get(f) or meta.get(re.sub(r"_(total|bucket|sum|count)$", "", f)) or [{}])[0]
        try:
            rs = services._prom(con, svc, ds, f'{f}{{job="{job}"}}')
        except services.Step:
            rs = []
        ex = rs[0] if rs else None
        lab = {k: v for k, v in (ex or {}).get("metric", {}).items() if k not in ("__name__", "job")}
        val = ex["value"][1] if ex and ex.get("value") else "-"
        lines.append(f'{f} [{h.get("type", "")}] {h.get("help", "")[:100]} | {len(rs)} series | '
                     f'e.g. {json.dumps(lab, ensure_ascii=False)[:180]} = {val}')
    return lines


def _filter(expr: str) -> bool:
    """A panel whose query is a comparison at its top level (`x > 0`, `x == 64`): it draws the
    series that pass a test, not the value, and goes blank when the test fails (live run,
    2026-10-16: 6 of 35). `bool` comparisons and comparisons inside brackets are values."""
    depth, i = 0, 0
    while i < len(expr):
        ch = expr[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch in '"\'':                 # a label value may hold anything
            j = expr.find(ch, i + 1)
            i = j if j > 0 else len(expr)
        elif depth == 0 and ch in "=!<>" and expr[i:i + 2] not in ("=~", "!~"):
            rest = expr[i:].lstrip("=!<>").lstrip()
            if not rest.startswith("bool"):
                return True
        i += 1
    return False


def _unset(x: dict) -> bool:
    """A sample at or near Go's zero time: a timestamp the exporter never set, not a value."""
    try:
        return float((x.get("value") or [0, "0"])[1]) <= ZERO_TIME + 10 ** 9
    except (TypeError, ValueError):
        return False


def _check(con, svc: str, ds: str, p: dict) -> dict | None:
    """A proposed panel made safe, or None: its query must run and return data."""
    from . import services
    expr = str(p.get("expr") or "").strip()
    title = " ".join(str(p.get("title") or "").split())[:80]
    if not expr or not title or len(expr) > 600:
        return None
    try:
        rs = services._prom(con, svc, ds, expr)
    except services.Step:
        return None
    if not rs or any(_unset(x) for x in rs):
        return None
    series = len(rs)
    if _filter(expr):
        return None
    unit = str(p.get("unit") or "")
    if unit == "percent" and re.search(r"_ratio\b", expr):
        unit = "percentunit"              # a *_ratio is 0 to 1; the model called it percent (live run)
    out = {"title": title, "expr": expr, "legend": str(p.get("legend") or "")[:80],
           "unit": unit if _UNIT.match(unit) else "short",
           "kind": p.get("kind") if p.get("kind") in KINDS else "timeseries",
           "reason": " ".join(str(p.get("reason") or "").split())[:240], "series": series,
           "alert": None, "fires": None}
    a = p.get("alert") if isinstance(p.get("alert"), dict) else {}
    cond = str(a.get("condition") or "").strip()
    if cond and len(cond) <= 600:
        try:
            fires = len(services._prom(con, svc, ds, cond))
            dur = str(a.get("for") or "")
            out["alert"] = {"condition": cond, "for": dur if _FOR.match(dur) else "10m",
                            "summary": " ".join(str(a.get("summary") or out["reason"]).split())[:240]}
            out["fires"] = fires
        except services.Step:
            pass
    return out


# --- the run --------------------------------------------------------------------------------

def start(con, who: str, what: str = "ask") -> str:
    """Ask in the background: "ask" for proposals and then the optimal set, "choose" for the set
    only (proposals from before 1.67.0 have none). Returns the model it will ask first, or raises
    Unavailable."""
    from . import services
    if not services.enrolled(con, services.SELF, "monitoring"):
        raise Unavailable("monitor HMC first: the checks need its Grafana")
    provs = providers(con)
    if not provs:
        raise Unavailable("no text model: set text.extract under Settings, Models")
    if not _run.acquire(blocking=False):
        raise Unavailable("a proposal is already being made")
    note(f"Starting with {provs[0][0]}")

    def body():
        try:
            if what == "choose":
                _choose_run(who, provs)
            else:
                run(who, provs)
        except Exception as e:      # the fold must not show a run going on forever
            note(f"Stopped: {e!r}"[:300])
        finally:
            _run.release()
    threading.Thread(target=body, name="house-checks", daemon=True).start()
    return provs[0][0]


def run(who: str, provs: list) -> None:
    from . import services
    t0 = time.time()
    con = db.connect(create=False)
    try:
        _, svc, _ = services.mode(con, "monitoring")
        ds = services._datasource_uid(con, svc)
        jobs = candidates(con, svc, ds)
        meta = (services._gf(con, svc, "GET", f"api/datasources/proxy/uid/{ds}/api/v1/metadata") or {}).get("data") or {}
        drawn = _house_drawn(services._site_boards(svc)[0])
        known = {(r["job"], r["expr"]) for r in con.execute("SELECT job, expr FROM house_checks WHERE state!='proposed'")}
        added = dropped = 0
        used, failed = set(), []
        for i, (job, fams) in enumerate(jobs.items(), 1):
            try:
                if len(fams) > BIG:
                    note(f"{job} ({i} of {len(jobs)}): narrowing {len(fams)} families")
                    keep, parts = [], [fams[k:k + CHUNK] for k in range(0, len(fams), CHUNK)]
                    for part in parts:
                        lines = [f'{f} {((meta.get(f) or [{}])[0].get("help") or "")[:70]}' for f in part]
                        d, label = ask(provs, NARROW.format(n=-(-KEEP // len(parts))),
                                       f'job="{job}"\n' + "\n".join(lines), NAMES)
                        used.add(label)
                        keep += [f for f in d.get("keep") or [] if f in part][:-(-KEEP // len(parts))]
                    keep = keep[:KEEP]
                    fams = keep or fams[:KEEP]
                note(f"{job} ({i} of {len(jobs)}): asking about {len(fams)} families")
                ctx = "\n".join(describe(con, svc, ds, job, fams, meta))
                if drawn:
                    ctx += "\n\nAlready on the House dashboard:\n" + "\n".join(drawn)
                d, label = ask(provs, PROPOSE, f'job="{job}"\n{ctx}', PANELS)
                used.add(label)
            except Unavailable as e:
                failed.append(f"{job}: {e}")
                continue
            con.execute("DELETE FROM house_checks WHERE job=? AND state='proposed'", (job,))
            for p in (d.get("panels") or [])[:8]:
                c = _check(con, svc, ds, p) if isinstance(p, dict) else None
                if not c or (job, c["expr"]) in known:
                    dropped += 1
                    continue
                known.add((job, c["expr"]))
                con.execute("INSERT INTO house_checks(job, title, expr, legend, unit, kind, alert, reason, series, "
                            "fires, state, model, at, by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (job, c["title"], c["expr"], c["legend"], c["unit"], c["kind"],
                             json.dumps(c["alert"]) if c["alert"] else None, c["reason"], c["series"], c["fires"],
                             "proposed", label, int(time.time()), who))
                added += 1
            con.commit()
        picked = ""
        if added:
            note(f"Choosing the optimal set of {added}")
            try:
                n, label = choose(con, provs)
                used.add(label)
                picked = f", {n} chosen"
            except Unavailable as e:
                failed.append(f"choosing: {e}")
        mins = max(1, round((time.time() - t0) / 60))
        line = (f"{added} proposed{picked}, {dropped} dropped (no data, an invalid query or already decided), "
                f"{len(jobs)} jobs in {mins} min by {', '.join(sorted(used)) or 'no model'}")
        if failed:
            line += f"; not answered: {'; '.join(failed)}"
        note(line[:600])
        db.audit(con, who, "house-propose", UID, line[:300])
        con.commit()
    finally:
        con.close()


def choose(con, provs: list) -> tuple[int, str]:
    """The optimal set: every proposal at once, so the model compares across sources (the per-job
    ask cannot: it kept a router's temperature and its probe's hop limit alike). Sets `pick`."""
    rows = list(con.execute("SELECT * FROM house_checks WHERE state='proposed' ORDER BY job, id"))
    # a proposal over a skipped family (one made before it was skipped) is never chosen: the
    # model kept a probe's IP hash although told to leave hashes out (live, 2026-10-16)
    rows = [r for r in rows if not any(SKIP.match(n) for n in _names([r["expr"]]))]
    if not rows:
        return 0, "no model"
    lines = [f'{r["id"]} | {r["job"]} | {r["title"]} | {r["unit"]} | '
             f'{"alert" if r["alert"] else "-"} | {r["reason"]}' for r in rows]
    d, label = ask(provs, CHOOSE.format(n=PICK), "\n".join(lines), IDS)
    ids = {r["id"] for r in rows}
    keep = [i for i in d.get("keep") or [] if isinstance(i, int) and i in ids][:PICK]
    con.execute("UPDATE house_checks SET pick=0 WHERE state='proposed'")
    con.executemany("UPDATE house_checks SET pick=1 WHERE id=?", [(i,) for i in keep])
    con.commit()
    return len(keep), label


def _choose_run(who: str, provs: list) -> None:
    con = db.connect(create=False)
    try:
        n, label = choose(con, provs)
        note(f"{n} chosen of the proposals by {label}")
        db.audit(con, who, "house-choose", UID, f"{n} chosen by {label}")
        con.commit()
    except Unavailable as e:
        note(f"Not chosen: {e}"[:600])
    finally:
        con.close()


def accept_chosen(con, who: str) -> str:
    """Accept the optimal set in one step; the rest stays proposed, under Advanced."""
    rows = list(con.execute("SELECT id, job, title FROM house_checks WHERE state='proposed' AND pick=1"))
    if not rows:
        raise Unavailable("no chosen checks to accept")
    con.execute("UPDATE house_checks SET state='accepted', by=?, at=? WHERE state='proposed' AND pick=1",
                (who, int(time.time())))
    db.audit(con, who, "house-accept", UID, f"{len(rows)} chosen: " + ", ".join(r["title"] for r in rows)[:250])
    return f"{len(rows)} checks accepted"


def decide(con, check_id: int, accept: bool, who: str) -> str:
    row = con.execute("SELECT * FROM house_checks WHERE id=?", (check_id,)).fetchone()
    if not row:
        raise Unavailable("no such check")
    st = "accepted" if accept else "rejected"
    con.execute("UPDATE house_checks SET state=?, by=?, at=? WHERE id=?", (st, who, int(time.time()), check_id))
    db.audit(con, who, f"house-{'accept' if accept else 'reject'}", UID, f"{row['job']}: {row['title']}")
    return f"{row['title']} {st}"


def report(con) -> dict:
    from . import services
    rows = [dict(r) for r in con.execute("SELECT * FROM house_checks ORDER BY job, id")]
    for r in rows:
        r["alert"] = json.loads(r["alert"]) if r["alert"] else None
    provs = providers(con)
    return {"enabled": bool(services.enrolled(con, services.SELF, "monitoring")), **state(),
            "model": provs[0][0] if provs else None, "fallback": provs[1][0] if len(provs) > 1 else None,
            "proposed": [r for r in rows if r["state"] == "proposed"],
            "chosen": [r for r in rows if r["state"] == "proposed" and r["pick"]],
            "accepted": [r for r in rows if r["state"] == "accepted"],
            "silent": [t for i, t in SILENT.items() if any(r["id"] == i and r["state"] == "accepted" for r in rows)],
            "rejected": sum(r["state"] == "rejected" for r in rows)}


# --- what is written ------------------------------------------------------------------------

def accepted(con) -> list[dict]:
    """The accepted checks to write, less any over a family SKIP names: a family found
    meaningless after it was accepted stops being drawn and alerted on, with no click."""
    rows = []
    for r in con.execute("SELECT * FROM house_checks WHERE state='accepted' ORDER BY job, id"):
        r = dict(r)
        r["alert"] = json.loads(r["alert"]) if r["alert"] else None
        if not any(SKIP.match(n) for n in _names([r["expr"], (r["alert"] or {}).get("condition", "")])):
            rows.append(r)
    return rows


def live(con, svc: str, ds: str, checks: list[dict]) -> list[dict]:
    """The accepted checks whose query returns data now. A check is tried when it is proposed,
    but a job renamed later leaves it empty: six UniFi panels queried job="unifipoller" for weeks
    after the job became unpoller (2026-11-29). An empty one is neither drawn nor alerted on, and
    the House fold names it, so it is fixed or removed instead of sitting blank on the board."""
    from . import services
    out = []
    SILENT.clear()
    for c in checks:
        try:
            ok = bool(services._prom(con, svc, ds, c["expr"]))
        except services.Step:
            ok = False
        if ok:
            out.append(c)
        else:
            SILENT[c["id"]] = c["title"]
    return out


def blank() -> dict:
    """The board the checks are drawn on when the house has no site board."""
    return {"uid": UID, "title": "Site", "tags": ["site"], "schemaVersion": 39, "links": [],
            "time": {"from": "now-24h", "to": "now"}, "refresh": "1m", "panels": [], "id": None}


def dashboard(checks: list[dict], board: dict) -> dict:
    """`board` with the checks below its own panels, one row per job."""
    from . import services
    g = services._Grid()
    job = None
    for c in checks:
        if c["job"] != job:
            job = c["job"]
            g.row(job)
        if c["kind"] == "timeseries":
            g.add(services._series(c["title"], [(c["expr"], c["legend"])], c["unit"], c["reason"]), 12, 7)
        else:
            p = services._stat(c["title"], c["expr"], c["unit"], c["reason"], legend=c["legend"])
            if c["kind"] == "gauge":
                p["type"] = "gauge"
            g.add(p, 6, 5)
    own = board.get("panels") or []
    below = max((p["gridPos"].get("y", 0) + p["gridPos"].get("h", 0) for p in own
                 if isinstance(p.get("gridPos"), dict)), default=0)
    for p in g.panels:
        p["gridPos"]["y"] += below
    return {**board, "panels": own + g.panels}


def rule(c: dict, ds: str) -> dict:
    """An accepted alert, one instance per series its condition returns: `group without ()`
    keeps each series' labels at the value 1, so the message names the instance or device. A
    count() said only that something somewhere was true (homesrv, 2026-10-20: "SSL Cert Expiry"
    with no host). No data is OK: a condition that returns nothing is a house that is fine."""
    def expr(ref, model):
        return {"refId": ref, "datasourceUid": "__expr__",
                "model": {"refId": ref, **model, "datasource": {"type": "__expr__", "uid": "__expr__"}}}
    a = c["alert"]
    return {"uid": f"{UID}-{c['id']}", "title": c["title"], "orgID": 1, "folderUID": FOLDER_UID,
            "ruleGroup": FOLDER_UID, "condition": "C",
            "data": [{"refId": "A", "relativeTimeRange": {"from": 600, "to": 0}, "datasourceUid": ds,
                      "model": {"refId": "A", "expr": f"group without () ({a['condition']})", "instant": True,
                                "datasource": {"type": "prometheus", "uid": ds}}},
                     expr("B", {"type": "reduce", "reducer": "last", "expression": "A"}),
                     expr("C", {"type": "threshold", "expression": "B",
                                "conditions": [{"evaluator": {"type": "gt", "params": [0]}}]})],
            "noDataState": "OK", "execErrState": "Error", "for": a["for"],
            "labels": {"severity": "warning", "source": "house", "job": c["job"]},
            "annotations": {"summary": a["summary"]}}
