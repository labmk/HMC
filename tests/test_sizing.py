"""Sizing grades (HMC#258, app/sizing-grades.txt): the table is the only copy of an app's memory and
storage, the grade's memory is what the agent is sent, and an app with no row is refused before
anything is pulled or applied."""
import pytest

from app import db, ops, settings, sizing
from test_ops import state
from test_secrets_ui import ADMIN, host, wait_idle  # noqa: F401  (host is a fixture)

# Every app HMC ran on homesrv when the grades were set, and HMC itself.
LIVE = {"hmc", "hmfoto", "hmeme", "hmtrip", "hmtree", "hmbi", "hmcrunchy", "hmchatops", "ai",
        "prometheus", "grafana", "blackbox", "bckp", "forge", "resilio", "ward", "wifi", "wifidb",
        "tvblock", "nodeexporter", "podmanexporter", "mktxp", "unpoller", "smartctl"}


def test_the_doc_sizes_every_live_app_in_every_grade():
    t = sizing.table.real()
    assert LIVE <= set(t)
    for app, grades in t.items():
        assert set(grades) == set(sizing.GRADES), app
        mib = [int(grades[g]["memory"][:-2]) * (1024 if grades[g]["memory"].endswith("Gi") else 1)
               for g in sizing.GRADES]
        assert mib == sorted(mib), f"{app}: a larger grade never gets less memory"
    # the measurement behind the change: HMFoto was OOM-killed at 3Gi during an upload
    assert t["hmfoto"]["M"] == {"memory": "4Gi", "storage": "250Gi"}


def test_every_hm_app_of_the_catalogue_has_a_row():
    # a fresh household installs these by the catalogue's name: `hmedia` had none (HMC#668)
    from app import catalogue
    assert set(catalogue.NAMES) <= set(sizing.table.real())
    # and so is every app of an entry product: Logs shipped without rows and its install was refused
    # on homesrv (HMC#680), because conftest gives every unsized app a row
    apps = {a["name"] for d in catalogue.entries().values() if d.get("deploy") for a in d["apps"]}
    assert apps <= set(sizing.table.real()), apps - set(sizing.table.real())


def test_a_malformed_size_is_refused_not_guessed():
    doc = "## Per container\n\n| app | a | b | c | d | e | f | x |\n|---|\n| hmx | 4G | 4Gi | 4Gi | 1Gi | 1Gi | 1Gi | - |\n"
    with pytest.raises(ValueError, match="hmx"):
        sizing.table.real(doc)


def test_sized_sets_the_grades_memory_and_keeps_cpu(monkeypatch):
    monkeypatch.setattr(sizing, "table", sizing.table.real)
    m = {"image": "r/hmfoto:v1", "limits": {"memory": "3Gi", "cpu": "2000m"}}
    monkeypatch.setenv("HMC_SPACE_GRADE", "L")
    assert sizing.sized("hmfoto", m)["limits"] == {"memory": "6Gi", "cpu": "2000m"}
    assert m["limits"]["memory"] == "3Gi"                 # the caller's copy is untouched
    assert sizing.grade() == "L"
    with pytest.raises(ValueError):
        settings.check("space.grade", "XL")


def test_a_second_instance_gets_its_products_row(admin, monkeypatch):
    """HMC#670: the table names products, an instance has a name of its own. Installing one was refused."""
    monkeypatch.setattr(sizing, "table", sizing.table.real)
    m = {"image": "ghcr.io/labmk/hmbi:v3180", "limits": {}}
    want = sizing.row("hmbi")
    assert sizing.sized("hmbitwo", m)["limits"]["memory"] == want["memory"]     # before it is enrolled
    con = db.connect()
    with pytest.raises(sizing.Unsized):
        sizing.row("hmbitwo", con)
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at, product) "
                "VALUES ('hmbitwo','HMBI Two','http://x','/hmbitwo','{}','enrolled','{}',1,'hmbi')")
    con.commit()
    assert sizing.row("hmbitwo", con) == want and sizing.grade_memory("hmbitwo", con) == want["memory"]
    con.close()
    assert sizing.shown("hmbitwo", {}) == {"memory": want["memory"]}


def test_an_update_of_an_unsized_app_is_refused_before_the_pull(host, monkeypatch):
    before = [r["verb"] for r in host.reqs]
    monkeypatch.setattr(sizing, "table", sizing.table.real)     # hmdemo has no row
    tag = "v2"
    op = ops.update("hmdemo", tag, ADMIN, None)
    wait_idle()
    st = state(op)
    assert st["state"] == "failed" and "app/sizing-grades.txt" in st["detail"], st
    assert [r["verb"] for r in host.reqs][len(before):].count("pull") == 0
    assert [r["verb"] for r in host.reqs][len(before):].count("apply") == 0


def test_the_install_applied_the_grade_and_stored_the_manifest_as_shipped(host):
    applies = [r for r in host.reqs if r["verb"] == "apply"]
    assert applies[-1]["manifest"]["limits"]["memory"] == "256Mi"   # the test row (conftest)
    con = db.connect()
    try:
        assert "memory" not in (ops.settings(con, "hmdemo")["manifest"].get("limits") or {})
    finally:
        con.close()


def test_the_deployment_form_shows_the_grades_memory_not_the_stored_one(host):
    """homesrv after 2.65.0: the pod ran at 4Gi, the Deployment fold still showed the stored 3Gi."""
    con = db.connect()
    try:
        cfg = ops.settings(con, "hmdemo")
        stored = {**cfg, "manifest": {**cfg["manifest"], "limits": {"memory": "3Gi", "cpu": "500m"}}}
        from app import pages
        page = pages.deployment_fold("hmdemo", stored, "", False)
        assert "Memory from the solution size" in page and "3Gi" not in page
        assert 'name="memory"' in page and 'value="256Mi"' in page
    finally:
        con.close()
