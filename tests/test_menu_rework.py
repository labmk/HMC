"""HMC#287: reachable inline app/settings controls and write-only secret lifecycle."""
import json
import time
from html.parser import HTMLParser

from app import db, ops, pages, settings
from conftest import ADMIN
from test_secrets_ui import host, wait_idle  # noqa: F401
from test_ops import state


def add_app(name="appx", schema=True, items=()):
    con = db.connect()
    doc = {"app": name, "name": "HM" + name, "version": "0.01.0", "contract": "2.0", "health": "healthz",
           "base_path": "/" + name, "settings": list(items)}
    con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) VALUES (?,?,?,?,?,?,?,?)",
                (name, "HM" + name, "http://127.0.0.1:9/", "/" + name, json.dumps(doc), "enrolled", "{}", int(time.time())))
    con.commit();con.close()


def test_registry_is_a_row_per_app_and_reads_none(admin, monkeypatch):
    from app import web
    add_app()
    calls=[]
    def parts(*args, **kwargs):
        calls.append(args[2]["app"])
        return {"status": pages.fold("Status and update", "ok")}
    monkeypatch.setattr(web, "_app_parts", parts)
    page=admin.get("/_hmc/registry").text
    assert 'id="app-appx" href="/_hmc/registry/appx"' in page and "data-panel-src" not in page
    assert "HM Apps" in page and "Catalogue Apps" in page and calls == []
    one=admin.get("/_hmc/registry/appx")
    assert one.status_code == 200 and calls == ["appx"]
    assert "Web access" in one.text and "Redeploy" not in one.text


def test_an_apps_page_rejects_a_non_admin(client):
    assert client.get("/_hmc/registry/appx",follow_redirects=False).status_code == 303


def test_configuration_moves_under_its_app(admin):
    add_app(items=[{"key": "units", "layer": "instance", "type": "string", "label": "Units"}])
    page = admin.get("/_hmc/registry/appx").text
    assert 'href="/_hmc/admin/apps/appx?place=app">Settings' in page
    assert "/_hmc/admin/apps/appx?place=plugins" not in page          # nothing placed there
    page=admin.get("/_hmc/settings").text
    assert "<summary>App settings" not in page and "/_hmc/admin/apps/appx" not in page


def test_quiet_hours_save_and_invalid_window_preserves_value(admin):
    data={"attention.key_hours":"6","attention.hour_max":"10","quiet_start":"22:00","quiet_end":"07:00"}
    assert admin.post("/_hmc/admin/alarms",data=data).status_code == 200
    assert settings.get("attention.quiet") == "22:00-07:00"
    bad=admin.post("/_hmc/admin/alarms",data={**data,"quiet_end":"22:00"})
    assert bad.status_code == 400 and settings.get("attention.quiet") == "22:00-07:00"
    assert 'name="quiet_start"' in bad.text and 'name="quiet_end"' in bad.text


def test_models_do_not_clear_endpoint_when_the_field_moves(admin):
    admin.post("/_hmc/admin/ai-tokens",data={"ollama":"http://localhost:11434"})
    assert admin.post("/_hmc/admin/models",data={}).status_code == 200
    assert settings.get("ai.ollama") == "http://localhost:11434"


def test_settings_routing_accepts_ingest_contract_without_optional_hints(admin):
    add_app(schema=False)
    con = db.connect()
    doc = json.loads(con.execute("SELECT contract FROM apps WHERE app='appx'").fetchone()[0])
    doc["ingest"] = {"url": "api/ingest", "accepts": ["image/*"]}
    con.execute("UPDATE apps SET contract=? WHERE app='appx'", (json.dumps(doc),))
    con.commit(); con.close()
    # HMC#516: Settings links to Routing; the board's To column says what each app takes.
    # 2.96.0: the row itself is the link, no fold holding an "Open Routing" button.
    page = admin.get("/_hmc/settings").text
    assert '<a class="foldsec foldlink" href="/_hmc/routing" data-node="settings/routing" id="menu-settings-routing">' in page and "Open Routing" not in page
    response = admin.get("/_hmc/routing")
    assert response.status_code == 200
    assert "Pending uploads" not in response.text and "Event feeds" not in response.text
    assert 'data-node="a:appx"' in response.text and "image/*" in response.text


def test_create_and_delete_secret_update_both_records_without_leaking_values(host):
    client=host.client
    value="synthetic-extra-secret-287"
    assert client.post("/_hmc/ops/hmdemo/secret",data={"action":"create","name":"EXTRA_KEY","value":value},follow_redirects=False).status_code == 303
    wait_idle()
    assert host.drv.secrets["hmdemo-secret"]["EXTRA_KEY"] == value
    con=db.connect();assert "EXTRA_KEY" in ops.settings(con,"hmdemo")["manifest"]["secrets"];con.close()
    assert value not in client.get("/_hmc/ops/hmdemo").text
    assert client.post("/_hmc/ops/hmdemo/secret",data={"action":"delete","name":"EXTRA_KEY"},follow_redirects=False).status_code == 303
    wait_idle()
    assert "EXTRA_KEY" not in host.drv.secrets["hmdemo-secret"]
    con=db.connect();assert "EXTRA_KEY" not in ops.settings(con,"hmdemo")["manifest"]["secrets"]
    assert value not in json.dumps([dict(row) for row in con.execute("SELECT * FROM audit")]);con.close()


def test_invalid_secret_creation_does_not_replace_existing_value(host):
    for name in ("API_KEY","bad name","", "A"*65):
        assert host.client.post("/_hmc/ops/hmdemo/secret",data={"action":"create","name":name,"value":"unwanted"}).status_code == 400
    assert host.drv.secrets["hmdemo-secret"]["API_KEY"] == "old-key"


def test_deletion_that_prevents_start_restores_value_and_declaration(host,monkeypatch):
    from app import agent
    old=agent.transport
    def transport(req,timeout):
        result=old(req,timeout)
        if req["verb"]=="status" and result["ok"] and "API_KEY" not in host.drv.secrets["hmdemo-secret"]:
            result["out"]["containers"][0]["state"]="exited"
        return result
    monkeypatch.setattr(agent,"transport",transport)
    operation=ops.secret_set("hmdemo","API_KEY","",ADMIN,action="delete")
    assert state(operation)["state"] == "rolled_back"
    assert host.drv.secrets["hmdemo-secret"]["API_KEY"] == "old-key"
    result=host.transport({"verb":"secret.status","app":"hmdemo"},30)
    assert "API_KEY" in result["out"]["names"]


def test_inline_network_saves_preserve_app_controls_and_rejected_draft(host):
    from test_ops import A
    from test_web_access import seed
    seed(host.cfg, "hmdemo")
    add_app("hmdemo", schema=False)
    client = host.client
    row = A.web_access_read(host.cfg, "hmdemo")
    data = {"revision": row["revision"], "source_ranges": "not-a-subnet", "return_to": "app"}
    refused = client.post("/_hmc/system/web-access/hmdemo", data=data)
    assert refused.status_code == 400
    assert "not-a-subnet</textarea>" in refused.text
    assert '<h2 class="hmc-part__title">Network exposure</h2>' in refused.text and "<h1>HMhmdemo: Web access" in refused.text
    assert A.web_access_read(host.cfg, "hmdemo")["revision"] == row["revision"]
    good = {**data, "source_ranges": "10.0.0.0/24"}
    saved = client.post("/_hmc/system/web-access/hmdemo", data=good, follow_redirects=False)
    assert saved.status_code == 303 and saved.headers["location"] == "/_hmc/ops/hmdemo/web?m=saved"
    assert "10.0.0.0/24</textarea>" in client.get(saved.headers["location"]).text
    stale = client.post("/_hmc/system/web-access/hmdemo", data=good)
    assert stale.status_code == 409 and 'policy changed' in stale.text


def test_inline_network_save_returns_to_the_app_not_its_policy_name(host):
    from test_ops import A
    from test_web_access import seed
    seed(host.cfg, "hmbckp")   # bckp's policy is hmbckp's: the fold sits on bckp's page
    row = A.web_access_read(host.cfg, "hmbckp")
    data = {"revision": row["revision"], "source_ranges": "10.0.0.0/24", "return_to": "app", "app": "bckp"}
    saved = host.client.post("/_hmc/system/web-access/hmbckp", data=data, follow_redirects=False)
    assert saved.status_code == 303 and saved.headers["location"] == "/_hmc/ops/bckp/web?m=saved"


def test_deleting_last_secret_allows_creating_another(host):
    for name in ("API_KEY", "DB_PASS"):
        operation = ops.secret_set("hmdemo", name, "", ADMIN, action="delete")
        assert state(operation)["state"] == "ok"
    assert host.drv.secrets["hmdemo-secret"] == {}
    operation = ops.secret_set("hmdemo", "NEW_KEY", "synthetic-value", ADMIN, action="create")
    assert state(operation)["state"] == "ok"
    assert host.drv.secrets["hmdemo-secret"] == {"NEW_KEY": "synthetic-value"}
