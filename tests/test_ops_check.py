"""Check again: an HMC update started during hmtree's refresh restarted
HMC, the sweep marked the refresh failed, and Attention stayed red with no way to clear it but
another update. ops.check runs the closing checks on what is there, and HMC's own update is
refused while an app operation runs."""
from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import agent, attention, db, ops
from conftest import login
from test_ops import GOOD, deployed, host, state, wait_idle  # noqa: F401
from test_ops_api import H, make
from test_selfupdate import FakeAgent


def _health_items():
    con = db.connect()
    try:
        return [i for i in attention.items(con) if i["key"] == "health:hmdemo"]
    finally:
        con.close()


def test_a_passing_check_clears_an_interrupted_op(host):
    deployed(host)
    ops.begin("hmdemo", "refresh", "mikolas")
    ops._release("hmdemo")
    ops.sweep_interrupted()                       # what a restart of HMC does to it
    assert _health_items() and "refresh failed" in _health_items()[0]["status"].lower()
    host.reqs.clear()
    op = ops.check("hmdemo", "mikolas")
    one = state(op)
    assert one["state"] == "ok" and one["kind"] == "check" and one["to_image"] == GOOD
    assert "health 200" in one["detail"]
    assert not _health_items()
    verbs = {q["verb"] for q in host.reqs}
    assert verbs <= {"status", "tags"}, verbs     # it changed nothing; the tag list is read on the side


def test_a_failing_check_says_what_still_fails(host):
    deployed(host)
    host.reqs.clear()
    host.health[GOOD] = 500
    one = state(ops.check("hmdemo", "mikolas"))
    assert one["state"] == "unhealthy" and "health 500" in one["detail"]
    assert _health_items()
    host.boots[GOOD] = False
    one = state(ops.check("hmdemo", "mikolas"))
    assert one["state"] == "failed" and "not running" in one["detail"]
    assert not [q for q in host.reqs if q["verb"] in ("rollback", "restart", "apply")]


def test_an_image_hmc_does_not_hold_is_named(host):
    deployed(host)
    con = db.connect()
    m = ops.settings(con, "hmdemo")["manifest"]
    ops.save_settings(con, "hmdemo", manifest={**m, "image": "localhost/hmdemo:v2"})
    con.close()
    one = state(ops.check("hmdemo", "mikolas"))
    assert one["state"] == "failed" and "HMC holds v2" in one["detail"] and "good" in one["detail"]


def test_the_button_and_the_api(admin, host):
    deployed(host)
    page = admin.get("/_hmc/ops/hmdemo/status", follow_redirects=True).text
    assert 'action="/_hmc/ops/hmdemo/check"' in page and "Check again" in page
    r = admin.post("/_hmc/ops/hmdemo/check", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("m=check-started")
    wait_idle()
    tok = make("hmctl", "apps.restart", "apps.read")
    admin.cookies.clear()
    r = admin.post("/_hmc/api/ops/apps/hmdemo/check", headers=H(tok))
    assert r.status_code == 202
    wait_idle()
    assert state(r.json()["op"])["state"] == "ok"
    assert admin.post("/_hmc/api/ops/apps/hmdemo/check", headers=H(make("ro", "apps.read"))).status_code == 403
    login(admin)


def test_hmc_update_waits_for_a_running_app_operation(admin, monkeypatch):
    from test_person_api import _bearer
    a = FakeAgent()
    monkeypatch.setattr(agent, "call", a)
    ops._claim("hmtree")
    try:
        r = admin.post("/_hmc/admin/hmc/update", data={"tag": "v9990"})
        assert r.status_code == 409 and "running on hmtree" in r.text
        tok = _bearer(admin)
        r = admin.post("/_hmc/api/system/update", headers=H(tok), json={"tag": "v9990"})
        assert r.status_code == 409 and "running on hmtree" in r.json()["error"]
        assert not [c for c in a.calls if c[1] == "hmc_update"]
    finally:
        ops._release("hmtree")
    r = admin.post("/_hmc/api/system/repository", headers=H(tok), json={"repository": "ghcr.io/x/hmc:v1"})
    assert r.status_code == 400
    r = admin.post("/_hmc/api/system/repository", headers=H(tok), json={"repository": "ghcr.io/x/hmc"})
    assert r.status_code == 202 and a.calls[-1][1] == "hmc_update" and "ghcr.io/x/hmc" in str(a.calls[-1])
    login(admin)
    r = admin.post("/_hmc/admin/hmc/repository", data={"repository": "ghcr.io/x/hmc"})
    assert r.status_code == 200 and "ghcr.io/x/hmc" in r.text
    r = admin.post("/_hmc/api/system/update", headers=H(tok), json={"tag": "v9990"})
    assert r.status_code == 202
