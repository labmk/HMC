"""Location, timezone and electricity price (docs/architecture.md 2026-11-05):
picked top down, a city fills the timezone, Ask AI estimates the price from country, city and
postcode and never sees the address, and the native schema says the same."""
import json

from app import appstate, central, db, house, places, settings
from test_menu import API
from test_person_api import H, _bearer
from conftest import section


def _saved(key):
    con = db.connect()
    try:
        return settings.get(key, con)
    finally:
        con.close()


def _tz():
    con = db.connect()
    try:
        return central.ref_fields(central.get_ref(con, "hm/timezone")).get("value", "")
    finally:
        con.close()


def test_places_know_countries_and_their_cities_timezones():
    assert dict(places.countries())["DE"] == "Germany"
    assert places.timezone("DE", "Berlin") == "Europe/Berlin"
    assert places.timezone("US", "Springfield (Illinois)") == "America/Chicago"
    assert places.cities("XX") == {}


def test_a_city_names_its_region_only_to_an_app_that_knows_the_field(admin):
    assert [places.region(*x) for x in (("DE", "Munich"), ("AT", "Vienna"), ("CH", "Zürich"), ("FR", "Paris"))] \
        == ["DE-BY", "AT-9", "CH-ZH", None]
    home = places.home({"location.country": "DE", "location.city": "Munich"})
    assert home["region"] == "DE-BY" and "region" not in places.home({"location.country": "DE"})
    item = [{"key": "home", "layer": "instance", "type": "location", "ref": "hm/location", "label": "Home"}]
    con = db.connect()
    try:
        central.upsert_ref(con, "t", "hm/location", {"value": home}, None)
        for app, minor in (("older", 27), ("newer", 28)):
            con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                        "VALUES (?,?,'http://x.invalid/',?,?,'enrolled','{}',0)",
                        (app, app, "/" + app, json.dumps({"contract": f"2.{minor}", "settings": item})))
            central.create_holding(con, "t", app, "home", "hm/location")
        assert "region" not in appstate.values(con, "older", item)["home"]
        assert appstate.values(con, "newer", item)["home"] == home
    finally:
        con.close()


def test_price_takes_the_bill_s_notation():
    assert settings.check("ai.kwh_price", "38,60 ct") == "0.3860"
    assert settings.check("ai.kwh_price", "0,386") == "0.3860"
    for bad in ("abc", "0", "12"):
        try:
            settings.check("ai.kwh_price", bad)
            raise AssertionError(bad)
        except ValueError:
            pass


def test_location_replaces_the_timezone_fold(admin):
    page = section(admin, "settings")
    assert 'class="hmc-subhead">Location</h' in page and "<summary>Timezone" not in page
    assert 'id="loc-city"' in page and 'id="loc-city" name="city" type="text" value="" list="loc-cities" autocomplete="off"' in page
    assert 'disabled="disabled"' in page                       # nothing set: city and below are off
    assert "Ask AI" in page and "GeoNames" in page


def test_the_language_is_saved_with_the_location(admin):
    lang = lambda: central.ref_fields(central.get_ref(db.connect(), "hm/language")).get("value", "")
    place = {"country": "DE", "city": "Berlin", "currency": "EUR"}
    page = admin.get("/_hmc/settings/household").text
    assert "<details" not in page[page.index("<main"):] and page.index('name="language"') < page.index('name="country"')
    assert admin.post("/_hmc/admin/location", data={**place, "language": "xx"}).status_code == 400
    assert _saved("location.city") == "" and lang() == ""
    assert admin.post("/_hmc/admin/location", data={**place, "language": "de"}).status_code == 200
    assert _saved("location.city") == "Berlin" and lang() == "de"
    r = admin.post("/_hmc/admin/location", data={**place, "city": "Atlantis", "language": "ru"})
    assert r.status_code == 400 and '<option value="ru" selected' in r.text and lang() == "de"
    admin.post("/_hmc/admin/location", data=place)               # a form without it leaves it
    assert lang() == "de"


def test_a_city_sets_the_timezone_and_lower_levels_need_their_parent(admin):
    r = admin.post("/_hmc/admin/location", data={"country": "DE", "city": "Berlin", "timezone": "",
                                                  "currency": "EUR", "kwh_price": "38,60 ct"})
    assert r.status_code == 200, r.text
    assert _saved("location.city") == "Berlin" and _tz() == "Europe/Berlin"
    assert _saved("ai.kwh_price") == "0.3860" and _saved("ai.kwh_price_as_of")
    # A manual timezone wins over the city's.
    admin.post("/_hmc/admin/location", data={"country": "DE", "city": "Berlin", "timezone": "Europe/Vienna",
                                              "currency": "EUR", "kwh_price": "0.386"})
    assert _tz() == "Europe/Vienna"
    # Top down: a postcode with no city is dropped with it; a city off the list is refused.
    admin.post("/_hmc/admin/location", data={"country": "DE", "city": "", "zip": "10115",
                                              "timezone": "Europe/Vienna", "currency": "EUR"})
    assert _saved("location.zip") == "" and _saved("location.city") == ""
    r = admin.post("/_hmc/admin/location", data={"country": "DE", "city": "Atlantis", "timezone": "",
                                                  "currency": "EUR"})
    assert r.status_code == 400 and "choose one of Germany" in r.text


def test_a_new_country_drops_the_old_city_with_javascript_off(admin):
    admin.post("/_hmc/admin/location", data={"country": "DE", "city": "Berlin", "zip": "10115",
                                              "address": "Invented 1", "timezone": "Europe/Berlin", "currency": "EUR"})
    r = admin.post("/_hmc/admin/location", data={"country": "FR", "city": "Berlin", "zip": "10115",
                                                  "address": "Invented 1", "timezone": "Europe/Berlin", "currency": "EUR"})
    assert r.status_code == 200
    assert _saved("location.country") == "FR" and _saved("location.city") == "" and _saved("location.address") == ""


def test_the_address_is_audited_with_its_text(admin):
    # Reversed 2026-11-05 (docs/architecture.md): the operator wants the value shown.
    admin.post("/_hmc/admin/location", data={"country": "DE", "city": "Berlin", "zip": "10115",
                                              "address": "Invented Street 7", "timezone": "Europe/Berlin", "currency": "EUR"})
    con = db.connect()
    try:
        rows = [tuple(r) for r in con.execute("SELECT * FROM audit")]
    finally:
        con.close()
    assert any("Invented Street 7" in str(r) for r in rows)


def test_ask_ai_fills_the_field_unsaved_and_never_sends_the_address(admin, monkeypatch):
    seen = []

    def fake(system, user, schema):
        seen.append(user)
        return {"price": 0.391, "basis": "Invented tariff survey, 2026."}
    monkeypatch.setattr(house, "providers", lambda con, timeout=0: [("stub (local)", fake)])
    r = admin.post("/_hmc/admin/location/ask-price", data={
        "country": "DE", "city": "Berlin", "zip": "10115", "address": "Invented Street 7",
        "timezone": "Europe/Berlin", "currency": "EUR", "kwh_price": "0.30"})
    assert r.status_code == 200, r.text
    assert 'value="0.3910"' in r.text and "Not saved" in r.text and 'value="Invented Street 7"' in r.text
    assert "Berlin" in seen[0] and "10115" in seen[0] and "Invented" not in seen[0]
    assert _saved("ai.kwh_price") != "0.3910"


def test_ask_ai_says_when_no_model_answers(admin, monkeypatch):
    monkeypatch.setattr(house, "providers", lambda con, timeout=0: [])
    r = admin.post("/_hmc/admin/location/ask-price", data={"country": "DE", "currency": "EUR"})
    assert r.status_code == 400 and "Ask AI:" in r.text


def test_native_schema_cities_put_and_ask(admin, monkeypatch):
    tok = _bearer(admin)
    sc = {s["key"]: s for s in admin.get(API + "settings/schema", headers=H(tok)).json()["settings"]}
    assert sc["location_country"]["choices_labels"]["DE"] == "Germany"
    assert sc["location_city"]["depends_on"] == "location_country" and "{location_country}" in sc["location_city"]["choices_url"]
    assert sc["location_address"]["depends_on"] == "location_zip"
    act = sc["ai_kwh_price"]["action"]
    assert act["url"] == "/_hmc/api/settings/kwh-price/ask" and "location_address" not in act["sends"]
    assert sc["ai_kwh_price_as_of"]["layer"] == "deploy"
    choices = admin.get("/_hmc/api/geo/cities?country=de", headers=H(tok)).json()["choices"]
    assert {"value": "Berlin", "fills": {"timezone": "Europe/Berlin"}} in [{k: c[k] for k in ("value", "fills")} for c in choices]
    r = admin.put(API + "settings/config", headers=H(tok), json={"location_zip": {"value": "10115"}})
    assert r.status_code == 400 and "needs city" in r.json()["error"]
    r = admin.put(API + "settings/config", headers=H(tok), json={"ai_kwh_price_as_of": {"value": "2020-01-01"}})
    assert r.status_code == 400
    r = admin.put(API + "settings/config", headers=H(tok), json={
        "location_country": {"value": "DE"}, "location_city": {"value": "Munich"},
        "ai_kwh_price": {"value": "0,386"}})
    assert r.status_code == 200, r.text
    assert r.json()["values"]["ai_kwh_price"]["value"] == "0.3860" and _tz() == "Europe/Berlin"
    seen = []
    monkeypatch.setattr(house, "providers", lambda con, timeout=0: [
        ("stub", lambda s, u, sc: seen.append(u) or {"price": 0.4, "basis": "x"})])
    r = admin.post("/_hmc/api/settings/kwh-price/ask", headers=H(tok), json={"location_city": "Berlin"})
    assert r.status_code == 200 and r.json()["value"] == "0.4000" and "EUR/kWh" in r.json()["note"]
    assert "Berlin" in seen[0]
