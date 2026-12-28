"""HMC's own metrics (HMC#62 part 7): a Prometheus text exposition at `/_hmc/metrics`.

Gated like the backup hook: Prometheus scrapes the LAN port directly, so a request that came
through Traefik or the tunnel (it carries X-Forwarded-For or CF-Connecting-IP) or from a public
address is refused with a 404. The headers are evidence, never authorisation: the gate is their
absence plus the socket's own private address (hmkit blocks/security.md).

What is counted is what HMC does: the apps it governs, the folds it enrolled, the people it
signs in, its attention light, its running operations and their age, and the five-minute loop
the ticks ride on. Counters live in the process and restart at zero, which `increase()` reads
as a reset, not a drop."""
import ipaddress
import threading
import time

from . import attention, config, db

_LOCK = threading.Lock()
REQUESTS: dict[str, int] = {}
SIGNIN_FAILURES = 0
LOOP_DONE: float | None = None          # time.monotonic() at the end of the last loop pass

SERIES = [
    {"name": "hmc_build_info", "meaning": "HMC's version"},
    {"name": "hmc_apps", "meaning": "Apps in the registry, by state"},
    {"name": "hmc_enrolled", "meaning": "Apps enrolled in a service, by fold"},
    {"name": "hmc_people", "meaning": "People, by kind"},
    {"name": "hmc_attention", "meaning": "Open attention items, by severity"},
    {"name": "hmc_offsite_ok", "meaning": "Each ticked off-host copy, 1 fine and 0 failed or stale"},
    {"name": "hmc_ops_running", "meaning": "Operations running"},
    {"name": "hmc_ops_oldest_running_seconds", "meaning": "Age of the oldest running operation"},
    {"name": "hmc_loop_age_seconds", "meaning": "Since the five-minute loop last finished"},
    {"name": "hmc_requests_total", "meaning": "Requests answered, by status class"},
    {"name": "hmc_signin_failures_total", "meaning": "Failed sign-ins"},
]


def count_request(status: int) -> None:
    k = f"{status // 100}xx"
    with _LOCK:
        REQUESTS[k] = REQUESTS.get(k, 0) + 1


def signin_failed() -> None:
    global SIGNIN_FAILURES
    with _LOCK:
        SIGNIN_FAILURES += 1


def loop_done() -> None:
    global LOOP_DONE
    LOOP_DONE = time.monotonic()


def allowed(client: str | None, headers) -> bool:
    if headers.get("x-forwarded-for") or headers.get("cf-connecting-ip"):
        return False
    try:
        a = ipaddress.ip_address(client or "")
    except ValueError:
        return False
    return a.is_private or a.is_loopback


def _esc(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render(con, now: float | None = None) -> str:
    now = time.time() if now is None else now
    out: list[str] = []

    def fam(name: str, kind: str, help_: str, rows) -> None:
        out.append(f"# HELP {name} {help_}")
        out.append(f"# TYPE {name} {kind}")
        for labels, v in rows:
            lab = ",".join(f'{k}="{_esc(x)}"' for k, x in labels.items())
            out.append(f"{name}{{{lab}}} {v}" if lab else f"{name} {v}")

    fam("hmc_build_info", "gauge", "HMC's version.", [({"version": config.VERSION}, 1)])
    states = dict(con.execute("SELECT state, COUNT(*) FROM apps GROUP BY state").fetchall())
    fam("hmc_apps", "gauge", "Apps in the registry, by state.",
        [({"state": s}, states.get(s, 0)) for s in sorted({"enrolled", "adapter", *states})])
    folds = dict(con.execute("SELECT fold, COUNT(*) FROM service_enroll GROUP BY fold").fetchall())
    fam("hmc_enrolled", "gauge", "Apps enrolled in a service, by fold.",
        [({"fold": f}, folds.get(f, 0)) for f in sorted({"backup", "monitoring", *folds})])
    p = con.execute("SELECT SUM(disabled=0 AND is_admin=1), SUM(disabled=0 AND is_admin=0), "
                    "SUM(disabled=1) FROM users").fetchone()
    fam("hmc_people", "gauge", "People, by kind.",
        [({"kind": k}, p[i] or 0) for i, k in enumerate(("admin", "member", "disabled"))])
    light = attention.light()       # None when unreadable: no series rather than a wrong 0
    if light is not None:
        fam("hmc_attention", "gauge", "Open attention items, by severity.",
            [({"severity": s}, light[s]) for s in ("red", "yellow")])
    from . import offsite     # imported here: offsite -> services -> metrics
    copies = offsite.WATCH["copies"]    # None before the first look: no series rather than a wrong 1
    if copies is not None:
        fam("hmc_offsite_ok", "gauge", "Each ticked off-host copy: 1 fine, 0 failed or stale.",
            [({"schedule": c["name"], "target": c["kind"]}, 0 if offsite.problem(c, now) else 1)
             for c in copies])
    run = con.execute("SELECT COUNT(*), MIN(started) FROM ops WHERE state='running'").fetchone()
    fam("hmc_ops_running", "gauge", "Operations running.", [({}, run[0] or 0)])
    fam("hmc_ops_oldest_running_seconds", "gauge", "Age of the oldest running operation, 0 when none.",
        [({}, round(max(0.0, now - run[1]), 1) if run[1] else 0)])
    if LOOP_DONE is not None:
        fam("hmc_loop_age_seconds", "gauge", "Seconds since the five-minute loop last finished.",
            [({}, round(time.monotonic() - LOOP_DONE, 1))])
    with _LOCK:
        req, fails = dict(REQUESTS), SIGNIN_FAILURES
    fam("hmc_requests_total", "counter", "Requests answered, by status class.",
        [({"code": k}, req.get(k, 0)) for k in sorted({"2xx", "3xx", "4xx", "5xx", *req})])
    fam("hmc_signin_failures_total", "counter", "Failed sign-ins.", [({}, fails)])
    return "\n".join(out) + "\n"


def exposition() -> str:
    con = db.connect(create=False)
    try:
        return render(con)
    finally:
        con.close()
