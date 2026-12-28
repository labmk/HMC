"""The apps page of the first setup (S8 Part C2, app/catalogue.py): the label read and checked
with the vendored hmkit reader, the house's half added, the install chain, the page and the
headless key."""
import json

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import agent, catalogue, config, db, onboard, ops, registry
from conftest import ADMIN, ADMIN_PW, login, setup_admin

REPO = "ghcr.io/labmk/"
LABEL = {"contract": "1.4", "name": "hmtree", "port": 8000, "health": "/healthz",
         "env": {"HMTREE_DB": "/data/hmtree.sqlite", "HMTREE_PASSKEY_RP": "{host}",
                 "HMTREE_URL": "{origin}{base}"},
         "secrets": [{"name": "HMTREE_KEY", "generate": True},
                     {"name": "HMTREE_HOOK", "optional": True}],
         "volumes": [{"name": "data", "mount": "/data"}, {"name": "config", "mount": "/config"}],
         "limits": {"memory": "512Mi"}, "run_as": 10142, "postgres": "17",
         "probe": {"exec": ["curl", "-fsS", "http://127.0.0.1:8000{base}/healthz"], "period": 30}}
JWKS = {"keys": [{"kid": "k1"}]}


class FakeAgent:
    def __init__(self, labels=None, tags=None):
        self.labels = labels if labels is not None else {"hmtree": json.dumps(LABEL)}
        self.tags = tags if tags is not None else {"hmtree": ["v2100", "v2093"], "hmtrip": ["v2044"]}
        self.calls = []

    def __call__(self, who, verb, app=None, **kw):
        self.calls.append((verb, kw))
        if verb == "catalogue":
            return {"prefix": REPO, "apps": {
                n: {"repo": REPO + n, "tags": self.tags.get(n, []),
                    "error": None if n in self.tags else "unauthorized"} for n in kw["names"]}}
        if verb == "deploy_label":
            name = kw["image"].rsplit("/", 1)[1].split(":")[0]
            return {"image": kw["image"], "digest": "sha256:" + "a" * 64, "label": self.labels.get(name)}
        raise agent.Error(f"unexpected {verb}")


@pytest.fixture
def fake(monkeypatch):
    a = FakeAgent()
    monkeypatch.setattr(agent, "call", a)
    return a


def test_manifest_adds_the_house_half_last():
    m = catalogue.manifest(LABEL, "hmtree", REPO + "hmtree:v2100", 8200, JWKS)
    host = config.ORIGIN.split("//")[1]
    assert m["image"] == REPO + "hmtree:v2100" and m["ports"] == [{"container": 8000, "host": 8200}]
    assert m["env"]["HMTREE_PASSKEY_RP"] == host and m["env"]["HMTREE_URL"] == config.ORIGIN + "/hmtree"
    assert m["env"]["HMTREE_BASE_PATH"] == "/hmtree" and m["env"]["HMTREE_MANAGED_BY"] == "hmc"
    assert json.loads(m["env"]["HMTREE_HMC_JWKS"]) == JWKS and m["env"]["HMTREE_HMC_AUD"] == config.ORIGIN
    assert m["probe"]["exec"][-1] == "http://127.0.0.1:8000/hmtree/healthz" and m["probe"]["period"] == 30
    assert m["resources"] == {"postgres": {"version": "17"}, "hmc_key": {"env": "HMTREE_HMC_APP_KEY"}}
    assert m["env"]["HMTREE_HMC_URL"] == config.ORIGIN and m["run_as"] == 10142
    assert not {"rootful", "network", "shared"} & set(m)
    other = catalogue.manifest({**LABEL, "env_prefix": "HMEDIA"}, "hmeme", "x", 8201, JWKS)
    assert other["env"]["HMEDIA_BASE_PATH"] == "/hmeme" and other["probe"]["exec"][-1].endswith("/hmeme/healthz")


def test_secret_values():
    v = catalogue.secret_values(LABEL, {})
    assert set(v) == {"HMTREE_KEY"} and len(v["HMTREE_KEY"]) >= 40
    assert catalogue.secret_values(LABEL, {"HMTREE_HOOK": "h"})["HMTREE_HOOK"] == "h"
    need = {**LABEL, "secrets": [{"name": "HMTREE_TOKEN"}]}
    assert catalogue.needs(need) == [{"name": "HMTREE_TOKEN"}]
    with pytest.raises(ValueError, match="HMTREE_TOKEN is required"):
        catalogue.secret_values(need, {})


def test_label_is_checked_by_the_kit_reader(admin, fake):
    assert catalogue.label(ADMIN, REPO + "hmtree:v1")["name"] == "hmtree"
    with pytest.raises(ValueError, match="no hm.deploy label"):
        catalogue.label(ADMIN, REPO + "hmtrip:v1")
    fake.labels["hmtree"] = "{not json"
    with pytest.raises(ValueError, match="not JSON"):
        catalogue.label(ADMIN, REPO + "hmtree:v1")
    fake.labels["hmtree"] = json.dumps({**LABEL, "rootful": True})
    with pytest.raises(ValueError, match="rootful"):
        catalogue.label(ADMIN, REPO + "hmtree:v1")
    fake.labels["hmtree"] = json.dumps({**LABEL, "env": {"HMTREE_HMC_JWKS": "{}"}})
    with pytest.raises(ValueError, match="set by HMC"):
        catalogue.label(ADMIN, REPO + "hmtree:v1")


def test_install_one_deploys_enrolls_routes_and_grants(admin, fake, monkeypatch):
    seen = {}

    def deploy(app, manifest, secrets, who, baseline=None, seed=None):
        seen.update(app=app, manifest=manifest, secrets=secrets, baseline=baseline)
        op = ops._start(app, "deploy", who, None, manifest["image"])
        ops._set(op, "ok", "deployed")
        con = db.connect()
        ops.save_settings(con, app, manifest=manifest)
        con.close()
        return op

    def enroll(con, who, app, upstream):
        seen["upstream"] = upstream
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES (?,?,?,?,?,?,?,?)", (app, app, upstream, f"/{app}", "{}", "enrolled", "{}", 1))
        return True, {}
    monkeypatch.setattr(ops, "deploy", deploy)
    monkeypatch.setattr(registry, "enroll", enroll)
    monkeypatch.setattr(ops, "route", lambda app, who, m: "router loaded")
    line = catalogue.install_one("hmtree", {}, ADMIN, JWKS, lambda h: "tok")
    assert line == "hmtree: deployed and enrolled; router loaded", line
    assert seen["manifest"]["image"] == REPO + "hmtree:v2100"
    assert seen["manifest"]["ports"][0]["host"] == 8200 and seen["upstream"].endswith(":8200/hmtree/")
    assert seen["manifest"]["secrets"] == ["HMTREE_KEY"] and set(seen["secrets"]) == {"HMTREE_KEY"}
    assert seen["baseline"] == seen["manifest"]          # s6d: the label-built manifest is the baseline
    con = db.connect()
    # the installer is the app's admin: HMC's row, applied, nothing sent to the app (contract 2.0)
    r = con.execute("SELECT level, applied FROM access WHERE app='hmtree' AND handle=?", (ADMIN,)).fetchone()
    assert (r["level"], r["applied"]) == ("admin", 1)
    assert ops.settings(con, "hmtree")["health_path"] == "/hmtree/healthz"
    con.close()
    assert catalogue.install_one("hmtree", {}, ADMIN, JWKS, None) == "hmtree: already here, not deployed again"


def test_install_one_installs_an_instance_under_its_own_name(admin, fake, monkeypatch):
    """HMC#670: the product's image under the instance's name: its own route, port, data and admin."""
    seen = {}

    def deploy(app, manifest, secrets, who, baseline=None, seed=None):
        seen.update(app=app, manifest=manifest)
        op = ops._start(app, "deploy", who, None, manifest["image"])
        ops._set(op, "ok", "deployed")
        return op

    def enroll(con, who, app, upstream):
        seen["upstream"] = upstream
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES (?,?,?,?,?,?,?,?)", (app, "HMTree", upstream, f"/{app}", "{}", "enrolled", "{}", 1))
        return True, {}
    monkeypatch.setattr(ops, "deploy", deploy)
    monkeypatch.setattr(registry, "enroll", enroll)
    monkeypatch.setattr(ops, "route", lambda app, who, m: "router loaded")
    line = catalogue.install_one("hmtree", {}, ADMIN, JWKS, None, "hmtreeanna")
    assert line == "hmtreeanna: deployed and enrolled; router loaded", line
    assert seen["app"] == "hmtreeanna" and seen["manifest"]["image"] == REPO + "hmtree:v2100"
    assert seen["manifest"]["env"]["HMTREE_BASE_PATH"] == "/hmtreeanna" and seen["upstream"].endswith("/hmtreeanna/")
    con = db.connect()
    row = registry.get(con, "hmtreeanna")
    assert (row["product"], row["name"]) == ("hmtree", "HMTree · Anna")
    assert con.execute("SELECT level FROM access WHERE app='hmtreeanna' AND handle=?", (ADMIN,)).fetchone()["level"] == "admin"
    assert ops.settings(con, "hmtreeanna")["health_path"] == "/hmtreeanna/healthz"
    assert "HMTREE_DISPLAY_NAME" not in seen["manifest"]["env"]    # no product row to take a title from
    # installed from Zed's request (instreq): Zed gets admin on it too, and the request is done
    from app import accounts, instreq
    assert accounts.create(con, ADMIN, "zed", "Zed", "linden harbour copper lantern") is None
    rid, _ = instreq.create(con, "zed", "hmtree", "hmtreezed")
    instreq.decide(con, rid, ADMIN, "approved")
    con.close()
    line = catalogue.install_one("hmtree", {}, ADMIN, JWKS, None, "hmtreezed", "Zed's tree")
    con = db.connect()
    assert registry.get(con, "hmtreezed")["name"] == "Zed's tree"
    assert seen["manifest"]["env"]["HMTREE_DISPLAY_NAME"] == "Zed's tree"       # contract 2.23
    ops.save_settings(con, "hmtreezed", manifest=seen["manifest"])
    registry.rename(con, ADMIN, "hmtreezed", "Zed's forest")
    catalogue.display_env(con, "hmtreezed")
    assert ops.settings(con, "hmtreezed")["manifest"]["env"]["HMTREE_DISPLAY_NAME"] == "Zed's forest"
    assert catalogue.instances(con, "hmtree") == ["hmtreeanna", "hmtreezed"]
    assert con.execute("SELECT level FROM access WHERE app='hmtreezed' AND handle='zed'").fetchone()["level"] == "admin"
    assert instreq.get(con, rid)["state"] == "done"
    con.close()


def test_install_one_records_a_bad_label_as_a_failed_operation(admin, fake):
    line = catalogue.install_one("hmtrip", {}, ADMIN, JWKS, None)
    assert line.startswith("hmtrip: not deployed:") and "no hm.deploy label" in line
    con = db.connect()
    row = ops.history(con, "hmtrip", 1)[0]
    con.close()
    assert row["state"] == "failed" and "first setup" in row["detail"]


def test_free_port_skips_the_ports_in_use(admin, monkeypatch):
    con = db.connect()
    ops.save_settings(con, "hmart", manifest={"image": "x", "ports": [{"container": 1, "host": 8200}]})
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES ('hmbi','hmbi','http://10.0.0.1:8201/hmbi/','/hmbi','{}','enrolled','{}',1)")
    monkeypatch.setattr(catalogue, "port_answers", lambda host, port, **kw: False)   # not this host's ports
    assert catalogue.free_port(con) == 8202
    # an app HMC forgot (its data restored to an earlier day) still holds its port
    monkeypatch.setattr(catalogue, "port_answers", lambda host, port, **kw: port == 8202)
    assert catalogue.free_port(con) == 8203
    con.close()


def test_the_page_offers_what_is_not_here(client, fake, monkeypatch):
    setup_admin(client, flow_done=False)
    login(client)
    con = db.connect()
    onboard._put(con, ADMIN, onboard.FLOW, "apps")
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES ('hmbi','hmbi','http://10.0.0.1:8143/hmbi/','/hmbi','{}','enrolled','{}',1)")
    con.close()
    page = client.get("/_hmc/setup/apps").text
    assert "page 8 of 10" in page
    assert 'value="hmtree"' in page and "v2100" in page and 'value="hmtrip"' in page
    assert 'value="hmbi"' not in page                                # already here
    assert 'value="hmedia"' not in page and "refuses the apps user" in page   # listed, not offered
    started = []
    monkeypatch.setattr(catalogue, "install", lambda chosen, who, jwks, issue: started.append((chosen, who)) or True)
    r = client.post("/_hmc/setup/apps", data={"app": ["hmtree", "hmtrip"]}, follow_redirects=False)
    assert r.headers["location"] == "/_hmc/setup/modules" and onboard.step(db.connect()) == "modules"
    assert started == [([("hmtree", {}), ("hmtrip", {})], ADMIN)]
    r = client.post("/_hmc/setup/apps", data={"app": "evil"})
    assert r.status_code == 404 or "Not in the catalogue" in r.text


def test_why_names_the_registry_answer():
    assert catalogue._why({"error": "fetching tags list: name unknown"}) == "not published yet"
    assert catalogue._why({"tags": []}) == "not published yet"
    assert catalogue._why({"tags": ["v1"]}) is None


def test_the_page_says_when_the_catalogue_cannot_be_read(client, monkeypatch):
    def down(who, verb, app=None, **kw):
        raise agent.Error("no hmc.yaml: this HMC was not installed by hmc-install")
    monkeypatch.setattr(agent, "call", down)
    setup_admin(client, flow_done=False)
    login(client)
    con = db.connect()
    onboard._put(con, ADMIN, onboard.FLOW, "apps")
    con.close()
    page = client.get("/_hmc/setup/apps").text
    assert "cannot be read" in page and "hmc-install" in page and 'type="checkbox"' not in page


def test_headless_apps_key(client, fake, monkeypatch):
    started = []
    monkeypatch.setattr(catalogue, "install", lambda chosen, who, jwks, issue: started.append(chosen) or True)
    base = {"handle": ADMIN, "display": "M", "passphrase": ADMIN_PW}
    r = client.post("/_hmc/setup/api", json={**base, "apps": [{"name": "nope"}]})
    assert r.status_code == 400 and "apps" in r.json()["error"]
    r = client.post("/_hmc/setup/api", json={**base, "apps": [{"name": "hmtree"}, {"name": "hmtree"}]})
    assert r.status_code == 400
    r = client.post("/_hmc/setup/api", json={**base, "apps": [{"name": "hmtree", "secrets": {"HMTREE_HOOK": "h"}}]})
    assert r.status_code == 201 and r.json()["steps"]["apps"] == "started"
    assert started == [[("hmtree", {"HMTREE_HOOK": "h"})]]
