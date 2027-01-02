"""Settings models and System nodes of the menu (contract 1.22 §4 Menu, HMC#301): every node
validates, its reads answer an admin and 404 a member, a System route 404s an API token, a
refused or unconfirmed write writes nothing, and a passphrase or a `once` code never reaches
the audit."""
import sys
from pathlib import Path

from app import agent, apitokens, db, models, onboard, services
from conftest import ADMIN, ADMIN_PW
from test_menu import API, member, nodes, reads, settings_menu
from test_person_api import H, _bearer
from test_secrets_ui import audit_text

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "hmkit" / "tools"))
import hmcontract  # noqa: E402

POLICY = {"registries": ["forge.example/"], "rootful": [], "host_network": ["hmaut"], "middlewares": [],
          "postgres_image": "docker.io/library/postgres", "cloudflared_image": None}


def fake_agent(monkeypatch, policy_pass="host-pass"):
    """The agent's policy calls: a wrong passphrase is refused, as the agent does."""
    state = {"policy": dict(POLICY)}

    def call(who, verb, timeout=None, **kw):
        if verb == "policy":
            return {"policy": state["policy"], "passphrase_set": True, "shipped": None}
        if verb == "policy_set":
            if kw["passphrase"] != policy_pass:
                raise agent.Error("wrong passphrase")
            changed = sorted(k for k in kw["policy"] if kw["policy"][k] != state["policy"].get(k))
            state["policy"] = kw["policy"]
            return {"changed": changed}
        if verb == "host.state":
            return {"uptime": 60, "load": [0.1, 0.1, 0.1], "memory": {"total": 2, "available": 1},
                    "disk": {"total": 2, "used": 1, "free": 1}, "pending": None}
        if verb == "web_access.list":
            return {"resources": []}
        raise agent.Unreachable("no agent in tests")
    monkeypatch.setattr(agent, "call", call)
    return state


def token(*scopes):
    con = db.connect()
    try:
        return apitokens.create(con, ADMIN, "reader", list(scopes or ["apps.read"]))
    finally:
        con.close()


def test_system_links_open_pages_hmc_serves(admin, monkeypatch):
    """contract 2.7 `link`: the pages the web System page reaches by a row, each an href that is a
    real HMC page (a link to a 404 is a menu that lies)."""
    fake_agent(monkeypatch)
    doc = settings_menu()
    links = {n["id"]: n["href"] for n in nodes(doc["sections"]) if n["kind"] == "link"}
    assert {k: v for k, v in links.items() if v != f"/_hmc/{k}"} == {
        "system/files": "/_hmc/files", "system/audit": "/_hmc/audit", "system/diag": "/_hmc/diag"}
    # HMC#616: a web fold with no native screen is a link to its page, at the path its id names
    assert links["system/tokens"] == "/_hmc/system/tokens" and "#" not in "".join(links.values())
    for href in links.values():
        response = admin.get(href)
        assert response.status_code == 200 and response.url.path != "/_hmc/login", href


def test_settings_and_system_nodes(admin, monkeypatch):
    fake_agent(monkeypatch)
    tok = _bearer(admin)
    doc = settings_menu()
    assert hmcontract.menu_errors(doc) == []
    assert [s["id"] for s in doc["sections"]] == ["account", "apps", "settings", "system"]
    found = [n for n in nodes(doc["sections"]) if n["id"].split("/")[0] in ("settings", "system")]
    ids = {n["id"] for n in found}
    for want in ("settings/models/tier", "settings/models/purposes", "system/policy", "system/recovery",
                 "system/cloudflare", "system/offsite/state", "system/offsite/s3", "system/monitoring", "system/house"):
        assert want in ids, want
    # nothing connected off-site: no schedules row to tick
    assert "system/offsite/schedules" not in ids
    itok, apitok = member(admin, tok), token()
    for n in found:
        for path in reads(n):
            r = admin.get(API + path, headers=H(tok))
            assert r.status_code == 200, (n["id"], path, r.text)
            if n["kind"] == "facts":
                assert {f["key"] for f in n["fields"]} <= set(r.json()["values"]), n["id"]
            if path == "models/schema":
                assert hmcontract.settings_errors(r.json()) == []
            assert admin.get(API + path, headers=H(itok)).status_code == 404, path
            if path.startswith("system/"):
                assert admin.get(API + path, headers=H(apitok)).status_code == 404, path


def test_recovery_needs_new_and_the_passphrase(admin):
    assert admin.post(API + "system/recovery", json={"passphrase": ADMIN_PW}).status_code == 400
    assert admin.post(API + "system/recovery", json={"passphrase": "nope", "confirm": "new"}).status_code == 400
    r = admin.post(API + "system/recovery", json={"passphrase": ADMIN_PW, "confirm": "new"})
    assert r.status_code == 200 and list(r.json()) == ["code"]
    code = r.json()["code"]
    con = db.connect()
    try:
        assert onboard.recovery_ok(con, code)
    finally:
        con.close()
    assert code not in audit_text() and ADMIN_PW not in audit_text()
    assert r.headers["cache-control"] == "no-store"


def test_policy_refused_writes_nothing(admin, monkeypatch):
    state = fake_agent(monkeypatch)
    vals = admin.get(API + "system/policy").json()["values"]
    assert vals["host_network"] == "hmaut" and vals["passphrase_set"] == "yes"
    r = admin.put(API + "system/policy", json={**vals, "rootful": "*", "passphrase": "wrong"})
    assert r.status_code == 400 and state["policy"]["rootful"] == []
    r = admin.put(API + "system/policy", json={**vals, "rootful": "hmtree, ward", "passphrase": "host-pass"})
    assert r.status_code == 200, r.text
    assert state["policy"]["rootful"] == ["hmtree", "ward"] and r.json()["changed"] == ["rootful"]
    assert "host-pass" not in audit_text()


def test_models_config_all_or_nothing(admin):
    before = admin.get(API + "models/config").json()
    cloud = {"ocr": {"value": {"backend": "openai", "model": "gpt-4.1-mini"}}}
    r = admin.put(API + "models/config", json=cloud)
    assert r.status_code == 400 and "local only" in r.json()["error"]
    assert admin.get(API + "models/config").json() == before
    r = admin.put(API + "models/config", json={**cloud, "ocr-local": {"value": False}})
    assert r.status_code == 200, r.text
    assert r.json()["values"]["ocr"]["value"]["backend"] == "openai"
    con = db.connect()
    try:
        assert models.current(con)["ocr"] == {"value": {"backend": "openai", "model": "gpt-4.1-mini", "endpoint": None},
                                              "local_only": False, "auto": False, "apps": {}}
    finally:
        con.close()
    assert admin.put(API + "models/config", json={"nope": {"value": 1}}).status_code == 400
    assert admin.put(API + "models/tier", json={"tier": "huge"}).status_code == 400
    r = admin.put(API + "models/tier", json={"tier": "off", "ollama": ""})
    assert r.status_code == 200 and r.json()["values"]["tier"] == "off"
    assert admin.post(API + "models/pull", json={}).status_code == 400


def test_offsite_and_cloudflare_refusals(admin):
    assert admin.post(API + "system/offsite/targets/sftp/disconnect", json={}).status_code == 400
    assert admin.post(API + "system/offsite/targets/nas/disconnect", json={"confirm": "disconnect"}).status_code == 404
    r = admin.post(API + "system/offsite/connect/s3", json={"endpoint": "not a url", "bucket": "b", "access_key_id": "k",
                                                            "secret_access_key": "s3-secret-value", "restic_password": ""})
    assert r.status_code == 400   # no zerobyte here: refused before anything is written
    assert "s3-secret-value" not in audit_text()
    assert admin.post(API + "system/offsite/gdrive/client/delete", json={}).status_code == 400
    assert admin.put(API + "system/offsite/schedules/abc", json={"s3": True}).status_code == 400
    r = admin.put(API + "system/cloudflare", json={"zone": "", "token": ""})
    assert r.status_code == 400 and admin.get(API + "system/cloudflare").json()["values"]["checked"] == "no"


def test_monitoring_and_house(admin, monkeypatch):
    assert admin.put(API + "system/monitoring", json={"enrolled": "yes"}).status_code == 400
    con = db.connect()
    try:
        con.execute("INSERT INTO house_checks (job, title, expr, reason, at, by) VALUES ('node', 'Disk full', 'up', 'trend', 1, 'model')")
        con.commit()
    finally:
        con.close()
    monkeypatch.setattr(services, "apply_self", lambda con, app, msg: "skipped in tests")
    items = admin.get(API + "system/house").json()["items"]
    assert [(i["title"], i["facts"]["state"]) for i in items] == [("Disk full", "proposed")]
    hid = items[0]["id"]
    assert admin.post(API + f"system/house/{hid}/maybe", json={}).status_code == 404
    assert admin.post(API + "system/house/ask", json={"scope": "most"}).status_code == 400
    r = admin.post(API + f"system/house/{hid}/accept", json={})
    assert r.status_code == 200, r.text
    assert admin.get(API + "system/house").json()["items"][0]["facts"]["state"] == "accepted"
