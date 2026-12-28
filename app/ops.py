"""Deploy, update, rollback and move to rootless (docs/architecture.md).

HMC decides, the agent acts: every host change is one agent verb (`agent.py`),
and this module is the state machine around them. §15's two failure rules are
the reason it exists:

- **Pod not running by the deadline = automatic rollback.** A pod that cannot
  start serves nobody, and the previous image is known to have run.
- **Pod running, health failing = alarm, no rollback.** The new image may have
  migrated data; rolling the image back under a migrated database can be worse
  than the failure, and only the operator can know. The snapshot taken first is
  **offered**, never applied.

One operation per app at a time (`_busy`); operations on different apps run side by
side, and the agent serves each in its own thread with a lock per app. An operation
runs in a thread the web request starts; the page reads its row in `ops`.

Health is asked of the app's **upstream** (where HMC already reaches it for
every admin call), not through the public origin: the update is about the pod,
and a tunnel or Traefik fault there must not read as the new image failing.


The health-check host, the image registry and the alarm's Telegram chat and bot token are HMC
settings, saved on System and read at use (settings.py; docs/architecture.md). The old
HMC_AGENT_UPSTREAM, HMC_OPS_REGISTRY, HMC_ALERT_TG_CHAT and HMC_ALERT_TG_TOKEN variables are
seeds only. The token is the one secret HMC keeps for itself, in a 0600 file (settings.py):
the alarm must fire with no admin present. No token or chat = the alarm goes to the page and
the journal only.
"""
from __future__ import annotations

import json
import os
import re
import secrets as _secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import agent, auditlog, config, db, overrides, registry, sizing
from . import settings as hmcset   # this module has its own `settings(con, app)`

# Traefik's read-only API (S6 Part D): a router HMC puts is only reported as done
# once Traefik lists it enabled. Unset = written but not confirmed, said so.
TRAEFIK_API = os.environ.get("HMC_TRAEFIK_API", "").rstrip("/") or None
# What every mounted app's hand router has. hmc-edge is HSTS for the one origin, and it
# sits on each app router because an app path never passes through HMC's own headers
# (hm#271); "intranet" alone dropped it for hmtrip, hmtree and hmbi once HMC routed them.
ROUTE_MIDDLEWARES = ["intranet", "hmc-edge"]
ROUTE_WAIT = 20                    # seconds for Traefik's file watcher to load it

POLL = 3                 # seconds between status reads while waiting for running
SETTLE = 15              # running with no restart for this long = up (see wait_running)
HEALTH_TRIES = 3         # §15: "health != 200 three times over 30 s"
HEALTH_INTERVAL = 10
CHECK_DEADLINE = 60      # Check again waits this long at most for running: nothing was changed
# stopped: an "image and latest manifest" found a setting changed on both sides and applied
# nothing; the operator's choice restarts it (docs/architecture.md).
STATES = ("running", "ok", "rolled_back", "unhealthy", "failed", "stopped")
TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")

_busy: set[str] = set()
_lock = threading.Lock()


class Busy(RuntimeError):
    pass


# ------------------------------------------------------------ records

def _json(v):
    return json.loads(v) if v else None


def settings(con, app: str) -> dict:
    """The app's row. `overrides` is derived (overrides.py): the delta from the baseline to the
    manifest, None when there is no baseline to be a delta of."""
    row = con.execute("SELECT * FROM app_ops WHERE app=?", (app,)).fetchone()
    if not row:
        return {"health_path": "/healthz", "deadline_s": 120, "manifest": None, "baseline": None,
                "baseline_from": None, "pending": None, "overrides": None}
    m, base = _json(row["manifest"]), _json(row["baseline"])
    return {"health_path": row["health_path"], "deadline_s": row["deadline_s"], "manifest": m,
            "baseline": base, "baseline_from": row["baseline_from"], "pending": _json(row["pending"]),
            "overrides": overrides.delta(base, m) if base is not None and m is not None else None}


_KEEP = object()


def save_settings(con, app: str, health_path: str | None = None, deadline_s: int | None = None,
                  manifest: dict | None = None, baseline=_KEEP, baseline_from=_KEEP,
                  pending=_KEEP) -> None:
    """None keeps the current health path, deadline and manifest; the S6d columns are kept
    unless passed, and may be passed as None to clear them."""
    cur = settings(con, app)
    hp = health_path if health_path is not None else cur["health_path"]
    dl = deadline_s if deadline_s is not None else cur["deadline_s"]
    mf = manifest if manifest is not None else cur["manifest"]
    bl = cur["baseline"] if baseline is _KEEP else baseline
    bf = cur["baseline_from"] if baseline_from is _KEEP else baseline_from
    pd = cur["pending"] if pending is _KEEP else pending

    def js(v):
        return json.dumps(v) if v is not None else None
    con.execute("INSERT INTO app_ops(app, health_path, deadline_s, manifest, baseline, baseline_from, pending) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(app) DO UPDATE SET health_path=excluded.health_path, "
                "deadline_s=excluded.deadline_s, manifest=excluded.manifest, baseline=excluded.baseline, "
                "baseline_from=excluded.baseline_from, pending=excluded.pending",
                (app, hp, dl, js(mf), js(bl), bf, js(pd)))


def agree_rootful(con, app: str, who: str) -> dict | None:
    """The stored manifest, with `rootful` set to what the agent runs. `rootful` is a house key
    only a move changes, and the agent's current.json is the record of the move: hmtrip's two
    failed moves stored rootful true on their way back, a later Keep rootless left it there,
    and every plan then asked the agent for a rootful hmtrip it had refused (2026-10-09)."""
    m = settings(con, app)["manifest"]
    if not m:
        return m
    try:
        runs = agent.call(who, "status", app).get("rootful")
    except agent.Error:
        return m
    if isinstance(runs, bool) and runs != m.get("rootful", False):
        m = {**m, "rootful": runs}
        save_settings(con, app, manifest=m)
    return m


def history(con, app: str, n: int = 10) -> list:
    return con.execute("SELECT * FROM ops WHERE app=? ORDER BY id DESC LIMIT ?", (app, n)).fetchall()


def _start(app, kind, who, from_image, to_image) -> int:
    con = db.connect()
    try:
        return con.execute("INSERT INTO ops(app, kind, who, from_image, to_image, state, started) "
                           "VALUES (?,?,?,?,?,'running',?)",
                           (app, kind, who, from_image, to_image, int(time.time()))).lastrowid
    finally:
        con.close()


def _set(op: int, state: str | None = None, detail: str | None = None,
         snapshot: str | None = None) -> None:
    con = db.connect()
    try:
        if snapshot is not None:
            con.execute("UPDATE ops SET snapshot=? WHERE id=?", (snapshot, op))
        if detail is not None:
            con.execute("UPDATE ops SET detail=? WHERE id=?", (detail[:500], op))
        if state is not None:
            con.execute("UPDATE ops SET state=?, finished=? WHERE id=?",
                        (state, None if state == "running" else int(time.time()), op))
    finally:
        con.close()


def busy(app: str) -> bool:
    return app in _busy


def running() -> list[str]:
    """The apps with an operation in flight in this process. HMC's own update restarts HMC,
    which interrupts every one of them (sweep_interrupted marks it failed), so it is refused
    while this is not empty: an HMC update started during hmtree's refresh left hmtree red
    on Attention with "the last refresh failed"."""
    with _lock:
        return sorted(_busy)


def _claim(app: str) -> None:
    with _lock:
        if app in _busy:
            raise Busy(f"{app}: another operation is running")
        _busy.add(app)


def _release(app: str) -> None:
    with _lock:
        _busy.discard(app)


def sweep_interrupted() -> int:
    """Close every op still `running` from a previous process (HMC#259).

    The claim on an app (`_busy`) lives in memory, so a restart frees the app,
    but the row stayed `running` for ever: on 2026-10-21 an OOM kill of HMC
    mid-update left op 219 (hmfoto) running though the app had come up, and
    `hmc_ops_running` with it. At start nothing can be running in this
    process yet, so any such row was interrupted. Its outcome is unknown, not
    failed by the app: the detail says so and points at the app's page."""
    con = db.connect()
    try:
        n = con.execute("UPDATE ops SET state='failed', finished=?, detail=? WHERE state='running'",
                        (int(time.time()), "interrupted: HMC restarted while this ran; "
                         "the app's own state is on its page")).rowcount
        con.commit()
        return n
    finally:
        con.close()


def begin(app: str, kind: str, who: str) -> int:
    """Claim the app and create the operation's row, both now, so a caller that
    answers before the work starts (the API's 202) already has the op id."""
    _claim(app)
    try:
        return _start(app, kind, who, None, None)
    except Exception:
        _release(app)
        raise


def run_in_thread(app: str, fn, *args, op: int | None = None) -> None:
    """Claim the app now (so a second click is refused at once), run `fn` in a
    thread, release when it ends whatever happened. With `op` the app was
    already claimed by `begin`, and the row is closed `failed` if `fn` raises,
    because nobody else will: the caller has been told the op exists."""
    if op is None:
        _claim(app)
    # the request's address and id, plus the op, follow every audit row the thread writes (HMC#76)
    ctx = {**(auditlog.CTX.get() or {}), **({"op": str(op)} if op is not None else {})}

    def body():
        auditlog.CTX.set(ctx)
        try:
            fn(*args, **({"op": op} if op is not None else {}))
        except Exception as e:      # the row must not stay `running` forever
            print(f"hmc: ops {app}: {e!r}", flush=True)
            if op is not None:
                _set(op, "failed", f"internal error: {e}")
        finally:
            _release(app)
    threading.Thread(target=body, name=f"ops-{app}", daemon=True).start()


def every(apps: list[str], tag: str, how: str, who: str, issue, jwks: dict | None = None,
          unsaved: bool = False, first_op: int | None = None) -> list[tuple[str, str]]:
    """A product's instances to `tag`, one after another, the first as canary (HMC#670): the
    first that does not end `ok` stops the rest, which keep their image. `how` is "update" or
    "refresh". `first_op`: the first app was already claimed by `begin`. Returns (app, state)
    for each one tried; one alarm names the stop and what was left."""
    done: list[tuple[str, str]] = []
    for i, app in enumerate(apps):
        try:
            op = first_op if i == 0 and first_op is not None else begin(app, how, who)
        except Busy:
            done.append((app, "busy"))
            break
        try:
            if how == "refresh":
                refresh(app, tag, who, issue, jwks or {}, {}, op=op, unsaved=unsaved)
            else:
                update(app, tag, who, issue, op=op, unsaved=unsaved)
        except Exception as e:      # the row must not stay `running`
            _set(op, "failed", f"internal error: {e}")
        finally:
            _release(app)
        con = db.connect()
        try:
            state = con.execute("SELECT state FROM ops WHERE id=?", (op,)).fetchone()["state"]
        finally:
            con.close()
        done.append((app, state))
        if state != "ok":
            break
    if done and done[-1][1] != "ok":
        left = apps[len(done):]
        alarm(f"HMC: every instance to {tag} stopped at {done[-1][0]} ({done[-1][1]})"
              + (f"; not updated: {', '.join(left)}" if left else ""))
    return done


def _open(op: int | None, app: str, kind: str, who: str, from_image, to_image) -> int:
    """The op's row: the one `begin` made (filled in), or a new one."""
    if op is None:
        return _start(app, kind, who, from_image, to_image)
    con = db.connect()
    try:
        con.execute("UPDATE ops SET from_image=?, to_image=? WHERE id=?", (from_image, to_image, op))
    finally:
        con.close()
    return op


# ------------------------------------------------------------ helpers

def repo_of(image: str) -> str:
    """`host/path/name:tag` -> `host/path/name` (a tag never contains a slash)."""
    head, sep, tail = image.rpartition(":")
    return head if sep and "/" not in tail else image


def is_running(st: dict) -> bool:
    cs = st.get("containers") or []
    return st.get("unit") == "active" and bool(cs) and all(c.get("state") == "running" for c in cs)


def _restarts(st: dict) -> tuple:
    return tuple(c.get("restarts") for c in st.get("containers") or [])


def wait_running(app: str, who: str, deadline_s: int) -> bool:
    """Running AND no container restarted for SETTLE seconds. Under restartPolicy
    Always a container that exits at start reads "running" on every sample, only
    its restart count moves (measured 2026-10-03), so "running" alone would never
    roll a no-boot image back. A crash slower than SETTLE still passes here and
    is caught by the health check as unhealthy."""
    end = time.monotonic() + deadline_s
    since = None                     # (restart counts, first seen) while running
    while True:
        try:
            st = agent.call(who, "status", app)
            now = time.monotonic()
            if not is_running(st):
                since = None
            elif since is None or since[0] != _restarts(st):
                since = (_restarts(st), now)
            elif now - since[1] >= SETTLE:
                return True
        except agent.Error:
            since = None
        if time.monotonic() >= end:
            return False
        time.sleep(POLL)


def health_url(con, app: str, manifest: dict | None) -> str | None:
    row = registry.get(con, app)
    if row and row["state"] == "enrolled":
        health = (json.loads(row["contract"]) or {}).get("health")
        if isinstance(health, str) and health:
            return row["upstream"] + health.lstrip("/")
    if row and row["state"] == "adapter":
        # The entry's port, held in the upstream: a host-network app has no `ports` to read.
        path = settings(con, app)["health_path"]
        return row["upstream"].rstrip("/") + path if path and row["upstream"] else None
    ports = (manifest or {}).get("ports") or []
    path = settings(con, app)["health_path"]
    # Empty: the app has no unauthenticated route (resilio's GUI answers 401 everywhere),
    # so running + SETTLE and the container's own liveness probe are the check.
    if not ports or not path:
        return None
    return f"http://{hmcset.get('ops.upstream')}:{ports[0]['host']}{path}"


def _status(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError, ValueError):
        return 0


def healthy(url: str | None) -> tuple[bool, str]:
    """(ok, last status). Three answers that are not 200, HEALTH_INTERVAL apart,
    make it unhealthy; the first 200 makes it healthy."""
    if url is None:
        return True, "no health route known (no port); running is all that was checked"
    last = 0
    for i in range(HEALTH_TRIES):
        last = _status(url)
        if last == 200:
            return True, "health 200"
        if i < HEALTH_TRIES - 1:
            time.sleep(HEALTH_INTERVAL)
    return False, f"health {last or 'unreachable'} {HEALTH_TRIES} times"


def alarm(text: str) -> None:
    """HMAlerts. The token never reaches a log line or an exception text."""
    print(f"hmc: ALARM {text}", flush=True)
    token, _ = hmcset.alarm_token()
    chat, _ = hmcset.alarm_chat()
    if not (token and chat):
        return
    status, why = hmcset.tg_send(token, chat, text)
    if status != 200:
        print(f"hmc: alarm not delivered to Telegram ({why})", flush=True)


# An app that does not answer at all: no reply (0) or the proxy's 502, 503 or 504.
DOWN = (0, 502, 503, 504)


def backup_down(rows) -> bool:
    """The last operation (rows: history(), newest first) stopped because the app did not answer
    its backup: Update then offers "update without a snapshot", on the web and in the native menu
    (ops 717-719, 2026-12-01: the phone's Update had no such field, so hmtrip 2.42.0 stayed unreplaceable)."""
    return bool(rows) and rows[0]["state"] == "failed" and \
        (rows[0]["detail"] or "").startswith("admin.backup answered") and \
        any(f"answered {c};" in rows[0]["detail"] for c in DOWN)


def snapshot(con, app: str, issue, unsaved: bool = False) -> tuple[str | None, str]:
    """(snapshot id, note). An app without a 1.3 `admin.backup` gets (None,
    warning) and the update goes on (docs/architecture.md); one that has it and
    fails raises, because an update without the snapshot it promised is the
    one thing the operator could not undo.

    `unsaved` is the operator's explicit "update without a snapshot", honoured only when the
    app does not answer at all (DOWN): a release that cannot start could otherwise never be
    replaced by the one that fixes it (hmtrip 2.42.0, op 716, 2026-11-30). An app that answers
    and refuses still stops the update."""
    row = registry.get(con, app)
    doc = json.loads(row["contract"]) if row and row["state"] == "enrolled" else {}
    rel = (doc.get("admin") or {}).get("backup")
    if not isinstance(rel, str) or not rel:
        return None, "no snapshot: the app declares no admin.backup (contract 1.3)"
    status, body = registry.fetch_json(row["upstream"] + rel.lstrip("/"), issue("hmc"),
                                       method="POST", body={}, timeout=300)
    if unsaved and status in DOWN:
        return None, f"no snapshot: admin.backup answered {status}, updated without one by choice"
    if status != 201 or not isinstance(body, dict) or not isinstance(body.get("id"), str):
        raise RuntimeError(f"admin.backup answered {status}; nothing was changed")
    return body["id"], f"snapshot {body['id']}"


# Listing a local repository in root's image store takes ~3 s (hmtrip, 2026-10-06), and
# the agent is serial: the app page waited on it, two quick taps queued past the
# service worker's 4 s deadline and the operator saw "Offline". A short cache keeps the
# page fast; a tag built a moment ago shows up within TAGS_TTL.
TAGS_TTL = 60
_tags_cache: dict[tuple[str, bool | None], tuple[float, list[str]]] = {}


_listing: set = set()                 # apps whose list is being read behind a page


def known_tags(con, app: str, who: str, rootful: bool | None = None) -> list[str]:
    """`tags` for a page: the last list HMC read (the attention tick reads every app's), so a page
    waits for no registry, not even right after a restart (HMC#735). One older than TAGS_TTL is
    read again behind the page. An app never listed is asked now."""
    m = settings(con, app)["manifest"]
    row = con.execute("SELECT * FROM app_tags WHERE app=?", (app,)).fetchone()
    if not m or not row or row["repo"] != repo_of(m["image"]):
        return tags(con, app, who, rootful)
    if time.time() - row["at"] >= TAGS_TTL and app not in _listing:
        _listing.add(app)
        threading.Thread(target=_list_again, args=(app, rootful), daemon=True, name=f"tags-{app}").start()
    return json.loads(row["tags"])


def _list_again(app: str, rootful: bool | None) -> None:
    con = db.connect()
    try:
        tags(con, app, "hmc", rootful)
    except agent.Error:
        pass                 # the kept list stays, and the update check says what failed
    finally:
        _listing.discard(app)
        con.close()


def tags(con, app: str, who: str, rootful: bool | None = None, errors: list | None = None) -> list[str]:
    """The app's releases from its registry, now, kept for the pages (`known_tags`)."""
    errs: list = []
    found = _tags(con, app, who, rootful, errs)
    if errors is not None:
        errors += errs
    m = settings(con, app)["manifest"]
    if m and found and not errs:
        con.execute("INSERT OR REPLACE INTO app_tags (app, repo, tags, at) VALUES (?,?,?,?)",
                    (app, repo_of(m["image"]), json.dumps(found), int(time.time())))
    return found


def _tags(con, app: str, who: str, rootful: bool | None, errors: list) -> list[str]:
    """`rootful` is the store the app runs from now (the agent's status); after a move
    that is the rootless one whatever the manifest says. A catalogue app's failed listing still
    offers its pinned and running tags; `errors` gets why (the updates module must
    not read that short list as "nothing newer")."""
    m = settings(con, app)["manifest"]
    if not m:
        return []
    repo = repo_of(m["image"])
    from . import catalogue           # catalogue imports ops
    found = catalogue.entry_of(app)
    if found:
        # S7a D2: the entry's tag (what "image and latest manifest" takes) and the running one
        # (a redeploy in place), and the releases its registry lists (
        # HMC does not police a third-party product's versions; it was never listed before).
        pinned = found[1]["manifest"]["image"].rpartition(":")[2]
        try:
            listed = catalogue.listed_tags(who, found[1]["manifest"]["image"])
        except agent.Error as e:
            listed = []
            errors.append(str(e)[:200])
        return list(dict.fromkeys([*listed, pinned, m["image"].rpartition(":")[2]]))
    if repo.startswith("localhost/"):
        store = m.get("rootful", False) if rootful is None else rootful
        hit = _tags_cache.get((repo, store))
        if hit and time.monotonic() - hit[0] < TAGS_TTL:
            return list(hit[1])
        found = agent.call(who, "tags", repo=repo, rootful=store)["tags"]
        _tags_cache[(repo, store)] = (time.monotonic(), found)
        return list(found)
    host, _, path = repo.partition("/")
    if host != hmcset.get("ops.registry"):
        return []
    # Through the agent, which lists it with the apps user's registry login: the registry
    # answers HMC's anonymous listing 401 (the forge, 2026-10-08), which left Redeploy with no tag.
    hit = _tags_cache.get((repo, None))
    if hit and time.monotonic() - hit[0] < TAGS_TTL:
        return list(hit[1])
    found = [t for t in agent.call(who, "tags", repo=repo)["tags"] if TAG.match(t)]
    _tags_cache[(repo, None)] = (time.monotonic(), found)
    return list(found)


def summary(row) -> dict:
    """An ops row as the API shows it."""
    return {"op": row["id"], "app": row["app"], "kind": row["kind"], "who": row["who"],
            "from_image": row["from_image"], "to_image": row["to_image"], "state": row["state"],
            "detail": row["detail"], "snapshot": row["snapshot"],
            "started": row["started"], "finished": row["finished"]}


def overview(con, who: str, strict: bool = False) -> list[dict]:
    """One entry per app this host runs that HMC knows of (enrolled, or one that
    has Operations settings): what the per-pod update decision needs (hm#286). A
    hand app is listed with no tags, because HMC cannot update it. An app the
    host does not run is left out. Raises agent.Unreachable when the agent is
    down: an empty list would read as "nothing to update". `strict` raises a failed tags
    look too, for a caller that would read its empty list as "no newer release"."""
    names = {r["app"] for r in registry.all_apps(con)}
    names |= {r["app"] for r in con.execute("SELECT app FROM app_ops")}
    return [r for r in (app_row(con, who, app, strict=strict) for app in sorted(names)) if r]


def app_row(con, who: str, app: str, cached: bool = False, strict: bool = False) -> dict | None:
    """One app's OpsApp, None when the host does not run it as hmc or hand. `cached` reads
    through agent.read (HMC#301: GET ops/apps/<app> and the app detail asked `overview`, a
    status and a tags call for every app, to pick one). Raises agent.Unreachable."""
    get = agent.read if cached else agent.call
    try:
        st = get(who, "status", app)
    except agent.Unreachable:
        raise
    except agent.Error:
        return None
    owner = st.get("owner")
    if owner not in ("hmc", "hand"):
        return None
    image = st.get("image") or next((c.get("image") for c in st.get("containers") or []), None)
    cs = st.get("containers") or []
    # ChatOps' /pods (step 3 Part C): a climbing restart count is how a crash loop shows,
    # since a container that exits at once under restartPolicy Always still reads running.
    row = {"app": app, "owner": owner, "image": image, "tag": None,
           "state": "running" if is_running(st) else "down", "busy": busy(app),
           "containers": {"running": sum(1 for c in cs if c.get("state") == "running"), "total": len(cs),
                          "restarts": sum(c.get("restarts") or 0 for c in cs)},
           "tags_available": [], "last_op": None}
    if owner == "hmc":
        row["tag"] = repo_tag(image)
        errors: list = []
        try:
            row["tags_available"] = [t for t in tags(con, app, who, errors=errors) if t != row["tag"]]
        except agent.Error as e:
            if strict:
                raise
            errors.append(str(e)[:200])
        if errors:
            row["tags_error"] = errors[0]
        last = history(con, app, 1)
        row["last_op"] = summary(last[0]) if last else None
    return row


def repo_tag(image: str | None) -> str | None:
    head, sep, tail = (image or "").rpartition(":")
    return tail if sep and "/" not in tail else None


# ------------------------------------------------------------ operations

class RouteError(RuntimeError):
    """The router was written but Traefik does not report it enabled."""


def route_name(app: str) -> str:
    return f"hmc-agent-{app}"     # the agent's name, never hm's hand `hmc-<app>`


def router_state(app: str) -> str | None:
    """Traefik's status for the agent's router; None when Traefik has no such router."""
    try:
        with urllib.request.urlopen(f"{TRAEFIK_API}/api/http/routers/{route_name(app)}@file",
                                    timeout=5) as r:
            return json.load(r).get("status") or "no status"
    except urllib.error.HTTPError as e:
        return None if e.code == 404 else f"Traefik API {e.code}"
    except (urllib.error.URLError, OSError, ValueError):
        return "Traefik API unreachable"


def route(app: str, who: str, manifest: dict) -> str:
    """Put the app's Traefik router through the agent and wait until Traefik has
    loaded it (S6 Part D1). Returns the note for the operation."""
    con = db.connect()
    try:
        row = registry.get(con, app)
    finally:
        con.close()
    if not row:
        return "no router (not installed)"
    prefix = (row["base_path"] or "").rstrip("/")
    if not prefix:
        return "no router (no base path: a bare host rule would take HMC's own)"
    ports = manifest.get("ports") or []
    # A catalogue app on host network has no `ports`; its entry's port is in the upstream.
    port = ports[0]["host"] if ports else urllib.parse.urlsplit(row["upstream"] or "").port
    if not port:
        return "no router (no port)"
    header = row["auth_header"] or None
    out = agent.call(who, "router.put", app, host=urllib.parse.urlsplit(config.ORIGIN).hostname,
                     prefix=prefix, port=port, middlewares=ROUTE_MIDDLEWARES,
                     **({"auth_header": header} if header else {}))
    if header and out.get("auth") is not True:
        # An agent older than S7a Part C ignores auth_header and writes a plain router, which
        # would let anyone send the trusted header to a backend that believes it. Taken down.
        agent.call(who, "router.delete", app)
        raise RouteError("the agent wrote no forwardAuth (older than 1.39.0); router removed, "
                         "run hmc-install")
    if not TRAEFIK_API:
        return "router written, not confirmed (HMC_TRAEFIK_API unset)"
    end = time.monotonic() + ROUTE_WAIT
    while True:
        st = router_state(app)
        if st == "enabled":
            return "router loaded"
        if time.monotonic() >= end:
            raise RouteError(f"written, Traefik reports {st or 'no such router'} after {ROUTE_WAIT} s")
        time.sleep(1)


def unroute(app: str, who: str) -> str:
    """Unenroll: the agent's router goes; a hand router is never the agent's to touch."""
    try:
        return "router removed" if agent.call(who, "router.delete", app)["removed"] else ""
    except agent.Error as e:
        return f"router not removed ({e})"


def _routed(op: int, app: str, who: str, manifest: dict | None, note: str) -> str | None:
    """Route after a healthy start; a router Traefik did not load fails the operation."""
    try:
        return route(app, who, manifest or {})
    except (agent.Error, RouteError) as e:
        _set(op, "failed", f"{note}; router: {e}")
        alarm(f"HMC: {app} is running but its router is not live: {e}")
        return None


def _verify(op: int, app: str, who: str, deadline_s: int, url: str | None, rollback: bool,
            note: str, routed: dict | None = None) -> str:
    """Wait for running, then health. Returns the final state."""
    if not wait_running(app, who, deadline_s):
        if not rollback:
            _set(op, "failed", f"{note}; not running after {deadline_s} s")
            return "failed"
        try:
            back = agent.call(who, "rollback", app)
        except agent.Error as e:
            _set(op, "failed", f"{note}; not running after {deadline_s} s; rollback refused: {e}")
            alarm(f"HMC: {app} is down and the rollback failed: {e}")
            return "failed"
        con = db.connect()
        try:
            m = settings(con, app)["manifest"]
            if m:
                save_settings(con, app, manifest={**m, "image": back["image"]})
        finally:
            con.close()
        up = wait_running(app, who, deadline_s)
        tag = back["image"].rpartition(":")[2]
        _set(op, "rolled_back" if up else "failed",
             f"{note}; not running after {deadline_s} s; rolled back to {tag}"
             + ("" if up else ", which did not start either"))
        alarm(f"HMC: {app} update did not start; rolled back to {tag}"
              + ("" if up else ", WHICH IS ALSO DOWN"))
        return "rolled_back" if up else "failed"
    ok, why = healthy(url)
    if not ok:
        _set(op, "unhealthy", f"{note}; running, {why}; not rolled back")
        alarm(f"HMC: {app} is running but unhealthy ({why}). Not rolled back: "
              f"roll back from its Operations fold if the data allows it.")
        return "unhealthy"
    if routed is not None:
        r = _routed(op, app, who, routed, f"{note}; running, {why}")
        if r is None:
            return "failed"
        why += f"; {r}"
    _set(op, "ok", f"{note}; running, {why}{_recheck(app, who)}")
    return "ok"


def _recheck(app: str, who: str) -> str:
    """The gate again after an image change (R-54: at every update), so HMC's copy of the
    contract document is the running image's. Without it an update that adds a declaration
    (hmedia 6.05.0's `ai.purposes`) stayed invisible: the Models page read the document from
    enroll. An app not in the registry (a first deploy before enroll) has nothing to recheck."""
    con = db.connect()
    try:
        before = registry.get(con, app)
        if not before:
            return ""
        try:
            ok, report = registry.recheck(con, who, app)
        except Exception as e:      # the app is up and healthy: an unreadable gate is a note only
            return f"; contract not rechecked ({e})"
        if ok:
            from . import central   # late: central imports registry, as this does
            try:    # an update may add a home setting (docs/architecture.md); a note only
                central.hold_household(con, who, app)
            except Exception as e:
                return f"; home location not held ({e})"
            return ""
        why = report.get("error", "gate")
        alarm(f"HMC: {app} updated but its contract gate failed ({why}); it is pending, hidden "
              f"from people, until a recheck from its Registry entry passes")
        return f"; contract recheck failed, app set to pending: {why}"
    finally:
        con.close()


def update(app: str, tag: str, who: str, issue, op: int | None = None, unsaved: bool = False) -> int:
    """Snapshot -> pull -> apply (image swapped, secret kept) -> running -> health."""
    con = db.connect()
    try:
        s = settings(con, app)
        m = agree_rootful(con, app, who)
        if not m:
            raise agent.Error(f"{app}: HMC holds no manifest for it (take it over first)")
        new = f"{repo_of(m['image'])}:{tag}"
        op = _open(op, app, "update", who, m["image"], new)
        try:
            snap, note = snapshot(con, app, issue, unsaved)
        except RuntimeError as e:
            _set(op, "failed", str(e))
            return op
        url = health_url(con, app, m)
    finally:
        con.close()
    if snap:
        _set(op, snapshot=snap)
    from . import appstate
    nm = appstate.with_key({**m, "image": new})   # contract 1.65: a new app key at every Update
    try:
        sent = sizing.sized(app, nm)     # HMC#258, app/sizing-grades.txt
    except sizing.Unsized as e:
        _set(op, "failed", f"{note}; {e}; nothing applied")
        return op
    # An app that browses files has a person's folder list, applied here and only here (app/mounts.py)
    from . import appfiles, mounts       # late: both read the catalogue, which imports this module
    try:
        nm, cfg_lines = mounts.applied(who, app, nm)
        sent = {**sent, "host": nm.get("host")} if cfg_lines is not None else sent
        if cfg_lines is not None:
            mounts.plan(who, app, sent)
    except (mounts.Error, appfiles.Error) as e:
        _set(op, "failed", f"{note}; folders: {e}; nothing applied")
        return op
    try:
        agent.call(who, "pull", app, image=new, rootful=m.get("rootful", False))
    except agent.Error as e:
        _set(op, "failed", f"{note}; pull: {e}; nothing applied")
        return op
    if cfg_lines is not None:       # the agent accepted the paths: the sources follow them
        try:
            mounts.write(who, app, cfg_lines)
        except mounts.Error as e:
            _set(op, "failed", f"{note}; folders: {e}; nothing applied")
            return op
    try:
        agent.call(who, "apply", app, manifest=sent, keep_secret=bool(m.get("secrets")),
                   **appstate.key_for(app, sent))
    except agent.Error as e:
        # The agent writes current.json only after a successful apply, so a
        # refused apply left the running pod as it was.
        _set(op, "failed", f"{note}; apply: {e}")
        return op
    con = db.connect()
    try:
        save_settings(con, app, manifest=nm)
    finally:
        con.close()
    _verify(op, app, who, s["deadline_s"], url, True, note)
    return op


def rollback(app: str, who: str, op: int | None = None, note: str = "rolled back by hand") -> int:
    """The one-click rollback an unhealthy update offers, and an automatic update's (autoupdate.py).
    Image only (§15)."""
    con = db.connect()
    try:
        s = settings(con, app)
        url = health_url(con, app, s["manifest"])
    finally:
        con.close()
    op = _open(op, app, "rollback", who, (s["manifest"] or {}).get("image"), None)
    try:
        back = agent.call(who, "rollback", app)
    except agent.Error as e:
        _set(op, "failed", str(e))
        return op
    con = db.connect()
    try:
        con.execute("UPDATE ops SET to_image=? WHERE id=?", (back["image"], op))
        if s["manifest"]:
            save_settings(con, app, manifest={**s["manifest"], "image": back["image"]})
    finally:
        con.close()
    _verify(op, app, who, s["deadline_s"], url, False, note)
    return op


def restart(app: str, who: str, op: int | None = None) -> int:
    """Restart the unit, then the same running-wait and health check as an
    update. No rollback: the image did not change, so there is nothing older
    to go back to."""
    con = db.connect()
    try:
        s = settings(con, app)
        url = health_url(con, app, s["manifest"])
    finally:
        con.close()
    image = (s["manifest"] or {}).get("image")
    op = _open(op, app, "restart", who, image, image)
    try:
        agent.call(who, "restart", app)
    except agent.Error as e:
        _set(op, "failed", str(e))
        return op
    _verify(op, app, who, s["deadline_s"], url, False, "restarted")
    return op


def stop(app: str, who: str, op: int | None = None) -> int:
    """Stop the unit (docs/architecture.md: ChatOps' /stop). No health wait: a stopped
    app answers nothing by design. Restart starts it again."""
    con = db.connect()
    try:
        image = (settings(con, app)["manifest"] or {}).get("image")
    finally:
        con.close()
    op = _open(op, app, "stop", who, image, image)
    try:
        agent.call(who, "stop", app)
    except agent.Error as e:
        _set(op, "failed", str(e))
        return op
    _set(op, "ok", "stopped; restart starts it again")   # "stopped" is a refresh waiting on a choice
    return op


def check(app: str, who: str, op: int | None = None) -> int:
    """Check again: the checks that close an update, run on what is
    there now, changing nothing. Running, health, the contract recheck, and whether the agent
    runs the image HMC holds. It is an op of its own, so a passing one supersedes the failed
    op that Attention derives its red item from (an update interrupted by HMC's restart);
    a failing one says what still fails. No rollback, no restart."""
    con = db.connect()
    try:
        s = settings(con, app)
        url = health_url(con, app, s["manifest"])
    finally:
        con.close()
    image = (s["manifest"] or {}).get("image")
    op = _open(op, app, "check", who, image, image)
    _list_again(app, None)       # the page's releases too: this is the button that asks afresh
    try:
        st = agent.call(who, "status", app)
    except agent.Error as e:
        _set(op, "failed", f"agent: {e}")
        return op
    if image and st.get("image") and st["image"] != image:
        _set(op, "failed", f"the agent runs {repo_tag(st['image']) or st['image']}, HMC holds "
                           f"{repo_tag(image) or image}: an operation did not finish; update or roll back")
        return op
    _verify(op, app, who, min(s["deadline_s"], CHECK_DEADLINE), url, False, "checked")
    return op


def secret_set(app: str, name: str, value: str, who: str, op: int | None = None, action: str = "set") -> int:
    """HMC#72: one secret value replaced by the agent (the rest carried over, the old one
    kept), then running and health as an update. Not running by the deadline = the old value
    back (`secret.restore`), the same rule as an update's rollback: a value that stops the app
    starting is known to be the cause. Running but unhealthy = alarm, the new value stays (it
    may be right and the app's dependency down). The value goes to the agent only; the audit
    row names the secret, never the value."""
    con = db.connect()
    try:
        s = settings(con, app)
        url = health_url(con, app, s["manifest"])
    finally:
        con.close()
    image = (s["manifest"] or {}).get("image")
    op = _open(op, app, "secret", who, image, image)
    try:
        result = agent.call(who, "secret.set", app, name=name, value=value, **({"action": action} if action != "set" else {}))
    except agent.Error as e:
        _set(op, "failed", f"secret {name}: {e}")
        return op
    con = db.connect()
    try:
        db.audit(con, who, "secret." + action, app, name, op=str(op), fields={"name": name})
    finally:
        con.close()
    note = f"secret {name} " + {"set": "replaced", "create": "created", "delete": "deleted"}[action]
    dl = s["deadline_s"]
    if wait_running(app, who, dl):
        if action != "set":
            con = db.connect()
            try:
                save_settings(con, app, manifest={**s["manifest"], "secrets": result["names"]})
                con.commit()
            finally:
                con.close()
        _verify(op, app, who, dl, url, False, note)
        return op
    try:
        agent.call(who, "secret.restore", app)
    except agent.Error as e:
        _set(op, "failed", f"{note}; not running after {dl} s; restore refused: {e}")
        alarm(f"HMC: {app} is down after a secret change and the old value could not be put back: {e}")
        return op
    up = wait_running(app, who, dl)
    _set(op, "rolled_back" if up else "failed",
         f"{note}; not running after {dl} s; previous value restored" + ("" if up else ", still not running"))
    alarm(f"HMC: {app} did not start with the new {name}; the previous value is back"
          + ("" if up else ", AND IT IS STILL DOWN"))
    return op


# ------------------------------------------------------------ move to rootless (docs/architecture.md)
# Each action is its own op row: `move` (snapshot, agent move, running, health), and
# `unmove` / `finalize` from the buttons. A move that does not come up puts the app
# back with `unmove`, and that gets its own row too, so the history shows both.

def _unmove(op: int, app: str, who: str, deadline_s: int, url: str | None, note: str) -> bool:
    """The agent's unmove, the manifest HMC holds put back to rootful (at the image the
    agent restored), then running and health. Closes `op`; True when the app is up again."""
    try:
        agent.call(who, "unmove", app)
    except agent.Error as e:
        _set(op, "failed", f"{note}; unmove refused: {e}")
        return False
    try:
        image = agent.call(who, "status", app).get("image")
    except agent.Error:
        image = None
    con = db.connect()
    try:
        m = settings(con, app)["manifest"]
        if m:
            save_settings(con, app, manifest={**m, "rootful": True, "image": image or m["image"]})
    finally:
        con.close()
    return _verify(op, app, who, deadline_s, url, False, note) == "ok"


def move(app: str, who: str, issue, op: int | None = None) -> int:
    """Snapshot -> agent move -> running -> health. Not running, or running and not
    healthy, goes straight back with unmove: the move changed who owns the data, and
    unlike an image the old side is whole and kept (the rootful copy) until finalize."""
    con = db.connect()
    try:
        s = settings(con, app)
        m = s["manifest"]
        if not m:
            raise agent.Error(f"{app}: HMC holds no manifest for it (take it over first)")
        op = _open(op, app, "move", who, m["image"], m["image"])
        url = health_url(con, app, m)
        try:
            st = agent.call(who, "status", app)
        except agent.Error as e:
            _set(op, "failed", f"status: {e}; nothing was changed")
            return op
        if st.get("moved") or not st.get("rootful"):
            # Not "move" refused by the agent: the failure path below unmoves, and an
            # app that is already moved must never be unmoved by a second click.
            _set(op, "failed", "not a rootful app that is waiting to be moved; nothing was changed")
            return op
        try:
            snap, note = snapshot(con, app, issue)
        except RuntimeError as e:
            _set(op, "failed", str(e))
            return op
    finally:
        con.close()
    if snap:
        _set(op, snapshot=snap)
    try:
        agent.call(who, "move", app)
    except agent.Error as e:
        # A refusal changed nothing. A move that failed after the stop left the copy
        # (and a stopped app): that is put back at once, not left for the operator.
        try:
            half = bool(agent.call(who, "status", app).get("moved"))
        except agent.Error:
            half = False
        if not half:
            _set(op, "failed", f"{note}; move: {e}; nothing was changed")
            return op
        uop = _start(app, "unmove", who, m["image"], m["image"])
        back = _unmove(uop, app, who, s["deadline_s"], url, f"move failed ({e}); moved back")
        _set(op, "rolled_back" if back else "failed",
             f"{note}; move: {e}; " + ("moved back" if back else "move back failed, see its row"))
        alarm(f"HMC: moving {app} to rootless failed ({e}); "
              + ("moved back to rootful" if back else "MOVE BACK ALSO FAILED"))
        return op
    con = db.connect()
    try:
        save_settings(con, app, manifest={**m, "rootful": False})
    finally:
        con.close()
    up = wait_running(app, who, s["deadline_s"])
    ok, why = healthy(url) if up else (False, "")
    if up and ok:
        _set(op, "ok", f"{note}; moved; running rootless, {why}; keep it or move back from Operations")
        return op
    reason = f"not running after {s['deadline_s']} s" if not up else f"running, {why}"
    uop = _start(app, "unmove", who, m["image"], m["image"])
    back = _unmove(uop, app, who, s["deadline_s"], url, f"moved back after: {reason} rootless")
    _set(op, "rolled_back" if back else "failed",
         f"{note}; moved; {reason}; " + ("moved back to rootful" if back else "move back failed, see its row"))
    alarm(f"HMC: {app} did not come up healthy rootless ({reason}); "
          + ("moved back to rootful." if back else "MOVING IT BACK ALSO FAILED."))
    return op


def unmove(app: str, who: str, op: int | None = None) -> int:
    """Move back by hand, from a moved app's Operations fold."""
    con = db.connect()
    try:
        s = settings(con, app)
        url = health_url(con, app, s["manifest"])
    finally:
        con.close()
    image = (s["manifest"] or {}).get("image")
    op = _open(op, app, "unmove", who, image, image)
    _unmove(op, app, who, s["deadline_s"], url, "moved back to rootful")
    return op


def finalize(app: str, who: str, op: int | None = None) -> int:
    """Keep it rootless: the agent deletes the rootful copy, so Move back ends here."""
    con = db.connect()
    try:
        image = (settings(con, app)["manifest"] or {}).get("image")
    finally:
        con.close()
    op = _open(op, app, "finalize", who, image, image)
    try:
        agent.call(who, "finalize", app)
    except agent.Error as e:
        _set(op, "failed", str(e))
        return op
    con = db.connect()
    try:
        agree_rootful(con, app, who)      # Keep rootless ends a move: rootless is the record
    finally:
        con.close()
    _set(op, "ok", "kept rootless; the rootful copy and its image are deleted")
    return op


def deploy(app: str, manifest: dict, secrets: dict, who: str, baseline: dict | None = None,
           kind: str = "deploy", op: int | None = None, keep_secret: bool = False,
           seed: str | None = None, starters: dict | None = None) -> int:
    """A new app: fs.ensure -> apply -> running -> health. No previous, so no
    rollback; `failed` leaves it deployed for its logs to be read. `baseline` is what the
    image's label built (catalogue.install_one, reinstall): stored, so a later "image and
    latest manifest" knows which settings the operator changed (docs/architecture.md).
    `seed` names a restore from a copy (offsite.restore_into), moved into the empty layout
    before the first start (docs/architecture.md). `starters` ({key: lines},
    catalogue.starters) are written after fs.ensure where the file is missing."""
    op = op or _start(app, kind, who, None, manifest.get("image"))
    if (manifest.get("resources") or {}).get("postgres") and not keep_secret and "PGPASSWORD" not in secrets:
        # Generated here, handed to the agent once, never stored by HMC; updates
        # keep the secret podman holds (keep_secret), so it never has to be resent.
        secrets = {**secrets, "PGPASSWORD": _secrets.token_urlsafe(32)}
    try:
        # HMC#258: the grade's memory, or no install at all (app/sizing-grades.txt).
        sent = sizing.sized(app, manifest)
        # Pulled first, under the agent's image timeout: left to the unit, kube
        # play pulls a `:latest` image inside systemd's start timeout, and a
        # large one (ollama, ~5 min) fails the start and leaves the app down
        # (homesrv `ai`, op 55, 2026-10-08).
        agent.call(who, "pull", app, image=manifest.get("image"), rootful=manifest.get("rootful", False))
        agent.call(who, "fs.ensure", app, manifest=manifest)
        if seed:
            agent.call(who, "seed", app, manifest=manifest, source=seed)
        if starters:
            from . import appfiles   # late: appfiles reads the catalogue, which imports this module
            try:
                for key, lines in sorted(starters.items()):
                    appfiles.write_new(who, app, key, lines)
            except appfiles.Error as e:
                _set(op, "failed", f"starter file: {e}")
                return op
        from . import appstate
        agent.call(who, "apply", app, manifest=sent, **appstate.key_for(app, sent),
                   **({"keep_secret": True} if keep_secret else {"secrets": secrets} if secrets else {}))
    except agent.Error as e:
        _set(op, "failed", str(e))
        return op
    con = db.connect()
    try:
        save_settings(con, app, manifest=manifest, baseline=baseline,
                      baseline_from=manifest.get("image") if baseline else None, pending=None)
        url = health_url(con, app, manifest)
        deadline = settings(con, app)["deadline_s"]
    finally:
        con.close()
    _verify(op, app, who, deadline, url, False, "deployed", routed=manifest)
    return op


# ------------------------------------------------------------ deployment settings (docs/architecture.md)
# The operator edits the manifest (form or YAML); a label-built app keeps a baseline, and the
# delta between the two is what survives "image and latest manifest" (overrides.py).

class SettingsError(ValueError):
    pass


def save_manifest(con, app: str, wanted: dict, who: str, image: str | None = None) -> dict:
    """Store an edited manifest. The house keys come from the current one (an edit that
    changes them is refused, it would not be applied as typed), except `image` when the form's
    repository field passes one. Validated by the agent's `plan`, the same `validate()` an apply
    meets, before anything is stored. Saving does not redeploy. Returns the stored manifest."""
    eff = check_manifest(con, app, wanted, who, image)
    save_settings(con, app, manifest=eff)
    return eff


def check_manifest(con, app: str, wanted: dict, who: str, image: str | None = None) -> dict:
    """save_manifest's checks without the write: the manifest it would store. Declarations
    apply checks every app before it writes one."""
    m = agree_rootful(con, app, who)
    if not m:
        raise SettingsError(f"{app}: HMC holds no manifest for it")
    if not isinstance(wanted, dict):
        raise SettingsError("the manifest is a mapping")
    given, have = overrides.house(wanted), overrides.house(m)
    moved = sorted(k for k in given if given[k] != have.get(k))
    if moved:
        raise SettingsError(f"{', '.join(moved)}: set by Update, Move, the Public name and HMC "
                            "itself, not here; leave them as they are")
    eff = overrides.compose(wanted, None, {**m, **({"image": image} if image else {})})
    try:
        agent.call(who, "plan", app, manifest=eff)
    except agent.Error as e:
        raise SettingsError(f"the agent refuses it: {e}")
    return eff


def reset(con, app: str, who: str, path: tuple | None = None) -> dict:
    """Reset to shipped: one overridden key (`path`) or every one."""
    s = settings(con, app)
    if s["baseline"] is None or not s["manifest"]:
        raise SettingsError(f"{app} has no shipped baseline to reset to")
    ov = overrides.drop(s["overrides"], path) if path else {}
    return save_manifest(con, app, overrides.compose(s["baseline"], ov, s["manifest"]), who)


def _baseline(app: str, image: str, m: dict, who: str, jwks: dict):
    """(label doc, the baseline it builds) for `image`, with the host port `m` already has."""
    from . import catalogue           # catalogue imports ops
    found = catalogue.entry_of(app)
    if found:
        # S7a D2: a catalogue app has no label; its entry in this HMC version is the manifest, so
        # "latest manifest" is that entry, on the tag asked for. An app updated past the entry's pin
        # takes the entry's other keys too: refused, the Ollama engine kept one loaded model on
        # 0.40.21 while its entry had said two since 0.40.1, and every embed reloaded the reader.
        doc, a = found
        nb = catalogue.app_manifest(a, catalogue._tz())
        if repo_of(nb["image"]) != repo_of(image):
            raise ValueError(f"this HMC's catalogue runs {repo_of(nb['image'])}, not {repo_of(image)}")
        nb["image"] = image
        return ({"adapter": doc["product"], "health_path": catalogue.health_path(a),
                 "secrets": [{"name": n} for n in nb.get("secrets") or []]}, nb)
    doc = catalogue.label(who, image)
    port = ((m.get("ports") or [{}])[0]).get("host") if m else None
    if not port:
        raise ValueError("the manifest has no host port to keep")
    # contract 2.23: the install's display name is the house's, kept across a new label
    shown = next((v for k, v in ((m or {}).get("env") or {}).items() if k.endswith("_DISPLAY_NAME")), None)
    return doc, catalogue.manifest(doc, app, image, port, jwks, shown)


def _pending_view(cs: list[dict]) -> list[dict]:
    """Conflicts as JSON: MISSING becomes absent (`has_*` false)."""
    out = []
    for c in cs:
        row = {"key": overrides.label(c["path"]), "path": list(c["path"])}
        for side in ("mine", "was", "shipped"):
            v = c[side]
            row[f"has_{side}"] = v is not overrides.MISSING and v is not None
            row[side] = None if v is overrides.MISSING else v
        out.append(row)
    return out


def _create_generated(app: str, who: str, op: int, m: dict, names: list[str],
                      deadline_s: int, url: str | None) -> dict:
    """HMC#664: an update that declares a new `generate: true` secret gets it before the new image
    starts, as the Secrets page's empty Create would make it; install is not the only place a
    generated value is made. The audit row names the secret, never the value. The agent restarts
    the running image to hold it, so the update waits for it to answer again: the snapshot after
    this asks the app itself (hmfoto, op 1035: "admin.backup answered 0"). Raises agent.Error."""
    for name in names:
        result = agent.call(who, "secret.set", app, name=name, value=_secrets.token_urlsafe(32),
                            action="create")
        m = {**m, "secrets": result["names"]}
        con = db.connect()
        try:
            db.audit(con, who, "secret.create", app, name, op=str(op), fields={"name": name})
            save_settings(con, app, manifest=m)
            con.commit()
        finally:
            con.close()
    if names:
        if not wait_running(app, who, deadline_s):
            raise agent.Error(f"not running {deadline_s} s after the new secret; the old image keeps it")
        ok, why = healthy(url)
        if not ok:
            raise agent.Error(f"unhealthy after the new secret ({why}); the old image keeps it")
    return m


def refresh(app: str, tag: str, who: str, issue, jwks: dict, choices: dict | None = None,
            op: int | None = None, unsaved: bool = False) -> int:
    """Image and latest manifest (docs/architecture.md): pull, read the new tag's label, build the
    new baseline, apply it with the operator's delta on top. A key the operator changed whose
    shipped value also changed stops it before anything is applied; `choices` ({key: "mine" |
    "shipped"}) answers each. Then the update's sequence: snapshot, apply, running, health,
    rollback (with the old row put back) when it does not start."""
    con = db.connect()
    try:
        s = settings(con, app)
        m = agree_rootful(con, app, who)
        if not m:
            raise agent.Error(f"{app}: HMC holds no manifest for it (take it over first)")
        new = f"{repo_of(m['image'])}:{tag}"
        op = _open(op, app, "refresh", who, m["image"], new)
    finally:
        con.close()
    if new.startswith("localhost/"):
        # The label is read from the registry (the agent's deploy_label); a locally built image
        # has none HMC may trust.
        _set(op, "failed", "the image is local: set its registry repository on the Deployment "
                           "fold first; nothing applied")
        return op
    try:
        doc, nb = _baseline(app, new, m, who, jwks)
    except (agent.Error, ValueError) as e:
        _set(op, "failed", f"label: {e}; nothing applied")
        return op
    need = {x["name"] for x in doc.get("secrets") or [] if not x.get("optional")}
    gen = {x["name"] for x in doc.get("secrets") or [] if x.get("generate")}
    lack = sorted(need - set(m.get("secrets") or []))
    typed = [n for n in lack if n not in gen]
    if typed:
        _set(op, "failed", f"{tag} declares secrets this deployment does not hold ({', '.join(typed)}); "
                           "create them on the Secrets page first; nothing applied")
        return op
    try:
        con = db.connect()
        try:
            url = health_url(con, app, m)
        finally:
            con.close()
        m = _create_generated(app, who, op, m, lack, s["deadline_s"], url)
    except agent.Error as e:
        _set(op, "failed", f"{tag}: creating its generated secret failed: {e}; nothing else applied")
        return op
    # No baseline (deployed before S6d): the whole difference is the operator's
    # to judge, key by key, because nothing says which side changed it.
    ov = s["overrides"] if s["baseline"] is not None else overrides.delta(nb, m)
    cs = overrides.conflicts(s["baseline"], nb, ov)
    choices = choices or {}
    open_ = [c for c in cs if choices.get(overrides.label(c["path"])) not in ("mine", "shipped")]
    if open_:
        con = db.connect()
        try:
            save_settings(con, app, pending={"tag": tag, "image": new, "op": op,
                                             "conflicts": _pending_view(cs)})
        finally:
            con.close()
        _set(op, "stopped", f"{len(open_)} setting(s) changed here and in {tag}: choose keep or "
                            "shipped for each on the Deployment fold; nothing applied")
        return op
    for c in cs:
        if choices[overrides.label(c["path"])] == "shipped":
            ov = overrides.drop(ov, c["path"])
    house_of = {**nb, "rootful": m.get("rootful", False), "secrets": m.get("secrets") or []}
    if (m.get("resources") or {}).get("tunnel") is not None:
        house_of["resources"] = {**(nb.get("resources") or {}), "tunnel": m["resources"]["tunnel"]}
    nm = overrides.compose(nb, ov, house_of)
    con = db.connect()
    try:
        try:
            snap, note = snapshot(con, app, issue, unsaved)
        except RuntimeError as e:
            _set(op, "failed", str(e))
            return op
    finally:
        con.close()
    if snap:
        _set(op, snapshot=snap)
    kept = len(overrides.leaves(overrides.delta(nb, nm)))
    note += f"; label of {tag}, {kept} setting(s) of yours kept"
    try:
        sent = sizing.sized(app, nm)     # HMC#258, app/sizing-grades.txt
        agent.call(who, "pull", app, image=new, rootful=m.get("rootful", False))
        agent.call(who, "fs.ensure", app, manifest=nm)     # a volume the new label adds
        from . import appstate
        agent.call(who, "apply", app, manifest=sent, keep_secret=bool(nm.get("secrets")),
                   **appstate.key_for(app, sent))
    except agent.Error as e:
        _set(op, "failed", f"{note}; {e}; nothing applied")
        return op
    con = db.connect()
    try:
        # The label's health path too, as a catalogue install stores it: a taken-over app kept
        # the default `/healthz`, and once a recheck set it pending (enrolled, the contract's
        # path is used) HMC probed that and called a healthy hmeme unhealthy (op 67, 2026-10-09).
        save_settings(con, app, health_path=doc["health_path"] if "health_path" in doc else f"/{app}{doc['health']}",
                      manifest=nm, baseline=nb,
                      baseline_from=new, pending=None)
        url = health_url(con, app, nm)
    finally:
        con.close()
    if _verify(op, app, who, s["deadline_s"], url, True, note) == "rolled_back":
        # The agent put the previous manifest back; HMC's row goes back with it, baseline
        # included, or the next refresh would judge conflicts against an image that never ran.
        con = db.connect()
        try:
            save_settings(con, app, health_path=s["health_path"], manifest=m, baseline=s["baseline"],
                          baseline_from=s["baseline_from"], pending=None)
        finally:
            con.close()
    return op


def _with_data(s: dict, m: dict, nb: dict, doc: dict, tag: str) -> tuple[dict | None, str]:
    """The manifest a Fresh with its data back deploys: the new label with the operator's settings
    on top and the house half (secrets held, rootful, tunnel) kept, exactly as refresh composes it.
    The data was written under those settings: hmtree's DB and media paths are overrides, and
    dropping them started hmeme on an empty database (op 64). Refused (None, why) where refresh
    would stop and ask: no baseline to tell the operator's settings from the image's, a key both
    sides changed, or a secret the label requires that this deployment does not hold."""
    if s["baseline"] is None:
        return None, "no baseline to tell your settings from the image's: run Image and latest manifest first"
    need = {x["name"] for x in doc.get("secrets") or [] if not x.get("optional")}
    lack = sorted(need - set(m.get("secrets") or []))
    if lack:
        return None, f"{tag} declares secrets this deployment does not hold ({', '.join(lack)})"
    ov = s["overrides"]
    if overrides.conflicts(s["baseline"], nb, ov):
        return None, f"settings changed here and in {tag}: run Image and latest manifest first"
    house_of = {**nb, "rootful": m.get("rootful", False), "secrets": m.get("secrets") or []}
    if (m.get("resources") or {}).get("tunnel") is not None:
        house_of["resources"] = {**(nb.get("resources") or {}), "tunnel": m["resources"]["tunnel"]}
    return overrides.compose(nb, ov, house_of), ""


DATA_CHOICES = ("keep", "aside")


def uninstall(app: str, who: str, data: str = "keep", op: int | None = None, issue=None) -> int:
    """Remove an app HMC runs (S7a Part F): its router, then the agent's `remove` (unit, kube
    file, secrets; the agent state kept aside), then
    everything HMC holds for it. The data is kept in place or moved aside, never deleted; the
    ops history stays. An app with a public address is refused: retiring that is Cloudflare
    state, done on its Edge fold first. With `issue` the app writes a last snapshot into its data
    first (HMC#670: installing it again under the same name brings it back); one that cannot is
    removed all the same, since a broken app must stay removable, and the operation says so."""
    from . import access, away, central, keys, oidc
    op = _open(op, app, "uninstall", who, None, None)
    if data not in DATA_CHOICES:
        _set(op, "failed", "data: keep or aside; nothing was changed")
        return op
    con = db.connect()
    try:
        # a failed first install of a restored app (away.py): what the old HMC knew of it, its public
        # name included, waits for the next try
        waiting = away.get(con, app) is not None
        edge_row = con.execute("SELECT host FROM app_edge WHERE app=?", (app,)).fetchone()
        if edge_row and not waiting:
            _set(op, "failed", f"retire {edge_row['host']} first; nothing was changed")
            return op
        snap, last = None, None
        if issue:
            try:
                snap, last = snapshot(con, app, issue)
            except RuntimeError as e:
                last = "no last snapshot: " + str(e).split(";")[0]
            _set(op, snapshot=snap)
    finally:
        con.close()
    unrouted = unroute(app, who)
    if unrouted.startswith("router not removed"):
        _set(op, "failed", f"{unrouted}; nothing else was changed")
        return op
    try:
        out = agent.call(who, "remove", app, confirm=app, data=data)
    except agent.Error as e:
        # A wait that ran out after the agent had finished (resilio, 2026-10-11: its stop took
        # 12 s) leaves the host half done and HMC's not. The retry hears "not deployed" and
        # finishes HMC's half; otherwise the row would stay with nothing able to remove it.
        if str(e) != f"{app} is not deployed":
            _set(op, "failed", f"remove: {e}" + (f"; {unrouted}" if unrouted else ""))
            return op
        out = {"already": True}
    agent.forget(app)
    con = db.connect()
    try:
        # hmart and hmfood, 2026-11-14: their backup schedules, dashboards and down rules stayed,
        # and the enabled Food rule kept routing into an app that was gone
        from . import routing, services
        for unenroll in (services.unenroll_monitoring, services.unenroll_backup):
            try:
                unenroll(con, app, who)
            except services.Step as e:
                unrouted = "; ".join(x for x in (unrouted, str(e)) if x)
        for rs in routing.rulesets(con):
            if app in (rs["source"], rs["target"]) and (rs["enabled"] or rs["state"] != "Stopped"):
                routing.toggle_ruleset(con, who, rs["id"], False)
        registry.unenroll(con, who, app)
        if not waiting:
            central.delete_app_holdings(con, app)
            access.forget(con, app)
            keys.forget(con, app)
            con.execute("DELETE FROM reveal WHERE app=?", (app,))
        if con.execute("SELECT 1 FROM oidc_clients WHERE app=?", (app,)).fetchone():
            oidc.forget(con, who, app)
        con.execute("DELETE FROM app_ops WHERE app=?", (app,))
        con.execute("DELETE FROM app_tags WHERE app=?", (app,))
        db.audit(con, who, "ops.uninstall", app, f"data={data}")
    finally:
        con.close()
    where = out.get("data_kept")
    if out.get("already"):
        note = "uninstalled; the host half had already run (data as that run left it)"
    else:
        note = (f"uninstalled; data moved aside to {where}" if out.get("data_moved")
                else f"uninstalled; data kept at {where}")
    if last:
        note = f"{last}; {note}"
    if out.get("state_kept"):
        note += f"; old setup kept at {out['state_kept']}"
    _set(op, "ok", note + (f"; {unrouted}" if unrouted else ""))
    return op


def reinstall(app: str, tag: str, who: str, issue, jwks: dict, op: int | None = None,
              keep_data: bool = False) -> int:
    """Fresh (docs/architecture.md), destructive: snapshot (refused without one), the agent's wipe
    (stop, data moved aside), then a first deploy from the tag's label with new generated
    secrets and no overrides, then the gate and admin access as on a first install. The
    operator typed the app's name on the page; the agent checks it again.
    `keep_data` (docs/architecture.md, HMC#145): the agent copies the data back before the first start,
    and what that data was written under stays: the secrets podman holds and the operator's
    settings, composed over the new label as Image and latest manifest composes them."""
    from . import access, catalogue
    con = db.connect()
    try:
        s = settings(con, app)
        m = s["manifest"]
        if not m:
            raise agent.Error(f"{app}: HMC holds no manifest for it")
        new = f"{repo_of(m['image'])}:{tag}"
        op = _open(op, app, "reinstall", who, m["image"], new)
        if catalogue.entry_of(app):
            # Not built for catalogue apps: a first deploy would generate new secrets beside the
            # OIDC client HMC registered and the admin secret it holds (S7a D2).
            _set(op, "failed", "Fresh is not offered for a catalogue app; nothing was changed")
            return op
        if new.startswith("localhost/"):
            _set(op, "failed", "the image is local: set its registry repository on the Deployment "
                               "fold first; nothing was changed")
            return op
        try:
            snap, note = snapshot(con, app, issue)
        except RuntimeError as e:
            _set(op, "failed", str(e))
            return op
    finally:
        con.close()
    if not snap:
        _set(op, "failed", f"{note}; a fresh redeploy needs a snapshot to come back from; nothing was changed")
        return op
    _set(op, snapshot=snap)
    try:
        doc, nb = _baseline(app, new, m, who, jwks)
        values = {} if keep_data else catalogue.secret_values(doc, {})
    except (agent.Error, ValueError) as e:
        _set(op, "failed", f"{note}; label: {e}; nothing was changed")
        return op
    if keep_data:
        nm, why = _with_data(s, m, nb, doc, tag)
        if why:
            _set(op, "failed", f"{note}; {why}; nothing was changed")
            return op
    else:
        nb["secrets"] = sorted(values)
        if m.get("rootful"):
            nb["rootful"] = True       # a fresh redeploy is not a move (the agent refuses that in an apply)
        if (m.get("resources") or {}).get("tunnel") is not None:
            nb["resources"] = {**(nb.get("resources") or {}), "tunnel": m["resources"]["tunnel"]}
        nm = nb
    try:
        out = agent.call(who, "wipe", app, confirm=app, **({"keep_data": True} if keep_data else {}))
    except agent.Error as e:
        _set(op, "failed", f"{note}; wipe: {e}; nothing was changed")
        return op
    where = out.get("moved_to")
    if keep_data and where:
        c = out.get("copied_back") or {}
        note += f"; data copied back ({c.get('entries', 0)} entries, {c.get('bytes', 0)} bytes), original kept at {where}"
    else:
        note += f"; old data moved to {where}" if where else "; there was no data directory"
    con = db.connect()
    try:
        save_settings(con, app, health_path=f"/{app}{doc['health']}", pending=None)
    finally:
        con.close()
    _set(op, detail=note)
    # `deploy` closes this op's row as the deploy (health, router); the snapshot stays on it.
    deploy(app, nm, values, who, baseline=nb, kind="reinstall", op=op, keep_secret=keep_data)
    con = db.connect()
    try:
        r = con.execute("SELECT state, detail FROM ops WHERE id=?", (op,)).fetchone()
        if r["state"] != "ok":
            _set(op, detail=f"{note}; {r['detail']}")
            return op
        row = registry.get(con, app)
        extra = ""
        if row:
            ok, report = registry.recheck(con, who, app)
            row = registry.get(con, app)
            if ok and row["state"] == "enrolled" and keep_data:
                # The data came back: HMC's access rows still describe who may open the app.
                extra = "; accounts came back with the data"
            elif ok and row["state"] == "enrolled":
                # A fresh install: the installer is the app's first admin (spec §7: no grant, no
                # app). HMC's row alone, nothing is sent to the app (contract 2.0).
                person = catalogue.installer(con, who)
                problem = access.set_level(con, who, row, person, "admin") if person else None
                if problem:
                    extra += f"; access: {problem}"
            else:
                extra = f"; gate: {report.get('error', row['state'])}"
        _set(op, detail=f"{note}; {r['detail']}{extra}")
    finally:
        con.close()
    return op
