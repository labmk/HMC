"""App state (contract 2.0 §4, app/appstate.py): every enrolled app pulls its values and people from
HMC with its own key; HMC's Settings page writes HMC's rows, not the app."""
import base64
import json
import threading
import time

import pytest

from conftest import ADMIN, login
from test_menu import app_sections

SETTINGS = [{"key": "units", "layer": "instance", "type": "enum", "choices": ["metric", "imperial"],
             "default": "metric", "label": "Units"},
            {"key": "bot_token", "layer": "instance", "type": "secret", "label": "Bot token"},
            {"key": "limit", "layer": "instance", "type": "int", "default": 5, "label": "Limit"}]


@pytest.fixture
def pulled(admin, monkeypatch):
    """hmtrip at 2.0, enrolled, the admin its admin, and a key minted for it."""
    from app import appstate, config, db
    monkeypatch.setattr(config, "SECRETS_KEY", b"k" * 32)
    doc = {"contract": "2.0", "app": "hmtrip", "name": "HMTrip", "version": "1", "base_path": "/hmtrip",
           "settings": SETTINGS}
    con = db.connect()
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES ('hmtrip','HMTrip','http://127.0.0.1:9/hmtrip/','/hmtrip',?, 'enrolled', '{}', 0)",
                (json.dumps(doc),))
    con.execute("INSERT INTO access(app, handle, level, at, applied) VALUES ('hmtrip', ?, 'admin', 0, 1)", (ADMIN,))
    key = appstate.mint(con, "hmtrip")
    con.close()
    return admin, {"Authorization": "Bearer " + key}


def test_state_needs_the_apps_own_key(pulled):
    c, auth = pulled
    assert c.get("/_hmc/api/app/state").status_code == 401
    assert c.get("/_hmc/api/app/state", headers={"Authorization": "Bearer hma_" + "x" * 43}).status_code == 401
    tok = login(c)["access_token"]
    assert c.get("/_hmc/api/app/state", headers={"Authorization": "Bearer " + tok}).status_code == 401
    r = c.get("/_hmc/api/app/state", headers=auth)
    assert r.status_code == 200 and r.headers["etag"] == f'"{r.json()["version"]}"'
    assert r.json()["settings"] == {"units": "metric", "bot_token": None, "limit": 5}
    assert [(p["handle"], p["level"]) for p in r.json()["people"]] == [(ADMIN, "admin")]
    assert c.get("/_hmc/api/app/state", headers={**auth, "If-None-Match": r.headers["etag"]}).status_code == 304


def test_a_new_key_retires_the_one_before_once_used(pulled):
    from app import appstate, db
    c, old = pulled
    con = db.connect()
    new = {"Authorization": "Bearer " + appstate.mint(con, "hmtrip")}
    con.close()
    assert c.get("/_hmc/api/app/state", headers=old).status_code == 200     # the old pod still serves
    assert c.get("/_hmc/api/app/state", headers=new).status_code == 200
    assert c.get("/_hmc/api/app/state", headers=old).status_code == 401


CFG = "/_hmc/api/registry/hmtrip/settings/config"


def test_the_configuration_node_names_the_settings_routes(pulled):
    c, _ = pulled
    app = app_sections("hmtrip")
    by = {c["id"]: c for g in app["children"] for c in [g, *g.get("children", [])]}
    node = by["apps/hm/hmtrip/app/configuration"]
    assert node["schema"] == "registry/{app}/settings/schema?place=app"
    assert node["config"] == "registry/{app}/settings/config?place=app"
    # the secret is a plugin setting: it has its own node, in Secrets and plugins
    assert by["apps/hm/hmtrip/plugins/configuration"]["config"] == "registry/{app}/settings/config?place=plugins"


def test_settings_schema_is_the_declared_items(pulled):
    c, _ = pulled
    r = c.get("/_hmc/api/registry/hmtrip/settings/schema")
    assert r.status_code == 200 and r.json() == {"schema": "hm-settings/1", "settings": SETTINGS}
    assert c.get("/_hmc/api/registry/nope/settings/schema").status_code == 404
    c.cookies.clear()
    assert c.get("/_hmc/api/registry/hmtrip/settings/schema").status_code == 401


def test_settings_config_reads_values_with_source_and_never_a_secret(pulled):
    c, _ = pulled
    v = c.get(CFG).json()["values"]
    assert v["units"]["value"] == "metric" and v["units"]["source"] == "default" and v["units"]["ref"] is None
    assert v["bot_token"] == {"owner": "hmc", "ref": None, "source": "default", "set": False, "fp": None}
    r = c.put(CFG, json={"units": {"value": "imperial"}, "bot_token": {"value": "t-123"}})
    assert r.status_code == 200, r.text
    v = r.json()["values"]
    assert v["units"] == {"owner": "hmc", "ref": None, "source": "page", "value": "imperial"}
    assert v["bot_token"]["set"] is True and len(v["bot_token"]["fp"]) == 12 and "value" not in v["bot_token"]
    assert "t-123" not in r.text and "pushed" not in r.json()
    assert c.get(CFG).json() == r.json()


def test_settings_config_put_is_all_or_nothing(pulled):
    from app import db
    c, auth = pulled
    for bad in ({"nope": {"value": 1}}, {"units": {"value": "furlongs"}}, {"limit": {"value": "5"}}, {}, {"units": 1}):
        assert c.put(CFG, json={"limit": {"value": 8}, **bad} if bad else bad).status_code == 400, bad
    assert c.get("/_hmc/api/app/state", headers=auth).json()["settings"]["limit"] == 5
    con = db.connect()
    assert con.execute("SELECT COUNT(*) FROM app_values").fetchone()[0] == 0
    con.close()


def test_a_household_value_is_held_by_hmc_and_not_set_per_app(pulled):
    """4.02.0: a central-ref item is HMC's to hold (central.HELD); the app's config refuses it."""
    from app import central
    c, auth = pulled
    con = __import__("app.db", fromlist=["db"]).connect()
    con.execute("UPDATE apps SET contract=json_set(contract, '$.settings', json(?)) WHERE app='hmtrip'",
                (json.dumps(SETTINGS + [{"key": "theme", "layer": "instance", "type": "enum", "ref": "hm/theme",
                                         "choices": ["auto", "light", "dark"], "label": "Theme"}]),))
    con.execute("INSERT INTO refs(id, kind, fields_json, updated_at) VALUES ('hm/theme','hm','{\"value\": \"auto\"}',0)")
    central.hold_household(con, "hmc", "hmtrip")
    con.close()
    assert c.get("/_hmc/api/app/state", headers=auth).json()["settings"]["theme"] == "auto"
    assert "theme" not in c.get(CFG).json()["values"]
    for entry in ({"ref": "hm/theme"}, {"release": True}, {"value": "dark"}):
        assert c.put(CFG, json={"theme": entry}).status_code == 400


def test_settings_page_writes_hmcs_rows(pulled):
    c, auth = pulled
    v0 = c.get("/_hmc/api/app/state", headers=auth).json()["version"]
    page = c.get("/_hmc/admin/apps/hmtrip")
    assert page.status_code == 200 and "Units" in page.text and "Bot token" in page.text
    # every declared item has its input: until 4.05.0 each one read "managed by HMC" and had
    # none, so nothing could be typed; this test posted past the page
    for key in ("units", "limit", "bot_token"):
        assert f'name="value:{key}"' in page.text, key
    assert "managed by HMC" not in page.text
    r = c.post("/_hmc/admin/apps/hmtrip", data={"value:units": "imperial", "value:limit": "9",
                                                "value:bot_token": "t-9"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("m=saved"), r.headers["location"]
    st = c.get("/_hmc/api/app/state", headers=auth).json()
    assert st["version"] != v0 and st["settings"] == {"units": "imperial", "bot_token": "t-9", "limit": 9}
    assert "t-9" not in c.get("/_hmc/admin/apps/hmtrip").text


def test_settings_page_renders_help_and_saves_both_checkbox_states(pulled):
    from app import db, pages

    c, auth = pulled
    setting = {"key": "terms", "type": "bool", "layer": "instance", "label": "Accept terms",
               "help": 'Read https://example.test/terms?a=1&b=2. <b>Text</b> http://example.test javascript:alert(1)'}
    con = db.connect()
    con.execute("UPDATE apps SET contract=json_set(contract, '$.settings', json(?)) WHERE app='hmtrip'",
                (json.dumps(SETTINGS + [setting]),))
    path = "/_hmc/admin/apps/hmtrip?place=app"
    page = c.get(path).text
    assert '<a href="https://example.test/terms?a=1&amp;b=2" rel="noopener">' in page
    assert '<a href="http://example.test"' not in page and 'href="javascript:' not in page
    assert "&lt;b&gt;Text&lt;/b&gt;" in page
    assert 'name="value:terms" value="true"> Accept terms</label>' in page

    base = {"checkbox:terms": "1", "value:units": "metric", "value:limit": "5"}
    c.post(path, data=base)
    assert c.get("/_hmc/api/app/state", headers=auth).json()["settings"]["terms"] is None
    c.post(path, data={**base, "value:terms": "true"})
    con.execute("UPDATE app_values SET set_at=1 WHERE key='terms'")
    stored = con.execute("SELECT set_by, set_at FROM app_values WHERE key='terms'").fetchone()
    assert stored["set_by"] == ADMIN
    page = c.get(path).text
    assert 'name="value:terms" value="true" checked>' in page
    assert f'Checked by {ADMIN} on {pages._when(stored["set_at"])}' in page

    c.post(path, data={**base, "value:terms": "true"})
    c.post(path, data={"value:units": "metric"})
    assert [r["key"] for r in con.execute("SELECT key FROM app_values")] == ["terms"]
    assert con.execute("SELECT set_by, set_at FROM app_values WHERE key='terms'").fetchone() == stored
    assert c.get("/_hmc/api/app/state", headers=auth).json()["settings"]["terms"] is True
    c.post(path, data=base)
    assert c.get("/_hmc/api/app/state", headers=auth).json()["settings"]["terms"] is False
    assert "Checked by" not in c.get(path).text
    con.close()


def test_a_secret_is_refused_without_a_secrets_key(pulled, monkeypatch):
    from app import config
    c, auth = pulled
    monkeypatch.setattr(config, "SECRETS_KEY", None)
    r = c.put(CFG, json={"bot_token": {"value": "t"}})
    assert r.status_code == 400 and "secrets key" in r.json()["error"]


def test_the_import_route_is_gone(pulled):
    c, auth = pulled
    assert c.post("/_hmc/api/app/import", headers=auth, json={"settings": {"units": "metric"}}).status_code in (404, 405)


def test_long_poll_answers_on_the_change(pulled):
    from app import appstate, db
    c, auth = pulled
    tag = c.get("/_hmc/api/app/state", headers=auth).headers["etag"]
    t0 = time.monotonic()
    assert c.get("/_hmc/api/app/state?wait=1", headers={**auth, "If-None-Match": tag}).status_code == 304
    assert time.monotonic() - t0 >= 0.9

    def change():
        time.sleep(0.5)
        con = db.connect()
        appstate.store(con, ADMIN, "hmtrip", SETTINGS, {"limit": 7})
        con.close()
    threading.Thread(target=change).start()
    t0 = time.monotonic()
    r = c.get("/_hmc/api/app/state?wait=20", headers={**auth, "If-None-Match": tag})
    assert r.status_code == 200 and r.json()["settings"]["limit"] == 7 and time.monotonic() - t0 < 5


def test_a_long_poll_held_on_purpose_is_not_a_slow_request(pulled, monkeypatch, capsys):
    from app import web
    c, auth = pulled
    tag = c.get("/_hmc/api/app/state", headers=auth).headers["etag"]
    monkeypatch.setattr(web, "SLOW_REQUEST", 0.5)
    capsys.readouterr()
    assert c.get("/_hmc/api/app/state?wait=2", headers={**auth, "If-None-Match": tag}).status_code == 304
    assert "slow request" not in capsys.readouterr().out


def test_token_carries_the_apps_levels(pulled):
    c, _ = pulled
    tok = login(c)["access_token"]
    part = tok.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    assert claims["apps"] == {"hmtrip": "admin"}
    # A token HMC signs for a call on the person's behalf (a routed upload) carries it too:
    # hmedia 7.00.0 answered every routed upload 403 without it (2026-12-01).
    from app import web
    part = web._issue(ADMIN).split(".")[1]
    assert json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["apps"] == {"hmtrip": "admin"}
    part = web._issue("hmc").split(".")[1]
    assert "apps" not in json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def test_people_column_needs_no_app_call(pulled):
    """A level set on People is applied at once: the app has no admin.users to take it."""
    from app import access, db, registry
    con = db.connect()
    con.execute("INSERT INTO users(handle, display, pw_hash, created) VALUES ('anna', 'Anna', 'x', 0)")
    problem = access.set_level(con, ADMIN, registry.get(con, "hmtrip"), "anna", "user")
    row = con.execute("SELECT applied FROM access WHERE app='hmtrip' AND handle='anna'").fetchone()
    con.close()
    assert problem is None and row["applied"] == 1
    c, auth = pulled
    assert ("anna", "user") in [(p["handle"], p["level"]) for p in c.get("/_hmc/api/app/state", headers=auth).json()["people"]]


def test_manifest_slot_and_key_for():
    from app import appstate
    m = {"image": "x", "env": {"HMTRIP_HMC_JWKS": "{}"}}
    w = appstate.with_key(m)
    assert w["resources"]["hmc_key"] == {"env": "HMTRIP_HMC_APP_KEY"} and "HMTRIP_HMC_URL" in w["env"]
    assert appstate.with_key(w) == w and appstate.with_key({"image": "grafana"}) == {"image": "grafana"}
    assert appstate.key_for("hmtrip", {"image": "x"}) == {}


def test_a_household_value_held_reaches_state_and_follows_the_ref(pulled):
    from app import central, db, registry
    c, auth = pulled
    con = db.connect()
    row = registry.get(con, "hmtrip")
    doc = json.loads(row["contract"])
    doc["settings"].append({"key": "theme", "layer": "instance", "type": "enum", "ref": "hm/theme",
                            "choices": ["auto", "light", "dark"], "label": "Theme"})
    con.execute("UPDATE apps SET contract=? WHERE app='hmtrip'", (json.dumps(doc),))
    con.execute("INSERT INTO refs(id, kind, fields_json, updated_at) VALUES ('hm/theme','hm','{\"value\": \"dark\"}',0)")
    central.create_holding(con, ADMIN, "hmtrip", "theme", "hm/theme")
    con.execute("UPDATE refs SET fields_json='{\"value\": \"light\"}' WHERE id='hm/theme'")
    con.close()
    assert c.get("/_hmc/api/app/state", headers=auth).json()["settings"]["theme"] == "light"


def test_a_gateway_app_takes_every_provider_for_a_generative_purpose():
    """contract 2.27 §10: HMC makes the call, so an app's own list of backends refuses nothing
    (HMTrip refused Claude for its questions, 2026-12-22). Embeddings and OCR keep the app's list."""
    from app import appstate
    ask = {"key": "ai_ask", "type": "purpose", "ref": "ai/text.ask", "choices": ["ollama", "openai"]}
    bare = {"key": "ai_label", "type": "purpose", "ref": "ai/text.label"}
    emb = {"key": "ai_embed", "type": "purpose", "ref": "ai/embed.text", "choices": ["ollama"]}
    doc = {"ai": {"gateway": True}, "settings": [ask, bare, emb]}
    got = {x["key"]: x["choices"] for x in appstate.declared(doc)}
    assert got == {"ai_ask": appstate.GATEWAY_BACKENDS, "ai_label": appstate.GATEWAY_BACKENDS, "ai_embed": ["ollama"]}
    value = {"backend": "anthropic", "model": "claude-x"}
    assert appstate.value_error(next(x for x in appstate.declared(doc) if x["key"] == "ai_ask"), value) is None
    assert appstate.declared({"settings": [ask]})[0]["choices"] == ["ollama", "openai"]    # its own calls
    assert ask["choices"] == ["ollama", "openai"]                                         # the document stands
