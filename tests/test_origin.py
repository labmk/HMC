"""The origin's certificate (HMC#454, docs/architecture.md): the hourly check, attention
before expiry, automatic and button renewal, the System fold and the API. The agent is a stub;
its side is tests/test_agent_origin.py."""
import time

import pytest

from app import agent, attention, config, db, origin, settings

HOST = "hmc.example.org"
DAY = 86400


def status(left_days, managed=True, public=False, current=True):
    c = {"subject": f"commonName={HOST}", "issuer": f"commonName={HOST}" if managed else "commonName=R11",
         "self_signed": managed, "names": [HOST], "not_after": int(time.time() + left_days * DAY), "sha256": "ab"}
    return {"host": HOST, "managed": managed, "own": c if managed else None, "error": "",
            "served": {**c, "public": public, "own": managed}, "trust": {"present": managed, "current": current}}


class Agent:
    def __init__(self, st):
        self.st, self.calls = st, []

    def __call__(self, who, verb, app=None, **kw):
        self.calls.append((who, verb, kw))
        if verb == "origin.status":
            return self.st
        if verb == "origin.renew":
            if not self.st["managed"]:
                raise agent.Error("origin.crt is not self-signed: its issuer renews it")
            self.st = status(825)
            return {"renewed": True, "not_after": self.st["own"]["not_after"], "served": True}
        raise agent.Unreachable("no agent in tests")

    def verbs(self):
        return [c[1] for c in self.calls]


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(origin, "STATE", {"at": 0.0, "data": None, "error": "", "renewed": None})
    monkeypatch.setattr(config, "ORIGIN", f"https://{HOST}")
    monkeypatch.delenv("HMC_ORIGIN_AUTO_RENEW", raising=False)


def stub(monkeypatch, st):
    a = Agent(st)
    monkeypatch.setattr(agent, "call", a)
    return a


def items(con):
    return [i for i in origin.attention_items(con) if i["key"].startswith("origin:")]


def test_host_is_a_dns_name_only(monkeypatch):
    assert origin.host() == HOST
    for o in ("http://localhost:8144", "https://10.0.0.5"):
        monkeypatch.setattr(config, "ORIGIN", o)
        assert origin.host() == ""


def test_tick_checks_hourly_and_renews_when_due(admin, monkeypatch):
    a = stub(monkeypatch, status(20))
    now = time.time()
    origin.tick(now)
    assert a.verbs() == ["origin.status", "origin.renew", "origin.status"]
    assert a.calls[1][0] == "system" and a.calls[1][2] == {"host": HOST}
    assert origin.view()["days_left"] > 800 and origin.STATE["renewed"]["by"] == "system"
    origin.tick(now + 600)                          # within the hour: nothing
    assert len(a.calls) == 3
    con = db.connect()
    try:
        assert con.execute("SELECT count(*) FROM audit WHERE action='origin-renew'").fetchone()[0] == 1
    finally:
        con.close()


def test_no_renewal_when_off_public_or_far(admin, monkeypatch):
    for st, env in ((status(20), "off"), (status(20, managed=False, public=True), "on"), (status(31), "on")):
        monkeypatch.setenv("HMC_ORIGIN_AUTO_RENEW", env)
        monkeypatch.setattr(origin, "STATE", {"at": 0.0, "data": None, "error": "", "renewed": None})
        a = stub(monkeypatch, st)
        origin.tick()
        assert a.verbs() == ["origin.status"]


def test_attention_for_public_and_self_signed(admin, monkeypatch):
    con = db.connect()
    try:
        monkeypatch.setenv("HMC_ORIGIN_AUTO_RENEW", "off")
        for st, sev in ((status(40), None), (status(20), "yellow"), (status(5), "red"), (status(-1), "red"),
                        (status(10, managed=False, public=True), "yellow")):
            origin.STATE["data"] = st
            got = items(con)
            assert [i["severity"] for i in got] == ([sev] if sev else []), st
        assert "Its issuer renews it" in got[0]["text"] and got[0]["href"] == "/_hmc/system/certificate"
        origin.STATE["data"] = status(5)
        assert "Renew it on System" in items(con)[0]["text"]
        origin.STATE["data"] = status(400, current=False)
        assert [i["key"] for i in items(con)] == ["origin:trust"]
        assert any(i["key"] == "origin:trust" for i in attention.items(con))     # wired into the light
    finally:
        con.close()


def test_the_fold_and_the_buttons(admin, monkeypatch):
    a = stub(monkeypatch, status(20))
    origin.check()
    r = admin.get("/_hmc/system/certificate")
    assert r.status_code == 200 and 'class="hmc-node"' in r.text and "Renew&nbsp;now" in r.text
    assert "Self-signed by this installation" in r.text and "holds this certificate" in r.text
    r = admin.post("/_hmc/system/certificate", data={"action": "renew"})
    assert r.status_code == 200 and "Traefik serves the new certificate" in r.text
    assert "origin.renew" in a.verbs()
    r = admin.post("/_hmc/system/certificate", data={"action": "nope"})
    assert r.status_code == 400
    r = admin.post("/_hmc/system/certificate/settings", data={"origin.auto_renew": "off"}, follow_redirects=False)
    assert r.status_code == 303 and settings.get("origin.auto_renew") == "off"


def test_public_certificate_has_no_renew(admin, monkeypatch):
    stub(monkeypatch, status(80, managed=False, public=True))
    origin.check()
    r = admin.get("/_hmc/system/certificate")
    assert "Public: browsers and apps trust it." in r.text and "Renew&nbsp;now" not in r.text
    r = admin.post("/_hmc/system/certificate", data={"action": "renew"})
    assert r.status_code == 400 and "not self-signed" in r.text


def test_api(admin, monkeypatch):
    stub(monkeypatch, status(20))
    v = admin.post("/_hmc/api/system/certificate/check", json={}).json()["values"]
    assert v["kind"] == "self-signed" and v["trust"] == "current" and v["renewable"] == "yes" and v["name"] == HOST
    assert admin.get("/_hmc/api/system/certificate").json()["values"]["days_left"] in ("19", "20")
    assert "Renewed" in admin.post("/_hmc/api/system/certificate/renew", json={}).json()["done"]
