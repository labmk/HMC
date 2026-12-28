"""Badges (hmkit contract 1.51, spec.md §4 Badges; hmkit#398, hmobile#192).

Invented people and apps only. The apps' badge routes are answered by `fake`, so each test says
exactly what an app holds and whether it answers; Attention is HMC's own, derived as in
production from rows the test writes.
"""
import base64
import json
import time

import pytest

from app import accounts, attention, badges, backup, db, routing
from conftest import ADMIN, login

MEMBER, MEMBER_PW = "anna", "harbor lantern pebble orchard"


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(attention, "tick", lambda now=None: None)
    monkeypatch.setattr(attention, "UPDATES", {"at": 0.0, "hmc": [], "apps": {}, "plan": {}})
    monkeypatch.setattr(backup, "LAST_ERROR", None)
    monkeypatch.setattr(badges, "SEEN", {})


class Apps:
    """What each app's badge answers: {app: {handle: [id]}}, or a status for every caller."""
    def __init__(self):
        self.held, self.down, self.calls = {}, {}, []

    def __call__(self, method, url, token, body=None, ctype=None, timeout=30, length=None, max_reply=None):
        app = url.split("/")[3]
        self.calls.append((method, app))
        if app in self.down:
            st = self.down[app]
            if st == "raise":
                raise OSError("connection refused")
            return st, None
        return 200, {"items": list(self.held.get(app, {}).get(_sub(token), []))}


def _sub(token):
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["sub"]


def tok(handle):
    """A token-shaped string naming `handle`, for a snapshot called directly; `fake` reads only the sub."""
    return "t." + base64.urlsafe_b64encode(json.dumps({"sub": handle}).encode()).decode().rstrip("=") + ".s"


@pytest.fixture
def fake(monkeypatch):
    f = Apps()
    monkeypatch.setattr(routing, "_call", f)
    return f


def con_():
    return db.connect()


def add_app(app, badge=True):
    doc = {"app": app, "version": "1.0.0", "health": "healthz", **({"badge": "api/badge"} if badge else {})}
    con = con_()
    try:
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES (?,?,?,?,?, 'enrolled', '{}', 1)",
                    (app, app.title(), f"http://127.0.0.1:1/{app}/", f"/{app}", json.dumps(doc)))
    finally:
        con.close()


def grant(app, handle, level="user"):
    con = con_()
    try:
        con.execute("INSERT INTO access(app, handle, level, applied, at) VALUES (?,?,?,1,0) "
                    "ON CONFLICT(app, handle) DO UPDATE SET level=excluded.level", (app, handle, level))
    finally:
        con.close()


def unhealthy(app):
    con = con_()
    try:
        con.execute("INSERT INTO ops(app, kind, who, state, started) VALUES (?,?,?,?,?)",
                    (app, "update", ADMIN, "unhealthy", int(time.time())))
    finally:
        con.close()


def member(admin):
    con = con_()
    try:
        assert accounts.create(con, ADMIN, MEMBER, "Anna", MEMBER_PW) is None
    finally:
        con.close()


def get(c, token=None):
    r = c.get("/_hmc/api/badges", headers={"Authorization": f"Bearer {token}"} if token else {})
    assert r.status_code == 200, r.text
    return r.json()


def row(b, app):
    return next((r for r in b["apps"] if r["app"] == app), None)


def test_zero_then_nonzero_and_apps_say_which_count(admin, fake):
    add_app("hmbi"); add_app("hmtrip", badge=False)
    grant("hmbi", ADMIN); grant("hmtrip", ADMIN)
    b = get(admin)
    assert (b["total"], b["complete"], b["hmc"]) == (0, True, {"attention": 0})
    assert row(b, "hmbi") == {"app": "hmbi", "state": "ok", "attention": 0, "incoming": 0, "count": 0,
                              "as_of": b["as_of"]}
    assert row(b, "hmtrip") is None                         # nothing declared, nothing open
    fake.held = {"hmbi": {ADMIN: ["p:1", "p:2", "m:7"]}}
    b = get(admin)
    assert (b["total"], row(b, "hmbi")["incoming"], row(b, "hmbi")["count"]) == (3, 3, 3)
    apps = {a["app"]: a["badge"] for a in admin.get("/_hmc/api/apps").json()["apps"]}
    assert apps == {"hmbi": True, "hmtrip": False}
    assert admin.get("/_hmc/api/apps").json()["contract"] == "2.34"


def test_attention_is_on_its_app_once_per_key_and_acknowledgement_removes_it(admin, fake):
    add_app("hmbi"); grant("hmbi", ADMIN)
    fake.held = {"hmbi": {ADMIN: ["p:1"]}}
    unhealthy("hmbi")
    b = get(admin)
    assert row(b, "hmbi") | {"as_of": None} == {"app": "hmbi", "state": "ok", "attention": 1, "incoming": 1,
                                                "count": 2, "as_of": None}
    assert b["total"] == 2
    con = con_()
    try:
        found = attention.items(con)
        assert [(i["key"], i["app"], i["badge"]) for i in found] == [("health:hmbi", "hmbi", None)]
        twice = badges.snapshot(con, tok, ADMIN, True, found=found + found)
        assert row(twice, "hmbi")["attention"] == 1         # a repeated key counts once
    finally:
        con.close()
    assert admin.post("/_hmc/api/attention/ack", json={"key": "health:hmbi", "reason": "known"}).status_code == 200
    b = get(admin)
    assert (row(b, "hmbi")["attention"], b["total"]) == (0, 1)


def test_resolution_and_recurrence_follow_attention(admin, fake):
    add_app("hmbi"); grant("hmbi", ADMIN)
    unhealthy("hmbi")
    admin.post("/_hmc/api/attention/ack", json={"key": "health:hmbi", "reason": "known"})
    con = con_()
    try:
        con.execute("INSERT INTO ops(app, kind, who, state, started) VALUES ('hmbi','update',?,'ok',?)",
                    (ADMIN, int(time.time())))
    finally:
        con.close()
    assert get(admin)["total"] == 0                         # cleared, and the ack went with it
    unhealthy("hmbi")
    assert row(get(admin), "hmbi")["attention"] == 1        # back, unacknowledged


def test_an_item_both_name_counts_once_under_attention(admin, fake, monkeypatch):
    add_app("hmbi"); grant("hmbi", ADMIN)
    fake.held = {"hmbi": {ADMIN: ["p:1", "p:2"]}}
    about = {"key": "incoming:hmbi/p:2", "severity": "yellow", "text": "p:2 waits", "href": "/hmbi/",
             "subject": "HMbi", "status": "Waiting", "reason": "", "facts": [], "app": "hmbi", "badge": "p:2"}
    real = attention.items
    monkeypatch.setattr(attention, "items", lambda con, now=None: real(con, now) + [{**about, "ack": None}])
    b = get(admin)
    assert (row(b, "hmbi")["attention"], row(b, "hmbi")["incoming"], b["total"]) == (1, 1, 2)
    monkeypatch.setattr(attention, "items", lambda con, now=None: real(con, now) + [{**about, "ack": {"by": ADMIN}}])
    b = get(admin)                                          # acknowledged: the app's again
    assert (row(b, "hmbi")["attention"], row(b, "hmbi")["incoming"], b["total"]) == (0, 2, 2)


def test_hmc_items_count_in_the_total_with_no_tile(admin, fake, monkeypatch):
    add_app("hmbi"); grant("hmbi", ADMIN)
    add_app("hmart", badge=False)                           # enrolled, but no grant for this admin
    unhealthy("hmart")
    con = con_()
    try:
        con.execute("DELETE FROM settings WHERE key='recovery.hash'")
    finally:
        con.close()
    b = get(admin)
    keys = {i["key"]: i["app"] for i in admin.get("/_hmc/api/attention").json()["items"]}
    assert keys["health:hmart"] == "hmart" and keys["recovery:hmc"] is None
    assert row(b, "hmart") is None
    assert b["hmc"]["attention"] == len(keys) and b["total"] == len(keys)


def test_a_member_counts_only_their_own_and_has_no_attention(admin, fake):
    member(admin)
    add_app("hmbi"); grant("hmbi", ADMIN); grant("hmbi", MEMBER)
    unhealthy("hmbi")
    fake.held = {"hmbi": {ADMIN: ["p:1", "p:2"], MEMBER: ["p:9"]}}
    login(admin, MEMBER, MEMBER_PW)
    b = get(admin)
    assert (b["total"], b["hmc"]["attention"], row(b, "hmbi")["attention"], row(b, "hmbi")["incoming"]) == (1, 0, 0, 1)
    grant("hmbi", MEMBER, "off")                            # access taken away: the tile and its count go
    b = get(admin)
    assert (b["apps"], b["total"], b["complete"]) == ([], 0, True)
    assert ("GET", "hmbi") in fake.calls and fake.calls.count(("GET", "hmbi")) == 1


def test_failed_is_never_zero_and_stale_keeps_the_last_good_read(admin, fake, monkeypatch):
    add_app("hmbi"); grant("hmbi", ADMIN)
    unhealthy("hmbi")
    fake.held = {"hmbi": {ADMIN: ["p:1", "p:2"]}}
    fake.down = {"hmbi": 503}
    b = get(admin)
    assert row(b, "hmbi") == {"app": "hmbi", "state": "failed", "attention": 1, "incoming": None, "count": 1,
                              "as_of": None}
    assert (b["complete"], b["total"]) == (False, 1)
    fake.down = {}
    good = row(get(admin), "hmbi")
    assert (good["state"], good["incoming"]) == ("ok", 2)
    fake.held = {"hmbi": {ADMIN: []}}
    fake.down = {"hmbi": "raise"}
    b = get(admin)
    assert row(b, "hmbi") | {"as_of": None} == {"app": "hmbi", "state": "stale", "attention": 1, "incoming": 2,
                                                "count": 3, "as_of": None}
    assert row(b, "hmbi")["as_of"] == good["as_of"] and b["complete"] is False
    real = time.time
    monkeypatch.setattr(badges.time, "time", lambda: real() + badges.KEEP + 60)
    assert row(get(admin), "hmbi")["state"] == "failed"     # a day-old read is no read


@pytest.mark.parametrize("body", [{"items": ["a", "a"]}, {"items": ["a b"]}, {"items": [], "count": 0},
                                  {"items": "a"}, []])
def test_a_body_of_another_shape_is_a_failed_read(admin, fake, monkeypatch, body):
    add_app("hmbi"); grant("hmbi", ADMIN)
    monkeypatch.setattr(routing, "_call", lambda *a, **k: (200, body))
    assert row(get(admin), "hmbi")["state"] == "failed"


def test_reading_changes_nothing(admin, fake):
    add_app("hmbi"); grant("hmbi", ADMIN)
    unhealthy("hmbi")
    fake.held = {"hmbi": {ADMIN: ["p:1"]}}
    con = con_()
    try:
        before = (con.execute("SELECT COUNT(*) FROM attention_ack").fetchone()[0],
                  con.execute("SELECT COUNT(*) FROM audit").fetchone()[0])
    finally:
        con.close()
    first, second = get(admin), get(admin)
    assert first["total"] == second["total"] == 2
    con = con_()
    try:
        after = (con.execute("SELECT COUNT(*) FROM attention_ack").fetchone()[0],
                 con.execute("SELECT COUNT(*) FROM audit").fetchone()[0])
    finally:
        con.close()
    assert after == before
    assert {m for m, _ in fake.calls} == {"GET"}


def test_signed_out_is_401(client):
    assert client.get("/_hmc/api/badges").status_code == 401
