"""HMC's side of its own update (S8 Part D, app/selfupdate.py): the fold, the request, and the
outcome the next HMC reads back."""
from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import agent, attention, config, db, selfupdate
from conftest import ADMIN, section

STATUS = {"image": "ghcr.io/labmk/hmc@sha256:" + "a" * 64, "repo": "ghcr.io/labmk/hmc",
          "agent_version": "1.22.0", "update": None, "tags": ["v9990", "v1300", "latest", "v0100"],
          "tags_error": None}


class FakeAgent:
    def __init__(self, status=STATUS, refuse=None):
        self.status, self.refuse, self.calls = status, refuse, []

    def __call__(self, who, verb, app=None, **kw):
        self.calls.append((who, verb, kw))
        if self.refuse:
            raise agent.Error(self.refuse)
        if verb == "hmc_status":
            return self.status
        if verb == "hmc_update":
            return {"state": "started"}
        return {"policy": {}, "passphrase_set": True}


def test_only_newer_release_tags_are_offered(monkeypatch):
    monkeypatch.setattr(config, "VERSION", "1.22.0")
    assert selfupdate.newer(["v9990", "v1300", "latest", "v1220", "v0100", "v1221"]) == ["v9990", "v1300", "v1221"]


def test_the_fold_offers_newer_tags_and_the_update_asks_the_agent(admin, monkeypatch):
    a = FakeAgent()
    monkeypatch.setattr(agent, "call", a)
    page = section(admin, "system")
    assert "<h1>Version and updates</h1>" in page and '<option value="v9990">' in page and '<option value="v0100">' not in page
    r = admin.post("/_hmc/admin/hmc/update", data={"tag": "v9990"})
    assert r.status_code == 200 and "Update to v9990 started" in r.text
    assert (ADMIN, "hmc_update", {"tag": "v9990", "by": ADMIN}) in a.calls


def test_an_older_or_odd_tag_is_refused_before_the_agent(admin, monkeypatch):
    a = FakeAgent()
    monkeypatch.setattr(agent, "call", a)
    for tag in ("v0100", "latest", "", "v" + config.VERSION.replace(".", "")):
        assert admin.post("/_hmc/admin/hmc/update", data={"tag": tag}).status_code == 400
    assert not [c for c in a.calls if c[1] == "hmc_update"]


def test_an_agent_refusal_is_shown(admin, monkeypatch):
    monkeypatch.setattr(agent, "call", FakeAgent(refuse="an update of HMC is already running"))
    r = admin.post("/_hmc/admin/hmc/update", data={"tag": "v9990"})
    assert r.status_code == 400 and "already running" in r.text


def test_no_installer_layout_says_why(admin, monkeypatch):
    monkeypatch.setattr(agent, "call", FakeAgent(refuse="no hmc.yaml: this HMC was not installed by hmc-install"))
    page = section(admin, "system")
    assert "No update from here" in page and "not installed by hmc-install" in page


def test_the_outcome_is_recorded_once_and_a_red_one_alarms_and_stays_red(admin, monkeypatch):
    sent = []
    monkeypatch.setattr(selfupdate.ops, "alarm", sent.append)
    red = {"state": "rolled_back", "to": "ghcr.io/labmk/hmc:v9990", "detail": "1.99.0 not healthy",
           "updated": 100}
    monkeypatch.setattr(agent, "call", FakeAgent(status={**STATUS, "update": red}))
    selfupdate.check_at_start(tries=1, pause=0)
    selfupdate.check_at_start(tries=1, pause=0)          # a second start: nothing new
    con = db.connect()
    try:
        assert len(sent) == 1 and "rolled back" in sent[0]
        assert con.execute("SELECT COUNT(*) FROM audit WHERE action='hmc-update-rolled-back'").fetchone()[0] == 1
        item = {i["key"]: i for i in attention.items(con)}["update:hmc"]
        assert item["severity"] == "red" and "v9990" in item["text"]
        assert selfupdate.record(con, {**red, "state": "ok", "updated": 200})
        assert "update:hmc" not in {i["key"] for i in attention.items(con)}
        assert len(sent) == 1                            # green does not alarm
    finally:
        con.close()


def test_a_running_update_is_not_recorded(admin):
    con = db.connect()
    try:
        assert not selfupdate.record(con, {"state": "restarting", "updated": 1})
        assert not selfupdate.record(con, None)
    finally:
        con.close()


def test_start_check_waits_for_an_update_still_under_way(admin, monkeypatch):
    """The new HMC answers before the agent has judged it: the first look sees `started`."""
    seen = []

    def call(*a, **k):
        seen.append(1)
        return {"update": {"state": "started" if len(seen) < 3 else "ok", "to": "x:v9990", "updated": len(seen)}}
    monkeypatch.setattr(agent, "call", call)
    selfupdate.check_at_start(tries=5, pause=0)
    con = db.connect()
    try:
        assert len(seen) == 3 and selfupdate.last(con)["state"] == "ok"
    finally:
        con.close()


def test_start_check_gives_up_quietly_without_an_agent(admin, monkeypatch):
    def gone(*a, **k):
        raise agent.Unreachable("no socket")
    monkeypatch.setattr(agent, "call", gone)
    selfupdate.check_at_start(tries=2, pause=0)
    con = db.connect()
    try:
        assert selfupdate.last(con) is None
    finally:
        con.close()


def test_the_page_answering_the_update_says_it_answers_a_post(admin, monkeypatch):
    """The update banner's Reload sat at /_hmc/admin/hmc/update, a POST-only route, and
    got {"detail":"Method Not Allowed"}. A POST-rendered page carries hmc-posted, which
    hmc.js uses to put the form's page back in the address bar; a GET page does not."""
    monkeypatch.setattr(agent, "call", FakeAgent(refuse="an update of HMC is already running"))
    assert 'name="hmc-posted"' in admin.post("/_hmc/admin/hmc/update", data={"tag": "v9990"}).text
    assert 'name="hmc-posted"' not in section(admin, "system")
    assert admin.get("/_hmc/admin/hmc/update").status_code == 405
