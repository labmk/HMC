"""Modules (docs/architecture.md): the setting, its installs, the folds it gates, the
setup page, the setup API, System and the native menu."""
import pytest

from app import catalogue, db, menu, modules, onboard, settings

from conftest import ADMIN, ADMIN_PW, login, setup_admin, section


@pytest.fixture
def installs(monkeypatch):
    """No module test seeds the setting (conftest does, for every other test), and nothing is
    really installed: the products a save would install are recorded."""
    monkeypatch.delenv("HMC_MODULES", raising=False)
    got = []
    monkeypatch.setattr(modules, "_install", lambda products, who: got.append((products, who)))
    return got


def _con():
    return db.connect()


def test_the_value_is_a_list_of_known_modules_in_their_order():
    assert settings.check("modules", " Monitoring, backup,backup ") == "backup,monitoring"
    assert settings.check("modules", "") == ""
    assert settings.check("modules", "updates,backup") == "backup,updates"
    with pytest.raises(ValueError, match="mail: not a module"):
        settings.check("modules", "backup,mail")


def test_a_module_turned_on_installs_only_what_is_missing(client, installs, monkeypatch):
    monkeypatch.setattr(catalogue, "taken", lambda con: {"grafana", "prometheus"})
    con = _con()
    try:
        assert modules.on(con) == set()
        assert modules.save(con, ADMIN, "monitoring") == ["node-exporter", "podman-exporter"]
        assert installs == [(["node-exporter", "podman-exporter"], ADMIN)]
        assert modules.save(con, ADMIN, "monitoring") == []            # unchanged: nothing written
        assert modules.save(con, ADMIN, "backup,monitoring") == ["zerobyte"]
        assert modules.save(con, ADMIN, "") == []                      # off removes nothing
        assert settings.source("modules", con) == ("", "saved")
        assert len(installs) == 2
    finally:
        con.close()


def test_a_host_set_up_before_modules_gets_them_all_once(client, installs):
    con = _con()
    try:
        modules.migrate(con)                                           # fresh host: the setup page decides
        assert settings.source("modules", con)[1] == "default"
        setup_admin(client)
        modules.migrate(con)
        assert settings.source("modules", con) == ("backup,monitoring,updates", "saved") and installs == []
        settings.put(con, ADMIN, "modules", "")
        modules.migrate(con)                                           # an operator's "none" stays
        assert settings.get("modules", con) == ""
    finally:
        con.close()


def test_the_setup_page_saves_and_installs(client, installs):
    setup_admin(client, flow_done=False)
    login(client)
    con = _con()
    try:
        onboard._put(con, ADMIN, onboard.FLOW, "modules")
    finally:
        con.close()
    page = client.get("/_hmc/setup/modules").text
    assert 'name="module" value="backup"' in page and 'value="monitoring"' in page and " checked" not in page
    assert "Installs zerobyte." in page
    r = client.post("/_hmc/setup/modules", data={"module": ["backup"]}, follow_redirects=False)
    assert r.headers["location"] == "/_hmc/setup/declarations"
    assert settings.get("modules") == "backup" and installs == [(["zerobyte"], ADMIN)]
    assert client.post("/_hmc/setup/modules", data={"module": ["nope"]}).status_code == 400


def test_the_setup_api_takes_modules(client, installs):
    bad = client.post("/_hmc/setup/api", json={"handle": ADMIN, "display": "M", "passphrase": ADMIN_PW,
                                               "modules": ["backup", "hooks"]})
    assert bad.status_code == 400 and bad.json()["error"].startswith("modules:")
    r = client.post("/_hmc/setup/api", json={"handle": ADMIN, "display": "M", "passphrase": ADMIN_PW,
                                             "modules": ["monitoring", "backup"]})
    assert r.status_code == 201, r.text
    assert r.json()["steps"]["modules"] == "set: backup,monitoring"
    assert [p for ps, _ in installs for p in ps] == ["zerobyte", "grafana", "node-exporter", "podman-exporter"]


def test_the_folds_follow_the_modules(client, installs):
    setup_admin(client)
    login(client)
    page = section(client, "system")
    assert 'data-node="system/modules"' in page and 'data-node="system/offsite"' not in page and 'id="monitoring"' not in page
    nodes = lambda: {c["id"] for c in menu._system(modules.on())["children"]}
    assert "system/offsite" not in nodes() and "system/monitoring" not in nodes() and "system/modules" in nodes()
    r = client.post("/_hmc/system/modules", data={"module": ["backup"]})
    assert r.status_code == 200 and "Modules: Backup." in r.text
    page = section(client, "system")
    assert 'data-node="system/offsite"' in page and 'id="monitoring"' not in page
    assert "system/offsite" in nodes() and "system/monitoring" not in nodes()


def test_the_settings_config_and_the_declarations_carry_it(client, installs):
    setup_admin(client)
    login(client)
    r = client.put("/_hmc/api/settings/config", json={"modules": {"value": "monitoring"}})
    assert r.status_code == 200, r.text
    assert r.json()["values"]["modules"]["value"] == "monitoring" and installs[0][0][0] == "grafana"
    assert client.get("/_hmc/api/declarations").json()["settings"]["modules"] == "monitoring"
    bad = client.put("/_hmc/api/settings/config", json={"modules": {"value": "hooks"}})
    assert bad.status_code == 400 and "not a module" in bad.json()["error"]


def test_a_module_added_later_is_turned_on_once_for_a_host_that_chose_before_it(client, installs):
    # Part E: homesrv saved backup,monitoring under 2.35.0; `updates` starting off would have hidden
    # the app updates 2.35.0 showed
    setup_admin(client)
    con = _con()
    try:
        settings.put(con, ADMIN, "modules", "monitoring")          # chosen under 2.35.0: no offered row
        modules.migrate(con)
        assert settings.get("modules", con) == "monitoring,updates" and modules.offered(con) == set(modules.NAMES)
        settings.put(con, ADMIN, "modules", "monitoring")          # turned off after: it stays off
        modules.migrate(con)
        assert settings.get("modules", con) == "monitoring"
        # the row is not a setting: the declarations export and the settings rows never carry it
        assert modules.OFFERED not in settings.KEYS
    finally:
        con.close()


def test_none_chosen_on_a_fresh_host_stays_none(client, installs):
    # 2.36.0: saving the default "" wrote nothing, so the next start's migrate turned every module on
    setup_admin(client)
    con = _con()
    try:
        modules.save(con, ADMIN, "")
        modules.migrate(con)
        assert settings.get("modules", con) == ""
    finally:
        con.close()


def test_the_native_switches(client, installs):
    setup_admin(client)
    login(client)
    off = {"backup": False, "monitoring": False, "updates": False}
    assert client.get("/_hmc/api/system/modules").json() == {"values": off}
    r = client.put("/_hmc/api/system/modules", json={"backup": True})
    assert r.json() == {"values": off | {"backup": True}}
    r = client.put("/_hmc/api/system/modules", json={"monitoring": True, "backup": False})
    assert r.json() == {"values": off | {"monitoring": True}}
    assert client.put("/_hmc/api/system/modules", json={"mail": True}).status_code == 400
    assert client.put("/_hmc/api/system/modules", json={"backup": "yes"}).status_code == 400


def test_an_apps_folds_follow_the_modules(client, installs, monkeypatch):
    from app import services, web
    setup_admin(client)
    con = _con()
    try:
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES ('hmbi','hmbi','http://10.0.0.1:8143/hmbi/','/hmbi','{}','enrolled','{}',1)")
        row = con.execute("SELECT * FROM apps WHERE app='hmbi'").fetchone()
        monkeypatch.setattr(services, "report", lambda con, row: {"backup": {}, "monitoring": {}})
        monkeypatch.setattr(web.pages, "backup_fold", lambda app, b, **kw: "B")
        monkeypatch.setattr(web.pages, "monitoring_fold", lambda app, m: "M")
        ids = lambda: {n["id"].rsplit("/", 1)[1] for n in menu.app_nodes(con, "hmbi")}
        assert web._service_folds(con, row) == {} and not {"backup", "monitoring"} & ids()
        modules.save(con, ADMIN, "monitoring")
        assert web._service_folds(con, row) == {"monitoring": "M"}
        assert "monitoring" in ids() and "backup" not in ids()
        modules.save(con, ADMIN, "backup,monitoring")
        assert web._service_folds(con, row) == {"backup": "B", "monitoring": "M"} and "backup" in ids()
    finally:
        con.close()
