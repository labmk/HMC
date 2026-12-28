"""The person's icon style (contract 2.34, app/iconset.py). Invented people and apps only."""
from app import accounts, db
from conftest import ADMIN, login
from test_home import MEMBER, MEMBER_PW, add_app, grant

HOME = "/_hmc/"


def icons(c):
    return {a["app"]: a["icon"] for a in c.get("/_hmc/api/apps").json()["apps"]}


def test_the_style_moves_every_drawn_icon_and_only_this_persons(admin, client):
    con = db.connect()
    accounts.create(con, ADMIN, MEMBER, MEMBER, MEMBER_PW)
    con.close()
    for a in ("hmbi", "hmdemo"):
        add_app(a); grant(a, ADMIN); grant(a, MEMBER)
    con = db.connect()                                  # a second instance is drawn as its product
    con.execute("UPDATE apps SET contract=json_set(contract,'$.icon','static/own.svg')")
    con.close()
    add_app("bi2"); grant("bi2", ADMIN)
    con = db.connect(); con.execute("UPDATE apps SET product='hmbi' WHERE app='bi2'"); con.close()

    assert admin.get("/_hmc/api/account").json()["style"] == "sketchy"
    assert icons(admin)["hmbi"].startswith("/_hmc/static/icon-sketchy-hmbi.")
    r = admin.patch("/_hmc/api/account", json={"style": "brushy"})
    assert r.status_code == 200 and r.json()["style"] == "brushy"
    got = icons(admin)
    assert got["hmbi"].startswith("/_hmc/static/icon-brushy-hmbi.") and "brushy-hmbi" in got["bi2"]
    assert got["hmdemo"] == "static/own.svg"            # no drawing: the app's own icon
    page = admin.get(HOME).text
    assert got["hmbi"] in page and "icon-brushy-hmc." in page and "/hmdemo/static/own.svg" in page
    assert "icon-sketchy" not in page
    assert admin.get(got["hmbi"]).status_code == 200
    assert "icon-brushy-hmtree." in admin.get("/_hmc/registry/catalogue").text

    login(client, MEMBER, MEMBER_PW)                    # another account keeps its own
    assert "sketchy" in icons(client)["hmbi"]


def test_the_account_menu_sets_it_and_returns_to_the_page(admin):
    page = admin.get(HOME).text
    assert 'name="style" value="sketchy" aria-checked="true"' in page
    r = admin.post("/_hmc/account", data={"action": "style", "style": "brushy", "back": "/_hmc/info"}, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/_hmc/info")
    page = admin.get("/_hmc/account").text
    assert 'name="style" value="brushy" aria-checked="true"' in page and 'value="brushy" checked' in page
    for back in ("https://evil.example/", "//evil.example", "/_hmc/../x", "/_hmc/\\evil", ""):
        r = admin.post("/_hmc/account", data={"action": "style", "style": "sketchy", "back": back}, follow_redirects=False)
        assert r.headers["location"] == "/_hmc/account?m=style", back


def test_an_unknown_style_is_refused_and_writes_nothing(admin):
    assert admin.patch("/_hmc/api/account", json={"style": "oil", "email": "me@example.org"}).status_code == 400
    a = admin.get("/_hmc/api/account").json()
    assert (a["style"], a["email"]) == ("sketchy", "")
    assert admin.post("/_hmc/account", data={"action": "style", "style": "oil"}, follow_redirects=False).status_code == 400
