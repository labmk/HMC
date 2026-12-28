"""Apps of a restored HMC come back with their data (app/away.py, docs/architecture.md)."""
import json

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import attention, away, catalogue, config, db, keys, ops, registry, restore, vault
from conftest import ADMIN
from test_restore import KEY_NEW, KEY_OLD
from test_setup_apps import JWKS, LABEL, REPO, FakeAgent

PICK = {"kind": "mega", "repo": "tGN5YtWH", "snapshot": "4c318a92", "time": 1792454400, "size": 8491159}


def _old_host(con, app="hmtree", product=None, label=None, **own):
    """An app as the old HMC held it: its row, its manifest with the operator's `own` settings."""
    base = catalogue.manifest(LABEL, app, REPO + "hmtree:v2000", 8205, {"keys": [{"kid": "old"}]})
    m = {**base, **own, "env": {**base["env"], **own.get("env", {})}}
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at, product, label) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)", (app, label or "HMTree", "http://10.0.0.1:8205", f"/{app}", "{}",
                                                 "enrolled", "{}", 1, product, label))
    ops.save_settings(con, app, manifest=m, baseline=base)
    con.execute("INSERT INTO access(app, handle, level, applied, at) VALUES (?,?,?,1,1)", (app, "anna", "write"))


@pytest.fixture
def host(admin, monkeypatch):
    fake, h = FakeAgent(), {"client": admin, "deployed": [], "state": "ok", "restored": []}
    h["agent"] = fake
    monkeypatch.setattr(catalogue.agent, "call", fake)
    monkeypatch.setattr(catalogue, "port_answers", lambda ip, port: False)

    def deploy(app, manifest, secrets, who, baseline=None, seed=None):
        h["deployed"].append({"app": app, "manifest": manifest, "baseline": baseline, "seed": seed})
        op = ops._start(app, "deploy", who, None, manifest["image"])
        ops._set(op, h["state"], "deployed")
        return op

    def enroll(con, who, app, upstream):
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES (?,?,?,?,?,?,?,?)", (app, "HMTree", upstream, f"/{app}", "{}", "enrolled", "{}", 1))
        return True, {}
    monkeypatch.setattr(ops, "deploy", deploy)
    monkeypatch.setattr(registry, "enroll", enroll)
    monkeypatch.setattr(ops, "route", lambda app, who, m: "router loaded")
    monkeypatch.setattr(catalogue.offsite, "restorable", lambda con: {"hmtree": PICK, "hmtreeanna": PICK})
    monkeypatch.setattr(catalogue.offsite, "restore_into",
                        lambda con, app, pick, who: h["restored"].append(app) or f"hmc-{app}-1")
    return h


def _db(f):
    con = db.connect()
    try:
        return f(con)
    finally:
        con.close()


def test_put_away_frees_the_name_and_keeps_what_people_decided(host):
    def go(con):
        _old_host(con, env={"HMTREE_DB": "/data/other.sqlite"}, shared=[{"name": "models", "mount": "/m", "readonly": True}])
        ops.save_settings(con, "handmade", manifest={"image": "example.org/x/handmade:v1"})
        con.execute("INSERT INTO service_enroll(app, fold, at, by) VALUES ('hmtree', 'backup', 1, 'x')")
        assert away.put_away(con) == ["hmtree"]                 # nothing can install `handmade` here
        assert catalogue.taken(con) & {"hmtree", "handmade"} == {"handmade"}
        row = away.get(con, "hmtree")
        assert json.loads(row["overrides"]) == {"env": {"HMTREE_DB": "/data/other.sqlite"}}    # not `shared`
        assert row["product"] == "hmtree" and row["port"] == 8205
        assert con.execute("SELECT level FROM access WHERE app='hmtree' AND handle='anna'").fetchone()[0] == "write"
        assert con.execute("SELECT COUNT(*) FROM service_enroll").fetchone()[0] == 0
        assert [i["key"] for i in away.attention_items(con)] == ["away"]
        assert "away" in {i["key"] for i in attention.items(con)}
    _db(go)


def test_the_product_of_an_app_from_before_instances_is_its_image(host):
    def go(con):
        _old_host(con, "familytree")
        away.put_away(con)
        assert away.get(con, "familytree")["product"] == "hmtree"
    _db(go)


def test_the_install_brings_settings_name_port_and_data_back(host):
    def go(con):
        _old_host(con, "hmtreeanna", "hmtree", "Anna's tree", env={"HMTREE_DB": "/data/other.sqlite"},
                  ports=[{"container": 8000, "host": 8205}, {"container": 2525, "host": 2525}])
        away.put_away(con)
    _db(go)
    line = catalogue.install_one("hmtree", {}, ADMIN, JWKS, None, "hmtreeanna", None, True)
    assert line == "hmtreeanna: deployed and enrolled; router loaded; data back from the copy", line
    d = host["deployed"][0]
    assert d["seed"] == "hmc-hmtreeanna-1" and host["restored"] == ["hmtreeanna"]
    assert d["manifest"]["env"]["HMTREE_DB"] == "/data/other.sqlite"
    assert d["manifest"]["image"] == REPO + "hmtree:v2100"                         # today's, not the old one
    assert json.loads(d["manifest"]["env"]["HMTREE_HMC_JWKS"]) == JWKS             # this HMC's key
    assert d["manifest"]["ports"] == [{"container": 8000, "host": 8205}, {"container": 2525, "host": 2525}]
    assert d["baseline"]["env"]["HMTREE_DB"] == "/data/hmtree.sqlite"              # so an update keeps the setting
    def after(con):
        assert registry.get(con, "hmtreeanna")["name"] == "Anna's tree"
        assert away.rows(con) == [] and away.attention_items(con) == []
        assert con.execute("SELECT level FROM access WHERE app='hmtreeanna' AND handle='anna'").fetchone()[0] == "write"
    _db(after)


def test_a_failed_install_leaves_it_waiting(host):
    _db(lambda con: (_old_host(con), away.put_away(con)))
    host["state"] = "failed"
    assert "deploy failed" in catalogue.install_one("hmtree", {}, ADMIN, JWKS, None, "hmtree", None, True)
    assert _db(lambda con: [r["app"] for r in away.rows(con)]) == ["hmtree"]


def test_no_snapshot_no_deploy(host, monkeypatch):
    _db(lambda con: (_old_host(con), away.put_away(con)))
    monkeypatch.setattr(catalogue.offsite, "restorable", lambda con: {})
    line = catalogue.install_one("hmtree", {}, ADMIN, JWKS, None, "hmtree", None, True)
    assert line == "hmtree: not deployed: no opened copy holds a snapshot of its data" and not host["deployed"]


def test_page_menu_and_api_offer_each_waiting_app(host, monkeypatch):
    _db(lambda con: (_old_host(con), _old_host(con, "hmtreeanna", "hmtree", "Anna's tree"), away.put_away(con)))
    c, got = host["client"], []
    page = c.get("/_hmc/registry/catalogue/hmtree").text
    assert page.count('name="restore" value="1" checked') == 2 and "Anna&#x27;s tree" in page
    assert 'name="name" value="hmtree"' in page and 'name="name" value="hmtreeanna"' in page
    monkeypatch.setattr(web, "_apply_apps", lambda who, chosen: got.extend(chosen))
    r = c.post("/_hmc/registry/catalogue/hmtree/install", data={"name": "hmtreeanna", "restore": "1"},
               follow_redirects=False)
    assert r.status_code == 303 and got == [("hmtree", {}, "hmtreeanna", None, True)]
    from app import menu
    nodes = {n["id"].rsplit("/", 1)[1]: n for n in _db(lambda con: menu.product_nodes(con, "hmtree", ADMIN))}
    assert [f["key"] for f in nodes["back"]["form"]] == ["name", "restore"]
    assert nodes["back"]["form"][0]["choices"] == ["hmtree", "hmtreeanna"]
    r = c.post("/_hmc/registry/catalogue/hmtree/forget", data={"name": "hmtreeanna"}, follow_redirects=False)
    assert r.status_code == 303
    def after(con):
        assert [r["app"] for r in away.rows(con)] == ["hmtree"]
        assert con.execute("SELECT COUNT(*) FROM access WHERE app='hmtreeanna' AND handle='anna'").fetchone()[0] == 0
    _db(after)


def test_every_sealed_value_opens_under_the_new_key(admin, monkeypatch):
    monkeypatch.setattr(config, "SECRETS_KEY", KEY_OLD)
    def go(con):
        keys.hold(con, "ward", "admin", "admin-synthetic", "test")
        con.execute("INSERT INTO app_values(app, key, secret_enc, set_at, set_by) VALUES ('hmtree','k',?,1,'x')",
                    (vault.seal("appval:hmtree:k", "value-synthetic"),))
        monkeypatch.setattr(config, "SECRETS_KEY", KEY_NEW)
        assert keys.held(con, "ward", "admin") is None
        opened, total = restore._reseal(con, KEY_OLD)
        assert opened == total >= 2
        assert keys.held(con, "ward", "admin") == "admin-synthetic"
        enc = con.execute("SELECT secret_enc FROM app_values WHERE app='hmtree'").fetchone()[0]
        assert vault.open_("appval:hmtree:k", enc) == "value-synthetic"
    _db(go)
