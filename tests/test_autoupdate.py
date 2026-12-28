"""Automatic updates (autoupdate.py, docs/architecture.md): opt-out per app and HMC, the
window, rollback of a failed one, and a notice for every outcome."""
import time

import pytest

from app import agent, attention, autoupdate, db, menu, modules, ops, selfupdate, settings
from conftest import ADMIN, section

PLAN = {"hmeme": {"tag": "v1003", "newest": "v1005", "decision": "update", "how": "refresh", "stale": None, "reason": "minor within major 1"},
        "bckp": {"tag": "v0.43.0", "newest": "v0.44.1", "decision": "hold", "how": "update", "stale": None, "reason": "0.x minor"},
        "grafana": {"tag": "13.2.3", "newest": "13.2.4", "decision": "update", "how": "update", "stale": None, "reason": "patch"}}


@pytest.fixture
def deployed(admin, monkeypatch):
    """Three apps HMC holds a manifest for, the updates module on, the alarm recorded."""
    con = db.connect()
    try:
        for app, image in (("hmeme", "forge.example/x/hmedia:v1003"), ("bckp", "ghcr.io/z/zerobyte:v0.43.0"),
                           ("grafana", "docker.io/grafana/grafana:13.2.3")):
            ops.save_settings(con, app, manifest={"name": app, "image": image})
        modules.save(con, ADMIN, "backup,monitoring,updates")
        con.commit()
    finally:
        con.close()
    monkeypatch.setattr(attention, "UPDATES", {"at": 1.0, "hmc": [], "apps": {}, "plan": dict(PLAN)})
    sent = []
    monkeypatch.setattr(ops, "alarm", sent.append)
    return sent


def _con():
    return db.connect()


def test_only_a_minor_or_patch_goes_and_an_opted_out_app_stays(deployed):
    con = _con()
    try:
        assert autoupdate.due(con, PLAN) == [("grafana", "13.2.4", "update"), ("hmeme", "v1005", "refresh")]
        autoupdate.save(con, ADMIN, {"grafana": False})
        assert autoupdate.due(con, PLAN) == [("hmeme", "v1005", "refresh")]
        assert autoupdate.values(con) == {"window": "03:00-05:00", "hmc": True, "bckp": True,
                                          "grafana": False, "hmeme": True}
        autoupdate._keep_tried(con, "hmeme", "v1005")              # failed once: not again
        assert autoupdate.due(con, PLAN) == []
        assert autoupdate.due(con, {**PLAN, "hmeme": {**PLAN["hmeme"], "newest": "v1006"}})[0][1] == "v1006"
    finally:
        con.close()


def test_a_finished_update_is_not_taken_again_before_the_next_look(deployed):
    con = _con()
    try:
        ops.save_settings(con, "grafana", manifest={"name": "grafana", "image": "docker.io/grafana/grafana:13.2.4"})
        assert [a for a, _, _ in autoupdate.due(con, PLAN)] == ["hmeme"]
    finally:
        con.close()


def test_an_update_by_hand_is_not_undone_from_an_older_look(deployed):
    """The look saw 13.2.4; a person then took 13.2.5. The older one is not put back."""
    con = _con()
    try:
        ops.save_settings(con, "grafana", manifest={"name": "grafana", "image": "docker.io/grafana/grafana:13.2.5"})
        assert [a for a, _, _ in autoupdate.due(con, PLAN)] == ["hmeme"]
    finally:
        con.close()


def test_save_refuses_an_unknown_app_and_a_bad_window(deployed):
    con = _con()
    try:
        with pytest.raises(ValueError):
            autoupdate.save(con, ADMIN, {"nosuch": False})
        with pytest.raises(ValueError):
            autoupdate.save(con, ADMIN, {"window": "03:00"})
        with pytest.raises(ValueError):
            autoupdate.save(con, ADMIN, {"window": ""})
        autoupdate.save(con, ADMIN, {"window": "22:30-01:00", "hmc": False})
        assert settings.get("updates.window", con) == "22:30-01:00" and autoupdate.off(con) == {"hmc"}
    finally:
        con.close()


def _states(monkeypatch, update_state: str, rollback_state: str = "ok"):
    calls = []

    def fake_update(app, tag, who, issue, *a, op=None, **k):
        calls.append(("update", app, tag, who))
        ops._set(op, update_state, f"{update_state} detail")
        return op

    def fake_rollback(app, who, op=None, note=""):
        calls.append(("rollback", app, note))
        ops._set(op, rollback_state, note)
        return op
    monkeypatch.setattr(ops, "update", fake_update)
    monkeypatch.setattr(ops, "refresh", lambda app, tag, who, issue, jwks, choices, op=None: fake_update(app, tag, who, issue, op=op))
    monkeypatch.setattr(ops, "rollback", fake_rollback)
    return calls


def test_a_green_update_is_told_and_forgets_an_old_failure(deployed, monkeypatch):
    calls = _states(monkeypatch, "ok")
    con = _con()
    try:
        autoupdate._keep_tried(con, "grafana", "13.2.3")
        con.commit()
    finally:
        con.close()
    autoupdate.run([("grafana", "13.2.4", "update")], None, lambda h: "tok", lambda: {})
    assert calls == [("update", "grafana", "13.2.4", "auto-update")]
    assert deployed == ["HMC: grafana updated on its own, 13.2.3 to 13.2.4."]
    con = _con()
    try:
        assert autoupdate.tried(con) == {}
    finally:
        con.close()


def test_an_unhealthy_update_is_rolled_back_and_not_tried_again(deployed, monkeypatch):
    calls = _states(monkeypatch, "unhealthy")
    autoupdate.run([("hmeme", "v1005", "refresh")], None, lambda h: "tok", lambda: {})
    assert [c[0] for c in calls] == ["update", "rollback"]
    assert "automatic update to v1005 unhealthy" in calls[1][2]
    assert deployed[0].startswith("HMC: hmeme's automatic update v1003 to v1005 rolled back:")
    con = _con()
    try:
        assert autoupdate.tried(con) == {"hmeme": "v1005"}
        assert ops.running() == []                       # both claims released
    finally:
        con.close()


def test_a_rollback_that_fails_says_so(deployed, monkeypatch):
    _states(monkeypatch, "unhealthy", rollback_state="failed")
    autoupdate.run([("hmeme", "v1005", "refresh")], None, lambda h: "tok", lambda: {})
    assert "v1003 to v1005 failed:" in deployed[0]


def test_a_start_failure_is_ops_own_rollback_and_is_told(deployed, monkeypatch):
    calls = _states(monkeypatch, "rolled_back")
    autoupdate.run([("grafana", "13.2.4", "update")], None, lambda h: "tok", lambda: {})
    assert [c[0] for c in calls] == ["update"] and "rolled back" in deployed[0]


def test_hmc_goes_last_and_only_when_nothing_runs(deployed, monkeypatch):
    seen = []
    monkeypatch.setattr(agent, "call", lambda who, verb, *a, **k: seen.append((who, verb, k)) or {})
    autoupdate.run([], "v9990", lambda h: "tok", lambda: {})
    assert seen == [("auto-update", "hmc_update", {"tag": "v9990", "by": "auto-update"})]
    ops._claim("grafana")
    try:
        seen.clear()
        autoupdate.run([], "v9990", lambda h: "tok", lambda: {})
        assert seen == []
    finally:
        ops._release("grafana")


def test_hmcs_own_tag_follows_the_same_rule(deployed, monkeypatch):
    monkeypatch.setattr(selfupdate, "current_tag", lambda: "v4120")
    minor, major = "v4130", "v5000"
    attention.UPDATES.update(hmc=[minor], hmc_read=True)
    con = _con()
    try:
        assert autoupdate.hmc_due(con) == minor
        attention.UPDATES["hmc"] = [major, minor]
        assert autoupdate.hmc_due(con) is None                  # a major listed waits for a person
        attention.UPDATES["hmc"] = [minor]
        autoupdate.save(con, ADMIN, {"hmc": False})
        assert autoupdate.hmc_due(con) is None
    finally:
        con.close()


def test_the_tick_runs_only_inside_the_window_with_the_module_on(deployed, monkeypatch):
    started = []
    monkeypatch.setattr(autoupdate, "run", lambda items, hmc_tag, issue, jwks, names=None, products=None: started.append(items))
    t = time.localtime()
    inside = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 3, 30, 0, 0, 0, -1))
    outside = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 12, 0, 0, 0, 0, -1))
    assert autoupdate.tick(None, None, now=outside, background=False) == []
    got = autoupdate.tick(None, None, now=inside, background=False)
    assert [a for a, _, _ in got] == ["grafana", "hmeme"] and len(started) == 1
    con = _con()
    try:
        modules.save(con, ADMIN, "backup")
        con.commit()
    finally:
        con.close()
    assert autoupdate.tick(None, None, now=inside, background=False) == []


def test_a_green_automatic_hmc_update_is_told_by_the_next_hmc(deployed):
    con = _con()
    try:
        assert selfupdate.record(con, {"state": "ok", "from": "x/hmc:v4090", "to": "v4091",
                                       "by": "auto-update", "updated": 5})
        assert selfupdate.record(con, {"state": "ok", "from": "x/hmc:v4091", "to": "v4092",
                                       "by": ADMIN, "updated": 6})
    finally:
        con.close()
    assert deployed == ["HMC: updated on its own, v4090 to v4091."]


def test_the_web_form_the_api_and_the_menu(deployed, admin):
    page = section(admin, "system")
    fold = page[page.index('id="updates"'):]
    assert 'action="/_hmc/system/updates/auto"' in fold and 'name="auto_hmc" value="1" checked' in fold
    r = admin.post("/_hmc/system/updates/auto", data={"window": "02:00-04:00", "auto_hmc": "1", "auto_hmeme": "1"},
                   follow_redirects=False)
    assert r.status_code == 303
    assert admin.get("/_hmc/api/system/updates/auto").json() == {
        "window": "02:00-04:00", "hmc": True, "bckp": False, "grafana": False, "hmeme": True}
    assert admin.post("/_hmc/system/updates/auto", data={"window": "nope"}).status_code == 400
    r = admin.put("/_hmc/api/system/updates/auto", json={"bckp": True, "hmc": False})
    assert r.status_code == 200 and r.json()["bckp"] is True and r.json()["hmc"] is False
    assert admin.put("/_hmc/api/system/updates/auto", json={"bckp": "yes"}).status_code == 400
    con = _con()
    try:
        node = {c["id"]: c for c in menu._system(modules.on(con), autoupdate.apps(con))["children"]}["system/updates-auto"]
    finally:
        con.close()
    assert [f["key"] for f in node["form"]] == ["window", "hmc", "hmeme", "bckp", "grafana"]
    assert [f["key"] for f in node["form"] if "help" in f] == ["window", "bckp"]   # the line before other makers' apps
    fold = section(admin, "system")
    fold = fold[fold.index('id="updates"'):]
    assert fold.index("auto_hmeme") < fold.index("Other apps") < fold.index("auto_bckp") < fold.index("auto_grafana")
    assert node["read"] == node["submit"]["path"] == "system/updates/auto"


def test_a_products_instances_go_canary_first_and_a_failure_holds_the_rest(deployed, monkeypatch):
    """HMC#670: the product's own name goes first; once it fails, its other instances wait."""
    con = _con()
    try:
        ops.save_settings(con, "hmemeanna", manifest={"name": "hmemeanna", "image": "forge.example/x/hmedia:v1003"})
        con.commit()
    finally:
        con.close()
    calls = []

    def fake(app, tag, who, issue, *a, op=None, **k):
        calls.append(app)
        ops._set(op, "failed" if app == "hmeme" else "ok", "detail")
        return op
    monkeypatch.setattr(ops, "update", fake)
    monkeypatch.setattr(ops, "refresh", lambda app, tag, who, issue, jwks, choices, op=None: fake(app, tag, who, issue, op=op))
    items = [("hmemeanna", "v1005", "refresh"), ("grafana", "13.2.4", "update"), ("hmeme", "v1005", "refresh")]
    autoupdate.run(items, None, lambda h: "tok", lambda: {},
                   products={"hmeme": "hmeme", "hmemeanna": "hmeme", "grafana": "grafana"})
    assert calls == ["grafana", "hmeme"]
    assert any("hmemeanna not updated to v1005" in m for m in deployed)


def test_every_instance_stops_at_the_first_that_fails(admin, monkeypatch):
    """The update fold's "every instance": one after another, the rest kept at a failure."""
    sent, calls = [], []
    monkeypatch.setattr(ops, "alarm", sent.append)

    def fake(app, tag, who, issue, *a, op=None, **k):
        calls.append(app)
        ops._set(op, "unhealthy" if app == "hmtreeb" else "ok", "detail")
        return op
    monkeypatch.setattr(ops, "update", fake)
    done = ops.every(["hmtree", "hmtreeb", "hmtreec"], "v1100", "update", ADMIN, lambda h: "tok")
    assert calls == ["hmtree", "hmtreeb"] and done == [("hmtree", "ok"), ("hmtreeb", "unhealthy")]
    assert sent == ["HMC: every instance to v1100 stopped at hmtreeb (unhealthy); not updated: hmtreec"]
    assert ops.running() == []


def test_the_update_fold_offers_every_instance_only_with_others():
    from app import pages
    one = pages._update("/_hmc/ops/hmtree", "forge.example/x/hmtree:v1000", ["v1100"], "", False)
    two = pages._update("/_hmc/ops/hmtree", "forge.example/x/hmtree:v1000", ["v1100"], "", False,
                        others=("hmtreeanna",))
    assert 'name="every"' not in one and 'name="every" value="1"' in two and "hmtreeanna" in two
