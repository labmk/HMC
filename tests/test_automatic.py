"""Automatic (models.settle): a row on it has the cheapest model that passed for what the app reads, from a held
key, never a cloud one under local only; a person's choice stays. trip reads finance, bi documents."""
import json

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import db, house, modelcat, models, modeltest, retire, settings
from test_models import OLLAMA, _enroll, _form, _post, _remember_client, _start  # noqa: F401  (fixtures)

def _between(page, start, end):
    return page.split(start, 1)[1].split(end, 1)[0]


P, F = "text.extract", "text.extract@finance"
API = "/_hmc/api/"
LETTERS, NUMBERS = ("anthropic", "claude-letters"), ("openai", "gpt-numbers")


def _reads(con, app, kind):
    doc = json.loads(con.execute("SELECT contract FROM apps WHERE app=?", (app,)).fetchone()["contract"])
    con.execute("UPDATE apps SET contract=? WHERE app=?", (json.dumps({**doc, "ai": {**doc["ai"], "reads": kind}}), app))


def _result(who, function, score=1.0):
    return {"provider": who[0], "id": who[1], "function": function, "test": "t", "score": score, "jobs": 8, "unusable": 0,
            "tokens_in": 1000, "tokens_out": 200, "seconds": 2.0, "at": "2031-01-02"}


@pytest.fixture
def house_(admin, monkeypatch):
    keys = {"anthropic", "openai"}
    monkeypatch.setattr(house, "key", lambda con, p: "synthetic" if p in keys else None)
    trip = _start("trip", {P: ["ollama", "openai", "anthropic"]})
    bi = _start("bi", {P: ["ollama", "openai", "anthropic"]})
    _enroll(trip)
    _enroll(bi)
    con = db.connect()
    settings.put(con, "t", "ai.ollama", OLLAMA)
    for (b, m), price in ((LETTERS, 0.1), (NUMBERS, 1.0)):
        con.execute("INSERT INTO models_catalogue(model, backend, purposes_json, price_in, price_out, price_unit) VALUES (?,?,?,?,?,?)",
                    (m, b, json.dumps([P]), price, price * 5, "USD per 1M tokens"))
    _reads(con, "trip", "finance")
    modeltest.take(con, [_result(LETTERS, P), _result(NUMBERS, P), _result(LETTERS, F, 0.6), _result(NUMBERS, F)])
    assert _post("/_hmc/admin/models", _form({P: ("auto", "", False)})).status_code == 200
    yield type("H", (), {"con": con, "trip": trip, "bi": bi, "keys": keys})
    con.close()


def _now(app):
    v = app.values[f"ai_{P.replace('.', '_')}"]["value"]
    return v["backend"], v["model"]


def test_each_app_gets_the_model_that_passed_for_what_it_reads(house_):
    con = house_.con
    assert _now(house_.bi) == LETTERS and _now(house_.trip) == NUMBERS
    assert models.current(con)[P]["auto"] and models.overrides(con) == {}
    assert set(modelcat.users(con, *NUMBERS)) == {"trip: text.extract"}       # not removable while trip has it
    assert models.settle(con) == []                                           # nothing new: nothing written
    modeltest.take(con, [_result(LETTERS, P), _result(LETTERS, F)])
    assert models.settle(con) == [] and _now(house_.trip) == LETTERS          # back with the household
    _reads(con, "trip", "recipes")                                            # a word HMC does not know: documents
    models.settle(con)
    assert _now(house_.trip) == LETTERS


def test_a_lost_key_moves_the_row_and_no_result_keeps_it(house_):
    con = house_.con
    house_.keys.discard("anthropic")
    models.settle(con)
    assert _now(house_.bi) == NUMBERS
    house_.keys.clear()
    modeltest.take(con, [])
    assert models.settle(con) == [] and _now(house_.bi) == NUMBERS


def test_local_only_never_takes_a_cloud_model(house_):
    con = house_.con
    assert _post("/_hmc/admin/models", _form({P: ("auto", "", True)})).status_code == 200
    assert models.current(con)[P]["value"]["backend"] == "none" and _now(house_.trip)[0] == "none"
    modeltest._keep(con, models.QWEN25, "ollama", P, modeltest.exam_id(P), {**_result(LETTERS, P)}, 2**31)
    models.settle(con)
    assert _now(house_.bi) == ("ollama", models.QWEN25) == _now(house_.trip)


def test_a_persons_choice_ends_it_and_is_never_moved(house_):
    con = house_.con
    for who, rows in ((house_.bi, {P: (*NUMBERS, False)}), (house_.bi, {P: (*LETTERS, False)})):
        assert _post("/_hmc/admin/models", _form(rows)).status_code == 200
        assert not models.current(con)[P]["auto"] and _now(who) == rows[P][:2] == _now(house_.trip)
    modeltest.take(con, [_result(NUMBERS, P)])
    assert models.settle(con) == [] and _now(house_.bi) == LETTERS
    # the model in use, picked by name, is a choice too
    _post("/_hmc/admin/models", _form({P: ("auto", "", False)}))
    _post("/_hmc/admin/models", _form({P: (*NUMBERS, False)}))
    assert not models.current(con)[P]["auto"]


def test_one_app_on_automatic_beside_a_fixed_household(house_, admin):
    con = house_.con
    _post("/_hmc/admin/models", _form({P: (*LETTERS, False)}))
    word = P.replace(".", "-")
    r = admin.put(API + f"models/choices/{word}/trip", json={"choice": "auto", "local_only": False})
    assert r.status_code == 200 and r.json()["facts"]["choice"] == "automatic", r.text
    assert _now(house_.trip) == NUMBERS and _now(house_.bi) == LETTERS
    form = {f["key"]: f for n in admin.get(API + "menu/models/apps").json()["children"] if n["id"].endswith(word)
            for f in n["actions"][0]["form"]}
    assert form["choice"]["choices"][:2] == ["default", "auto"]
    admin.put(API + f"models/choices/{word}/trip", json={"choice": "default", "local_only": False})
    assert _now(house_.trip) == LETTERS and con.execute("SELECT COUNT(*) FROM ai_auto").fetchone()[0] == 0


def test_the_client_api_switches_it_beside_the_value(house_, admin):
    word = P.replace(".", "-")
    get = lambda: {k: v["value"] for k, v in admin.get(API + "models/config").json()["values"].items()}   # noqa: E731
    put = lambda **b: admin.put(API + "models/config", json={k: {"value": v} for k, v in b.items()})       # noqa: E731
    assert get()[f"{word}-auto"] is True and get()[word]["model"] == LETTERS[1] and "ocr-auto" not in get()
    whole = {k: v for k, v in get().items()}
    assert put(**whole).status_code == 200 and get() == whole                 # a whole form sent back changes nothing
    assert put(**{f"{word}-auto": False}).status_code == 200 and get()[word]["model"] == LETTERS[1]
    assert put(**{f"{word}-auto": True}).status_code == 200 and get()[f"{word}-auto"] is True
    assert put(**{word: {"backend": NUMBERS[0], "model": NUMBERS[1]}}).status_code == 200
    assert get()[f"{word}-auto"] is False and get()[word]["model"] == NUMBERS[1]
    assert put(**{"ocr-auto": True}).status_code == 400 and put(**{f"{word}-auto": "yes"}).status_code == 400


def test_a_tier_puts_its_cloud_rows_on_automatic_and_leaves_the_local_ones(house_):
    con = house_.con
    models.apply_tier(con, "t", "light", OLLAMA)
    rows = models.current(con)
    assert [p for p in models.PURPOSES if rows[p]["auto"]] == ["vision.extract"] and rows[P]["value"]["backend"] == "ollama"
    models.apply_tier(con, "t", "external", "")
    rows = models.current(con)
    assert {p for p in models.PURPOSES if rows[p]["auto"]} == {"text.extract", "text.label", "text.ask", "vision.extract"}
    assert _now(house_.trip) == NUMBERS and models.custom(con) == set()


def test_a_model_that_ends_is_left_before_its_day(house_):
    con = house_.con
    retire.note(con, "t", *LETTERS, "2031-06-01")
    models.settle(con)
    assert _now(house_.bi) == NUMBERS


def test_the_page_offers_it_and_names_the_model_behind_it(house_):
    page = web._models_fold(house_.con)
    cell = lambda who: _between(page, f'id="mg-{who}-text-extract"', "</div>")   # noqa: E731
    assert '<option value="auto|" selected>Automatic</option>' in cell("household") and "anthropic claude-letters" in cell("household")
    assert "openai gpt-numbers" in cell("app-trip") and "anthropic claude-letters" in cell("app-bi")
    assert 'value="auto|"' not in _between(page, 'id="mg-household-ocr"', "</div>")
