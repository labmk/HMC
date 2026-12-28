"""The S6 live drill (docs/architecture.md B3, HMC#11's verify): HMC's own ops functions
against the real hmc-agent on this host, with the hmc-drill images.

    tests/drill/build.sh hmapps
    python3 -m pytest -q tests/test_ops_drill.py --live

Deploy :good rootless -> update :noboot (a crash loop) -> rolled back to :good
-> update :sick -> unhealthy, alarm, NOT rolled back -> remove (data kept).
Skipped without --live: it needs root, the agent socket and the images.
"""
import pytest

from app import agent, db, ops

APP = "hmcdrill"
PORT = 8199
IMG = "localhost/hmc-drill"
MAN = {"image": f"{IMG}:good", "ports": [{"container": 8080, "host": PORT}],
       "readonly_root": True, "run_as": 1000}

pytestmark = pytest.mark.live


def no_token(_aud):
    return None


def state(op):
    con = db.connect()
    try:
        return dict(con.execute("SELECT * FROM ops WHERE id=?", (op,)).fetchone())
    finally:
        con.close()


def status():
    return agent.call("drill", "status", APP)


@pytest.fixture
def drill(client, monkeypatch):
    alarms = []
    monkeypatch.setattr(ops, "alarm", alarms.append)
    # conftest's client blocks the host's socket for every test; this one is the live drill.
    monkeypatch.setattr(agent, "transport", agent._send)
    try:
        agent.call("drill", "remove", APP, confirm=APP)          # a previous run that died midway
    except agent.Error:
        pass
    con = db.connect()
    ops.save_settings(con, APP, health_path="/healthz", deadline_s=60)
    con.close()
    yield alarms
    agent.call("drill", "remove", APP, confirm=APP)
    assert status()["owner"] == "absent"


def test_deploy_rollback_unhealthy_remove(drill):
    alarms = drill
    op = ops.deploy(APP, MAN, {}, "drill")
    assert state(op)["state"] == "ok", state(op)
    st = status()
    assert st["owner"] == "hmc" and st["image"] == f"{IMG}:good"

    op = ops.update(APP, "noboot", "drill", no_token)
    r = state(op)
    assert r["state"] == "rolled_back" and "rolled back to good" in r["detail"], r
    st = status()
    assert st["image"] == f"{IMG}:good" and st["previous"] == f"{IMG}:noboot"
    assert ops.is_running(st)
    assert any("rolled back to good" in a for a in alarms)

    op = ops.update(APP, "sick", "drill", no_token)
    r = state(op)
    assert r["state"] == "unhealthy" and "not rolled back" in r["detail"], r
    st = status()
    assert st["image"] == f"{IMG}:sick" and ops.is_running(st)
    assert any("unhealthy" in a for a in alarms)
