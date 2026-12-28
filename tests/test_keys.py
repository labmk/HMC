"""Keys and break-glass secrets of catalogue apps (S7a Part D2, app/keys.py): the admin secret
held sealed and shown once, the key step after the first healthy start and its failure, the
entry rules, and "image and latest manifest" reading the catalogue entry."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import access, catalogue, config, db, keys, ops
from conftest import ADMIN, catalogue_pin
from test_catalogue_install import house  # noqa: F401  (the fixture)


@pytest.fixture
def sealed(monkeypatch):
    monkeypatch.setattr(config, "SECRETS_KEY", os.urandom(32))


@pytest.fixture
def step(monkeypatch):
    """The Grafana step replaced: records the call, answers a key or raises."""
    s = {"calls": [], "fail": None}

    def fake(base, user, password, name):
        s["calls"].append((base, user, password, name))
        if s["fail"]:
            raise keys.StepError(s["fail"])
        return "glsa_test_key"
    monkeypatch.setitem(keys.STEPS, "grafana", fake)
    return s


def _con():
    return db.connect()


def test_install_holds_the_admin_secret_shows_it_once_and_makes_the_key(house, sealed, step):
    line = catalogue.install_entry("grafana", ADMIN)
    assert "grafana admin secret on your Apps page, once; key: key created" in line, line
    pw = {x["app"]: x for x in house["deployed"]}["grafana"]["secrets"]["GF_SECURITY_ADMIN_PASSWORD"]
    base, user, password, name = step["calls"][0]
    assert base.endswith(":3000/grafana/") and (user, password, name) == ("admin", pw, "hmc")
    con = _con()
    try:
        assert keys.held(con, "grafana", "admin") == pw and keys.held(con, "grafana", "key") == "glsa_test_key"
        assert {k: v["held"] for k, v in keys.state(con, "grafana").items()} == {"admin": True, "key": True}
        # sealed at rest: neither value is in the database file in clear
        dump = "\n".join(con.iterdump())
        assert pw not in dump and "glsa_test_key" not in dump
        shown = access.take_reveals(con, ADMIN)
        assert [(r["app"], r["account"], r["passphrase"]) for r in shown] == [("grafana", "admin", pw)]
        assert "LAN port" in shown[0]["note"]
        assert access.take_reveals(con, ADMIN) == []       # once
        assert keys.held(con, "grafana", "admin") == pw     # still held for the key step
    finally:
        con.close()
    # prometheus and blackbox declare neither
    con = _con()
    try:
        assert keys.state(con, "prometheus") == {}
    finally:
        con.close()


def test_the_launcher_shows_the_secret_once_with_where_it_signs_in(house, sealed, step):
    catalogue.install_entry("vaultwarden", ADMIN)
    c = house["client"]
    page = c.get("/_hmc/").text
    assert "<code>ADMIN_TOKEN</code>" in page and "the /ward/admin page" in page
    assert "ADMIN_TOKEN" not in c.get("/_hmc/").text


def test_a_failed_key_step_leaves_the_app_installed(house, sealed, step):
    step["fail"] = "POST /grafana/api/serviceaccounts: HTTP 500 boom"
    line = catalogue.install_entry("grafana", ADMIN)
    assert line.startswith("grafana: installed (prometheus, blackbox, grafana)")
    assert line.endswith("key: POST /grafana/api/serviceaccounts: HTTP 500 boom")
    con = _con()
    try:
        st = keys.state(con, "grafana")
        assert st["key"]["held"] is False and "HTTP 500" in st["key"]["detail"]
        assert st["admin"]["held"] is True
    finally:
        con.close()
    # the page says so and offers the step again, which then holds a key
    c = house["client"]
    page = c.get("/_hmc/ops/grafana/keys").text
    assert "HTTP 500 boom" in page and 'action="/_hmc/ops/grafana/key"' in page
    assert "glsa" not in page
    step["fail"] = None
    keys.run_step("grafana", {"kind": "grafana", "name": "hmc"}, "admin", ADMIN)
    con = _con()
    try:
        assert keys.held(con, "grafana", "key") == "glsa_test_key"
    finally:
        con.close()


def test_the_key_route_runs_the_step(house, sealed, step, monkeypatch):
    catalogue.install_entry("grafana", ADMIN)
    ran = []
    monkeypatch.setattr(ops, "run_in_thread", lambda app, fn, *a: ran.append((app, fn, a)))
    r = house["client"].post("/_hmc/ops/grafana/key", follow_redirects=False)
    assert r.status_code == 303 and ran[0][:2] == ("grafana", keys.run_step)
    r = house["client"].post("/_hmc/ops/prometheus/key")
    assert "This app has no key step." in r.text and len(ran) == 1


def test_without_a_secrets_key_nothing_is_held(house, step):
    line = catalogue.install_entry("grafana", ADMIN)
    assert "admin secret not kept: HMC has no secrets key" in line
    assert line.endswith("key: no admin secret held to sign in with") and not step["calls"]
    con = _con()
    try:
        assert access.take_reveals(con, ADMIN) == [] and keys.held(con, "grafana", "admin") is None
    finally:
        con.close()


# ------------------------------------------------------------------ the Grafana API, for real

class _Grafana(BaseHTTPRequestHandler):
    taken = False
    seen: list = []

    def log_message(self, *a):
        pass

    def _send(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.seen.append(("GET", self.path, self.headers.get("Authorization")))
        self._send(200, {"serviceAccounts": [{"id": 7, "name": "hmc"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append(("POST", self.path, self.headers.get("Authorization"), body))
        if self.path.endswith("/api/serviceaccounts"):
            if type(self).taken:
                return self._send(400, {"message": "service account already exists"})
            return self._send(201, {"id": 7, "name": body["name"], "role": body["role"]})
        self._send(200, {"id": 1, "name": body["name"], "key": "glsa_real"})


@pytest.fixture
def grafana_api():
    _Grafana.seen = []
    srv = HTTPServer(("127.0.0.1", 0), _Grafana)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/grafana/"
    srv.shutdown()


def test_grafana_step_makes_an_admin_account_and_a_token(grafana_api):
    _Grafana.taken = False
    assert keys.grafana(grafana_api, "admin", "pw", "hmc") == "glsa_real"
    first, second = _Grafana.seen
    assert first[:2] == ("POST", "/grafana/api/serviceaccounts") and first[3]["role"] == "Admin"
    assert first[2] == "Basic YWRtaW46cHc="          # admin:pw
    assert second[1] == "/grafana/api/serviceaccounts/7/tokens"


def test_grafana_step_reuses_an_account_left_by_an_earlier_try(grafana_api):
    _Grafana.taken = True
    assert keys.grafana(grafana_api, "admin", "pw", "hmc") == "glsa_real"
    assert [s[1].split("?")[0] for s in _Grafana.seen] == [
        "/grafana/api/serviceaccounts", "/grafana/api/serviceaccounts/search", "/grafana/api/serviceaccounts/7/tokens"]


def test_an_unreachable_product_is_a_step_error():
    with pytest.raises(keys.StepError, match="POST /grafana/api/serviceaccounts"):
        keys.grafana("http://127.0.0.1:9/grafana/", "admin", "pw", "hmc")


class _Zerobyte(_Grafana):
    """zerobyte's auth as v0.43.0 answers it (checked against the real image, S7a D4): the
    session cookie is Secure because BASE_URL is https, and a cookie POST needs an Origin."""
    users = False

    def do_GET(self):
        self.seen.append(("GET", self.path, self.headers.get("Cookie"), self.headers.get("Origin")))
        self._send(200, {"hasUsers": type(self).users})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append(("POST", self.path, self.headers.get("Cookie"), self.headers.get("Origin"), body))
        if not self.headers.get("Origin"):
            return self._send(403, {"code": "MISSING_OR_NULL_ORIGIN"})
        if self.path.endswith(("/sign-up/email", "/sign-in/username")):
            type(self).users = True
            raw = b"{}"
            self.send_response(200)
            self.send_header("Set-Cookie", "__Secure-zerobyte.session_token=s3ss; Path=/; HttpOnly; Secure")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            return self.wfile.write(raw)
        if self.headers.get("Cookie") != "__Secure-zerobyte.session_token=s3ss":
            return self._send(401, {"message": "Invalid or expired session"})
        self._send(200, {"id": "k1", "name": body["name"], "key": "zb_real"})


@pytest.fixture
def zerobyte_api():
    _Zerobyte.seen = []
    srv = HTTPServer(("127.0.0.1", 0), _Zerobyte)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/"
    srv.shutdown()


def test_zerobyte_step_signs_the_first_user_up_then_makes_a_key(zerobyte_api):
    _Zerobyte.users = False
    assert keys.zerobyte(zerobyte_api, "admin", "pw", "hmc") == "zb_real"
    paths = [s[1] for s in _Zerobyte.seen]
    assert paths == ["/api/v1/auth/status", "/api/auth/sign-up/email", "/api/auth/sign-in/username",
                     "/api/v1/auth/api-keys"]
    signup, key = _Zerobyte.seen[1][4], _Zerobyte.seen[3][4]
    assert signup["username"] == "admin" and signup["hasDownloadedResticPassword"] is False
    assert key == {"name": "hmc", "password": "pw", "expiresIn": None}
    assert _Zerobyte.seen[3][3] == zerobyte_api.rstrip("/")      # Origin: the address asked


def test_zerobyte_step_signs_in_when_a_user_exists(zerobyte_api):
    _Zerobyte.users = True
    assert keys.zerobyte(zerobyte_api, "admin", "pw", "hmc") == "zb_real"
    assert "/api/auth/sign-up/email" not in [s[1] for s in _Zerobyte.seen]


# ------------------------------------------------------------------ entry rules

def _grafana():
    return json.loads(json.dumps(catalogue.entries()["grafana"]))


def test_entry_rules_for_admin_and_key():
    doc = _grafana()
    g = doc["apps"][2]
    assert catalogue.entry_errors(doc, "grafana") == []
    del g["admin"]
    assert "$.apps[2].key: needs admin, the secret the step signs in with" in catalogue.entry_errors(doc)
    g["admin"] = {"secret": "GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET", "user": "admin", "where": "x"}
    assert "$.apps[2].admin.secret: one of the app's secrets, not the OIDC pair" in catalogue.entry_errors(doc)
    g["admin"] = {"secret": "GF_SECURITY_ADMIN_PASSWORD", "user": "admin", "where": "x"}
    g["key"] = {"kind": "zabbix", "name": "hmc"}
    assert any(x.startswith("$.apps[2].key: kind") for x in catalogue.entry_errors(doc))
    g["key"] = {"kind": "grafana", "name": "hmc"}
    g["surprise"] = 1
    assert any(x.startswith("$.apps[2]: ") for x in catalogue.entry_errors(doc))


# ------------------------------------------------------------------ image and latest manifest

def test_latest_manifest_of_an_adapter_is_its_catalogue_entry(house, monkeypatch):
    catalogue.install_entry("grafana", ADMIN)
    con = _con()
    try:
        m = ops.settings(con, "grafana")["manifest"]
        assert ops.tags(con, "grafana", ADMIN) == [catalogue_pin("grafana", "grafana")]
    finally:
        con.close()
    doc, nb = ops._baseline("grafana", "docker.io/grafana/grafana:" + catalogue_pin("grafana", "grafana"), m, ADMIN, {})
    assert nb == m and doc["health_path"] == "/grafana/api/health"
    assert {s["name"] for s in doc["secrets"]} == set(m["secrets"])
    # An app updated past the entry's pin takes the entry on its own tag; another image is refused.
    _, newer = ops._baseline("grafana", "docker.io/grafana/grafana:99.3.0", m, ADMIN, {})
    assert newer == {**m, "image": "docker.io/grafana/grafana:99.3.0"}
    with pytest.raises(ValueError, match="catalogue runs docker.io/grafana/grafana, not docker.io/other/grafana"):
        ops._baseline("grafana", "docker.io/other/grafana:13.3.0", m, ADMIN, {})


def test_refresh_of_an_adapter_applies_the_entry(house, monkeypatch):
    catalogue.install_entry("grafana", ADMIN)
    applied = []
    monkeypatch.setattr(ops.agent, "call", lambda who, verb, app=None, **kw: applied.append((verb, kw)) or {})
    monkeypatch.setattr(ops, "snapshot", lambda con, app, issue, *a: (None, "no snapshot"))
    monkeypatch.setattr(ops, "_verify", lambda *a, **k: "ok")
    op = ops.refresh("grafana", "13.2.3", ADMIN, None, {})
    con = _con()
    try:
        r = con.execute("SELECT state, detail FROM ops WHERE id=?", (op,)).fetchone()
        assert r["state"] != "failed", r["detail"]
        assert ops.settings(con, "grafana")["health_path"] == "/grafana/api/health"
    finally:
        con.close()
    verbs = [v for v, _ in applied]
    assert verbs[-3:] == ["pull", "fs.ensure", "apply"]
    assert applied[-1][1]["keep_secret"] is True


def test_fresh_is_refused_for_a_catalogue_app(house, monkeypatch):
    catalogue.install_entry("grafana", ADMIN)
    snaps = []
    monkeypatch.setattr(ops, "snapshot", lambda *a: snaps.append(a) or ("s1", ""))
    op = ops.reinstall("grafana", "13.2.3", ADMIN, None, {})
    con = _con()
    try:
        r = con.execute("SELECT state, detail FROM ops WHERE id=?", (op,)).fetchone()
    finally:
        con.close()
    assert r["state"] == "failed" and "not offered for a catalogue app" in r["detail"] and not snaps
