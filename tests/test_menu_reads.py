"""Contract 1.24 (HMC#301, from hmobile#140): the menu forms read what is set, a catalogue app
HMC deployed has Backup and Keys, and an app's §6 config through HMC carries the household
values it may take (`refs`) and what HMC holds (`held`), and holds a key on `{"ref"}` as the web
chooser does. Every ref is checked before anything is written."""
import json

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import appstate, catalogue, central, db, registry
from conftest import ADMIN, enroll_app
from test_keys import sealed, step  # noqa: F401  (fixtures)
from test_catalogue_install import house  # noqa: F401  (the fixture)
from test_menu import API, member, nodes
from test_person_api import H, _bearer
from test_secrets_ui import wait_idle

import hmcontract


def test_catalogue_app_has_backup_and_keys(house, sealed, step):
    catalogue.install_entry("grafana", ADMIN)
    c = house["client"]
    tok = _bearer(c)
    c.cookies.clear()
    body = c.get(API + "menu/apps/grafana", headers=H(tok)).json()
    assert hmcontract.menu_children_errors(body, "apps/catalogue/grafana") == []
    ids = {n["id"][len("apps/catalogue/grafana/"):] for n in nodes(body["children"])}
    assert {"backup/on", "backup/schedule", "backup/state", "plugins/keys", "plugins/keys/state",
            "plugins/keys/create"} <= ids, ids
    assert "observability/monitoring" not in ids and "web/public-name" not in ids
    assert c.get(API + "registry/grafana/backup", headers=H(tok)).json() == {"values": {"enrolled": False}}
    assert c.get(API + "registry/grafana/backup/schedule", headers=H(tok)).json() == {"values": {"yaml": ""}}
    assert c.get(API + "registry/grafana/backup/state", headers=H(tok)).json()["values"]["cron"] == "not backed up"
    keys = c.get(API + "ops/apps/grafana/keys", headers=H(tok)).json()["values"]
    assert keys["admin"].startswith("held, ") and keys["key"].startswith("held, ")
    assert "glsa" not in str(keys)
    # Create key: 202 {op}, the step runs again and the op closes ok
    before = len(step["calls"])
    r = c.post(API + "ops/apps/grafana/key", headers=H(tok), json={})
    assert r.status_code == 202, r.text
    wait_idle("grafana")
    assert len(step["calls"]) == before + 1
    con = db.connect()
    try:
        assert con.execute("SELECT state FROM ops WHERE id=?", (r.json()["op"],)).fetchone()["state"] == "ok"
    finally:
        con.close()
    # prometheus declares no key: no node, and the routes answer 404
    prom = {n["id"] for n in nodes(c.get(API + "menu/apps/prometheus", headers=H(tok)).json()["children"])}
    assert "apps/catalogue/prometheus/keys" not in prom and "apps/catalogue/prometheus/backup" in prom
    assert c.get(API + "ops/apps/prometheus/keys", headers=H(tok)).status_code == 404
    itok = member(c, tok)
    for path in ("registry/grafana/backup", "registry/grafana/backup/schedule", "ops/apps/grafana/keys"):
        assert c.get(API + path, headers=H(itok)).status_code == 404, path
    assert c.post(API + "ops/apps/grafana/key", headers=H(itok), json={}).status_code == 404


SCHEMA = {"schema": "hm-settings/1", "settings": [
    {"key": "openai_key", "layer": "instance", "type": "secret", "ref": "llm", "label": "OpenAI key"},
    {"key": "units", "layer": "instance", "type": "enum", "choices": ["metric", "imperial"], "default": "metric",
     "label": "Units"}]}


def test_household_values_through_hmc(admin, mock_hmc, sealed):
    tok = _bearer(admin)
    assert enroll_app("demo", f"{mock_hmc}/demo/")[0]
    con = db.connect()
    try:       # the app's stored document is what HMC reads: two settings, one of them a secret
        doc = json.loads(registry.get(con, "demo")["contract"])
        doc["settings"] = SCHEMA["settings"]
        con.execute("UPDATE apps SET contract=? WHERE app='demo'", (json.dumps(doc),))
    finally:
        con.close()
    con = db.connect()
    try:
        central.upsert_ref(con, ADMIN, "llm/openai", {}, "sk-household")
        central.hold_household(con, ADMIN, "demo")     # what enroll, update and start do
    finally:
        con.close()
    # 4.02.0: the OpenAI key is HMC Settings' alone, never read or set through the app's config
    for place in ("", "?place=plugins", "?place=app"):
        cfg = admin.get(API + "registry/demo/settings/config" + place, headers=H(tok)).json()
        assert "openai_key" not in cfg["values"] and cfg["refs"] == {} and "sk-household" not in str(cfg)
    for entry in ({"ref": "llm/openai"}, {"value": "sk-other"}, {"release": True}):
        r = admin.put(API + "registry/demo/settings/config", headers=H(tok),
                      json={"units": {"value": "imperial"}, "openai_key": entry})
        assert r.status_code == 400, r.text
    r = admin.put(API + "registry/demo/settings/config", headers=H(tok), json={"units": {"value": "imperial"}})
    assert r.status_code == 200 and r.json()["values"]["units"]["value"] == "imperial"
    con = db.connect()
    try:       # contract 2.21: the app holds no provider key, the gateway calls with it
        assert appstate.state(con, registry.get(con, "demo"))["settings"]["openai_key"] is None
    finally:
        con.close()


def test_the_hm_forms_read_what_is_set(admin, mock_hmc, monkeypatch):
    tok = _bearer(admin)
    enroll_app("demo", f"{mock_hmc}/demo/")
    assert admin.get(API + "registry/demo/public-name", headers=H(tok)).json() == {"values": {"label": ""}}
    assert admin.patch(API + "registry/demo", headers=H(tok), json={"label": "Notes"}).status_code == 200
    assert admin.get(API + "registry/demo/public-name", headers=H(tok)).json() == {"values": {"label": "Notes"}}
    assert admin.get(API + "registry/demo/monitoring", headers=H(tok)).json() == {"values": {"enrolled": False}}
    assert admin.get(API + "registry/demo/backup", headers=H(tok)).json() == {"values": {"enrolled": False}}
    body = admin.get(API + "menu/apps/demo", headers=H(tok)).json()
    for n in nodes(body["children"]):
        if n["kind"] == "form" and "read" in n:
            got = admin.get(API + n["read"].replace("{app}", "demo"), headers=H(tok)).json()["values"]
            assert set(got) <= {x["key"] for x in n["form"]}, n["id"]
    itok = member(admin, tok)
    assert admin.get(API + "registry/demo/public-name", headers=H(itok)).status_code == 404
