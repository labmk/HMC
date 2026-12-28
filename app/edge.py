"""An app's own public name through its own tunnel (docs/architecture.md steps 1-2, docs/architecture.md).

HMC does the Cloudflare side with the token the operator entered (`cloudflare.py`): the tunnel
`hmc-<app>`, its ingress, the DNS CNAME, and the connector token. The agent only runs the
connector (`resources.tunnel`), with that token in the app's own `<app>-tunnel` secret.

Publish and retire are each one transaction: every step that has an inverse pushes it, and a
failure runs the inverses in reverse. An inverse that fails is named in the operation, because
that is a leftover the operator has to see (a tunnel or a record HMC could not remove).
Mounted apps keep `hmc-cloudflared`; this is for an app with a hostname of its own.
"""
from __future__ import annotations

import json
import re
import time
import urllib.request

from . import agent, cloudflare, config, db, ops

HOST = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
TUNNEL_WAIT = 5          # seconds between tunnel status reads
DELETE_TRIES = 6         # tries at deleting a tunnel, 5 s apart

_api = cloudflare.call   # tests replace these two
_sleep = time.sleep


class Step(RuntimeError):
    """A step failed; the message says which and why."""


def _ok(status: int, body: dict, what: str):
    if status != 200 or body.get("success") is False:
        raise Step(f"{what}: {cloudflare.why(status, body)}")
    return body.get("result")


def tunnel_name(app: str) -> str:
    return f"hmc-{app}"


def get(con, app: str):
    return con.execute("SELECT * FROM app_edge WHERE app=?", (app,)).fetchone()


def check_host(host: str, zone: str, app: str, con) -> str | None:
    """Why `host` cannot be published for `app`, or None."""
    from urllib.parse import urlsplit
    if not HOST.match(host):
        return "not a hostname"
    if not host.endswith("." + zone):
        return f"not inside the token's zone {zone}"
    if host == (urlsplit(config.ORIGIN).hostname or ""):
        return "that is HMC's own host"
    row = con.execute("SELECT app FROM app_edge WHERE host=?", (host,)).fetchone()
    if row and row["app"] != app:
        return f"already published for {row['app']}"
    return None


# ------------------------------------------------------------ Cloudflare steps
def _find_tunnel(tok, acc, name):
    res = _ok(*_api(tok, "GET", f"/accounts/{acc}/cfd_tunnel?name={name}&is_deleted=false"),
              "list tunnels") or []
    return res[0]["id"] if res else None


def _create_tunnel(tok, acc, name):
    found = _find_tunnel(tok, acc, name)
    if found:                       # a leftover of a failed publish: ours by name
        return found
    res = _ok(*_api(tok, "POST", f"/accounts/{acc}/cfd_tunnel",
                    {"name": name, "config_src": "cloudflare"}), "create tunnel")
    return res["id"]


def _delete_tunnel(tok, acc, tid):
    """Only after the connector is gone. Cloudflare keeps a stopped connector's connections
    for minutes and refuses the delete meanwhile ("active connections"; live retire,
    2026-10-04), so each try first clears them; its answer is not checked, the delete's is."""
    for i in range(DELETE_TRIES):
        _api(tok, "DELETE", f"/accounts/{acc}/cfd_tunnel/{tid}/connections")
        status, body = _api(tok, "DELETE", f"/accounts/{acc}/cfd_tunnel/{tid}")
        if status == 200 or status == 404:
            return
        if i < DELETE_TRIES - 1:
            _sleep(5)
    raise Step(f"delete tunnel: {cloudflare.why(status, body)}")


def _put_ingress(tok, acc, tid, host, port):
    _ok(*_api(tok, "PUT", f"/accounts/{acc}/cfd_tunnel/{tid}/configurations",
              {"config": {"ingress": [{"hostname": host, "service": f"http://localhost:{port}"},
                                      {"service": "http_status:404"}]}}), "write ingress")


def _create_dns(tok, zid, host, tid, app):
    target = f"{tid}.cfargotunnel.com"
    recs = _ok(*_api(tok, "GET", f"/zones/{zid}/dns_records?name={host}"), "read DNS") or []
    for r in recs:
        if r.get("type") == "CNAME" and r.get("content") == target:
            return r["id"]          # ours from a failed publish
    if recs:
        r = recs[0]
        raise Step(f"DNS: {host} already has a {r.get('type')} record ({r.get('content')}); "
                   "HMC never replaces a record it did not make")
    res = _ok(*_api(tok, "POST", f"/zones/{zid}/dns_records",
                    {"type": "CNAME", "name": host, "content": target, "proxied": True,
                     "comment": f"hmc: {app}"}), "create DNS record")
    return res["id"]


def _delete_dns(tok, zid, rid):
    status, body = _api(tok, "DELETE", f"/zones/{zid}/dns_records/{rid}")
    if status not in (200, 404):
        raise Step(f"delete DNS record: {cloudflare.why(status, body)}")


def _restore_dns(tok, zid, host, tid, app):
    """Retire's inverse: the record comes back with a new id, which the row must hold."""
    rid = _create_dns(tok, zid, host, tid, app)
    con = db.connect()
    try:
        con.execute("UPDATE app_edge SET dns_id=? WHERE app=?", (rid, app))
    finally:
        con.close()


def _connector_token(tok, acc, tid):
    res = _ok(*_api(tok, "GET", f"/accounts/{acc}/cfd_tunnel/{tid}/token"), "read connector token")
    if not isinstance(res, str):
        raise Step("read connector token: no token in the answer")
    return res


def tunnel_status(app: str) -> str:
    """Cloudflare's word for the tunnel (healthy, degraded, down, inactive), for the page."""
    con = db.connect()
    try:
        row = get(con, app)
    finally:
        con.close()
    tok, st = cloudflare.token(), cloudflare.state()
    if not row or not tok:
        return "unknown"
    status, body = _api(tok, "GET", f"/accounts/{st['account_id']}/cfd_tunnel/{row['tunnel_id']}")
    if status != 200:
        return "unknown (" + cloudflare.why(status, body) + ")"
    return (body.get("result") or {}).get("status") or "unknown"


def _wait_healthy(tok, acc, tid, deadline_s):
    end = time.monotonic() + deadline_s
    last = "no answer"
    while True:
        status, body = _api(tok, "GET", f"/accounts/{acc}/cfd_tunnel/{tid}")
        if status == 200:
            last = (body.get("result") or {}).get("status") or "no status"
            if last == "healthy":
                return
        if time.monotonic() >= end:
            raise Step(f"tunnel {last} after {deadline_s} s")
        _sleep(TUNNEL_WAIT)


# ------------------------------------------------------------ the transaction
def _undo(steps: list) -> str:
    """Run the inverses newest first; name each, and each that failed."""
    done = []
    for label, fn in reversed(steps):
        try:
            fn()
            done.append(label)
        except (Step, agent.Error) as e:
            done.append(f"{label} NOT undone ({e})")
    return "undone: " + ", ".join(done) if done else "nothing to undo"


def _apply(who, app, manifest, tunnel_token=None):
    agent.call(who, "apply", app, manifest=manifest, keep_secret=bool(manifest.get("secrets")),
               **({"tunnel_token": tunnel_token} if tunnel_token else {}))
    con = db.connect()
    try:
        ops.save_settings(con, app, manifest=manifest)
    finally:
        con.close()


def _with_tunnel(m: dict, on: bool) -> dict:
    res = {k: v for k, v in (m.get("resources") or {}).items() if k != "tunnel"}
    if on:
        res["tunnel"] = {}
    out = {**m, "resources": res}
    if not res:
        out.pop("resources")
    return out


def _prepare(app, op):
    """The token, its state and the app's manifest, or the op closed `failed`."""
    tok, st = cloudflare.token(), cloudflare.state()
    if not tok:
        ops._set(op, "failed", "no verified Cloudflare token (System, Cloudflare)")
        return None
    con = db.connect()
    try:
        s = ops.settings(con, app)
        row = get(con, app)
    finally:
        con.close()
    if not s["manifest"]:
        ops._set(op, "failed", f"{app}: HMC holds no manifest for it")
        return None
    return tok, st, s, row


def publish(app: str, host: str, who: str, op: int | None = None) -> int:
    """Tunnel -> ingress -> DNS -> connector -> running -> tunnel healthy."""
    op = ops._open(op, app, "publish", who, None, None)
    prep = _prepare(app, op)
    if not prep:
        return op
    tok, st, s, row = prep
    m = s["manifest"]
    con = db.connect()
    try:
        why = ("already published as " + row["host"]) if row else check_host(host, st["zone"], app, con)
    finally:
        con.close()
    if not why and not m.get("ports"):
        why = "the manifest has no port for the tunnel to reach"
    if why:
        ops._set(op, "failed", f"{host}: {why}")
        return op
    acc, zid, port = st["account_id"], st["zone_id"], m["ports"][0]["container"]
    undo: list = []
    try:
        tid = _create_tunnel(tok, acc, tunnel_name(app))
        undo.append(("tunnel", lambda: _delete_tunnel(tok, acc, tid)))
        _put_ingress(tok, acc, tid, host, port)
        rid = _create_dns(tok, zid, host, tid, app)
        undo.append(("DNS record", lambda: _delete_dns(tok, zid, rid)))
        nm = _with_tunnel(m, True)
        try:
            _apply(who, app, nm, _connector_token(tok, acc, tid))
        except agent.Error as e:
            raise Step(f"apply: {e}")
        undo.append(("connector", lambda: _apply(who, app, m)))
        if not ops.wait_running(app, who, s["deadline_s"]):
            raise Step(f"not running after {s['deadline_s']} s")
        _wait_healthy(tok, acc, tid, s["deadline_s"])
    except Step as e:
        ops._set(op, "failed", f"publish {host}: {e}; {_undo(undo)}")
        ops.alarm(f"HMC: publishing {host} for {app} failed: {e}")
        return op
    con = db.connect()
    try:
        con.execute("INSERT INTO app_edge(app, host, tunnel_id, dns_id, at) VALUES (?,?,?,?,?)",
                    (app, host, tid, rid, int(time.time())))
        db.audit(con, who, "edge.publish", app, host)
    finally:
        con.close()
    ops._set(op, "ok", f"{host} published through tunnel {tunnel_name(app)}, healthy")
    return op


def retire(app: str, who: str, op: int | None = None) -> int:
    """DNS record -> connector -> tunnel. The name stops resolving first."""
    op = ops._open(op, app, "retire", who, None, None)
    prep = _prepare(app, op)
    if not prep:
        return op
    tok, st, s, row = prep
    if not row:
        ops._set(op, "failed", f"{app} has no published name")
        return op
    acc, zid, host, tid = st["account_id"], st["zone_id"], row["host"], row["tunnel_id"]
    m = s["manifest"]
    undo: list = []
    try:
        _delete_dns(tok, zid, row["dns_id"])
        undo.append(("DNS record", lambda: _restore_dns(tok, zid, host, tid, app)))
        try:
            _apply(who, app, _with_tunnel(m, False))
        except agent.Error as e:
            raise Step(f"apply: {e}")
        undo.append(("connector", lambda: _apply(who, app, _with_tunnel(m, True),
                                                 _connector_token(tok, acc, tid))))
        _delete_tunnel(tok, acc, tid)
    except Step as e:
        ops._set(op, "failed", f"retire {host}: {e}; {_undo(undo)}")
        ops.alarm(f"HMC: retiring {host} for {app} failed: {e}")
        return op
    con = db.connect()
    try:
        con.execute("DELETE FROM app_edge WHERE app=?", (app,))
        db.audit(con, who, "edge.retire", app, host)
    finally:
        con.close()
    ops._set(op, "ok", f"{host} retired: DNS record, connector and tunnel removed")
    return op


# ------------------------------------------------------------ the hosts report (HMC#63)
def _traefik_routers() -> list[dict] | None:
    """Traefik's routers from its read-only API, None when it cannot be asked."""
    if not ops.TRAEFIK_API:
        return None
    try:
        with urllib.request.urlopen(f"{ops.TRAEFIK_API}/api/http/routers?per_page=1000", timeout=5) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


_routers = _traefik_routers   # tests replace it


def _serving(routers: list[dict], host: str, path: str) -> list[str]:
    """Enabled routers whose rule names `host` and, below the root, `path`. Any router that
    serves the route counts, the agent's or a hand one: the question is whether it is served."""
    out = []
    for r in routers:
        rule = r.get("rule", "")
        if r.get("status") != "enabled" or f"Host(`{host}`)" not in rule:
            continue
        prefixes = re.findall(r"PathPrefix\(`([^`]*)`\)", rule)
        if (path == "/" and not prefixes) or path.rstrip("/") in [p.rstrip("/") for p in prefixes]:
            out.append(r.get("name", "?"))
    return out


def hosts(con) -> list[dict]:
    """Every name HMC serves, each with its three links checked live: the DNS record is a
    proxied CNAME to a tunnel that exists, that tunnel's ingress names the host, and (on HMC's
    own host) a Traefik router serves the path. An app's own published name goes straight from
    its tunnel to the pod, so it needs no router. Raises Step without a verified token."""
    from urllib.parse import urlsplit
    tok, st = cloudflare.token(), cloudflare.state()
    if not tok:
        raise Step("no verified Cloudflare token (System, Cloudflare)")
    acc, zid = st["account_id"], st["zone_id"]
    origin = urlsplit(config.ORIGIN).hostname or ""
    want = [{"host": origin, "app": "hmc", "path": "/", "router_needed": True}]
    for row in con.execute("SELECT app, base_path FROM apps WHERE state IN ('enrolled','adapter') "
                           "AND COALESCE(base_path,'') NOT IN ('','/') ORDER BY app"):
        want.append({"host": origin, "app": row["app"], "path": row["base_path"].rstrip("/") + "/",
                     "router_needed": True})
    for row in con.execute("SELECT app, host, tunnel_id FROM app_edge ORDER BY app"):
        want.append({"host": row["host"], "app": row["app"], "path": "/", "router_needed": False,
                     "expect_tunnel": row["tunnel_id"]})

    routers = _routers()
    dns, ingress = {}, {}         # per host, per tunnel: one read each

    def dns_of(host):
        if host not in dns:
            status, body = _api(tok, "GET", f"/zones/{zid}/dns_records?name={host}")
            dns[host] = (body.get("result") or []) if status == 200 else None
        return dns[host]

    def ingress_of(tid):
        if tid not in ingress:
            status, body = _api(tok, "GET", f"/accounts/{acc}/cfd_tunnel/{tid}")
            t = (body.get("result") or {}) if status == 200 else {}
            if status != 200 or t.get("deleted_at"):
                ingress[tid] = (None, "tunnel gone")
            else:
                status, body = _api(tok, "GET", f"/accounts/{acc}/cfd_tunnel/{tid}/configurations")
                cfg = ((body.get("result") or {}).get("config") or {}) if status == 200 else {}
                ingress[tid] = ([i.get("hostname") for i in cfg.get("ingress") or []],
                                t.get("status") or "unknown")
        return ingress[tid]

    out = []
    for w in want:
        host, problems = w["host"], []
        recs = dns_of(host)
        tid = None
        if recs is None:
            problems.append("DNS could not be read")
        else:
            cn = [r for r in recs if r.get("type") == "CNAME" and
                  str(r.get("content", "")).endswith(".cfargotunnel.com")]
            if not cn:
                kinds = ", ".join(f"{r.get('type')} {r.get('content')}" for r in recs) or "none"
                problems.append(f"no CNAME to a tunnel (records: {kinds})")
            else:
                tid = cn[0]["content"].split(".", 1)[0]
                if not cn[0].get("proxied"):
                    problems.append("CNAME not proxied")
                if w.get("expect_tunnel") and tid != w["expect_tunnel"]:
                    problems.append(f"CNAME points at {tid}, published on {w['expect_tunnel']}")
        names, tstatus = ingress_of(tid) if tid else (None, None)
        if tid and names is None:
            problems.append(f"CNAME points at tunnel {tid}, which is gone")
        ingress_ok = bool(names) and host in names
        if names is not None and not ingress_ok:
            problems.append("tunnel ingress does not name the host")
        dns_ok = tid is not None and names is not None and not any(
            p.startswith(("CNAME not", "CNAME points")) for p in problems)
        serving = None
        if w["router_needed"]:
            if routers is None:
                router_ok = False
                problems.append("Traefik API not reachable (HMC_TRAEFIK_API)")
            else:
                serving = _serving(routers, host, w["path"])
                router_ok = bool(serving)
                if not serving:
                    problems.append(f"no enabled Traefik router for {host}{w['path']}")
        else:
            router_ok = True
        out.append({"host": host, "app": w["app"], "path": w["path"], "tunnel_id": tid,
                    "tunnel_status": tstatus, "routers": serving, "dns_ok": dns_ok,
                    "ingress_ok": ingress_ok, "router_ok": router_ok, "problems": problems})
    return out
