"""S3b (docs/architecture.md §A, §C): HMC holds each person's level per app and nothing is sent to the app
(contract 2.0): a level is HMC's row, applied at once, read by the app from `app/state` and the
token's `apps` claim; visibility is HMC's own record; profile and passphrase on People; https
upstreams."""
import json

import pytest

from conftest import ADMIN, login
from app import access, accounts, auditlog, db, registry, web

OTHER, OTHER_PW = "anna", "maple harbor violet stone"


@pytest.fixture
def world(admin, monkeypatch):
    con = web._con()
    try:
        assert accounts.create(con, ADMIN, OTHER, "Anna", OTHER_PW) is None
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES ('trip','Trip','http://trip/','/trip',?, 'enrolled','{}',0)",
                    (json.dumps({"contract": "2.0", "app": "trip", "settings": []}),))
        con.commit()
    finally:
        con.close()
    calls = []

    def no_call(*a, **k):
        calls.append(a)
        raise AssertionError("HMC called the app")
    monkeypatch.setattr(registry, "fetch_json", no_call)
    return admin, calls


def _apps(client):
    r = client.get("/_hmc/api/apps")
    assert r.status_code == 200, r.text
    return sorted(a["app"] for a in r.json()["apps"])


def _level(client, handle, level):
    return client.post(f"/_hmc/people/{handle}/access", data={"app": "trip", "level": level},
                       follow_redirects=False)


def _as_other(client):
    client.post("/_hmc/api/logout")
    client.cookies.clear()
    login(client, OTHER, OTHER_PW)


def test_nothing_visible_before_a_grant(world):
    client, _ = world
    assert _apps(client) == []


def test_every_enrolled_app_is_a_column(world):
    con = db.connect()
    try:
        assert [r["app"] for r in access.columns(con)] == ["trip"]
    finally:
        con.close()


def test_a_level_is_applied_at_once_and_shows(world):
    client, calls = world
    assert _level(client, OTHER, "user").status_code == 303
    con = db.connect()
    try:
        row = access.rows(con)[("trip", OTHER)]
        assert (row["level"], row["applied"], row["error"]) == ("user", 1, "")
        ev = auditlog.event(con.execute("SELECT * FROM audit WHERE action='access' ORDER BY id DESC").fetchone())
        assert (ev["actor"], ev["target"]) == (ADMIN, f"trip:{OTHER}")
        assert ev["fields"] == {"app": "trip", "person": OTHER, "level": "user", "detail": "user"}
    finally:
        con.close()
    _as_other(client)
    assert _apps(client) == ["trip"]
    assert calls == []


def test_off_hides(world):
    client, _ = world
    _level(client, OTHER, "user")
    _level(client, OTHER, "off")
    _as_other(client)
    assert _apps(client) == []


def test_an_unknown_level_is_refused(world):
    client, _ = world
    assert _level(client, OTHER, "root").status_code == 409
    con = db.connect()
    try:
        assert ("trip", OTHER) not in access.rows(con)
    finally:
        con.close()


def test_disable_and_profile_send_nothing(world):
    client, calls = world
    _level(client, OTHER, "user")
    r = client.post(f"/_hmc/people/{OTHER}", data={"action": "profile", "display": "Anna A",
                                                    "email": "Anna@Example.org"}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post(f"/_hmc/people/{OTHER}", data={"action": "disable"}, follow_redirects=False)
    assert r.status_code == 303
    assert calls == []


def test_email_unique_and_valid(world):
    client, _ = world
    client.post(f"/_hmc/people/{OTHER}", data={"action": "profile", "display": "Anna", "email": "a@x.org"})
    r = client.post(f"/_hmc/people/{ADMIN}", data={"action": "profile", "display": "M", "email": "A@x.org"})
    assert r.status_code == 400 and "someone else" in r.text
    r = client.post(f"/_hmc/people/{ADMIN}", data={"action": "profile", "display": "M", "email": "nope"})
    assert r.status_code == 400


def test_self_email(world):
    client, _ = world
    r = client.post("/_hmc/account", data={"action": "email", "email": "me@x.org"}, follow_redirects=False)
    assert r.status_code == 303
    assert 'value="me@x.org"' in client.get("/_hmc/account").text


def test_set_passphrase(world):
    client, _ = world
    weak = client.post(f"/_hmc/people/{OTHER}", data={"action": "setpw", "passphrase": "short"})
    assert weak.status_code == 400
    new = "juniper canyon ember sail"
    r = client.post(f"/_hmc/people/{OTHER}", data={"action": "setpw", "passphrase": new}, follow_redirects=False)
    assert r.status_code == 303
    assert new not in client.get("/_hmc/people").text
    con = web._con()
    try:
        rows = [tuple(r) for r in con.execute("SELECT action, target, detail FROM audit")]
        assert ("passphrase-set", OTHER, "") in rows
        assert not any(new in " ".join(r) for r in rows)
        assert accounts.get(con, OTHER)["epoch"] == 1
    finally:
        con.close()
    client.post("/_hmc/api/logout")
    client.cookies.clear()
    login(client, OTHER, new)


@pytest.mark.parametrize("upstream,ok", [
    ("http://host.containers.internal:3400/hmtrip/", True),
    ("http://127.0.0.1:9/x/", True),
    ("http://192.168.15.40:3400/hmtrip/", False),
    ("https://192.168.15.40/hmtrip/", True),
])
def test_http_upstream_only_on_this_server(upstream, ok, monkeypatch):
    monkeypatch.setattr(registry, "fetch_json", lambda *a, **k: (404, None))
    _, report = registry.gate("hmtrip", upstream)
    assert ("only on this server" in report.get("error", "")) is not ok


def test_an_app_of_another_major_is_refused_at_enrol(monkeypatch):
    doc = {"contract": "1.71", "app": "hmtrip", "managed_by": "hmc"}
    monkeypatch.setattr(registry, "fetch_json", lambda *a, **k: (200, doc))
    ok, report = registry.gate("hmtrip", "http://127.0.0.1:9/hmtrip/")
    assert not ok and "this HMC governs major 2" in report["error"]


def test_an_api_token_install_goes_to_its_creator_or_to_nobody(world):
    from app import apitokens, catalogue
    con = db.connect()
    try:
        apitokens.create(con, ADMIN, "deployer", ["apps.install"])
        apitokens.create(con, "agent", "scripted", ["apps.install"])
        assert catalogue.installer(con, "token:deployer") == ADMIN
        assert catalogue.installer(con, "token:scripted") is None      # made by no person: nobody
    finally:
        con.close()


def test_reveal_is_shown_once_on_the_apps_page(world, monkeypatch):
    """The admin secret of a catalogue app (S7a D2) is sealed, shown once to the installer."""
    import os
    from app import config
    client, _ = world
    con = db.connect()
    try:
        assert not access.keep_reveal(con, "trip", ADMIN, "words one two three")   # no key: not kept
        monkeypatch.setattr(config, "SECRETS_KEY", os.urandom(32))
        assert access.keep_reveal(con, "trip", ADMIN, "words one two three")
        assert "words one two three" not in con.execute("SELECT blob FROM reveal").fetchone()["blob"]
        assert access.take_reveals(con, OTHER) == []                              # only to the chooser
    finally:
        con.close()
    first = client.get("/_hmc/", follow_redirects=True).text
    assert "words one two three" in first and "Shown once" in first
    assert "words one two three" not in client.get("/_hmc/", follow_redirects=True).text
