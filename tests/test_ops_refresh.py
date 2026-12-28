"""docs/architecture.md Parts B and C against the real agent on the fake driver (as test_ops.py): settings
saved as a delta, "image and latest manifest" with its conflict stop, fresh redeploy, and the
agent's wipe."""
import json
import re

import pytest

from app import web  # noqa: F401  (first: the import order the module cycle needs)
from app import agent, catalogue, db, ops, overrides
from test_ops import Host, host, state  # noqa: F401  (puts agent/ on sys.path)

import hmc_agent as A  # noqa: E402

REG = "reg.example/hm/hmdemo"
V1, V2, V3 = (f"{REG}:{t}" for t in ("v1", "v2", "v3"))
JWKS = {"keys": [{"kid": "k1"}]}


def label(memory="2Gi", cpu="1000m", **extra):
    return {"contract": "1.4", "name": "hmdemo", "port": 3000, "health": "/healthz",
            "env": {"DB": "/data/a.db", "MODE": "x"},
            "volumes": [{"name": "data", "mount": "/data"}],
            "limits": {"memory": memory, "cpu": cpu}, "run_as": 1000, **extra}


@pytest.fixture
def reg(host):
    host.allow = {**host.allow, "registries": ["localhost/", "reg.example/"]}
    host.drv.labels = {}
    for img, doc in ((V1, label()), (V2, label("3Gi")), (V3, label())):
        host.drv.labels[img] = {"hm.deploy": json.dumps(doc)}
        host.boots[img] = True
        host.health[img] = 200
    return host


def install(reg):
    doc = json.loads(reg.drv.labels[V1]["hm.deploy"])
    m = catalogue.manifest(doc, "hmdemo", V1, 3500, JWKS)
    op = ops.deploy("hmdemo", m, {}, "mikolas", baseline=m)
    assert state(op)["state"] == "ok", state(op)["detail"]
    return m


def cfg():
    con = db.connect()
    try:
        return ops.settings(con, "hmdemo")
    finally:
        con.close()


def edit(fn):
    con = db.connect()
    try:
        m = cfg()["manifest"]
        wanted = overrides.strip(m)
        fn(wanted)
        return ops.save_manifest(con, "hmdemo", wanted, "mikolas")
    finally:
        con.close()


def test_install_stores_the_baseline_and_no_delta(reg):
    install(reg)
    c = cfg()
    assert c["baseline_from"] == V1 and c["overrides"] == {}


def test_label_change_with_no_override_is_taken(reg):
    install(reg)
    op = ops.refresh("hmdemo", "v2", "mikolas", lambda a: None, JWKS)
    assert state(op)["state"] == "ok", state(op)["detail"]
    c = cfg()
    assert c["manifest"]["limits"]["memory"] == "3Gi" and c["manifest"]["image"] == V2
    assert c["baseline_from"] == V2 and c["overrides"] == {}
    assert reg.image() == V2


def test_override_elsewhere_survives(reg):
    install(reg)
    edit(lambda w: (w["limits"].update(cpu="4000m"), w["env"].update(EXTRA="1")))
    op = ops.refresh("hmdemo", "v2", "mikolas", lambda a: None, JWKS)
    assert state(op)["state"] == "ok", state(op)["detail"]
    m = cfg()["manifest"]
    assert m["limits"] == {"memory": "3Gi", "cpu": "4000m"} and m["env"]["EXTRA"] == "1"
    assert "2 setting(s) of yours kept" in state(op)["detail"]


def test_both_changed_stops_then_the_choice_applies(reg):
    install(reg)
    edit(lambda w: w["limits"].update(memory="4Gi"))
    op = ops.refresh("hmdemo", "v2", "mikolas", lambda a: None, JWKS)
    assert state(op)["state"] == "stopped"
    assert reg.image() == V1                                   # nothing applied
    p = cfg()["pending"]
    assert p["tag"] == "v2" and [c["key"] for c in p["conflicts"]] == ["limits.memory"]
    assert p["conflicts"][0]["mine"] == "4Gi" and p["conflicts"][0]["shipped"] == "3Gi"
    op = ops.refresh("hmdemo", "v2", "mikolas", lambda a: None, JWKS, {"limits.memory": "mine"})
    assert state(op)["state"] == "ok", state(op)["detail"]
    assert cfg()["manifest"]["limits"]["memory"] == "4Gi" and cfg()["pending"] is None


def test_take_shipped_drops_the_override(reg):
    install(reg)
    edit(lambda w: w["limits"].update(memory="4Gi"))
    op = ops.refresh("hmdemo", "v2", "mikolas", lambda a: None, JWKS, {"limits.memory": "shipped"})
    assert state(op)["state"] == "ok", state(op)["detail"]
    assert cfg()["manifest"]["limits"]["memory"] == "3Gi" and cfg()["overrides"] == {}


def test_no_baseline_asks_every_difference_keep_is_default_safe(reg):
    m = {"image": V1, "ports": [{"container": 3000, "host": 3500}], "run_as": 1000,
         "volumes": [{"name": "data", "mount": "/data"}],
         "env": {"DB": "/data/mine.db", "MODE": "x"}, "limits": {"memory": "2Gi", "cpu": "1000m"}}
    assert state(ops.deploy("hmdemo", m, {}, "mikolas"))["state"] == "ok"
    op = ops.refresh("hmdemo", "v2", "mikolas", lambda a: None, JWKS)
    assert state(op)["state"] == "stopped"
    keys = {c["key"] for c in cfg()["pending"]["conflicts"]}
    assert keys == {"env.DB", "limits.memory"}
    op = ops.refresh("hmdemo", "v2", "mikolas", lambda a: None, JWKS,
                     {"env.DB": "mine", "limits.memory": "shipped"})
    assert state(op)["state"] == "ok", state(op)["detail"]
    c = cfg()
    assert c["manifest"]["env"]["DB"] == "/data/mine.db" and c["manifest"]["limits"]["memory"] == "3Gi"
    assert c["manifest"]["env"]["HMDEMO_HMC_JWKS"]                   # house half added
    assert c["baseline_from"] == V2
    # A taken-over row had the default `/healthz`; the label's path under the base replaces it,
    # or a pending app is probed outside its base and reads unhealthy (op 67, 2026-10-09).
    assert c["health_path"] == "/hmdemo/healthz"


def test_no_boot_rolls_back_the_whole_row(reg):
    install(reg)
    reg.boots[V2] = False
    before = cfg()
    op = ops.refresh("hmdemo", "v2", "mikolas", lambda a: None, JWKS)
    assert state(op)["state"] == "rolled_back", state(op)["detail"]
    after = cfg()
    assert after["manifest"] == before["manifest"] and after["baseline_from"] == V1
    assert after["health_path"] == before["health_path"]


def test_local_image_is_refused_before_any_call(reg):
    m = {"image": "localhost/hmdemo:good", "ports": [{"container": 3000, "host": 3500}],
         "volumes": [{"name": "data", "mount": "/data"}], "run_as": 1000}
    assert state(ops.deploy("hmdemo", m, {}, "mikolas"))["state"] == "ok"
    op = ops.refresh("hmdemo", "v2", "mikolas", lambda a: None, JWKS)
    assert state(op)["state"] == "failed" and "Deployment" in state(op)["detail"]


def test_save_refuses_house_keys_and_what_the_agent_refuses(reg):
    install(reg)
    con = db.connect()
    try:
        m = cfg()["manifest"]
        with pytest.raises(ops.SettingsError, match="image"):
            ops.save_manifest(con, "hmdemo", {**overrides.strip(m), "image": V2}, "mikolas")
        with pytest.raises(ops.SettingsError, match="agent refuses"):
            ops.save_manifest(con, "hmdemo", {**overrides.strip(m), "network": "host"}, "mikolas")
    finally:
        con.close()
    assert cfg()["manifest"] == m and cfg()["overrides"] == {}


def test_reset_one_key_and_all(reg):
    install(reg)
    edit(lambda w: (w["limits"].update(memory="4Gi"), w["env"].update(MODE="y")))
    assert {overrides.label(p) for p, _ in overrides.leaves(cfg()["overrides"])} == {"limits.memory", "env.MODE"}
    con = db.connect()
    try:
        ops.reset(con, "hmdemo", "mikolas", ("limits", "memory"))
        assert cfg()["overrides"] == {"env": {"MODE": "y"}}
        ops.reset(con, "hmdemo", "mikolas")
        assert cfg()["overrides"] == {}
    finally:
        con.close()


def test_reinstall_needs_a_snapshot(reg):
    install(reg)
    op = ops.reinstall("hmdemo", "v1", "mikolas", lambda a: None, JWKS)
    assert state(op)["state"] == "failed" and "snapshot" in state(op)["detail"]
    assert A.data_dir(reg.cfg, "hmdemo").exists()


def test_reinstall_moves_data_aside_and_starts_fresh(reg, monkeypatch):
    install(reg)
    edit(lambda w: w["limits"].update(memory="4Gi"))
    marker = A.data_dir(reg.cfg, "hmdemo", "data") / "old.db"
    marker.write_text("x")
    monkeypatch.setattr(ops, "snapshot", lambda con, app, issue: ("snap-1", "snapshot snap-1"))
    op = ops.reinstall("hmdemo", "v3", "mikolas", lambda a: None, JWKS)
    r = state(op)
    assert r["state"] == "ok", r["detail"]
    assert r["snapshot"] == "snap-1" and r["kind"] == "reinstall" and "moved to" in r["detail"]
    assert not marker.exists() and A.data_dir(reg.cfg, "hmdemo", "data").is_dir()
    kept = list((A.wiped_dir(reg.cfg)).iterdir())
    assert len(kept) == 1 and (kept[0] / "data" / "old.db").read_text() == "x"
    c = cfg()
    assert c["overrides"] == {} and c["manifest"]["image"] == V3


def install_with_secret(reg):
    """install(), with a generated secret held by podman, as a label that declares one gives."""
    for img in (V1, V3):
        reg.drv.labels[img] = {"hm.deploy": json.dumps(label(secrets=[{"name": "HMDEMO_SECRET", "generate": True}]))}
    doc = json.loads(reg.drv.labels[V1]["hm.deploy"])
    m = catalogue.manifest(doc, "hmdemo", V1, 3500, JWKS)
    m["secrets"] = ["HMDEMO_SECRET"]
    op = ops.deploy("hmdemo", m, {"HMDEMO_SECRET": "old-v4lue"}, "mikolas", baseline=m)
    assert state(op)["state"] == "ok", state(op)["detail"]


def test_reinstall_with_data_back_keeps_data_secrets_and_settings(reg, monkeypatch):
    """docs/architecture.md: the data is a copy of the moved-aside original, the secret podman holds
    stays, and the operator's settings are composed over the new label."""
    install_with_secret(reg)
    edit(lambda w: w["env"].update(DB="/data/mine.db"))
    d = A.data_dir(reg.cfg, "hmdemo", "data")
    (d / "mine.db").write_text("rows")
    (d / "sub").mkdir()
    (d / "sub" / "x").write_text("y")
    (d / "link").symlink_to("mine.db")
    monkeypatch.setattr(ops, "snapshot", lambda con, app, issue: ("snap-1", "snapshot snap-1"))
    op = ops.reinstall("hmdemo", "v3", "mikolas", lambda a: None, JWKS, keep_data=True)
    r = state(op)
    assert r["state"] == "ok", r["detail"]
    assert "data copied back" in r["detail"] and "original kept at" in r["detail"]
    assert (d / "mine.db").read_text() == "rows" and (d / "sub" / "x").read_text() == "y"
    assert (d / "link").is_symlink()
    kept = list(A.wiped_dir(reg.cfg).iterdir())
    assert len(kept) == 1 and (kept[0] / "data" / "mine.db").read_text() == "rows"
    assert reg.drv.secrets[A.secret_name("hmdemo")] == {"HMDEMO_SECRET": "old-v4lue"}
    c = cfg()
    assert c["manifest"]["image"] == V3 and c["manifest"]["env"]["DB"] == "/data/mine.db"
    assert c["overrides"] == {"env": {"DB": "/data/mine.db"}}


def test_generated_secret_on_update_is_created_before_the_new_image(reg):
    """HMC#664: v2 declares a `generate: true` secret v1 did not; the update creates it, and a
    typed one still refuses before anything is applied."""
    install(reg)
    reg.drv.labels[V2] = {"hm.deploy": json.dumps(label(secrets=[{"name": "HMDEMO_SEAL", "generate": True}]))}
    op = ops.refresh("hmdemo", "v2", "mikolas", lambda a: None, JWKS)
    assert state(op)["state"] == "ok", state(op)["detail"]
    held = reg.drv.secrets[A.secret_name("hmdemo")]
    assert list(held) == ["HMDEMO_SEAL"] and len(held["HMDEMO_SEAL"]) >= 32
    assert cfg()["manifest"]["secrets"] == ["HMDEMO_SEAL"] and reg.image() == V2
    reg.drv.labels[V3] = {"hm.deploy": json.dumps(label(secrets=[{"name": "HMDEMO_SEAL", "generate": True},
                                                                  {"name": "HMDEMO_TYPED"}]))}
    op = ops.refresh("hmdemo", "v3", "mikolas", lambda a: None, JWKS)
    assert state(op)["state"] == "failed" and "HMDEMO_TYPED" in state(op)["detail"]
    assert reg.image() == V2 and list(reg.drv.secrets[A.secret_name("hmdemo")]) == ["HMDEMO_SEAL"]


def test_generated_secret_on_update_waits_for_the_app_before_the_snapshot(reg, monkeypatch):
    """The agent restarts the old image to hold the new secret; the snapshot asks the app itself,
    so it comes only after the app runs again (hmfoto op 1035)."""
    install(reg)
    reg.drv.labels[V2] = {"hm.deploy": json.dumps(label(secrets=[{"name": "HMDEMO_SEAL", "generate": True}]))}
    seen, real = [], ops.wait_running
    monkeypatch.setattr(ops, "wait_running", lambda *a: seen.append("running") or real(*a))
    monkeypatch.setattr(ops, "snapshot", lambda con, app, issue, unsaved=False: seen.append("snapshot") or ("snap-1", "snapshot snap-1"))
    op = ops.refresh("hmdemo", "v2", "mikolas", lambda a: None, JWKS)
    assert state(op)["state"] == "ok", state(op)["detail"]
    assert seen[:2] == ["running", "snapshot"], seen


def test_reinstall_with_data_back_refuses_what_refresh_would_stop(reg, monkeypatch):
    install(reg)
    monkeypatch.setattr(ops, "snapshot", lambda con, app, issue: ("snap-1", "snapshot snap-1"))
    # A key changed here and in the new label: refresh would ask, so Fresh does not guess.
    edit(lambda w: w["limits"].update(memory="4Gi"))
    marker = A.data_dir(reg.cfg, "hmdemo", "data") / "old.db"
    marker.write_text("x")
    op = ops.reinstall("hmdemo", "v2", "mikolas", lambda a: None, JWKS, keep_data=True)
    assert state(op)["state"] == "failed" and "Image and latest manifest" in state(op)["detail"]
    assert marker.read_text() == "x" and not A.wiped_dir(reg.cfg).exists()
    # No baseline: nothing tells the operator's settings from the image's.
    con = db.connect()
    con.execute("UPDATE app_ops SET baseline=NULL WHERE app='hmdemo'")
    con.commit()
    con.close()
    op = ops.reinstall("hmdemo", "v3", "mikolas", lambda a: None, JWKS, keep_data=True)
    assert state(op)["state"] == "failed" and "no baseline" in state(op)["detail"]


def test_agent_wipe_keep_data_rolls_back_a_bad_copy(reg, monkeypatch):
    install(reg)
    req = {"verb": "wipe", "app": "hmdemo", "confirm": "hmdemo"}
    (A.data_dir(reg.cfg, "hmdemo", "data") / "a.db").write_text("1")
    monkeypatch.setattr(A, "_tally", lambda d: (1, 1) if "wiped" in str(d) else (0, 0))
    reg.drv.calls.clear()
    out = A.handle(reg.cfg, reg.allow, reg.drv, {**req, "keep_data": True})
    assert not out["ok"] and "original is back in place" in out["error"]
    assert (A.data_dir(reg.cfg, "hmdemo", "data") / "a.db").read_text() == "1"
    assert list(A.wiped_dir(reg.cfg).iterdir()) == []
    assert ("restart", "hmdemo", False) in reg.drv.calls
    monkeypatch.undo()
    out = A.handle(reg.cfg, reg.allow, reg.drv, {**req, "keep_data": True})
    assert out["ok"], out
    assert out["out"]["copied_back"]["entries"] >= 2
    assert (A.data_dir(reg.cfg, "hmdemo", "data") / "a.db").read_text() == "1"
    out = A.handle(reg.cfg, reg.allow, reg.drv, {**req, "keep_data": "yes"})
    assert not out["ok"] and "keep_data" in out["error"]


def test_agent_wipe_wants_the_name(reg):
    install(reg)
    out = A.handle(reg.cfg, reg.allow, reg.drv, {"verb": "wipe", "app": "hmdemo"})
    assert not out["ok"] and "confirm" in out["error"]
    assert A.data_dir(reg.cfg, "hmdemo").exists()


# --- the page -----------------------------------------------------------------

def test_page_form_saves_a_delta_and_reinstall_wants_the_name(reg, admin, monkeypatch):
    install(reg)
    monkeypatch.setattr(ops, "tags", lambda *a, **k: ["v3", "v2", "v1"])
    assert "v1 (running)" in admin.get("/_hmc/ops/hmdemo/redeploy").text
    page = admin.get("/_hmc/ops/hmdemo/deployment").text
    assert "Deployment settings" in page and "As shipped by" in page
    # HMC#258: memory is not in the manifest; a form without it leaves the solution size's
    r = admin.post("/_hmc/ops/hmdemo/manifest", data={"repo": REG, "cpu": "500m",
                                                      "env": "DB=/data/a.db\nMODE=x\nNEW=1"},
                   follow_redirects=False)
    assert r.status_code == 303, r.text
    assert cfg()["overrides"] == {"limits": {"cpu": "500m"}, "env": {"NEW": "1"}}
    page = admin.get("/_hmc/ops/hmdemo/deployment").text
    assert "2 changed" in admin.get("/_hmc/ops/hmdemo").text and "Reset to shipped" in page
    r = admin.post("/_hmc/ops/hmdemo/manifest", data={"repo": REG, "memory": "", "cpu": "",
                                                      "env": "HMDEMO_HMC_JWKS={}"})
    assert r.status_code == 400 and "sign-in" in r.text
    r = admin.post("/_hmc/ops/hmdemo/reinstall", data={"tag": "v1", "confirm": "nope"})
    assert r.status_code == 400 and "Type hmdemo" in r.text
    r = admin.post("/_hmc/ops/hmdemo/manifest/reset", data={"key": ""}, follow_redirects=False)
    assert r.status_code == 303 and cfg()["overrides"] == {}


def test_page_yaml_round_trip(reg, admin):
    install(reg)
    page = admin.get("/_hmc/ops/hmdemo/deployment").text
    assert "HMDEMO_HMC_JWKS" not in page.split("f-yaml")[1].split("</textarea>")[0]
    import yaml
    doc = overrides.strip(cfg()["manifest"])
    doc["limits"]["memory"] = "5Gi"
    r = admin.post("/_hmc/ops/hmdemo/manifest/yaml", data={"yaml": yaml.safe_dump(doc)}, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert cfg()["overrides"] == {"limits": {"memory": "5Gi"}}
    r = admin.post("/_hmc/ops/hmdemo/manifest/yaml", data={"yaml": "a: [unclosed"})
    assert r.status_code == 400 and "Not YAML" in r.text


# --- the API ------------------------------------------------------------------

def test_api_manifest_get_put_and_refresh(reg, client):
    from conftest import setup_admin
    from test_ops_api import H, make
    from test_ops import wait_idle
    setup_admin(client)
    install(reg)
    ro, rw = make("ro", "apps.read"), make("rw", "apps.read", "apps.update")
    base = "/_hmc/api/ops/apps/hmdemo"
    got = client.get(f"{base}/manifest", headers=H(ro)).json()
    assert got["baseline_from"] == V1 and got["overrides"] == {}
    assert client.put(f"{base}/manifest", json={"overrides": {}}, headers=H(ro)).status_code == 403
    r = client.put(f"{base}/manifest", json={"overrides": {"limits": {"memory": "4Gi"}}}, headers=H(rw))
    assert r.status_code == 200, r.text
    assert r.json()["overrides"] == {"limits": {"memory": "4Gi"}}
    r = client.put(f"{base}/manifest", json={"overrides": {"rootful": True, "limits": {"memory": "4Gi"}}}, headers=H(rw))
    assert not r.json()["effective"].get("rootful")           # a house key in a delta is ignored
    r = client.post(f"{base}/refresh", json={"tag": "v2"}, headers=H(rw))
    assert r.status_code == 202, r.text
    wait_idle("hmdemo")
    assert state(r.json()["op"])["state"] == "stopped"
    assert [c["key"] for c in client.get(f"{base}/manifest", headers=H(ro)).json()["pending"]["conflicts"]] \
        == ["limits.memory"]
    r = client.post(f"{base}/refresh", json={"tag": "v2", "choices": {"limits.memory": "shipped"}}, headers=H(rw))
    wait_idle("hmdemo")
    assert state(r.json()["op"])["state"] == "ok"
    assert cfg()["manifest"]["limits"]["memory"] == "3Gi"


def test_api_manifest_put_repository(reg, client):
    """The Deployment fold's repository field, through the API (2026-10-09, hmtrip)."""
    from conftest import setup_admin
    from test_ops_api import H, make
    setup_admin(client)
    install(reg)
    rw = make("rw", "apps.read", "apps.update")
    base = "/_hmc/api/ops/apps/hmdemo"
    tag = cfg()["manifest"]["image"].rsplit(":", 1)[1]
    assert client.put(f"{base}/manifest", json={"repository": "reg.example/hm/x:v1"},
                      headers=H(rw)).status_code == 400
    r = client.put(f"{base}/manifest", json={"repository": "elsewhere.example/hm/x"}, headers=H(rw))
    assert r.status_code == 400 and "registry" in r.json()["error"]
    r = client.put(f"{base}/manifest", json={"repository": "reg.example/hm/moved"}, headers=H(rw))
    assert r.status_code == 200, r.text
    assert r.json()["effective"]["image"] == f"reg.example/hm/moved:{tag}"


def test_page_update_offers_newer_releases_only(reg, admin, monkeypatch):
    """The normal Update, as HMC's own: newer release tags, newest first, through the label."""
    install(reg)
    monkeypatch.setattr(ops, "tags", lambda *a, **k: ["v2", "latest", "v3", "v1"])
    page = admin.get("/_hmc/ops/hmdemo/status").text
    form = re.search(r'<form method="post" action="([^"]+)" class="hmc-inline"><label class="sr-only" for="f-up-tag">.*?</form>', page, re.S)
    assert form and form.group(1).endswith("/hmdemo/refresh")
    assert re.findall(r'<option value="([^"]+)"', form.group(0)) == ["v3", "v2"]
    page = admin.get("/_hmc/ops/hmdemo/redeploy").text
    assert ">Fresh</h" in page and "Data back" in page
    monkeypatch.setattr(ops, "tags", lambda *a, **k: ["v1"])
    assert ">Up to date</button>" in admin.get("/_hmc/ops/hmdemo/status").text


def test_the_page_of_a_run_app_is_one_flat_list(reg, admin, monkeypatch):
    install(reg)
    monkeypatch.setattr(ops, "tags", lambda *a, **k: ["v2", "v1"])
    page = admin.get("/_hmc/ops/hmdemo").text
    rows = re.findall(r'id="part-(\w+)" [^>]*href="([^"]+)"', page)
    assert [r for r, _ in rows] == ["status", "deployment", "secrets", "web", "redeploy"], rows
    assert "<details" not in page.split("<main")[1].split("</main>")[0]
    assert all(href == f"/_hmc/ops/hmdemo/{r}" for r, href in rows), rows
    # HMC#391: Logs is an item of Status and update, beside Last 2 hours and Limits
    status = admin.get("/_hmc/ops/hmdemo/status").text
    assert all(f"<summary>{t}<" in status for t in ("Logs", "Last 2 hours", "Limits"))


def test_logs_load_when_the_fold_opens(reg, admin, monkeypatch):
    """2026-10-15: the agent's logs call was 0.8 s of a first app page view for a closed fold.
    The page carries a link that hmc.js fetches on open; right after an operation the lines
    stay inline."""
    from app import web
    install(reg)
    monkeypatch.setattr(ops, "tags", lambda *a, **k: ["v1"])
    con = db.connect()
    calls = []
    real = agent.read
    monkeypatch.setattr(agent, "read", lambda who, verb, *a, **k: calls.append(verb) or real(who, verb, *a, **k))
    # HMC#391: the Logs item sits in Status and update; an HMC-run app has no separate Logs fold
    parts = web._ops_folds(con, {"handle": "admin"}, "hmdemo", False)
    lazy = parts["status"]
    assert "logs" not in calls and parts["logs"] == ""
    assert 'data-panel-src="/_hmc/ops/hmdemo/logs?fragment=1"' in lazy
    assert 'href="/_hmc/ops/hmdemo/logs"' in lazy
    assert "<pre" in web._ops_folds(con, {"handle": "admin"}, "hmdemo", True)["status"]
    frag = admin.get("/_hmc/ops/hmdemo/logs?fragment=1")
    assert frag.status_code == 200 and frag.text.lstrip().startswith("<div class=\"hmc-log\" data-log>")
    page = admin.get("/_hmc/ops/hmdemo/logs").text
    assert "<pre class=\"hmc-copy\">" in page and "<html" in page


def test_open_status_lands_on_the_status_page(reg, admin, monkeypatch):
    """Attention's Open as it was sent before the flat page, and an operation's answer."""
    install(reg)
    monkeypatch.setattr(ops, "tags", lambda *a, **k: ["v1"])
    for old, new in (("?open=status", "/status"), ("?m=started", "/status?m=started"),
                     ("?open=deployment&m=saved", "/deployment?m=saved")):
        r = admin.get("/_hmc/ops/hmdemo" + old, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/_hmc/ops/hmdemo" + new


def test_a_first_deploy_writes_its_starters_where_missing(reg, monkeypatch):
    # Part D VM pair: Prometheus on a new host had no prometheus.yml and never started
    monkeypatch.setattr(catalogue, "entry_of",
                        lambda app: ({}, {"name": app, "files": ["data/"]}) if app == "hmdemo" else None)
    doc = json.loads(reg.drv.labels[V1]["hm.deploy"])
    m = catalogue.manifest(doc, "hmdemo", V1, 3500, JWKS)
    op = ops.deploy("hmdemo", m, {}, "mikolas", baseline=m,
                    starters={"data/conf/app.yml": ["a: 1", ""], "data/keep.yml": ["new"]})
    assert state(op)["state"] == "ok", state(op)["detail"]
    data = A.data_dir(reg.cfg, "hmdemo", "data")
    assert (data / "conf/app.yml").read_text() == "a: 1\n"
    (data / "keep.yml").write_text("mine\n")
    ops.deploy("hmdemo", m, {}, "mikolas", starters={"data/keep.yml": ["new"]})
    assert (data / "keep.yml").read_text() == "mine\n"


def test_an_hm_app_resolves_hmc_origin_to_the_host(reg, monkeypatch):
    # HMChatOps' pod reached nothing at HMC's origin: in a bridge pod the host's LAN address
    # is pasta's own (2026-11-08). The agent accepts the name and renders it as a host alias.
    from app import config
    doc = json.loads(reg.drv.labels[V1]["hm.deploy"])
    assert "host_names" not in catalogue.manifest(doc, "hmdemo", V1, 3500, JWKS)    # localhost
    monkeypatch.setattr(config, "ORIGIN", "https://hmc.example.org")
    m = catalogue.manifest(doc, "hmdemo", V1, 3500, JWKS)
    assert m["host_names"] == ["hmc.example.org"]
    op = ops.deploy("hmdemo", m, {}, "mikolas", baseline=m)       # the real agent takes it
    assert state(op)["state"] == "ok", state(op)["detail"]
