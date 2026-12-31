"""HMC#62 (app/services.py): the Backup and Monitoring folds, their modes, zerobyte enrollment
(adopt or create, the pre-backup webhook, unenroll keeps snapshots) and the Grafana package."""
import io
import json
import os
import zipfile

import pytest

from app import web  # noqa: F401  (first: the import order the module cycle needs)
from app import agent, apitokens, config, db, keys, ops, services
from app import settings as hmcset
from conftest import section

TREE = {"contract": "1.8", "app": "hmtree", "name": "HMTree", "base_path": "/hmtree", "health": "healthz",
        "managed_by": "hmc", "admin": {"backup": "api/admin/hmc/backup"},
        "storage": {"data": "/data", "config": "/config", "snapshots": "/data/backups"}}
ZB_MANIFEST = {"image": "ghcr.io/nicotsx/zerobyte:v0.43.0", "host": {"paths": [
    {"path": "/", "mount": "/host_root", "readonly": True},
    {"path": "/data/backups", "mount": "/host_data/backups", "readonly": False}]}}


def _app(con, app, contract, upstream, base_path, state="enrolled", manifest=None):
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES (?,?,?,?,?,?,?,?)", (app, contract.get("name", app) if isinstance(contract, dict) else app,
                                             upstream, base_path, json.dumps(contract), state, "{}", 1))
    if manifest is not None:
        con.execute("INSERT INTO app_ops(app, manifest) VALUES (?,?)", (app, json.dumps(manifest)))


class Zerobyte:
    """A fake zerobyte API: volumes, one repository, schedules, and every call kept."""

    def __init__(self):
        self.calls = []
        self.volumes = [{"id": 2, "shortId": "vData", "name": "data",
                         "config": {"backend": "directory", "path": "/host_root/data"}},
                        {"id": 7, "shortId": "vRoot", "name": "root",
                         "config": {"backend": "directory", "path": "/host_root"}}]
        self.backups = [{"id": 17, "shortId": "KdsczRRP", "name": "hmtree", "volumeId": 2,
                         "repositoryId": "019e-repo", "includePaths": ["/hmtree"], "cronExpression": "00 23 * * *",
                         "enabled": True, "lastBackupAt": 1791925203834, "lastBackupStatus": "success",
                         "lastBackupError": None, "nextBackupAt": 1792011600000,
                         "retentionPolicy": {"keepLast": 3}}]
        self.repositories = [{"id": "019e-repo", "shortId": "uRisr0Dr", "name": "local_repo"}]

    def __call__(self, con, svc, method, path, body=None):
        self.calls.append((method, path, body))
        if (method, path) == ("GET", "api/v1/volumes"):
            return self.volumes
        if (method, path) == ("GET", "api/v1/repositories"):
            return self.repositories
        if (method, path) == ("GET", "api/v1/backups"):
            return self.backups
        if (method, path) == ("POST", "api/v1/backups"):
            b = dict(body, id=99, shortId="NEW00001")
            self.backups.append(b)
            return b
        if method == "POST" and path.startswith("api/v1/backups/") and path.endswith("/run"):
            return {"message": "Backup started"}
        if method == "GET" and path.startswith("api/v1/backups/"):
            return next(b for b in self.backups if b["shortId"] == path.rsplit("/", 1)[1])
        if method == "DELETE":
            kind, sid = path.split("/")[2:4]
            setattr(self, kind, [x for x in getattr(self, kind) if x["shortId"] != sid])
            return {}
        if method == "PATCH":
            if not {"repositoryId", "cronExpression"} <= set(body):    # zerobyte 0.43.0 requires both
                raise services.Step(f"zerobyte PATCH {path}: HTTP 400")
            b = next(b for b in self.backups if b["shortId"] == path.rsplit("/", 1)[1])
            b.update(body)
            return b
        raise AssertionError((method, path))


@pytest.fixture
def house(client, monkeypatch):
    """hmtree deployed by HMC, zerobyte (`bckp`) deployed by HMC with its key held, Grafana too."""
    monkeypatch.setattr(config, "SECRETS_KEY", os.urandom(32))
    zb = Zerobyte()
    monkeypatch.setattr(services, "_zb", zb)
    con = db.connect()
    try:
        _app(con, "hmtree", TREE, "http://10.0.0.5:8142/hmtree/", "/hmtree", manifest={"image": "x:v1"})
        _app(con, "bckp", {"adapter": "zerobyte"}, "http://10.0.0.5:9898/", "", state="adapter",
             manifest=ZB_MANIFEST)
        _app(con, "grafana", {"adapter": "grafana"}, "http://10.0.0.5:3000/", "/grafana", state="adapter",
             manifest={"image": "grafana:13"})
        keys.hold(con, "bckp", "key", "zb-key", "carried over at install by test")
        keys.hold(con, "grafana", "key", "glsa", "key created")
        hmcset.put(con, "test", "ops.upstream", "10.0.0.5")
        con.commit()
    finally:
        con.close()
    return zb


def _row(con, app="hmtree"):
    return con.execute("SELECT * FROM apps WHERE app=?", (app,)).fetchone()


def test_modes_follow_the_key(house):
    con = db.connect()
    try:
        rep = services.report(con, _row(con))
        assert rep["backup"]["mode"] == "enroll" and rep["backup"]["service"] == "bckp"
        assert rep["backup"]["host_dir"] == "/data/hmtree" and rep["backup"]["snapshot"] == "api/admin/hmc/backup"
        assert rep["monitoring"]["mode"] == "enroll" and rep["monitoring"]["service"] == "grafana"
        assert rep["monitoring"]["probe"] == f"{config.ORIGIN}/hmtree/healthz"
        con.execute("DELETE FROM app_keys WHERE app='bckp'")
        assert services.report(con, _row(con))["backup"]["mode"] == "describe"
        assert "no zerobyte key" in services.report(con, _row(con))["backup"]["why"]
        con.execute("DELETE FROM app_ops WHERE app='bckp'")
        assert "not deployed by HMC" in services.report(con, _row(con))["backup"]["why"]
    finally:
        con.close()


def test_enroll_adopts_the_hand_schedule_and_the_hook_takes_the_snapshot(house, monkeypatch):
    con = db.connect()
    try:
        line = services.enroll_backup(con, "hmtree", "mikolas")
        assert "adopted schedule hmtree (KdsczRRP), /hmtree on data" in line
        patch = [c for c in house.calls if c[0] == "PATCH"][0]
        assert patch[1] == "api/v1/backups/KdsczRRP"
        assert patch[2]["includePaths"] == ["/hmtree"]
        pre = patch[2]["backupWebhooks"]["pre"]
        assert pre["url"] == "http://10.0.0.5:8144/_hmc/api/backup/hook/hmtree"
        secret = pre["headers"][0].split("Bearer ", 1)[1]
        # only the hash is kept
        assert secret not in "\n".join(con.iterdump())
        assert not [c for c in house.calls if c[:2] == ("POST", "api/v1/backups")]
        con.commit()
    finally:
        con.close()

    from fastapi.testclient import TestClient
    c = TestClient(web.app)
    calls = []
    monkeypatch.setattr(ops, "snapshot", lambda con, app, issue: (calls.append(app), ("s1", "snapshot s1"))[1])
    assert c.post("/_hmc/api/backup/hook/hmtree").status_code == 404
    assert c.post("/_hmc/api/backup/hook/hmtree", headers={"Authorization": "Bearer wrong"}).status_code == 404
    # through Traefik or the tunnel: refused even with the secret
    assert c.post("/_hmc/api/backup/hook/hmtree", headers={
        "Authorization": f"Bearer {secret}", "X-Forwarded-For": "203.0.113.9"}).status_code == 404
    r = c.post("/_hmc/api/backup/hook/hmtree", headers={"Authorization": f"Bearer {secret}"})
    assert r.status_code == 200 and r.json()["note"] == "snapshot s1" and calls == ["hmtree"]

    def failing(con, app, issue):
        raise RuntimeError("admin.backup answered 500; nothing was changed")
    monkeypatch.setattr(ops, "snapshot", failing)
    r = c.post("/_hmc/api/backup/hook/hmtree", headers={"Authorization": f"Bearer {secret}"})
    assert r.status_code == 502          # zerobyte fails the run: no copy without the snapshot
    con = db.connect()
    try:
        st = services.schedule_state(con, "hmtree")
        assert st["last_status"] == "success" and st["last_at"] == 1791925203 and "500" in st["hook_note"]
        line = services.unenroll_backup(con, "hmtree", "mikolas")
        assert "disabled, snapshots kept" in line
        assert house.backups[0]["enabled"] is False and house.backups[0]["backupWebhooks"] is None
        assert not [c for c in house.calls if c[0] == "DELETE"]
    finally:
        con.close()


def test_enroll_creates_a_schedule_when_none_covers_the_directory(house):
    house.backups.clear()
    con = db.connect()
    try:
        line = services.enroll_backup(con, "hmtree", "mikolas")
        assert "created schedule hmtree (NEW00001), /hmtree on data" in line
        post = [c for c in house.calls if c[:2] == ("POST", "api/v1/backups")][0][2]
        assert post["volumeId"] == 2 and post["repositoryId"] == "019e-repo"
        assert post["retentionPolicy"] == services.RETENTION and post["cronExpression"] == services.default_cron("hmtree")
    finally:
        con.close()


def test_fresh_backup_sets_up_a_filesystem_volume_and_local_repository(house, monkeypatch):
    house.volumes.clear()
    house.repositories.clear()
    house.backups.clear()

    def zerobyte(con, svc, method, path, body=None, timeout=None):
        if (method, path) == ("POST", "api/v1/volumes"):
            if "sourceKind" not in body:
                raise services.Step('zerobyte POST api/v1/volumes: HTTP 400 [{"discriminator": "sourceKind"}]')
            assert body == {"name": "hmc-data", "sourceKind": "filesystem", "agentId": "local",
                            "trustedRootId": "local-filesystem", "relativePath": "host_root/data"}
            vol = {**body, "id": 2, "config": None}
            house.volumes.append(vol)
            return vol
        if (method, path) == ("POST", "api/v1/repositories"):
            assert body == {"name": "hmc-local", "config": {"backend": "local", "path": "/host_data/backups"}}
            repo = {"name": body["name"], "id": "local-repo"}
            house.repositories.append(repo)
            return {"repository": repo}
        if (method, path) == ("POST", "api/v1/backups"):
            index = len(house.backups) + 1
            backup = dict(body, id=index, shortId=f"NEW{index:05}")
            house.backups.append(backup)
            return backup
        return house(con, svc, method, path, body)

    monkeypatch.setattr(services, "_zb", zerobyte)
    with db.connect() as con:
        services.enroll_backup(con, "hmtree", "operator")
        services.enroll_backup(con, "hmtree", "operator")
    assert len(house.repositories) == len(house.volumes) == 1
    assert {b["name"]: b["includePaths"] for b in house.backups} == {
        "hmc": ["/hmc/backups", "/hmc/keys"], "hmtree": ["/hmtree"]}
    assert len(house.backups) == 2


def test_an_off_host_target_is_not_a_second_home_repository(house, monkeypatch):
    """MEGA connected makes zerobyte list two repositories; the schedule goes to the on-host one."""
    from app import offsite
    house.backups.clear()
    house.repositories.append({"id": "019f-mega", "shortId": "mEGA0001", "name": "hmc-mega"})
    monkeypatch.setattr(offsite, "state", lambda k: {"repository": "019f-mega", "repository_short": "mEGA0001",
                                                     "connected_at": 1} if k == "mega" else {})
    con = db.connect()
    try:
        services.enroll_backup(con, "hmtree", "mikolas")
        post = [c for c in house.calls if c[:2] == ("POST", "api/v1/backups")][0][2]
        assert post["repositoryId"] == "019e-repo"
        house.repositories.append({"id": "019g-other", "shortId": "oTHER001", "name": "by hand"})
        house.backups.clear()
        with pytest.raises(services.Step, match="2 on-host repositories"):
            services.enroll_backup(con, "hmtree", "mikolas")
    finally:
        con.close()


def test_enroll_refuses_an_app_hmc_did_not_deploy(house):
    con = db.connect()
    try:
        con.execute("DELETE FROM app_ops WHERE app='hmtree'")
        with pytest.raises(services.Step, match="not deployed by HMC"):
            services.enroll_backup(con, "hmtree", "mikolas")
    finally:
        con.close()


def test_default_cron_spreads_between_one_and_six():
    for app in ("hmtree", "hmtrip", "hmbi", "hmfoto", "a", "b"):
        m, h, *_ = services.default_cron(app).split()
        assert m in ("0", "15", "30", "45") and 1 <= int(h) <= 5


def test_services_api_needs_a_token(house):
    from fastapi.testclient import TestClient
    c = TestClient(web.app)
    assert c.get("/_hmc/api/ops/apps/hmtree/services").status_code == 401
    con = db.connect()
    try:
        tok = apitokens.create(con, "mikolas", "t", ["apps.read"])
        con.commit()
    finally:
        con.close()
    r = c.get("/_hmc/api/ops/apps/hmtree/services", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200 and r.json()["backup"]["mode"] and r.json()["monitoring"]["mode"]
    assert c.get("/_hmc/api/ops/apps/bckp/services", headers={"Authorization": f"Bearer {tok}"}).status_code == 404


def test_page_folds_and_package(house, admin):
    r = admin.get("/_hmc/registry/hmtree/backup")
    assert r.status_code == 200
    assert "Back up with zerobyte" in r.text and "/data/hmtree" in r.text
    r = admin.get("/_hmc/registry/hmtree/observability")
    assert "Monitor with Grafana" in r.text
    assert "Grafana package" not in r.text          # HMC runs Grafana: it enrolls, not exports
    r = admin.post("/_hmc/registry/hmtree/backup", data={"enroll": "1"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    r = admin.get("/_hmc/registry/hmtree/backup")
    assert "Stop backing up" in r.text and "00 23 * * *" in r.text
    r = admin.get("/_hmc/registry/hmtree/monitoring-package")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert {"README.txt", "dashboard.json", "alert-rules.yaml", "prometheus-probe.yml"} <= set(z.namelist())
    assert "prometheus-scrape.yml" not in z.namelist()      # no metrics declared
    got = admin.get("/_hmc/api/registry/hmtree/monitoring-package")      # HMC#554, the same as JSON
    assert got.headers["content-type"] == "application/zip" and got.content == r.content
    assert admin.get("/_hmc/api/registry/nope/monitoring-package").status_code == 404
    dash = json.loads(z.read("dashboard.json"))
    host = config.ORIGIN.split("//", 1)[1]
    assert dash["uid"] == "hmc-hmtree" and dash["panels"][0]["targets"][0]["expr"] == f'max(probe_success{{instance="{host}/hmtree"}})'


def test_zerobyte_error_drops_the_echoed_request():
    """A validation 400 echoes the body as `data`; enroll's body holds the hook secret."""
    raw = json.dumps({"data": {"backupWebhooks": {"pre": {"headers": ["Authorization: Bearer S3CRET"]}}},
                      "error": {"name": "ZodError", "message": "repositoryId: Required"}}).encode()
    out = services._zb_error(raw)
    assert "S3CRET" not in out and "repositoryId: Required" in out
    assert services._zb_error(b"<html>bad gateway</html>") == "<html>bad gateway</html>"


class Grafana:
    """A fake Grafana API: one Prometheus data source, folders, dashboards, alert rules, and the
    data sources HMC writes (`sources`)."""

    def __init__(self):
        self.calls, self.folders, self.dashboards, self.rules, self.sources = [], {}, {}, {}, {}

    def __call__(self, con, svc, method, path, body=None, missing_ok=False):
        self.calls.append((method, path))
        if (method, path) == ("GET", "api/datasources"):
            return [{"uid": "loki1", "type": "loki"}, {"uid": "PBFA97", "type": "prometheus", "isDefault": True}]
        if (method, path) == ("POST", "api/datasources"):
            self.sources[body["uid"]] = body
            return body
        if path.startswith("api/datasources/uid/"):
            uid = path.rsplit("/", 1)[1]
            if method == "PUT":
                self.sources[uid] = body
                return body
            return (self.sources.pop if method == "DELETE" else self.sources.get)(uid, None)
        if path.startswith("api/folders"):
            if method == "POST":
                self.folders[body["uid"]] = body
                return body
            return self.folders.get(path.rsplit("/", 1)[1]) if missing_ok else self.folders[path.rsplit("/", 1)[1]]
        if (method, path) == ("POST", "api/dashboards/db"):
            assert body["folderUid"] in self.folders and body["overwrite"]
            self.dashboards[body["dashboard"]["uid"]] = body["dashboard"]
            return {"status": "success"}
        if path.startswith("api/v1/provisioning/alert-rules"):
            uid = path.rsplit("/", 1)[1]
            if method == "POST":
                self.rules[body["uid"]] = body
                return body
            if uid not in self.rules:
                return None
            if method == "PUT":
                self.rules[uid] = body
                return body
            return self.rules.pop(uid) and {}
        if method == "DELETE" and path.startswith("api/dashboards/uid/"):
            return self.dashboards.pop(path.rsplit("/", 1)[1], None) and {}
        raise AssertionError((method, path))


@pytest.fixture
def watch(house, monkeypatch):
    gf, calls = Grafana(), []
    monkeypatch.setattr(services, "_gf", gf)
    real = agent.call

    def call(who, verb, app=None, **a):
        if not verb.startswith("monitor."):
            return real(who, verb, app, **a)        # the page's own reads go where they always do
        calls.append((verb, app, a))
        return {}
    monkeypatch.setattr(agent, "call", call)
    return gf, calls


def test_monitoring_enroll_and_stop(watch, admin):
    gf, calls = watch
    r = admin.post("/_hmc/registry/hmtree/monitoring", data={"enroll": "1"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    host = config.ORIGIN.split("//", 1)[1]
    assert calls == [("monitor.put", "hmtree", {"probe": {
        "url": f"{config.ORIGIN}/hmtree/healthz", "instance": f"{host}/hmtree"}})]   # no metrics declared
    dash = gf.dashboards["hmc-hmtree"]
    assert dash["id"] is None and dash["title"].endswith("(HMC)")
    # installed there is no browser Back, and Grafana has no <hm-bar> (part 5)
    assert dash["links"][0]["url"] == f"{config.ORIGIN}/_hmc/registry/hmtree"
    rule = gf.rules["hmc-hmtree-down"]
    assert rule["folderUID"] == "hmc-apps" and rule["condition"] == "C" and rule["noDataState"] == "OK"
    assert rule["data"][0]["datasourceUid"] == "PBFA97"          # looked up, not assumed
    assert rule["data"][0]["model"]["expr"] == f'probe_success{{instance="{host}/hmtree"}}'
    r = admin.get("/_hmc/registry/hmtree/observability")
    assert "Stop monitoring" in r.text and 'aria-label="Health watched" disabled checked' in r.text
    assert 'href="/grafana/d/hmc-hmtree">Open dashboard' in r.text
    # again: the folder and rule are reused, not duplicated
    assert admin.post("/_hmc/registry/hmtree/monitoring", data={"enroll": "1"}, follow_redirects=False).status_code == 303
    assert [c for c in gf.calls if c == ("POST", "api/folders")] == [("POST", "api/folders")]
    assert [c for c in gf.calls if c == ("POST", "api/v1/provisioning/alert-rules")] == [
        ("POST", "api/v1/provisioning/alert-rules")]
    r = admin.post("/_hmc/registry/hmtree/monitoring", data={"enroll": "0"}, follow_redirects=False)
    assert r.status_code == 303
    assert calls[-1] == ("monitor.delete", "hmtree", {}) and not gf.rules and not gf.dashboards
    assert "Monitor with Grafana" in admin.get("/_hmc/registry/hmtree/observability").text


def test_monitoring_scrape_target_from_declared_metrics(watch):
    con = db.connect()
    try:
        row = _row(con)
        mon = services.monitoring(con, row) | {"metrics": "http://10.0.0.5:8142/hmtree/metrics"}
        assert services.monitor_targets(row, mon)["scrape"] == {"port": 8142, "path": "/hmtree/metrics"}
        with pytest.raises(services.Step, match="not on HMC's upstream"):
            services.monitor_targets(row, mon | {"metrics": "http://evil.example:80/m"})
        with pytest.raises(services.Step, match="nothing to probe"):
            services.monitor_targets(row, mon | {"probe": None})
    finally:
        con.close()


def test_unticked_checks_leave_the_targets_and_the_dashboard():
    mon = {"metrics": "http://h:1/m", "series": [{"name": "a"}, {"name": "b"}], "off": ["b"]}
    assert services.watched(mon)["series"] == [{"name": "a"}] and services.watched(mon)["metrics"]
    assert services.watched(mon | {"off": ["metrics"]}) | {"off": None} == {
        "metrics": None, "series": [], "off": None}


def test_monitoring_checks_save_keeps_health_and_stores_what_was_unticked(watch, admin, monkeypatch):
    real = services.monitoring
    monkeypatch.setattr(services, "monitoring", lambda con, row: real(con, row) | {
        "metrics": "http://10.0.0.5:8142/hmtree/metrics", "series": [{"name": "hmtree_people_total"}]})
    monkeypatch.setattr(services, "exposition", lambda url: {})
    r = admin.post("/_hmc/registry/hmtree/monitoring/checks", data={"on": "metrics"}, follow_redirects=False)
    assert r.status_code == 303
    con = db.connect()
    try:
        assert services.checks_off(con, "hmtree") == ["hmtree_people_total"]
    finally:
        con.close()
    page = admin.get("/_hmc/registry/hmtree/observability").text
    assert 'value="hmtree_people_total" aria-label="hmtree_people_total watched">' in page    # unticked
    assert 'value="metrics" aria-label="Metrics watched" checked>' in page


def test_schedule_yaml_is_checked_before_zerobyte_sees_it():
    assert services.parse_schedule("cron: 15 04 * * *\nretention:\n  keepLast: 3\n") == (
        "15 04 * * *", {"keepLast": 3})
    for bad, why in (("cron: 1 2 3\n", "five fields"), ("cron: 0 1 * * *\nretention: {keepAll: 1}\n", "retention"),
                     ("cron: 0 1 * * *\nretention: {keepLast: 0}\n", "keeps nothing"),
                     ("cron: 0 1 * * *\nuser: x\n", "nothing else"), ("cron: [\n", "not YAML")):
        with pytest.raises(services.Step, match=why):
            services.parse_schedule(bad)


def test_change_schedule_patches_zerobyte_and_a_refusal_comes_back_typed(house, admin):
    assert admin.post("/_hmc/registry/hmtree/backup", data={"enroll": "1"}).status_code == 200
    page = admin.get("/_hmc/registry/hmtree/backup").text
    assert "<summary>Change schedule</summary>" in page and "keepLast: 3" in page
    r = admin.post("/_hmc/registry/hmtree/backup/schedule",
                   data={"yaml": "cron: 30 02 * * *\nretention:\n  keepLast: 5\n  keepDaily: 7\n"},
                   follow_redirects=False)
    assert r.status_code == 303
    b = house.backups[0]
    assert b["cronExpression"] == "30 02 * * *" and b["retentionPolicy"] == {"keepLast": 5, "keepDaily": 7}
    r = admin.post("/_hmc/registry/hmtree/backup/schedule", data={"yaml": "cron: nope\n"})
    assert r.status_code == 400 and "five fields" in r.text and "cron: nope" in r.text
    assert '<details class="folditem" id="backup-schedule" open>' in r.text


EXPO = """# HELP hmtree_people_total people
# TYPE hmtree_people_total gauge
hmtree_people_total 1234
# TYPE hmtree_people_by_sex gauge
hmtree_people_by_sex{sex="f"} 600
hmtree_people_by_sex{sex="m"} 634
# TYPE hmtree_login_failure_total counter
hmtree_login_failure_total 3
# TYPE hmtree_build_info gauge
hmtree_build_info{version="2.16.3"} 1
# TYPE hmtree_media_bytes gauge
hmtree_media_bytes{kind="photo"} 1e9
"""


def test_exposition_and_dashboard_by_kind(monkeypatch):
    """Part 5: the exposition decides the panel. `_total` alone would chart hmtree_people_total
    as a rate; it is a gauge."""
    class R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(services.urllib.request, "urlopen", lambda url, timeout: R(EXPO.encode()))
    expo = services.exposition("http://10.0.0.5:8142/hmtree/metrics")
    assert expo["hmtree_people_by_sex"] == {"type": "gauge", "labels": ["sex"]}
    assert expo["hmtree_people_total"]["type"] == "gauge"
    mon = {"probe_instance": "h/hmtree", "metrics": "http://10.0.0.5:8142/hmtree/metrics", "series": [
        {"name": "hmtree_people_total", "meaning": "people in the tree"},
        {"name": "hmtree_people_by_sex", "meaning": "people by sex"},
        {"name": "hmtree_login_failure_total", "meaning": "failed sign-ins"},
        {"name": "hmtree_media_bytes", "meaning": "media size"}]}
    d = services.dashboard("hmtree", "HMtree", mon, expo)
    by = {x["title"]: x for x in d["panels"]}
    assert by["Answering"]["targets"][0]["expr"] == 'max(probe_success{instance="h/hmtree"})'   # one tile
    assert by["Version"]["targets"][0]["legendFormat"] == "{{version}}"
    assert by["people in the tree"]["type"] == "stat"
    assert by["people in the tree"]["targets"][0]["expr"] == 'hmtree_people_total{job="hmtree"}'
    assert by["people by sex"]["type"] == "bargauge" and by["people by sex"]["targets"][0]["legendFormat"] == "{{sex}}"
    assert by["media size"]["fieldConfig"]["defaults"]["unit"] == "bytes"
    assert by["failed sign-ins, per hour"]["targets"][0]["expr"] == 'increase(hmtree_login_failure_total{job="hmtree"}[1h])'
    for x in d["panels"]:                     # nothing overlaps, nothing past the 24 columns
        g = x["gridPos"]
        assert g["x"] + g["w"] <= 24
        for o in d["panels"]:
            h = o["gridPos"]
            assert o is x or not (g["x"] < h["x"] + h["w"] and h["x"] < g["x"] + g["w"]
                                  and g["y"] < h["y"] + h["h"] and h["y"] < g["y"] + g["h"]), (x["title"], o["title"])
    # metrics that do not answer: plain values, the probe still drawn
    monkeypatch.setattr(services.urllib.request, "urlopen", lambda url, timeout: (_ for _ in ()).throw(OSError("x")))
    assert services.exposition("http://10.0.0.5:8142/hmtree/metrics") == {}


def test_monitor_tick_resyncs_only_on_change(watch, admin, monkeypatch):
    gf, calls = watch
    assert admin.post("/_hmc/registry/hmtree/monitoring", data={"enroll": "1"}, follow_redirects=False).status_code == 303
    n = len(calls)
    services.monitor_tick()
    assert len(calls) == n                    # nothing changed, nothing written
    monkeypatch.setattr(services, "back_link", lambda app: {"title": "Back to HMC", "url": "/x"})
    services.monitor_tick()
    assert len(calls) == n + 1 and gf.dashboards["hmc-hmtree"]["links"][0]["url"] == "/x"
    con = db.connect()
    try:
        assert con.execute("SELECT 1 FROM audit WHERE action='monitoring-resync' AND target='hmtree'").fetchone()
    finally:
        con.close()
    services.monitor_tick()
    assert len(calls) == n + 1


def test_package_rule_does_not_fire_while_up(house):
    """The describe package's rule: hm's shape, not `probe_success < 1` with NoData alerting."""
    con = db.connect()
    try:
        z = zipfile.ZipFile(io.BytesIO(services.package(con, _row(con))))
        r = json.loads(z.read("alert-rules.yaml"))["groups"][0]["rules"][0]
        assert r["noDataState"] == "OK" and r["condition"] == "C" and "< 1" not in r["data"][0]["model"]["expr"]
        assert "folderUID" not in r and "ruleGroup" not in r
    finally:
        con.close()


# --- part 6: catalogue apps from their Operations page, and the System schedules ---------------

def test_adapter_adopts_across_volumes_without_a_webhook(house, admin):
    """Resilio's hand schedule copies /data/resilio on the root volume: adopted there, not a second
    one on `data`; no admin.backup, so no webhook that would fail the copy while HMC is down."""
    house.backups.append({"id": 7, "shortId": "VEFNZJMZ", "name": "sync", "volumeId": 7, "repositoryId": "019e-repo",
                          "includePaths": ["/data/resilio"], "cronExpression": "00 02 * * *", "enabled": True})
    con = db.connect()
    try:
        _app(con, "resilio", {"adapter": "resilio"}, "http://10.0.0.5:8888/", "", state="adapter",
             manifest={"image": "resilio:3"})
        con.commit()
    finally:
        con.close()
    asked = []

    def fake(who, verb, app=None, **a):
        asked.append(verb)
        return {"owner": "hand", "unit": "active"} if verb == "status" else {"lines": []}
    real = agent.call, agent.read
    agent.call = agent.read = fake
    try:
        r = admin.get("/_hmc/ops/resilio/backup")
    finally:
        agent.call, agent.read = real
    assert r.status_code == 200 and "Back up with zerobyte" in r.text and "snapshot step" not in r.text
    # a plain view never waits on the logs: Resilio's took 10 s and the page showed Offline (part 5)
    assert "logs" not in asked
    r = admin.post("/_hmc/registry/resilio/backup", data={"enroll": "1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/_hmc/ops/resilio/backup?m=saved"
    patch = [c for c in house.calls if c[0] == "PATCH"][0]
    assert patch[1] == "api/v1/backups/VEFNZJMZ" and patch[2]["includePaths"] == ["/data/resilio"]
    assert patch[2]["backupWebhooks"] is None
    assert not [c for c in house.calls if c[:2] == ("POST", "api/v1/backups")]
    con = db.connect()
    try:
        assert services.enrolled(con, "resilio", "backup")["hook_hash"] == ""
    finally:
        con.close()
    # an empty hash never authorises the hook
    assert admin.post("/_hmc/api/backup/hook/resilio", headers={"Authorization": "Bearer "}).status_code == 404
    assert "Stop backing up" in admin.get("/_hmc/ops/resilio/backup").text


@pytest.fixture
def system(house):
    """The house's other schedules: cnfg on its own volume, hmc on `data`, an unused `var`
    volume, zerobyte's own restore volume, and hmtree's schedule enrolled."""
    house.volumes += [{"id": 1, "shortId": "vCnfg", "name": "cnfg", "config": {"backend": "directory", "path": "/host_root/cnfg"}},
                      {"id": 4, "shortId": "vVar", "name": "var", "config": {"backend": "directory", "path": "/host_root/var"}},
                      {"id": 5, "shortId": "vBck", "name": "data_backups", "config": {"backend": "directory", "path": "/host_data/backups"}}]
    house.backups += [{"id": 1, "shortId": "ducPF7-W", "name": "cnfg", "volumeId": 1, "repositoryId": "019e-repo",
                       "includePaths": ["/hmaut", "/pods"], "excludePatterns": [], "cronExpression": "30 01 * * *",
                       "enabled": True, "retentionPolicy": {"keepDaily": 3}, "lastBackupStatus": "success"},
                      {"id": 18, "shortId": "xpi5D6Vp", "name": "hmc", "volumeId": 2, "repositoryId": "019e-repo",
                       "includePaths": ["/hmc"], "cronExpression": "00 03 * * *", "enabled": True,
                       "retentionPolicy": {"keepLast": 3}, "lastBackupStatus": "success"}]
    con = db.connect()
    try:
        services.enroll_backup(con, "hmtree", "mikolas")
        con.commit()
    finally:
        con.close()
    return house


def test_system_report_owns_puts_back_and_deletes(system):
    con = db.connect()
    try:
        rep = services.system_report(con)
        assert rep["apps"] == 1 and rep["owned"] == []
        assert {f["name"] for f in rep["foreign"]} == {"cnfg", "hmc"}
        assert [v["name"] for v in rep["volumes"]] == ["root", "var"]     # data_backups is zerobyte's own
        assert "owned schedule cnfg" in services.own_schedule(con, "ducPF7-W", "mikolas")
        with pytest.raises(services.Step, match="belongs to an app"):
            services.own_schedule(con, "KdsczRRP", "mikolas")
        rep = services.system_report(con)
        assert [(o["name"], o["state"]) for o in rep["owned"]] == [("cnfg", "as owned")]
        # drift, then put back: PATCH to the owned values
        system.backups[1]["cronExpression"] = "00 05 * * *"
        assert services.system_report(con)["owned"][0]["differs"] == ["cronExpression"]
        services.put_back(con, "cnfg", "mikolas")
        assert system.backups[1]["cronExpression"] == "30 01 * * *"
        assert services.system_report(con)["owned"][0]["state"] == "as owned"
        # gone, then put back: made again on the same volume
        system.backups = [b for b in system.backups if b["name"] != "cnfg"]
        assert services.system_report(con)["owned"][0]["state"] == "missing"
        assert "made again (NEW00001)" in services.put_back(con, "cnfg", "mikolas")
        post = [c for c in system.calls if c[:2] == ("POST", "api/v1/backups")][-1][2]
        assert post["volumeId"] == 1 and post["includePaths"] == ["/hmaut", "/pods"] and post["name"] == "cnfg"
        # the rest: delete the foreign one and the unused volume, never an app's
        with pytest.raises(services.Step, match="owned by HMC or an app"):
            services.delete_schedule(con, "KdsczRRP", "mikolas")
        assert "snapshots kept" in services.delete_schedule(con, "xpi5D6Vp", "mikolas")
        assert "no file touched" in services.delete_volume(con, "vVar", "mikolas")
        with pytest.raises(services.Step, match="in use"):
            services.delete_volume(con, "vData", "mikolas")
        rep = services.system_report(con)
        assert rep["foreign"] == [] and [v["name"] for v in rep["volumes"]] == ["root"]
        assert "released" in services.release(con, "cnfg", "mikolas")
        acts = [r["action"] for r in con.execute("SELECT action FROM audit WHERE action LIKE 'backup-%' ORDER BY id")]
        assert acts[-6:] == ["backup-own", "backup-put-back", "backup-put-back", "backup-delete",
                             "backup-delete-volume", "backup-release"]
    finally:
        con.close()


def test_system_page_backup_fold(system, admin):
    r = section(admin, "system")
    assert r.status_code == 200 and "4 not HMC" in r.text and "var" in r.text
    r = admin.post("/_hmc/system/backup", data={"action": "own", "ref": "xpi5D6Vp"})
    assert r.status_code == 200 and "Owned schedule hmc" in r.text
    r = admin.post("/_hmc/system/backup", data={"action": "delete", "ref": "KdsczRRP"})
    assert r.status_code == 400 and "owned by HMC or an app" in r.text
    assert admin.post("/_hmc/system/backup", data={"action": "nope", "ref": "x"}).status_code == 400


def test_back_up_now_on_system_and_on_the_apps_fold(system, admin):
    """a Back up now button on System > Backup and on the app's Backup fold."""
    page = section(admin, "system")
    assert page.count(">Back up&nbsp;now</button>") == 2                     # cnfg and hmc, not hmtree's
    r = admin.post("/_hmc/system/backup", data={"action": "run", "ref": "ducPF7-W"})
    assert r.status_code == 200 and "Backup cnfg (ducPF7-W) started now" in r.text
    assert ("POST", "api/v1/backups/ducPF7-W/run", {}) in system.calls
    r = admin.post("/_hmc/system/backup", data={"action": "run", "ref": "KdsczRRP"})
    assert r.status_code == 400 and "run it on that app" in r.text
    assert ">Back up now</button>" in admin.get("/_hmc/registry/hmtree/backup").text
    r = admin.post("/_hmc/registry/hmtree/backup/run", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("?m=backup-started")
    assert ("POST", "api/v1/backups/KdsczRRP/run", {}) in system.calls
    con = db.connect()
    try:
        acts = [a["detail"] for a in con.execute("SELECT detail FROM audit WHERE action='backup-run'")]
    finally:
        con.close()
    assert acts == ["backup cnfg (ducPF7-W) started now", "backup hmtree (KdsczRRP) started now"]


def test_the_backup_page_comes_before_the_backup_service_answers(system, admin):
    """HMC#734: a call per schedule is the page's wait, so it opens empty and is filled in."""
    from app import menuweb
    system.calls.clear()
    page = admin.get("/_hmc/system/offsite").text
    assert system.calls == [] and 'data-panel-src="/_hmc/system/offsite?fragment=1"' in page
    part = admin.get("/_hmc/system/offsite?fragment=1").text
    assert "4 not HMC" in part and "<main" not in part
    assert menuweb.spans(part) and part in admin.get("/_hmc/system/offsite?whole=1").text
