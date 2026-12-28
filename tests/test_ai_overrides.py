"""Per-app model overrides (docs/architecture.md#339): an app's own row for an
`ai/<purpose>` ref is what that app alone reads, a household change skips it, clearing it gives the
household row back, and the override's `local_only` is the app's. Fake apps from test_models."""
import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import central, db, models
from test_models import OLLAMA, _form, _post, _remember_client, apps  # noqa: F401  (fixtures)
from conftest import section

P = "text.extract"


def _setup(rows=None):
    rows = rows or {P: ("ollama", models.QWEN25, False), "ocr": ("onnx", models.PPOCR, True)}
    assert _post("/_hmc/admin/models", _form(rows)).status_code == 200
    return rows


def _audit(action):
    with db.connect() as con:
        return [(r["target"], r["detail"]) for r in con.execute("SELECT * FROM audit WHERE action=?", (action,))]


def test_an_override_is_its_apps_alone_and_a_default_change_skips_it(apps):
    trip, bi = apps
    rows = _setup()
    own = models.check(P, "openai", models.CLOUD_TEXT, "", False)
    with db.connect() as con:
        models.set_override(con, "admin", "trip", P, own, False)
    assert trip.values["ai_text_extract"]["value"] == own
    assert bi.values["ai_text_extract"]["value"]["model"] == models.QWEN25
    # The household default moves: bi follows, trip keeps its own row.
    rows[P] = ("ollama", models.QWEN3, False)
    r = _post("/_hmc/admin/models", _form(rows, link=False))
    assert r.status_code == 200
    assert bi.values["ai_text_extract"]["value"]["model"] == models.QWEN3
    assert trip.values["ai_text_extract"]["value"] == own
    assert _audit("ai-override-set") == [("trip/text.extract", f"openai {models.CLOUD_TEXT}")]


def test_clearing_an_override_gives_the_household_row_back(apps):
    trip, _ = apps
    _setup()
    with db.connect() as con:
        models.set_override(con, "admin", "trip", P, models.check(P, "none", "", "", False), False)
        assert trip.values["ai_text_extract"]["value"]["backend"] == "none"
        models.clear_override(con, "admin", "trip", P)
        models.clear_override(con, "admin", "trip", P)      # nothing left to clear: no second audit line
        assert models.overrides(con) == {}
    assert trip.values["ai_text_extract"]["value"]["model"] == models.QWEN25
    assert _audit("ai-override-clear") == [("trip/text.extract", "")]


def test_the_overrides_local_only_is_the_apps_own(apps):
    trip, _ = apps
    _setup({P: ("ollama", models.QWEN25, True), "ocr": ("onnx", models.PPOCR, True)})   # household: local only
    with db.connect() as con:
        own = models.check(P, "openai", models.CLOUD_TEXT, "", False)    # this app: cloud allowed
        models.set_override(con, "admin", "trip", P, own, False)
        with pytest.raises(ValueError):                                   # and an app's local_only refuses cloud
            models.check(P, "openai", models.CLOUD_TEXT, "", True)
        assert models.overrides(con)[("trip", P)]["local_only"] is False
    assert trip.values["ai_text_extract"]["value"]["backend"] == "openai"


def test_an_app_not_declaring_the_purpose_takes_no_override(apps):
    _setup()
    with db.connect() as con, pytest.raises(ValueError):
        models.set_override(con, "admin", "bi", "ocr", models.check("ocr", "onnx", models.PPOCR, "", True), True)


def test_a_new_holding_takes_the_override_and_unenroll_forgets_it(apps):
    trip, _ = apps
    own = models.check(P, "openai", models.CLOUD_TEXT, "", False)
    with db.connect() as con:
        models.set_override(con, "admin", "trip", P, own, False)   # before the app holds it
    _setup()                                                               # the save links trip
    assert trip.values["ai_text_extract"]["value"] == own
    with db.connect() as con:
        central.delete_app_holdings(con, "trip")
        assert models.overrides(con) == {}


# --- Part C: the grid ----------------------------------------------------------------------

def _settings():
    from test_models import _CLIENT
    return section(_CLIENT["c"], "settings")


def _row(page, name):
    """One row of By purpose, from its head to its end."""
    row = page[page.index(f'<legend>{name}'):]
    return row[:row.index("</fieldset>")]


def test_the_grid_lists_each_declaring_app_best_measured_first_without_script(apps):
    _setup()
    page = _settings()
    assert "<summary>By purpose" in page and "<summary>Per app" not in page and "Overview:" not in page
    grid = page[page.index("<summary>By purpose"):page.index("<summary>Catalogue")]
    assert "3 apps" in grid          # and HMC's own row
    ocr = _row(grid, "trip")
    ocr = ocr[ocr.index('name="trip:ocr:choice"'):]
    assert ocr.index(models.PPOCR) < ocr.index(models.TESSERACT)          # CER 0.23 before 0.39
    assert 'action="/_hmc/admin/models"' in grid
    assert '<option value="" selected>Household default</option>' in ocr and f"onnx {models.PPOCR}</span>" in ocr


def test_a_cell_sets_clears_and_refuses(apps, monkeypatch):
    trip, bi = apps
    _setup()
    r = _post("/_hmc/admin/models", {f"trip:{P}:choice": f"ollama|{models.QWEN3}"})
    assert r.status_code == 200 and "Saved." in r.text
    assert trip.values["ai_text_extract"]["value"]["model"] == models.QWEN3
    assert bi.values["ai_text_extract"]["value"]["model"] == models.QWEN25
    assert f'value="ollama|{models.QWEN3}" selected' in _row(r.text, "trip")
    # a cloud model on a cell switched local only is refused, the table with its error
    r = _post("/_hmc/admin/models", {f"trip:{P}:choice": f"openai|{models.CLOUD_TEXT}",
                                              f"trip:{P}:local_only": "1"})
    assert r.status_code == 400 and 'role="alert">trip: text.extract is local only' in r.text
    # a model not in the catalogue for that function, and an app not declaring it
    assert _post("/_hmc/admin/models", {f"trip:{P}:choice": f"onnx|{models.PPOCR}"}).status_code == 400
    assert _post("/_hmc/admin/models", {"bi:ocr:choice": f"onnx|{models.PPOCR}"}).status_code == 400
    # back to the default
    r = _post("/_hmc/admin/models", {f"trip:{P}:choice": ""})
    assert "Saved." in r.text
    assert trip.values["ai_text_extract"]["value"]["model"] == models.QWEN25


def test_the_table_saves_every_cell_and_a_refusal_changes_none(apps):
    """By purpose (docs/architecture.md 2) posts every row at once. One bad cell refuses them
    all: nothing is stored, and the table comes back with what was chosen."""
    trip, _ = apps
    _setup()
    row = {f"trip:{P}:choice": f"ollama|{models.QWEN3}", "trip:ocr:choice": f"onnx|{models.TESSERACT}",
           "trip:ocr:local_only": "1"}
    r = _post("/_hmc/admin/models", row)
    assert r.status_code == 200, r.text
    assert trip.values["ai_text_extract"]["value"]["model"] == models.QWEN3
    assert trip.values["ai_ocr"]["value"]["model"] == models.TESSERACT
    with db.connect() as con:
        assert set(models.overrides(con)) == {("trip", P), ("trip", "ocr")}
    # the same row again changes nothing
    assert _post("/_hmc/admin/models", row).status_code == 200
    bad = {f"trip:{P}:choice": "", "trip:ocr:choice": f"openai|{models.CLOUD_TEXT}", "trip:ocr:local_only": "1",
           f"{P}:choice": f"ollama|{models.QWEN3}"}
    r = _post("/_hmc/admin/models", bad)
    assert r.status_code == 400
    trip_row = _row(r.text, "trip")
    assert '<p class="hmc-error" role="alert">' in r.text and f'value="openai|{models.CLOUD_TEXT}" selected' in trip_row   # kept as chosen
    with db.connect() as con:          # P was not cleared: the refusal stored nothing
        assert set(models.overrides(con)) == {("trip", P), ("trip", "ocr")}
        assert models.current(con)[P]["value"]["model"] == models.QWEN25    # nor the household's row
    assert trip.values["ai_text_extract"]["value"]["model"] == models.QWEN3


# --- the two tables of Models (docs/architecture.md 2) -------------------------------------

def test_the_tables_show_each_apps_model_and_its_cost_without_script(apps):
    _setup()
    own = models.check(P, "openai", models.CLOUD_TEXT, "", False)
    with db.connect() as con:
        models.set_override(con, "admin", "trip", P, own, False)
    page = _settings()
    assert page.index('id="m-tier"') < page.index("<summary>By purpose") < page.index("<summary>Catalogue")
    models_t = page[page.index("<summary>Catalogue"):]
    # a USD price in a EUR household is still costed, in USD and named, never "enter a price"
    vision = models_t[models_t.index(f'>{models.CLOUD_VISION}</a>'):]
    assert "Images extraction: <strong>$7.80 (USD)</strong>" in vision
    assert "Default for Text extraction" in models_t     # qwen2.5 is the default
    # each model's name opens its page, which holds the price form
    assert 'href="/_hmc/settings/models/mc-openai-' in models_t and 'action="/_hmc/admin/models/prices"' in models_t
    apps_t = page[page.index("<summary>By purpose"):page.index("<summary>Catalogue")]
    assert "4 apps" not in apps_t and "3 apps, 1 own, 1 cloud" in apps_t   # HMC's own row is one
    trip = _row(apps_t, "trip")
    assert f'value="openai|{models.CLOUD_TEXT}" selected' in trip and 'data-tone="wait">cloud' in trip and "own" in trip
    bi = _row(apps_t, "bi")
    assert f"ollama {models.QWEN25}</span>" in bi and 'name="bi:ocr:choice"' not in bi    # bi does no OCR
