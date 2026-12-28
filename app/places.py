"""The Location picker's countries and cities (docs/architecture.md).

app/geo/places.tsv, built from GeoNames by tools/places-build, read once on first use. Offline on
purpose: no geocoder sees the household's address, and the picker works with the network down.
A city is stored as its shown text, unique inside its country; its timezone fills hm/timezone.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / "geo" / "places.tsv"
ATTRIBUTION = "Places: GeoNames, CC BY 4.0"


@lru_cache(maxsize=1)
def _load() -> tuple[dict[str, str], dict[str, dict[str, str]], dict, dict[tuple[str, str], str]]:
    countries: dict[str, str] = {}
    cities: dict[str, dict[str, str]] = {}
    points: dict = {}       # (code, "") -> (lat, lon, radius m); (code, city) -> (lat, lon)
    regions: dict[tuple[str, str], str] = {}
    for line in DATA.read_text(encoding="utf-8").splitlines():
        f = line.split("\t")
        if f[0] == "C":
            countries[f[1]] = f[2]
            if f[3]:
                points[(f[1], "")] = (float(f[3]), float(f[4]), int(f[5]))
        elif f[0] == "P":
            cities.setdefault(f[1], {})[f[2]] = f[3]
            points[(f[1], f[2])] = (float(f[4]), float(f[5]))
            if f[6:] and f[6]:
                regions[(f[1], f[2])] = f[6]
    return countries, cities, points, regions


def countries() -> list[tuple[str, str]]:
    """[(code, name)] sorted by name."""
    return list(_load()[0].items())


def country_name(code: str) -> str:
    return _load()[0].get(code, code)


def cities(code: str) -> dict[str, str]:
    """{shown city: IANA timezone} of one country, alphabetical; {} for an unknown code."""
    return _load()[1].get(code, {})


def timezone(code: str, city: str) -> str | None:
    return cities(code).get(city)


def point(code: str, city: str = "") -> tuple | None:
    """A city's (lat, lon), or with no city the country's (lat, lon, radius m): its capital and
    a disc of its area. None for a country without one (eight, Antarctica among them)."""
    return _load()[2].get((code, city))


def region(code: str, city: str) -> str | None:
    """A city's ISO 3166-2 region (contract 2.28), None where the table has none."""
    return _load()[3].get((code, city))


# --- the home location (docs/architecture.md) --------------------------------------------

# How far the true place may be from the point, per level. Below the city the point is the
# operator's pin: a postcode or an address without one is no closer than its city.
RADIUS = {"city": 8000, "postcode": 2000, "address": 100}


def home(v: dict) -> dict:
    """The Location of contract 1.35 §6 from settings values (location.*, timezone): a point, a
    radius and the precision. Never the postcode or address text, which stay in HMC."""
    cc, city = v.get("location.country", ""), v.get("location.city", "")
    pin = (v.get("location.lat", ""), v.get("location.lon", ""))
    out: dict = {"precision": "none"}
    if city and point(cc, city):
        lat, lon = point(cc, city)
        out = {"precision": "city", "lat": lat, "lon": lon, "radius_m": RADIUS["city"]}
        if all(pin) and (v.get("location.address") or v.get("location.zip")):
            level = "address" if v.get("location.address") else "postcode"
            out = {"precision": level, "lat": float(pin[0]), "lon": float(pin[1]), "radius_m": RADIUS[level]}
    elif cc and point(cc):
        lat, lon, r = point(cc)
        out = {"precision": "country", "lat": lat, "lon": lon, "radius_m": r}
    if out["precision"] != "none":
        out |= {"country": cc, "city": city or None, "timezone": v.get("timezone") or None}
        if region(cc, city):
            out["region"] = region(cc, city)
    return out


# --- the electricity price, asked of the household's text model ------------------------------

PRICE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["price", "basis"],
                "properties": {"price": {"type": "number"}, "basis": {"type": "string"}}}
PRICE_SYSTEM = ("You estimate household electricity tariffs. Answer with the average price a household "
                "pays per kWh, all taxes, levies and network fees included, as a plain number in the "
                "currency asked, and one short sentence on what the figure rests on (source and year).")


def price_question(country: str, city: str, zip_: str, currency: str) -> str:
    """The user turn. Country, city and postcode only: the full address never leaves HMC
    (docs/architecture.md), and nothing else about the household is in it."""
    where = ", ".join(x for x in (zip_ and f"postcode {zip_}", city, country_name(country)) if x)
    return f"Average household electricity price per kWh in {where or 'the world'}, in {currency}."


def ask_price(provs: list, country: str, city: str, zip_: str, currency: str) -> tuple[float, str, str]:
    """(price per kWh, basis, model label). Raises house.Unavailable when no model answers or the
    answer is not a plausible price. Blocking: the caller runs it off the event loop."""
    from . import house
    d, label = house.ask(provs, PRICE_SYSTEM, price_question(country, city, zip_, currency), PRICE_SCHEMA)
    price = d.get("price")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not 0 < price <= 10:
        raise house.Unavailable(f"{label} gave no plausible price ({price!r})")
    return float(price), str(d.get("basis") or "")[:300], label
