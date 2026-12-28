"""Agent sessions (docs/operations.md): HMC relays list, start and stop to a backend on the
host, under the `agents` scope. The backend here is a function standing in for hmcode's hmagents;
a host without one answers `available: false`, never an error."""
from agent import hmc_agent as A
from app import db
from test_agent import ALLOW, env  # noqa: F401
from test_ops_api import H, live, make  # noqa: F401
from test_ops import host  # noqa: F401

BASE = "/_hmc/api/ops/agents"
ROW = {"provider": "claude", "name": "a1", "remote_name": "box-a1", "state": "detached",
       "age_s": 60, "activity": "idle", "pid": "4242"}


def backend(seen):
    def answer(req):
        seen.append(req)
        if req["op"] == "list":
            return {"ok": True, "providers": [{"id": "claude", "label": "Claude Code", "attach": "app"}],
                    "sessions": [ROW], "errors": {"codex": "tmux down"}}
        if req["name"] == "bad":
            return {"ok": False, "error": "session 'bad' did NOT stop"}
        return {"ok": True, "text": f"{req['op']} {req['name']}", "sessions": []}
    return answer


def test_no_backend_is_unavailable_not_an_error(env):
    _, drv, call, _ = env
    r = call("agents.list")
    assert r["ok"] and r["out"] == {"available": False, "providers": [], "sessions": [], "errors": {}}
    r = call("agents.act", op="start", provider="claude", name=None)
    assert not r["ok"] and "no agent sessions backend" in r["error"]


def test_list_keeps_only_the_protocol_fields(env):
    _, drv, call, _ = env
    seen = []
    drv.sessions_backend = backend(seen)
    out = call("agents.list")["out"]
    assert out["available"] and out["providers"] == [{"id": "claude", "label": "Claude Code", "attach": "app"}]
    assert out["sessions"] == [{k: ROW[k] for k in A.SESSION_FIELDS}]      # pid dropped
    assert out["errors"] == {"codex": "tmux down"}
    assert ("agent_sessions", A.DEFAULT_CONFIG["agent_sessions"], "list") in drv.calls


def test_act_checks_the_shape_before_the_backend(env):
    _, drv, call, _ = env
    seen = []
    drv.sessions_backend = backend(seen)
    for req in ({"op": "shell", "provider": "claude", "name": "x"},
                {"op": "start", "provider": "Claude!", "name": "x"},
                {"op": "start", "provider": "claude", "name": "a b"},
                {"op": "start", "provider": "claude", "name": "all"},
                {"op": "stop", "provider": "claude", "name": None}):
        assert not call("agents.act", **req)["ok"], req
    assert seen == []
    assert call("agents.act", op="stop", provider="claude", name="all")["out"]["text"] == "stop all"
    r = call("agents.act", op="stop", provider="claude", name="bad")
    assert not r["ok"] and "did NOT stop" in r["error"]


def test_agents_verbs_take_no_lock():
    assert A._locks("agents.list", None) == [] and A._locks("agents.act", None) == []


def test_configured_socket_is_used(env):
    cfg, drv, call, _ = env
    cfg["agent_sessions"] = "/run/other/sessions.sock"
    drv.sessions_backend = backend([])
    call("agents.list")
    assert ("agent_sessions", "/run/other/sessions.sock", "list") in drv.calls


def test_ops_api_needs_the_agents_scope(live, host):
    host.drv.sessions_backend = backend([])
    other = make("no-agents", "apps.read", "apps.restart", "host.read", "host.power")
    assert live.get(BASE, headers=H(other)).status_code == 403
    assert live.post(f"{BASE}/claude/start", headers=H(other), json={}).status_code == 403
    tok = make("hmchatops-agents", "agents")
    r = live.get(BASE, headers=H(tok))
    assert r.status_code == 200 and r.json()["sessions"][0]["name"] == "a1"


def test_ops_api_start_stop_and_audit(live, host):
    seen = []
    host.drv.sessions_backend = backend(seen)
    tok = make("hmchatops-act", "agents")
    r = live.post(f"{BASE}/claude/start", headers=H(tok), json={"name": "n1"})
    assert r.status_code == 200 and r.json() == {"text": "start n1", "sessions": []}
    assert live.post(f"{BASE}/claude/start", headers=H(tok)).json()["text"] == "start None"
    r = live.post(f"{BASE}/claude/stop", headers=H(tok), json={"name": "bad"})
    assert r.status_code == 409 and "did NOT stop" in r.json()["error"]
    assert live.post(f"{BASE}/claude/restart", headers=H(tok), json={}).status_code == 404
    assert live.post(f"{BASE}/claude/start", headers=H(tok), content=b"{nope").status_code == 400
    con = db.connect()
    try:
        acts = con.execute("SELECT result FROM audit WHERE action='agent.agents.act' "
                           "AND actor='token:hmchatops-act'").fetchall()
        lists = con.execute("SELECT 1 FROM audit WHERE action='agent.agents.list'").fetchall()
    finally:
        con.close()
    assert len(acts) == 3 and lists == []     # every act is a line, a read is none


def test_ops_api_without_backend_says_unavailable(live, host):
    tok = make("hmchatops-none", "agents")
    assert live.get(BASE, headers=H(tok)).json()["available"] is False
    r = live.post(f"{BASE}/claude/start", headers=H(tok), json={})
    assert r.status_code == 409 and "no agent sessions backend" in r.json()["error"]


def test_quadlet_driver_speaks_one_json_line(tmp_path):
    """The real driver against a real socket: one line out, one line back; absent is None."""
    import json
    import socket
    import threading
    from agent.driver import quadlet
    drv = quadlet.QuadletDriver({"rootless_user": "hmapps"})
    sock = str(tmp_path / "s.sock")
    assert drv.agent_sessions(sock, {"op": "list"}) is None
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(sock)
    srv.listen(1)

    def serve():
        c, _ = srv.accept()
        with c:
            req = json.loads(c.makefile().readline())
            c.sendall((json.dumps({"ok": True, "echo": req}) + "\n").encode())
    threading.Thread(target=serve, daemon=True).start()
    assert drv.agent_sessions(sock, {"op": "list"}) == {"ok": True, "echo": {"op": "list"}}
    srv.close()
    try:
        drv.agent_sessions(sock, {"op": "list"})
        raise AssertionError("a dead socket must fail")
    except quadlet.Failed as e:
        assert "unreachable" in str(e)
