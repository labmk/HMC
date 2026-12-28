"""S7a Part D3: catalogue apps on the People page and the launcher (docs/architecture.md).
HMC's record is the grant: nothing is pushed, OIDC reads it as `groups`, the tile follows it."""
import pytest

from conftest import ADMIN, login
from app import access, accounts, appstate, db, oidc, registry, static

OTHER, OTHER_PW = "anna", "linden harbour copper lantern"


def _adapter(app, people, signin="oidc", tile=True, path=True):
    con = db.connect()
    try:
        registry.add_adapter(con, ADMIN, app, app.title(), f"http://h:1/{app}/", f"/{app}" if path else "",
                             {"adapter": app, "signin": signin, "people": people, "tile": tile,
                              "cannot": []}, None)
    finally:
        con.close()


@pytest.fixture
def world(admin):
    con = db.connect()
    try:
        assert accounts.create(con, ADMIN, OTHER, "Anna", OTHER_PW) is None
    finally:
        con.close()
    _adapter("grafana", "role")
    _adapter("ward", "onoff")
    _adapter("zerobyte", "admins", signin="own")
    _adapter("prometheus", "role", path=False)      # a sidecar: no column, no tile
    _adapter("ai", "none", signin="none", tile=False)
    return admin


def _level(c, handle, app, level):
    return c.post(f"/_hmc/people/{handle}/access", data={"app": app, "level": level},
                  follow_redirects=False)


def _apps(c):
    r = c.get("/_hmc/api/apps")
    assert r.status_code == 200, r.text
    return sorted(a["app"] for a in r.json()["apps"])


def _as_other(c):
    c.post("/_hmc/api/logout")
    c.cookies.clear()
    login(c, OTHER, OTHER_PW)


def _granted(app, handle):
    con = db.connect()
    try:
        return oidc.granted(con, app, handle)
    finally:
        con.close()


def test_columns_are_the_routed_apps_with_people(world):
    page = world.get("/_hmc/people").text
    for app in ("grafana", "ward", "zerobyte"):
        assert f':{app}" form="people-access"' in page
    assert ':prometheus"' not in page and ':ai"' not in page


def test_onoff_offers_on_and_stores_user(world):
    page = world.get("/_hmc/people").text
    sel = page.split(f'id="lv-{OTHER}-ward"')[1].split("</select>")[0]
    assert 'value="on"' in sel and 'value="admin"' not in sel
    assert _level(world, OTHER, "ward", "on").status_code == 303
    assert _granted("ward", OTHER) == "user"
    sel = world.get("/_hmc/people").text.split(f'id="lv-{OTHER}-ward"')[1].split("</select>")[0]
    assert 'value="on" selected' in sel
    assert _level(world, OTHER, "ward", "admin").status_code == 409     # not an on/off level


def test_role_is_the_groups_claim_without_a_push(world, monkeypatch):
    monkeypatch.setattr(registry, "fetch_json", lambda *a, **k: pytest.fail("pushed to an adapter"))
    assert _granted("grafana", OTHER) is None
    assert _level(world, OTHER, "grafana", "admin").status_code == 303
    assert _granted("grafana", OTHER) == "admin"
    con = db.connect()
    try:
        assert oidc.person_claims(con, OTHER, "openid groups", "admin")["groups"] == ["admin"]
    finally:
        con.close()
    assert _level(world, OTHER, "grafana", "off").status_code == 303
    assert _granted("grafana", OTHER) is None


def test_tile_follows_the_level(world):
    _level(world, OTHER, "grafana", "user")
    _level(world, OTHER, "ai", "user")              # no column: refused
    _as_other(world)
    assert _apps(world) == ["grafana"]
    home = world.get("/_hmc/").text
    assert 'href="/grafana/"' in home and static.url("icon-sketchy-grafana.svg") in home


def test_a_column_without_a_tile_shows_none(admin):
    _adapter("grafana", "role", tile=False)
    _level(admin, ADMIN, "grafana", "user")
    assert _apps(admin) == []
    assert _granted("grafana", ADMIN) == "user"     # sign-in still works


def test_admins_only_for_hmc_admins(world):
    assert _level(world, OTHER, "zerobyte", "on").status_code == 409
    assert _level(world, ADMIN, "zerobyte", "on").status_code == 303
    assert "zerobyte" in _apps(world)
    con = db.connect()
    try:
        con.execute("UPDATE users SET is_admin=0 WHERE handle=?", (ADMIN,))
        assert access.adapter_level(con, registry.get(con, "zerobyte"), ADMIN) is None
    finally:
        con.close()
    assert "zerobyte" not in _apps(world)
    assert _granted("zerobyte", ADMIN) is None


def _enrol(app, product=None):
    """An enrolled HM app: a row is all HMC reads to decide who may open it."""
    _adapter(app, "role")
    con = db.connect()
    try:
        con.execute("UPDATE apps SET state='enrolled', product=? WHERE app=?", (product, app))
    finally:
        con.close()


@pytest.mark.parametrize("app,product", [("hmchatops", None), ("ops2", "hmchatops")])
def test_chatops_is_for_hmc_admins(world, app, product):
    """A member's level on ChatOps is refused, and one stored before the rule counts for nothing:
    not in the tile list, the token, the app's own people, or on the People page."""
    _enrol(app, product)
    _enrol("hmtrip")
    assert _level(world, OTHER, app, "user").status_code == 409
    assert _level(world, ADMIN, app, "admin").status_code == 303
    assert _level(world, OTHER, "hmtrip", "user").status_code == 303
    con = db.connect()
    try:
        con.execute("INSERT OR REPLACE INTO access(app, handle, level, applied, error, at) "
                    "VALUES (?,?,'admin',1,'',0)", (app, OTHER))
        assert access.level(con, app, OTHER) == "off" and access.level(con, app, ADMIN) == "admin"
        assert access.claim(con, OTHER) == {"hmtrip": "user"} and access.claim(con, ADMIN) == {app: "admin"}
        assert [r["app"] for r in access.visible(con, OTHER)] == ["hmtrip"]
        assert (app, OTHER) not in access.rows(con) and (app, ADMIN) in access.rows(con)
        assert [p["handle"] for p in appstate.people(con, app)] == [ADMIN]
        con.execute("UPDATE users SET is_admin=0 WHERE handle=?", (ADMIN,))
        assert access.level(con, app, ADMIN) == "off" and access.claim(con, ADMIN) == {}
        assert appstate.people(con, app) == []
    finally:
        con.close()
    assert _granted(app, OTHER) is None


def test_disabled_person_loses_the_tile_and_sign_in(world):
    _level(world, OTHER, "grafana", "user")
    con = db.connect()
    try:
        con.execute("UPDATE users SET disabled=1 WHERE handle=?", (OTHER,))
    finally:
        con.close()
    assert _granted("grafana", OTHER) is None


def test_a_product_with_an_icon_shows_it_on_home_and_the_others_a_letter(world):
    """Grafana's tile is the OpenTelemetry mark, Vaultwarden's the
    Bitwarden shield; a product that declares no `icon` keeps its first letter."""
    for app in ("grafana", "ward"):
        _level(world, ADMIN, app, "user" if app == "grafana" else "on")
    _level(world, ADMIN, "zerobyte", "on")
    home = world.get("/_hmc/").text
    tile = lambda app: home.split(f'href="/{app}/"')[1].split("</a>")[0]
    assert f'<img src="{static.url("icon-sketchy-grafana.svg")}"' in tile("grafana")
    assert f'<img src="{static.url("icon-sketchy-vaultwarden.svg")}"' in tile("ward")
    assert "hmc-tile__mono" in tile("zerobyte") and "<img" not in tile("zerobyte")
    assert world.get(static.url("icon-sketchy-grafana.svg")).headers["content-type"].startswith("image/svg+xml")
