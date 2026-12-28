"""Widgets, wallpaper and devices (hmkit contract 2.22, spec.md §4; HMC#673).

Invented people and apps only. Each app's routes are answered by `fake`; HMC's own cards come
from rows the tests write, as in production.
"""
import base64
import json
import threading
import time

import pytest

from app import attention, backup, badges, lastread, routing, wallpaper, widgets
from conftest import ADMIN, login
from test_badges import add_app, grant, member, MEMBER, MEMBER_PW, tok, _sub

CARD = {"id": "next", "title": {"en": "Next trip"}, "template": "stat", "data": {"value": "12", "unit": "days"},
        "uri": "hm://hmtrip/trip/1", "sensitivity": "personal", "refresh": 3600}
ROOM = {**CARD, "id": "today", "template": "list", "data": {"rows": [{"text": "Invented event"}]}, "sensitivity": "room"}
PRIVATE = {**CARD, "id": "spend", "data": {"value": "410", "unit": "EUR"}, "sensitivity": "private"}


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(attention, "tick", lambda now=None: None)
    monkeypatch.setattr(attention, "UPDATES", {"at": 0.0, "hmc": [], "apps": {}, "plan": {}})
    monkeypatch.setattr(backup, "LAST_ERROR", None)
    monkeypatch.setattr(badges, "SEEN", {})
    monkeypatch.setattr(widgets, "SEEN", {})
    monkeypatch.setattr(widgets, "ALERTS", {})
    monkeypatch.setattr(widgets, "_alerts", lambda con: [])


class Apps:
    """{app: [card]} for widgets, {app: {source: [image]}} for wallpaper; `down` apps fail."""
    def __init__(self):
        self.cards, self.walls, self.down, self.langs = {}, {}, set(), []

    def __call__(self, method, url, token, body=None, ctype=None, timeout=30, length=None, max_reply=None,
                 headers=None):
        app = url.split("/")[3]
        if app in self.down:
            return 503, None
        self.langs.append((headers or {}).get("Accept-Language"))
        if url.endswith("/badge"):
            return 200, {"items": []}
        if "/widgets" in url:
            return 200, {"cards": self.cards.get(app, [])}
        if "/wallpaper" in url:
            src = self.walls.get(app, {})
            if "?source=" not in url:
                return 200, {"sources": [{"id": s, "title": {"en": s.title()}} for s in src]}
            sid = url.split("?source=")[1]
            return (200, {"images": src[sid]}) if sid in src else (404, None)
        return 404, None


@pytest.fixture
def fake(monkeypatch):
    f = Apps()
    monkeypatch.setattr(routing, "_call", f)
    monkeypatch.setattr(wallpaper, "_image", lambda url, token: ("image/jpeg", f"{_sub(token)} {url}".encode()))
    return f


def app_(name, **doc):
    add_app(name, badge=False)
    from app import db
    con = db.connect()
    try:
        c = json.loads(con.execute("SELECT contract FROM apps WHERE app=?", (name,)).fetchone()[0])
        con.execute("UPDATE apps SET contract=? WHERE app=?", (json.dumps({**c, **doc}), name))
    finally:
        con.close()


def H(t):
    return {"Authorization": f"Bearer {t}"}


def test_the_feed_merges_apps_and_keeps_each_surface_to_its_cards(admin, fake):
    app_("hmtrip", widgets="api/widgets"); app_("hmfin", widgets="api/widgets")
    grant("hmtrip", ADMIN); grant("hmfin", ADMIN)
    fake.cards = {"hmtrip": [CARD, ROOM], "hmfin": [PRIVATE]}
    home = admin.get("/_hmc/api/widgets", headers={"Accept-Language": "ru"}).json()
    ids = [(c["app"], c["id"]) for c in home["cards"]]
    assert ids[:3] == [(None, "hmc.badges"), (None, "hmc.attention"), (None, "hmc.ops")]
    assert set(ids[3:]) == {("hmtrip", "next"), ("hmtrip", "today"), ("hmfin", "spend")}
    assert "ru" in fake.langs
    lock = admin.get("/_hmc/api/widgets?surface=lock").json()
    spend = next(c for c in lock["cards"] if c["id"] == "spend")
    assert (spend["masked"], spend["data"]) == (True, {})
    room = admin.get("/_hmc/api/widgets?surface=room").json()
    assert [c["id"] for c in room["cards"]] == ["today"]
    from app import catalogue
    for b in (home, lock, room):
        assert catalogue._reader().widgets_feed_errors(b) == []
    assert admin.get("/_hmc/api/widgets?surface=tv").status_code == 400


def test_a_card_keeps_its_role_start_and_places_until_it_is_masked(admin, fake):
    app_("hmtrip", widgets="api/widgets"); grant("hmtrip", ADMIN)
    more = {"role": "trip", "starts": "2026-12-30T09:00:00+01:00",
            "places": [{"name": "Hotel Aurora", "kind": "stay", "lat": 48.2, "lon": 16.4}]}
    fake.cards = {"hmtrip": [{**CARD, **more}, {**PRIVATE, **more, "id": "secret"}]}
    from app import catalogue
    for surface, kept in (("home", {"next", "secret"}), ("lock", {"next"})):
        b = admin.get(f"/_hmc/api/widgets?surface={surface}").json()
        assert catalogue._reader().widgets_feed_errors(b) == []
        cards = {c["id"]: c for c in b["cards"] if c["app"]}
        assert {k for k, c in cards.items() if more.items() <= c.items()} == kept
        assert all(c["role"] == "trip" for c in cards.values())
        assert not [c for c in b["cards"] if c["app"] is None and "role" in c]


def test_a_failed_app_keeps_its_last_cards_and_a_bad_body_shows_nothing(admin, fake):
    app_("hmtrip", widgets="api/widgets"); grant("hmtrip", ADMIN)
    fake.cards = {"hmtrip": [CARD]}
    admin.get("/_hmc/api/widgets")
    fake.down.add("hmtrip")
    b = admin.get("/_hmc/api/widgets").json()
    assert b["apps"][0]["state"] == "stale" and any(c["id"] == "next" for c in b["cards"])
    fake.down.clear(); fake.cards = {"hmtrip": [{**CARD, "template": "pie"}]}
    widgets.SEEN.clear()
    b = admin.get("/_hmc/api/widgets").json()
    assert b["apps"][0]["state"] == "failed" and not [c for c in b["cards"] if c["app"]]


def test_a_slow_app_sends_its_last_cards_and_its_answer_waits_for_the_next_request(admin, fake, monkeypatch, caplog):
    # HMC#737: 1.7 s in the median and 12 s at worst, one step after another
    monkeypatch.setattr(lastread, "AGAIN", 0.1)
    app_("hmtrip", widgets="api/widgets"); app_("hmfin", widgets="api/widgets")
    grant("hmtrip", ADMIN); grant("hmfin", ADMIN)
    fake.cards = {"hmtrip": [CARD], "hmfin": [PRIVATE]}
    admin.get("/_hmc/api/widgets")
    gate, asked = threading.Event(), []

    def slow(method, url, *a, **k):
        if "/hmfin/" in url and url.endswith("/widgets"):
            asked.append(url)
            gate.wait(5)
        return fake(method, url, *a, **k)
    monkeypatch.setattr(routing, "_call", slow)
    fake.cards = {"hmtrip": [{**CARD, "id": "new"}], "hmfin": [{**PRIVATE, "id": "later"}]}
    for _ in range(2):                                  # the second joins the call under way
        began = time.monotonic()
        b = admin.get("/_hmc/api/widgets").json()
        assert time.monotonic() - began < 1
        assert {a["app"]: a["state"] for a in b["apps"]} == {"hmtrip": "ok", "hmfin": "stale"}
        assert {c["id"] for c in b["cards"] if c["app"]} == {"new", "spend"}
    assert len(asked) == 1 and "widgets: hmfin did not answer" in caplog.text
    gate.set()
    for _ in range(100):
        if any(v[1][0]["id"] == "later" for v in widgets.SEEN.values() if v[1]):
            break
        time.sleep(0.02)
    b = admin.get("/_hmc/api/widgets").json()
    assert {c["id"] for c in b["cards"] if c["app"]} == {"new", "later"}


def test_attention_is_counted_once_per_feed(admin, fake, monkeypatch):
    calls, real = [], attention.items
    monkeypatch.setattr(attention, "items", lambda *a, **k: calls.append(1) or real(*a, **k))
    monkeypatch.setattr(widgets, "_alerts", lambda con: ["Disk is full"])
    b = admin.get("/_hmc/api/widgets").json()
    ops = next(c for c in b["cards"] if c["id"] == "hmc.ops")
    assert len(calls) == 1 and {"text": "Disk is full", "level": "bad"} in ops["data"]["items"]


def test_a_member_sees_no_house_cards_and_only_granted_apps(admin, fake, client):
    member(admin)
    app_("hmtrip", widgets="api/widgets"); app_("hmfin", widgets="api/widgets")
    grant("hmtrip", MEMBER)
    fake.cards = {"hmtrip": [CARD], "hmfin": [PRIVATE]}
    t = client.post("/_hmc/api/login", json={"user": MEMBER, "passphrase": MEMBER_PW}).json()["access_token"]
    b = client.get("/_hmc/api/widgets", headers=H(t)).json()
    assert [(c["app"], c["id"]) for c in b["cards"]] == [(None, "hmc.badges"), ("hmtrip", "next")]
    client.cookies.clear()
    assert client.get("/_hmc/api/widgets").status_code == 401


def test_a_device_pairs_by_code_and_reads_room_only(admin, fake, client):
    app_("hmtrip", widgets="api/widgets"); grant("hmtrip", ADMIN)
    fake.cards = {"hmtrip": [CARD, ROOM]}
    p = client.post("/_hmc/api/devices/pair", json={"name": "Living room", "kind": "tv"})
    assert p.status_code == 201
    pair, code = p.json()["pair"], p.json()["code"]
    assert client.get(f"/_hmc/api/devices/pair/{pair}").status_code == 202
    assert admin.post("/_hmc/api/devices/approve", json={"code": "WRONG123"}).status_code == 404
    d = admin.post("/_hmc/api/devices/approve", json={"code": code.lower()}).json()
    got = client.get(f"/_hmc/api/devices/pair/{pair}")
    assert got.status_code == 200 and got.json()["token"].startswith("hmd_")
    assert client.get(f"/_hmc/api/devices/pair/{pair}").status_code == 410      # once
    dt = got.json()["token"]
    at = login(client)["access_token"]
    client.cookies.clear()
    b = client.get("/_hmc/api/widgets?surface=home", headers=H(dt)).json()
    assert (b["surface"], [c["id"] for c in b["cards"]]) == ("room", ["today"])
    assert client.get("/_hmc/api/devices", headers=H(dt)).status_code == 401     # widgets and wallpaper only
    assert client.get("/_hmc/api/apps", headers=H(dt)).status_code == 401
    assert [x["id"] for x in client.get("/_hmc/api/devices", headers=H(at)).json()["devices"]] == [d["id"]]
    assert client.delete(f"/_hmc/api/devices/{d['id']}", headers=H(at)).status_code == 204
    assert client.get("/_hmc/api/widgets", headers=H(dt)).status_code == 401


def test_pairing_is_bounded_and_validated(client):
    assert client.post("/_hmc/api/devices/pair", json={"name": "", "kind": "tv"}).status_code == 400
    assert client.post("/_hmc/api/devices/pair", json={"name": "x", "kind": "toaster"}).status_code == 400
    for _ in range(20):
        assert client.post("/_hmc/api/devices/pair", json={"name": "x", "kind": "tv"}).status_code == 201
    assert client.post("/_hmc/api/devices/pair", json={"name": "x", "kind": "tv"}).status_code == 429


def test_wallpaper_picks_from_the_chosen_source_without_repeating(admin, fake):
    app_("hmedia", wallpaper="api/wallpaper"); grant("hmedia", ADMIN)
    imgs = [{"id": str(i), "image": f"api/photo/{i}", "uri": f"hm://hmedia/photo/{i}"} for i in range(3)]
    fake.walls = {"hmedia": {"favourites": imgs, "album": imgs[:1]}}
    s = admin.get("/_hmc/api/wallpaper/sources").json()
    assert (len(s["sources"]), s["chosen"]) == (2, None)
    assert admin.put("/_hmc/api/wallpaper/source", json={"app": "hmedia", "id": "nope"}).status_code == 404
    assert admin.put("/_hmc/api/wallpaper/source", json={"app": "hmedia", "id": "favourites"}).json()["chosen"] == \
        {"app": "hmedia", "id": "favourites"}
    seen = set()
    for _ in range(3):
        r = admin.get("/_hmc/api/wallpaper?w=1920&h=1080")
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
        assert r.headers["cache-control"] == "no-store" and r.headers["x-hm-uri"].startswith("hm://hmedia/")
        assert b"w=1920&h=1080" in r.content
        seen.add(r.headers["x-hm-uri"])
    assert len(seen) == 3                                  # no repeat while the source holds one
    assert admin.get("/_hmc/api/wallpaper?w=10&h=1080").status_code == 400


def test_wallpaper_without_a_source_is_404(admin, fake):
    assert admin.get("/_hmc/api/wallpaper?w=800&h=600").status_code == 404
