"""HMC#47: the attention light (docs/architecture.md).

Red on a failing probe, yellow on an app not governed yet, green when clear; acknowledge drops the colour
and the item comes back on a severity rise or when it clears and returns; a red ack needs a
reason that lands in the audit; the rate limits hold a second notification within the window."""
import json
import os
import time

import pytest

from app import accounts, attention, backup, central, config, db, settings
from conftest import ADMIN, login

OTHER, OTHER_PW = "anna", "harbor lantern pebble orchard"
REAL_TICK = attention.tick         # no_tick stubs it; the cadence test drives the real one
T0 = int(time.time()) // 3600 * 3600   # near now: the fresh snapshot must not read as old


@pytest.fixture(autouse=True)
def no_tick(monkeypatch):
    """The lifespan loop would run a tick against the same database while a test does: the
    tests drive `notify` themselves, with a clock they choose."""
    monkeypatch.setattr(attention, "tick", lambda now=None: None)
    monkeypatch.setattr(attention, "UPDATES", {"at": 0.0, "hmc": [], "apps": {}, "plan": {}})
    monkeypatch.setattr(attention, "OOM", {"at": 0.0, "kills": []})
    monkeypatch.setattr(attention, "WAITING", {"at": 0.0, "apps": {}})
    monkeypatch.setattr(backup, "LAST_ERROR", None)
    for name in ("HMC_ATTENTION_KEY_HOURS", "HMC_ATTENTION_HOUR_MAX", "HMC_ATTENTION_QUIET"):
        monkeypatch.delenv(name, raising=False)


def con_():
    return db.connect()


def add_app(app, state="enrolled", gate=None, label=None):
    con = con_()
    try:
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at, label) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (app, app.title(), f"http://127.0.0.1:1/{app}/", f"/{app}", "{}", state,
                     json.dumps(gate or {"at": 1}), 1, label))
    finally:
        con.close()


_RECOVERY = []


def pending(on=True):
    """The generic yellow item: no recovery code exists (`recovery:hmc`), there while the code is
    missing and gone once it is made."""
    con = con_()
    try:
        if on:
            row = con.execute("SELECT key, value FROM settings WHERE key='recovery.hash'").fetchone()
            if row:
                _RECOVERY[:] = [tuple(row)]
            con.execute("DELETE FROM settings WHERE key='recovery.hash'")
        else:
            con.executemany("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", _RECOVERY)
    finally:
        con.close()


def add_op(app, state, kind="update", detail=""):
    con = con_()
    try:
        con.execute("INSERT INTO ops(app, kind, who, state, detail, started) VALUES (?,?,?,?,?,?)",
                    (app, kind, ADMIN, state, detail, int(time.time())))
    finally:
        con.close()


def items(now=None):
    con = con_()
    try:
        return attention.items(con, now)
    finally:
        con.close()


def light():
    return attention.summary(items())["level"]


def bar_level(c, path="/_hmc/"):
    html = c.get(path).text
    i = html.find('class="hmc-attn"')
    if i < 0:
        return None
    j = html.find('data-level="', i) + len('data-level="')
    return html[j:html.find('"', j)]


class Sent:
    def __init__(self, ok=True):
        self.texts, self.ok = [], ok

    def __call__(self, text):
        self.texts.append(text)
        return self.ok


def notify(now, send):
    con = con_()
    try:
        return attention.notify(con, now, send)
    finally:
        con.close()


def put(key, value):
    con = con_()
    try:
        settings.put(con, ADMIN, key, value)
    finally:
        con.close()


# --- colours -----------------------------------------------------------------

def test_green_when_clear(admin):
    assert items() == []
    assert light() == "green"
    assert bar_level(admin) == "green"
    page = admin.get("/_hmc/attention")
    assert page.status_code == 200 and "Nothing needs you." in page.text


def test_red_on_a_failing_probe(admin):
    add_app("hmtrip")
    add_op("hmtrip", "unhealthy")
    (i,) = items()
    assert (i["key"], i["severity"], i["href"]) == ("health:hmtrip", "red", "/_hmc/ops/hmtrip")
    assert bar_level(admin) == "red"
    assert 'aria-label="Attention: something is broken, 1 open"' in admin.get("/_hmc/").text


def test_only_the_newest_op_counts(admin):
    add_op("hmtrip", "unhealthy")
    add_op("hmtrip", "ok")
    assert items() == []
    add_op("hmtrip", "failed", kind="restart")
    assert [i["text"] for i in items()] == ["hmtrip: restart failed: No reason was recorded."]


def test_red_on_a_gate_error(admin):
    add_app("hmbi", state="pending", gate={"at": 1, "error": "contract-check failed"})
    got = {i["key"]: i for i in items()}
    assert got["gate:hmbi"]["severity"] == "red"
    assert "contract-check failed" in got["gate:hmbi"]["text"]


def test_a_pending_app_and_a_holding_raise_no_item(admin):
    """HMC governs every enrolled app and a holding is a binding, not a push: neither can fail."""
    add_app("hmtrip", state="pending")
    add_app("hmtree")
    con = con_()
    try:
        con.execute("INSERT INTO holdings(app, key, ref, status) VALUES ('hmtree', 'llm.key', 'llm/openai', 'failed')")
    finally:
        con.close()
    assert items() == []


def test_yellow_on_a_missing_recovery_code(admin):
    pending()
    assert {(i["key"], i["severity"]) for i in items()} == {("recovery:hmc", "yellow")}


def test_red_wins_and_sorts_first(admin):
    pending()
    add_op("hmtrip", "unhealthy")
    assert [i["severity"] for i in items()] == ["red", "yellow"]
    assert light() == "red"


def test_backup_failed_or_too_old(admin, monkeypatch):
    folder = config.DATA / "backups"
    folder.mkdir(exist_ok=True)
    for f in folder.glob("*"):
        f.unlink()
    snap = folder / "hmc-20260101.sqlite"
    snap.write_bytes(b"")
    old = time.time() - 3 * 86400
    os.utime(snap, (old, old))
    (i,) = items()
    assert (i["key"], i["severity"]) == ("backup:hmc", "red")
    os.utime(snap, None)
    assert items() == []
    monkeypatch.setattr(backup, "LAST_ERROR", time.time())
    assert [i["key"] for i in items()] == ["backup:hmc"]


def test_backup_age_ignores_hand_made_copies(admin):
    """An old `hmc-pre-*.sqlite` sorts last by name; the newest daily snapshot decides (2026-10-07)."""
    folder = config.DATA / "backups"
    folder.mkdir(exist_ok=True)
    for f in folder.glob("*"):
        f.unlink()
    (folder / "hmc-20260101.sqlite").write_bytes(b"")
    pre = folder / "hmc-pre-v100.sqlite"
    pre.write_bytes(b"")
    old = time.time() - 10 * 86400
    os.utime(pre, (old, old))
    assert items() == []


def test_no_secret_in_any_item_text(admin):
    secret = "sk-live-0123456789abcdef"
    con = con_()
    try:
        con.execute("INSERT INTO refs(id, kind, fields_json, secret_fp, updated_at) VALUES (?,?,?,?,?)",
                    ("llm/openai", "llm", json.dumps({"value": secret}), central.fp(secret), 1))
    finally:
        con.close()
    add_app("hmtree")
    page = admin.get("/_hmc/attention").text
    assert all(secret not in i["text"] for i in items())
    assert secret not in page


def test_light_and_page_are_admin_only(admin):
    con = con_()
    try:
        assert accounts.create(con, ADMIN, OTHER, "Anna", OTHER_PW) is None
    finally:
        con.close()
    add_op("hmtrip", "unhealthy")
    admin.cookies.clear()
    login(admin, OTHER, OTHER_PW)
    assert bar_level(admin) is None
    assert admin.get("/_hmc/attention").status_code == 404
    assert admin.post("/_hmc/attention/ack", data={"key": "health:hmtrip", "reason": "x"}).status_code == 404


# --- acknowledge ---------------------------------------------------------------

def test_acknowledge_drops_the_colour_and_keeps_the_row(admin):
    pending()
    r = admin.post("/_hmc/attention/ack", data={"key": "recovery:hmc"}, follow_redirects=False)
    assert r.status_code == 303
    assert light() == "green"
    assert bar_level(admin) == "green"
    page = admin.get("/_hmc/attention").text
    assert "data-acked" in page and f"Acknowledged by {ADMIN}" in page and "<strong>HMC</strong>" in page


def test_acknowledge_returns_on_severity_rise(admin):
    """`model-missing` is yellow while the household has a model to give and red once it has none."""
    con = con_()
    try:
        doc = {"contract": "2.0", "app": "hmtrip", "ai": {"purposes": ["ocr"]}, "settings": []}
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES ('hmtrip','Hmtrip','http://127.0.0.1:1/hmtrip/','/hmtrip',?, 'enrolled','{}',1)", (json.dumps(doc),))
        con.execute("INSERT INTO refs(id, kind, fields_json, updated_at) VALUES ('ai/ocr','ai',?,1)",
                    (json.dumps({"value": {"backend": "onnx", "model": "m", "endpoint": None}, "local_only": False}),))
    finally:
        con.close()
    assert [(i["key"], i["severity"]) for i in items()] == [("model-missing:hmtrip:ocr", "yellow")]
    assert admin.post("/_hmc/attention/ack", data={"key": "model-missing:hmtrip:ocr"},
                      follow_redirects=False).status_code == 303
    assert light() == "green"
    con = con_()
    try:
        con.execute("DELETE FROM refs WHERE id='ai/ocr'")
    finally:
        con.close()
    (i,) = items()
    assert i["severity"] == "red" and i["ack"] is None
    assert light() == "red"


def test_acknowledge_returns_when_the_condition_clears_and_returns(admin):
    add_op("hmtrip", "unhealthy")
    admin.post("/_hmc/attention/ack", data={"key": "health:hmtrip", "reason": "known, fixing"})
    assert light() == "green"
    add_op("hmtrip", "ok")
    assert items() == []                # read while clear: the ack goes
    add_op("hmtrip", "unhealthy")
    assert light() == "red"


def test_a_red_ack_needs_a_reason_and_it_goes_into_the_audit(admin):
    add_op("hmtrip", "unhealthy")
    r = admin.post("/_hmc/attention/ack", data={"key": "health:hmtrip", "reason": "  "})
    assert r.status_code == 400 and "needs a reason" in r.text
    assert light() == "red"
    r = admin.post("/_hmc/attention/ack", data={"key": "health:hmtrip", "reason": "disk swap tonight"},
                   follow_redirects=False)
    assert r.status_code == 303
    con = con_()
    try:
        (a,) = con.execute("SELECT actor, target, detail FROM audit WHERE action='attention-ack'").fetchall()
    finally:
        con.close()
    assert (a["actor"], a["target"]) == (ADMIN, "health:hmtrip")
    assert "severity=red" in a["detail"] and "reason=disk swap tonight" in a["detail"]


def test_dismiss_takes_an_acknowledged_item_off_the_list_until_it_returns(admin):
    # an acknowledged item whose cause never clears stayed for good
    add_op("hmtrip", "unhealthy")
    admin.post("/_hmc/attention/ack", data={"key": "health:hmtrip", "reason": "known, fixing"})
    page = admin.get("/_hmc/attention").text
    assert "data-acked" in page and ">Dismiss</button>" in page
    r = admin.post("/_hmc/attention/ack", data={"key": "health:hmtrip", "dismiss": "1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("m=dismissed")
    page = admin.get("/_hmc/attention").text
    assert "data-acked" not in page and "1 dismissed" in page and "Nothing needs you." in page
    assert "Dismissed by" in admin.get("/_hmc/attention?dismissed=1").text
    api = admin.get("/_hmc/api/attention").json()
    assert api["items"] == [] and api["summary"]["acked"] == 0 and api["summary"]["level"] == "green"
    (i,) = items()
    assert i["ack"]["reason"] == "known, fixing"          # the ack's reason is kept
    add_op("hmtrip", "ok")
    assert items() == []
    add_op("hmtrip", "unhealthy")
    assert light() == "red" and "data-level=\"red\"" in admin.get("/_hmc/attention").text


def test_dismissing_an_open_red_item_needs_a_reason(admin):
    add_op("hmtrip", "unhealthy")
    r = admin.post("/_hmc/attention/ack", data={"key": "health:hmtrip", "dismiss": "1"})
    assert r.status_code == 400 and "needs a reason to be dismissed" in r.text
    assert admin.post("/_hmc/attention/ack", data={"key": "health:hmtrip", "dismiss": "1", "reason": "spare box"},
                      follow_redirects=False).status_code == 303
    assert light() == "green"
    con = con_()
    try:
        assert con.execute("SELECT count(*) FROM audit WHERE action='attention-dismiss'").fetchone()[0] == 1
    finally:
        con.close()


def test_acknowledging_a_closed_item_is_refused(admin):
    r = admin.post("/_hmc/attention/ack", data={"key": "health:nothing"})
    assert r.status_code == 400 and "no longer open" in r.text


# --- notifications ---------------------------------------------------------------

def test_rate_limit_holds_a_second_notification_within_the_window(admin):
    add_op("hmtrip", "unhealthy")
    s = Sent()
    assert notify(T0, s) == ["health:hmtrip"]
    assert "Broken" in s.texts[0] and "/_hmc/ops/hmtrip" in s.texts[0]
    assert notify(T0 + 60, s) == []
    assert notify(T0 + 6 * 3600 - 1, s) == []
    assert notify(T0 + 6 * 3600, s) == ["health:hmtrip"]     # red repeats after the window
    assert len(s.texts) == 2


def test_the_window_is_a_household_setting(admin):
    put("attention.key_hours", "1")
    add_op("hmtrip", "unhealthy")
    s = Sent()
    notify(T0, s)
    assert notify(T0 + 3600, s) == ["health:hmtrip"]


def test_a_yellow_item_notifies_once_and_never_repeats(admin):
    pending()
    s = Sent()
    assert notify(T0, s) == ["recovery:hmc"]
    assert notify(T0 + 30 * 3600, s) == []
    pending(False)
    notify(T0 + 31 * 3600, s)           # seen clear
    pending()
    assert notify(T0 + 32 * 3600, s) == ["recovery:hmc"]   # a new occurrence


def test_acknowledged_items_do_not_notify(admin):
    pending()
    admin.post("/_hmc/attention/ack", data={"key": "recovery:hmc"})
    s = Sent()
    assert notify(T0, s) == [] and s.texts == []


def test_hourly_cap_then_one_digest(admin):
    put("attention.hour_max", "2")
    for app in ("aa", "bb", "cc", "dd"):
        add_op(app, "unhealthy")
    s = Sent()
    assert notify(T0, s) == ["health:aa", "health:bb", "*digest"]
    assert "2 more open item(s) (2 broken)" in s.texts[-1]
    add_op("ee", "unhealthy")
    assert notify(T0 + 600, s) == []        # cap reached, digest already sent this hour
    assert notify(T0 + 3601, s) == ["health:ee"]


def test_quiet_hours_hold_and_release(admin):
    t = time.localtime(T0)
    start = f"{t.tm_hour:02d}:00"
    end = f"{(t.tm_hour + 2) % 24:02d}:00"
    put("attention.quiet", f"{start}-{end}")
    add_op("hmtrip", "unhealthy")
    s = Sent()
    assert notify(T0, s) == [] and s.texts == []
    assert notify(T0 + 3 * 3600, s) == ["health:hmtrip"]


def test_a_failed_send_is_not_marked_sent(admin):
    add_op("hmtrip", "unhealthy")
    assert notify(T0, Sent(ok=False)) == []
    assert notify(T0 + 60, Sent()) == ["health:hmtrip"]


def test_notify_uses_the_alarm_chat(admin, monkeypatch):
    calls = []
    monkeypatch.setattr(settings, "tg_call", lambda tok, method, params=None: calls.append(params) or (200, {"ok": True}))
    add_op("hmtrip", "unhealthy")
    con = con_()
    try:
        assert attention.notify(con, T0) == []          # no token, no chat: nothing, nothing marked
        settings.alarm_save("123456789:AAtest-not-a-real-bot-token_0123456789", {"bot": "b"})
        settings.put(con, ADMIN, "alarm.tg_chat", "-100123")
        assert attention.notify(con, T0 + 60) == ["health:hmtrip"]
    finally:
        con.close()
    assert calls[0]["chat_id"] == "-100123" and "hmtrip" in calls[0]["text"]


# --- settings ---------------------------------------------------------------------

@pytest.mark.parametrize("key,bad", [("attention.key_hours", "0"), ("attention.key_hours", "x"),
                                     ("attention.hour_max", "101"), ("attention.quiet", "22:00"),
                                     ("attention.quiet", "25:00-07:00"), ("attention.quiet", "07:00-07:00")])
def test_settings_refuse_bad_values(key, bad):
    with pytest.raises(ValueError):
        settings.check(key, bad)


def test_quiet_window_crossing_midnight():
    assert settings.check("attention.quiet", " 22:00 - 7:00 ") == "22:00-07:00"


def test_the_settings_fold_saves_and_refuses(admin):
    page = admin.get("/_hmc/settings/alarms").text
    assert "<h1>Notifications</h1>" in page and page.index("Bot token") < page.index("How often")
    assert admin.get("/_hmc/settings/attention", follow_redirects=False).headers["location"] == "/_hmc/settings/alarms"
    form = {"attention.key_hours": "6", "attention.hour_max": "10", "attention.quiet": "bad"}
    r = admin.post("/_hmc/admin/alarms", data=form)
    assert r.status_code == 400 and "Quiet hours" in r.text
    assert settings.get("attention.quiet") == ""
    form["attention.quiet"] = "23:00-06:30"
    r = admin.post("/_hmc/admin/alarms", data=form)
    assert r.status_code == 200 and "Alarm settings kept." in r.text
    assert settings.get("attention.quiet") == "23:00-06:30"


# --- newer releases (yellow, listed on the attention page) ---------------------------

def _keys(con):
    return {i["key"]: i for i in attention.items(con)}


def test_newer_releases_light_yellow_and_list(admin, monkeypatch):
    from app import agent, ops, selfupdate
    cur = selfupdate.current_tag()
    up = "v" + str(int(cur[1:]) + 1).zfill(4)
    add_app("hmeme")
    # what an update brings comes from the newest image's hm.changes
    changes = json.dumps([{"version": "1.00.5", "title": "Albums open in their own order",
                           "breaking": "The old /albums address is gone"},
                          {"version": "1.00.4", "title": "Search finds captions"},
                          {"version": "1.00.3", "title": "Already running"}])
    pulled = []

    def call(who, verb, app=None, **a):
        if verb == "hmc_status":
            return {"tags": [up, cur, "latest"], "repo": "forge.example/o/hmc"}
        if verb == "deploy_label":
            pulled.append(a["image"])
            return {"changes": changes if "hmeme" in a["image"] else None}
        return {}
    monkeypatch.setattr(agent, "call", call)
    monkeypatch.setattr(ops, "overview", lambda con, who, **k: [
        {"app": "hmeme", "owner": "hmc", "tag": "v1003", "image": "forge.example/o/hmeme:v1003",
         "tags_available": ["v1001", "v1005", "v1004"]},
        {"app": "hmtrip", "owner": "hmc", "tag": "v2000", "tags_available": ["v1999"]},
        {"app": "hand", "owner": "hand", "tag": None, "tags_available": []}])
    con = con_()
    try:
        attention.refresh_updates(con, now=T0)
        found = _keys(con)
        assert found[f"newer:hmc@{up}"]["severity"] == "yellow"
        assert found["newer:hmeme@v1005"]["href"] == "/_hmc/ops/hmeme/status"
        assert found["newer:hmeme@v1005"]["update"] == {"action": "/_hmc/ops/hmeme/refresh", "tag": "v1005",
                                                         "running": "v1003"}
        # HMC#332: HMC and an app share one header, offered tag then running tag
        for k, run in ((f"newer:hmc@{up}", cur), ("newer:hmeme@v1005", "v1003")):
            assert found[k]["status"] == "Update available" and found[k]["reason"] == ""
            assert found[k]["update"]["running"] == run
            assert found[k]["facts"][:2] == [{"label": "Running", "value": run},
                                             {"label": "Available", "value": k.split("@")[1]}]
        # current, new, what's new, what breaks; each once, no "Decision" restating the numbers
        assert found["newer:hmeme@v1005"]["facts"][2:] == [
            {"label": "What's new", "value": "Albums open in their own order\nSearch finds captions"},
            {"label": "Breaking changes", "value": "The old /albums address is gone"}]
        # HMC's image carries no label here: said as not listed, not as "nothing changed"
        assert found[f"newer:hmc@{up}"]["facts"][2:] == [{"label": "What's new", "value": "Not listed"},
                                                        {"label": "Breaking changes", "value": "Unknown"}]
        assert found[f"newer:hmc@{up}"]["subject"] == "HMC" and "this is" not in found[f"newer:hmc@{up}"]["text"]
        assert found["newer:hmeme@v1005"]["text"] == (
            "Hmeme v1003 to v1005: Albums open in their own order; Search finds captions. "
            "Breaking: The old /albums address is gone.")
        # one pull per image, however many ticks
        attention.refresh_updates(con, now=T0 + 1)
        assert sorted(pulled) == sorted({f"forge.example/o/hmc:{up}", "forge.example/o/hmeme:v1005"})
        assert not any(k.startswith(("newer:hmtrip", "newer:hand")) for k in found)
        s = attention.summary(list(found.values()))
        assert s["level"] in ("yellow", "red") and s["yellow"] >= 2
    finally:
        con.close()
    r = admin.get("/_hmc/attention")
    assert "v1003 &rarr; v1005" in r.text and f"{cur} &rarr; {up}" in r.text
    assert "Breaking: The old /albums address is gone" in r.text
    # HMC#332: Update, Details, Acknowledge in one row; Open is the app page once acknowledged
    item = r.text[r.text.index("v1003 &rarr; v1005"):]
    item = item[:item.index("</li>")]
    acts = item[item.index('class="hmc-attn-acts"'):]
    assert ('action="/_hmc/ops/hmeme/refresh"><input type="hidden" name="tag" value="v1005">' in acts)
    assert acts.index(">Update</button>") < acts.index(">Details</a>") < acts.index(">Acknowledge</button>")
    assert ">Open</a>" not in acts and "Yellow" not in item
    # Details says each thing once: versions in the header, then what's new and what breaks
    d = admin.get("/_hmc/attention/item?key=newer%3Ahmeme%40v1005").text
    d = d[d.index("<main"):]
    assert d.count("v1005") == 1 and "<dt>Running</dt>" not in d and "Decision" not in d
    assert "<li>Albums open in their own order</li><li>Search finds captions</li>" in d
    assert d.count("The old /albums address is gone") == 1      # the fact; the card's line is the list's
    assert "Open goes to" not in d
    started = []
    monkeypatch.setattr(ops, "run_in_thread", lambda app, fn, *a: started.append((app, fn.__name__, a[1])))
    r = admin.post("/_hmc/ops/hmeme/refresh", data={"tag": "v1005", "back": "attention"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/_hmc/attention?m=update-started")
    assert started == [("hmeme", "refresh", "v1005")]


def test_newer_release_clears_after_update_and_returns_for_the_next(admin, monkeypatch):
    monkeypatch.setitem(attention.UPDATES, "apps", {"hmeme": {"tag": "v1003", "newest": "v1005"}})
    add_app("hmeme")
    con = con_()
    try:
        assert "newer:hmeme@v1005" in _keys(con)
        assert attention.acknowledge(con, ADMIN, "newer:hmeme@v1005") is None
        # a later release is its own item: the old ack does not hide it
        attention.UPDATES["apps"]["hmeme"]["newest"] = "v1006"
        assert _keys(con)["newer:hmeme@v1006"]["ack"] is None
        # updated before the next look: the item goes without waiting for the cache
        con.execute("INSERT INTO ops(app, kind, who, state, started, to_image) VALUES (?,?,?,?,?,?)",
                    ("hmeme", "update", ADMIN, "ok", int(time.time()), "forge.example/x/hmeme:v1006"))
        assert not any(k.startswith("newer:hmeme") for k in _keys(con))
    finally:
        con.close()


def test_failed_look_keeps_the_last_answer(admin, monkeypatch):
    from app import agent, ops
    monkeypatch.setitem(attention.UPDATES, "apps", {"hmeme": {"tag": "v1003", "newest": "v1005"}})

    def down(*a, **k):
        raise agent.Unreachable("agent down")
    monkeypatch.setattr(agent, "call", down)
    monkeypatch.setattr(ops, "overview", down)
    monkeypatch.setattr(attention, "RETRY_AFTER", 0)
    con = con_()
    try:
        attention.refresh_updates(con, now=T0)
        assert attention.UPDATES["apps"] == {"hmeme": {"tag": "v1003", "newest": "v1005"}}
        # not stamped: the next tick looks again rather than waiting UPDATES_EVERY
        assert attention.UPDATES["at"] == 0.0
    finally:
        con.close()


def test_look_during_a_self_update_retries(admin, monkeypatch):
    # 2.20.1: the new HMC's first look ran as the agent restarted. It failed, was stamped, and the
    # fresh process had no previous answer: every app's update was gone for UPDATES_EVERY
    from app import agent, ops
    calls = []

    def flaky(con, who, strict=False):
        calls.append(strict)
        if len(calls) == 1:
            raise agent.Unreachable("agent restarting")
        return [{"app": "hmeme", "owner": "hmc", "tag": "v1003", "tags_available": ["v1005"]}]
    monkeypatch.setattr(agent, "call", lambda *a, **k: {})
    monkeypatch.setattr(ops, "overview", flaky)
    monkeypatch.setattr(attention, "RETRY_AFTER", 0)
    con = con_()
    try:
        attention.refresh_updates(con, now=T0)
        assert calls == [False, False]     # Part E: a failed app listing is that app's, not the look's
        assert attention.UPDATES["apps"]["hmeme"]["newest"] == "v1005" and attention.UPDATES["at"] == T0
    finally:
        con.close()


def test_strict_overview_raises_a_failed_tags_look(admin, monkeypatch):
    # a swallowed tags error read as "no newer release" and dropped the app's update
    from app import agent, ops
    add_app("hmeme")
    monkeypatch.setattr(agent, "call", lambda who, verb, app=None, **a: {"owner": "hmc", "image": "r/hmeme:v1003"})

    def no_tags(*a, **k):
        raise agent.Error("tags failed")
    monkeypatch.setattr(ops, "tags", no_tags)
    monkeypatch.setattr(ops, "history", lambda *a: [])
    con = con_()
    try:
        assert ops.overview(con, "hmc")[0]["tags_available"] == []
        with pytest.raises(agent.Error):
            ops.overview(con, "hmc", strict=True)
    finally:
        con.close()


def test_tick_looks_for_hmc_releases_every_pass(admin, monkeypatch):
    # 1.29.1 was published just after 1.29.0 booted and stayed unlit for the hour: HMC's own
    # newer tags are looked at on every tick, the apps' on their own cadence
    from app import agent, ops, selfupdate
    cur = selfupdate.current_tag()
    up = "v" + str(int(cur[1:]) + 1).zfill(4)
    tags = [cur]
    looked = []
    monkeypatch.setattr(agent, "call", lambda who, verb, app=None, **a:
                        {"tags": list(tags), "tags_error": None} if verb == "hmc_status" else {})
    monkeypatch.setattr(ops, "overview", lambda con, who, **k: looked.append(1) or [])
    monkeypatch.setattr(attention, "notify", lambda con, now: [])
    REAL_TICK(now=T0)
    assert looked == [1] and attention.UPDATES["hmc"] == [cur]
    tags.insert(0, up)
    REAL_TICK(now=T0 + 300)
    assert looked == [1] and attention.UPDATES["hmc"] == [up, cur]
    con = con_()
    try:
        assert f"newer:hmc@{up}" in _keys(con)
    finally:
        con.close()


def test_hmc_tags_error_keeps_the_last_answer(admin):
    attention.note_hmc_status({"tags": ["v9999"], "tags_error": None})
    attention.note_hmc_status({"tags": [], "tags_error": "registry said 401"})
    assert attention.UPDATES["hmc"] == ["v9999"]


def test_one_status_light_in_the_bar(admin):
    # the attention light is the connection light too.
    html = admin.get("/_hmc/people").text
    bar = html[html.index('<header class="hmc-bar"'):html.index("</header>")]
    assert bar.count('class="hmc-attn"') == 1 and "hmc-light" not in bar
    assert 'data-label="Attention:' in bar and "data-net" not in bar


# HMC#332: one header for every kind, `<Action> Details Acknowledge`, and a Details that changes nothing

def _counts():
    con = con_()
    try:
        return tuple(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                     for t in ("audit", "attention_ack", "ops", "settings"))
    finally:
        con.close()


def test_red_item_header_and_buttons(admin):
    add_app("hmtrip", label="HMTrip")
    add_op("hmtrip", "unhealthy")
    page = admin.get("/_hmc/attention").text
    item = page[page.index('data-level="red"'):]
    item = item[:item.index("</li>")]
    assert '<span class="sr-only">Broken: </span><strong>HMTrip</strong>' in item
    assert '<span class="hmc-attn-item__status">Health check failing after update</span>' in item
    assert "It is running, but its health check fails." in item
    # the reason field sits above the row and belongs to the Acknowledge form
    assert 'form="a-health-hmtrip" name="reason"' in item and 'id="a-health-hmtrip"' in item
    acts = item[item.index('class="hmc-attn-acts"'):]
    assert (acts.index('href="/_hmc/ops/hmtrip">Open</a>') < acts.index(">Details</a>")
            < acts.index(">Acknowledge</button>") < acts.index(">Dismiss</button>"))
    assert acts.count('class="btn"') == 4 and "btn-primary" not in acts and "btn-quiet" not in acts


def test_details_shows_facts_and_writes_nothing(admin):
    add_app("hmtrip", label="HMTrip")
    add_op("hmtrip", "failed", kind="retire", detail=(
        'retire t.example: apply: host: systemctl restart hmtrip.service: Job for hmtrip.service failed '
        'because the control process exited with error code.\nSee "systemctl status hmtrip.service" and '
        '"journalctl -xeu hmtrip.service" for details.; undone: DNS record'))
    admin.get("/_hmc/attention")       # settle any housekeeping before counting
    before = _counts()
    r = admin.get("/_hmc/attention/item?key=health%3Ahmtrip")
    assert r.status_code == 200
    # the kind once (the status), the reason the op's own detail, no journalctl pointer
    assert "<strong>HMTrip</strong>" in r.text and r.text.count("etire failed") == 1
    assert ("retire t.example: apply: systemctl restart hmtrip.service: Job for hmtrip.service failed "
            "because the control process exited with error code.; undone: DNS record.") in r.text
    assert "journalctl" not in r.text and "<dt>Operation</dt>" not in r.text
    assert 'action="/_hmc/attention/ack"' not in r.text and "<form" not in r.text.split("<main", 1)[-1]
    assert _counts() == before
    r = admin.get("/_hmc/attention/item?key=gone%3Anothing")
    assert r.status_code == 404 and "no longer open" in r.text
    assert _counts() == before


def test_details_of_an_acknowledged_item_says_who(admin):
    pending()
    admin.post("/_hmc/attention/ack", data={"key": "recovery:hmc"})
    r = admin.get("/_hmc/attention/item?key=recovery%3Ahmc")
    assert r.status_code == 200 and f"<dt>Acknowledged</dt><dd>{ADMIN}, " in r.text
    page = admin.get("/_hmc/attention").text
    item = page[page.index("data-acked"):]
    item = item[:item.index("</li>")]
    assert ">Open</a>" in item and ">Details</a>" in item and ">Acknowledge</button>" not in item


def test_details_is_admin_only(client):
    from conftest import setup_admin
    setup_admin(client)
    con = con_()
    try:
        assert accounts.create(con, ADMIN, "bob", "Bob", "correct horse battery staple") is None
    finally:
        con.close()
    login(client, "bob", "correct horse battery staple")
    assert client.get("/_hmc/attention/item?key=recovery%3Ahmc").status_code == 404
    client.cookies.clear()
    r = client.get("/_hmc/attention/item?key=recovery%3Ahmc", follow_redirects=False)
    assert r.status_code == 303 and "/_hmc/login" in r.headers["location"]


def test_api_items_carry_the_header(admin):
    add_app("hmtrip", label="HMTrip")
    add_op("hmtrip", "unhealthy")
    items = {i["key"]: i for i in admin.get("/_hmc/api/attention").json()["items"]}
    i = items["health:hmtrip"]
    assert (i["subject"], i["status"], i["update"]) == ("HMTrip", "Health check failing after update", None)
    assert i["facts"] == []
    assert all({"subject", "status", "reason", "facts"} <= set(x) for x in items.values())


def test_an_ack_survives_a_restart_before_the_first_look(admin, monkeypatch):
    """HMC#396: a fresh process reads Attention before its caches are filled. An absent item from
    a source not yet read is unknown, not cleared, so its acknowledgement stays; once read, the
    clearing, new-release and severity-rise rules apply as before."""
    from app import offsite
    add_app("hmeme")
    release = {"hmeme": {"tag": "v1003", "newest": "v1005"}}
    monkeypatch.setitem(attention.UPDATES, "apps", dict(release))
    monkeypatch.setitem(attention.UPDATES, "at", 1.0)
    monkeypatch.setitem(attention.BOOTSTRAP, "state", "drift")
    monkeypatch.setitem(offsite.WATCH, "copies", [{"name": "hm", "sid": "s", "kind": "sftp", "status": "failed",
                                                   "error": "x", "at": 0, "since": 0}])
    con = con_()
    try:
        keys = [k for k in _keys(con) if k.startswith(("newer:", "bootstrap:", "offsite:"))]
        assert {"newer:hmeme@v1005", "bootstrap:agent"} <= set(keys)
        for k in keys:
            assert attention.acknowledge(con, ADMIN, k, "known") is None
        # the restart: every process-local cache is empty again, a failed first look included
        monkeypatch.setattr(attention, "UPDATES", {"at": 0.0, "hmc": [], "apps": {}, "plan": {}})
        monkeypatch.setitem(attention.BOOTSTRAP, "state", "unchecked")
        monkeypatch.setitem(offsite.WATCH, "copies", None)
        _keys(con)
        _keys(con)
        held = {r["key"] for r in con.execute("SELECT key FROM attention_ack")}
        assert set(keys) <= held
        # the looks fill the caches again: the same items come back acknowledged
        attention.UPDATES.update(apps=dict(release), at=2.0)
        assert _keys(con)["newer:hmeme@v1005"]["ack"] is not None
        # a read that is authoritative and finds nothing still clears
        attention.UPDATES["apps"] = {}
        _keys(con)
        held = {r["key"] for r in con.execute("SELECT key FROM attention_ack")}
        assert "newer:hmeme@v1005" not in held
        assert "bootstrap:agent" in held        # its source is still unchecked
    finally:
        con.close()


# --- OOM kills (the kernel's, read by the agent's oom.kills) ---------------------------------

def _kill(at, pod="hmfoto", container="hmfoto-app", task="uvicorn", rss=4 * 2 ** 30):
    return {"at": at, "task": task, "pid": 1, "rss": rss, "container": container, "pod": pod,
            "store": "uid 10145"}


def test_an_oom_kill_is_red_on_its_app_and_notified(admin, monkeypatch):
    add_app("hmfoto", label="HMFoto")
    now = int(time.time())
    monkeypatch.setattr(attention, "OOM", {"at": now, "kills": [_kill(now - 600), _kill(now - 60)]})
    (i,) = items(now)
    assert (i["key"], i["severity"], i["href"], i["app"]) == ("oom:hmfoto", "red", "/_hmc/ops/hmfoto", "hmfoto")
    assert i["text"].startswith("HMFoto ran out of memory: the kernel killed it 2 times in the last day")
    assert {"label": "Container", "value": "hmfoto-app"} in i["facts"]
    sent = []
    assert notify(now, lambda t: sent.append(t) or True) == ["oom:hmfoto"]
    assert "HMC attention, Broken: HMFoto ran out of memory" in sent[0]


def test_an_oom_kill_closes_a_day_later_and_names_a_non_app(admin, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(attention, "OOM", {"at": now, "kills": [
        _kill(now - attention.OOM_WINDOW - 1), _kill(now - 5, pod=None, container=None, task="ffmpeg")]})
    (i,) = items(now)
    assert (i["key"], i["href"], i["app"]) == ("oom:ffmpeg", "/_hmc/system", None)
    monkeypatch.setattr(attention, "OOM", {"at": now, "kills": [_kill(now - attention.OOM_WINDOW - 1)]})
    assert items(now) == []


def test_a_container_run_by_hand_is_not_reported_as_broken(admin, monkeypatch):
    now = int(time.time())
    hand = {**_kill(now - 5, pod=None, container="silly_shockley"), "by_hand": True}
    monkeypatch.setattr(attention, "OOM", {"at": now, "kills": [hand]})
    assert items(now) == []


def test_refresh_keeps_the_last_list_when_the_agent_does_not_know_the_verb(monkeypatch):
    from app import agent
    monkeypatch.setattr(attention, "OOM", {"at": 0.0, "kills": [_kill(1)]})

    def old_agent(*a, **k):
        raise agent.Error("unknown verb 'oom.kills'")
    monkeypatch.setattr(agent, "call", old_agent)
    attention.refresh_oom(5.0)
    assert attention.OOM["kills"] == [_kill(1)]
    monkeypatch.setattr(agent, "call", lambda *a, **k: {"kills": [_kill(2)]})
    attention.refresh_oom(6.0)
    assert attention.OOM == {"at": 6.0, "kills": [_kill(2)]}


def test_an_oom_kill_reads_in_the_household_timezone():
    import zoneinfo
    at = 1794791539                                  # 2026-11-16 01:12 UTC, 02:12 in Berlin
    attention.OOM["kills"] = [_kill(at)]
    try:
        (i,) = attention._oom_items({"hmfoto": "HMFoto"}, at + 60, zoneinfo.ZoneInfo("Europe/Berlin"))
    finally:
        attention.OOM["kills"] = []
    assert "last at 02:12" in i["text"] and {"label": "Last", "value": "02:12"} in i["facts"]


def test_a_dismissed_oom_kill_stays_dismissed_across_a_restart(admin, monkeypatch):
    """`oom:hmc-hmc` came back after every HMC restart. The OOM list is a
    process cache like #396's; until the first look it is unknown, so the dismissal stays."""
    now = int(time.time())
    monkeypatch.setattr(attention, "OOM", {"at": now, "kills": [_kill(now - 60, pod=None, container="hmc-hmc")]})
    con = con_()
    try:
        assert attention.acknowledge(con, ADMIN, "oom:hmc-hmc", "fixed", dismiss=True) is None
        monkeypatch.setattr(attention, "OOM", {"at": 0.0, "kills": []})      # the restart
        _keys(con)
        assert con.execute("SELECT dismissed FROM attention_ack WHERE key='oom:hmc-hmc'").fetchone()[0] == 1
        attention.OOM.update(at=now + 1, kills=[_kill(now - 60, pod=None, container="hmc-hmc")])
        assert attention.dismissed(_keys(con)["oom:hmc-hmc"])
        attention.OOM["kills"] = []                                        # a day later: it cleared
        _keys(con)
        assert not con.execute("SELECT 1 FROM attention_ack WHERE key='oom:hmc-hmc'").fetchone()
    finally:
        con.close()


def _declares_attention(app):
    con = con_()
    try:
        con.execute("UPDATE apps SET contract=? WHERE app=?", (json.dumps({"attention": "api/hm/attention"}), app))
        con.commit()
    finally:
        con.close()


def test_an_apps_waiting_approval_is_yellow_and_opens_its_menu_node(admin, monkeypatch):
    """Contract 2.14: a chat waiting in an app's plugin list shows in Attention, linked to that
    list, until the app stops listing it; a failed read keeps the last good list."""
    from app import appmenu
    add_app("hmarchivist", label="HMArchive")
    add_app("hmnews")                                  # declares nothing: never called
    _declares_attention("hmarchivist")
    waiting = {"items": [{"id": "chat:42", "text": "Chat Family wrote and waits for approval.",
                          "node": "plugins/telegram/chats"}]}
    calls, answer = [], [(200, waiting)]
    monkeypatch.setattr(appmenu, "call", lambda m, row, rel, token, **k: calls.append((row["app"], rel)) or answer[0])
    con = con_()
    try:
        attention.refresh_waiting(con, 10.0)
        (i,) = attention.items(con, 10.0)
    finally:
        con.close()
    assert calls == [("hmarchivist", "api/hm/attention")]
    assert (i["key"], i["severity"], i["app"]) == ("waiting:hmarchivist/chat:42", "yellow", "hmarchivist")
    assert i["href"] == "/_hmc/registry/hmarchivist/menu/plugins/telegram/chats"
    assert (i["subject"], i["reason"]) == ("HMArchive", "Chat Family wrote and waits for approval.")
    for bad in ((0, {"error": "down"}), (200, {"items": [{"id": "x"}]})):
        answer[0] = bad
        con = con_()
        try:
            attention.refresh_waiting(con, 20.0)
            assert [x["key"] for x in attention.items(con, 20.0)] == ["waiting:hmarchivist/chat:42"]
        finally:
            con.close()
    answer[0] = (200, {"items": []})                   # approved: the item closes
    con = con_()
    try:
        attention.refresh_waiting(con, 30.0)
        assert attention.items(con, 30.0) == []
    finally:
        con.close()
