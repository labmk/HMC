"""The updates module (docs/architecture.md): hmrelwatch's decisions, from registry tags."""
import pytest

from app import agent, apitokens, attention, catalogue, db, menu, modules, ops, pages, settings, updates
from conftest import ADMIN, login, setup_admin, section

T0 = 1_800_000_000.0
REAL_ENTRY = catalogue.entry_of


@pytest.mark.parametrize("running,tags,decision,newest,why", [
    ("v0.43.0", ["v0.43.0", "v0.42.1"], "current", None, "nothing newer"),
    ("v0.43.0", ["v0.43.1", "v0.43.0"], "update", "v0.43.1", "patch within major 0"),
    ("v0.43.0", ["v0.44.1", "v0.44.0"], "hold", "v0.44.1", "0.x minor 43 to 44"),
    ("v3.15.0", ["v3.16.1", "v3.16.1-rc.0", "v3.17.0-beta.1"], "update", "v3.16.1", "minor within major 3"),
    ("13.2.3", ["13.2.4", "14.0.0-beta1"], "update", "13.2.4", "patch within major 13"),
    ("13.2.3", ["14.0.0", "13.2.4"], "hold", "14.0.0", "major 13 to 14"),
    ("11", ["13", "12", "11"], "floating", "13", "never reaches 13"),
    ("11", ["11"], "floating", None, "nothing newer listed"),
    ("latest", ["v1.0.0"], "floating", None, "names no version"),
    # our own vNNNN is VERSION x.yy.z: v2321 -> v2350 is a minor, v2350 -> v3000 a technology change
    ("v2321", ["v2350", "latest"], "update", "v2350", "minor within major 2"),
    ("v2350", ["v3000"], "hold", "v3000", "major 2 to 3"),
])
def test_a_decision_from_the_tags(running, tags, decision, newest, why):
    got = updates.decide(running, tags)
    assert (got["decision"], got["newest"]) == (decision, newest)
    assert got["decision"] in updates.DECISIONS
    if why:
        assert why in got["reason"]


def test_an_entry_that_takes_the_latest_holds_no_step():
    for running, new in (("v0.46.0", "v0.47.1"), ("v0.47.1", "v1.0.0")):
        assert updates.decide(running, [new])["decision"] == "hold"
        got = updates.decide(running, [new], latest=True)
        assert (got["decision"], got["newest"]) == ("update", new)
    assert updates.decide("v0.46.0", [], "registry: 429", latest=True)["decision"] == "hold"


def test_a_failed_listing_is_never_current():
    assert updates.decide("v0.43.0", [], "registry: 429")["decision"] == "hold"
    assert updates.decide("11", [], "registry: 429")["decision"] == "floating"
    assert "registry: 429" in updates.decide("v0.43.0", [], "registry: 429")["reason"]


def standing(monkeypatch, on):
    """zerobyte's entry with or without `latest`."""
    doc, a = REAL_ENTRY("bckp")
    monkeypatch.setattr(catalogue, "entry_of",
                        lambda app: (doc, a | {"latest": on}) if app == "bckp" else REAL_ENTRY(app))


@pytest.fixture
def look(admin, monkeypatch):
    """The tick's look on a stubbed overview: zerobyte (catalogue) and hmeme (ours)."""
    monkeypatch.setattr(attention, "UPDATES", {"at": 0.0, "hmc": [], "apps": {}, "plan": {}})
    def call(who, verb, *a, **k):
        if verb == "hmc_status":
            return {"tags": [], "image": "localhost/hmc:test"}
        raise agent.Unreachable("no host in this test")
    monkeypatch.setattr(agent, "call", call)
    rows = [{"app": "bckp", "owner": "hmc", "tag": "v0.43.0", "image": "ghcr.io/nicotsx/zerobyte:v0.43.0",
             "tags_available": ["v0.44.1", "v0.44.0", "v0.44.1-rc.1"]},
            {"app": "hmeme", "owner": "hmc", "tag": "v1003", "image": "forge.example/x/hmedia:v1003",
             "tags_available": ["v1005"]},
            {"app": "grafana", "owner": "hmc", "tag": "13.2.3", "image": "docker.io/grafana/grafana:13.2.3",
             "tags_available": []},
            {"app": "hand", "owner": "hand", "tag": None, "tags_available": []}]
    monkeypatch.setattr(ops, "overview", lambda con, who, **k: rows)
    standing(monkeypatch, False)        # an entry without it, whatever zerobyte's own says

    def run():
        con = db.connect()
        try:
            attention.refresh_updates(con, now=T0)
            return {i["key"]: i for i in attention.items(con)}
        finally:
            con.close()
    return rows, run


def test_the_look_keeps_a_row_per_app_and_raises_a_third_party_release(look):
    rows, run = look
    found = run()
    plan = attention.UPDATES["plan"]
    assert set(plan) == {"bckp", "hmeme", "grafana"}       # a hand app is not HMC's to update
    assert plan["bckp"]["decision"] == "hold" and plan["bckp"]["newest"] == "v0.44.1"
    assert plan["grafana"]["decision"] == "current"
    item = found["newer:bckp@v0.44.1"]
    assert item["text"].startswith("bckp v0.43.0 to v0.44.1.") and "0.x minor may break" in item["text"]
    facts = {f["label"]: f["value"] for f in item["facts"]}
    assert facts["Breaking changes"].startswith("0.x release 0.43 to 0.44") and "Decision" not in facts
    # a catalogue image has no HMC label: image only, never "image and latest manifest"
    assert item["update"]["action"] == "/_hmc/ops/bckp/update"
    assert found["newer:hmeme@v1005"]["update"]["action"] == "/_hmc/ops/hmeme/refresh"


def test_an_entry_with_latest_reaches_the_plan_as_an_update(look, monkeypatch):
    standing(monkeypatch, True)
    look[1]()
    assert attention.UPDATES["plan"]["bckp"]["decision"] == "update"


def test_a_failed_listing_keeps_the_apps_previous_row_marked_stale(look):
    rows, run = look
    run()
    rows[0] |= {"tags_available": [], "tags_error": "registry: 429"}
    rows[2] |= {"tags_error": "registry: 429"}          # no previous newer: held, never current
    found = run()
    plan = attention.UPDATES["plan"]
    assert plan["bckp"]["newest"] == "v0.44.1" and plan["bckp"]["stale"] == "registry: 429"
    assert "newer:bckp@v0.44.1" in found
    assert plan["grafana"]["decision"] == "current" and plan["grafana"]["stale"] == "registry: 429"
    assert "Stale: this look's listing failed (registry: 429)." in pages.release_text(plan["bckp"])


def test_off_stops_the_app_watch_and_keeps_hmcs_own(look, monkeypatch):
    from app import selfupdate
    rows, run = look
    cur = selfupdate.current_tag()
    up = "v" + str(int(cur[1:]) + 1).zfill(4)
    monkeypatch.setattr(agent, "call", lambda who, verb, *a, **k: {"tags": [up]} if verb == "hmc_status" else {})
    run()
    con = db.connect()
    try:
        modules.save(con, ADMIN, "backup,monitoring")
        con.commit()
        keys = {i["key"] for i in attention.items(con)}
        assert f"newer:hmc@{up}" in keys and not any(k.startswith("newer:bckp") for k in keys)
        attention.refresh_updates(con, now=T0)
        assert attention.UPDATES["plan"] == {} and attention.UPDATES["apps"] == {}
        modules.save(con, ADMIN, "backup,monitoring,updates")
        assert attention.UPDATES["at"] == 0.0       # turned on: the next tick looks
    finally:
        con.close()


def test_system_lists_the_decisions_and_the_deployment_fold_says_its_own(look, admin):
    rows, run = look
    run()
    page = section(admin, "system")
    fold = admin.get("/_hmc/system/updates").text
    assert "2 newer" in page
    assert fold.index("bckp") < fold.index("grafana")            # hold and update before current
    assert "hold: v0.44.1 is listed, running v0.43.0." in fold and "0.x minor 43 to 44" in fold
    line = pages.release_line(attention.UPDATES["plan"]["bckp"])
    assert "Release watch, hold: v0.44.1 is listed" in line
    assert "Release watch" in pages.deployment_fold("bckp", {"manifest": {"image": "x:v0.43.0"}, "pending": None,
                                                              "baseline": None, "baseline_from": None, "diff": []},
                                                    "", False, release=attention.UPDATES["plan"]["bckp"])
    con = db.connect()
    try:
        modules.save(con, ADMIN, "backup")
        con.commit()
    finally:
        con.close()
    assert 'id="updates"' not in section(admin, "system")


def test_the_apis_give_the_rows(look, admin):
    rows, run = look
    run()
    con = db.connect()
    try:
        tok = apitokens.create(con, ADMIN, "hmctl", ["apps.read"])
        con.commit()
    finally:
        con.close()
    r = admin.get("/_hmc/api/ops/updates", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200 and r.json()["looked"] == int(T0)
    got = {a["app"]: a for a in r.json()["apps"]}
    assert got["bckp"] == {"app": "bckp", "running": "v0.43.0", "newest": "v0.44.1", "decision": "hold",
                           "reason": "0.x minor 43 to 44: a 0.x release may break, read its notes", "stale": None}
    items = admin.get("/_hmc/api/system/updates").json()["items"]
    assert {i["id"] for i in items} == {"bckp", "hmeme", "grafana"}
    assert "system/updates" in {c["id"] for c in menu._system(modules.on())["children"]}
    con = db.connect()
    try:
        modules.save(con, ADMIN, "backup")
        con.commit()
    finally:
        con.close()
    assert admin.get("/_hmc/api/ops/updates", headers={"Authorization": f"Bearer {tok}"}).status_code == 409
    assert "system/updates" not in {c["id"] for c in menu._system(modules.on())["children"]}


@pytest.mark.parametrize("running,newest", [
    ("8.0.40", "8.0.41"),       # 8.3 would read as a minor and install by itself
    ("6.0.9", "8.0.41"),
    ("9.0.9", "9.0.10"),        # taken above the line by the operator: its own releases
])
def test_a_line_caps_the_offered_update(running, newest):
    tags = ["9.0.10", "9.0.9", "8.3.18", "8.0.41", "8.0.40", "6.0.9"]
    assert updates.decide(running, updates.supported(running, tags, "8.0"))["newest"] == newest
    assert updates.supported(running, tags, None) == tags


def test_the_install_page_preselects_inside_the_line(monkeypatch):
    from app import catalogue
    monkeypatch.setattr(catalogue, "listed_tags", lambda who, image: ["9.0.9", "8.3.18", "8.0.41", "8.0.40"])
    db_, ui = catalogue.versions("unifi", ADMIN)
    assert db_["default"] == "8.0.41" and "9.0.9" in db_["tags"]
    assert ui["default"] == "9.0.9"       # no line: the newest listed
    monkeypatch.setattr(catalogue, "listed_tags", lambda who, image: ["9.0.9", "8.3.18"])
    assert catalogue.versions("unifi", ADMIN)[0]["default"] == catalogue.versions("unifi", ADMIN)[0]["pinned"]


def test_a_catalogue_apps_failed_listing_reaches_the_row(monkeypatch, admin):
    from app import catalogue

    def fail(who, image):
        raise agent.Error("registry: 429")
    monkeypatch.setattr(catalogue, "listed_tags", fail)
    con = db.connect()
    try:
        monkeypatch.setattr(ops, "settings", lambda con, app: {"manifest": {"image": "ghcr.io/nicotsx/zerobyte:v0.43.0"}})
        errors = []
        assert "v0.43.0" in ops.tags(con, "bckp", "hmc", errors=errors)    # Redeploy still offers the pin
        assert errors == ["registry: 429"]
    finally:
        con.close()
