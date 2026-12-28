"""S6c Part A: HMC's own settings (settings.py) and their two folds on General settings.

Saved beats the environment seed beats the default; each validator refuses bad input; a save is
seen by the very next reader with no reload; the alarm's bot token is kept only after getMe says
ok, write-only, and the test send reaches the (fake) Bot API."""
import os
import stat
import time

import pytest

from app import config, db, ops, registry, settings
from conftest import login, section

ENV = ("HMC_OPS_REGISTRY", "HMC_LOCAL_HOSTS", "HMC_AGENT_UPSTREAM",
       "HMC_ALERT_TG_TOKEN", "HMC_ALERT_TG_CHAT")
BOT = "123456789:AAtest-not-a-real-bot-token_0123456789"
CHAT = "-1001234567890"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    settings._warned.clear()


class FakeTelegram:
    """A Bot API: getMe is ok for the one good token, sendMessage for the good chat."""
    def __init__(self, token=BOT, chat=CHAT):
        self.token, self.chat, self.calls = token, chat, []

    def __call__(self, token, method, params=None):
        self.calls.append((token, method, params))
        if token != self.token:
            return 401, {"ok": False, "description": "Unauthorized"}
        if method == "getMe":
            return 200, {"ok": True, "result": {"username": "hmalerts_bot"}}
        if (params or {}).get("chat_id") != self.chat:
            return 400, {"ok": False, "description": "Bad Request: chat not found"}
        return 200, {"ok": True}


def rows(action):
    con = db.connect()
    try:
        return con.execute("SELECT actor, target, detail FROM audit WHERE action=?", (action,)).fetchall()
    finally:
        con.close()


# --- precedence and readers --------------------------------------------------

def test_precedence_saved_over_environment_over_default(admin, monkeypatch):
    assert settings.source("ops.registry") == ("", "default")
    monkeypatch.setenv("HMC_OPS_REGISTRY", "Registry.example:5000/")
    assert settings.source("ops.registry") == ("registry.example:5000", "environment")
    con = db.connect()
    try:
        settings.put(con, "mikolas", "ops.registry", "other.example")
    finally:
        con.close()
    assert settings.source("ops.registry") == ("other.example", "saved")


def test_empty_environment_is_unset(monkeypatch):
    monkeypatch.setenv("HMC_OPS_REGISTRY", "")
    assert settings.source("ops.registry")[1] == "default"


def test_a_bad_environment_seed_is_ignored_with_one_line(monkeypatch, capsys):
    monkeypatch.setenv("HMC_AGENT_UPSTREAM", "http://nope/")
    assert settings.source("ops.upstream") == ("host.containers.internal", "default")
    settings.get("ops.upstream")
    assert capsys.readouterr().out.count("HMC_AGENT_UPSTREAM ignored") == 1


def test_no_database_reads_as_unset_and_creates_nothing(client):
    os.remove(db.path())   # the client fixture made it; with none, a read must not create one
    assert settings.get("net.local_hosts") == "host.containers.internal,127.0.0.1,localhost"
    assert not db.path().exists()


@pytest.mark.parametrize("key, bad", [
    ("ops.registry", "https://ghcr.io"), ("ops.registry", "forge.example/path"),
    ("ops.registry", "host:99999"), ("ops.registry", "host:port"), ("ops.registry", ""),
    ("ops.registry", "has space.example"),
    ("net.local_hosts", ""), ("net.local_hosts", "http://10.0.0.1"), ("net.local_hosts", "a b"),
    ("ops.upstream", "192.168.15.10:8100"), ("ops.upstream", "a,b"), ("ops.upstream", "http://x"),
    ("ops.upstream", ""),
    ("alarm.tg_chat", "abc"), ("alarm.tg_chat", ""), ("alarm.tg_chat", "12 34"),
])
def test_each_validator_refuses_bad_input_and_stores_nothing(admin, key, bad):
    con = db.connect()
    try:
        with pytest.raises(ValueError):
            settings.put(con, "mikolas", key, bad)
        assert con.execute("SELECT COUNT(*) FROM settings WHERE key=?", (key,)).fetchone()[0] == 0
        assert not con.execute("SELECT 1 FROM audit WHERE action='setting-set'").fetchone()
    finally:
        con.close()


@pytest.mark.parametrize("key, good, stored", [
    ("ops.registry", "Forge.example:3300", "forge.example:3300"),
    ("net.local_hosts", "10.0.0.1, Localhost,10.0.0.1", "10.0.0.1,localhost"),
    ("ops.upstream", "homesrv.lan", "homesrv.lan"), ("ops.upstream", "192.168.15.10", "192.168.15.10"),
    ("alarm.tg_chat", "-1001234567890", "-1001234567890"), ("alarm.tg_chat", "@hm_alerts", "@hm_alerts"),
])
def test_validators_accept_and_normalise(key, good, stored):
    assert settings.check(key, good) == stored


# The sign-in numbers have no empty value; the real form always carries them.
SIGNIN = {"auth.idle_days": "30", "auth.reuse_grace": "30"}


def test_a_save_is_visible_to_the_next_reader_without_reload(admin, monkeypatch):
    r = admin.post("/_hmc/admin/settings", data={**SIGNIN,
        "ops.registry": "reg.example",
        "net.local_hosts": "192.168.1.5", "ops.upstream": "homesrv.lan",
        # the Android link now has a non-empty default; the real form always carries it
        "mobile.android_url": settings.KEYS["mobile.android_url"][1]})
    assert r.status_code == 200 and "Saved 3 setting" in r.text
    # plain-http hosts: gate refuses an http upstream on a host no longer listed
    ok, report = registry.gate("hmdemo", "http://192.168.15.10:8100/hmdemo/")
    assert not ok and "192.168.1.5" in report["error"]
    # the health-check host and the registry, as ops reads them
    assert ops.health_url(db.connect(), "hmx", {"ports": [{"host": 3500}]}) == "http://homesrv.lan:3500/healthz"
    seen = []
    monkeypatch.setattr(ops.agent, "call", lambda who, verb, app=None, **a: seen.append((verb, a)) or {"tags": ["v1"]})
    con = db.connect()
    ops.save_settings(con, "hmx", manifest={"image": "reg.example/labmk/hmx:v1", "ports": []})
    assert ops.tags(con, "hmx", "t") == ["v1"] and seen == [("tags", {"repo": "reg.example/labmk/hmx"})]
    con.close()


def test_the_page_shows_values_and_sources(admin, monkeypatch):
    monkeypatch.setenv("HMC_AGENT_UPSTREAM", "10.9.9.9")
    page = section(admin, "system") + section(admin, "settings")
    assert 'data-node="system/operations"' in page and 'data-node="settings/alarms"' in page
    assert 'value="10.9.9.9"' in page and "Now: environment." not in page and "Now: default." not in page
    assert "defaults</span>" not in page
    admin.post("/_hmc/admin/settings", data={**SIGNIN,
        "ops.registry": "reg.example", "net.local_hosts": "127.0.0.1",
        "ops.upstream": "10.9.9.9"})
    page = section(admin, "system")
    from html.parser import HTMLParser
    class Inputs(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag == "input":
                values.update({dict(attrs).get("name"): dict(attrs).get("value")})
    values = {}
    Inputs().feed(page)
    assert values["ops.registry"] == "reg.example"
    assert values["net.local_hosts"] == "127.0.0.1"
    assert settings.source("ops.registry")[1] == "saved"
    assert settings.source("ops.upstream")[1] == "environment"  # equal to seed: not pinned


def test_audit_line_records_old_and_new(admin):
    admin.post("/_hmc/admin/settings", data={**SIGNIN,
        "ops.registry": "reg.example", "net.local_hosts": "127.0.0.1",
        "ops.upstream": "host.containers.internal"})
    got = {r["target"]: (r["actor"], r["detail"]) for r in rows("setting-set")}
    assert got["ops.registry"] == ("mikolas", "->reg.example")
    assert got["net.local_hosts"] == ("mikolas", "host.containers.internal,127.0.0.1,localhost->127.0.0.1")
    assert "ops.upstream" not in got   # unchanged: not stored, not audited


def test_a_refused_form_changes_nothing_and_shows_what_was_typed(admin):
    r = admin.post("/_hmc/admin/settings", data={**SIGNIN,
        "ops.registry": "https://reg.example/x", "net.local_hosts": "127.0.0.1",
        "ops.upstream": "homesrv.lan"})
    assert r.status_code == 400 and 'role="alert"' in r.text
    assert "Image registry" in r.text and 'value="https://reg.example/x"' in r.text
    con = db.connect()
    assert con.execute("SELECT COUNT(*) FROM settings WHERE key NOT IN ('setup.flow', 'recovery.hash')").fetchone()[0] == 0   # the valid fields were not kept either
    con.close()


def test_non_admin_cannot_save_settings(admin):
    admin.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    admin.cookies.clear()
    login(admin, "marta", "maple river onyx tulip")
    r = admin.post("/_hmc/admin/settings", data={"ops.registry": "evil.example"})
    assert r.status_code == 404 and settings.source("ops.registry")[1] == "default"
    assert admin.post("/_hmc/admin/alarms", data={"token": BOT, "chat": CHAT}).status_code == 404
    assert admin.post("/_hmc/admin/alarms/test").status_code == 404


# --- the alarm ----------------------------------------------------------------

def test_token_is_kept_only_after_getme_ok_and_is_write_only(admin, monkeypatch):
    tg = FakeTelegram()
    monkeypatch.setattr(settings, "tg_call", tg)
    r = admin.post("/_hmc/admin/alarms", data={"token": "123456789:AAwrong-token-but-well-formed-0123", "chat": CHAT})
    assert r.status_code == 400 and "Telegram token refused" in r.text and "401: Unauthorized" in r.text
    assert settings.alarm_token() == (None, "none") and settings.alarm_state() is None
    r = admin.post("/_hmc/admin/alarms", data={"token": "not a token", "chat": CHAT})
    assert r.status_code == 400 and settings.alarm_state() is None
    r = admin.post("/_hmc/admin/alarms", data={"token": BOT, "chat": CHAT})
    assert r.status_code == 200 and "Alarm settings kept" in r.text
    assert settings.alarm_token() == (BOT, "saved") and settings.alarm_chat() == (CHAT, "saved")
    path = config.DATA / "keys" / "alarm-telegram.token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and path.read_text() == BOT
    page = section(admin, "settings")
    from app.central import fp
    assert 'placeholder="Token set · leave empty to keep"' in page and BOT not in page and "AAtest" not in page
    # the audit lines carry the fingerprint, never the token
    detail = " ".join(f"{r['target']} {r['detail']}" for r in rows("alarm-token-set") + rows("alarm-token-refused"))
    assert fp(BOT) in detail and BOT not in detail and "AAtest" not in detail


def test_a_refused_token_leaves_the_kept_one(admin, monkeypatch):
    monkeypatch.setattr(settings, "tg_call", FakeTelegram())
    admin.post("/_hmc/admin/alarms", data={"token": BOT, "chat": CHAT})
    r = admin.post("/_hmc/admin/alarms", data={"token": "123456789:AAwrong-token-but-well-formed-0123", "chat": CHAT})
    assert r.status_code == 400 and "The previous token stays" in r.text
    assert settings.alarm_token() == (BOT, "saved")


def test_chat_only_save_keeps_the_token_and_a_bad_chat_is_refused(admin, monkeypatch):
    monkeypatch.setattr(settings, "tg_call", FakeTelegram())
    admin.post("/_hmc/admin/alarms", data={"token": BOT, "chat": CHAT})
    r = admin.post("/_hmc/admin/alarms", data={"token": "", "chat": "@hm_alerts"})
    assert r.status_code == 200 and settings.alarm_chat() == ("@hm_alerts", "saved")
    assert settings.alarm_token() == (BOT, "saved")
    r = admin.post("/_hmc/admin/alarms", data={"token": "", "chat": "nonsense"})
    assert r.status_code == 400 and 'value="nonsense"' in r.text and settings.alarm_chat()[0] == "@hm_alerts"


def test_send_test_hits_the_api_and_reports_the_result(admin, monkeypatch):
    tg = FakeTelegram()
    monkeypatch.setattr(settings, "tg_call", tg)
    r = admin.post("/_hmc/admin/alarms/test")
    assert r.status_code == 400 and "set the bot token and the chat id first" in r.text and not tg.calls
    admin.post("/_hmc/admin/alarms", data={"token": BOT, "chat": CHAT})
    tg.calls.clear()
    r = admin.post("/_hmc/admin/alarms/test")
    assert r.status_code == 200 and "Telegram answered 200" in r.text
    (token, method, params), = tg.calls
    assert (token, method, params["chat_id"]) == (BOT, "sendMessage", CHAT) and "HMC test alarm" in params["text"]
    admin.post("/_hmc/admin/alarms", data={"token": "", "chat": "-100999"})
    r = admin.post("/_hmc/admin/alarms/test")
    assert r.status_code == 400 and "400: Bad Request: chat not found" in r.text
    assert [r["detail"] for r in rows("alarm-test")] == ["http=200", "http=400"]


def test_ops_alarm_reads_the_saved_token_and_chat_at_use(admin, monkeypatch, capsys):
    tg = FakeTelegram()
    monkeypatch.setattr(settings, "tg_call", tg)
    ops.alarm("first")
    assert not tg.calls   # nothing set: page and journal only
    monkeypatch.setenv("HMC_ALERT_TG_TOKEN", BOT)     # the environment pair is a seed
    monkeypatch.setenv("HMC_ALERT_TG_CHAT", CHAT)
    ops.alarm("seeded")
    assert [c[2]["text"] for c in tg.calls] == ["seeded"]
    other = FakeTelegram(token="987654321:AAother-token-well-formed-0123456", chat="@hm_alerts")
    monkeypatch.setattr(settings, "tg_call", other)
    admin.post("/_hmc/admin/alarms", data={"token": other.token, "chat": "@hm_alerts"})
    ops.alarm("saved")                                 # saved wins over the seed, no restart
    assert other.calls[-1][0] == other.token and other.calls[-1][2] == {"chat_id": "@hm_alerts", "text": "saved"}
    out = capsys.readouterr().out
    assert BOT not in out and other.token not in out


def test_a_failed_send_never_prints_the_token(admin, monkeypatch, capsys):
    monkeypatch.setenv("HMC_ALERT_TG_TOKEN", BOT)
    monkeypatch.setenv("HMC_ALERT_TG_CHAT", CHAT)
    monkeypatch.setattr(settings, "tg_call", lambda *a, **k: (0, {}))
    ops.alarm("down")
    out = capsys.readouterr().out
    assert "not delivered" in out and BOT not in out


def test_a_tampered_token_file_is_not_used(admin, monkeypatch):
    monkeypatch.setattr(settings, "tg_call", FakeTelegram())
    admin.post("/_hmc/admin/alarms", data={"token": BOT, "chat": CHAT})
    (config.DATA / "keys" / "alarm-telegram.token").write_text("something-else")
    assert settings.alarm_token() == (None, "none")


def test_local_tags_follow_the_running_store_and_are_cached(admin, monkeypatch):
    # The app page asked root's store for a moved app's tags (3 s each, serial agent):
    # two quick taps passed the service worker's deadline and showed "Offline".
    calls = []
    monkeypatch.setattr(ops.agent, "call", lambda who, verb, **a: calls.append(a) or {"tags": ["v2", "v1"]})
    monkeypatch.setattr(ops, "_tags_cache", {})
    con = db.connect()
    ops.save_settings(con, "hmx", manifest={"image": "localhost/hmx:v2", "rootful": True, "ports": []})
    assert ops.tags(con, "hmx", "t", False) == ["v2", "v1"]
    assert ops.tags(con, "hmx", "t", False) == ["v2", "v1"]
    assert calls == [{"repo": "localhost/hmx", "rootful": False}]
    ops.tags(con, "hmx", "t")                       # no status: the manifest's store
    assert calls[-1]["rootful"] is True and len(calls) == 2
    con.close()


def test_a_page_shows_the_last_list_of_releases_and_asks_behind_it(admin, monkeypatch):
    # HMC#735: loki's page waited 2.7 s for its registry after every restart of HMC
    answers = [{"tags": ["v2", "v1"]}, {"tags": ["v3", "v2"]}]
    monkeypatch.setattr(ops.agent, "call", lambda who, verb, **a: answers.pop(0))
    monkeypatch.setattr(ops, "_tags_cache", {})
    con = db.connect()
    ops.save_settings(con, "hmx", manifest={"image": "localhost/hmx:v2", "rootful": True, "ports": []})
    assert ops.known_tags(con, "hmx", "t") == ["v2", "v1"]      # never listed: asked now
    ops._tags_cache.clear()                                     # HMC restarted
    assert ops.known_tags(con, "hmx", "t") == ["v2", "v1"] and len(answers) == 1
    con.execute("UPDATE app_tags SET at = at - 3600")
    assert ops.known_tags(con, "hmx", "t") == ["v2", "v1"]
    for _ in range(100):
        if not ops._listing and not answers:
            break
        time.sleep(0.02)
    assert ops.known_tags(con, "hmx", "t") == ["v3", "v2"] and not answers
    con.close()


def test_send_test_as_json(admin, monkeypatch):
    """HMC#554: Send test for a native app: 409 unset, 200 delivered, 502 refused."""
    tg = FakeTelegram()
    monkeypatch.setattr(settings, "tg_call", tg)
    assert admin.post("/_hmc/api/settings/alarm/test").status_code == 409 and not tg.calls
    admin.post("/_hmc/admin/alarms", data={"token": BOT, "chat": CHAT})
    tg.calls.clear()
    r = admin.post("/_hmc/api/settings/alarm/test")
    assert r.status_code == 200 and r.json() == {"result": "Telegram answered 200"}
    admin.post("/_hmc/admin/alarms", data={"token": "", "chat": "-100999"})
    r = admin.post("/_hmc/api/settings/alarm/test")
    assert r.status_code == 502 and "chat not found" in r.json()["error"]
