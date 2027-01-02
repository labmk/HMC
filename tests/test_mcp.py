"""The MCP server over the ops API (HMC#66, docs/operations.md), on the fake host of test_ops.py: a
tool call goes back through the real ops route with the caller's token."""
import pytest

from app import db, mcp
from test_ops import deployed, host, wait_idle  # noqa: F401
from test_ops_api import H, live, make  # noqa: F401
from test_person_api import _bearer

URL = "/_hmc/mcp"


@pytest.fixture
def loop(client, monkeypatch):
    """The loopback, through the test client instead of a socket."""
    seen = []

    def dispatch(method, path, query, body, token, port=8000):
        seen.append((method, path, query, body))
        r = client.request(method, path, params=query or None, json=body, headers=H(token))
        return r.status_code, r.text
    monkeypatch.setattr(mcp, "dispatch", dispatch)
    return seen


def rpc(c, tok, method, params=None, mid=1):
    msg = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        msg["params"] = params
    return c.post(URL, json=msg, headers=H(tok))


def test_every_method_needs_a_token(client):
    for method in ("get", "post", "delete"):
        r = client.request(method, URL, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer")
    assert client.post(URL, json={}, headers=H("hmc_" + "x" * 43)).status_code == 401


def test_initialize_and_get_is_405(client):
    tok = make("agent", "apps.read")
    r = rpc(client, tok, "initialize", {"protocolVersion": mcp.PROTOCOL, "capabilities": {},
                                       "clientInfo": {"name": "t", "version": "0"}})
    res = r.json()["result"]
    assert res["protocolVersion"] == mcp.PROTOCOL and "tools" in res["capabilities"]
    note = client.post(URL, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=H(tok))
    assert note.status_code == 202
    assert client.get(URL, headers=H(tok)).status_code == 405


def test_tools_follow_the_token_scopes(client):
    names = lambda tok: {t["name"] for t in rpc(client, tok, "tools/list").json()["result"]["tools"]}
    read = names(make("reader", "apps.read"))
    assert "list_apps" in read and "update_app" not in read and "host_status" not in read
    full = names(make("ops", "apps.read", "apps.update", "apps.restart", "host.read", "audit.read", "readings"))
    assert set(mcp.TOOLS) == full
    assert not {"stop_app", "uninstall_app", "rollback_app", "reboot_host"} & full


def test_no_destructive_route_is_a_tool():
    for _text, method, path, *_ in mcp.TOOLS.values():
        assert not any(w in path for w in ("/stop", "/uninstall", "/reinstall", "/rollback", "/move",
                                           "/secrets", "/manifest", "/limits", "/host/{"))


def test_read_tool_reaches_the_route(live, loop):
    tok = make("agent", "apps.read")
    res = rpc(live, tok, "tools/call", {"name": "list_apps", "arguments": {}}).json()["result"]
    assert not res["isError"] and '"hmdemo"' in res["content"][0]["text"]
    assert loop == [("GET", "/_hmc/api/ops/apps", {}, None)]


READS = sorted(n for n, t in mcp.TOOLS.items() if t[1] == "GET" and t[3] != "readings")


@pytest.mark.parametrize("name", READS)
def test_every_read_tool_answers_a_token(live, loop, name):
    """A route that takes only a signed-in person is a tool that always fails: a token gets the
    status an admin gets, whatever the fake host can answer."""
    tok = make("agent", "apps.read", "host.read", "audit.read")
    args = {"app": "hmdemo", "op": "1", "product": "hmfin"}
    res = rpc(live, tok, "tools/call", {"name": name, "arguments": {k: args[k] for k in mcp.TOOLS[name][5]}}).json()["result"]
    method, path, _q, _b = loop[-1]
    assert res["_meta"]["httpStatus"] == live.request(method, path, headers=H(_bearer(live))).status_code, res


def test_action_is_audited_under_the_token(live, loop):
    tok = make("agent", "apps.read", "apps.update")
    res = rpc(live, tok, "tools/call", {"name": "update_app", "arguments": {"app": "hmdemo", "tag": "v2"}}).json()
    assert not res["result"]["isError"], res
    assert loop[-1] == ("POST", "/_hmc/api/ops/apps/hmdemo/update", {}, {"tag": "v2"})
    wait_idle("hmdemo")
    con = db.connect()
    try:
        actors = {r["actor"] for r in con.execute("SELECT actor FROM audit WHERE target LIKE 'hmdemo%'")}
    finally:
        con.close()
    assert "token:agent" in actors


def test_missing_scope_is_refused_before_the_loopback(live, loop):
    tok = make("agent", "apps.read")
    res = rpc(live, tok, "tools/call", {"name": "restart_app", "arguments": {"app": "hmdemo"}}).json()["result"]
    assert res["isError"] and "apps.restart" in res["content"][0]["text"] and loop == []


def test_bad_arguments_and_unknown_tool(live, loop):
    tok = make("agent", "apps.read")
    assert rpc(live, tok, "tools/call", {"name": "nope", "arguments": {}}).json()["error"]["code"] == -32602
    bad = rpc(live, tok, "tools/call", {"name": "get_app", "arguments": {"app": "x", "extra": 1}}).json()
    assert bad["error"]["code"] == -32602
    path = rpc(live, tok, "tools/call", {"name": "get_app", "arguments": {"app": "../host"}}).json()["result"]
    assert loop[-1][1] == "/_hmc/api/ops/apps/..%2Fhost" and path["isError"]
    assert rpc(live, tok, "frobnicate").json()["error"]["code"] == -32601


def test_route_refusal_is_a_tool_error(live, loop):
    tok = make("agent", "apps.read")
    res = rpc(live, tok, "tools/call", {"name": "get_app", "arguments": {"app": "absent"}}).json()["result"]
    assert res["isError"] and res["_meta"]["httpStatus"] == 404


def test_architecture_resource(client):
    tok = make("agent", "apps.read")
    listed = rpc(client, tok, "resources/list").json()["result"]["resources"]
    assert [r["uri"] for r in listed] == ["hmc://architecture"]
    text = rpc(client, tok, "resources/read", {"uri": "hmc://architecture"}).json()["result"]["contents"][0]["text"]
    assert "hmc-agent" in text
    assert rpc(client, tok, "resources/read", {"uri": "file:///etc/passwd"}).json()["error"]["code"] == -32002


def test_batch_and_parse_error(client):
    tok = make("agent", "apps.read")
    r = client.post(URL, json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                               {"jsonrpc": "2.0", "method": "notifications/initialized"},
                               {"jsonrpc": "2.0", "id": 2, "method": "ping"}], headers=H(tok))
    assert [m["id"] for m in r.json()] == [1, 2]
    bad = client.post(URL, content=b"{", headers={**H(tok), "Content-Type": "application/json"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == -32700


def test_loopback_uses_the_listening_port(monkeypatch):
    seen = []

    class Reply:
        status = 200
        def read(self): return b"{}"
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(mcp, "UPSTREAM", None)
    monkeypatch.setattr(mcp.urllib.request, "urlopen", lambda req, timeout: seen.append(req.full_url) or Reply())
    mcp.dispatch("GET", "/_hmc/api/ops/apps", {}, None, "hmc_x", 8144)
    assert seen == ["http://127.0.0.1:8144/_hmc/api/ops/apps"]
