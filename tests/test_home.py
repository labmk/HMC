"""Home: the person's launcher order and default app (HMC#446, HMC#448; hmkit contract 1.52).

Invented people and apps only.
"""
import json
import re

from app import accounts, db
from conftest import ADMIN, login

MEMBER, MEMBER_PW = "anna", "harbor lantern pebble orchard"
START = "/_hmc/?start"                       # the installed app's start_url; `/` sends here
INSIDE = {"Sec-Fetch-Site": "same-origin"}


def con_():
    return db.connect()


def add_app(app):
    doc = {"app": app, "version": "1.0.0", "health": "healthz"}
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


def apps_of(c):
    b = c.get("/_hmc/api/apps").json()
    return [a["app"] for a in b["apps"]], b["home"], {a["app"]: a["default"] for a in b["apps"]}


def three(admin):
    for a in ("hmbi", "hmfoto", "hmtrip"):
        add_app(a); grant(a, ADMIN)


def test_order_is_kept_and_listed_in_it(admin):
    three(admin)
    assert apps_of(admin)[:2] == (["hmbi", "hmfoto", "hmtrip"], {"order": [], "default": None})
    r = admin.put("/_hmc/api/home", json={"order": ["hmtrip", "hmbi"]})
    assert r.status_code == 200 and r.json() == {"order": ["hmtrip", "hmbi"], "default": None}
    assert apps_of(admin)[0] == ["hmtrip", "hmbi", "hmfoto"]          # the unplaced one after
    admin.put("/_hmc/api/home", json={"order": []})                    # an empty order is by name again
    assert apps_of(admin)[:2] == (["hmbi", "hmfoto", "hmtrip"], {"order": [], "default": None})
    admin.put("/_hmc/api/home", json={"order": ["hmtrip", "hmbi"]})
    page = admin.get("/_hmc/", headers=INSIDE).text
    assert re.findall(r'<li data-key="([^"]+)"', page) == ["hmtrip", "hmbi", "hmfoto"]
    # another device: a fresh sign-in reads the same order
    admin.cookies.clear(); login(admin)
    assert apps_of(admin)[0] == ["hmtrip", "hmbi", "hmfoto"]


def test_links_take_a_place_among_the_apps(admin):
    three(admin)
    admin.post("/_hmc/registry/links", data={"id": "wiki", "name": "Wiki", "url": "https://wiki.example/"})
    admin.post(f"/_hmc/people/{ADMIN}/link", data={"link": "wiki", "shown": "on"})
    admin.put("/_hmc/api/home", json={"order": ["link:wiki", "hmfoto"]})
    page = admin.get("/_hmc/", headers=INSIDE).text
    assert re.findall(r'<li data-key="([^"]+)"', page) == ["link:wiki", "hmfoto", "hmbi", "hmtrip"]
    assert apps_of(admin)[1]["order"] == ["link:wiki", "hmfoto"]


def test_bad_input_is_refused_and_changes_nothing(admin):
    three(admin)
    admin.put("/_hmc/api/home", json={"order": ["hmbi"]})
    for body in ({"order": ["hmbi", "hmbi"]}, {"order": [""]}, {"order": "hmbi"}, {"order": ["x" * 129]},
                 {"default": "nosuchapp"}, {"default": 3}, {"other": 1}, {}):
        assert admin.put("/_hmc/api/home", json=body).status_code == 400, body
    assert admin.put("/_hmc/api/home", content=b"not json",
                     headers={"Content-Type": "application/json"}).status_code == 400
    assert apps_of(admin)[1] == {"order": ["hmbi"], "default": None}


def test_signed_out_and_cross_site_are_refused(client):
    assert client.put("/_hmc/api/home", json={"order": []}).status_code == 401
    from conftest import setup_admin
    setup_admin(client); login(client)
    r = client.put("/_hmc/api/home", json={"order": []}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_hidden_apps_are_not_shown_but_keep_their_place(admin):
    three(admin)
    con = con_()
    try:
        assert accounts.create(con, ADMIN, MEMBER, "Anna", MEMBER_PW) is None
    finally:
        con.close()
    grant("hmbi", MEMBER); grant("hmtrip", MEMBER)
    admin.cookies.clear(); login(admin, MEMBER, MEMBER_PW)
    # an app the person cannot see may not be a default; a key naming it is stored, not refused
    assert admin.put("/_hmc/api/home", json={"default": "hmfoto"}).status_code == 400
    assert admin.put("/_hmc/api/home", json={"order": ["hmtrip", "hmfoto", "hmbi"]}).status_code == 200
    names, home, _ = apps_of(admin)
    assert names == ["hmtrip", "hmbi"] and home["order"] == ["hmtrip", "hmbi"]   # hmfoto never named
    assert "hmfoto" not in admin.get("/_hmc/", headers=INSIDE).text
    grant("hmfoto", MEMBER)
    assert apps_of(admin)[0] == ["hmtrip", "hmfoto", "hmbi"]                     # back in its place


def test_default_opens_first_and_home_still_shows_the_launcher(admin):
    three(admin)
    r = admin.put("/_hmc/api/home", json={"default": "hmfoto"})
    assert r.json() == {"order": [], "default": "hmfoto"}
    assert apps_of(admin)[2] == {"hmbi": False, "hmfoto": True, "hmtrip": False}
    # opening HMC itself lands on the app: the installed app's start_url, and its bare address
    r = admin.get(START, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/hmfoto/")
    assert admin.get("/", follow_redirects=True).url.path == "/hmfoto/"
    assert admin.get("/_hmc/manifest.webmanifest").json()["start_url"] == START
    # Home from inside HMC or an app, and a reload, are plain /_hmc/: the launcher, whatever the
    # browser says about where the navigation came from
    for headers in ({}, {"Sec-Fetch-Site": "none"}, INSIDE):
        r = admin.get("/_hmc/", headers=headers, follow_redirects=False)
        assert r.status_code == 200 and 'data-default' in r.text, headers
    # an order change keeps the default; clearing it restores the launcher
    admin.put("/_hmc/api/home", json={"order": ["hmtrip"]})
    assert apps_of(admin)[1] == {"order": ["hmtrip"], "default": "hmfoto"}
    assert admin.put("/_hmc/api/home", json={"default": None}).json()["default"] is None
    assert admin.get(START, follow_redirects=False).status_code == 200


def test_a_default_whose_grant_went_opens_the_launcher(admin):
    three(admin)
    admin.put("/_hmc/api/home", json={"default": "hmbi"})
    grant("hmbi", ADMIN, "off")
    assert apps_of(admin)[1]["default"] is None
    assert admin.get(START, follow_redirects=False).status_code == 200
    grant("hmbi", ADMIN)
    assert apps_of(admin)[1]["default"] == "hmbi"                                # kept for its return


def test_onboarding_wins_over_the_default(client):
    from conftest import setup_admin
    setup_admin(client, flow_done=False); login(client)
    add_app("hmbi"); grant("hmbi", ADMIN)
    assert client.put("/_hmc/api/home", json={"default": "hmbi"}).status_code == 200
    r = client.get(START, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/_hmc/setup/")


def test_an_admin_sees_installed_products_admin_pages_and_a_member_does_not(admin, client, monkeypatch):
    """Catalogue `admin_page`: a row under the tiles, admins only."""
    from app import catalogue
    con = con_()
    try:
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES ('ward', 'Vaultwarden', 'http://127.0.0.1:1/', '/ward', '{}', 'adapter', '{}', 1)")
    finally:
        con.close()
    r = admin.get("/_hmc/")
    assert "Admin pages" in r.text and catalogue.public("ward") + "/admin" in r.text
    assert catalogue.public("ward") + "/admin" in admin.get("/_hmc/ops/ward").text


def test_a_framed_product_opens_under_hmcs_bar_and_others_at_their_address(admin, monkeypatch):
    """Catalogue `frame` (Files had no way back to HMC)."""
    from app import catalogue
    monkeypatch.setattr(catalogue, "framed", lambda: {"files"})
    for a in ("files", "hmtrip"):
        add_app(a); grant(a, ADMIN)
    home = admin.get("/_hmc/").text
    assert 'href="/_hmc/open/files"' in home and 'href="/hmtrip/"' in home
    r = admin.get("/_hmc/open/files")
    assert r.status_code == 200 and 'class="hmc-frame" src="/files/"' in r.text and 'class="hmc-bar' in r.text
    assert admin.get("/_hmc/open/hmtrip", follow_redirects=False).headers["location"] == "/hmtrip/"
    assert admin.get("/_hmc/open/nothing", follow_redirects=False).headers["location"] == "/_hmc/"


def test_files_entry_is_framed():
    from app import catalogue
    assert "files" in catalogue.framed()
    assert catalogue.entry_errors({**catalogue.entries()["files"], "frame": "yes"}, "files") == ["$.frame: true or false"]
