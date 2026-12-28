"""Task tokens and the relay (contract 1.37, hmkit spec.md §4): an app runs a confirmed task as
the person, through HMC, against mock-hmc's demo as the source."""
import io
import json

import pytest

from app import db
from conftest import ADMIN
from test_routing import api, con, issue   # noqa: F401  (fixtures)


@pytest.fixture
def relay(api):
    c = db.connect()
    c.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
              "VALUES ('crunch', 'Crunch', 'http://127.0.0.1:9/', '/crunch', ?, 'enrolled', '{}', 0)",
              (json.dumps({"app": "crunch", "task_tokens": True}),))
    c.close()
    return api


def task(c, **kw):
    return c.post("/_hmc/api/task-tokens", json={"app": "crunch", "sources": ["demo"], "window": 3600,
                                                 "label": "March album"} | kw)


def bearer(t):
    return {"Authorization": f"Bearer {t}"}


def test_issue_list_revoke(relay):
    r = task(relay)
    assert r.status_code == 201, r.text
    t = r.json()
    assert t["token"].startswith("hmt_") and (t["app"], t["sources"]) == ("crunch", ["demo"])
    listed = relay.get("/_hmc/api/task-tokens").json()["tasks"]
    assert [x["id"] for x in listed] == [t["id"]] and "token" not in listed[0]
    relay.cookies.clear()
    assert relay.get("/_hmc/api/relay/demo/api/v1/sync", headers=bearer(t["token"])).status_code == 200
    from conftest import login
    login(relay)
    assert relay.delete(f"/_hmc/api/task-tokens/{t['id']}").status_code == 204
    relay.cookies.clear()
    assert relay.get("/_hmc/api/relay/demo/api/v1/sync", headers=bearer(t["token"])).status_code == 401
    login(relay)
    assert relay.delete("/_hmc/api/task-tokens/tnope").status_code == 404
    c = db.connect()
    assert c.execute("SELECT COUNT(*) FROM task_tokens WHERE hash LIKE 'hmt_%'").fetchone()[0] == 0   # hashed
    c.close()


def test_issue_refusals(relay):
    for kw in ({"app": "demo"}, {"app": "nope"}, {"sources": []}, {"sources": ["crunch"]}, {"sources": ["other"]},
               {"sources": ["demo", "demo"]}, {"window": 59}, {"window": 604801}, {"window": True},
               {"label": ""}, {"label": "x" * 201}):
        assert task(relay, **kw).status_code == 400, kw
    c = db.connect()
    c.execute("UPDATE access SET level='off' WHERE app='demo' AND handle=?", (ADMIN,))
    c.close()
    assert task(relay).status_code == 400


def test_relay_reads_as_the_person_and_only_declared_writes(relay):
    t = task(relay).json()["token"]
    relay.cookies.clear()
    h = bearer(t)
    walk = relay.get("/_hmc/api/relay/demo/api/v1/sync", params={"limit": 500}, headers=h)
    assert walk.status_code == 200 and walk.json()["changes"]
    res = next(r for ch in walk.json()["changes"] for r in ch.get("resources") or [])
    got = relay.get(f"/_hmc/api/relay/demo/{res['path']}", headers=h)
    assert got.status_code == 200 and got.headers["content-type"].startswith(res["mime"])
    for path in ("api/v1/admin/backup/x", "api/v1/events", "api/v1/classify", "api/v1/file"):
        assert relay.get(f"/_hmc/api/relay/demo/{path}", headers=h).status_code == 403, path
    assert relay.get("/_hmc/api/relay/nope/x", headers=h).status_code == 404
    assert relay.post("/_hmc/api/relay/demo/api/v1/photos/1/burn", json={}, headers=h).status_code == 403
    pid = next(ch["uri"].rsplit("/", 1)[1] for ch in walk.json()["changes"] if "/photo/" in ch["uri"] and not ch.get("deleted"))
    r = relay.post("/_hmc/api/relay/demo/api/v1/photos/date", json={"ids": [pid], "taken": "2026-03"}, headers=h)
    assert r.status_code == 200 and r.json()["items"][0]["taken"] == "2026-03"
    r = relay.post("/_hmc/api/relay/demo/api/v1/notes/1/suggest", json={}, headers=h)   # a prepare
    assert "declared action" not in r.text, r.text
    r = relay.post("/_hmc/api/relay/demo/api/v1/albums", json={"title": "March"}, headers=h)   # a choice create
    assert r.status_code == 201 and r.json()["title"] == "March"
    # the person's own token is not a task token, and a task token is not a person's
    assert relay.get("/_hmc/api/relay/demo/api/v1/sync").status_code == 401
    assert relay.get("/_hmc/api/me", headers=h).status_code == 401


def test_relay_ingest_files_only_into_sources(relay):
    t = task(relay).json()["token"]
    relay.cookies.clear()
    f = lambda: {"file": ("r.txt", io.BytesIO(b"report"), "text/plain")}
    r = relay.post("/_hmc/api/relay/ingest", files=f(), data={"targets": '[{"app": "demo"}]'}, headers=bearer(t))
    assert r.status_code == 200 and r.json()["receipts"][0]["result"] == "delivered", r.text
    for targets in ("auto", '[{"app": "crunch"}]', None):
        data = {"targets": targets} if targets else {}
        assert relay.post("/_hmc/api/relay/ingest", files=f(), data=data, headers=bearer(t)).status_code == 400


def test_past_the_window_and_revoked_access(relay):
    t = task(relay).json()
    c = db.connect()
    c.execute("UPDATE task_tokens SET expires=expires-7200 WHERE id=?", (t["id"],))
    c.close()
    relay.cookies.clear()
    assert relay.get("/_hmc/api/relay/demo/api/v1/sync", headers=bearer(t["token"])).status_code == 401
    from conftest import login
    login(relay)
    t2 = task(relay).json()["token"]
    c = db.connect()
    c.execute("UPDATE access SET level='off' WHERE app='demo' AND handle=?", (ADMIN,))
    c.close()
    relay.cookies.clear()
    assert relay.get("/_hmc/api/relay/demo/api/v1/sync", headers=bearer(t2)).status_code == 403


def test_profile_by_account_and_by_task(relay):
    """Contract 2.3 (profile.py): the person sets it in account, an app reads and sets only the
    fields it declares, only for its task's person, only with a task token."""
    r = relay.patch("/_hmc/api/account", json={"profile": {"birth_date": "1980-05-17", "tax_class": "III"}})
    assert r.status_code == 200 and r.json()["profile"] == {"full_name": None, "birth_date": "1980-05-17",
                                                           "retirement_age": None, "pension_estimate": None,
                                                           "tax_class": "III"}
    for bad in ({"birth_date": "1980"}, {"birth_date": "2999-01-01"}, {"retirement_age": 49}, {"retirement_age": 67.5},
                {"pension_estimate": -1}, {"pension_estimate": True}, {"tax_class": "VII"}, {"full_name": " "},
                {"shoe_size": 42}, ["birth_date"]):
        assert relay.patch("/_hmc/api/account", json={"profile": bad}).status_code == 400, bad
    t = task(relay).json()["token"]
    assert relay.get("/_hmc/api/task/profile").status_code == 401           # the person's cookie is not a task
    relay.cookies.clear()
    assert relay.get("/_hmc/api/task/profile", headers=bearer(t)).status_code == 403   # crunch declares none
    c = db.connect()
    c.execute("UPDATE apps SET contract=? WHERE app='crunch'",
              (json.dumps({"app": "crunch", "task_tokens": True, "profile": ["birth_date", "retirement_age"]}),))
    c.close()
    assert relay.get("/_hmc/api/task/profile", headers=bearer(t)).json() == {"birth_date": "1980-05-17",
                                                                               "retirement_age": None}
    r = relay.patch("/_hmc/api/task/profile", headers=bearer(t), json={"retirement_age": 67})
    assert r.status_code == 200 and r.json()["retirement_age"] == 67
    assert relay.patch("/_hmc/api/task/profile", headers=bearer(t), json={"tax_class": "I"}).status_code == 400
    from conftest import login
    login(relay)
    assert relay.get("/_hmc/api/account").json()["profile"]["retirement_age"] == 67
    assert relay.get("/_hmc/api/account").json()["profile"]["tax_class"] == "III"   # the refused write wrote nothing
    c = db.connect()
    assert c.execute("SELECT detail FROM audit WHERE action='profile.update' ORDER BY rowid DESC").fetchone()[0] \
        == "retirement_age"   # names, never values
    c.close()


def test_profile_on_the_account_page(relay):
    r = relay.post("/_hmc/account", data={"action": "profile", "full_name": "Anna Example", "birth_date": "1981-02-03",
                                         "retirement_age": "67", "pension_estimate": "1850,5", "tax_class": "IV"},
                   follow_redirects=False)
    assert r.status_code == 303, r.text
    assert relay.get("/_hmc/api/account").json()["profile"] == {"full_name": "Anna Example", "birth_date": "1981-02-03",
                                                              "retirement_age": 67, "pension_estimate": 1850.5,
                                                              "tax_class": "IV"}
    page = relay.get("/_hmc/account").text
    assert 'value="1850.5"' in page and '<option value="IV" selected>' in page
    r = relay.post("/_hmc/account", data={"action": "profile", "retirement_age": "sixty"})
    assert r.status_code == 400
    relay.post("/_hmc/account", data={"action": "profile"})   # every box empty: every field cleared
    assert set(relay.get("/_hmc/api/account").json()["profile"].values()) == {None}
