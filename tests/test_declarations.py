"""Declarations (hm#325 step 1, docs/architecture.md): export, plan and apply. An export
planned against itself changes nothing; a secret value never appears; app changes apply through
the operations the pages use (Update, the Deployment save, the edge fold, the catalogue install)."""
import json

from app import agent, catalogue, db, declare, edge, ops, settings, web
from test_menu import settings_menu
from test_person_api import H, _bearer
from conftest import section

D = "/_hmc/api/declarations"


def test_export_round_trips_and_holds_no_secret(admin, monkeypatch):
    tok = _bearer(admin)
    admin.put("/_hmc/api/settings/config", headers=H(tok),
              json={"routing_max_mb": {"value": 512}, "theme": {"value": "auto"}, "openai_key": {"value": "sk-secret-1"}})
    doc = admin.get(D, headers=H(tok)).json()
    assert doc["declarations"] == 1
    assert doc["settings"]["routing_max_mb"] == 512 and doc["settings"]["theme"] == "auto"
    assert "openai_key" in doc["secrets"] and "openai_key" not in doc["settings"]
    assert "sk-secret-1" not in json.dumps(doc)
    r = admin.post(D + "/plan", headers=H(tok), json=doc)
    assert r.status_code == 200 and r.json() == {"changes": []}


def test_plan_lists_and_apply_writes_settings_only(admin):
    tok = _bearer(admin)
    want = {"declarations": 1, "settings": {"routing_max_mb": 1024, "theme": "auto"},
            "secrets": ["alarm_token"], "apps": {"hmnope": {"tag": "v1"}}}
    ch = admin.post(D + "/plan", headers=H(tok), json=want).json()["changes"]
    by = {c["key"]: c for c in ch}
    assert by["routing_max_mb"]["to"] == 1024 and by["routing_max_mb"]["apply"] is True
    assert by["alarm_token"]["apply"] is False and "never in the document" in by["alarm_token"]["why"]
    assert by["hmnope"]["apply"] is False and by["hmnope"]["why"] == "no catalogue entry installs it"
    assert settings.get("routing.max_mb") != "1024"            # plan writes nothing
    r = admin.post(D + "/apply", headers=H(tok), json=want).json()
    assert r["applied"] == ["routing_max_mb", "theme"]
    assert settings.get("routing.max_mb") == "1024"
    assert {c["key"] for c in r["changes"]} == {"alarm_token", "hmnope"}


def test_apply_is_all_or_nothing_and_admin_only(admin):
    tok = _bearer(admin)
    before = settings.get("routing.max_mb")
    bad = {"declarations": 1, "settings": {"routing_max_mb": 0, "theme": "auto"}}
    assert admin.post(D + "/apply", headers=H(tok), json=bad).status_code == 400
    assert settings.get("routing.max_mb") == before
    for doc in ([], {"declarations": 2}, {"declarations": 1, "settings": []}, {"declarations": 1, "x": 1}):
        assert admin.post(D + "/plan", headers=H(tok), json=doc).status_code == 400, doc
    assert admin.get(D).status_code in (401, 404)              # no bearer, no cookie admin header


def test_apps_part_reads_hmc_held_manifests(admin):
    con = db.connect()
    try:
        ops.save_settings(con, "hmdemo", manifest={"image": "forge.example.org/x/hmdemo:v1020", "env": {"A": "1"}},
                          baseline={"image": "forge.example.org/x/hmdemo:v1020", "env": {"A": "0"}})
        con.execute("INSERT OR REPLACE INTO app_edge(app, host, tunnel_id, dns_id, at) VALUES ('hmdemo','demo.example.org','t','d',0)")
        a = declare.apps(con)["hmdemo"]
    finally:
        con.close()
    assert a == {"image": "forge.example.org/x/hmdemo", "tag": "v1020", "overrides": {"env": {"A": "1"}},
                 "public": "demo.example.org"}
    cur = {"settings": {}, "secrets": [], "apps": {"hmdemo": a}}
    assert declare.plan(cur, {"apps": {"hmdemo": {**a, "tag": "v1030"}}}) == [
        {"part": "apps", "key": "hmdemo.tag", "from": "v1020", "to": "v1030", "apply": True}]
    assert declare.plan(cur, {"apps": {"hmdemo": {"tag": "v1030"}}}, {"hmdemo": "busy"})[0]["why"] == "busy"


def _held(app_="hmdemo", public=None):
    con = db.connect()
    try:
        ops.save_settings(con, app_, manifest={"image": f"forge.example.org/x/{app_}:v1020", "env": {"A": "1"}},
                          baseline={"image": f"forge.example.org/x/{app_}:v1020", "env": {"A": "0"}})
        con.execute("DELETE FROM app_edge WHERE app=?", (app_,))
        if public:
            con.execute("INSERT INTO app_edge(app, host, tunnel_id, dns_id, at) VALUES (?,?,'t','d',0)", (app_, public))
    finally:
        con.close()


def _fake_ops(monkeypatch, fail=()):
    """Every op runs at once on the caller's thread and is recorded; `fail` names the kinds that fail."""
    done = []
    monkeypatch.setattr(agent, "call", lambda who, verb, app=None, **a: {})
    monkeypatch.setattr(ops, "run_in_thread", lambda app_, fn, *a, op=None: fn(*a))

    def run(kind, *args):
        n = ops._start(args[0], kind, "t", None, None)
        ops._set(n, "failed" if kind in fail else "ok")
        done.append((kind,) + args)
        return n
    monkeypatch.setattr(ops, "update", lambda app_, tag, who, issue, op=None: run("update", app_, tag))
    monkeypatch.setattr(edge, "retire", lambda app_, who, op=None: run("retire", app_))
    monkeypatch.setattr(edge, "publish", lambda app_, host, who, op=None: run("publish", app_, host))
    return done


def test_apply_runs_update_save_and_public_name(admin, monkeypatch):
    tok = _bearer(admin)
    _held(public="old.example.org")
    done = _fake_ops(monkeypatch)
    want = {"declarations": 1, "apps": {"hmdemo": {"tag": "v1030", "overrides": {"env": {"A": "2"}},
                                                     "public": "new.example.org"}}}
    ch = admin.post(D + "/plan", headers=H(tok), json=want).json()["changes"]
    assert all(c["apply"] for c in ch) and len(ch) == 3
    r = admin.post(D + "/apply", headers=H(tok), json=want).json()
    assert r["applied"] == ["hmdemo.overrides", "hmdemo.public", "hmdemo.tag"] and r["failed"] == {}
    assert done == [("update", "hmdemo", "v1030"), ("retire", "hmdemo"), ("publish", "hmdemo", "new.example.org")]
    con = db.connect()
    try:
        assert ops.settings(con, "hmdemo")["manifest"]["env"] == {"A": "2"}    # stored before Update
    finally:
        con.close()


def test_failed_update_stops_the_public_name(admin, monkeypatch):
    tok = _bearer(admin)
    _held()
    done = _fake_ops(monkeypatch, fail=("update",))
    want = {"declarations": 1, "apps": {"hmdemo": {"tag": "v1030", "public": "new.example.org"}}}
    admin.post(D + "/apply", headers=H(tok), json=want)
    assert done == [("update", "hmdemo", "v1030")]


def test_agent_refusal_writes_nothing(admin, monkeypatch):
    tok = _bearer(admin)
    _held()
    done = _fake_ops(monkeypatch)

    def refuse(who, verb, app=None, **a):
        if verb == "plan":
            raise agent.Error("no such volume")
        return {}
    monkeypatch.setattr(agent, "call", refuse)
    before = settings.get("routing.max_mb")
    want = {"declarations": 1, "settings": {"routing_max_mb": 777},
            "apps": {"hmdemo": {"overrides": {"env": {"A": "9"}}}}}
    r = admin.post(D + "/apply", headers=H(tok), json=want)
    assert r.status_code == 400 and "hmdemo" in r.json()["error"]
    assert settings.get("routing.max_mb") == before and done == []


def test_not_applied_with_why(admin, monkeypatch):
    tok = _bearer(admin)
    _held()
    _fake_ops(monkeypatch)
    monkeypatch.setattr(ops, "busy", lambda app_: app_ == "hmdemo")
    want = {"declarations": 1, "apps": {"hmdemo": {"tag": "v1030"}, "hmc": {"tag": "v9999"}}}
    by = {c["key"]: c for c in admin.post(D + "/plan", headers=H(tok), json=want).json()["changes"]
          if c["part"] == "apps"}
    assert by["hmdemo.tag"]["why"] == "another operation is running"
    assert "own Update" in by.get("hmc.tag", by.get("hmc", {})).get("why", "")
    bad = {"declarations": 1, "apps": {"hmdemo": {"tag": 3, "x": 1}}}
    assert admin.post(D + "/plan", headers=H(tok), json=bad).status_code == 400


def test_missing_app_installs_through_the_catalogue(admin, monkeypatch):
    tok = _bearer(admin)
    _fake_ops(monkeypatch)
    started = []
    monkeypatch.setattr(web, "_install_of", lambda con, app_, want: ("prod", {app_: want.get("tag")}, None))
    monkeypatch.setattr(catalogue, "install_product", lambda p, who, tags=None, **k: started.append((p, tags)) or True)
    want = {"declarations": 1, "apps": {"hmnew1": {"tag": "v1"}, "hmnew2": {}}}
    r = admin.post(D + "/apply", headers=H(tok), json=want).json()
    assert started == [("prod", {"hmnew1": "v1"})]
    assert r["applied"] == ["hmnew1"] and "one install at a time" in r["failed"]["hmnew2"]


def test_system_page_plans_then_applies_a_pasted_document(admin):
    """Part C: the System fold makes the same calls as the API."""
    assert "<h1>Defaults and declarations</h1>" in admin.get("/_hmc/system/declarations").text
    same = admin.get(D).text                                  # the download link, signed in
    r = admin.post("/_hmc/system/declarations", data={"document": same, "action": "plan"})
    assert r.status_code == 200 and "No changes" in r.text and 'value="apply"' not in r.text
    want = json.dumps({"declarations": 1, "settings": {"routing_max_mb": 3072}})
    r = admin.post("/_hmc/system/declarations", data={"document": want, "action": "plan"})
    assert "routing_max_mb" in r.text and "Apply 1 change<" in r.text
    assert settings.get("routing.max_mb") != "3072"            # plan writes nothing
    r = admin.post("/_hmc/system/declarations", data={"document": want, "action": "apply"})
    assert r.status_code == 200 and "Applied 1: routing_max_mb" in r.text and "No changes" in r.text
    assert settings.get("routing.max_mb") == "3072"
    for bad in ("{oops", "", json.dumps({"declarations": 2})):
        r = admin.post("/_hmc/system/declarations", data={"document": bad, "action": "apply"})
        assert r.status_code == 400 and 'role="alert"' in r.text


def test_menu_form_sends_lines_and_apply_asks_the_word(admin):
    tok = _bearer(admin)
    menu = settings_menu()
    system = next(s for s in menu["sections"] if s["id"] == "system")
    decl = next(c for c in system["children"] if c["id"] == "system/declarations")
    assert [c["id"].rsplit("/", 1)[1] for c in decl["children"]] == ["export", "plan", "apply"]
    lines = json.dumps({"declarations": 1, "settings": {"routing_max_mb": 4096}}, indent=1).splitlines()
    ch = admin.post(D + "/plan", headers=H(tok), json={"document": lines}).json()["changes"]
    assert [c["key"] for c in ch] == ["routing_max_mb"]
    r = admin.post(D + "/apply", headers=H(tok), json={"document": lines})
    assert r.status_code == 400 and settings.get("routing.max_mb") != "4096"
    r = admin.post(D + "/apply", headers=H(tok), json={"document": lines, "confirm": "apply"})
    assert r.json()["applied"] == ["routing_max_mb"] and settings.get("routing.max_mb") == "4096"
    assert admin.post(D + "/plan", headers=H(tok), json={"document": ["{"]}).status_code == 400
