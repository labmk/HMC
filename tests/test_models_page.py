"""Models as a full page with a catalogue you filter, sort, trim and add to
(docs/architecture.md)."""
import json
import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import db, modelcat, modelreview, models, pages
from conftest import section


def _con():
    return db.connect()


def _use(con, purpose, backend, model):
    models.save(con, "t", {purpose: {"backend": backend, "model": model}}, {purpose: False})


def _ids(rows):
    return [r["model"] for r in rows]


# --- 1. a full page -----------------------------------------------------------------------------

def test_models_is_a_page_of_its_own(admin):
    """hmkit 7.31.0: a menu node is a page, so Models is a row and its page needs no mark of its own."""
    assert 'data-node="settings/models"' in admin.get("/_hmc/settings").text
    page = admin.get("/_hmc/settings/models").text
    assert "<h1>Models</h1>" in page and 'href="/_hmc/settings"' in page and 'id="m-tier"' in page
    css = open("app/static/primitives.css").read()
    assert "width: min(36rem" not in css and ".drill" not in css


# --- 2. filters and sort -----------------------------------------------------------------------

def test_filters_keep_the_rows_asked_for(admin):
    con = _con()
    try:
        v = modelcat.view(con)
    finally:
        con.close()
    decl = {"ocr": ["trip"], "text.ask": ["bi"]}
    local = pages.catalogue_filter(v, decl, {"where": "local"})
    assert local and all(not r["cloud"] for r in local)
    cloud = pages.catalogue_filter(v, decl, {"where": "cloud"})
    assert set(_ids(cloud)) == {models.CLOUD_TEXT, models.CLOUD_VISION}
    assert _ids(pages.catalogue_filter(v, decl, {"where": "onnx", "purpose": "ocr"})) == [models.PPOCR, models.TESSERACT]
    trip = pages.catalogue_filter(v, decl, {"app": "trip"})
    assert set(_ids(trip)) == {models.PPOCR, models.TESSERACT}
    assert all("text.ask" in r["purposes"] for r in pages.catalogue_filter(v, decl, {"app": "bi"}))


def test_sort_by_price_and_cost_puts_the_unpriced_last(admin):
    con = _con()
    try:
        con.execute("UPDATE models_catalogue SET price_unit='EUR per 1M tokens', price_in=5, price_out=5 WHERE model=?",
                    (models.CLOUD_VISION,))
        con.execute("UPDATE models_catalogue SET price_unit='EUR per 1M tokens', price_in=0.1, price_out=0.2 WHERE model=?",
                    (models.CLOUD_TEXT,))
        v = modelcat.view(con)
    finally:
        con.close()
    by_price = _ids(pages.catalogue_filter(v, {}, {"where": "cloud", "sort": "price"}))
    assert by_price == [models.CLOUD_TEXT, models.CLOUD_VISION]
    by_cost = _ids(pages.catalogue_filter(v, {}, {"purpose": "text.ask", "sort": "cost"}))
    assert by_cost[0] == models.CLOUD_TEXT        # the only text.ask row with a cost; the rest unmeasured
    assert set(by_cost[1:]) == {models.QWEN3, models.QWEN25}


def test_the_filter_is_a_get_form_and_a_filtered_page_says_how_many(admin):
    page = admin.get("/_hmc/settings/models", params={"where": "cloud", "sort": "price"}).text
    assert 'method="get" action="/_hmc/settings/models#mc-filter"' in page
    assert "2 of 10 models" in page and "Show all" in page
    assert '<option value="cloud" selected>Cloud</option>' in page


# --- 3. remove -----------------------------------------------------------------------------------

def test_remove_hides_a_model_for_good_and_audits(admin):
    r = admin.post("/_hmc/admin/models/remove", data={"backend": "ollama", "model": models.QWEN25})
    assert r.status_code == 200 and f"{models.QWEN25} removed from the catalogue." in r.text
    con = _con()
    try:
        assert models.QWEN25 not in _ids(modelcat.view(con)["rows"])
        modelcat.init(con)                       # the seed at the next start does not bring it back
        assert models.QWEN25 not in _ids(modelcat.view(con)["rows"])
        assert (models.QWEN25, "ollama") not in modelreview.catalogue(con)
        assert con.execute("SELECT count(*) FROM audit WHERE action='models.catalogue-remove'").fetchone()[0] == 1
    finally:
        con.close()


def test_a_model_in_use_is_not_removed(admin):
    con = _con()
    try:
        _use(con, "text.ask", "ollama", models.QWEN3)
    finally:
        con.close()
    page = section(admin, "settings")
    assert f'aria-label="Remove {models.QWEN3}"' not in page and f'aria-label="Remove {models.QWEN25}"' in page
    r = admin.post("/_hmc/admin/models/remove", data={"backend": "ollama", "model": models.QWEN3})
    assert r.status_code == 400 and "is in use (household: text.ask)" in r.text


def test_a_review_does_not_propose_a_removed_model_again():
    answer = {"models": [{"model": "llava:7b", "backend": "ollama", "functions": ["vision.describe"]}]}
    out = modelreview.check(answer, {}, ["llava:7b"], [], set(), gone={("llava:7b", "ollama")})
    assert out["changes"] == [] and "removed by the household" in out["dropped"][0]["why"]


# --- 4. add --------------------------------------------------------------------------------------

def test_add_checks_the_backend_and_brings_a_removed_model_back(admin):
    con = _con()
    try:
        with pytest.raises(ValueError, match="neither on this host"):
            modelcat.add(con, "t", "ollama", "nosuch:1b", ["text.ask"], ollama_have=[], exists=lambda m: False)
        with pytest.raises(ValueError, match="does not list"):
            modelcat.add(con, "t", "openai", "gpt-nope", ["text.ask"], cloud_ids=["gpt-4.1"])
        with pytest.raises(ValueError, match="at least one function"):
            modelcat.add(con, "t", "ollama", "gemma3:4b", [], ollama_have=["gemma3:4b"])
        with pytest.raises(ValueError, match="already in the catalogue"):
            modelcat.add(con, "t", "ollama", models.QWEN3, ["text.ask"], ollama_have=[models.QWEN3])
        assert modelcat.add(con, "t", "ollama", "gemma3:4b", ["text.ask", "ocr"], ollama_have=[],
                            exists=lambda m: True) == "gemma3:4b added."
        row = next(r for r in modelcat.view(con)["rows"] if r["model"] == "gemma3:4b")
        assert row["purposes"] == ["text.ask"]          # ocr is not a function Add sets
        assert modelcat.add(con, "t", "openai", "gpt-4.1", ["vision.extract"], "1", "4",
                            cloud_ids=["gpt-4.1"]) == "gpt-4.1 added."
        g = next(r for r in modelcat.view(con)["rows"] if r["model"] == "gpt-4.1")
        assert (g["price_in"], g["price_out"]) == (1.0, 4.0) and g["price_currency"] == "EUR"
        modelcat.remove(con, "t", "ollama", models.QWEN25)
        assert modelcat.add(con, "t", "ollama", models.QWEN25, ["text.label"], ollama_have=[models.QWEN25]).endswith("back.")
        assert next(r for r in modelcat.view(con)["rows"] if r["model"] == models.QWEN25)["purposes"] == ["text.label"]
        assert con.execute("SELECT count(*) FROM audit WHERE action='models.catalogue-add'").fetchone()[0] == 3
    finally:
        con.close()


def test_the_add_form_keeps_what_was_typed_when_refused(admin, monkeypatch):
    monkeypatch.setattr(models, "ollama_models", lambda *a, **k: ([], ""))
    monkeypatch.setattr(modelreview, "in_registry", lambda m: False)
    r = admin.post("/_hmc/admin/models/add", data={"backend": "ollama", "model": "nosuch:1b", "purpose": ["text.ask"]})
    assert r.status_code == 400 and "neither on this host" in r.text
    assert 'value="nosuch:1b"' in r.text and 'value="text.ask" checked' in r.text
    assert "HMC checks it exists" in r.text


# --- 5. API ---------------------------------------------------------------------------------------

def test_the_api_adds_and_removes(admin, monkeypatch):
    from tests.test_menu_models import _bearer, H, API
    monkeypatch.setattr(models, "ollama_models", lambda *a, **k: (["gemma3:4b"], ""))
    tok = _bearer(admin)
    r = admin.post(API + "models/catalogue", headers=H(tok),
                   json={"backend": "ollama", "model": "gemma3:4b", "functions": ["text.label"]})
    assert r.status_code == 200 and r.json()["done"], r.text
    mid = modelcat.model_id("ollama", "gemma3:4b")
    assert any(i["id"] == mid for i in admin.get(API + "models/catalogue", headers=H(tok)).json()["items"])
    assert admin.delete(API + f"models/catalogue/{mid}", headers=H(tok)).json() == {"done": True}
    assert not any(i["id"] == mid for i in admin.get(API + "models/catalogue", headers=H(tok)).json()["items"])
    assert admin.delete(API + f"models/catalogue/{mid}", headers=H(tok)).status_code == 404


# --- Claude and Google (contract 2.15) -----------------------------------------------------------

def test_a_claude_or_gemini_model_needs_its_own_key_and_the_feed_brings_them(admin, monkeypatch):
    from app import central, modelfeed
    con = _con()
    try:
        assert modelcat.held_providers(con) == frozenset()
        with pytest.raises(ValueError, match="No Anthropic key is held"):
            modelcat.add(con, "t", "anthropic", "claude-haiku-5-5", ["text.extract"])
        central.upsert_ref(con, "t", "llm/anthropic", {}, "synthetic-anthropic-key")
        assert modelcat.held_providers(con) == frozenset({"anthropic"})
        with pytest.raises(ValueError, match="The Google key|No Google key"):
            modelcat.add(con, "t", "gemini", "gemini-x", ["text.extract"])
        assert modelcat.add(con, "t", "anthropic", "claude-haiku-5-5", ["text.extract"], "0.1", "0.5",
                            cloud_ids=["claude-haiku-5-5"]) == "claude-haiku-5-5 added."
        row = next(r for r in modelcat.view(con)["rows"] if r["model"] == "claude-haiku-5-5")
        assert row["key"] == "" and modelcat.privacy("anthropic", modelcat.held_providers(con)) == "cloud, key held"
        doc = {"schema": "hm-models/1", "version": "0.01.0", "models": [
            {"provider": "gemini", "id": "gemini-3.8-flash", "functions": ["text.extract"],
             "price": {"in": 0.75, "out": 3.75, "currency": "USD", "as_of": "2026-12-15"},
             "released": None, "retires_on": None, "replacement": None}]}
        assert modelfeed.apply(con, doc)
        assert con.execute("SELECT 1 FROM models_catalogue WHERE backend='gemini' AND model='gemini-3.8-flash'").fetchone()
    finally:
        con.close()


def test_each_provider_lists_its_models_in_its_own_shape(monkeypatch):
    seen = {}

    def get(url, headers, timeout=20):
        seen[url.split("/")[2]] = sorted(headers)
        if "anthropic" in url:
            return 200, json.dumps({"data": [{"id": "claude-haiku-5-5"}, {"id": "claude-opus-5-5"}]}).encode()
        return 200, json.dumps({"models": [
            {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/text-embedding-9", "supportedGenerationMethods": ["embedContent"]}]}).encode()
    monkeypatch.setattr(modelreview, "_get", get)
    assert modelreview.LISTS["anthropic"]("k") == ["claude-haiku-5-5", "claude-opus-5-5"]
    assert modelreview.LISTS["gemini"]("k") == ["gemini-3.8-flash"]
    assert seen == {"api.anthropic.com": ["anthropic-version", "x-api-key"],
                    "generativelanguage.googleapis.com": ["x-goog-api-key"]}
    monkeypatch.setattr(modelreview, "_get", lambda *a, **k: (401, b""))
    assert modelreview.anthropic_models("k") is None and modelreview.gemini_models("k") is None
