"""An agent reads an app's documents (contract 2.32 §11 `readings`): the ops routes and the MCP tools over
them, against an app that records what reached it."""
import json

import pytest

from app import appmenu, db, mcp, registry, routing, web
from test_mcp import loop, rpc  # noqa: F401
from test_ops_api import H, make

BASE = "/_hmc/api/ops/apps/hmfin/readings"


@pytest.fixture
def app(client, monkeypatch):
    seen, answers = [], {}
    row = {"app": "hmfin", "state": "enrolled", "upstream": "http://x/"}
    monkeypatch.setattr(registry, "get", lambda con, a: row if a == "hmfin" else None)
    monkeypatch.setattr(routing, "contract", lambda r: {"readings": row.get("path", "api/hm/readings")})
    monkeypatch.setattr(web, "_issue", lambda h: f"token-of-{h}")

    def call(method, r, path, token, actor="", body=None, ctype=None, *a, **k):
        seen.append((method, path, token, actor, json.loads(body) if body else None))
        return answers.get(path.rsplit("/", 1)[-1], (200, {"ok": True}))
    monkeypatch.setattr(appmenu, "call", call)
    client.seen, client.answers, client.row = seen, answers, row
    return client


def test_only_its_own_scope_opens_it(app):
    every = [s for s in web.apitokens.SCOPES if s != "readings"]
    ops, reader = make("ops", *every), make("reader", "readings")
    for method, path in (("get", ""), ("get", "/instructions"), ("post", "/1/take"), ("post", "/1/submit")):
        assert app.request(method, BASE + path).status_code == 401
        assert app.request(method, BASE + path, headers=H(ops)).status_code == 403
    assert app.seen == []
    assert app.get(BASE, headers=H(reader)).status_code == 200
    assert app.get("/_hmc/api/ops/apps", headers=H(reader)).status_code == 403


def test_the_app_is_called_as_the_governor_and_the_audit_holds_no_content(app):
    tok = make("reader", "readings")
    body = {"lease": "L", "reading": {"kind": "invoice", "item": {"counterparty": "Geheim AG"}}}
    assert app.post(BASE + "/7/submit", json=body, headers=H(tok)).status_code == 200
    assert app.seen == [("POST", "api/hm/readings/7/submit", "token-of-hmc", "token:reader", body)]
    con = db.connect()
    rows = [tuple(r) for r in con.execute("SELECT actor, action, target, detail FROM audit WHERE action='app.reading'")]
    con.close()
    assert rows == [("token:reader", "app.reading", "hmfin", "submit 7 -> 200")]


def test_the_apps_answers_pass_through(app):
    tok = H(make("reader", "readings"))
    app.answers.update(take=(409, {"error": "conflict"}), release=(204, None), submit=(0, {"error": "gone"}))
    assert app.post(BASE + "/7/take", headers=tok).status_code == 409
    assert app.post(BASE + "/7/release", json={"lease": "L"}, headers=tok).status_code == 204
    assert app.post(BASE + "/7/submit", json={}, headers=tok).status_code == 502


def test_what_is_not_offered(app):
    tok = H(make("reader", "readings"))
    assert app.get("/_hmc/api/ops/apps/other/readings", headers=tok).status_code == 404
    assert app.post(BASE + "/7/delete", json={}, headers=tok).status_code == 404
    assert app.post(BASE + "/..%2F..%2Fmenu/take", json={}, headers=tok).status_code == 404
    assert app.post(BASE + "/7/submit", content=b"x" * (web.READING_MAX + 1), headers=tok).status_code == 413
    app.row["path"] = None
    assert app.get(BASE, headers=tok).status_code == 404 and app.seen == []


def test_an_agent_reads_over_mcp(app, loop):  # noqa: F811
    tok = make("reader", "readings")
    tools = {t["name"]: t for t in rpc(app, tok, "tools/list").json()["result"]["tools"]}
    assert set(tools) == {"hand_in_document", "readings_waiting", "reading_instructions", "take_reading", "submit_reading", "release_reading"}
    assert rpc(app, tok, "initialize").json()["result"]["instructions"] == mcp.READER
    app.answers["take"] = (200, {"id": "7", "lease": "L", "as": "pages", "images": [{"mime": "image/jpeg", "data": "QUJD"}]})
    use = lambda name, **a: rpc(app, tok, "tools/call", {"name": name, "arguments": {"app": "hmfin", **a}}).json()  # noqa: E731
    got = use("take_reading", id="7", part=2, **{"as": "pages"})["result"]
    assert json.loads(got["content"][0]["text"]) == {"id": "7", "lease": "L", "as": "pages"}
    assert got["content"][1] == {"type": "image", "data": "QUJD", "mimeType": "image/jpeg"}
    assert app.seen[-1][4] == {"as": "pages", "part": 2}
    assert not use("submit_reading", id="7", lease="L", reading={"kind": "other"}, model="m")["result"]["isError"]
    assert app.seen[-1][4] == {"lease": "L", "reading": {"kind": "other"}, "model": "m"}
    for bad in ({"reading": "text"}, {"reading": {}, "lease": 1}, {"reading": {}, "part": 1}):
        assert use("submit_reading", id="7", **{"lease": "L", **bad})["error"]["code"] == -32602
    assert use("take_reading", id="7", part=True)["error"]["code"] == -32602


def test_an_operations_token_sees_no_reading_tool(client):
    tools = rpc(client, make("ops", "apps.read", "apps.update"), "tools/list").json()["result"]["tools"]
    assert not [t for t in tools if "reading" in t["name"]]


def _hand(app, tok, **body):
    return app.post(BASE + "/hand", json={"name": "a.pdf", **body}, headers=H(tok))


@pytest.fixture
def grants(monkeypatch):
    """boss and anna exist; only anna uses the app."""
    monkeypatch.setattr(web.accounts, "active", lambda con, h: {"handle": h} if h in ("boss", "anna") else None)
    monkeypatch.setattr(routing, "reachable", lambda con, row, h: h == "anna")


def test_a_file_is_handed_in_through_one_address(app, grants, monkeypatch):
    tok, sent = make("reader", "readings"), []

    def call(method, r, path, token, actor="", body=None, ctype=None, *a, query="", **k):
        sent.append((method, path, token, actor, body, ctype, query))
        return 201, {"id": "9", "name": "a.pdf", "state": "waiting", "duplicate": False, "lease": "L", "until": 5}
    monkeypatch.setattr(appmenu, "call", call)
    got = _hand(app, tok, person="anna").json()
    path = "/_hmc/" + got["url"].split("/_hmc/", 1)[1]
    assert got["how"].endswith(got["url"]) and sent == []
    r = app.put(path, content=b"%PDF-1", headers={"Content-Type": "application/pdf"})
    assert r.status_code == 201 and r.json()["lease"] == "L"
    assert sent == [("POST", "api/hm/readings/hand", "token-of-hmc", "token:reader", b"%PDF-1", "application/pdf",
                     "name=a.pdf&person=anna")]
    assert app.put(path, content=b"%PDF-1").status_code == 404 and len(sent) == 1
    con = db.connect()
    rows = [r[0] for r in con.execute("SELECT detail FROM audit WHERE action='app.reading'")]
    con.close()
    assert rows == ["hand in 9 for anna -> 201"]


def test_who_gets_an_address(app, grants):
    assert app.post(BASE + "/hand", json={"name": "a"}).status_code == 401
    assert _hand(app, make("ops", "apps.update"), person="anna").status_code == 403
    tok = make("reader", "readings")
    for bad in ({}, {"person": "boss"}, {"person": "nobody"}, {"person": 1}, {"person": "anna", "name": " "}):
        assert _hand(app, tok, **bad).status_code == 400, bad
    assert app.post("/_hmc/api/ops/apps/other/readings/hand", json={"name": "a"}, headers=H(tok)).status_code == 404


def test_an_address_ends(app, grants, monkeypatch):
    tok = make("reader", "readings")
    def path():
        return "/_hmc/" + _hand(app, tok, person="anna").json()["url"].split("/_hmc/", 1)[1]
    assert app.put(path(), content=b"").status_code == 400
    monkeypatch.setattr(routing, "max_bytes", lambda: 3)
    assert app.put(path(), content=b"1234").status_code == 413
    monkeypatch.setattr(web, "HAND_S", -1)
    assert app.put(path(), content=b"1").status_code == 404 and app.seen == []
