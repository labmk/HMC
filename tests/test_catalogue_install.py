"""Installing a catalogue entry (S7a Part D1, app/catalogue.py `install_entry`): adapter rows,
the OIDC client, secrets per product, the order and its stop, and the pages and API."""
import json
import os

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import access, agent, apitokens, catalogue, config, db, ops, registry
from conftest import ADMIN, catalogue_pin

ORIGIN = "https://hmc.example.org"


class FakeAgent:
    def __init__(self, owners=None):
        self.owners = owners or {}
        self.calls = []
        self.tags = {}               # repo: [tag], the registry's releases; absent: unreachable

    def __call__(self, who, verb, app=None, **kw):
        self.calls.append((verb, app, kw))
        if verb == "status":
            return {"app": app, "owner": self.owners.get(app, "absent")}
        if verb == "remove":
            return {"data_kept": f"/data/{app}"}
        if verb == "router.delete":
            return {"removed": False}
        if verb == "router.put":
            return {"auth": True} if kw.get("auth_header") else {}
        if verb == "tags" and kw["repo"] in self.tags:
            return {"repo": kw["repo"], "tags": self.tags[kw["repo"]]}
        raise agent.Error(f"unexpected {verb}")


@pytest.fixture
def house(admin, monkeypatch):
    monkeypatch.setattr(config, "ORIGIN", ORIGIN)
    monkeypatch.setattr(catalogue.central, "ref_fields", lambda row: {"value": "Europe/Berlin"})
    fake = FakeAgent()
    monkeypatch.setattr(agent, "call", fake)
    h = {"agent": fake, "deployed": [], "fail": {}, "client": admin}

    def deploy(app, manifest, secrets, who, baseline=None, seed=None, starters=None):
        h["deployed"].append({"app": app, "manifest": manifest, "secrets": secrets, "baseline": baseline,
                              "seed": seed, "starters": starters})
        op = ops._start(app, "deploy", who, None, manifest["image"])
        ops._set(op, h["fail"].get(app, "ok"), "deployed")
        con = db.connect()
        ops.save_settings(con, app, manifest=manifest)
        con.close()
        return op
    monkeypatch.setattr(ops, "deploy", deploy)
    monkeypatch.setattr(catalogue, "port_answers", lambda host, port: port in h["busy"])
    h["busy"] = set()
    return h


def _row(app):
    con = db.connect()
    try:
        return registry.get(con, app)
    finally:
        con.close()


def test_grafana_installs_in_order_with_its_oidc_client(house):
    line = catalogue.install_entry("grafana", ADMIN)
    assert line.startswith("grafana: installed (prometheus, blackbox, grafana)"), line
    d = {x["app"]: x for x in house["deployed"]}
    assert list(d) == ["prometheus", "blackbox", "grafana"]
    g = d["grafana"]
    assert g["manifest"]["env"]["GF_SERVER_ROOT_URL"] == ORIGIN + "/grafana/"
    assert g["manifest"]["env"]["GF_AUTH_GENERIC_OAUTH_AUTH_URL"] == ORIGIN + "/_hmc/oidc/authorize"
    assert g["baseline"] == g["manifest"] and not catalogue._PLACE.search(json.dumps(g["manifest"]))
    assert set(g["secrets"]) == {"GF_AUTH_GENERIC_OAUTH_CLIENT_ID", "GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET",
                                 "GF_SECURITY_ADMIN_PASSWORD"}
    assert d["prometheus"]["secrets"] == {}
    # each app's starter files go with its first deploy (a new host's volumes are empty)
    assert {a: set(x["starters"]) for a, x in d.items()} == {
        "prometheus": {"config/prometheus.yml"}, "blackbox": {"config/config.yml"},
        "grafana": {"provisioning/datasources/prometheus.yml",
                    "provisioning/dashboards/site/README.txt"}}
    con = db.connect()
    try:
        c = con.execute("SELECT * FROM oidc_clients WHERE app='grafana'").fetchone()
        assert c["client_id"] == g["secrets"]["GF_AUTH_GENERIC_OAUTH_CLIENT_ID"]
        assert c["redirect_uri"] == ORIGIN + "/grafana/login/generic_oauth"
        assert ops.settings(con, "grafana")["health_path"] == "/grafana/api/health"
        assert ops.settings(con, "prometheus")["health_path"] == "/-/healthy"
        assert access.level(con, "grafana", ADMIN) == "admin"
    finally:
        con.close()
    gr, pr = _row("grafana"), _row("prometheus")
    assert gr["state"] == "adapter" and gr["base_path"] == "/grafana" and gr["upstream"].endswith(":3000/")
    assert pr["base_path"] == "" and pr["upstream"].endswith(":9091/") and gr["auth_header"] is None
    assert json.loads(gr["contract"])["adapter"] == "grafana"
    # installed: offered no more, and a second try refuses before anything
    con = db.connect()
    try:
        why = {c["product"]: c["why"] for c in catalogue.entry_rows(con)}["grafana"]
        assert why == "already in HMC: prometheus, blackbox, grafana"
    finally:
        con.close()
    assert "already in HMC" in catalogue.install_entry("grafana", ADMIN)


def test_two_apps_of_one_product_share_a_secret(house):
    assert catalogue.install_entry("unifi", ADMIN).endswith("installed (wifidb, wifi)")
    a, b = house["deployed"]
    assert a["secrets"]["MONGO_PASS"] == b["secrets"]["MONGO_PASS"] and len(a["secrets"]["MONGO_PASS"]) >= 40


def test_a_hand_pod_refuses_the_whole_product(house):
    house["agent"].owners["grafana"] = "hand"
    line = catalogue.install_entry("grafana", ADMIN)
    assert "grafana already runs on this host (hand)" in line, line
    assert house["deployed"] == [] and _row("prometheus") is None


def test_a_port_held_under_another_name_refuses_the_product(house):
    house["busy"].add(3000)
    line = catalogue.install_entry("grafana", ADMIN)
    assert line == "grafana: not installed: port 3000 for grafana is in use on this host; taking it over is Part E"
    assert house["deployed"] == [] and _row("prometheus") is None


def test_port_answers_on_a_real_socket():
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(1)
    try:
        assert catalogue.port_answers("127.0.0.1", s.getsockname()[1]) is True
    finally:
        s.close()


def test_the_first_failure_stops_the_later_apps_and_is_undone(house):
    """ci, 2026-11-09: a failed app kept as an adapter row had no manifest HMC held, so neither
    Update nor Install reached it. Its failed op stays in Operations; the rest is undone."""
    house["fail"]["prometheus"] = "failed"
    line = catalogue.install_entry("grafana", ADMIN)
    assert line == "grafana: prometheus deploy failed: deployed; undone, data kept: install again once fixed", line
    assert [x["app"] for x in house["deployed"]] == ["prometheus"]
    assert _row("prometheus") is None and _row("grafana") is None
    assert ("remove", "prometheus", {"confirm": "prometheus", "data": "keep"}) in house["agent"].calls
    assert catalogue.install_entry("grafana", ADMIN).startswith("grafana: prometheus deploy failed")


def test_a_later_failure_undoes_the_apps_installed_before_it(house):
    house["fail"]["grafana"] = "failed"
    line = catalogue.install_entry("grafana", ADMIN)
    assert line.endswith("; undone, data kept: install again once fixed"), line
    removed = [a for v, a, _ in house["agent"].calls if v == "remove"]
    assert removed == ["grafana", "blackbox", "prometheus"]
    assert _row("prometheus") is None and _row("grafana") is None


def test_a_missing_time_zone_writes_nothing(house, monkeypatch):
    monkeypatch.setattr(catalogue.central, "ref_fields", lambda row: {})
    line = catalogue.install_entry("grafana", ADMIN)
    assert "prometheus not deployed: no value for {tz}" in line, line
    assert house["deployed"] == [] and _row("prometheus") is None


def test_a_header_entry_routes_its_path_app_through_forwardauth(house, monkeypatch):
    doc = {"product": "files", "title": "Files", "summary": "s", "tile": True, "deploy": True,
           "signin": {"kind": "header", "header": "X-Remote-User"}, "people": "onoff",
           "cannot": ["x"], "blocked_by": None,
           "apps": [{"name": "files", "health": "/health", "path": True, "port": 8090,
                     "manifest": {"image": "docker.io/x/files:1.0", "ports": [{"container": 80, "host": 8090}]}}]}
    assert catalogue.entry_errors(doc, "files") == []
    monkeypatch.setattr(catalogue, "entries", lambda: {"files": doc})
    assert catalogue.install_entry("files", ADMIN) == "files: installed (files)"
    assert _row("files")["auth_header"] == "X-Remote-User"


def test_adapter_rows_have_no_contract_to_recheck_and_route_on_the_entry_port(house, monkeypatch):
    catalogue.install_entry("grafana", ADMIN)
    con = db.connect()
    try:
        assert registry.recheck(con, ADMIN, "grafana") == (True, {})
        assert registry.get(con, "grafana")["state"] == "adapter"
        assert ops.health_url(con, "grafana", {"network": "host"}).endswith(":3000/grafana/api/health")
        assert ops.health_url(con, "blackbox", {"network": "host"}).endswith(":9115/-/healthy")
    finally:
        con.close()
    monkeypatch.setattr(ops, "TRAEFIK_API", "")
    assert ops.route("grafana", ADMIN, {"network": "host"}) == "router written, not confirmed (HMC_TRAEFIK_API unset)"
    put = [c for c in house["agent"].calls if c[0] == "router.put"][-1]
    assert put[1] == "grafana" and put[2]["port"] == 3000 and put[2]["prefix"] == "/grafana"
    assert ops.route("prometheus", ADMIN, {"network": "host"}).startswith("no router (no base path")


def _blocked(monkeypatch, product="zerobyte", why="needs a grant the agent lacks"):
    """No shipped entry is blocked since D4 (zerobyte had been); the refusal stays tested."""
    real = catalogue.entries

    def entries():
        got = real()
        got[product] = {**got[product], "blocked_by": why}
        return got
    monkeypatch.setattr(catalogue, "entries", entries)


def test_the_apps_page_opens_the_catalogue_and_a_product_installs(house, monkeypatch):
    """tiles, a product page with a version per image, newest
    preselected; Install greyed out once installed. 2026-10-31 (HMC#311): opened from Home's +
    tile, not Apps settings; three tier sections; no adapter-only entry."""
    _blocked(monkeypatch)
    c = house["client"]
    r = c.get("/_hmc/registry")
    assert 'class="btn" href="/_hmc/registry/catalogue">App Store</a>' in r.text   # the one way in
    assert "Install Grafana" not in r.text and "Install from catalogue" not in r.text
    assert 'class="hmc-tile hmc-tile--add" href="/_hmc/registry/catalogue"' in c.get("/").text
    tiles = c.get("/_hmc/registry/catalogue").text
    assert 'href="/_hmc/registry/catalogue/grafana"' in tiles and "<h2>Services</h2>" not in tiles
    heads = [tiles.index(f'id="tier-{t}"') for t in ("hm", "system", "deploy")]
    assert heads == sorted(heads) and "adapter" not in tiles
    system = tiles[heads[1]:heads[2]]
    assert "/catalogue/grafana" in system and "/catalogue/vaultwarden" in system and "/catalogue/unifi" not in system
    assert "/catalogue/hmtrip" in tiles[heads[0]:heads[1]] and "/catalogue/ollama" in tiles[heads[2]:]
    assert "hmc-tile__check" not in tiles and "blocked" in tiles
    # a product that declares an icon shows it, the others the first letter
    tile = lambda p: tiles.split(f'href="/_hmc/registry/catalogue/{p}"')[1].split("</a>")[0]
    assert "<img" in tile("grafana") and "icon-sketchy-grafana." in tile("grafana") and "icon-sketchy-vaultwarden." in tile("vaultwarden")
    assert "hmc-tile__mono" in tile("ollama") and "<img" not in tile("ollama")
    pin = catalogue_pin("grafana", "grafana")
    house["agent"].tags = {"docker.io/grafana/grafana": ["99.3.0", pin]}
    page = c.get("/_hmc/registry/catalogue/grafana").text
    assert '<option value="99.3.0" selected>99.3.0</option>' in page
    assert f'<option value="{pin}">{pin} (tested)</option>' in page
    prom = catalogue_pin("grafana", "prometheus")
    assert f'<option value="{prom}" selected>{prom} (tested)</option>' in page   # unlisted: the pin
    assert "Versions not listed" in page and "Install Monitoring (Grafana)</button>" in page
    started = []
    monkeypatch.setattr(catalogue, "install_product",
                        lambda p, who, *rest, restore=False, tags=None: started.append((p, who, restore, tags)) or True)
    r = c.post("/_hmc/registry/catalogue/grafana/install", data={"grafana": "13.3.0"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/_hmc/registry/catalogue/grafana"
    assert started == [("grafana", ADMIN, False, {"grafana": "13.3.0"})]
    r = c.post("/_hmc/registry/catalogue/grafana/install", data={"grafana": "latest"})
    assert r.status_code == 400 and "never latest" in r.text and len(started) == 1
    assert c.post("/_hmc/registry/catalogue/nope/install").status_code == 404
    assert c.get("/_hmc/registry/catalogue/nope").status_code == 404


def test_an_hm_app_installs_from_the_catalogue_at_its_newest_tag(house, monkeypatch):
    """HMC#311: the HM apps tier installs as the first setup does, no version picker."""
    import app.web as web
    started = []
    monkeypatch.setattr(web, "_apply_apps", lambda who, chosen: started.append((who, chosen)) and None)
    c = house["client"]
    page = c.get("/_hmc/registry/catalogue/hmtree").text
    assert "Install hmtree</button>" in page and "<select" not in page
    r = c.post("/_hmc/registry/catalogue/hmtree/install", follow_redirects=False)
    assert r.status_code == 303 and started == [(ADMIN, [("hmtree", {}, "hmtree", None)])]
    store = c.get("/_hmc/api/menu/catalogue").json()["children"]
    assert [g["id"] for g in store] == ["apps/store/hm", "apps/store/system", "apps/store/deploy"]
    nodes = c.get("/_hmc/api/menu/catalogue/hmtree").json()["children"]
    assert nodes[-1]["submit"]["path"] == "ops/catalogue/hmtree/install" and nodes[-1]["form"] == []
    from test_person_api import H, _bearer
    about = c.get("/_hmc/api/" + nodes[0]["read"], headers=H(_bearer(c)))   # 2.03.1: was a 500
    assert about.status_code == 200 and about.json()["tier"] == "hm" and about.json()["versions"] == []


def test_an_installed_hm_app_offers_another_instance(house, monkeypatch):
    """HMC#670: installed, an HM app takes a further instance under its own name and display name."""
    import app.web as web
    started = []
    monkeypatch.setattr(web, "_apply_apps", lambda who, chosen: started.append(chosen) and None)
    con = db.connect()
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES ('hmtree','HMTree','http://x/hmtree/','/hmtree','{}','enrolled','{}',1)")
    con.close()
    c = house["client"]
    page = c.get("/_hmc/registry/catalogue/hmtree").text
    assert 'name="name" required' in page and 'name="display"' in page and "Installed as hmtree." in page
    assert "Install another hmtree</button>" in page and 'type="submit" disabled>' not in page
    r = c.post("/_hmc/registry/catalogue/hmtree/install", follow_redirects=False)
    assert r.status_code == 409 and "name the new instance" in r.text and not started
    r = c.post("/_hmc/registry/catalogue/hmtree/install", data={"name": "hmtree"})
    assert r.status_code == 409 and "hmtree: already here" in r.text
    r = c.post("/_hmc/registry/catalogue/hmtree/install", data={"name": "hmtrip"})
    assert r.status_code == 409 and "reserved for another app" in r.text
    r = c.post("/_hmc/registry/catalogue/hmtree/install", data={"name": "HmtreeAnna", "display": "  Anna's  tree "},
               follow_redirects=False)
    assert r.status_code == 303 and started == [[("hmtree", {}, "hmtreeanna", "Anna's tree")]]
    nodes = c.get("/_hmc/api/menu/catalogue/hmtree").json()["children"]
    assert nodes[-1]["title"]["en"] == "Install another hmtree"
    assert [f["key"] for f in nodes[-1]["form"]] == ["name", "display"]


def test_instance_names_and_default_display(house):
    con = db.connect()
    try:
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at, product) "
                    "VALUES ('hmtreezed','HMTree · Zed','u','/hmtreezed','{}','enrolled','{}',1,'hmtree')")
        assert catalogue.instance_errors(con, "hmtree", "hmtreeanna") == []
        assert "already here" in catalogue.instance_errors(con, "hmtree", "hmtreezed")[0]
        assert "2 to 24" in catalogue.instance_errors(con, "hmtree", "-x")[0]
        assert "reserved" in catalogue.instance_errors(con, "hmtree", "hmc")[0]
        assert "reserved" in catalogue.instance_errors(con, "hmtree", "ward")[0]     # a catalogue entry's app
        assert "HM apps" in catalogue.instance_errors(con, "grafana", "grafana-2")[0]
        assert catalogue.instances(con, "hmtree") == ["hmtreezed"]
        assert catalogue.product_of(registry.get(con, "hmtreezed")) == "hmtree"
        assert registry.listing(registry.get(con, "hmtreezed"))["product"] == "hmtree"
    finally:
        con.close()
    assert catalogue.default_display("HMTree", "hmtree", "hmtreeannalee") == "HMTree · Annalee"
    assert catalogue.default_display("HMTree", "hmtree", "family") == "HMTree · Family"
    assert catalogue.default_display("HMTree", "hmtree", "hmtree") is None


def test_an_installed_product_has_its_check_and_no_install(house):
    catalogue.install_entry("vaultwarden", ADMIN)
    c = house["client"]
    tiles = c.get("/_hmc/registry/catalogue").text
    assert tiles.count("hmc-tile__check") == 1
    page = c.get("/_hmc/registry/catalogue/vaultwarden").text
    assert "Install Passwords (Vaultwarden)</button>" in page and 'type="submit" disabled>' in page
    assert "Redeploy fold" in page and "Uninstall</button>" not in page


def test_a_chosen_version_is_the_image_deployed(house):
    line = catalogue.install_entry("grafana", ADMIN, tags={"grafana": "13.3.0"})
    assert line.startswith("grafana: installed"), line
    d = {x["app"]: x for x in house["deployed"]}
    assert d["grafana"]["manifest"]["image"] == "docker.io/grafana/grafana:13.3.0"
    assert d["prometheus"]["manifest"]["image"] == "docker.io/prom/prometheus:" + catalogue_pin("grafana", "prometheus")
    assert "never latest" in catalogue.install_entry("vaultwarden", ADMIN, tags={"ward": "latest"})


def test_update_lists_the_registry_releases_of_a_catalogue_app(house):
    """Before 2026-10-30 a third-party registry was never listed: only the pin and the running tag."""
    catalogue.install_entry("vaultwarden", ADMIN)
    house["agent"].tags = {"docker.io/vaultwarden/server": ["99.0.0", catalogue_pin("vaultwarden", "ward")]}
    con = db.connect()
    try:
        assert ops.tags(con, "ward", ADMIN) == ["99.0.0", catalogue_pin("vaultwarden", "ward")]
    finally:
        con.close()


def test_the_menu_catalogue_lists_products_and_their_install_form(house):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "hmkit" / "tools"))
    import hmcontract
    from test_person_api import H, _bearer
    c = house["client"]
    house["agent"].tags = {"docker.io/vaultwarden/server": ["99.0.0", catalogue_pin("vaultwarden", "ward")]}
    tok = _bearer(c)
    c.headers.update(H(tok))
    doc = c.get("/_hmc/api/menu").json()
    assert hmcontract.menu_errors(doc) == []
    apps = next(s for s in doc["sections"] if s["id"] == "apps")
    store = next(n for n in apps["children"] if n["id"] == "apps/store")
    assert store["load"] == "menu/catalogue"
    kids = c.get("/_hmc/api/menu/catalogue").json()
    assert hmcontract.menu_children_errors(kids, "apps/store") == []
    kids = next(g for g in kids["children"] if g["id"] == "apps/store/system")["children"]
    assert {"id": "apps/store/system/vaultwarden", "title": {"en": "Passwords (Vaultwarden)"}, "kind": "group",
            "load": "menu/catalogue/vaultwarden"} in kids
    nodes = c.get("/_hmc/api/menu/catalogue/vaultwarden").json()
    assert hmcontract.menu_children_errors(nodes, "apps/store/system/vaultwarden") == []
    nodes = nodes["children"]
    assert [n["id"] for n in nodes] == ["apps/store/system/vaultwarden/about", "apps/store/system/vaultwarden/install"]
    inst = nodes[1]
    assert inst["submit"] == {"method": "POST", "path": "ops/catalogue/vaultwarden/install"}
    assert inst["form"][0]["choices"] == ["99.0.0", catalogue_pin("vaultwarden", "ward")] and inst["form"][0]["default"] == "99.0.0"
    about = c.get("/_hmc/api/" + nodes[0]["read"]).json()
    assert about["values"]["state"] == "available" and about["installed"] is False
    assert c.get("/_hmc/api/menu/catalogue/nope").status_code == 404
    catalogue.install_entry("vaultwarden", ADMIN)
    nodes = c.get("/_hmc/api/menu/catalogue/vaultwarden").json()["children"]
    assert [n["id"] for n in nodes] == ["apps/store/system/vaultwarden/about"]


def test_an_adapter_page_is_its_operations_page(house):
    catalogue.install_entry("grafana", ADMIN)
    c = house["client"]
    r = c.get("/_hmc/registry/grafana", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/_hmc/ops/grafana"
    page = c.get("/_hmc/registry").text
    assert 'href="/_hmc/ops/grafana"' in page and 'href="/_hmc/registry/grafana"' not in page


def test_the_api_needs_the_install_scope(house, monkeypatch):
    _blocked(monkeypatch)
    c = house["client"]
    con = db.connect()
    try:
        read = apitokens.create(con, ADMIN, "reader", ["apps.read"])
        inst = apitokens.create(con, ADMIN, "installer", ["apps.read", "apps.install"])
    finally:
        con.close()
    rows = c.get("/_hmc/api/ops/catalogue", headers={"Authorization": f"Bearer {read}"}).json()["catalogue"]
    assert {r["product"]: r["why"] for r in rows}["vaultwarden"] is None
    assert c.post("/_hmc/api/ops/catalogue/grafana/install",
                  headers={"Authorization": f"Bearer {read}"}).status_code == 403
    monkeypatch.setattr(catalogue, "install_product", lambda p, who, *rest: True)
    r = c.post("/_hmc/api/ops/catalogue/grafana/install", headers={"Authorization": f"Bearer {inst}"})
    assert r.status_code == 202 and r.json()["apps"] == ["prometheus", "blackbox", "grafana"]
    r = c.post("/_hmc/api/ops/catalogue/zerobyte/install", headers={"Authorization": f"Bearer {inst}"})
    assert r.status_code == 409 and "needs a grant" in r.json()["error"]


def test_install_product_runs_once_at_a_time(house, monkeypatch):
    import threading
    gate, ran = threading.Event(), []
    monkeypatch.setattr(catalogue, "install_entry", lambda p, who, *rest: (gate.wait(5), ran.append(p), f"{p}: x")[2])
    assert catalogue.install_product("grafana", ADMIN) is True
    assert catalogue.install_product("unifi", ADMIN) is False
    gate.set()
    for t in threading.enumerate():
        if t.name == "install-grafana":
            t.join(5)
    assert ran == ["grafana"]
    con = db.connect()
    try:
        assert con.execute("SELECT detail FROM audit WHERE action='catalogue-install'").fetchone()["detail"] == "grafana: x"
    finally:
        con.close()


def test_part_e_carries_the_instance_secret_and_key(house, monkeypatch):
    """Part E: a redeploy onto existing data keeps that instance's secrets (zerobyte's
    APP_SECRET encrypts the restic password; Grafana's admin password is in its database) and
    an existing key instead of a new one. A carried admin secret is held, never revealed."""
    monkeypatch.setattr(config, "SECRETS_KEY", os.urandom(32))
    steps = []
    monkeypatch.setattr(catalogue.keys, "run_step", lambda *a: steps.append(a) or "key created")
    line = catalogue.install_entry("grafana", ADMIN, {"GF_SECURITY_ADMIN_PASSWORD": "old-admin"},
                                   {"grafana": "glsa_existing"})
    assert line.endswith("grafana admin secret carried over; key: carried over"), line
    g = {x["app"]: x for x in house["deployed"]}["grafana"]
    assert g["secrets"]["GF_SECURITY_ADMIN_PASSWORD"] == "old-admin"
    assert not steps
    con = db.connect()
    try:
        assert catalogue.keys.held(con, "grafana", "admin") == "old-admin"
        assert catalogue.keys.held(con, "grafana", "key") == "glsa_existing"
        assert con.execute("SELECT COUNT(*) FROM reveal").fetchone()[0] == 0
    finally:
        con.close()


def test_part_e_carry_without_a_key_still_runs_the_step(house, monkeypatch):
    monkeypatch.setattr(config, "SECRETS_KEY", os.urandom(32))
    steps = []
    monkeypatch.setattr(catalogue.keys, "run_step", lambda *a: steps.append(a[0]) or "key created")
    line = catalogue.install_entry("grafana", ADMIN, {"GF_SECURITY_ADMIN_PASSWORD": "old-admin"})
    assert line.endswith("carried over; key: key created") and steps == ["grafana"]


@pytest.mark.parametrize("carry,keys_,why", [
    ({"GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET": "x"}, {}, "carry: GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET is not one of"),
    ({"NOPE": "x"}, {}, "carry: NOPE is not one of"),
    ({"GF_SECURITY_ADMIN_PASSWORD": ""}, {}, "non-empty single-line"),
    ({"GF_SECURITY_ADMIN_PASSWORD": "a\nb"}, {}, "non-empty single-line"),
    ({}, {"prometheus": "k"}, "keys: prometheus is not one of grafana"),
])
def test_part_e_carry_is_refused_before_anything(house, carry, keys_, why):
    line = catalogue.install_entry("grafana", ADMIN, carry, keys_)
    assert why in line and "not installed" in line and not house["deployed"]


def test_the_api_takes_carry_and_keys(house, monkeypatch):
    c = house["client"]
    con = db.connect()
    try:
        inst = apitokens.create(con, ADMIN, "installer", ["apps.read", "apps.install"])
    finally:
        con.close()
    got = []
    monkeypatch.setattr(catalogue, "install_product", lambda p, who, *rest: got.append(rest) or True)
    h = {"Authorization": f"Bearer {inst}"}
    r = c.post("/_hmc/api/ops/catalogue/grafana/install", headers=h,
               json={"carry": {"GF_SECURITY_ADMIN_PASSWORD": "pw"}, "keys": {"grafana": "k"}})
    assert r.status_code == 202 and got == [({"GF_SECURITY_ADMIN_PASSWORD": "pw"}, {"grafana": "k"}, False, {})]
    # 1.23: a version per app, by the app's name; latest and other products' apps refused
    got.clear()
    r = c.post("/_hmc/api/ops/catalogue/grafana/install", headers=h, json={"grafana": "13.3.0"})
    assert r.status_code == 202 and got == [({}, {}, False, {"grafana": "13.3.0"})]
    r = c.post("/_hmc/api/ops/catalogue/grafana/install", headers=h, json={"grafana": "latest"})
    assert r.status_code == 400 and "latest" in r.json()["error"]
    r = c.post("/_hmc/api/ops/catalogue/grafana/install", headers=h, json={"vaultwarden": "1.0.0"})
    assert r.status_code == 400
    r = c.post("/_hmc/api/ops/catalogue/grafana/install", headers=h, json={"carry": {"NOPE": "x"}})
    assert r.status_code == 400 and "NOPE" in r.json()["error"]
    r = c.post("/_hmc/api/ops/catalogue/grafana/install", headers=h, json={"other": 1})
    assert r.status_code == 400 and len(got) == 1


def test_part_e_a_carried_key_holds_no_generated_admin(house, monkeypatch):
    monkeypatch.setattr(config, "SECRETS_KEY", os.urandom(32))
    monkeypatch.setattr(catalogue, "_preflight", lambda doc, who: None)
    line = catalogue.install_entry("zerobyte", ADMIN, {"APP_SECRET": "a" * 64}, {"bckp": "zb_existing"})
    assert line.endswith("bckp admin: the instance's own, not held; key: carried over"), line
    d = house["deployed"][0]
    assert d["secrets"]["APP_SECRET"] == "a" * 64 and len(d["secrets"]["HMC_ADMIN_PASSWORD"]) >= 40
    con = db.connect()
    try:
        assert catalogue.keys.held(con, "bckp", "admin") is None
        assert catalogue.keys.held(con, "bckp", "key") == "zb_existing"
        assert con.execute("SELECT COUNT(*) FROM reveal").fetchone()[0] == 0
    finally:
        con.close()


def test_an_api_install_grants_the_tokens_maker_not_the_token(house, monkeypatch):
    """homesrv's Grafana redeploy (2026-10-10) stored admin access for `token:claude-part-e`."""
    monkeypatch.setattr(config, "SECRETS_KEY", os.urandom(32))
    monkeypatch.setattr(catalogue.keys, "run_step", lambda *a: "key created")
    con = db.connect()
    try:
        apitokens.create(con, ADMIN, "mine", ["apps.install"])
        apitokens.create(con, "agent:claude", "agents", ["apps.install"])
    finally:
        con.close()
    line = catalogue.install_entry("grafana", "token:mine")
    assert f"admin secret on {ADMIN}'s Apps page, once" in line, line
    con = db.connect()
    try:
        assert access.level(con, "grafana", ADMIN) == "admin"
        assert con.execute("SELECT COUNT(*) FROM access WHERE handle LIKE 'token:%'").fetchone()[0] == 0
    finally:
        con.close()
    assert "shown to no one: no person installed it" in catalogue.install_entry("vaultwarden", "token:agents")
    con = db.connect()
    try:
        assert con.execute("SELECT COUNT(*) FROM access WHERE app='ward'").fetchone()[0] == 0
    finally:
        con.close()


PICK = {"kind": "mega", "repo": "tGN5YtWH", "snapshot": "4c318a92", "time": 1792454400, "size": 8491159}


def test_restore_puts_the_data_back_before_the_first_start(house, monkeypatch):
    """docs/architecture.md: each app with a snapshot in the opened copy is restored first and
    its deploy seeds the empty layout with it; an app without one starts empty."""
    monkeypatch.setattr(catalogue.offsite, "restorable", lambda con: {"wifi": PICK, "other": PICK})
    asked = []
    monkeypatch.setattr(catalogue.offsite, "restore_into",
                        lambda con, app, pick, who: asked.append((app, pick)) or f"hmc-{app}-1792487592")
    line = catalogue.install_entry("unifi", ADMIN, restore=True)
    assert line.startswith("unifi: installed (wifidb, wifi); data back from the copy: wifi"), line
    assert asked == [("wifi", PICK)]
    assert [(d["app"], d["seed"]) for d in house["deployed"]] == [("wifidb", None), ("wifi", "hmc-wifi-1792487592")]


def test_restore_without_a_snapshot_installs_nothing(house, monkeypatch):
    monkeypatch.setattr(catalogue.offsite, "restorable", lambda con: {})
    assert catalogue.install_entry("unifi", ADMIN, restore=True) == \
        "unifi: not installed: no opened copy holds a snapshot of its data"
    assert house["deployed"] == []


def test_a_failed_restore_stops_before_the_deploy(house, monkeypatch):
    monkeypatch.setattr(catalogue.offsite, "restorable", lambda con: {"wifidb": PICK})

    def fail(con, app, pick, who):
        raise catalogue.offsite.Error("zerobyte's restore of wifidb failed: Fatal: wrong password")
    monkeypatch.setattr(catalogue.offsite, "restore_into", fail)
    line = catalogue.install_entry("unifi", ADMIN, restore=True)
    assert line == ("unifi: wifidb not deployed: zerobyte's restore of wifidb failed: Fatal: wrong password"
                    "; undone, data kept: install again once fixed")
    assert house["deployed"] == [] and _row("wifidb") is None


def test_the_page_and_the_api_offer_the_restore(house, monkeypatch):
    c = house["client"]
    monkeypatch.setattr(web.offsite, "restorable", lambda con: {"wifi": PICK})
    page = c.get("/_hmc/registry/catalogue/unifi").text
    assert 'name="restore" value="1" checked> wifi: its data back from MEGA, snapshot of' in page
    assert page.count('name="restore"') == 1
    got = []
    monkeypatch.setattr(catalogue, "install_product",
                        lambda p, who, *rest, restore=False, tags=None: got.append((p, rest, restore)) or True)
    r = c.post("/_hmc/registry/catalogue/unifi/install", data={"restore": "1"}, follow_redirects=False)
    assert r.status_code == 303 and got[-1] == ("unifi", (), True)
    con = db.connect()
    try:
        inst = apitokens.create(con, ADMIN, "installer", ["apps.read", "apps.install"])
    finally:
        con.close()
    h = {"Authorization": f"Bearer {inst}"}
    r = c.post("/_hmc/api/ops/catalogue/unifi/install", headers=h, json={"restore": True})
    assert r.status_code == 202 and got[-1] == ("unifi", ({}, {}, True, {}), False)
    r = c.post("/_hmc/api/ops/catalogue/unifi/install", headers=h, json={"restore": "yes"})
    assert r.status_code == 400


def test_the_product_page_shows_a_refused_install(house):
    """ci, 2026-11-09: refused twice, and the page only ever said "Install started"."""
    house["agent"].owners["grafana"] = "hand"
    line = catalogue._install_held("grafana", ADMIN)
    assert "already runs on this host (hand)" in line
    con = db.connect()
    try:
        state = catalogue.install_state(con, "grafana")
    finally:
        con.close()
    assert state["running"] is False and state["last"]["result"] == "denied"
    page = house["client"].get("/_hmc/registry/catalogue/grafana").text
    assert 'class="hmc-error" role="alert">Last install' in page and "already runs on this host" in page


def test_update_every_instance_runs_this_one_first(house, monkeypatch):
    """HMC#670: the update fold's "every instance" runs the page's app first, then its siblings."""
    import threading
    import app.web as web
    from app import ops
    seen = []
    monkeypatch.setattr(ops, "every", lambda apps, tag, how, who, issue, jwks, unsaved=False, first_op=None:
                        seen.append((apps, tag, how, first_op is not None)) or ops._release(apps[0]))
    monkeypatch.setattr(threading.Thread, "start", lambda self: self.run())
    con = db.connect()
    for app_, product in (("hmtree", None), ("hmtreeanna", "hmtree"), ("hmtreeben", "hmtree")):
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at, product) "
                    "VALUES (?,'HMTree','http://x/','/x','{}','enrolled','{}',1,?)", (app_, product))
    con.close()
    assert web._other_instances(db.connect(), "hmtreeanna") == ("hmtree", "hmtreeben")
    r = house["client"].post("/_hmc/ops/hmtreeanna/update", data={"tag": "v1100", "every": "1"},
                             follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    assert seen == [(["hmtreeanna", "hmtree", "hmtreeben"], "v1100", "update", True)]


def test_a_person_asks_for_an_instance_and_an_admin_installs_or_refuses_it(house, monkeypatch):
    """HMC#670: a person asks on Account, the admins get an Attention item whose link fills the
    install form; installing from it approves the request, refusing closes it."""
    import app.web as web
    from app import accounts, attention, instreq
    from conftest import login
    started = []
    monkeypatch.setattr(web, "_apply_apps", lambda who, chosen: started.append(chosen) and None)
    con = db.connect()
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES ('hmtree','HMTree','http://x/hmtree/','/hmtree','{}','enrolled','{}',1)")
    assert accounts.create(con, ADMIN, "anna", "Anna", "linden harbour copper lantern") is None
    con.close()
    c = house["client"]
    login(c, "anna", "linden harbour copper lantern")
    page = c.get("/_hmc/account").text
    assert 'action="/_hmc/account/instances"' in page and '<option value="hmtree">HMTree</option>' in page
    kids = {n["id"]: n for n in c.get("/_hmc/api/menu").json()["sections"][0]["children"]}
    assert kids["account/instances"]["create"]["form"][0]["choices"] == ["hmtree"]
    r = c.post("/_hmc/account/instances", data={"product": "hmtree", "name": "hmtree-x"})
    assert r.status_code == 400 and "a-z and 0-9" in r.text
    r = c.post("/_hmc/account/instances", data={"product": "hmtree", "name": "hmtreeanna",
                                                "display": "Anna's tree", "note": "for my side"},
               follow_redirects=False)
    assert r.status_code == 303
    r = c.post("/_hmc/api/account/instances", json={"product": "hmtree", "name": "hmtreeanna"})
    assert r.status_code == 400 and "already asked for" in r.json()["error"]
    r = c.post("/_hmc/api/account/instances", json={"product": "hmtree", "name": "hmtreebob"})
    assert r.status_code == 201
    assert [i["title"] for i in c.get("/_hmc/api/account/instances").json()["items"]] == ["hmtreebob", "hmtreeanna"]
    assert c.get("/_hmc/registry/catalogue/hmtree").status_code == 404     # not an admin's page
    login(c)
    con = db.connect()
    try:
        items = {i["key"]: i for i in attention.items(con)}
        ids = [r["id"] for r in instreq.open_(con)]
    finally:
        con.close()
    first = items[f"instance:{ids[0]}"]
    assert first["severity"] == "yellow" and first["href"] == f"/_hmc/registry/catalogue/hmtree?request={ids[0]}"
    page = c.get(first["href"]).text
    assert "Anna asks for hmtreeanna." in page and "for my side" in page
    assert 'value="hmtreeanna"' in page and f'name="request" value="{ids[0]}"' in page and "Refuse the request" in page
    r = c.post("/_hmc/registry/catalogue/hmtree/install",
               data={"name": "hmtreeanna", "display": "Anna's tree", "request": str(ids[0])}, follow_redirects=False)
    assert r.status_code == 303 and started == [[("hmtree", {}, "hmtreeanna", "Anna's tree")]]
    r = c.post("/_hmc/registry/catalogue/hmtree/refuse", data={"request": str(ids[1])}, follow_redirects=False)
    assert r.status_code == 303
    r = c.post("/_hmc/registry/catalogue/hmtree/refuse", data={"request": str(ids[1])})
    assert r.status_code == 409
    con = db.connect()
    try:
        assert [(x["name"], x["state"]) for x in instreq.mine(con, "anna")] == [("hmtreebob", "refused"),
                                                                                ("hmtreeanna", "approved")]
        assert not [i for i in attention.items(con) if i["key"].startswith("instance:")]
        assert instreq.asker(con, "hmtreeanna") == "anna" and instreq.asker(con, "hmtreeanna") is None
    finally:
        con.close()


def test_a_request_whose_install_does_not_start_is_open_again(house, monkeypatch):
    import app.web as web
    from app import instreq
    monkeypatch.setattr(web, "_apply_apps", lambda who, chosen: "An install is already running.")
    con = db.connect()
    try:
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES ('hmtree','HMTree','http://x/hmtree/','/hmtree','{}','enrolled','{}',1)")
        rid, _ = instreq.create(con, ADMIN, "hmtree", "hmtreezed")
        assert web._hm_install(con, ADMIN, "hmtree", "hmtreezed", None, rid)[1] == "An install is already running."
        assert instreq.get(con, rid)["state"] == "open"
        assert instreq.create(con, ADMIN, "hmfoto", "hmfotoa")[1] == "hmfoto: not an installed HM app"
    finally:
        con.close()


def test_the_api_installs_from_a_request_and_refuses_one(house, monkeypatch):
    import app.web as web
    from app import instreq
    started = []
    monkeypatch.setattr(web, "_apply_apps", lambda who, chosen: started.append(chosen) and None)
    con = db.connect()
    try:
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES ('hmtree','HMTree','http://x/hmtree/','/hmtree','{}','enrolled','{}',1)")
        a, _ = instreq.create(con, ADMIN, "hmtree", "hmtreea")
        b, _ = instreq.create(con, ADMIN, "hmtree", "hmtreeb")
        h = {"Authorization": f"Bearer {apitokens.create(con, ADMIN, 'installer', ['apps.read', 'apps.install'])}"}
    finally:
        con.close()
    c = house["client"]
    r = c.post("/_hmc/api/ops/catalogue/hmtree/install", json={"name": "hmtreea", "request": str(a)}, headers=h)
    assert r.status_code == 202 and started == [[("hmtree", {}, "hmtreea", None)]]
    r = c.post("/_hmc/api/ops/catalogue/hmtree/refuse", json={"request": str(b)}, headers=h)
    assert r.json()["state"] == "refused"
    assert c.post("/_hmc/api/ops/catalogue/hmtree/refuse", json={"request": str(a)}, headers=h).status_code == 409
