"""The administration menu as data, hm-menu/1 (contract 1.21 §4 Menu, HMC#301): every node
validates with hmkit's checker, its reads answer an admin and 404 a member, a submit makes
exactly its change, a refused or unconfirmed one writes nothing, and a `once` value never
reaches the menu or the audit."""
import json
import re
import sys
from contextlib import closing
from pathlib import Path

from app import appmenu, db, menu, ops, registry, settings, web
from conftest import ADMIN, ADMIN_PW, enroll_app, section
from test_person_api import H, PW, _bearer
from test_secrets_ui import NEW, audit_text, host, wait_idle  # noqa: F401  (host is a fixture)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "hmkit" / "tools"))
import hmcontract  # noqa: E402

API = "/_hmc/api/"


def settings_menu(*, handle=ADMIN, is_admin=True):
    with closing(db.connect()) as con:
        return menu.menu(con, {"handle": handle, "is_admin": is_admin})


def app_sections(app):
    if app == "hmc":
        return {"children": menu.sections("apps/hmc", menu.hmc_nodes(ADMIN), "HMC")}
    with closing(db.connect()) as con:
        row = registry.get(con, app)
        nodes = menu.app_nodes(con, app, ADMIN)
        if appmenu.declared(row):
            nodes += appmenu.nodes(row, web._issue(registry.GOVERNOR))
        kind = "hm" if row and row["state"] != "adapter" else "catalogue"
        return {"children": menu.sections(f"apps/{kind}/{app}", nodes, (row["name"] if row else "") or app)}


def catalogue_menu(product=None):
    with closing(db.connect()) as con:
        return {"children": menu.store(con) if product is None else menu.product_nodes(con, product, ADMIN)}


def nodes(children):
    for n in children:
        yield n
        yield from nodes(n.get("children", []))


def reads(n):
    """Every GET a node names, {app} filled."""
    for k in ("read", "list", "schema", "config", "load"):
        if isinstance(n.get(k), str):
            yield n[k]


def member(c, tok):
    c.post(API + "people", headers=H(tok), json={"handle": "marta", "display": "Marta", "passphrase": PW})
    return _bearer(c, "marta", PW)


def test_member_gets_account_only(admin):
    member(admin, _bearer(admin))
    doc = settings_menu(handle="marta", is_admin=False)
    assert hmcontract.menu_errors(doc) == []
    assert [s["id"] for s in doc["sections"]] == ["account"]


def test_hm_app_nodes(admin, mock_hmc, monkeypatch):
    from app import agent
    monkeypatch.setattr(ops, "app_row", lambda con, who, app, cached=False: (_ for _ in ()).throw(agent.Unreachable("down")))
    tok = _bearer(admin)
    assert enroll_app("demo", f"{mock_hmc}/demo/")[0]
    doc = settings_menu()
    assert hmcontract.menu_errors(doc) == []
    assert [s["id"] for s in doc["sections"]] == ["account", "apps", "settings", "system"]
    hm = next(n for n in nodes(doc["sections"]) if n["id"] == "apps/hm")
    assert [c["id"] for c in hm["children"]] == ["apps/hm/demo"] and hm["children"][0]["load"] == "menu/apps/demo"
    body = app_sections("demo")
    assert hmcontract.menu_children_errors(body, "apps/hm/demo") == []
    # HMC's sections in order, empty ones left out, then the app's own nodes one level up,
    # each run captioned (contract 2.9 `section`, docs/architecture.md)
    tree = {n["id"][len("apps/hm/demo/"):]: [c["id"][len("apps/hm/demo/"):] for c in n.get("children", [])]
            for n in body["children"]}
    # contract 2.12: the plugin settings are the app's, a Plugins card of their own; Secrets (HMC's)
    # is empty for an app HMC did not deploy, so left out
    assert [n["section"]["en"] for n in body["children"]] == ["Run by HMC"] * 4 + ["Plugins"] + ["HMdemo"] * 3
    # demo is installed, not deployed by HMC: HM nodes only; its central-ref items are not drawn
    assert tree == {"deployment": ["deployment/trust"], "plugins/configuration": [],
                    "web": ["web/router"], "backup": ["backup/on", "backup/schedule", "backup/state"],
                    "observability": ["observability/monitoring"], "app/public-name": [], "app/configuration": [], "app/people": []}, tree
    itok = member(admin, tok)
    for n in nodes(body["children"]):
        for path in reads(n):
            path = path.replace("{app}", "demo")
            rr = admin.get(API + path, headers=H(tok)); assert rr.status_code == 200, (path, rr.text)
            assert admin.get(API + path, headers=H(itok)).status_code == 404, path
    assert "demo" in admin.get(API + "registry/demo/router", headers=H(tok)).json()["values"]["text"]
    assert "HMDEMO_HMC_AUD" in admin.get(API + "registry/demo/trust", headers=H(tok)).json()["values"]["text"]
    # the app's settings are HMC's own rows (contract 2.0): the schema is the document's, a refusal writes nothing
    schema = admin.get(API + "registry/demo/settings/schema", headers=H(tok)).json()
    assert schema["schema"] == "hm-settings/1" and schema["settings"]
    cfg = admin.get(API + "registry/demo/settings/config", headers=H(tok)).json()
    assert hmcontract.config_errors(cfg, schema) == []
    r = admin.put(API + "registry/demo/settings/config", headers=H(tok), json={"no_such_key": {"value": 1}})
    assert r.status_code == 400 and r.json()["error"] == "no_such_key: not a declared setting"
    assert admin.get(API + "registry/demo/settings/config", headers=H(tok)).json() == cfg


def test_catalogue_app_nodes(host):
    c = host.client
    tok = _bearer(c)
    c.cookies.clear()
    doc = settings_menu()
    assert hmcontract.menu_errors(doc) == []
    cat = next(n for n in nodes(doc["sections"]) if n["id"] == "apps/catalogue")
    assert [n["id"] for n in cat["children"]] == ["apps/catalogue/hmdemo"]
    body = app_sections("hmdemo")
    assert hmcontract.menu_children_errors(body, "apps/catalogue/hmdemo") == []
    ids = [n["id"][len("apps/catalogue/hmdemo/"):] for n in body["children"]]
    assert ids == ["status", "deployment/settings", "plugins/secrets", "observability", "redeploy"], ids
    itok = member(c, tok)
    for n in nodes(body["children"]):
        for path in reads(n):
            path = path.replace("{app}", "hmdemo")
            assert c.get(API + path, headers=H(tok)).status_code == 200, path
            assert c.get(API + path, headers=H(itok)).status_code == 404, path
    st = c.get(API + "ops/apps/hmdemo", headers=H(tok)).json()
    assert st["app"] == "hmdemo" and st["values"]["state"] == "running"
    assert c.get(API + "ops/apps/nosuch", headers=H(tok)).status_code == 404
    assert c.get(API + "ops/apps/hmdemo/logs?lines=5000", headers=H(tok)).status_code == 200

    # secrets: names only, never a value
    s = c.get(API + "ops/apps/hmdemo/secrets", headers=H(tok)).json()
    assert [i["id"] for i in s["items"]] == ["API_KEY", "DB_PASS"] and s["reveal"] is False
    assert "old-key" not in json.dumps(s)
    assert c.post(API + "ops/apps/hmdemo/secrets", headers=H(tok), json={"name": "api_key", "value": "x"}).status_code == 400
    assert c.post(API + "ops/apps/hmdemo/secrets", headers=H(tok), json={"name": "API_KEY", "value": "x"}).status_code == 400
    assert c.put(API + "ops/apps/hmdemo/secrets/API_KEY", headers=H(tok), json={"value": ""}).status_code == 400
    assert c.put(API + "ops/apps/hmdemo/secrets/NOPE", headers=H(tok), json={"value": "x"}).status_code == 404
    r = c.put(API + "ops/apps/hmdemo/secrets/API_KEY", headers=H(tok), json={"value": NEW})
    assert r.status_code == 202 and isinstance(r.json()["op"], int)
    wait_idle()
    assert host.drv.secrets["hmdemo-secret"]["API_KEY"] == NEW
    # an empty create generates a key (a key is never invented by hand); an empty replace stays refused
    r = c.post(API + "ops/apps/hmdemo/secrets", headers=H(tok), json={"name": "DISPLAY_KEY", "value": ""})
    assert r.status_code == 202
    wait_idle()
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", host.drv.secrets["hmdemo-secret"]["DISPLAY_KEY"])
    assert c.put(API + "ops/apps/hmdemo/secrets/DISPLAY_KEY", headers=H(tok), json={"value": ""}).status_code == 400
    assert c.post(API + "ops/apps/hmdemo/secrets", headers=H(tok),
                  json={"name": "BAD_KEY", "value": "a\x00b"}).status_code == 400
    # delete: without the typed word nothing changes
    assert c.post(API + "ops/apps/hmdemo/secrets/DB_PASS/delete", headers=H(tok), json={}).status_code == 400
    assert "DB_PASS" in host.drv.secrets["hmdemo-secret"]
    assert c.post(API + "ops/apps/hmdemo/secrets/DB_PASS/delete", headers=H(tok),
                  json={"confirm": "delete"}).status_code == 202
    wait_idle()
    assert "DB_PASS" not in host.drv.secrets["hmdemo-secret"]
    # reveal: off by default (404), then the passphrase and a reason; value no-store, not audited
    path = API + "ops/apps/hmdemo/secrets/API_KEY/reveal"
    assert c.post(path, headers=H(tok), json={"passphrase": ADMIN_PW, "reason": "checking the key"}).status_code == 404
    con = db.connect()
    settings.put(con, ADMIN, "secrets.reveal", "on")
    con.close()
    assert c.post(path, headers=H(tok), json={"passphrase": "wrong", "reason": "checking the key"}).status_code == 400
    assert c.post(path, headers=H(tok), json={"passphrase": ADMIN_PW, "reason": "short"}).status_code == 400
    r = c.post(path, headers=H(tok), json={"passphrase": ADMIN_PW, "reason": "checking the key"})
    assert r.status_code == 200 and r.json() == {"value": NEW} and r.headers["cache-control"] == "no-store"
    assert NEW not in audit_text() and NEW not in json.dumps(app_sections("hmdemo"))

    # deployment settings: all or nothing
    cfg = c.get(API + "ops/apps/hmdemo/deployment/config", headers=H(tok)).json()["values"]
    assert set(cfg) == {"repository", "memory", "cpu", "env", "health_path", "deadline_s"}
    before = ops.settings(db.connect(), "hmdemo")
    r = c.put(API + "ops/apps/hmdemo/deployment/config", headers=H(tok),
              json={"memory": {"value": "512Mi"}, "deadline_s": {"value": 5}})
    assert r.status_code == 400
    r = c.put(API + "ops/apps/hmdemo/deployment/config", headers=H(tok),
              json={"memory": {"value": "lots"}, "deadline_s": {"value": 60}})
    assert r.status_code == 400
    assert ops.settings(db.connect(), "hmdemo") == before
    # HMC#258: memory reads as the solution size's (the test row, conftest); a typed one wins
    assert cfg["memory"]["value"] == "256Mi"
    r = c.put(API + "ops/apps/hmdemo/deployment/config", headers=H(tok),
              json={"memory": {"value": "512Mi"}, "deadline_s": {"value": 60}})
    assert r.status_code == 200 and r.json()["values"]["memory"]["value"] == "512Mi", r.text
    r = c.put(API + "ops/apps/hmdemo/deployment/config", headers=H(tok),
              json={"memory": {"value": "256Mi"}, "deadline_s": {"value": 60}, "env": {"value": "MODE=quiet"}})
    assert r.status_code == 200, r.text
    v = r.json()["values"]
    assert (v["memory"]["value"], v["deadline_s"]["value"], v["env"]["value"]) == ("256Mi", 60, "MODE=quiet")
    after = ops.settings(db.connect(), "hmdemo")
    assert after["manifest"].get("limits", {}).get("memory") == before["manifest"].get("limits", {}).get("memory")
    assert after["deadline_s"] == 60

    # redeploy without the typed name writes nothing
    r = c.post(API + "ops/apps/hmdemo/reinstall", headers=H(tok), json={"tag": "v1", "keep_data": True})
    assert r.status_code == 400


def test_api_token_cannot_reach_secrets(host):
    from app import apitokens
    con = db.connect()
    t = apitokens.create(con, ADMIN, "hmctl", ["apps.read", "apps.update"])
    con.close()
    c = host.client
    c.cookies.clear()
    assert c.get(API + "ops/apps/hmdemo", headers=H(t)).status_code == 200
    for path in ("secrets", "deployment/config"):
        assert c.get(API + f"ops/apps/hmdemo/{path}", headers=H(t)).status_code == 404, path
    # Logs are an apps.read token's since the agent blanks the app's own secret values in
    # them (HMChatOps' /logs, docs/architecture.md).
    assert c.get(API + "ops/apps/hmdemo/logs", headers=H(t)).status_code == 200


HMC_KUBE = """kind: Pod
spec:
  containers:
    - name: hmc
      image: ghcr.io/labmk/hmc:v1210
      resources: { limits: { memory: "1Gi", cpu: "500m" } }
    - name: tunnel
      image: docker.io/cloudflare/cloudflared:latest
      resources: { limits: { memory: "128Mi", cpu: "500m" } }
"""



def test_hmc_parity(host):
    c = host.client
    tok = _bearer(c)
    c.cookies.clear()
    kube = host.root / "cnfg/apps/kube/hmc.yaml"
    kube.parent.mkdir(parents=True, exist_ok=True)
    kube.write_text(HMC_KUBE)
    doc = settings_menu()
    assert hmcontract.menu_errors(doc) == []
    apps = next(n for n in doc["sections"] if n["id"] == "apps")
    assert apps["children"][0] == {"id": "apps/hmc", "title": {"en": "HMC"}, "kind": "group", "load": "menu/apps/hmc"}
    body = app_sections("hmc")
    assert hmcontract.menu_children_errors(body, "apps/hmc") == []
    cat = app_sections("hmdemo")
    leaf = lambda doc, base: {n["id"][len(base) + 1:] for n in nodes(doc["children"])}
    assert leaf(body, "apps/hmc") == leaf(cat, "apps/catalogue/hmdemo") | {"deployment", "deployment/repository"}
    # HMC#472: what a catalogue app's status offers and HMC's does not is said among its facts
    status = lambda doc: next(n for n in nodes(doc["children"]) if n["id"].endswith("/status/facts"))
    assert [x["id"] for x in status(cat)["commands"]] == ["rollback", "stop", "restart"]
    assert [x["id"] for x in status(body)["commands"]] == ["restart"]
    assert {"why_rollback", "why_stop"} <= {f["key"] for f in status(body)["fields"]}
    itok = member(c, tok)
    for n in nodes(body["children"]):
        for path in reads(n):
            assert c.get(API + path, headers=H(tok)).status_code == 200, path
            assert c.get(API + path, headers=H(itok)).status_code == 404, path
    facts = c.get(API + "system/hmc", headers=H(tok)).json()["values"]
    assert facts["limits"] == "memory 1Gi, cpu 500m" and facts["repository"] == "ghcr.io/labmk/hmc"
    for n in nodes(body["children"]):          # every fact a node names is answered
        for f in n.get("fields", []) if n["kind"] == "facts" else []:
            assert facts.get(f["key"]), f["key"]
    assert c.get(API + "ops/apps/hmc/limits", headers=H(tok)).json()["values"] == {"memory": "1Gi", "cpu": "500m"}
    assert c.get(API + "ops/apps/hmc/logs?lines=3", headers=H(tok)).json()["lines"] == ["hmc 0", "hmc 1", "hmc 2"]
    # Limits: memory is the grade's, the CPU typed; the agent's unit does the rest
    r = c.put(API + "ops/apps/hmc/limits", headers=H(tok), json={"memory": "1Gi", "cpu": "lots"})
    assert r.status_code == 400
    r = c.put(API + "ops/apps/hmc/limits", headers=H(tok), json={"memory": "", "cpu": "1000m"})
    assert r.status_code == 202 and r.json() == {"from": "memory 1Gi, cpu 500m", "to": "memory 1Gi, cpu 1000m"}
    st = json.loads((host.root / "cnfg/pods/hmc-agent/_self/update.json").read_text())
    assert st["kind"] == "limits" and st["state"] == "started" and host.drv.spawned == 1
    assert c.put(API + "ops/apps/hmc/limits", headers=H(itok), json={"cpu": "1000m"}).status_code == 404
    assert "ops.limits" in audit_text()


def test_hmc_limits_on_the_system_page(host):
    c = host.client
    kube = host.root / "cnfg/apps/kube/hmc.yaml"
    kube.parent.mkdir(parents=True, exist_ok=True)
    kube.write_text(HMC_KUBE)
    page = section(c, "system")
    assert 'action="/_hmc/admin/hmc/limits"' in page and "Running with memory 1Gi, CPU 500m" in page
    r = c.post("/_hmc/admin/hmc/limits", data={"cpu": "lots"})
    assert r.status_code == 400 and "not changed" in r.text
    r = c.post("/_hmc/admin/hmc/limits", data={"cpu": "750m"})
    assert r.status_code == 200 and "HMC restarts with memory 1Gi, cpu 750m" in r.text
    assert host.drv.spawned == 1


def test_field_hint_is_an_info_note_unless_it_is_state():
    """HMC#471: hmc.js folds a hint the control names in aria-describedby behind an info button;
    a state hint (waiting, refused) carries data-status and stays in view."""
    from app import pages
    note = pages.field("CPU limit", "cpu", hint="e.g. 500m")
    assert 'aria-describedby="f-cpu-hint"' in note and '<p class="hmc-hint" id="f-cpu-hint">' in note
    state = pages.field("", "value:k", "", "password", hint="Waiting for the key.", status=True)
    assert 'id="f-value:k-hint" data-status>' in state
    js = (Path(__file__).resolve().parents[1] / "app/static/hmc.js").read_text()
    assert "[data-status]" in js and "querySelectorAll('p.hmc-hint')" in js


def test_concise_prose_is_an_info_note_not_a_question_mark():
    """HMC#471: concise pages drew a "?" of their own beside hmc.js's (i).
    Long prose is now a plain .hmc-hint that hmc.js folds behind the ℹ of its item; a state
    hint keeps data-status and is left as it is."""
    from app import pages
    long = "Why a passphrase: HMC never keeps it, so a compromised HMC cannot widen what the host runs for it, ever."
    body = pages.concise(lambda: f"<p>{long}</p><p class=\"hmc-hint\" data-status>Key is set.</p>")()
    assert f'<p class="hmc-hint">{long}</p>' in body and "hmc-help" not in body and ">?<" not in body
    assert '<p class="hmc-hint" data-status>Key is set.</p>' in body
