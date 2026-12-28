"""System › Host (docs/architecture.md Part A): the ops API under its two
scopes, the web fold's buttons and their typed word, and the native menu nodes. The agent is
the real one on the fake driver (test_ops.Host)."""
import pytest

from app import apitokens, db, menu
from conftest import ADMIN, section
from test_ops import host  # noqa: F401

BASE = "/_hmc/api/ops/host"


def token(*scopes):
    con = db.connect()
    try:
        return {"Authorization": "Bearer " + apitokens.create(con, ADMIN, "chatops-" + "-".join(
            s.split(".")[1] for s in scopes), list(scopes))}
    finally:
        con.close()


@pytest.fixture
def live(admin, host):
    admin.cookies.clear()
    return admin


def test_scopes(live):
    read, power = token("host.read"), token("host.power")
    assert live.get(BASE, headers=read).status_code == 200
    assert live.get(BASE, headers=power).status_code == 403
    assert live.post(f"{BASE}/reboot", headers=read).status_code == 403
    assert live.get(BASE).status_code == 401


def test_schedule_state_cancel(live, host):
    read, power = token("host.read"), token("host.power")
    r = live.post(f"{BASE}/reboot", headers=power)
    assert r.status_code == 200 and r.json()["action"] == "reboot"
    st = live.get(BASE, headers=read).json()
    assert st["pending"]["action"] == "reboot" and st["values"]["scheduled"].startswith("Reboot at")
    assert st["values"]["up"] and st["values"]["mem"] and st["values"]["root"]
    assert live.post(f"{BASE}/shutdown", headers=power).status_code == 409
    assert live.post(f"{BASE}/cancel", headers=power).json() == {"cancelled": "reboot"}
    assert live.get(BASE, headers=read).json()["values"]["scheduled"] == "nothing"
    assert live.post(f"{BASE}/halt", headers=power).status_code == 404


def test_web_fold_and_typed_word(admin, host):
    page = admin.get("/_hmc/system/host").text
    assert "<h1>Host</h1>" in page and 'action="/_hmc/system/host/reboot"' in page
    r = admin.post("/_hmc/system/host/reboot", data={"confirm": "nope"})
    assert r.status_code == 400 and "Type reboot to confirm." in r.text
    r = admin.post("/_hmc/system/host/restart_hmc", data={})
    assert r.status_code == 200 and "HMC restart at" in r.text
    assert 'action="/_hmc/system/host/cancel"' in r.text
    r = admin.post("/_hmc/system/host/cancel", data={})
    assert "HMC restart cancelled." in r.text


def test_menu_nodes():
    sysnode = menu._system(set())
    hostnode = next(c for c in sysnode["children"] if c["id"] == "system/host")
    assert [c["id"] for c in hostnode["children"]] == ["system/host/state"]        # actions are commands on it
    state = hostnode["children"][0]
    assert state["read"] == "ops/host"
    cmds = {c["id"]: c for c in state["commands"]}
    assert cmds["reboot"]["confirm"]["word"] == "reboot"
    assert cmds["shutdown"]["confirm"]["word"] == "shutdown"
    assert "confirm" not in cmds["restart-hmc"]
    assert cmds["cancel"]["path"] == "ops/host/cancel" and cmds["cancel"]["form"] == []


def test_os_updates_and_space_are_host_read(live, host):
    """ChatOps' /updates and /disk (step 3 Part C): read-only, under host.read alone."""
    read, power = token("host.read"), token("host.power")
    r = live.get(f"{BASE}/updates", headers=read)
    assert r.status_code == 200 and r.json() == {"manager": "zypper", "count": 3}
    assert live.get(f"{BASE}/updates", headers=power).status_code == 403
    r = live.get("/_hmc/api/ops/space", headers=read)
    assert r.status_code == 200 and r.json()["values"]["measured"] == "not measured yet"
    assert live.get("/_hmc/api/ops/space", headers=power).status_code == 403
    assert live.get("/_hmc/api/ops/space").status_code == 401


def test_logs_answer_an_apps_read_token(live, host, monkeypatch):
    # HMChatOps' /logs: the route was person-only and answered the pod's token 404 (2026-11-08).
    from app import ops
    from test_ops import MAN, state
    monkeypatch.setattr(ops, "POLL", 0.01)
    monkeypatch.setattr(ops, "SETTLE", 0.05)
    monkeypatch.setattr(ops, "HEALTH_INTERVAL", 0)
    monkeypatch.setattr(ops, "_status", lambda url: 200)
    con = db.connect()
    ops.save_settings(con, "hmdemo", deadline_s=1)
    con.close()
    assert state(ops.deploy("hmdemo", MAN, {}, ADMIN))["state"] == "ok"
    read = token("apps.read")
    r = live.get("/_hmc/api/ops/apps/hmdemo/logs?lines=5", headers=read)
    assert r.status_code == 200 and isinstance(r.json()["lines"], list)
    other = token("host.power")
    assert live.get("/_hmc/api/ops/apps/hmdemo/logs", headers=other).status_code == 403
    assert live.get("/_hmc/api/ops/apps/hmc/logs", headers=read).status_code == 404
    assert live.get("/_hmc/api/ops/apps/nosuch/logs", headers=read).status_code == 404
