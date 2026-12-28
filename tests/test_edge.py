"""Publish and retire an app's own name (docs/architecture.md steps 1-2): HMC's Cloudflare side against
a fake API, the agent side in process on the fake driver (test_ops.Host)."""
import json

import pytest

from app import cloudflare, db, edge, ops
from test_ops import MAN, Host, host, state  # noqa: F401  (host is a fixture)
import hmc_agent as A

CFD = "docker.io/cloudflare/cloudflared:2026.9.3"
TOKEN = "eyJhIjoiYWNjIiwidCI6InR1biIsInMiOiJzZWNyZXQifQ" + "x" * 20
ZONE = "example.test"


class CF:
    """Enough of the Cloudflare API for a tunnel, its ingress and a DNS record."""

    def __init__(self):
        self.tunnels, self.ingress, self.dns = {}, {}, {}
        self.conns = set()         # tunnels Cloudflare still holds connections for
        self.n = 0
        self.status = "healthy"
        self.fail = set()          # "METHOD path-prefix" entries that answer 400
        self.calls = []

    def __call__(self, token, method, path, body=None):
        self.calls.append((method, path, body))
        for f in self.fail:
            m, _, p = f.partition(" ")
            if method == m and path.startswith(p):
                return 400, {"success": False, "errors": [{"message": "refused by test"}]}
        base = path.split("?")[0]
        if base == "/accounts/acc/cfd_tunnel":
            if method == "POST":
                self.n += 1
                tid = f"tun{self.n}"
                self.tunnels[tid] = body["name"]
                return 200, {"success": True, "result": {"id": tid}}
            name = path.partition("name=")[2].partition("&")[0]
            return 200, {"success": True, "result": [{"id": t} for t, n in self.tunnels.items()
                                                     if n == name]}
        if base.startswith("/accounts/acc/cfd_tunnel/"):
            tid, _, rest = base[len("/accounts/acc/cfd_tunnel/"):].partition("/")
            if tid not in self.tunnels:
                return 404, {"success": False, "errors": [{"message": "no tunnel"}]}
            if rest == "configurations" and method == "GET":
                return 200, {"success": True, "result": {"config": {"ingress": self.ingress.get(tid, [])}}}
            if rest == "configurations":
                self.ingress[tid] = body["config"]["ingress"]
                return 200, {"success": True, "result": {}}
            if rest == "token":
                return 200, {"success": True, "result": TOKEN}
            if rest == "connections" and method == "DELETE":
                self.conns.discard(tid)
                return 200, {"success": True, "result": {}}
            if method == "DELETE":
                if tid in self.conns:   # what the real API answered on the live retire
                    return 400, {"success": False, "errors": [{"message":
                                 "This tunnel has active connections."}]}
                del self.tunnels[tid]
                return 200, {"success": True, "result": {}}
            if self.status == "healthy":
                self.conns.add(tid)
            return 200, {"success": True, "result": {"id": tid, "status": self.status}}
        if base == "/zones/zid/dns_records":
            if method == "POST":
                self.n += 1
                rid = f"rec{self.n}"
                self.dns[rid] = body
                return 200, {"success": True, "result": {"id": rid}}
            name = path.partition("name=")[2]
            return 200, {"success": True, "result": [{"id": r, **b} for r, b in self.dns.items()
                                                     if b["name"] == name]}
        if base.startswith("/zones/zid/dns_records/") and method == "DELETE":
            self.dns.pop(base.rsplit("/", 1)[1], None)
            return 200, {"success": True, "result": {}}
        raise AssertionError(f"unexpected {method} {path}")


@pytest.fixture
def cf(host, monkeypatch):
    api = CF()
    monkeypatch.setattr(edge, "_api", api)
    monkeypatch.setattr(edge, "_sleep", lambda s: None)
    monkeypatch.setattr(edge, "TUNNEL_WAIT", 0)
    host.allow["cloudflared_image"] = CFD
    cloudflare.save("cf-api-token", {"zone": ZONE, "zone_id": "zid", "account_id": "acc",
                                     "checks": {}})
    assert state(ops.deploy("hmdemo", MAN, {}, "op"))["state"] == "ok"
    return api


def current(host):
    return A._read_json(A.state_dir(host.cfg, "hmdemo") / "current.json")


def edge_row():
    con = db.connect()
    try:
        return edge.get(con, "hmdemo")
    finally:
        con.close()


def test_publish_creates_tunnel_ingress_dns_and_connector(host, cf):
    op = edge.publish("hmdemo", "demo." + ZONE, "op")
    assert state(op)["state"] == "ok", state(op)["detail"]
    (tid, name), = cf.tunnels.items()
    assert name == "hmc-hmdemo"
    assert cf.ingress[tid] == [{"hostname": "demo." + ZONE, "service": "http://localhost:3000"},
                               {"service": "http_status:404"}]
    (rid, rec), = cf.dns.items()
    assert rec["type"] == "CNAME" and rec["content"] == f"{tid}.cfargotunnel.com" and rec["proxied"]
    assert current(host)["resources"] == {"tunnel": {"image": CFD}}
    assert host.drv.secrets["hmdemo-tunnel"] == {"TUNNEL_TOKEN": TOKEN}
    kube = A.kube_path(host.cfg, "hmdemo", rootful=False).read_text()
    assert "cloudflared" in kube and "hmdemo-tunnel" in kube and TOKEN not in kube
    row = edge_row()
    assert (row["host"], row["tunnel_id"], row["dns_id"]) == ("demo." + ZONE, tid, rid)
    con = db.connect()
    try:
        assert not any(TOKEN in (r["detail"] or "") for r in con.execute("SELECT detail FROM audit"))
        assert ops.settings(con, "hmdemo")["manifest"]["resources"] == {"tunnel": {}}
    finally:
        con.close()


def test_update_after_publish_keeps_the_connector(host, cf):
    assert state(edge.publish("hmdemo", "demo." + ZONE, "op"))["state"] == "ok"
    op = ops.update("hmdemo", "sick", "op", None)
    assert state(op)["state"] == "unhealthy"     # applied; the tunnel came along
    assert current(host)["resources"]["tunnel"] and "hmdemo-tunnel" in host.drv.secrets


@pytest.mark.parametrize("host_name,why", [("demo.other.test", "not inside"),
                                           ("not a host", "not a hostname")])
def test_publish_refuses_a_name_outside_the_zone(host, cf, host_name, why):
    op = edge.publish("hmdemo", host_name, "op")
    assert state(op)["state"] == "failed" and why in state(op)["detail"]
    assert not cf.calls


def test_publish_without_token_makes_no_call(host, cf):
    cloudflare._token_path().unlink()
    op = edge.publish("hmdemo", "demo." + ZONE, "op")
    assert state(op)["state"] == "failed" and "token" in state(op)["detail"]
    assert not cf.calls


def test_publish_never_replaces_a_record_it_did_not_make(host, cf):
    cf.dns["old"] = {"type": "A", "name": "demo." + ZONE, "content": "192.0.2.1"}
    op = edge.publish("hmdemo", "demo." + ZONE, "op")
    assert state(op)["state"] == "failed" and "already has a A record" in state(op)["detail"]
    assert list(cf.dns) == ["old"] and not cf.tunnels      # the tunnel it made is undone
    assert "tunnel" not in current(host)["resources"]


def test_publish_unhealthy_tunnel_undoes_every_step(host, cf):
    cf.status = "down"
    op = edge.publish("hmdemo", "demo." + ZONE, "op")
    d = state(op)["detail"]
    assert state(op)["state"] == "failed" and "tunnel down" in d
    assert "undone: connector, DNS record, tunnel" in d
    assert not cf.tunnels and not cf.dns and edge_row() is None
    assert "tunnel" not in current(host).get("resources", {})
    assert "hmdemo-tunnel" not in host.drv.secrets
    assert host.alarms


def test_an_undo_that_fails_is_named(host, cf):
    cf.status = "down"
    cf.fail.add("DELETE /accounts/acc/cfd_tunnel/")
    op = edge.publish("hmdemo", "demo." + ZONE, "op")
    assert "tunnel NOT undone" in state(op)["detail"]


def test_retire_removes_dns_connector_and_tunnel(host, cf):
    assert state(edge.publish("hmdemo", "demo." + ZONE, "op"))["state"] == "ok"
    op = edge.retire("hmdemo", "op")
    assert state(op)["state"] == "ok", state(op)["detail"]
    assert not cf.tunnels and not cf.dns and edge_row() is None
    assert "tunnel" not in current(host).get("resources", {})
    assert "hmdemo-tunnel" not in host.drv.secrets


def test_retire_clears_the_stale_connections_first(host, cf):
    assert state(edge.publish("hmdemo", "demo." + ZONE, "op"))["state"] == "ok"
    assert cf.conns                     # the stopped connector's connections linger
    assert state(edge.retire("hmdemo", "op"))["state"] == "ok"
    assert not cf.tunnels and not cf.conns
    deletes = [p for m, p, _ in cf.calls if m == "DELETE" and "/cfd_tunnel/" in p]
    assert deletes[-2].endswith("/connections") and not deletes[-1].endswith("/connections")


def test_retire_failure_puts_the_name_back(host, cf):
    assert state(edge.publish("hmdemo", "demo." + ZONE, "op"))["state"] == "ok"
    cf.fail.add("DELETE /accounts/acc/cfd_tunnel/")
    op = edge.retire("hmdemo", "op")
    assert state(op)["state"] == "failed"
    assert "undone: connector, DNS record" in state(op)["detail"]
    (rid, rec), = cf.dns.items()
    assert edge_row()["dns_id"] == rid                    # the row follows the new record
    assert current(host)["resources"]["tunnel"] and "hmdemo-tunnel" in host.drv.secrets


# ------------------------------------------------------------ the agent's half
def test_agent_tunnel_needs_the_allowlisted_image(host):
    # Unset in allow.json: the default, :latest, so a connector update needs no release.
    allow = {**A.DEFAULT_ALLOW, **{k: v for k, v in host.allow.items() if k != "cloudflared_image"}}
    v = A.validate("hmdemo", {**MAN, "resources": {"tunnel": {}}}, allow)
    assert "docker.io/cloudflare/cloudflared:latest" in json.dumps(v)
    allow["cloudflared_image"] = None
    with pytest.raises(A.Refused, match="cloudflared_image"):
        A.validate("hmdemo", {**MAN, "resources": {"tunnel": {}}}, allow)
    allow["cloudflared_image"] = CFD
    with pytest.raises(A.Refused, match="not the allowlisted"):
        A.validate("hmdemo", {**MAN, "resources": {"tunnel": {"image": "x/y:1"}}}, allow)


def test_agent_wants_a_token_unless_it_holds_one(host, cf):
    r = A.handle(host.cfg, host.allow, host.drv,
                 {"verb": "apply", "app": "hmdemo", "manifest": {**MAN, "resources": {"tunnel": {}}}})
    assert not r["ok"] and "send tunnel_token" in r["error"]
    r = A.handle(host.cfg, host.allow, host.drv,
                 {"verb": "apply", "app": "hmdemo", "manifest": MAN, "tunnel_token": TOKEN})
    assert not r["ok"] and "no resources.tunnel" in r["error"]


def test_token_never_enters_the_args_hash():
    a = A.args_hash({"verb": "apply", "app": "x", "tunnel_token": TOKEN})
    b = A.args_hash({"verb": "apply", "app": "x", "tunnel_token": "other" * 10})
    assert a == b


def test_remove_deletes_the_tunnel_secret(host, cf):
    assert state(edge.publish("hmdemo", "demo." + ZONE, "op"))["state"] == "ok"
    host.drv.secrets.pop("hmdemo-secret", None)
    r = A.handle(host.cfg, host.allow, host.drv, {"verb": "remove", "app": "hmdemo", "confirm": "hmdemo"})
    assert r["ok"] and "hmdemo-tunnel" not in host.drv.secrets


def test_rollback_over_a_dropped_tunnel_is_refused(host, cf):
    assert state(edge.publish("hmdemo", "demo." + ZONE, "op"))["state"] == "ok"
    assert state(edge.retire("hmdemo", "op"))["state"] == "ok"
    r = A.handle(host.cfg, host.allow, host.drv, {"verb": "rollback", "app": "hmdemo"})
    assert not r["ok"] and "tunnel the current one dropped" in r["error"]
    assert json.dumps(current(host)).count("tunnel") == 0


# ------------------------------------------------------------ the hosts report (HMC#63)
ORIGIN_HOST = "testserver"         # conftest's HMC_ORIGIN


def _origin(cf, monkeypatch, routers=None):
    """HMC's own name on its own tunnel, as hm's hmc-cloudflared has it, and Traefik's routers."""
    cf.tunnels["tunO"] = "hmc"
    cf.ingress["tunO"] = [{"hostname": ORIGIN_HOST, "service": "https://10.0.0.1:443"},
                          {"service": "http_status:404"}]
    cf.dns["recO"] = {"type": "CNAME", "name": ORIGIN_HOST, "content": "tunO.cfargotunnel.com",
                      "proxied": True}
    if routers is None:
        routers = [{"name": "hmc@file", "status": "enabled", "rule": f"Host(`{ORIGIN_HOST}`)"}]
    monkeypatch.setattr(edge, "_routers", lambda: routers)
    return routers


def report():
    con = db.connect()
    try:
        return {(h["host"], h["app"]): h for h in edge.hosts(con)}
    finally:
        con.close()


def test_hosts_checks_dns_ingress_and_router_for_every_name(host, cf, monkeypatch):
    routers = _origin(cf, monkeypatch)
    assert state(edge.publish("hmdemo", "demo." + ZONE, "op"))["state"] == "ok"
    con = db.connect()
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES ('hmdemo','Demo','http://demo/','/hmdemo','{}','enrolled','{}',0)")
    con.commit()
    con.close()
    routers.append({"name": "hmc-agent-hmdemo@file", "status": "enabled",
                    "rule": f"Host(`{ORIGIN_HOST}`) && PathPrefix(`/hmdemo`)"})
    r = report()
    own = r[("demo." + ZONE, "hmdemo")]
    assert own["dns_ok"] and own["ingress_ok"] and own["router_ok"] and own["routers"] is None
    hmc = r[(ORIGIN_HOST, "hmc")]
    assert (hmc["dns_ok"], hmc["ingress_ok"], hmc["router_ok"]) == (True, True, True)
    assert hmc["routers"] == ["hmc@file"] and hmc["tunnel_id"] == "tunO"
    m = r[(ORIGIN_HOST, "hmdemo")]
    assert m["router_ok"] and m["routers"] == ["hmc-agent-hmdemo@file"] and m["path"] == "/hmdemo/"
    assert all(not h["problems"] for h in r.values())
    routers[-1]["status"] = "disabled"            # Traefik dropped it: a duplicate name, say
    m = report()[(ORIGIN_HOST, "hmdemo")]
    assert not m["router_ok"] and "no enabled Traefik router" in m["problems"][0]


def test_hosts_names_the_two_breaks_found_on_2026_10_03(host, cf, monkeypatch):
    """hmart's CNAME on a deleted tunnel, hmward's pointing at the apex."""
    _origin(cf, monkeypatch)
    assert state(edge.publish("hmdemo", "demo." + ZONE, "op"))["state"] == "ok"
    (tid,) = [t for t in cf.tunnels if t != "tunO"]
    del cf.tunnels[tid]
    h = report()[("demo." + ZONE, "hmdemo")]
    assert not h["dns_ok"] and not h["ingress_ok"]
    assert any("gone" in p for p in h["problems"])
    (rid,) = [k for k, v in cf.dns.items() if v["name"] == ORIGIN_HOST]
    cf.dns[rid] = {"type": "CNAME", "name": ORIGIN_HOST, "content": ZONE, "proxied": True}
    h = report()[(ORIGIN_HOST, "hmc")]
    assert not h["dns_ok"] and not h["ingress_ok"]
    assert h["problems"][0].startswith("no CNAME to a tunnel (records: CNAME example.test")


def test_hosts_router_check_needs_traefik_and_ingress_must_name_the_host(host, cf, monkeypatch):
    _origin(cf, monkeypatch, routers=[])
    monkeypatch.setattr(edge, "_routers", lambda: None)
    cf.ingress["tunO"] = [{"service": "http_status:404"}]
    h = report()[(ORIGIN_HOST, "hmc")]
    assert h["dns_ok"] and not h["ingress_ok"] and not h["router_ok"]
    assert "tunnel ingress does not name the host" in h["problems"]
    assert any("Traefik API not reachable" in p for p in h["problems"])


def test_hosts_api_wants_a_read_token_and_a_cloudflare_token(admin, host, cf, monkeypatch):
    from test_ops_api import H, make
    _origin(cf, monkeypatch)
    admin.cookies.clear()
    assert admin.get("/_hmc/api/ops/edge/hosts").status_code == 401
    tok = make("edge", "apps.read")
    r = admin.get("/_hmc/api/ops/edge/hosts", headers=H(tok))
    assert r.status_code == 200
    assert all(h["dns_ok"] and h["ingress_ok"] and h["router_ok"] for h in r.json())
    monkeypatch.setattr(cloudflare, "token", lambda: None)
    r = admin.get("/_hmc/api/ops/edge/hosts", headers=H(tok))
    assert r.status_code == 503 and "Cloudflare" in r.json()["error"]
