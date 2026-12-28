"""app/hosttunnel.py: HMC's own name through a tunnel, against test_edge's fake Cloudflare API."""
import pytest

from app import edge, hosttunnel
from test_edge import CF, TOKEN, ZONE

HOST = "hmc.home." + ZONE
MINE = "hmc-install-" + HOST


class Api(CF):
    def __call__(self, token, method, path, body=None):
        if path == "/user/tokens/verify":
            return 200, {"result": {"status": "active"}}
        if path.startswith("/zones?"):
            hit = path.endswith("name=" + ZONE)
            return 200, {"result": [{"id": "zid", "account": {"id": "acc"}}] if hit else []}
        if path.endswith("dns_records?per_page=1"):
            return 200, {"result": []}
        return super().__call__(token, method, path, body)


@pytest.fixture
def cf(monkeypatch):
    api = Api()
    monkeypatch.setattr(edge, "_api", api)
    monkeypatch.setattr(edge, "_sleep", lambda s: None)
    return api


def test_ensure_twice_makes_one_tunnel_and_one_record(cf):
    tid, connector = hosttunnel.ensure("t", HOST)
    assert connector == TOKEN and cf.tunnels == {tid: MINE}
    assert cf.ingress[tid][0]["service"] == "https://localhost:443"
    assert cf.ingress[tid][1] == {"service": "http_status:404"}
    (rec,) = cf.dns.values()
    assert rec["name"] == HOST and rec["content"] == tid + ".cfargotunnel.com" and rec["proxied"]
    assert hosttunnel.ensure("t", HOST, tid) == (tid, TOKEN)
    assert len(cf.tunnels) == len(cf.dns) == 1
    hosttunnel.remove("t", HOST)
    assert not cf.tunnels and not cf.dns


def test_a_name_in_use_is_refused_and_nothing_is_made(cf):
    cf.tunnels["live"] = "hmc"                       # somebody's own tunnel serves the name
    cf.dns["r1"] = {"type": "CNAME", "name": HOST, "content": "live.cfargotunnel.com"}
    with pytest.raises(edge.Step, match="already has a DNS record"):
        hosttunnel.ensure("t", HOST)
    assert cf.tunnels == {"live": "hmc"} and not cf.ingress and len(cf.dns) == 1


def test_a_tunnel_another_machine_runs_is_refused(cf):
    cf.tunnels["other"] = MINE
    with pytest.raises(edge.Step, match="another machine"):
        hosttunnel.ensure("t", HOST)
    cf.status = "down"                               # a reinstalled host takes its tunnel back
    assert hosttunnel.ensure("t", HOST)[0] == "other"


def test_the_token_stays_out_of_every_message(cf, monkeypatch, capsys):
    monkeypatch.setenv("HMC_CF_TOKEN", "secret-api-token")
    assert hosttunnel.main(["check", HOST]) == 0
    assert hosttunnel.main(["check", "hmc.elsewhere.test"]) == 1
    out = capsys.readouterr()
    assert "Zone: Zone Read" in out.err and "secret-api-token" not in out.out + out.err
