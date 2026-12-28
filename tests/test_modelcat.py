"""The model catalogue and its three ratings (docs/architecture.md#339): the rows the
code seeds, capability and privacy per row, the cost of 1000 jobs in the household currency
(never 0 for what was not measured, never converted between currencies), the price form."""
import json

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import appstate, central, db, modelcat, models, settings
from conftest import section


def _con():
    return db.connect()


def _hold_key(con):
    con.execute("INSERT OR REPLACE INTO refs(id, kind, fields_json, secret_fp, updated_at) VALUES (?,?,?,?,?)",
                ("llm/openai", "llm", "{}", central.fp("sk-synthetic-fixture"), 1))


def _row(v, model):
    return next(r for r in v["rows"] if r["model"] == model)


# --- the arithmetic ---------------------------------------------------------------------------

def test_local_cost_is_seconds_times_watts_times_the_tariff_for_1000_jobs():
    cost, why = modelcat.local_cost(2.0, 100.0, 0.36)    # 2 s x 100 W = 200 J = 0.0000556 kWh
    assert why == "" and cost == pytest.approx(2.0 * 100 * 0.36 / 3.6e6 * 1000)
    assert cost == pytest.approx(0.02)


def test_a_local_row_without_a_measurement_is_not_measured_never_zero():
    assert modelcat.local_cost(None, 50.0, 0.386) == (None, "not measured")
    assert modelcat.local_cost(0.166, None, 0.386) == (None, "not measured")
    assert modelcat.local_cost(0.166, 0, 0.386) == (None, "not measured")


def test_an_unset_tariff_is_not_set_not_zero():
    assert modelcat.local_cost(0.166, 40.0, None) == (None, "not set")
    assert modelcat.local_cost(0.166, 40.0, 0) == (None, "not set")


def test_cloud_cost_is_price_times_typical_tokens_for_1000_jobs():
    i, o = modelcat.TOKENS["text.extract"]
    cost, why = modelcat.cloud_cost(0.40, 1.60, "USD per 1M tokens", "text.extract", "USD")
    assert why == "" and cost == pytest.approx((0.40 * i + 1.60 * o) / 1e6 * 1000)


def test_a_price_in_another_currency_is_not_converted():
    cost, why = modelcat.cloud_cost(0.40, 1.60, "USD per 1M tokens", "text.extract", "EUR")
    assert cost is None and "priced in USD" in why and "EUR" in why
    assert modelcat.cloud_cost(None, None, "", "text.extract", "EUR") == (None, "no price")
    assert modelcat.cloud_cost(1, 1, "EUR per 1M tokens", "ocr", "EUR")[0] is None   # no typical job


def test_money_and_parsing():
    assert modelcat.money(12.3456, "EUR") == "€12.35" and modelcat.money(0.00107, "USD") == "$0.00107"
    assert modelcat.parse_price("0,40") == 0.4
    for bad in ("", "abc", "-1", "5000"):
        with pytest.raises(ValueError):
            modelcat.parse_price(bad)


# --- the rows ---------------------------------------------------------------------------------

def test_the_table_is_seeded_from_the_models_constants(admin):
    con = _con()
    try:
        v = modelcat.view(con)
    finally:
        con.close()
    names = {r["model"] for r in v["rows"]}
    assert {models.SIGLIP2, models.CLIP, models.PPOCR, models.TESSERACT, models.QWEN3, models.QWEN25,
            models.VLM, models.CLOUD_TEXT, models.CLOUD_VISION} <= names
    ocr = _row(v, models.PPOCR)
    assert ocr["privacy"] == "on this host" and ocr["capability"]["ocr"].startswith("0.23 CER, 2026-")
    assert _row(v, models.SIGLIP2)["capability"]["embed.image"].startswith("0.71 en / 0.70 ru P@10")
    assert _row(v, models.QWEN3)["capability"]["text.ask"].startswith("8.4-9.1 tok/s")
    assert _row(v, models.VLM)["capability"]["vision.describe"] == "unmeasured"
    assert _row(v, models.CLOUD_TEXT)["capability"]["text.extract"] == "unmeasured"


def test_a_cloud_row_without_a_key_is_listed_as_no_key_and_off(admin):
    con = _con()
    try:
        row = _row(modelcat.view(con), models.CLOUD_TEXT)
        assert row["key"] == "no key" and row["privacy"] == "off"
        _hold_key(con)
        row = _row(modelcat.view(con), models.CLOUD_TEXT)
        assert row["key"] == "" and row["privacy"] == "cloud, key held"
        assert _row(modelcat.view(con), models.QWEN3)["privacy"] == "on this host"
    finally:
        con.close()


def test_local_cost_in_the_view_follows_the_measurements_and_the_tariff(admin):
    con = _con()
    try:
        settings.put(con, "t", "ai.kwh_price", "0.36")
        v = modelcat.view(con)
        assert _row(v, models.SIGLIP2)["cost"]["embed.image"] == (None, "not measured")   # s/job, no watts
        con.execute("UPDATE models_catalogue SET watts=100, watts_source='declared' WHERE model=?", (models.SIGLIP2,))
        cost, why = _row(modelcat.view(con), models.SIGLIP2)["cost"]["embed.image"]
        assert why == "" and cost == pytest.approx(0.166 * 100 * 0.36 / 3.6e6 * 1000)
        settings.put(con, "t", "ai.kwh_price", "")
        assert _row(modelcat.view(con), models.SIGLIP2)["cost"]["embed.image"] == (None, "not set")
    finally:
        con.close()


def test_the_seeded_prices_are_usd_estimates_and_a_currency_change_asks_for_new_ones(admin):
    con = _con()
    try:
        row = _row(modelcat.view(con), models.CLOUD_TEXT)
        assert row["price_currency"] == "USD" and row["price_as_of"] == "2026-11-06"
        assert row["cost"]["text.extract"][0] is None      # the household currency is EUR
        assert "enter a price in EUR" in row["cost"]["text.extract"][1]
        settings.put(con, "t", "ai.currency", "USD")
        assert _row(modelcat.view(con), models.CLOUD_TEXT)["cost"]["text.extract"][0] > 0
    finally:
        con.close()


def test_seeding_again_keeps_what_the_household_owns(admin):
    con = _con()
    try:
        con.execute("UPDATE models_catalogue SET price_in=9, watts=77 WHERE model=?", (models.CLOUD_TEXT,))
        con.execute("UPDATE models_catalogue SET watts=77 WHERE model=?", (models.QWEN3,))
        con.execute("UPDATE models_catalogue SET capability_json='{}' WHERE model=?", (models.PPOCR,))
        modelcat.init(con)
        r = con.execute("SELECT price_in FROM models_catalogue WHERE model=?", (models.CLOUD_TEXT,)).fetchone()
        assert r["price_in"] == 9
        assert con.execute("SELECT watts FROM models_catalogue WHERE model=?", (models.QWEN3,)).fetchone()[0] == 77
        assert "CER" in con.execute("SELECT capability_json FROM models_catalogue WHERE model=?", (models.PPOCR,)).fetchone()[0]
        assert con.execute("SELECT count(*) FROM models_catalogue").fetchone()[0] == len(modelcat.SEED)
    finally:
        con.close()


# --- the page and the price form --------------------------------------------------------------

def test_the_models_fold_renders_the_catalogue_without_script(admin):
    page = section(admin, "settings")
    assert "<summary>Catalogue" in page and "10 models, 0 in use, 2 no key" in page
    for m in (models.PPOCR, models.QWEN3, models.CLOUD_TEXT):
        assert m in page
    assert "Cost per 1000 jobs: not measured" in page and "no key" in page
    assert "seeded estimate" in page and "Cloud: typical tokens" in page
    assert "priced in USD" in page             # household currency is EUR: asked for again
    # one form per cloud row: a drilled-in row is its own page and must carry its own Save
    assert page.count('action="/_hmc/admin/models/prices"') == page.count("Save price</button>") == 2


def test_saving_a_price_stores_it_in_the_household_currency_and_audits(admin):
    m = models.CLOUD_TEXT
    r = admin.post("/_hmc/admin/models/prices", data={f"in:{m}": "0,35", f"out:{m}": "1.40", f"asof:{m}": ""})
    assert r.status_code == 200 and "Prices saved." in r.text
    con = _con()
    try:
        row = con.execute("SELECT * FROM models_catalogue WHERE model=?", (m,)).fetchone()
        assert (row["price_in"], row["price_out"]) == (0.35, 1.4) and row["price_unit"].startswith("EUR ")
        assert row["price_as_of"] == __import__("time").strftime("%Y-%m-%d")   # unchanged date: dated today
        assert _row(modelcat.view(con), m)["cost"]["text.extract"][0] > 0
        assert con.execute("SELECT count(*) FROM audit WHERE action='model-price-set' AND target=?", (m,)).fetchone()[0] == 1
        # the other cloud row, left blank, is untouched
        other = con.execute("SELECT * FROM models_catalogue WHERE model=?", (models.CLOUD_VISION,)).fetchone()
        assert other["price_unit"].startswith("USD ")
    finally:
        con.close()


def test_a_bad_price_is_refused_and_keeps_what_was_typed(admin):
    m = models.CLOUD_TEXT
    r = admin.post("/_hmc/admin/models/prices", data={f"in:{m}": "abc", f"out:{m}": "1", f"asof:{m}": ""})
    assert r.status_code == 400 and "a price per million tokens" in r.text and 'value="abc"' in r.text
    r = admin.post("/_hmc/admin/models/prices", data={f"in:{m}": "1", f"out:{m}": "", f"asof:{m}": ""})
    assert r.status_code == 400 and "both" in r.text
    r = admin.post("/_hmc/admin/models/prices", data={f"in:{m}": "1", f"out:{m}": "2", f"asof:{m}": "yesterday"})
    assert r.status_code == 400 and "YYYY-MM-DD" in r.text


def test_the_price_form_needs_an_admin_and_changes_no_purpose(client):
    r = client.post("/_hmc/admin/models/prices", data={}, follow_redirects=False)
    assert r.status_code in (303, 401, 403)


def test_costs_per_job_go_to_apps_and_unmeasured_is_never_zero(admin):
    # contract 1.42: HMCrunchy shows what a report will cost, from HMC's figures.
    con = _con()
    try:
        settings.put(con, "t", "ai.kwh_price", "0.30")
        con.execute("UPDATE models_catalogue SET s_per_job=12, watts=150 WHERE model=? AND backend='ollama'",
                    (models.QWEN3,))
        v = modelcat.costs_value(con)
        assert v["currency"] == "EUR" and v["kwh_price"] == 0.30
        cloud = v["models"][f"openai/{models.CLOUD_TEXT}"]["text.ask"]
        assert cloud["cloud"] and cloud["currency"] == "USD" and cloud["per_job"] > 0   # named, not converted
        local = v["models"][f"ollama/{models.QWEN3}"]["text.ask"]
        assert local["kwh_per_job"] == pytest.approx(12 * 150 / 3.6e6)
        assert local["per_job"] == pytest.approx(local["kwh_per_job"] * 0.30) and local["currency"] == "EUR"
        unmeasured = [c for per in v["models"].values() for c in per.values() if not c["cloud"] and "kwh_per_job" not in c]
        assert unmeasured and all(c["per_job"] is None and c["why"] for c in unmeasured)
        assert not any(k.startswith("none/") for k in v["models"])
        # Held by an app: the app reads the figures from its state, and the ref moves only on a change.
        doc = {"contract": "2.0", "app": "crunchy", "name": "crunchy", "settings": [
            {"key": "ai_costs", "layer": "instance", "type": "costs", "ref": "ai/costs", "label": "Costs"}]}
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES ('crunchy','crunchy','http://x/crunchy/','/crunchy',?,'enrolled','{}',0)", (json.dumps(doc),))
        modelcat.push_costs(con, "t")
        central.create_holding(con, "t", "crunchy", "ai_costs", "ai/costs")

        def read():
            return appstate.state(con, con.execute("SELECT * FROM apps WHERE app='crunchy'").fetchone())["settings"]["ai_costs"]
        assert read() == v
        stamp = con.execute("SELECT updated_at FROM refs WHERE id='ai/costs'").fetchone()[0]
        con.execute("UPDATE refs SET updated_at=updated_at-100 WHERE id='ai/costs'")
        modelcat.push_costs(con, "t")                               # nothing changed: the ref is not rewritten
        assert con.execute("SELECT updated_at FROM refs WHERE id='ai/costs'").fetchone()[0] == stamp - 100
        settings.put(con, "t", "ai.kwh_price", "0.40")
        modelcat.push_costs(con, "t")
        assert read()["models"][f"ollama/{models.QWEN3}"]["text.ask"]["per_job"] == pytest.approx(
            12 * 150 / 3.6e6 * 0.40)
    finally:
        con.close()
