"""Apps control (HMC#391): what an app's Status and update fold shows beside its operations.
The last two hours of CPU, memory, network, the health probe and up to two of the app's own
gauges, read from Prometheus through Grafana's data source (services._gf, the way the
Monitoring fold already reaches it: HMC holds no Prometheus address); the last log lines with
credentials masked; the limits the agent accepts. Nothing here writes: start, stop, restart
and a limits change go through ops.py, which keeps the operation's row.

Bounded on purpose: every Prometheus read has its own short timeout and all of them share one
deadline, so a slow Prometheus costs the fold that asked a few seconds and never the page
(the fold loads when opened, pages.lazy_item). A series with no samples says "no data", one
whose newest sample is older than STALE says "stale since …": neither is drawn as zero.
"""
import concurrent.futures
import json
import math
import re
import time
import urllib.parse

from . import db, services

WINDOW = 2 * 3600          # seconds shown
STEP = 60                  # one point a minute: 121 points a series at most
STALE = 300                # Prometheus' own lookback: older than this is not "now"
TIMEOUT = 4                # one query
DEADLINE = 6               # all of them together
LOG_LINES = 50
DS_TTL = 600               # the Grafana data source uid, asked once per ten minutes
_DS: dict = {}

# The agent's own patterns (agent/hmc_agent.py LIMIT_MEMORY, LIMIT_CPU): the form refuses what
# the agent would, before anything is saved. Empty is no limit.
LIMIT_MEMORY = re.compile(r"^[0-9]{1,5}(Mi|Gi)$")
LIMIT_CPU = re.compile(r"^[0-9]{1,5}m$")
LIMITS_HELP = {"memory": "A whole number of Mi or Gi, like 512Mi or 2Gi; it wins over the solution size's. "
                         "Empty: the solution size's.",
               "cpu": "Thousandths of a CPU, like 500m or 2000m for two. Empty: no limit."}
METRIC = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]{0,199}$")


def limits_error(memory: str, cpu: str) -> str | None:
    """What is wrong with a typed pair, or None. 0 is refused: a limit of nothing never starts."""
    if memory and (not LIMIT_MEMORY.match(memory) or int(memory[:-2]) == 0):
        return "Memory is a whole number of Mi or Gi, like 512Mi; empty for no limit."
    if cpu and (not LIMIT_CPU.match(cpu) or int(cpu[:-1]) == 0):
        return "CPU is a whole number of m (thousandths of a CPU), like 500m; empty for no limit."
    return None


# --- logs -----------------------------------------------------------------------------------

_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@]+@")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")
_KEYED = re.compile(r"(?i)\b([\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key"
                    r"|private[_-]?key|client[_-]?secret|authorization|cookie|session)[\w.-]*)"
                    r"(\"?\s*[=:]\s*\"?)([^\s\"',;&]+)")
MASK = "<masked>"


def mask(line: str) -> str:
    """A log line with URL userinfo and the obvious credential shapes blanked. The agent has
    already blanked the app's own secret values (_unsecret); this catches what it cannot know,
    a database URL with its password or a token the app printed (hm common.md §9: a tail of
    UniFi's log printed MongoDB's password)."""
    line = _USERINFO.sub(lambda m: m[1] + MASK + "@", line)
    line = _BEARER.sub(lambda m: m[1] + " " + MASK, line)
    return _KEYED.sub(lambda m: m[1] + m[2] + MASK, line)


def masked(lines) -> list[str]:
    return [mask(str(x)) for x in lines]


# --- Prometheus -----------------------------------------------------------------------------

def _q(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def queries(app: str, gauges=()) -> list[dict]:
    """The series one app's fold draws: key, title, unit, PromQL. `pod_name` is the podman
    exporter's label for the pod, which HMC names after the app; `app` is hmc-probe's label
    (services.monitor_targets). A rootful pod is not in the exporter (hmapps store only), so
    its four container series read no data, and say so."""
    a = _q(app)
    pod = f'pod_name="{a}"'
    out = [
        {"key": "cpu", "title": "CPU", "unit": "%",
         "q": f"sum(rate(podman_container_cpu_seconds_total{{{pod}}}[5m])) * 100"},
        {"key": "memory", "title": "Memory", "unit": "bytes",
         "q": f"sum(podman_container_mem_usage_bytes{{{pod}}})"},
        {"key": "net_rx", "title": "Network in", "unit": "bytes/s",
         "q": f"sum(rate(podman_container_net_input_total{{{pod}}}[5m]))"},
        {"key": "net_tx", "title": "Network out", "unit": "bytes/s",
         "q": f"sum(rate(podman_container_net_output_total{{{pod}}}[5m]))"},
        {"key": "probe", "title": "Health check time", "unit": "s",
         "q": f'max(probe_duration_seconds{{job="hmc-probe", app="{a}"}})'},
        {"key": "up", "title": "Health check", "unit": "up",
         "q": f'min(probe_success{{job="hmc-probe", app="{a}"}})'},
    ]
    for i, (name, meaning) in enumerate(gauges[:2]):
        out.append({"key": f"app{i + 1}", "title": meaning[:60] or name, "unit": services._unit(name),
                    "q": f'max({name}{{job="{a}"}})', "metric": name})
    return out


def app_gauges(series) -> list[tuple[str, str]]:
    """Up to two of the app's declared series (contract §12 `observability.series`) that read as
    plain gauges by name: no counter, histogram or info suffix. The app is not scraped for its
    exposition here; the dashboard's stricter rule (services._key_series) needs that."""
    out = []
    for s in series or []:
        name = s.get("name") if isinstance(s, dict) else None
        if not isinstance(name, str) or not METRIC.match(name):
            continue
        if name.endswith(("_total", "_created", "_bucket", "_count", "_sum", "_info")):
            continue
        out.append((name, str(s.get("meaning") or name)))
    return out[:2]


def _ds(con, svc: str) -> str:
    hit = _DS.get(svc)
    if hit and hit[1] > time.time():
        return hit[0]
    dss = [d for d in fetch(con, svc, "api/datasources") or [] if d.get("type") == "prometheus"]
    ds = next((d for d in dss if d.get("isDefault")), dss[0] if dss else None)
    if not ds:
        raise services.Step("Grafana has no Prometheus data source")
    uid = ds["uid"]
    _DS[svc] = (uid, time.time() + DS_TTL)
    return uid


def _range(con, svc: str, ds: str, q: str, start: int, end: int) -> list:
    path = (f"api/datasources/proxy/uid/{ds}/api/v1/query_range?" +
            urllib.parse.urlencode({"query": q, "start": start, "end": end, "step": STEP}))
    r = fetch(con, svc, path)
    res = ((r or {}).get("data") or {}).get("result") or []
    if not res:
        return []
    pts = []
    for t, v in res[0].get("values") or []:
        try:
            x = float(v)
        except (TypeError, ValueError):
            continue
        # inside the window only: the series read promises it (contract 1.45), and a source
        # answering a wider range would draw a point the window does not hold
        if math.isfinite(x) and start <= int(float(t)) <= end:
            pts.append((int(float(t)), x))
    return pts


def fetch(con, svc: str, path: str):
    """One Grafana call with this module's short timeout. Tests replace it."""
    return services._gf(con, svc, "GET", path, timeout=TIMEOUT)


def series(con, app: str, now: float | None = None) -> dict:
    """{"state": "ok"|"off"|"error", "detail", "start", "end", "series": [Series]}. A Series is
    the query's key, title and unit plus `points` [(t, v)], `latest`, `at` (its time), `min`,
    `max` and `state`: "ok", "stale" (newest sample older than STALE) or "none" (no sample in
    the window, or the read failed: `detail` says which)."""
    end = int(now if now is not None else time.time())
    start = end - WINDOW
    mode, svc, why = services.mode(con, "monitoring")
    base = {"start": start, "end": end, "window": WINDOW, "step": STEP}
    if not svc:
        return {**base, "state": "off", "detail": why or "No monitoring service: metrics need Grafana "
                "with a Prometheus data source.", "series": []}
    row = con.execute("SELECT contract FROM apps WHERE app=?", (app,)).fetchone()
    declared = []
    if row:
        try:
            obs = (json.loads(row["contract"] or "{}") or {}).get("observability") or {}
            declared = obs.get("series") if isinstance(obs, dict) else []
        except ValueError:
            declared = []
    qs = queries(app, app_gauges(declared))
    try:
        ds = _ds(con, svc)
    except Exception as ex:       # services.Step, a timeout: the fold says so
        return {**base, "state": "error", "detail": f"Prometheus not reachable: {ex}", "series": []}

    def one(q):
        # Each worker opens its own connection: a sqlite3 connection refuses any thread but the
        # one that made it, and Grafana's address and token are read through one. Sharing the
        # caller's failed every series live ("SQLite objects created in a thread can only be
        # used in that same thread", 2026-11-16) while the tests' fake fetch never touched it.
        try:
            c = db.connect(create=False)
        except Exception as ex:
            return q, [], str(ex) or type(ex).__name__
        try:
            return q, _range(c, svc, ds, q["q"], start, end), None
        except Exception as ex:
            return q, [], str(ex) or type(ex).__name__
        finally:
            c.close()

    out = []
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(qs))
    try:
        futs = [pool.submit(one, q) for q in qs]
        done, _ = concurrent.futures.wait(futs, timeout=DEADLINE)
        for q, f in zip(qs, futs):
            if f in done:
                _, pts, err = f.result()
            else:
                pts, err = [], f"no answer within {DEADLINE} s"
            out.append(summarise(q, pts, end, err))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    errs = [s for s in out if s.get("error")]
    return {**base, "state": "error" if errs and len(errs) == len(out) else "ok",
            "detail": errs[0]["error"] if errs and len(errs) == len(out) else "", "series": out}


def summarise(q: dict, pts: list, end: int, err: str | None = None) -> dict:
    s = {k: q[k] for k in ("key", "title", "unit")} | {"points": pts, "error": err}
    if not pts:
        return s | {"state": "none", "latest": None, "at": None, "min": None, "max": None}
    vals = [v for _, v in pts]
    t, v = pts[-1]
    return s | {"state": "stale" if end - t > STALE else "ok", "latest": v, "at": t,
                "min": min(vals), "max": max(vals)}


def show(v: float | None, unit: str) -> str:
    """A value in its unit, as a person reads it."""
    if v is None:
        return "no data"
    if unit == "up":
        return "up" if v >= 1 else "down" if v <= 0 else f"{v * 100:.0f}% up"
    if unit in ("bytes", "bytes/s"):
        n, suffix = float(v), "/s" if unit == "bytes/s" else ""
        for u in ("B", "KB", "MB", "GB", "TB"):
            if abs(n) < 1024 or u == "TB":
                return (f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}") + suffix
            n /= 1024
    if unit == "s":
        return f"{v * 1000:.0f} ms" if v < 1 else f"{v:.2f} s"
    if unit == "%":
        return f"{v:.1f}%"
    return f"{v:.3g}"


def clock(t: int | None) -> str:
    """24-hour local time, as HMC shows times (hmkit blocks/i18n.md)."""
    return time.strftime("%H:%M", time.localtime(t)) if t else ""


def state_text(s: dict) -> str:
    """The words a series' row says, never a drawn zero for a missing value."""
    if s["state"] == "none":
        return "no data in the last 2 hours" + (f" ({s['error']})" if s.get("error") else "")
    if s["state"] == "stale":
        return f"{show(s['latest'], s['unit'])}, stale since {clock(s['at'])}"
    return f"{show(s['latest'], s['unit'])} at {clock(s['at'])}"
