"""Auto-troubleshooting (HMC#681, docs/architecture.md): new exceptions in the logs, read by the
household's model into reports a person can act on, under a spend cap.

The lines come from the Logs product's Loki (HMC#680) through Grafana's data source proxy, the
path HMC already holds a key for (services._gf), so HMC needs no new network grant. A scan reads
the final line of each exception since the last scan: a Python traceback's `pkg.SomeError: text`,
a Go `panic:`. Each is grouped by a fingerprint of its service and the line with its numbers,
quotes and hex taken out, so one fault met a thousand times is one row with a count.

A row seen for the first time is analysed: the lines before it back to `Traceback`, scrubbed of
credentials, go to the AI gateway as HMC's own `text.ask` job (aigate.run, so every attempt is
an `ai_call` row with its cost, the household ladder and each provider's monthly limit apply).
The model answers in a fixed shape: what broke, the cause, the evidence lines, the fix, the
owning repo and a severity. Nothing it says is acted on: a person reads each one in System ›
Observability › Exceptions and approves it (kept to be filed) or dismisses it. `file` puts an
approved report on the owning repo's issue tracker; it is reached by the API only until the
reporter's screen lands (refs HMC#681).

Spend is bounded twice: a run analyses at most `troubleshoot.run_max` new rows, and no analysis
starts once this month's troubleshoot calls cost `troubleshoot.month_cap` (household currency).
A call is priced after it returns, so the cap can be passed by one call; a row past the cap
waits as `waiting` and is the first analysed next month. A local model whose cost is unknown
counts only against `run_max`.

The reporter is an interface of one call (`Forge.file`); Forgejo (the forge) is the one written,
GitHub's issues API takes the same body and is the next one."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import aigate, central, db, inflow, ops, registry, services, settings, vault

JOB = "troubleshoot"
PURPOSE = "text.ask"
LINE_WAIT = 900        # seconds a report waits for the local model: nobody is watching this one
CONTRACT = {"ai": {"purposes": [PURPOSE]}}      # HMC asks as an app would, through aigate.run
SINCE_MAX = 24 * 3600        # a first scan, or one after a long stop, reads one day back
LINES_MAX = 2000             # final lines one scan reads
CONTEXT_S = 5                # seconds before a final line searched for its traceback
CONTEXT_LINES = 60
EXCERPT_MAX = 6000           # characters of log sent to the model
FORGE_REF = "troubleshoot/forge"      # vault.seal's id for the forge token
FINAL = (r"^(panic: .+|[A-Za-z_][A-Za-z0-9_.]*(Error|Exception|Exit|Interrupt)(: .*)?)$")
STATES = ("new", "waiting", "reported", "approved", "filed", "dismissed", "failed")
SEVERITIES = ("low", "medium", "high")
_run = threading.Lock()
_state = {"running": False, "line": ""}

SCHEMA = {
    "type": "object",
    "required": ["title", "summary", "cause", "evidence", "fix", "repo", "severity", "actionable"],
    "properties": {
        "title": {"type": "string"}, "summary": {"type": "string"}, "cause": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"}}, "fix": {"type": "string"},
        "repo": {"type": "string"}, "severity": {"enum": list(SEVERITIES)}, "actionable": {"type": "boolean"}}}

SYSTEM = (
    "You troubleshoot a self-hosted household server. You get one exception from one service's log, "
    "the lines before it, the service's image and how often it was seen. Answer with one JSON object: "
    "title (under 80 characters, names the fault, not the symptom), summary (one sentence), cause (the "
    "most likely cause, say how sure you are), evidence (up to 5 log lines, copied exactly, that support "
    "the cause), fix (concrete steps a developer takes: the file or setting and the change), repo (the "
    "repository given, or empty when the fault is outside it), severity (low: noise or one retry; medium: "
    "a feature fails; high: data loss or the service is down), actionable (false when nothing in the "
    "service can fix it, such as a client hanging up). Say only what the lines show.")

# Credentials a library may print: URL userinfo, Telegram's bot path, key=value pairs, bearer
# tokens, then anything long enough to be a key. Applied to every line before it leaves HMC.
_SCRUB = [
    (re.compile(r"(?i)(://)[^/@\s]+@"), r"\1<cred>@"),
    (re.compile(r"(?i)bot\d{6,}:[A-Za-z0-9_-]{20,}"), "bot<token>"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+"), r"\1 <v>"),
    (re.compile(r"(?i)\b(?P<k>password|passwd|pass|secret|token|api[_-]?key|key|cookie|session)"
                r"(?P<sep>\s*[=:]\s*|\"\s*:\s*\")[^\s\"&,;]+"), r"\g<k>\g<sep><v>"),
    (re.compile(r"[A-Za-z0-9+/_=-]{32,}"), "<long>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
]


def scrub(line: str) -> str:
    for rx, to in _SCRUB:
        line = rx.sub(to, line)
    return line


def normal(line: str) -> str:
    """The line with what varies between two meetings of one fault taken out."""
    s = re.sub(r"'[^']*'|\"[^\"]*\"", "<s>", line.strip())
    s = re.sub(r"0x[0-9a-fA-F]+|\b[0-9a-f]{8,}\b", "<h>", s)
    s = re.sub(r"\d+", "<n>", s)
    return s[:300]


def fingerprint(service: str, line: str) -> str:
    return hashlib.sha256(f"{service}\n{normal(line)}".encode()).hexdigest()[:16]


def kind_of(line: str) -> str:
    """`sqlite3.OperationalError`, `panic`: the part of a final line that names the fault."""
    return "panic" if line.startswith("panic:") else line.split(":", 1)[0].strip()


# --- what a scan reads ------------------------------------------------------------------------

def _loki(con, svc: str, path: str, params: dict) -> dict:
    q = urllib.parse.urlencode(params)
    return services._gf(con, svc, "GET", f"api/datasources/proxy/uid/{services.LOKI_UID}/loki/api/v1/{path}?{q}",
                        timeout=60) or {}


def finals(con, svc: str, start: int, end: int) -> list[tuple[str, int, str]]:
    """(service, time ns, line) of each exception's final line in [start, end), oldest first."""
    out = _loki(con, svc, "query_range", {"query": f'{{service_name=~".+"}} |~ `{FINAL}`', "limit": LINES_MAX,
                                          "start": f"{start}000000000", "end": f"{end}000000000",
                                          "direction": "forward"})
    rows = []
    for s in (out.get("data") or {}).get("result") or []:
        name = (s.get("stream") or {}).get("service_name") or "unknown_service"
        for t, line in s.get("values") or []:
            rows.append((name, int(t), line.rstrip("\n")))
    return sorted(rows, key=lambda r: r[1])


def context(con, svc: str, service: str, t_ns: int, final: str) -> list[str]:
    """The lines of `service` up to the final line, from its last `Traceback` on."""
    out = _loki(con, svc, "query_range", {"query": f'{{service_name="{service}"}}', "limit": CONTEXT_LINES,
                                          "start": str(t_ns - CONTEXT_S * 10**9), "end": str(t_ns + 1),
                                          "direction": "forward"})
    lines = sorted(((int(t), ln.rstrip("\n")) for s in (out.get("data") or {}).get("result") or []
                    for t, ln in s.get("values") or []), key=lambda x: x[0])
    text = [ln for _, ln in lines]
    start = max((i for i, ln in enumerate(text) if ln.startswith("Traceback (most recent call last)")), default=None)
    got = text[start:] if start is not None else text[-10:]
    return got if got and got[-1] == final else got + [final]


# --- the rows ---------------------------------------------------------------------------------

def values(con) -> dict:
    return {k.split(".", 1)[1]: settings.get(k, con) for k in settings.TROUBLESHOOT}


def spent(con, now: int | None = None) -> tuple[float, str]:
    """(this month's troubleshoot spend, household currency): ai_call rows of HMC's job only."""
    cur = settings.get("ai.currency", con)
    t = time.localtime(now or time.time())
    first = int(time.mktime((t.tm_year, t.tm_mon, 1, 0, 0, 0, 0, 0, -1)))
    row = con.execute("SELECT COALESCE(SUM(cost), 0) FROM ai_call WHERE app='hmc' AND job LIKE ? AND at >= ? "
                      "AND currency=?", (f"{JOB}:%", first, cur)).fetchone()
    return float(row[0] or 0), cur


def repo_of(con, service: str) -> str:
    """The forge repo that builds the service's image (`labmk/hmbi`), or "" for an image from
    elsewhere. A container is named `<app>-<part>`; HMC's own is `hmc-hmc`."""
    app = service.split("-", 1)[0]
    if app == "hmc":
        return forge(con)["hmc_repo"]          # HMC holds no record of where it is built
    m = ops.settings(con, app).get("manifest") if registry.get(con, app) else None
    image = (m or {}).get("image", "")
    reg = settings.get("ops.registry", con).rstrip("/")
    if not image or not reg or not image.startswith(reg + "/"):
        return ""
    return image[len(reg) + 1:].rsplit(":", 1)[0].split("@", 1)[0]


def image_of(con, service: str) -> str:
    app = service.split("-", 1)[0]
    m = ops.settings(con, app).get("manifest") if registry.get(con, app) else None
    return (m or {}).get("image", "")


def record(con, service: str, t_ns: int, line: str) -> tuple[str, bool]:
    """(fingerprint, first time): the row counted, or made."""
    fp, at = fingerprint(service, line), t_ns // 10**9
    if con.execute("UPDATE troubleshoot_issues SET count=count+1, last_at=MAX(last_at, ?) WHERE fp=?",
                   (at, fp)).rowcount:
        return fp, False
    con.execute("INSERT INTO troubleshoot_issues (fp, service, kind, line, first_at, last_at, count, state, at) "
                "VALUES (?,?,?,?,?,?,1,'new',?)", (fp, service, kind_of(line), scrub(line)[:500], at, at, at))
    return fp, True


def analyse(con, svc: str, fp: str, t_ns: int) -> dict:
    """One row's report from the model; the row's state follows the outcome."""
    row = con.execute("SELECT * FROM troubleshoot_issues WHERE fp=?", (fp,)).fetchone()
    lines = [scrub(ln) for ln in context(con, svc, row["service"], t_ns, row["line"])]
    excerpt = "\n".join(lines)[-EXCERPT_MAX:]
    repo = repo_of(con, row["service"])
    prompt = (f"Service: {row['service']}\nImage: {image_of(con, row['service']) or 'unknown'}\n"
              f"Repository: {repo or 'none (not built here)'}\nSeen: {row['count']} times since "
              f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(row['first_at']))} UTC\n\nLog:\n{excerpt}")
    req = {"purpose": PURPOSE, "job": f"{JOB}:{fp}", "rung": "basic",
           "input": {"system": SYSTEM + " Schema: " + json.dumps(SCHEMA), "prompt": prompt, "format": "json"}}
    try:
        got = aigate.run(con, "hmc", CONTRACT, req, wait=LINE_WAIT)
    except aigate.Refused as e:
        if e.status == 503:          # the local model never got to it: the row waits for the next run
            con.execute("UPDATE troubleshoot_issues SET state='waiting' WHERE fp=?", (fp,))
            return {"fp": fp, "error": e.body["why"]}
        con.execute("UPDATE troubleshoot_issues SET state='failed', report=? WHERE fp=?",
                    (json.dumps({"why": e.body.get("why") or e.body.get("error")}), fp))
        return {"fp": fp, "error": e.body.get("why") or e.body.get("error")}
    rep = shape(json.loads(got["output"]), repo)
    cost = got.get("cost") or {}
    con.execute("UPDATE troubleshoot_issues SET state='reported', report=?, excerpt=?, model=?, cost=?, currency=? "
                "WHERE fp=?", (json.dumps(rep), excerpt, got["model"], cost.get("amount"), cost.get("currency"), fp))
    return {"fp": fp, "report": rep}


def shape(rep: dict, repo: str) -> dict:
    """The model's answer held to the schema: strings cut, unknown keys and values dropped. The
    repo is ours, never the model's: a report is filed only where the image is built."""
    s = lambda k, n: str(rep.get(k) or "")[:n]
    ev = [str(x)[:300] for x in rep.get("evidence") or [] if isinstance(x, (str, int, float))][:5]
    return {"title": s("title", 120) or "Exception", "summary": s("summary", 400), "cause": s("cause", 1500),
            "evidence": ev, "fix": s("fix", 2000), "repo": repo,
            "severity": rep.get("severity") if rep.get("severity") in SEVERITIES else "medium",
            "actionable": rep.get("actionable") is not False}


def scan(con, who: str, now: int | None = None) -> dict:
    """One run: read, count, analyse new rows under the caps."""
    now = int(now or time.time())
    v = values(con)
    m, svc, why = services.mode(con, "monitoring")
    if not svc:
        raise services.Step(why or "Grafana is not installed")
    if not services.loki_source(con):
        raise services.Step("install Logs (Loki) from the App Store first")
    last = con.execute("SELECT MAX(until) FROM troubleshoot_runs").fetchone()[0]
    start = max(int(last or 0), now - SINCE_MAX)
    found, new = 0, []
    for service, t, line in finals(con, svc, start, now):
        if inflow.RUN_POD.match(service):
            continue             # a throwaway instance's failures are the run's figures, not a report
        fp, first = record(con, service, t, line)
        found += 1
        if first:
            new.append((fp, t))
    # rows that waited for the cap or a model come first, oldest first, then this scan's
    waiting = [(r["fp"], r["last_at"] * 10**9) for r in con.execute(
        "SELECT fp, last_at FROM troubleshoot_issues WHERE state IN ('waiting', 'new') ORDER BY first_at")
        if r["fp"] not in {f for f, _ in new}]
    queue = waiting + new
    cap, run_max = float(v["month_cap"] or 0), int(v["run_max"])
    analysed, errors = 0, []
    for fp, t in queue:
        if analysed >= run_max or spent(con, now)[0] >= cap:
            con.execute("UPDATE troubleshoot_issues SET state='waiting' WHERE fp=? AND state='new'", (fp,))
            continue
        out = analyse(con, svc, fp, t)
        con.commit()
        analysed += 1
        if out.get("error"):
            errors.append(out["error"])
    money, cur = spent(con, now)
    line = (f"{found} exception lines, {len(new)} new, {analysed} analysed, "
            f"{money:.2f} {cur} spent this month of {cap:.2f}")
    con.execute("INSERT INTO troubleshoot_runs (at, until, by, found, new, analysed, filed, line, errors) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (now, now, who, found, len(new), analysed, 0, line,
                                               json.dumps(errors[:5])))
    db.audit(con, who, "troubleshoot-run", "hmc", line)
    return {"line": line, "errors": errors}


# --- filing -----------------------------------------------------------------------------------

class Unavailable(Exception):
    pass


def forge(con) -> dict:
    row = con.execute("SELECT url, hmc_repo, token_enc, token_fp FROM troubleshoot_forge WHERE id=1").fetchone()
    if not row:
        return {"url": "", "hmc_repo": "", "token": None, "kind": "forgejo"}
    tok = vault.open_(FORGE_REF, row["token_enc"]) if row["token_enc"] else None
    return {"url": row["url"], "hmc_repo": row["hmc_repo"], "kind": "forgejo",
            "token": tok if tok and central.fp(tok) == row["token_fp"] else None}


def set_forge(con, who: str, url: str, token: str, hmc_repo: str = "") -> str:
    url, hmc_repo = url.strip().rstrip("/"), hmc_repo.strip().strip("/")
    if url and not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?", url):
        raise ValueError("the forge's address: https://host, no path")
    if hmc_repo and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", hmc_repo):
        raise ValueError("HMC's repository: owner/name")
    old = con.execute("SELECT token_enc, token_fp FROM troubleshoot_forge WHERE id=1").fetchone()
    enc, fp_ = (old["token_enc"], old["token_fp"]) if old else (None, None)
    if token.strip():
        enc = vault.seal(FORGE_REF, token.strip())
        if enc is None:
            raise ValueError("HMC has no secrets key, so it cannot keep a token")
        fp_ = central.fp(token.strip())
    con.execute("INSERT INTO troubleshoot_forge (id, url, hmc_repo, token_enc, token_fp, at, by) VALUES (1,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET url=excluded.url, hmc_repo=excluded.hmc_repo, "
                "token_enc=excluded.token_enc, token_fp=excluded.token_fp, at=excluded.at, by=excluded.by",
                (url, hmc_repo, enc, fp_, int(time.time()), who))
    db.audit(con, who, "troubleshoot-forge", "hmc", f"{url or 'no forge'}, token {fp_ or 'none'}")
    return url


def body(row, rep: dict) -> str:
    ev = "\n".join(rep["evidence"])
    return (f"{rep['summary']}\n\n**Cause.** {rep['cause']}\n\n**Fix.** {rep['fix']}\n\n"
            f"**Evidence** (`{row['service']}`, seen {row['count']} times):\n\n```\n{ev or row['line']}\n```\n\n"
            f"Severity: {rep['severity']}. Reported by HMC Auto-troubleshooting ({row['model']}); "
            f"fingerprint `{row['fp']}`.\n\nverify: no `{row['kind']}` line with this fingerprint in a week of "
            f"System > Auto-troubleshooting.")


def _post(url: str, token: str, payload: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST", headers={
        "Authorization": f"token {token}", "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise Unavailable(f"the forge answered HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Unavailable(f"the forge: {e}") from None


def file(con, fp: str, who: str) -> str:
    """The row's report as an issue on its repo; the issue's address."""
    row = con.execute("SELECT * FROM troubleshoot_issues WHERE fp=?", (fp,)).fetchone()
    if not row or not row["report"] or row["state"] not in ("reported", "approved"):
        raise Unavailable("only a report not yet filed can be filed")
    rep = json.loads(row["report"])
    if not rep.get("repo"):
        raise Unavailable("its image is not built here, so there is no repo to file to")
    f = forge(con)
    if not f["url"] or not f["token"]:
        raise Unavailable("set the forge and its token first")
    got = _post(f"{f['url']}/api/v1/repos/{rep['repo']}/issues", f["token"],
                {"title": rep["title"], "body": body(row, rep)})
    link = got.get("html_url") or ""
    con.execute("UPDATE troubleshoot_issues SET state='filed', filed_url=? WHERE fp=?", (link, fp))
    db.audit(con, who, "troubleshoot-file", row["service"], link)
    return link


def approve(con, fp: str, who: str) -> None:
    """Worth an issue: kept as `approved` until it is filed."""
    if not con.execute("UPDATE troubleshoot_issues SET state='approved' WHERE fp=? AND state IN ('reported', 'failed')",
                       (fp,)).rowcount:
        raise Unavailable("only an analysed exception can be approved")
    db.audit(con, who, "troubleshoot-approve", "hmc", fp)


def dismiss(con, fp: str, who: str) -> None:
    """Not worth a report: the row stays, so the fault is counted and never analysed again."""
    if not con.execute("UPDATE troubleshoot_issues SET state='dismissed' WHERE fp=?", (fp,)).rowcount:
        raise Unavailable("no such report")
    db.audit(con, who, "troubleshoot-dismiss", "hmc", fp)


def items(con) -> list[dict]:
    out = []
    for r in con.execute("SELECT * FROM troubleshoot_issues ORDER BY CASE state WHEN 'reported' THEN 0 "
                         "WHEN 'failed' THEN 1 WHEN 'waiting' THEN 2 WHEN 'new' THEN 3 WHEN 'approved' THEN 4 ELSE 5 END, last_at DESC "
                         "LIMIT 200"):
        rep = json.loads(r["report"]) if r["report"] else {}
        cost = f"{r['cost']:.4f} {r['currency']}" if r["cost"] is not None else ""
        acts = {"reported": ["approve", "dismiss"], "failed": ["approve", "dismiss"]}.get(
            r["state"], ["dismiss"] if r["state"] in ("new", "waiting", "approved") else [])
        out.append({"id": r["fp"], "title": rep.get("title") or r["line"][:120], "actions": acts,
                    "facts": {"service": r["service"], "state": r["state"], "seen": str(r["count"]),
                              "last": time.strftime("%Y-%m-%d %H:%M", time.gmtime(r["last_at"])),
                              **({"severity": rep["severity"], "cause": rep.get("cause", ""), "fix": rep.get("fix", ""),
                                  "repo": rep.get("repo") or "not built here"} if rep.get("severity") else {}),
                              **({"why": rep["why"]} if rep.get("why") else {}),
                              **({"model": r["model"], "cost": cost} if r["model"] else {}),
                              **({"issue": r["filed_url"]} if r["filed_url"] else {})}})
    return out


def last_run(con) -> dict | None:
    r = con.execute("SELECT * FROM troubleshoot_runs ORDER BY id DESC LIMIT 1").fetchone()
    return dict(r) if r else None


# --- when it runs -----------------------------------------------------------------------------

def start(con, who: str) -> str:
    """Run now, in the background; one run at a time."""
    if not _run.acquire(blocking=False):
        return "a run is already going"

    def go():
        c = db.connect()
        try:
            _state.update(running=True, line="")
            _state["line"] = scan(c, who)["line"]
            c.commit()
        except (services.Step, Unavailable) as e:
            _state["line"] = str(e)
        finally:
            _state["running"] = False
            c.close()
            _run.release()
    threading.Thread(target=go, daemon=True, name="troubleshoot").start()
    return "started"


def due(con, now: int) -> bool:
    if settings.get("troubleshoot.mode", con) == "off":
        return False
    last = con.execute("SELECT MAX(at) FROM troubleshoot_runs").fetchone()[0]
    return not last or now - last >= int(settings.get("troubleshoot.every", con)) * 3600


def next_at(con, now: int) -> int | None:
    """When the next scan comes; None when the schedule is off."""
    if settings.get("troubleshoot.mode", con) == "off":
        return None
    last = con.execute("SELECT MAX(at) FROM troubleshoot_runs").fetchone()[0]
    return max(now, last + int(settings.get("troubleshoot.every", con)) * 3600) if last else now


def tick() -> None:
    """HMC's periodic loop: a scan when one is due and none is running."""
    con = db.connect()
    try:
        if due(con, int(time.time())):
            start(con, "auto-troubleshoot")
    finally:
        con.close()
