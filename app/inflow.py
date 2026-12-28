"""The inflow run (HMC#507): every app's main work busy at once, the bottleneck named.

HMC installs a throwaway instance of each HM app it feeds (`<app>load`, the live app's image and
limits, its own data), hands it synthetic files at a household's busiest evening and then at three
times that, reads the live site beside it, and removes the instances with their data. Never a file
into a real household's app. An instance is a row of `inflow_apps`, not of the registry: it has no
route, no backup, no access and no tile, and nothing but this run knows it.

Local models only. The gateway gives an instance the run's own local model for every purpose, one
rung, and never a cloud provider, whatever the household's rows say (`member`, `model`), so the run
models the load and cannot spend the AI budget.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import random
import re
import secrets
import threading
import time
import urllib.request

from . import agent, config, db, inflowfiles

DEADLINE = 4 * 3600
SCALES = {"full": (60, 60, 40, 1), "short": (4, 3, 3, 3)}   # minutes at 1x, at 3x, to drain; how much denser
START = "01:00"
STOP_HOUR = 5                # nothing more is fed from this hour on, when a run started in the night
NIGHT = 22
EVERY = 10                   # seconds between two samples of the agent
WORK_EVERY = 15              # seconds between two looks at a queue
PERSON = "hmobile-test"
SUFFIX = "load"
RUN_POD = re.compile(r"^[a-z][a-z0-9]{1,19}load(-|$)")     # an instance's pod or container
READERS = 2
SPARE = 2 * 2 ** 30          # memory left to the host beside the instances' limits

MEMORY_SHARE = 0.85
FAILED_SHARE = 0.05          # of a model's calls
MODEL_RATE = 2.0             # tokens a second
READ_WITHIN = 600            # seconds from upload to read, at 1x
PRESSURE = 50.0              # percent, CPU `some avg60`
MODEL_LOADED = 1000          # ms: a load longer than this read the model from disk
HOME_LOADS = 2               # reads of the text model from disk in one run; another model may come and go
WHYS = 5                     # reasons of failed calls kept per model
_KEEP_ENV = re.compile(r"^(PROFILE|CLIP_MODEL_DIR|[A-Z_]*(THREADS|WORKERS|CONCURRENCY))$")


def init(con) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS inflow_apps (app TEXT PRIMARY KEY, live TEXT NOT NULL, "
                "upstream TEXT NOT NULL, contract TEXT NOT NULL DEFAULT '{}', manifest TEXT NOT NULL, "
                "job TEXT, at INTEGER NOT NULL)")


# ------------------------------------------------------------ what the rest of HMC asks
def row(con, app: str):
    return con.execute("SELECT * FROM inflow_apps WHERE app=?", (app,)).fetchone()


def member(con, app: str) -> bool:
    return row(con, app) is not None


def names(con) -> set[str]:
    return {r[0] for r in con.execute("SELECT app FROM inflow_apps")}


def model(con, purpose: str) -> dict | None:
    """The run's value of a purpose: the `full` tier's local rows, page pictures read by its local
    vision model instead of the tier's cloud one."""
    from . import models
    rows = models.tier_rows("full", models.engine_endpoint(con))
    if purpose == "vision.extract":
        purpose = "vision.describe"
    value = rows.get(purpose)
    return None if value and value["backend"] in models.CLOUD else value


def app_state(con, r) -> dict:
    """App state (contract §4) for an instance: its declared defaults, the run's models, one person."""
    from . import appstate
    doc = json.loads(r["contract"] or "{}")
    values = {}
    for s in appstate.declared(doc) or []:
        ref, v = str(s.get("ref") or ""), None
        if ref.startswith("ai/"):
            v = model(con, ref[3:])
            v = None if v is None or appstate.value_error(s, v) else v
        values[s["key"]] = s.get("default") if v is None else v
    person = {"handle": PERSON, "display": "Inflow run"}
    body = {"settings": values, "people": [{**person, "email": None, "level": "admin"}],
            "household": [{**person, "sign_in": True,
                           **({"birth_date": None} if "birth_date" in (doc.get("profile") or []) else {})}]}
    if isinstance(doc.get("photo_sync"), dict):
        body["sync_boards"] = []
    if doc.get("file"):
        body["siblings"] = []
    v = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    return {"version": v, **body}


# ------------------------------------------------------------ when
def _tz(con):   # None is the container's own
    from . import attention
    return attention._household_tz(con)


def start_at(con, when: str, now: int) -> int:
    """The job's start: the next HH:MM of the household's clock."""
    h, m = (int(x) for x in when.split(":"))
    here = datetime.datetime.fromtimestamp(now, _tz(con))
    at = here.replace(hour=h, minute=m, second=0, microsecond=0)
    if at <= here:
        at = (at + datetime.timedelta(days=1)).replace(hour=h, minute=m)
    return int(at.timestamp())


def clock(con, at: int) -> str:
    return datetime.datetime.fromtimestamp(at, _tz(con)).strftime("%Y-%m-%d %H:%M")


def feed_end(now: int, seconds: float, tz) -> float:
    """When feeding stops: after `seconds`, and at STOP_HOUR for a run started in the night."""
    here = datetime.datetime.fromtimestamp(now, tz)
    if not (here.hour >= NIGHT or here.hour < STOP_HOUR):
        return now + seconds
    stop = here.replace(hour=STOP_HOUR, minute=0, second=0, microsecond=0)
    if here.hour >= NIGHT:
        stop += datetime.timedelta(days=1)
    return min(now + seconds, stop.timestamp())


# ------------------------------------------------------------ what is fed
_SHOPS = ("Northwind Heating", "Blue Harbour Internet", "Corner Garage", "Maple Water Works", "Citrus Insurance")
_PLACES = ("Lisbon", "Oslo", "Vienna", "Porto", "Bergen")


def _euro(rnd, top: int = 400) -> str:
    return f"{rnd.randint(5, top)}.{rnd.randint(0, 99):02d}"


def _day(days: int) -> datetime.date:
    return datetime.date.today() + datetime.timedelta(days=days)


def _bill_lines(rnd, n: int) -> list[str]:
    net = _euro(rnd)
    return [rnd.choice(_SHOPS), "", f"Invoice {rnd.randint(10000, 99999)}-{n}", f"Date: {_day(-rnd.randint(1, 40))}",
            "", f"Service month {rnd.randint(1, 12)}: {net} EUR", f"Total: {net} EUR", f"Due: {_day(rnd.randint(5, 30))}"]


def _statement(rnd) -> bytes:
    rows, balance = [], 100000 + rnd.randint(0, 90000)
    for i in range(40):
        cents = -rnd.randint(300, 9000)
        balance += cents
        d = _day(-60 + i).strftime("%d.%m.%Y")
        rows.append((d, rnd.choice(_SHOPS), f"Payment {rnd.randint(1000, 9999)}", cents, balance))
    say = lambda c: f"{'-' if c < 0 else ''}{abs(c) // 100},{abs(c) % 100:02d}"
    head = "Buchungstag;Valuta;Name Zahlungsbeteiligter;Verwendungszweck;Betrag;Saldo nach Buchung;Waehrung;IBAN Auftragskonto"
    return "\n".join([head] + [f"{d};{d};{who};{why};{say(c)};{say(b)};EUR;DE00000000000000000000"
                               for d, who, why, c, b in reversed(rows)]).encode()


def _hmfin(rnd, n):
    if n % 6 == 1:
        return "statement", f"statement-{n}.csv", "text/csv", _statement(rnd)
    pages = [_bill_lines(rnd, n)] + [["Page of terms", f"Ref {rnd.random()}"] for _ in range(rnd.randint(0, 2))]
    return "invoice", f"bill-{n}.pdf", "application/pdf", inflowfiles.scan_pdf(pages)


def _hmarchivist(rnd, n):
    if n % 3 == 1:
        return None, f"scan-{n}.pdf", "application/pdf", inflowfiles.scan_pdf([_bill_lines(rnd, n)])
    if n % 3 == 2:
        return None, f"photo-{n}.png", "image/png", inflowfiles.png(_bill_lines(rnd, n), 1600, 1200)
    return None, f"letter-{n}.pdf", "application/pdf", inflowfiles.text_pdf(
        [f"Contract no. {rnd.randint(1000, 9999)}", f"Provider: {rnd.choice(_SHOPS)}", f"Starts: {_day(30)}",
         f"Monthly: {_euro(rnd, 80)} EUR"])


def _photo(rnd, n):
    return None, f"IMG_{n:04d}.jpg", "image/jpeg", inflowfiles.jpeg(rnd.getrandbits(48))


def _meme(rnd, n):
    return None, f"meme-{n}.png", "image/png", inflowfiles.png(
        [f"When the {rnd.choice(_SHOPS)}", f"bill is {_euro(rnd)}", f"and it is only day {n}"])


def _hmtrip(rnd, n):
    lines = [f"Booking confirmation {rnd.randint(100000, 999999)}", f"Hotel Aurora, {rnd.choice(_PLACES)}",
             f"Check-in: {_day(60 + n)}", f"Check-out: {_day(63 + n)}", "Guest: Sam Example", f"Total: {_euro(rnd)} EUR"]
    if n % 2:
        return "booking", f"booking-{n}.pdf", "application/pdf", inflowfiles.text_pdf(lines)
    return "booking", f"mail-{n}.txt", "text/plain", "\n".join(["Subject: your booking", ""] + lines).encode()


def _hmbi(rnd, n):
    return "schedule", f"note-{n}.txt", "text/plain", (
        f"Dear parents, the class visits the museum in {rnd.choice(_PLACES)} on {_day(10 + n)} from 09:00 to 13:00. "
        f"Please bring {_euro(rnd, 12)} EUR and a rain jacket.").encode()


# app: (seconds between two items at 1x, its next item, whether it lists its queue at api/hm/work)
FEEDS = {"hmfin": (360, _hmfin, True), "hmarchivist": (240, _hmarchivist, True), "hmtrip": (600, _hmtrip, True),
         "hmfoto": (20, _photo, False), "hmeme": (60, _meme, False), "hmbi": (600, _hmbi, False),
         "hmtree": (60, None, False)}


# ------------------------------------------------------------ install and remove
def _manifest(con, who: str, live: str, app: str, ports: set[int]) -> tuple[dict, dict, dict]:
    """(label, manifest, secret values) of a run's instance: the label's manifest under the run's
    name, the live app's limits and tuning, and none of its secrets, chat bots or keys."""
    from . import catalogue, ops, sizing, tokens
    lm = ops.settings(con, live)["manifest"]
    if not lm:
        raise ValueError(f"{live} was not installed by HMC")
    doc = catalogue.label(who, lm["image"])
    port = catalogue.free_port(con)
    while port in ports or catalogue.port_answers(_host(con), port):
        port += 1
    if port not in catalogue.PORTS:
        raise ValueError("no free host port for the run")
    m = catalogue.manifest(doc, app, lm["image"], port, tokens.load_signer().jwks(), app)
    env = lm.get("env") or {}
    m["env"].update({k: v for k, v in env.items() if _KEEP_ENV.match(k)})
    if "HMEDIA_APP_ID" in env:
        m["env"].update(HMEDIA_APP_ID=app, DATABASE_URL=f"sqlite+aiosqlite:///./data/{app}.db")
    if live == "hmbi":
        m["env"]["HMBI_TELEGRAM_BOT"] = "off"
    if lm.get("shared"):         # model files, read-only: the live app's own copy
        m["shared"] = [{**s, "readonly": True} for s in lm["shared"]]
    cpu = (lm.get("limits") or {}).get("cpu")
    m["limits"] = {**(m.get("limits") or {}), "memory": sizing.memory(live, con, None, lm["image"]),
                   **({"cpu": cpu} if cpu else {})}
    values = catalogue.secret_values(doc, {})
    if (m.get("resources") or {}).get("postgres"):
        values["PGPASSWORD"] = secrets.token_urlsafe(32)
    m["secrets"] = sorted(values)
    return doc, m, values


def _host(con) -> str:
    from . import settings
    return settings.get("ops.upstream", con)


def install(ctx, live: str, ports: set[int]) -> dict:
    """One instance up and answering. {"live", "app", "base", "limit"}; ValueError or agent.Error."""
    from . import appstate, ops, registry
    con, who, app = ctx.con, ctx.job["actor"], live + SUFFIX
    if registry.get(con, app) or ops.settings(con, app)["manifest"]:
        raise ValueError(f"{app} is an installed app")
    doc, m, values = _manifest(con, who, live, app, ports)
    port = m["ports"][0]["host"]
    ports.add(port)
    base = f"http://{_host(con)}:{port}/{app}/"
    con.execute("INSERT OR REPLACE INTO inflow_apps (app, live, upstream, manifest, job, at) VALUES (?,?,?,?,?,?)",
                (app, live, base, json.dumps(m), ctx.job["id"], int(time.time())))
    agent.call(who, "pull", app, image=m["image"], rootful=False)
    agent.call(who, "fs.ensure", app, manifest=m, throwaway=True)
    ctx.check()
    agent.call(who, "apply", app, manifest=m, **appstate.key_for(app, m), **({"secrets": values} if values else {}))
    end = time.monotonic() + 240
    while True:
        ctx.check()
        try:
            with urllib.request.urlopen(base.rstrip("/") + doc["health"], timeout=5) as r:
                if r.status == 200:
                    break
        except OSError:
            pass
        if time.monotonic() > end:
            raise ValueError(f"{app} did not answer in 4 minutes")
        time.sleep(2)
    status, contract = registry.fetch_json(base + ".well-known/hm-app.json")
    if status != 200 or not isinstance(contract, dict):
        raise ValueError(f"{app} published no contract (HTTP {status})")
    con.execute("UPDATE inflow_apps SET contract=? WHERE app=?", (json.dumps(contract), app))
    return {"live": live, "app": app, "base": base}


def remove_all(con, who: str) -> list[str]:
    """Every run's instance gone with its data and its rows. The names that could not be removed:
    their rows stay, and the next start of HMC or of a run tries again."""
    from . import appstate
    left = []
    for app in sorted(names(con)):
        try:
            agent.call(who, "remove", app, confirm=app, data="delete")
        except agent.Error as e:
            # refused for having no marker: the install stopped before it made anything
            if "not a throwaway app" not in str(e):
                left.append(app)
                continue
        appstate.forget(con, app)
        con.execute("DELETE FROM ai_call WHERE app=?", (app,))
        con.execute("DELETE FROM ai_job WHERE app=?", (app,))
        con.execute("DELETE FROM inflow_apps WHERE app=?", (app,))
    return left


def sweep() -> None:
    """At HMC's start: what an interrupted run left behind."""
    con = db.connect(create=False)
    try:
        if names(con):
            remove_all(con, "hmc")
    finally:
        con.close()


# ------------------------------------------------------------ the run's threads
def _token(app: str) -> str:
    from . import tokens
    return tokens.load_signer().issue(PERSON, apps={app: "admin"})


class Feeder(threading.Thread):
    """One app's inflow: an item now, then one every interval of the phase, none after the end."""

    def __init__(self, inst: dict, dense: int, seed: int, stop: threading.Event):
        super().__init__(daemon=True)
        self.inst, self.stop, self.rnd = inst, stop, random.Random(seed)
        every, self.make, self.queued = FEEDS[inst["live"]]
        self.every = every / dense
        self.factor = 0              # 0 between phases and after the last: nothing is fed
        self.sent: list[dict] = []   # {"at", "phase", "s", "status", "read"}
        self.pending = 0
        self.tree = None

    def _send(self, n: int) -> tuple[int, dict | None]:
        from . import routing
        base, token = self.inst["base"], _token(self.inst["app"])
        if self.make is None:        # HMTree takes no files: a person typed in, in one tree
            js = "application/json"
            if self.tree is None:
                status, out = routing._call("POST", base + "api/hm/trees", token, b'{"name": "Inflow run"}', js, 60)
                if status != 201:
                    return status, out
                self.tree = out["id"]
            who = {"given": self.rnd.choice(("Robin", "Sam", "Alex", "Kim")), "surname": f"Example {n}",
                   "birth": str(self.rnd.randint(1900, 2015))}
            return routing._call("POST", base + f"api/hm/people?tree={self.tree}", token, json.dumps(who).encode(), js, 60)
        hint, name, mime, data = self.make(self.rnd, n)
        body, ctype = routing.multipart({"hint": hint, "sha256": hashlib.sha256(data).hexdigest(), "filename": name},
                                        name, mime, data)
        # HMBi answers once its model has read the note
        return routing._call("POST", base + "api/hm/ingest", token, body, ctype, 900 if self.inst["live"] == "hmbi" else 180)

    def run(self):
        n, due = 0, time.monotonic()
        while not self.stop.wait(max(0.05, min(1.0, due - time.monotonic()))):
            factor = self.factor
            if not factor or time.monotonic() < due:
                continue
            n += 1
            item = {"at": time.monotonic(), "phase": factor, "status": None, "read": None}
            try:
                item["status"], _ = self._send(n)
            except Exception as e:      # noqa: BLE001 - one item that failed is a finding, not the run's end
                item["status"] = type(e).__name__
            item["s"] = round(time.monotonic() - item["at"], 2)
            if self.inst["live"] == "hmbi" and item["status"] in (200, 201):
                item["read"] = item["s"]
            self.sent.append(item)
            due = item["at"] + self.every / factor


def watch_queue(feeder: Feeder, stop: threading.Event) -> None:
    """When an app's items were read. The queue is first in, first out, and says how many are left:
    of what was taken, all but those are read."""
    from . import routing
    while not stop.wait(WORK_EVERY):
        status, out = routing._call("GET", feeder.inst["base"] + "api/hm/work", _token(feeder.inst["app"]), timeout=20)
        if status != 200 or not isinstance(out, dict):
            continue
        feeder.pending = sum(max(0, int(w.get("total") or 0) - int(w.get("done") or 0)) for w in out.get("work") or [])
        mark_read(feeder.sent, feeder.pending, time.monotonic())


def mark_read(sent: list[dict], pending: int, now: float) -> None:
    taken = [i for i in list(sent) if i["status"] in (200, 201)]
    for i in taken[:max(0, len(taken) - pending)]:
        if i["read"] is None:
            i["read"] = round(now - i["at"], 1)


class Samples:
    """The agent's readings, kept as what the verdict asks: peaks, sums and the worst minute."""

    def __init__(self):
        self.pods: dict = {}         # app: {"used", "peak", "limit", "oom", "cpu_s", "throttled_s"}
        self.last: dict = {}
        self.first = self.now = None
        self.load = self.pressure = None
        self.cores = None
        self.errors = 0
        self.models: set[str] | None = None      # what the engine holds now
        self.loads: dict[str, int] = {}          # model: times it came into the engine during the run

    def add_models(self, names: set[str]) -> None:
        for m in names - (self.models if self.models is not None else names):
            self.loads[m] = self.loads.get(m, 0) + 1
        self.models = names

    def add(self, s: dict) -> None:
        self.first, self.now, self.cores = self.first or s, s, s.get("cores")
        self.load = max(self.load or 0, (s.get("load") or [0])[0])
        some = ((s.get("pressure") or {}).get("cpu") or {}).get("some")
        if some is not None:
            self.pressure = max(self.pressure or 0, some)
        for c in s.get("containers") or []:
            p = self.pods.setdefault(c["app"], {"used": 0, "peak": 0, "limit": None, "oom": 0, "cpu_s": 0.0, "throttled_s": 0.0})
            old = self.last.get(c["id"])
            self.last[c["id"]] = c
            if c.get("limit"):       # a pod's sidecars have limits of their own: the tightest box counts
                used = (c.get("used") or c.get("current") or 0)
                if p["limit"] is None or used / c["limit"] >= p["used"] / p["limit"]:
                    p.update(used=used, limit=c["limit"], container=c["container"])
                p["peak"] = max(p["peak"], c.get("peak") or 0)
            if old is None and self.first is s:
                continue             # what a live pod did before the run is not the run's
            base = old or {}
            p["oom"] += max(0, (c.get("oom") or 0) - (base.get("oom") or 0))
            p["cpu_s"] += max(0, (c.get("cpu_us") or 0) - (base.get("cpu_us") or 0)) / 1e6
            p["throttled_s"] += max(0, (c.get("throttled_us") or 0) - (base.get("throttled_us") or 0)) / 1e6

    def cpu_share(self) -> float | None:
        a, b = (self.first or {}).get("ticks"), (self.now or {}).get("ticks")
        if not a or not b or b["total"] <= a["total"]:
            return None
        return round(100 * (1 - (b["idle"] - a["idle"]) / (b["total"] - a["total"])), 1)


def _loaded(endpoint: str) -> set[str]:
    with urllib.request.urlopen(endpoint + "/api/ps", timeout=10) as r:
        return {m["name"].removesuffix(":latest") for m in json.loads(r.read()).get("models") or []}


def watch_engine(endpoint: str, samples: Samples, stop: threading.Event) -> None:
    """What the local engine holds: a call that times out while its model loads reports no load."""
    while not stop.wait(EVERY):
        try:
            samples.add_models(_loaded(endpoint))
        except (OSError, ValueError, KeyError):
            samples.errors += 1


def watch_host(who: str, apps: list[str], samples: Samples, stop: threading.Event) -> None:
    while not stop.wait(EVERY):
        try:
            samples.add(agent.call(who, "load.sample", apps=apps))
        except agent.Error:
            samples.errors += 1


def _reader(ctx, rec):
    """A signed-in test person on the live site. HMC signs its token itself, as it does for a
    routed upload, so no passphrase has to be saved for a run at night."""
    from . import loadrun

    class Reader(loadrun.ServiceClient):
        def ensure(self):
            if time.monotonic() >= self.expires - loadrun.REFRESH_MARGIN:
                self.access = self.ctx.issue(PERSON)
                self.expires = time.monotonic() + config.ACCESS_TTL
    return Reader(ctx, None, rec)


def _readers(ctx, rec, end: float, stop: threading.Event) -> tuple[list, str]:
    """(threads, why there are none)."""
    from . import accounts, loadrun
    person = accounts.active(ctx.con, PERSON)
    if not person or person["is_admin"]:
        return [], f"{PERSON} is not an active person"
    clients = [_reader(ctx, rec) for _ in range(READERS)]
    try:
        profiles = loadrun.discover(clients[0], clients[0].base, None, {})
        for c in clients:
            c.allowed = {p.app for p in profiles}
    except Exception as e:      # noqa: BLE001 - the run goes on without readers and says so
        return [], f"the live site could not be read ({type(e).__name__})"
    if not profiles:
        return [], f"{PERSON} has no app"

    def read(client, seed):
        while not stop.is_set() and time.monotonic() < end:
            try:
                loadrun.run_client(seed, client, profiles, min(end, time.monotonic() + 30), (3, 5), rec, random.Random())
            except Exception:   # noqa: BLE001 - a cancelled job ends in the run's own thread
                return
    return [threading.Thread(target=read, args=(c, i), daemon=True) for i, c in enumerate(clients)], ""


# ------------------------------------------------------------ the verdict
def model_figures(con, apps: list[str], seen: dict[str, int] | None = None) -> list[dict]:
    """Per model of the run's calls: tokens a second while it answers, loads (the larger of what the
    calls say and what was `seen` in the engine), the time in line, why calls failed, and cost by a
    cloud provider, which must stay at no call at all."""
    from . import models
    out, seen = [], seen or {}
    text = (model(con, "text.extract") or {}).get("model")
    if not apps:
        return out
    whys: dict[tuple, list] = {}
    for r in con.execute(
            "SELECT backend, model, COALESCE(why, '') AS why, COUNT(*) AS n FROM ai_call WHERE outcome <> 'ok' AND app IN "
            f"({','.join('?' * len(apps))}) GROUP BY 1, 2, 3 ORDER BY n DESC", apps):
        whys.setdefault((r["backend"], r["model"]), []).append({"why": r["why"], "n": r["n"]})
    for r in con.execute(
            "SELECT backend, model, COUNT(*) AS calls, SUM(wait_ms) AS wait, MAX(wait_ms) AS wait_max, SUM(outcome <> 'ok') AS failed, SUM(tokens_in) AS tin, SUM(tokens_out) AS tout, "
            "SUM(CASE WHEN eval_ms > 0 THEN tokens_out ELSE 0 END) AS said, SUM(eval_ms) AS eval_ms, "
            f"SUM(load_ms > {MODEL_LOADED}) AS loads, SUM(ms) AS ms, SUM(cost) AS cost FROM ai_call WHERE app IN "
            f"({','.join('?' * len(apps))}) GROUP BY backend, model ORDER BY backend, model", apps):
        out.append({"backend": r["backend"], "model": r["model"], "calls": r["calls"], "failed": r["failed"] or 0,
                    "tokens_in": r["tin"], "tokens_out": r["tout"], "loads": max(r["loads"] or 0, seen.get(r["model"], 0)),
                    "home": r["model"] == text, "why": whys.get((r["backend"], r["model"]), [])[:WHYS],
                    "wait_s": round((r["wait"] or 0) / 1000), "wait_max_s": round((r["wait_max"] or 0) / 1000),
                    "tokens_s": round(r["said"] * 1000 / r["eval_ms"], 2) if r["eval_ms"] else None,
                    "busy_s": round((r["ms"] or 0) / 1000), "cloud": r["backend"] in models.CLOUD,
                    "cost": r["cost"] if r["backend"] in models.CLOUD else 0})
    return out


def judge(feeds: list[dict], samples: Samples, models_: list[dict], reads: list[dict], reader_note: str, short: bool) -> dict:
    """Every budget of docs/architecture.md with its measured value, and the bottleneck: the first
    failed one, by what it breaks."""
    from . import loadrun
    checks, blame = [], []

    def check(name, value, limit, ok, names_=""):
        checks.append({"check": name, "value": value, "limit": limit,
                       "result": "n/a" if ok is None else ("pass" if ok else "fail")})
        if ok is False:
            blame.append(names_ or f"{name}: {value}")

    pods = samples.pods
    killed = [f"{a} x{p['oom']}" for a, p in sorted(pods.items()) if p["oom"]]
    check("out-of-memory kills", ", ".join(killed) or 0, "0", not killed if pods else None,
          "memory: " + ", ".join(killed) + " killed by the kernel")
    for a, p in sorted(pods.items()):
        if p["limit"]:
            share = p["used"] / p["limit"]
            if share > MEMORY_SHARE:
                check(f"{a} memory", f"{share:.0%} of {p['limit'] // 2 ** 20} MiB", f"<= {MEMORY_SHARE:.0%}", False,
                      f"memory: {a} at {share:.0%} of its limit")
    top = max(((p["used"] / p["limit"], a) for a, p in pods.items() if p["limit"]), default=None)
    if top and top[0] <= MEMORY_SHARE:
        check("fullest pod's memory", f"{top[1]} {top[0]:.0%}", f"<= {MEMORY_SHARE:.0%}", True)
    rates = [m for m in models_ if m["tokens_s"] is not None]
    slow = min(rates, key=lambda m: m["tokens_s"], default=None)
    check("slowest model", f"{slow['model']} {slow['tokens_s']} tokens/s" if slow else None, f">= {MODEL_RATE}",
          slow["tokens_s"] >= MODEL_RATE if slow else None, f"the model: {slow['model']} at {slow['tokens_s']} tokens/s" if slow else "")
    swaps = [m for m in models_ if m["loads"] > HOME_LOADS and m.get("home", True)]
    check("model loads", ", ".join(f"{m['model']} x{m['loads']}" for m in models_ if m["loads"]) or 0, f"<= {HOME_LOADS} of the text model",
          not swaps if models_ else None, "the model engine: " + ", ".join(f"{m['model']} loaded {m['loads']} times" for m in swaps))
    lost = [m for m in models_ if m.get("failed")]
    check("failed model calls", "; ".join(f"{m['model']} {m['failed']} of {m['calls']}"
                                          + (f" ({m['why'][0]['why'] or 'no reason kept'} x{m['why'][0]['n']})" if m["why"] else "")
                                          for m in lost) or 0, f"<= {FAILED_SHARE:.0%}",
          not any(m["failed"] > FAILED_SHARE * m["calls"] for m in lost) if models_ else None,
          "the model: " + ", ".join(f"{m['model']} failed {m['failed']} of {m['calls']} calls" for m in lost))
    busiest = max((m for m in models_ if m.get("busy_s") and not m["cloud"]), key=lambda m: m["busy_s"], default=None)
    if any(m.get("wait_s") for m in models_):
        check("longest wait for the local engine", f"{max(m['wait_max_s'] for m in models_)} s", "read with the line below", None)
    for f in feeds:
        if f["refused"]:
            check(f"{f['app']} uploads", f"{f['refused']} of {f['sent']} failed {f['statuses']}", "0", False,
                  f"{f['app']}: {f['refused']} of {f['sent']} uploads failed")
        if f["read_1x_max"] is not None or f["unread_1x"]:
            late = f["unread_1x"] or f["read_1x_max"] > READ_WITHIN
            check(f"{f['app']} read at 1x", f"slowest {f['read_1x_max']} s, {f['unread_1x']} never", f"<= {READ_WITHIN} s",
                  None if short and late else not late,
                  f"{f['app']} falls behind its inflow" + (f": {busiest['model']} worked {busiest['busy_s'] // 60} min" if busiest else ""))
    for action in ("page", "picture"):
        s = [r["s"] for r in reads if r["ok"] and r["action"] == action]
        p95, limit = loadrun.pct(s, 95), loadrun.BUDGETS[action][0]
        worst = max((x for x in loadrun.per_label(reads) if x["action"] == action), key=lambda x: x["p95"], default=None)
        check(f"live {action} p95 (n={len(s)})" + (f": {reader_note}" if reader_note else ""), p95, limit,
              p95 <= limit if len(s) >= loadrun.MIN_SAMPLES else None,
              f"the live site: {worst['app']} {action} p95 {worst['p95']} s" if worst else "")
    check("CPU pressure" if samples.pressure is not None else "CPU pressure (the host's kernel keeps none, psi=1 at boot)",
          samples.pressure, f"< {PRESSURE}", samples.pressure < PRESSURE if samples.pressure is not None else None,
          f"the CPU: tasks waited {samples.pressure} % of a minute")
    cloud = [m for m in models_ if m["cloud"]]
    check("cloud model calls", sum(m["calls"] for m in cloud), "0", not cloud)
    return {"pass": all(c["result"] != "fail" for c in checks), "bottleneck": blame[0] if blame else None, "checks": checks}


def _feed_figures(f: Feeder) -> dict:
    ok = [i for i in f.sent if i["status"] in (200, 201)]
    tracked = f.queued or f.inst["live"] == "hmbi"
    at1 = [i for i in ok if i["phase"] == 1] if tracked else []
    reads = [i["read"] for i in at1 if i["read"] is not None]
    every = [i["read"] for i in ok if i["read"] is not None] if tracked else []
    bad = [i["status"] for i in f.sent if i["status"] not in (200, 201)]
    return {"app": f.inst["live"], "sent": len(f.sent), "sent_1x": sum(i["phase"] == 1 for i in f.sent), "refused": len(bad),
            "statuses": sorted({str(s) for s in bad}), "answer_s_max": max((i["s"] for i in f.sent), default=None),
            "read_1x_max": max(reads, default=None), "unread_1x": len(at1) - len(reads), "read_max": max(every, default=None),
            "read": len(every) if tracked else None}


# ------------------------------------------------------------ the job
def _ready(con, who: str, lives: list[str]) -> None:
    """Refuse a run that cannot work: no local model, or not enough memory for the instances."""
    from . import jobs, models, ops, sizing
    have, why = models.ollama_models(models.engine_endpoint(con))
    if have is None:
        raise jobs.Failure(f"The local model engine gives no answer: {why}.")
    want = {v["model"] for p in models.PURPOSES if (v := model(con, p)) and v["backend"] == "ollama"}
    missing = sorted(w for w in want if w not in have and w + ":latest" not in have)
    if missing:
        raise jobs.Failure("The local model engine lacks " + ", ".join(missing) + ".")
    units = {"Mi": 2 ** 20, "Gi": 2 ** 30}
    need = SPARE
    for a in lives:
        s = sizing.memory(a, con, None, ops.settings(con, a)["manifest"]["image"])
        need += int(s[:-2]) * units[s[-2:]]
    free = agent.call(who, "host_facts").get("mem_available")
    if free and free < need:
        raise jobs.Failure(f"The run needs {need / 2 ** 30:.0f} GiB of free memory, the host has {free / 2 ** 30:.0f}.")


def run(ctx) -> dict:
    con, who = ctx.con, ctx.job["actor"]
    try:
        out = _run(ctx)
    finally:
        # no ctx.check here: a cancelled run is cleaned up like a finished one
        own = db.connect(create=False)
        try:
            left = remove_all(own, who)
        finally:
            own.close()
    out["left"] = left
    return out


def _run(ctx) -> dict:
    from . import jobs, loadrun, models, ops, registry
    con, who = ctx.con, ctx.job["actor"]
    one, three, drain, dense = SCALES[ctx.job["payload"]["scale"]]
    started = int(time.time())
    remove_all(con, who)
    enrolled = {r["app"] for r in registry.enrolled(con)}
    lives = [a for a in FEEDS if a in enrolled and ops.settings(con, a)["manifest"]]
    if not lives:
        raise jobs.Failure("No app the run can feed is installed.")
    _ready(con, who, lives)
    insts, ports, skipped = [], set(), {}
    for n, live in enumerate(lives):
        ctx.progress(f"Install {live}{SUFFIX}", n, len(lives))
        try:
            insts.append(install(ctx, live, ports))
        except (ValueError, agent.Error) as e:
            skipped[live] = str(e)[:200]
    if not insts:
        raise jobs.Failure("No instance came up: " + "; ".join(f"{a}: {w}" for a, w in skipped.items())[:300])
    apps = [i["app"] for i in insts]
    stop, samples, rec = threading.Event(), Samples(), loadrun.Recorder(time.monotonic())
    t0 = time.monotonic()
    fed = feed_end(int(time.time()), (one + three) * 60, _tz(con)) - time.time()
    feeders = [Feeder(i, dense, secrets.randbits(32), stop) for i in insts]
    readers, note = _readers(ctx, rec, t0 + fed, stop)
    threads = (feeders + readers
               + [threading.Thread(target=watch_queue, args=(f, stop), daemon=True) for f in feeders if f.queued]
               + [threading.Thread(target=watch_host, args=(who, (apps + sorted(enrolled))[:40], samples, stop), daemon=True),
                  threading.Thread(target=watch_engine, args=(models.engine_endpoint(con), samples, stop), daemon=True)])
    try:
        for t in threads:
            t.start()
        while (spent := time.monotonic() - t0) < fed:
            factor = 1 if spent < one * 60 else 3
            for f in feeders:
                f.factor = factor
            ctx.progress(f"Feed at {factor}x, {sum(len(f.sent) for f in feeders)} items", int(spent // 60), int(fed // 60))
            time.sleep(2)
        for f in feeders:
            f.factor = 0
        end = time.monotonic() + drain * 60
        while time.monotonic() < end:
            left = sum(1 for f in feeders if f.queued for i in f.sent if i["status"] in (200, 201) and i["read"] is None)
            if not left:
                break
            ctx.progress(f"Wait for {left} items to be read", int((drain * 60 - (end - time.monotonic())) // 60), drain)
            time.sleep(2)
    finally:
        stop.set()
    for t in threads:
        t.join(timeout=30)
    ctx.progress("Judge and remove", 0, None)
    figures, models_ = [_feed_figures(f) for f in feeders], model_figures(con, apps, samples.loads)
    seconds = time.monotonic() - t0
    pods = {a: {"container": p.get("container"), "used_mib": p["used"] // 2 ** 20, "peak_mib": p["peak"] // 2 ** 20,
                "limit_mib": p["limit"] and p["limit"] // 2 ** 20, "oom": p["oom"], "cores": round(p["cpu_s"] / seconds, 2),
                "throttled_s": round(p["throttled_s"])} for a, p in sorted(samples.pods.items())}
    return {"verdict": judge(figures, samples, models_, rec.rows, note, dense > 1), "scale": ctx.job["payload"]["scale"],
            "started": started, "minutes": round(seconds / 60, 1), "fed_minutes": round(fed / 60, 1), "skipped": skipped,
            "feeds": figures, "models": models_, "pods": pods,
            "host": {"cores": samples.cores, "load_max": samples.load, "cpu_percent": samples.cpu_share(),
                     "sample_errors": samples.errors},
            "readers": {"note": note, "table": loadrun.per_label(rec.rows)}}


def publish(ctx, result) -> None:
    v = result["verdict"]
    db.audit(ctx.con, ctx.job["actor"], "inflow.verdict", ctx.job["id"],
             "pass" if v["pass"] else f"bottleneck={v['bottleneck']}")
