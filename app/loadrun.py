#!/usr/bin/env python3
"""Scalability and stability run through HMC.

A few clients sign in as one test account, then each does one action every 3-5 s against
the apps it can see: a page, a picture, a document or an infinite-scroll step. The verdict
is judged against the budgets below. Stdlib only, so it runs on any machine.
No response body is kept or printed: a run against a real archive leaves no content behind.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import math
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# The budgets.
BUDGETS = {             # action: (p95 s, p99 s)
    "page": (0.8, 1.6),
    "picture": (0.5, 1.0),
    "document": (2.0, 4.0),
    "scroll": (2.5, 5.0),
}
WEIGHTS = {"page": 35, "picture": 35, "document": 15, "scroll": 15}
ERROR_RATE = 0.001
ERROR_STREAK = 3
DEPTH_RATIO = 1.5
DRIFT_RATIO = 1.5
MIN_SAMPLES = 20
SCROLL_PAGE = 24
SCROLL_PARALLEL = 6
SCROLL_MAX_DEPTH = 30
REFRESH_MARGIN = 120    # s before the access token expires

PERSON = "hmobile-test"  # the account the page offers first
START = "00:00"         # over before the inflow run's own default, which it must not run beside

HMEDIA = {"hmedia", "hmfoto", "hmeme"}


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)]       # nearest rank


# ------------------------------------------------------------------ HTTP
class Client:
    """One signed-in person. Holds its own token pair and refreshes before expiry."""

    def __init__(self, base: str, user: str, passphrase: str, timeout: float, rec: "Recorder"):
        self.base, self.timeout, self.rec = base.rstrip("/"), timeout, rec
        self._user, self._pw = user, passphrase
        self.access = self.refresh = None
        self.expires = 0.0
        self._lock = threading.Lock()

    def _post_json(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(self.base + path, json.dumps(body).encode(),
                                     {"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.load(r)

    def _take(self, d: dict) -> None:
        self.access, self.refresh = d["access_token"], d["refresh_token"]
        self.expires = time.monotonic() + float(d.get("expires_in", 900))

    def login(self) -> None:
        self._take(self._post_json("/_hmc/api/login", {"user": self._user, "passphrase": self._pw}))

    def ensure(self) -> None:
        with self._lock:
            if time.monotonic() < self.expires - REFRESH_MARGIN:
                return
            t0 = time.monotonic()
            try:
                self._take(self._post_json("/_hmc/api/refresh", {"refresh_token": self.refresh}))
                self.rec.auth(True, time.monotonic() - t0)
            except Exception as e:      # noqa: BLE001 - every failure is a failed refresh
                self.rec.auth(False, time.monotonic() - t0, type(e).__name__)
                self.login()

    def get(self, url: str) -> tuple[int, int, bytes | None]:
        """(status, bytes read, body when JSON or HTML is wanted by the caller)."""
        self.ensure()
        req = urllib.request.Request(url if url.startswith("http") else self.base + url,
                                     headers={"Authorization": f"Bearer {self.access}",
                                              "Accept": "*/*"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read()
                return r.status, len(body), body
        except urllib.error.HTTPError as e:
            return e.code, 0, None


# ------------------------------------------------------------------ apps
class Profile:
    """What one app offers: a page, pictures, documents and a scroll feed, by path."""

    def __init__(self, app: str, base: str, label: str):
        self.app, self.base, self.label = app, base.rstrip("/"), label
        self.page: str | None = "/"
        self.pictures: list[str] = []
        self.documents: list[str] = []
        self.feed = None        # callable(client, cursor) -> (next_cursor, [thumbnail urls])

    def u(self, path: str) -> str:
        return self.base + path

    def actions(self) -> list[str]:
        out = ["page"] if self.page else []
        out += ["picture"] if self.pictures else []
        out += ["document"] if self.documents else []
        out += ["scroll"] if self.feed else []
        return out


def _json(c: Client, url: str):
    status, _, body = c.get(url)
    if status != 200 or body is None:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def _hmedia(p: Profile, c: Client) -> None:
    p.page = "/api/memes/?limit=24"

    def feed(cl: Client, cursor: str | None):
        q = {"limit": SCROLL_PAGE} | ({"cursor": cursor} if cursor else {})
        d = _json(cl, p.u("/api/memes/?" + urllib.parse.urlencode(q)))
        if d is None:
            return "error", []
        ids = [m["id"] for m in d.get("memes", [])]
        return d.get("next_cursor"), [p.u(f"/api/memes/{i}/thumbnail") for i in ids]

    p.feed = feed
    d = _json(c, p.u("/api/memes/?limit=100")) or {}
    ids = [m["id"] for m in d.get("memes", [])]
    p.pictures = [f"/api/memes/{i}/thumbnail" for i in ids]
    p.documents = [f"/api/memes/{i}/file" for i in ids]


def _hmtrip(p: Profile, c: Client) -> None:
    status, _, body = c.get(p.u("/"))
    ids = sorted(set(re.findall(rb"/files/([A-Za-z0-9_-]+)/(?:view|page/)", body or b"")))
    ids = [i.decode() for i in ids]
    p.pictures = [f"/files/{i}/page/1.jpg" for i in ids]
    p.documents = [f"/files/{i}/view" for i in ids]


def _hmbi(p: Profile, c: Client) -> None:
    p.page = "/events?limit=50"


def _hmtree(p: Profile, c: Client) -> None:
    p.page = "/api/graph"


KINDS = {"hmtrip": _hmtrip, "hmbi": _hmbi, "hmtree": _hmtree}


def discover(c: Client, base: str, only: set[str] | None, standalone: dict[str, str]) -> list[Profile]:
    status, _, body = c.get("/_hmc/api/apps")
    if status != 200:
        raise ValueError(f"/_hmc/api/apps answered {status}")
    d = json.loads(body)
    apps = d.get("apps", d) if isinstance(d, dict) else d
    out = []
    for a in apps:
        name = a["app"]
        if only and name not in only:
            continue
        mount = base.rstrip("/") + (a.get("base_path") or f"/{name}")
        targets = [(mount, name)]
        if name in standalone:
            targets.append((standalone[name], f"{name}@standalone"))
        for root, label in targets:
            p = Profile(name, root, label)
            fill = _hmedia if name in HMEDIA else KINDS.get(name)
            if fill:
                fill(p, c)
            out.append(p)
    return out


# ------------------------------------------------------------------ record
class Recorder:
    def __init__(self, start: float):
        self.start = start
        self.rows: list[dict] = []      # {t, label, action, s, ok, status, depth}
        self.auths: list[dict] = []
        self._lock = threading.Lock()

    def add(self, label: str, action: str, s: float, ok: bool, status, depth: int = 0) -> None:
        with self._lock:
            self.rows.append({"t": time.monotonic() - self.start, "label": label, "action": action,
                              "s": round(s, 4), "ok": ok, "status": status, "depth": depth})

    def auth(self, ok: bool, s: float, why: str = "") -> None:
        with self._lock:
            self.auths.append({"t": time.monotonic() - self.start, "ok": ok, "s": round(s, 4), "why": why})


def _ok(status) -> bool:
    return isinstance(status, int) and 200 <= status < 400


def timed(c: Client, url: str) -> tuple[bool, object, float]:
    t0 = time.monotonic()
    try:
        status, _, _ = c.get(url)
    except Exception as e:      # noqa: BLE001 - timeout, reset, DNS: all an error to a person
        status = type(e).__name__
    return _ok(status), status, time.monotonic() - t0


def scroll_step(c: Client, p: Profile, state: dict, pool: cf.Executor) -> tuple[bool, object, float, int]:
    """Next page plus its thumbnails, SCROLL_PARALLEL at a time. Back to the top at the end."""
    t0 = time.monotonic()
    try:
        nxt, thumbs = p.feed(c, state.get("cursor"))
    except Exception as e:      # noqa: BLE001
        return False, type(e).__name__, time.monotonic() - t0, state.get("depth", 0) + 1
    if nxt == "error":
        return False, "page", time.monotonic() - t0, state.get("depth", 0) + 1
    depth = state.get("depth", 0) + 1
    results = list(pool.map(lambda u: timed(c, u), thumbs))
    bad = [r[1] for r in results if not r[0]]
    if nxt and depth < SCROLL_MAX_DEPTH:
        state.update(cursor=nxt, depth=depth)
    else:
        state.update(cursor=None, depth=0)
    return not bad, (bad[0] if bad else 200), time.monotonic() - t0, depth


def run_client(n: int, c: Client, profiles: list[Profile], end: float, think: tuple[float, float],
               rec: Recorder, rnd: random.Random) -> None:
    states: dict[str, dict] = {}
    with cf.ThreadPoolExecutor(SCROLL_PARALLEL) as pool:
        while time.monotonic() < end:
            time.sleep(rnd.uniform(*think))
            if time.monotonic() >= end:
                break
            p = rnd.choice(profiles)
            acts = p.actions()
            if not acts:
                continue
            action = rnd.choices(acts, [WEIGHTS[a] for a in acts])[0]
            if action == "scroll":
                ok, status, s, depth = scroll_step(c, p, states.setdefault(p.label, {}), pool)
                rec.add(p.label, action, s, ok, status, depth)
                continue
            path = p.page if action == "page" else rnd.choice(p.pictures if action == "picture" else p.documents)
            ok, status, s = timed(c, p.u(path))
            rec.add(p.label, action, s, ok, status)


# ------------------------------------------------------------------ judge
def judge(rows: list[dict], auths: list[dict], minutes: float, warmup: float, smoke: bool = False) -> dict:
    """Every budget, each with its measured value and pass/fail/n/a."""
    checks: list[dict] = []

    def check(name, value, limit, ok):
        checks.append({"check": name, "value": value, "limit": limit,
                       "result": "n/a" if ok is None else ("pass" if ok else "fail")})

    n = len(rows)
    errors = [r for r in rows if not r["ok"]]
    streak = best = 0
    for r in sorted(rows, key=lambda r: r["t"]):
        streak = streak + 1 if not r["ok"] else 0
        best = max(best, streak)
    rate = len(errors) / n if n else 0.0
    check("errors", f"{len(errors)}/{n}", f"<= {ERROR_RATE:.1%}", n > 0 and rate <= ERROR_RATE)
    check("error streak", best, f"< {ERROR_STREAK}", best < ERROR_STREAK)
    unauth = sum(1 for r in rows if r["status"] == 401)
    failed_refresh = sum(1 for a in auths if not a["ok"])
    check("auth", f"{unauth} x 401, {failed_refresh} failed refresh, {len(auths)} refreshes",
          "0 and 0", unauth == 0 and failed_refresh == 0)
    if smoke:
        return {"pass": all(c["result"] != "fail" for c in checks), "checks": checks}

    ok_rows = [r for r in rows if r["ok"]]
    for action, (b95, b99) in BUDGETS.items():
        s = [r["s"] for r in ok_rows if r["action"] == action]
        enough = len(s) >= MIN_SAMPLES
        p95, p99 = pct(s, 95), pct(s, 99)
        check(f"{action} p95 (n={len(s)})", p95, b95, (p95 <= b95) if enough else None)
        check(f"{action} p99 (n={len(s)})", p99, b99, (p99 <= b99) if enough else None)

    sc = [r for r in ok_rows if r["action"] == "scroll"]
    shallow = [r["s"] for r in sc if 1 <= r["depth"] <= 5]
    deep = [r["s"] for r in sc if r["depth"] >= 20]
    if len(shallow) >= MIN_SAMPLES and len(deep) >= MIN_SAMPLES:
        ratio = pct(deep, 95) / pct(shallow, 95)
        check("scroll depth 20+ vs 1-5 p95", round(ratio, 2), DEPTH_RATIO, ratio <= DEPTH_RATIO)
    else:
        check(f"scroll depth (n={len(shallow)}/{len(deep)})", None, DEPTH_RATIO, None)

    total = minutes * 60
    for action in BUDGETS:
        first = [r["s"] for r in ok_rows if r["action"] == action and warmup <= r["t"] < warmup + 300]
        last = [r["s"] for r in ok_rows if r["action"] == action and r["t"] >= total - 300]
        if len(first) >= MIN_SAMPLES and len(last) >= MIN_SAMPLES and total - 300 >= warmup + 300:
            ratio = pct(last, 95) / pct(first, 95)
            check(f"{action} drift last/first 5 min p95", round(ratio, 2), DRIFT_RATIO, ratio <= DRIFT_RATIO)
        else:
            check(f"{action} drift (n={len(first)}/{len(last)})", None, DRIFT_RATIO, None)
    return {"pass": all(c["result"] != "fail" for c in checks), "checks": checks}


def per_label(rows: list[dict]) -> list[dict]:
    out = []
    for label in sorted({r["label"] for r in rows}):
        for action in BUDGETS:
            s = [r["s"] for r in rows if r["label"] == label and r["action"] == action]
            if s:
                bad = sum(1 for r in rows if r["label"] == label and r["action"] == action and not r["ok"])
                out.append({"app": label, "action": action, "n": len(s), "errors": bad,
                            "p50": pct(s, 50), "p95": pct(s, 95), "max": max(s)})
    return out


def summary(verdict: dict, table: list[dict], meta: dict) -> str:
    lines = [f"loadrun {meta['base']} clients={meta['clients']} minutes={meta['minutes']} "
             f"apps={','.join(meta['apps'])}", ""]
    lines += [f"{'app':<22}{'action':<10}{'n':>6}{'err':>5}{'p50':>8}{'p95':>8}{'max':>8}"]
    for t in table:
        lines.append(f"{t['app']:<22}{t['action']:<10}{t['n']:>6}{t['errors']:>5}"
                     f"{t['p50']:>8.3f}{t['p95']:>8.3f}{t['max']:>8.3f}")
    lines.append("")
    for c in verdict["checks"]:
        lines.append(f"{c['result']:<5} {c['check']}: {c['value']} (budget {c['limit']})")
    lines.append("")
    lines.append("PASS" if verdict["pass"] else "FAIL")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default=os.environ.get("HMC_LOAD_BASE", "https://hmc.example.com"))
    ap.add_argument("--minutes", type=float, default=20)
    ap.add_argument("--clients", type=int, default=3)
    ap.add_argument("--think", default="3,5", help="seconds between actions, min,max")
    ap.add_argument("--warmup", type=float, default=120, help="seconds left out of the drift baseline")
    ap.add_argument("--timeout", type=float, default=10)
    ap.add_argument("--apps", default="", help="comma list; default every visible app")
    ap.add_argument("--standalone", action="append", default=[], metavar="APP=URL",
                    help="also run APP against its own address (off unless named)")
    ap.add_argument("--smoke", action="store_true", help="1 minute, 2 clients, judge errors and auth only")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--out", default="", help="directory for verdict.json and summary.txt")
    a = ap.parse_args(argv)
    if a.smoke:
        a.minutes, a.clients, a.warmup = 1, 2, 0
    user, pw = os.environ.get("HMC_LOAD_USER"), os.environ.get("HMC_LOAD_PASSPHRASE")
    if not user or not pw:
        ap.error("HMC_LOAD_USER and HMC_LOAD_PASSPHRASE must be set")
    think = tuple(float(x) for x in a.think.split(","))
    standalone = dict(s.split("=", 1) for s in a.standalone)
    rnd = random.Random(a.seed)

    rec = Recorder(time.monotonic())
    clients = []
    for _ in range(a.clients):
        c = Client(a.base, user, pw, a.timeout, rec)
        c.login()
        clients.append(c)
    profiles = discover(clients[0], a.base, set(filter(None, a.apps.split(","))), standalone)
    if not profiles:
        print("no app visible to this account", file=sys.stderr)
        return 2
    for p in profiles:
        print(f"{p.label}: {', '.join(p.actions()) or 'nothing'}"
              f" ({len(p.pictures)} pictures, {len(p.documents)} documents)", file=sys.stderr)

    rec.start = time.monotonic()
    end = rec.start + a.minutes * 60
    threads = []
    for i, c in enumerate(clients):
        t = threading.Thread(target=run_client, daemon=True,
                             args=(i, c, profiles, end, think, rec, random.Random(rnd.random())))
        t.start()
        threads.append(t)
        time.sleep(min(10.0, a.minutes * 60 / 20))     # staggered start
    for t in threads:
        t.join()

    verdict = judge(rec.rows, rec.auths, a.minutes, a.warmup, a.smoke)
    meta = {"base": a.base, "clients": a.clients, "minutes": a.minutes,
            "apps": [p.label for p in profiles], "think": think}
    table = per_label(rec.rows)
    text = summary(verdict, table, meta)
    print(text)
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, "verdict.json"), "w") as f:
            json.dump({"meta": meta, "verdict": verdict, "table": table,
                       "rows": rec.rows, "auths": rec.auths}, f)
        with open(os.path.join(a.out, "summary.txt"), "w") as f:
            f.write(text + "\n")
    return 0 if verdict["pass"] else 1


class ServiceClient(Client):
    """No redirects, standalone targets or off-origin grants in an integrated run."""

    def __init__(self, ctx, pw, rec):
        from . import config
        super().__init__(config.ORIGIN, ctx.job['subject'], pw, 10, rec)
        self.ctx = ctx
        self.allowed = set()

    def _open(self, request):
        from . import jobs
        self.ctx.check()
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kw):
                return None
        return urllib.request.build_opener(NoRedirect).open(request, timeout=min(10, self.ctx.timeout()))

    def _post_json(self, path, body):
        if path not in ('/_hmc/api/login', '/_hmc/api/refresh', '/_hmc/api/logout'):
            raise ValueError('unsupported authentication route')
        request = urllib.request.Request(self.base + path, json.dumps(body).encode(), {'Content-Type': 'application/json'})
        with self._open(request) as response:
            from . import routing
            return json.loads(routing._bounded_read(response, 65536, time.monotonic()+min(10,self.ctx.timeout())))

    def get(self, url):
        from . import jobs
        target = url if url.startswith('http') else self.base + url
        a, b = urllib.parse.urlsplit(target), urllib.parse.urlsplit(self.base)
        path = urllib.parse.unquote(a.path)
        if ((a.scheme, a.netloc) != (b.scheme, b.netloc) or a.username or a.password or a.fragment
                or '\\' in path or any(x in ('.','..') for x in path.split('/'))
                or (path != '/_hmc/api/apps' and not any(path.startswith('/'+app+'/') for app in self.allowed))):
            raise jobs.Failure('Load run refused an off-origin or ungranted request.')
        self.ensure()
        request = urllib.request.Request(target, headers={'Authorization': 'Bearer '+self.access})
        try:
            with self._open(request) as response:
                size, chunks = 0, []
                keep = any(t in response.headers.get('Content-Type','') for t in ('json','html'))
                deadline = time.monotonic() + min(10, self.ctx.timeout())
                while True:
                    self.ctx.check()
                    if time.monotonic() >= deadline:
                        raise jobs.Failure('Load request exceeded its time limit.')
                    if response.fp is None:
                        break  # HTTPResponse closes itself at Content-Length EOF.
                    sock = getattr(getattr(response.fp, 'raw', None), '_sock', None)
                    if sock is None:
                        raise jobs.Failure('Load transport cannot enforce its deadline.')
                    sock.settimeout(max(.1, deadline-time.monotonic()))
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > 32 * 1024 * 1024:
                        raise jobs.Failure('Load response exceeded its size limit.')
                    if keep:
                        chunks.append(chunk)
                body = b''.join(chunks) if keep else None
                if path == '/_hmc/api/apps' and body:
                    data = json.loads(body)
                    apps = data.get('apps', data) if isinstance(data, dict) else data
                    from . import registry
                    for app in apps:
                        name = app.get('app', '')
                        if not registry.APP_NAME.fullmatch(name) or app.get('base_path', '/'+name) != '/'+name:
                            raise jobs.Failure('Load run requires same-origin app mounts.')
                        self.allowed.add(name)
                return response.status, size, body
        except urllib.error.HTTPError as exc:
            return exc.code, 0, None


def account(con, handle):
    from . import accounts, jobs
    person = accounts.active(con, handle)
    if not person or person['is_admin']:
        raise jobs.Failure('Load run requires an active account that is not an administrator.')
    return person


def status_sample(ctx, apps):
    from . import agent
    out = {}
    for app in sorted(apps):
        ctx.check()
        try:
            status = agent.call(ctx.job['actor'], 'status', app=app, metrics=True)
            out[app] = {'unit': status.get('unit'), 'containers': [
                {k: c[k] for k in ('name','id','started','restarts','oom','memory') if k in c}
                for c in status.get('containers', [])]}
        except agent.Error:
            out[app] = {'unavailable': True}
    return out


def health_checks(before, after):
    checks = []
    for app in before:
        a, b = before[app], after.get(app, {})
        previous = {c['name']: c for c in a.get('containers', [])}
        current = {c['name']: c for c in b.get('containers', [])}
        for key in ('restarts', 'oom', 'memory'):
            available = (not a.get('unavailable') and not b.get('unavailable') and bool(previous)
                         and previous.keys() == current.keys() and all(key in c for c in [*previous.values(), *current.values()]))
            if key == 'restarts':
                ok = available and all(current[n][key] == previous[n][key]
                    and current[n].get('id')==previous[n].get('id')
                    and current[n].get('started')==previous[n].get('started') for n in previous)
            elif key == 'oom':
                ok = available and not any(c[key] for c in current.values())
            else:
                ok = available and all(current[n][key] <= previous[n][key] * 1.25 for n in previous)
            checks.append({'check': app+' '+key, 'result': ('pass' if ok else 'fail') if available else 'n/a',
                           'value': {n: current[n].get(key) for n in current}, 'limit': '+25%' if key=='memory' else 'stable'})
        checks.append({'check': app+' running', 'result': 'n/a' if b.get('unavailable') else 'pass' if b.get('unit') == 'active' else 'fail',
                       'value': b.get('unit'), 'limit': 'active'})
    return checks


def run(ctx):
    from . import jobs
    account(ctx.con, ctx.job['subject'])
    pw = jobs.secret_get(ctx.con, ctx.job['subject'])
    if not pw:
        raise jobs.Failure('The passphrase of this account is no longer kept. Start the load run again.')
    ctx.progress('Sign in and discover apps', 0, None)
    rec = Recorder(time.monotonic())
    clients = [ServiceClient(ctx, pw, rec) for _ in range(ctx.job['payload']['clients'])]
    ctx.load_clients = clients
    for client in clients:
        start = time.monotonic()
        try:
            client.login()
            rec.auth(True, time.monotonic()-start, 'login')
            # Exercise rotation even on a short run, then normal expiry drives further refreshes.
            client.expires = 0
            client.ensure()
        except jobs.Cancelled:
            raise
        except Exception:
            raise jobs.Failure('Test account authentication failed.') from None
    try:
        profiles = discover(clients[0], clients[0].base, None, {})
    except jobs.Cancelled:
        raise
    except Exception:
        raise jobs.Failure('Test account app discovery failed.') from None
    if not profiles:
        raise jobs.Failure('No app is granted to the test account.')
    names = {p.app for p in profiles}
    for client in clients:
        client.allowed = names
    before = status_sample(ctx, names | {'hmc'})
    rec.start = time.monotonic()
    seconds = ctx.job['payload']['minutes'] * 60
    end = rec.start + seconds
    def worker(client, seed):
        states, rnd = {}, random.Random(seed)
        with cf.ThreadPoolExecutor(SCROLL_PARALLEL) as pool:
            while time.monotonic() < end:
                until = min(end, time.monotonic() + rnd.uniform(3, 5))
                while time.monotonic() < until:
                    ctx.check()
                    time.sleep(max(0, min(.2, until-time.monotonic())))
                if time.monotonic() >= end:
                    break
                ctx.check()
                p = rnd.choice(profiles)
                acts = p.actions()
                action = rnd.choices(acts, [WEIGHTS[a] for a in acts])[0]
                if action == 'scroll':
                    ok, status, duration, depth = scroll_step(client, p, states.setdefault(p.label, {}), pool)
                else:
                    path = p.page if action == 'page' else rnd.choice(p.pictures if action == 'picture' else p.documents)
                    ok, status, duration = timed(client, p.u(path))
                    depth = 0
                rec.add(p.label, action, duration, ok, status, depth)
    # Context checks open per-thread connections, never sharing the worker's sqlite connection.
    with cf.ThreadPoolExecutor(len(clients)) as pool:
        pending = [pool.submit(worker, c, i) for i, c in enumerate(clients)]
        while not all(f.done() for f in pending):
            ctx.progress('Load run', len(rec.rows), None)
            time.sleep(.2)
        for future in pending:
            future.result()
    after = status_sample(ctx, names | {'hmc'})
    verdict = judge(rec.rows, rec.auths, ctx.job['payload']['minutes'], 120)
    verdict['checks'] += health_checks(before, after)
    verdict['pass'] = all(c['result'] != 'fail' for c in verdict['checks'])
    return {'verdict': verdict, 'table': per_label(rec.rows), 'auths': rec.auths,
            'samples': len(rec.rows), 'before': before, 'after': after}


def publish(ctx, result):
    account(ctx.con, ctx.job['subject'])
