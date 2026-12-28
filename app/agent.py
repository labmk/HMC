"""The client half of hmc-agent (docs/architecture.md): one JSON line out, one back.

The agent is the trust boundary and HMC is only a caller, so this module adds
nothing but transport: a timeout, a typed error, and the audit line. Every call
is written to `audit` (A7's HMC half), success or not, with the same args hash
the agent journals, so the two halves can be lined up. Secret values never
enter that hash or the line.

HMC_AGENT_SOCK  the socket, default /run/hmc-agent/agent.sock (B4 mounts it in)
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time

from . import db

SOCK = os.environ.get("HMC_AGENT_SOCK", "/run/hmc-agent/agent.sock")
TIMEOUT = 10
# apply restarts a unit; a pull of a
# large image is the slowest thing the agent does. move/unmove/finalize copy an
# app's data between owners and restart it: without them here the page reported
# "agent unreachable: timed out" while the agent was still moving (s6b drill,
# 2026-10-05), and ops.move then unmoved an app the agent had not finished with.
# pull and move wait out the agent's IMAGE_TIMEOUT (1800 s) plus the rest of the work:
# ai's 3 GB ollama pull ran past 300 s (op 28, 2026-10-06), and HMC must not give up first.
SLOW = {"apply": 600, "wipe": 600, "seed": 600, "rollback": 600, "pull": 2100,
        "move": 2100, "unmove": 600, "finalize": 600,
        "secret.set": 600, "secret.restore": 600,   # both restart the pod
        "remove": 600,         # stops the pod first: resilio's stop alone took 12 s
        "restart": 600,        # the same stop, then a start (resilio op 125 timed out at 10 s)
        "stop": 600,           # the same stop
        "host.updates": 200,   # the driver's 180 s for zypper's repository refresh
        "agents.list": 130,    # the driver's 120 s: hmcodex lists through tmux
        "agents.act": 130,     # a Claude start waits 8 s, a Codex one up to 90
        "hmc_status": 75,      # lists the registry's tags: up to 60 s on a slow registry
        "tags": 75,            # the same for a registry repository
        "catalogue": 250,      # the same, once per app of the catalogue
        "deploy_label": 75,    # the registry, as `tags`
        "run": 150,
        "space.report": 120,   # HMC#338: podman's image list per store, and `du` of each app (60 s budget)
        "space.clean": 900,    # one `rmi` per image; the agent stops at 840 s and the next run goes on
        "origin.status": 30,   # HMC#454: two TLS handshakes with Traefik, 10 s each at most
        "origin.renew": 1200}  # an RSA key, up to 20 s for Traefik, then a restart per app that calls HMC


SLOW['web_access.adopt'] = 120


class Error(RuntimeError):
    """The agent answered ok: false. The text is the agent's own refusal."""


class Unreachable(Error):
    """No agent at the socket, or it did not answer in time."""


SENT_ONLY = ("tunnel_token", "passphrase", "new_passphrase", "stdin", "value", "data")   # hmc_agent.SENT_ONLY


def args_hash(req: dict) -> str:
    """hmc_agent.args_hash, the same bytes: the journal and `audit` must agree."""
    safe = {k: v for k, v in req.items() if k not in ("secrets",) + SENT_ONLY}
    if isinstance(req.get("secrets"), dict):
        safe["secrets"] = sorted(req["secrets"])
    for k in SENT_ONLY:
        if k in req:
            safe[k] = "sent"
    return hashlib.sha256(json.dumps(safe, sort_keys=True).encode()).hexdigest()[:16]


def _send(req: dict, timeout: float) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(SOCK)
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    except OSError as e:
        raise Unreachable(f"agent unreachable: {e.strerror or e}") from None
    finally:
        s.close()
    try:
        resp = json.loads(buf)
    except ValueError:
        raise Unreachable("agent gave no answer") from None
    if not isinstance(resp, dict) or "ok" not in resp:
        raise Unreachable("agent gave a malformed answer")
    return resp


# Tests replace this with an in-process agent (tests/test_ops.py).
transport = _send


def call(who: str, verb: str, app: str | None = None, **args):
    req = {"verb": verb, **({"app": app} if app else {}), **args}
    write = verb not in READS and verb not in OUTSIDE and not args.get("dry_run")
    if write:
        forget(app)
    try:
        resp = transport(req, SLOW.get(verb, TIMEOUT))
        result = "ok" if resp["ok"] else "refused: " + str(resp.get("error", ""))[:120]
        outcome = "ok" if resp["ok"] else "denied"
    except Unreachable as e:
        resp, result, outcome = None, str(e)[:120], "fail"
    if outcome != "ok" or verb not in UNAUDITED:
        con = db.connect()
        try:
            h = args_hash(req)
            db.audit(con, who, f"agent.{verb}", app or "-", f"args={h} {result}", result=outcome, args_hash=h,
                     fields={"verb": verb, "status": result})
        finally:
            con.close()
    if write:
        forget(app)          # again: a page read may have landed while it ran
    if resp is None:
        raise Unreachable(result)
    if not resp["ok"]:
        raise Error(str(resp.get("error", "refused")))
    return resp["out"]


# Page reads (s8, 2026-10-07). The app page ran status, logs and sometimes the
# move dry run through the serial agent on every load: 400-1100 ms idle, and
# 2.2-3.2 s when an operator coming back from the app's settings tapped again
# because nothing showed (five stacked loads of hmfoto at 00:33:03, Traefik log).
# A page read is answered from here for READ_TTL seconds, and callers asking the
# same thing at once wait for the one call in flight instead of queueing behind it.
# Only pages use this: ops.py decides on fresh `call`s, and every verb that is not
# a read drops the app's entries, so a page after an operation never shows the
# state from before it.
READS = {"status", "logs", "tags", "policy", "hmc_status", "catalogue", "host_facts", "secret.status", "web_access.list",
         "space.report"}
# A read that answered changes nothing, so it is not an audit event (HMC#327): HMC's own page
# and health polls, ChatOps status and the host secret-read cursor were 95 % of the trail, about
# 4 400 rows a day, burying who changed what. A refused or failed read is still recorded, and the
# agent's journal keeps every call (`peer= verb= args= ok`), so nothing is lost for forensics.
# host.secret_reads only polls; each read it reports becomes its own `host.secret_read` event.
READS.add('bootstrap.status')
READS.add('origin.status')   # HMC#454: the hourly certificate check
READS.add('host.updates')
READS.add('oom.kills')      # the attention tick's look at the kernel's OOM kills, every 5 min    # ChatOps /updates; a cached answer for 30 s is the right one
# host_power is read twice per benchmark run and must never come from the cache (Part D).
# Agent sessions (docs/operations.md) touch nothing a page reads, so they leave the cache.
# load.sample is a measurement every 10 s of an inflow run: never from the cache either.
OUTSIDE = {"agents.list", "agents.act", "load.sample"}
# agents.list is never cached (a stop must show at once) and never an audit line (a read).
UNAUDITED = READS | {"host.secret_reads", "host_power", "host.state", "agents.list", "load.sample"}
READ_TTL = 30
_cache: dict = {}
_locks: dict = {}
_guard = threading.Lock()


def _key(verb: str, app: str | None, args: dict) -> str:
    return json.dumps([verb, app, args], sort_keys=True)


def forget(app: str | None = None) -> None:
    """Drop cached reads for `app`, or all of them."""
    with _guard:
        for k in [k for k in _cache if app is None or json.loads(k)[1] in (app, None)]:
            del _cache[k]


def read(who: str, verb: str, app: str | None = None, **args):
    """`call` for a page: the same answer or error, at most READ_TTL old. A move
    dry run counts as a read; the real move is never cached."""
    k = _key(verb, app, args)
    with _guard:
        lock = _locks.setdefault(k, threading.Lock())
    with lock:
        hit = _cache.get(k)
        if hit and time.monotonic() - hit[0] < READ_TTL:
            if isinstance(hit[1], Error):
                raise hit[1]
            return hit[1]
        try:
            out = call(who, verb, app, **args)
        except Unreachable:
            raise                    # not cached: the next load tries again
        except Error as e:
            with _guard:
                _cache[k] = (time.monotonic(), e)
            raise
        with _guard:
            _cache[k] = (time.monotonic(), out)
        return out
