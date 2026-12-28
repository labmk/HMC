"""HMC#72: write-only app secrets from HMC's UI, and break the glass. Against the real agent
code on the fake driver (test_ops.Host): a set replaces one value and restarts; a value the
app does not start with is put back; the value never reaches the page, the audit or a log;
reveal is off by default, needs the passphrase and a reason, and announces itself."""
import json
import time

import pytest

from app import agent, db, ops, pages, settings
from conftest import ADMIN, ADMIN_PW
from test_ops import MAN, Host, state  # noqa: F401  (Host's fixture deps come from conftest)

SECRET_MAN = {**MAN, "secrets": ["API_KEY", "DB_PASS"]}
NEW = "fresh-value-7c1e"


@pytest.fixture
def host(tmp_path, monkeypatch, admin):
    h = Host(tmp_path / "host")
    (h.root / "dyn").mkdir(parents=True)
    plain = h.transport

    def transport(req, timeout):
        resp = plain(req, timeout)
        # A value the app cannot start with: the pod exits, like a wrong DB password.
        if req["verb"] == "status" and resp["ok"] and \
                h.drv.secrets.get("hmdemo-secret", {}).get("API_KEY") == "breaks":
            resp["out"]["containers"][0]["state"] = "exited"
        return resp
    monkeypatch.setattr(agent, "transport", transport)
    monkeypatch.setattr(ops, "POLL", 0.01)
    monkeypatch.setattr(ops, "SETTLE", 0.05)
    monkeypatch.setattr(ops, "HEALTH_INTERVAL", 0)
    monkeypatch.setattr(ops, "_status", lambda url: 200)
    h.alarms = []
    monkeypatch.setattr(ops, "alarm", h.alarms.append)
    con = db.connect()
    ops.save_settings(con, "hmdemo", deadline_s=1)
    con.close()
    op = ops.deploy("hmdemo", SECRET_MAN, {"API_KEY": "old-key", "DB_PASS": "db-pw"}, ADMIN)
    assert state(op)["state"] == "ok", state(op)["detail"]
    h.client = admin
    return h


def audit_text():
    con = db.connect()
    try:
        return json.dumps([dict(r) for r in con.execute("SELECT * FROM audit")])
    finally:
        con.close()


def wait_idle(app="hmdemo"):
    for _ in range(300):
        if not ops.busy(app):
            return
        time.sleep(0.02)
    raise AssertionError("operation still running")


def test_set_replaces_one_value_and_is_audited_without_it(host):
    op = ops.secret_set("hmdemo", "API_KEY", NEW, ADMIN)
    assert state(op)["state"] == "ok", state(op)["detail"]
    assert host.drv.secrets["hmdemo-secret"] == {"API_KEY": NEW, "DB_PASS": "db-pw"}
    text = audit_text()
    assert "secret.set" in text and NEW not in text


def test_a_value_the_app_cannot_start_with_is_put_back(host):
    op = ops.secret_set("hmdemo", "API_KEY", "breaks", ADMIN)
    assert state(op)["state"] == "rolled_back", state(op)["detail"]
    assert host.drv.secrets["hmdemo-secret"]["API_KEY"] == "old-key"
    assert host.alarms and "previous value is back" in host.alarms[-1]


def test_fold_lists_names_never_values_and_sets_through_the_form(host):
    c = host.client
    page = c.get("/_hmc/ops/hmdemo/secrets").text
    assert "Secrets" in page and "API_KEY" in page and "DB_PASS" in page
    assert "old-key" not in page and "db-pw" not in page
    assert "Break the glass" not in page                         # reveal is off by default
    assert c.post("/_hmc/ops/hmdemo/secret", data={"name": "NOPE", "value": "x"}).status_code == 400
    assert c.post("/_hmc/ops/hmdemo/secret", data={"name": "API_KEY", "value": ""}).status_code == 400
    r = c.post("/_hmc/ops/hmdemo/secret", data={"name": "API_KEY", "value": NEW}, follow_redirects=False)
    assert r.status_code == 303
    wait_idle()
    assert host.drv.secrets["hmdemo-secret"]["API_KEY"] == NEW
    assert NEW not in c.get("/_hmc/ops/hmdemo/secrets").text and NEW not in audit_text()


def test_reveal_is_off_then_gated_audited_and_announced(host):
    c = host.client
    form = {"name": "DB_PASS", "passphrase": ADMIN_PW, "reason": "restore the DB on the new host"}
    assert c.post("/_hmc/ops/hmdemo/secret/reveal", data=form).status_code == 404
    con = db.connect()
    settings.put(con, ADMIN, "secrets.reveal", "on")
    con.close()
    assert "Break the glass" in c.get("/_hmc/ops/hmdemo/secrets").text
    assert c.post("/_hmc/ops/hmdemo/secret/reveal", data={**form, "reason": "x"}).status_code == 400
    r = c.post("/_hmc/ops/hmdemo/secret/reveal", data={**form, "passphrase": "wrong words here ok"})
    assert r.status_code == 400 and "db-pw" not in r.text
    assert not host.alarms
    r = c.post("/_hmc/ops/hmdemo/secret/reveal", data=form)
    assert r.status_code == 200 and "db-pw" in r.text
    assert r.headers["cache-control"] == "no-store" and r.headers["refresh"].startswith("60;")
    assert "revealed hmdemo DB_PASS" in host.alarms[-1]
    text = audit_text()
    assert "restore the DB on the new host" in text and "db-pw" not in text
    assert c.post("/_hmc/ops/hmc/secret/reveal", data=form).status_code == 404


def test_hand_app_gets_the_sops_command():
    html = pages.secrets_fold("hmtrip", "hand", None, False, False)
    assert "sops kube/hmtrip.secret.sops.yaml" in html and "<form" not in html


def test_a_declared_secret_not_set_gets_its_field_and_help(host, monkeypatch):
    # HMChatOps' optional HMCHATOPS_HMC_TOKEN had no field: the operator had to know its name
    # and type it into Create (2026-11-08). A generated one is never asked for.
    from app import catalogue
    declared = [{"name": "API_KEY"}, {"name": "TG_TOKEN", "optional": True, "help": "The bot's own token."},
                {"name": "HOOK", "generate": True}]
    monkeypatch.setattr(catalogue, "declared_secrets", lambda who, image: declared)
    c = host.client
    page = c.get("/_hmc/ops/hmdemo/secrets").text
    assert "TG_TOKEN" in page and "The bot&#x27;s own token." in page and "not set" in page
    assert ">HOOK<" not in page
    r = c.post("/_hmc/ops/hmdemo/secret", data={"action": "create", "name": "TG_TOKEN", "value": NEW},
               follow_redirects=False)
    assert r.status_code == 303
    wait_idle()
    assert host.drv.secrets["hmdemo-secret"]["TG_TOKEN"] == NEW


def test_the_fold_stays_while_the_app_is_busy(host, monkeypatch):
    monkeypatch.setattr(ops, "busy", lambda app: app == "hmdemo")
    page = host.client.get("/_hmc/ops/hmdemo/secrets").text
    assert "Secrets" in page and "secrets show again when it finishes" in page


def test_a_label_not_read_yet_gives_no_fields_and_is_read_behind_the_page(host, monkeypatch):
    # HMC#735: the page asked the registry, and before that downloaded the whole image
    from app import catalogue, images
    asked = []
    monkeypatch.setattr(images, "soon", asked.append)
    image = "forge.example/o/hmx:v1"
    assert catalogue.declared_secrets("hmx", image) == [] and asked == [image]
    doc = {"name": "hmx", "port": 8000, "volumes": [], "secrets": [{"name": "API_KEY"}]}
    answer = {"digest": "sha256:" + "a" * 64, "label": json.dumps(doc), "changes": "[]"}
    monkeypatch.setattr(agent, "call", lambda who, verb, app=None, **kw: answer)
    images.read(ADMIN, image)
    monkeypatch.setattr(catalogue, "_reader", lambda: type("R", (), {"deploy_errors": staticmethod(lambda d: [])}))
    assert catalogue.declared_secrets("hmx", image) == [{"name": "API_KEY"}] and asked == [image]
    assert images.changes(image) == "[]"


def test_a_label_the_registry_refuses_is_not_asked_again_at_once(host, monkeypatch):
    from app import images
    calls = []

    def refused(who, verb, app=None, **kw):
        calls.append(kw["image"])
        raise agent.Error("the registry answered 500")
    monkeypatch.setattr(agent, "call", refused)
    assert images.changes("forge.example/o/hmx:v1") == "" == images.changes("forge.example/o/hmx:v1")
    assert calls == ["forge.example/o/hmx:v1"]


def test_images_that_carry_no_label_are_never_asked(host):
    from app import catalogue, images
    assert not images.labelled("hmx", "") and not images.labelled("hmx", "localhost/hmx:v1")
    assert not images.labelled("tvblock", "ghcr.io/x/tvblock:1")
    assert catalogue.declared_secrets("hmx", None) == []
