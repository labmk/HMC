"""The home location (docs/architecture.md): a point with a radius as
large as the place is uncertain, a pin below the city, the map under Settings, Location, the
hm/location ref and GET /_hmc/api/location, which never carry the postcode or address text."""
import json

import pytest

from app import appstate, central, db, homemap, places, registry, settings
from test_person_api import _bearer

BERLIN = {"location.country": "DE", "location.city": "Berlin", "location.zip": "", "location.address": "",
          "location.lat": "", "location.lon": "", "timezone": "Europe/Berlin"}


def _con_do(fn):
    con = db.connect()
    try:
        return fn(con)
    finally:
        con.close()


def test_the_radius_follows_the_precision():
    assert places.home({}) == {"precision": "none"}
    de = places.home({"location.country": "DE"})
    assert de["precision"] == "country" and 300_000 < de["radius_m"] < 400_000 and de["city"] is None
    city = places.home(BERLIN)
    assert city["precision"] == "city" and city["radius_m"] == 8000 and round(city["lat"]) == 53
    # A pin alone does not count: a postcode or an address must say the point is closer.
    pinned = BERLIN | {"location.lat": "52.5", "location.lon": "13.4"}
    assert places.home(pinned)["precision"] == "city"
    pc = places.home(pinned | {"location.zip": "10115"})
    assert (pc["precision"], pc["radius_m"], pc["lat"]) == ("postcode", 2000, 52.5)
    ad = places.home(pinned | {"location.zip": "10115", "location.address": "Invented 1"})
    assert ad["precision"] == "address" and ad["radius_m"] == 100
    assert "10115" not in str(ad) and "Invented" not in str(ad)


def test_the_map_is_tiles_and_a_circle_and_its_zoom_fits_the_radius():
    h = places.home(BERLIN)
    svg = homemap.svg(h, (52.51, 13.39))
    assert svg.count("<image") >= 4 and 'class="hmc-map-area"' in svg and 'class="hmc-map-pin"' in svg
    assert 'href="/_hmc/tiles/' in svg and "openstreetmap" not in svg        # the browser asks HMC only
    assert homemap.zoom_for(52.5, 100) > homemap.zoom_for(52.5, 8000) > homemap.zoom_for(52.5, 337_000)
    assert homemap.svg({"precision": "none"}) == ""


def test_a_pin_needs_a_city_and_is_audited(admin):
    r = admin.post("/_hmc/admin/location", data={"country": "DE", "city": "Berlin", "zip": "10115",
                                                  "lat": "52.53", "lon": "13.38", "timezone": "", "currency": "EUR"})
    assert r.status_code == 200, r.text
    assert settings.get("location.lat") == "52.530000"
    assert 'class="hmc-map-svg"' in r.text and "Within 2 km, from the pinned postcode." in r.text
    audit = _con_do(lambda con: [tuple(x) for x in con.execute("SELECT * FROM audit")])
    assert any("52.530000" in str(x) for x in audit) and any("10115" in str(x) for x in audit)
    # No city: the pin goes with it.
    admin.post("/_hmc/admin/location", data={"country": "DE", "city": "", "lat": "52.53", "lon": "13.38",
                                              "timezone": "", "currency": "EUR"})
    assert settings.get("location.lat") == "" and settings.get("location.lon") == ""
    with pytest.raises(ValueError):
        settings.location_check({"location.country": "DE", "location.city": "", "location.lat": "52.5",
                                 "location.lon": "13.4"})


def test_the_ref_and_the_api_carry_the_point_never_the_text(admin):
    admin.post("/_hmc/admin/location", data={"country": "DE", "city": "Berlin", "zip": "10115",
                                              "address": "Invented Street 7", "lat": "52.53", "lon": "13.38",
                                              "timezone": "", "currency": "EUR"})
    ref = _con_do(lambda con: central.ref_fields(central.get_ref(con, "hm/location")))["value"]
    assert ref["precision"] == "address" and ref["timezone"] == "Europe/Berlin"
    tok = _bearer(admin)
    body = admin.get("/_hmc/api/location", headers={"Authorization": f"Bearer {tok}"}).json()
    assert body == ref and set(body) == {"precision", "lat", "lon", "radius_m", "country", "region", "city", "timezone"}
    assert "10115" not in str(body) and "Invented" not in str(body)
    assert admin.get("/_hmc/api/location").status_code == 401


def test_the_city_list_carries_each_city_s_point(admin):
    tok = _bearer(admin)
    d = admin.get("/_hmc/api/geo/cities?country=DE", headers={"Authorization": f"Bearer {tok}"}).json()
    berlin = next(c for c in d["choices"] if c["value"] == "Berlin")
    assert berlin["fills"] == {"timezone": "Europe/Berlin"} and len(berlin["at"]) == 2


def test_tiles_are_cached_admin_only_and_bounded(admin, monkeypatch, tmp_path):
    monkeypatch.setattr(homemap, "CACHE", tmp_path)
    (tmp_path / "5" / "17").mkdir(parents=True)
    (tmp_path / "5" / "17" / "10.png").write_bytes(b"\x89PNG cached")
    calls = []
    monkeypatch.setattr(homemap.urllib.request, "urlopen", lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(OSError("down")))
    r = admin.get("/_hmc/tiles/5/17/10.png")
    assert r.status_code == 200 and r.content == b"\x89PNG cached" and not calls
    assert admin.get("/_hmc/tiles/5/17/11.png").status_code == 502 and calls      # not cached, OSM down
    assert admin.get("/_hmc/tiles/18/0/0.png").status_code == 404
    assert admin.get("/_hmc/tiles/3/8/0.png").status_code == 404                   # x off the world
    admin.cookies.clear()
    assert admin.get("/_hmc/tiles/5/17/10.png", follow_redirects=False).status_code in (302, 303, 401)


def _enrol_with(app, items):
    """An enrolled 2.0 app whose document declares `items` (the stored contract is what is read)."""
    doc = {"contract": "2.0", "app": app, "name": app, "settings": items}
    _con_do(lambda con: con.execute(
        "INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) VALUES (?,?,?,?,?,?,?,?)",
        (app, app, f"http://x/{app}/", f"/{app}", json.dumps(doc), "enrolled", "{}", 0)))


def _state(app):
    def read(con):
        return appstate.state(con, registry.get(con, app))["settings"]
    return _con_do(read)


def test_install_holds_an_app_s_home_setting(admin):
    admin.post("/_hmc/admin/location", data={"country": "DE", "city": "Berlin", "timezone": "", "currency": "EUR"})
    _enrol_with("trip", [
        {"key": "home", "layer": "instance", "type": "location", "ref": "hm/location", "label": "Home"},
        {"key": "tz", "layer": "instance", "type": "enum", "ref": "hm/timezone", "label": "TZ", "choices": ["UTC"]}])
    out = _con_do(lambda con: central.hold_household(con, "admin", "trip"))
    assert out == {"trip/home": "ok", "trip/tz": "ok"} and _state("trip")["home"]["city"] == "Berlin"
    # Already held: left alone.
    assert _con_do(lambda con: central.hold_household(con, "admin", "trip")) == {}


def test_install_holds_an_app_s_costs_setting(admin):
    # contract 1.42: ai/costs is held like hm/location, at install, enroll and update.
    _enrol_with("crunchy", [
        {"key": "ai_costs", "layer": "instance", "type": "costs", "ref": "ai/costs", "label": "Costs"}])
    assert _con_do(lambda con: central.hold_household(con, "admin", "crunchy")) == {"crunchy/ai_costs": "ok"}
    assert "models" in _state("crunchy")["ai_costs"]
    assert _con_do(lambda con: central.hold_household(con, "admin", "crunchy")) == {}


def test_install_holds_an_app_s_theme_setting(admin):
    # 2.70.1: hmbi kept an old theme after the household changed; only a manual link carried hm/theme.
    admin.post("/_hmc/admin/refs/hm/theme", data={"value": "auto"})
    _enrol_with("bi", [
        {"key": "theme", "layer": "instance", "type": "enum", "ref": "hm/theme", "label": "Theme",
         "choices": ["auto", "light", "dark"]}])
    assert _con_do(lambda con: central.hold_household(con, "admin", "bi")) == {"bi/theme": "ok"}
    assert _state("bi")["theme"] == "auto"
    assert _con_do(lambda con: central.hold_household(con, "admin", "bi")) == {}
