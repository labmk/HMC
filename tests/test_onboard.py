"""The guided first setup and the recovery code (S8 Part C, app/onboard.py).

hmkit onboarding.md §5: the flow is driven twice from an empty instance, once answering every
page and once skipping every page, and the cutover is checked on an instance that already has
an admin (the live homesrv case: an admin sign-in must land on the launcher, not on page two).
"""
import hashlib
import re

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import accounts, agent, central, config, db, i18n, models, onboard, settings
from conftest import ADMIN, ADMIN_PW, login, setup_admin

BOT = "123456789:AAtest-not-a-real-bot-token_0123456789"
CHAT = "-1001234567890"
POLICY_PW = "granite harbor lantern thistle"


class FakeAgent:
    """policy / policy_set as the agent answers them: the first policy_set sets the passphrase."""
    def __init__(self, down=False):
        self.down, self.passphrase, self.calls = down, None, []

    def __call__(self, who, verb, app=None, **kw):
        self.calls.append((verb, kw))
        if self.down:
            raise agent.Error("agent socket not found")
        if verb == "policy":
            return {"policy": {"registries": ["ghcr.io/"]}, "passphrase_set": self.passphrase is not None}
        if verb == "policy_set":
            if self.passphrase is None:
                if len(kw.get("passphrase") or "") < 12:
                    raise agent.Error("the passphrase needs at least 12 characters")
                self.passphrase = kw["passphrase"]
            return {"changed": []}
        if verb == "host_facts":     # homesrv, 2026-10-08
            return {"mem_total": 67_000_000_000, "mem_available": 49_000_000_000, "cores": 6, "gpus": ["intel"]}
        raise agent.Error(f"unexpected {verb}")


def fake_tg(token, method, params=None):
    if token != BOT:
        return 401, {"ok": False, "description": "Unauthorized"}
    return 200, {"ok": True, "result": {"username": "hmalerts_bot"}}


@pytest.fixture
def fakes(monkeypatch):
    a = FakeAgent()
    monkeypatch.setattr(agent, "call", a)
    monkeypatch.setattr(settings, "tg_call", fake_tg)
    monkeypatch.setattr(models, "ollama_models", lambda ep, timeout=3.0: (["qwen2.5:7b-instruct"], "") if ep else (None, "no endpoint set"))
    return a


def code_of(html):
    m = re.search(r'<pre class="hmc-copy">([0-9A-Z-]+)</pre>', html)
    assert m, html
    return m.group(1)


def flow():
    con = db.connect()
    try:
        return onboard.step(con)
    finally:
        con.close()


def stored(key):
    con = db.connect()
    try:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None
    finally:
        con.close()


def ref(rid):
    con = db.connect()
    try:
        return central.get_ref(con, rid)
    finally:
        con.close()


# --- the cutover --------------------------------------------------------------

def test_cutover_marks_a_populated_instance_done_and_a_fresh_one_not_started(client):
    assert flow() == "admin"
    con = db.connect()
    try:
        con.execute("DELETE FROM settings WHERE key=?", (onboard.FLOW,))
        accounts.create_first_admin(con, "old", "Old", ADMIN_PW)
        onboard.cutover(con)                       # a start of the new release on old data
        assert onboard.step(con) == "done"
        onboard._put(con, "x", onboard.FLOW, "household")
        onboard.cutover(con)                       # every later start: the marker is not rewritten
        assert onboard.step(con) == "household"
    finally:
        con.close()


def test_a_live_admin_lands_on_the_launcher_not_the_flow(client):
    con = db.connect()
    try:
        con.execute("DELETE FROM settings WHERE key=?", (onboard.FLOW,))
        accounts.create_first_admin(con, ADMIN, "M", ADMIN_PW)
        onboard.cutover(con)
    finally:
        con.close()
    login(client)
    r = client.get("/_hmc/", follow_redirects=False)
    assert r.status_code == 200 and "First setup" not in r.text


# --- the flow, answered and skipped ---------------------------------------------

def test_every_page_answered(client, fakes, _no_ai_engine):
    r = setup_admin(client, flow_done=False)
    code = code_of(r.text)
    assert "hm_access" not in r.cookies and 'href="/_hmc/login?m=setup"' in r.text
    assert stored(onboard.RECOVERY) == hashlib.sha256(code.replace("-", "").encode()).hexdigest()
    assert flow() == "policy"
    login(client)
    assert client.get("/_hmc/", follow_redirects=False).headers["location"] == "/_hmc/setup/policy"

    page = client.get("/_hmc/setup/policy").text
    assert "page 2 of 10" in page and 'name="passphrase"' in page
    r = client.post("/_hmc/setup/policy", data={"passphrase": "short"})
    assert r.status_code == 400 and "12 characters" in r.text and flow() == "policy"
    r = client.post("/_hmc/setup/policy", data={"passphrase": POLICY_PW}, follow_redirects=False)
    assert r.headers["location"] == "/_hmc/setup/household" and fakes.passphrase == POLICY_PW
    assert fakes.calls[-1] == ("policy_set", {"policy": {"registries": ["ghcr.io/"]},
                                              "passphrase": POLICY_PW})   # policy sent back unchanged

    assert client.post("/_hmc/setup/household", data={"language": "xx"}).status_code == 400
    r = client.post("/_hmc/setup/household", data={"language": "ru", "timezone": "Europe/Berlin",
                                                   "theme": "auto"}, follow_redirects=False)
    assert r.headers["location"] == "/_hmc/setup/location"
    assert central.ref_fields(ref("hm/timezone")) == {"value": "Europe/Berlin"}
    assert central.ref_fields(ref("hm/language")) == {"value": "ru"}
    r = client.post("/_hmc/setup/location", data={"country": "DE", "city": "Berlin", "timezone": "Europe/Berlin"},
                    follow_redirects=False)
    assert r.headers["location"] == "/_hmc/setup/alarm"

    r = client.post("/_hmc/setup/alarm", data={"token": "123456789:AAwrong-but-well-formed-0123", "chat": CHAT})
    assert r.status_code == 400 and "Telegram token refused" in r.text and CHAT in r.text
    r = client.post("/_hmc/setup/alarm", data={"token": BOT, "chat": CHAT}, follow_redirects=False)
    assert r.headers["location"] == "/_hmc/setup/ai" and settings.alarm_chat() == (CHAT, "saved")

    r = client.post("/_hmc/setup/ai", data={"secret": "sk-test-not-real"}, follow_redirects=False)
    assert r.headers["location"] == "/_hmc/setup/sizing" and ref("llm/openai")["secret_fp"] == central.fp("sk-test-not-real")
    page = client.get("/_hmc/setup/sizing").text
    # 49 GB and no engine yet: the catalogue's Ollama is deployable, so full is proposed (D5b)
    # ru: the household language set above
    assert "<strong>full</strong>" in page and i18n.tables()["ru"]["mdl.ollama_none"] in page
    assert "всего 67 GB, доступно 49 GB" in page
    r = client.post("/_hmc/setup/sizing", data={"tier": "full", "ollama": ""}, follow_redirects=False)
    assert r.headers["location"] == "/_hmc/setup/apps" and stored("ai.tier") == "full"
    assert stored("ai.ollama") == "http://host.containers.internal:11434"                    # ops.upstream
    assert central.ref_fields(ref("ai/text.extract"))["value"] == {
        "backend": "ollama", "model": models.QWEN3, "endpoint": "http://host.containers.internal:11434"}
    assert _no_ai_engine == []                  # not before the apps: their install goes first
    assert client.post("/_hmc/setup/apps", data={}).status_code == 400          # nothing chosen
    r = client.post("/_hmc/setup/apps/skip", follow_redirects=False)            # the apps page: test_setup_apps.py
    assert r.headers["location"] == "/_hmc/setup/modules"
    r = client.post("/_hmc/setup/modules/skip", follow_redirects=False)         # the modules page: test_modules.py
    assert r.headers["location"] == "/_hmc/setup/declarations"
    assert _no_ai_engine == []
    doc = '{"declarations": 1, "settings": {"routing_max_mb": 1024}}'
    r = client.post("/_hmc/setup/declarations", data={"document": doc, "action": "plan"})
    assert r.status_code == 200 and "routing_max_mb" in r.text and 'name="action" value="apply"' in r.text   # ru: the household language set above
    assert flow() == "declarations" and stored("routing.max_mb") is None           # Plan writes nothing
    assert client.post("/_hmc/setup/declarations", data={"document": "{", "action": "plan"}).status_code == 400
    r = client.post("/_hmc/setup/declarations", data={"document": doc, "action": "apply"}, follow_redirects=False)
    assert r.headers["location"] == "/_hmc/" and stored("routing.max_mb") == "1024"
    assert flow() == "done"
    assert _no_ai_engine == [("full", "http://host.containers.internal:11434", ADMIN)]
    r = client.get("/_hmc/", follow_redirects=False)
    assert r.status_code == 200 and "First setup" not in r.text


def test_every_page_skipped_keeps_the_defaults(client, fakes):
    setup_admin(client, flow_done=False)
    login(client)
    nxt = "/_hmc/setup/policy"
    for step in onboard.STEPS:
        assert nxt == f"/_hmc/setup/{step}"
        assert "Skip" in client.get(nxt).text
        nxt = client.post(f"/_hmc/setup/{step}/skip", follow_redirects=False).headers["location"]
    assert nxt == "/_hmc/" and flow() == "done"
    assert fakes.passphrase is None and settings.alarm_state() is None
    assert all(ref(r) is None for r in central.CATALOG)
    assert settings.source("alarm.tg_chat")[1] != "saved"


def test_the_flow_only_moves_forward(client, fakes):
    setup_admin(client, flow_done=False)
    login(client)
    client.post("/_hmc/setup/policy/skip")
    client.post("/_hmc/setup/household/skip")
    assert flow() == "location"
    client.post("/_hmc/setup/location/skip")
    assert flow() == "alarm"
    client.post("/_hmc/setup/policy/skip")          # a second tab, a back button
    assert flow() == "alarm"


def test_a_down_agent_does_not_block_the_flow(client, monkeypatch):
    monkeypatch.setattr(agent, "call", FakeAgent(down=True))
    setup_admin(client, flow_done=False)
    login(client)
    page = client.get("/_hmc/setup/policy").text
    assert "does not answer" in page and 'name="passphrase"' not in page and "Skip" in page
    r = client.post("/_hmc/setup/policy/skip", follow_redirects=False)
    assert r.headers["location"] == "/_hmc/setup/household"


def test_policy_page_is_passed_where_a_passphrase_exists(client, fakes):
    fakes.passphrase = "already set elsewhere"
    setup_admin(client, flow_done=False)
    login(client)
    r = client.get("/_hmc/setup/policy", follow_redirects=False)
    assert r.headers["location"] == "/_hmc/setup/household"


def test_flow_pages_are_admin_only(client, fakes):
    setup_admin(client, flow_done=False)
    login(client)
    client.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    client.cookies.clear()
    assert client.get("/_hmc/setup/policy", follow_redirects=False).status_code == 303   # to the login
    login(client, "marta", "maple river onyx tulip")
    assert client.get("/_hmc/setup/policy").status_code == 404
    assert client.post("/_hmc/setup/policy/skip").status_code == 404
    assert client.get("/_hmc/", follow_redirects=False).status_code == 200   # not sent into the flow
    assert flow() == "policy"


# --- headless -------------------------------------------------------------------

def headless(client, **extra):
    return client.post("/_hmc/setup/api", json={"handle": ADMIN, "display": "M", "passphrase": ADMIN_PW, **extra})


def test_headless_answers_every_page_and_ends_done(client, fakes):
    r = headless(client, policy_passphrase=POLICY_PW,
                 household={"language": "ru", "timezone": "Europe/Berlin", "theme": "auto"},
                 alarm={"token": BOT, "chat": CHAT}, openai_key="sk-test-not-real")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["steps"] == {"policy": "set", "household": "set", "location": "skipped", "alarm": "set", "ai": "set",
                             "sizing": "skipped", "apps": "skipped", "modules": "skipped", "declarations": "skipped"}
    assert body["next"] == "done" and "hm_access" not in r.cookies
    assert stored(onboard.RECOVERY) == hashlib.sha256(body["recovery_code"].replace("-", "").encode()).hexdigest()
    assert fakes.passphrase == POLICY_PW and central.ref_fields(ref("hm/theme")) == {"value": "auto"}
    assert headless(client).status_code == 409


def test_headless_and_form_write_the_same_rows(client, fakes, tmp_path, monkeypatch):
    headless(client, household={"language": "ru", "timezone": "UTC", "theme": "auto"})
    via_api = {r: central.ref_fields(ref(r)) for r in central.CATALOG}
    other = tmp_path / "second"
    other.mkdir()
    monkeypatch.setattr(config, "DATA", other)
    db.init()
    con = db.connect()
    onboard.cutover(con)
    con.close()
    setup_admin(client, flow_done=False)
    login(client)
    client.post("/_hmc/setup/policy/skip")
    client.post("/_hmc/setup/household", data={"language": "ru", "timezone": "UTC", "theme": "auto"})
    assert {r: central.ref_fields(ref(r)) for r in central.CATALOG} == via_api


def test_headless_refuses_before_writing_anything(client, fakes):
    for extra in ({"policy_passphrase": "short"}, {"household": {"language": "xx"}},
                  {"household": {"openai": "sk"}}, {"alarm": {"token": BOT, "chat": "not a chat"}},
                  {"alarm": "x"}, {"openai_key": ""}, {"passphrase": "short"},
                  {"declarations": {"declarations": 2}}, {"declarations": []}):
        r = headless(client, **extra)
        assert r.status_code == 400, (extra, r.text)
        con = db.connect()
        assert not accounts.has_admin(con)
        con.close()
    assert client.post("/_hmc/setup/api", content=b"[]", headers={"Content-Type": "application/json"}).status_code == 400


def test_headless_applies_declarations_after_the_apps(client, fakes):
    r = headless(client, declarations={"declarations": 1, "settings": {"routing_max_mb": 1024},
                                       "secrets": ["alarm_token"]})
    assert r.status_code == 201, r.text
    assert r.json()["steps"]["declarations"] == "applied: 1" and r.json()["next"] == "done"
    assert stored("routing.max_mb") == "1024"


def test_headless_needs_the_setup_code_when_planted(client, fakes):
    (config.DATA / "setup-code").write_text(hashlib.sha256(b"0a1b2c3d4e5f6789").hexdigest())
    assert headless(client).status_code == 403
    assert headless(client, code="0a1b-2c3d-4e5f-6789").status_code == 201
    assert not (config.DATA / "setup-code").exists()


def test_headless_leaves_a_failed_page_as_the_next_one(client, monkeypatch):
    monkeypatch.setattr(agent, "call", FakeAgent(down=True))
    monkeypatch.setattr(settings, "tg_call", fake_tg)
    r = headless(client, policy_passphrase=POLICY_PW, alarm={"token": BOT, "chat": CHAT})
    assert r.status_code == 201
    assert r.json()["steps"]["policy"].startswith("failed: The host agent refused")
    assert r.json()["steps"]["alarm"] == "set" and r.json()["next"] == "policy"


# --- the recovery code ----------------------------------------------------------

def test_recovery_restores_a_locked_out_admin_and_rotates(client, fakes, monkeypatch):
    sent = []
    monkeypatch.setattr(web.ops, "alarm", sent.append)
    code = code_of(setup_admin(client).text)
    login(client)
    client.cookies.clear()
    r = client.post("/_hmc/recover", data={"code": "ABCDE-ABCDE-ABCDE-ABCDE-ABCDE", "handle": ADMIN,
                                           "passphrase": "new pass phrase long"})
    assert r.status_code == 403 and "does not match" in r.text and "ABCDE" not in r.text
    new_pw = "oak ember violet canyon"
    r = client.post("/_hmc/recover", data={"code": code.lower().replace("-", " "), "handle": ADMIN,
                                           "passphrase": new_pw})
    assert r.status_code == 200 and "New recovery code" in r.text
    new_code = code_of(r.text)
    assert new_code != code and sent and ADMIN in sent[0]
    assert client.post("/_hmc/api/login", json={"user": ADMIN, "passphrase": ADMIN_PW}).status_code == 401
    login(client, ADMIN, new_pw)
    client.cookies.clear()
    r = client.post("/_hmc/recover", data={"code": code, "handle": ADMIN, "passphrase": new_pw})
    assert r.status_code == 403                    # single use: the old code is gone


def test_recovery_reenables_a_disabled_last_admin_and_ends_its_sessions(client, fakes, monkeypatch):
    monkeypatch.setattr(web.ops, "alarm", lambda t: None)
    code = code_of(setup_admin(client).text)
    tokens = login(client)
    con = db.connect()
    con.execute("UPDATE users SET disabled=1 WHERE handle=?", (ADMIN,))
    con.close()
    r = client.post("/_hmc/recover", data={"code": code, "handle": ADMIN, "passphrase": "oak ember violet canyon"})
    assert r.status_code == 200
    con = db.connect()
    try:
        row = accounts.active(con, ADMIN)
        assert row and row["is_admin"] == 1
        assert not con.execute("SELECT 1 FROM refresh WHERE handle=?", (ADMIN,)).fetchone()
    finally:
        con.close()
    assert client.post("/_hmc/api/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401


def test_wrong_codes_are_throttled(client, fakes):
    setup_admin(client)
    for _ in range(accounts.FREE_FAILURES + 1):
        client.post("/_hmc/recover", data={"code": "x", "handle": ADMIN, "passphrase": "p" * 12})
    r = client.post("/_hmc/recover", data={"code": "x", "handle": ADMIN, "passphrase": "p" * 12})
    assert r.status_code == 429 and "Too many" in r.text


def test_a_new_code_needs_the_admins_passphrase_and_retires_the_old(admin):
    old = stored(onboard.RECOVERY)
    r = admin.post("/_hmc/admin/recovery", data={"passphrase": "wrong one entirely"})
    assert r.status_code == 403 and stored(onboard.RECOVERY) == old
    r = admin.post("/_hmc/admin/recovery", data={"passphrase": ADMIN_PW})
    code = code_of(r.text)
    assert stored(onboard.RECOVERY) == hashlib.sha256(code.replace("-", "").encode()).hexdigest() != old
    assert "Recovery code" in admin.get("/_hmc/system/recovery").text


def test_no_code_is_a_yellow_attention_item(admin):
    from app import attention
    con = db.connect()
    try:
        assert "recovery:hmc" not in {i["key"] for i in attention.items(con)}
        con.execute("DELETE FROM settings WHERE key=?", (onboard.RECOVERY,))
        item = {i["key"]: i for i in attention.items(con)}["recovery:hmc"]
        assert item["severity"] == "yellow"
    finally:
        con.close()


def test_the_env_lever_is_gone(client, monkeypatch, capsys):
    monkeypatch.setattr(config, "ADMIN_ENV_SET", True)
    from fastapi.testclient import TestClient
    with TestClient(web.app):
        pass
    assert "ignored since" in capsys.readouterr().out
    con = db.connect()
    try:
        assert not accounts.has_admin(con)
    finally:
        con.close()
    assert not hasattr(accounts, "bootstrap_env")


def test_headless_sizing_auto_proposes_from_the_host(client, fakes):
    r = headless(client, sizing={"tier": "auto", "ollama": "http://192.168.15.10:11434"})
    assert r.status_code == 201 and r.json()["steps"]["sizing"] == "set: full"     # 49 GB available
    assert stored("ai.tier") == "full" and stored("ai.ollama") == "http://192.168.15.10:11434"
    assert central.ref_fields(ref("ai/embed.image"))["value"]["model"] == models.SIGLIP2


def test_headless_auto_with_no_endpoint_deploys_ollama_after_the_flow(client, fakes, _no_ai_engine):
    r = headless(client, sizing={"tier": "auto"})
    assert r.status_code == 201 and r.json()["steps"]["sizing"] == "set: full"     # deployable engine
    assert stored("ai.ollama") == "http://host.containers.internal:11434"
    assert _no_ai_engine == [("full", "http://host.containers.internal:11434", ADMIN)]


def test_headless_sizing_refuses_before_creating_anything(client, fakes):
    r = headless(client, sizing={"tier": "huge"})
    assert r.status_code == 400 and "sizing:" in r.json()["error"]
    assert headless(client, sizing={"tier": "off", "ollama": "ftp://x"}).status_code == 400
    assert headless(client).status_code == 201                      # nothing was created before


def test_location_is_a_page_of_the_flow_and_of_the_headless_body(client, fakes):
    # docs/architecture.md: the household's place, after Household, without the price.
    setup_admin(client, flow_done=False)
    login(client)
    client.post("/_hmc/setup/policy/skip")
    client.post("/_hmc/setup/household/skip")
    page = client.get("/_hmc/setup/location").text
    assert 'action="/_hmc/setup/location"' in page and 'name="kwh_price"' not in page
    r = client.post("/_hmc/setup/location", data={"country": "XX"})
    assert r.status_code == 400 and "choose a country from the list" in r.text
    r = client.post("/_hmc/setup/location", data={"country": "DE", "city": "Berlin", "timezone": ""},
                    follow_redirects=False)
    assert r.status_code == 303 and flow() == "alarm"
    assert settings.get("location.city") == "Berlin"
