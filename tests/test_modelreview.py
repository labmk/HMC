"""Reviewing the catalogue (docs/architecture.md): the cloud model's answer is checked before
it is proposed, a proposal changes nothing until Apply, a function in use is never removed, the
schedule runs in calendar slots, and Local only greys the cloud models of its row."""
import datetime
import re
import json
import time

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import central, db, house, jobs, modelcat, modelreview, models, settings


def _con():
    return db.connect()


def _hold_key(con):
    con.execute("INSERT OR REPLACE INTO refs(id, kind, fields_json, secret_fp, updated_at) VALUES (?,?,?,?,?)",
                ("llm/openai", "llm", "{}", central.fp("sk-synthetic-fixture"), 1))


def _purposes(con, model):
    return next(r for r in modelcat.view(con)["rows"] if r["model"] == model)["purposes"]


def _answer(*models_):
    return {"models": [{"model": m, "backend": b, "functions": f, "reason": "synthetic"} for m, b, f in models_]}


CAT = {(models.VLM, "ollama"): ["vision.describe"], (models.CLOUD_TEXT, "openai"): ["text.extract", "text.ask"],
       (models.SIGLIP2, "onnx"): ["embed.image"]}


def test_an_existing_model_gains_and_loses_functions_but_keeps_one_in_use():
    used = {(models.CLOUD_TEXT, "openai", "text.ask")}
    out = modelreview.check(_answer((models.VLM, "ollama", ["vision.describe", "vision.extract"]),
                                    (models.CLOUD_TEXT, "openai", ["text.extract", "vision.describe"])),
                            CAT, [models.VLM], [models.CLOUD_TEXT], used, exists=lambda m: False)
    by = {c["model"]: c for c in out["changes"]}
    assert by[models.VLM]["add"] == ["vision.extract"] and by[models.VLM]["remove"] == []
    mini = by[models.CLOUD_TEXT]
    assert mini["add"] == ["vision.describe"] and mini["remove"] == [] and mini["kept"] == ["text.ask"]
    assert "text.ask" in mini["purposes"]


def test_the_answer_is_checked_before_it_is_proposed():
    out = modelreview.check(_answer(("gpt-unlisted", "openai", ["text.ask"]),
                                    ("gpt-listed", "openai", ["vision.extract"]),
                                    ("made-up:7b", "ollama", ["text.ask"]),
                                    ("llama3.2-vision:11b", "ollama", ["vision.describe"]),
                                    ("rm -rf /", "ollama", ["text.ask"]),
                                    ("claude", "anthropic", ["text.ask"])),
                            CAT, [], ["gpt-listed"], set(), exists=lambda m: m == "llama3.2-vision:11b")
    assert [(c["model"], c["new"]) for c in out["changes"]] == [("gpt-listed", True), ("llama3.2-vision:11b", True)]
    why = {d["model"]: d["why"] for d in out["dropped"]}
    assert why["gpt-unlisted"] == "the key does not list it"
    assert why["made-up:7b"] == "not in the Ollama library"
    assert "rm -rf /" in why and "claude" in why
    assert why["claude"] == "no Anthropic key, or it did not answer"


def test_a_claude_model_the_anthropic_key_lists_is_proposed_with_its_price():
    ans = {"models": [
        {"model": "claude-listed", "backend": "anthropic", "functions": ["text.extract"], "reason": "synthetic",
         "price_in": 0.1, "price_out": 0.5},
        {"model": "claude-unlisted", "backend": "anthropic", "functions": ["text.ask"], "reason": "synthetic",
         "price_in": 1, "price_out": 5}]}
    out = modelreview.check(ans, CAT, [], [], set(), anthropic_ids=["claude-listed"])
    assert [(c["model"], c["backend"], c["price"]) for c in out["changes"]] == \
        [("claude-listed", "anthropic", [0.1, 0.5])]
    assert {d["model"]: d["why"] for d in out["dropped"]} == {"claude-unlisted": "the key does not list it"}


def test_a_review_never_touches_the_image_search_and_ocr_rows_and_caps_new_models():
    out = modelreview.check(_answer((models.SIGLIP2, "onnx", ["text.ask"]),
                                    *[(f"m{i}:1b", "ollama", ["text.label"]) for i in range(12)]),
                            CAT, [f"m{i}:1b" for i in range(12)], [], set(), exists=lambda m: True)
    assert all(c["model"] != models.SIGLIP2 for c in out["changes"])
    assert sum(c["new"] for c in out["changes"]) == modelreview.MAX_NEW
    assert sum(d["why"].startswith("more than") for d in out["dropped"]) == 12 - modelreview.MAX_NEW


def test_without_a_key_or_an_endpoint_nothing_of_that_backend_is_proposed():
    out = modelreview.check(_answer((models.VLM, "ollama", ["vision.extract"]), ("gpt-x", "openai", ["text.ask"])),
                            CAT, None, None, set())
    assert out["changes"] == [] and len(out["dropped"]) == 2


def _finished(con, result, actor="t"):
    jid = jobs.enqueue(con, "modelreview", "catalogue", actor, {})
    con.execute("UPDATE jobs SET state='succeeded', result=? WHERE id=?", (json.dumps(result), jid))
    return jid


def test_a_proposal_changes_nothing_until_apply_and_survives_the_seed(admin):
    con = _con()
    try:
        assert _purposes(con, models.VLM) == ["vision.describe"]
        result = {"at": "2026-11-12", "reviewer": models.CLOUD_VISION, "dropped": [], "changes": [
            {"model": models.VLM, "backend": "ollama", "new": False, "purposes": ["vision.describe", "vision.extract"],
             "add": ["vision.extract"], "remove": [], "kept": [], "reason": "reads documents"},
            {"model": "gpt-listed", "backend": "openai", "new": True, "purposes": ["vision.extract"],
             "add": ["vision.extract"], "remove": [], "kept": [], "reason": "cheaper"}]}
        jid = _finished(con, result)
        assert modelreview.pending(con)["id"] == jid
        assert _purposes(con, models.VLM) == ["vision.describe"]
        assert any(i["key"] == f"modelreview:{jid}" for i in modelreview.attention_items(con))
        page = admin.get("/_hmc/admin/tasks/modelreview").text   # one gapped row, never flush forms (#542)
        assert re.search(r'<div class="hmc-actions"><form [^>]*/apply".*?Discard</button></form></div>', page)
        r = admin.post("/_hmc/admin/tasks/modelreview/apply", data={"job": jid}, follow_redirects=False)
        assert r.status_code == 303
        assert _purposes(con, models.VLM) == ["vision.describe", "vision.extract"]
        assert _purposes(con, "gpt-listed") == ["vision.extract"]
        assert modelreview.pending(con) is None and modelreview.attention_items(con) == []
        modelcat.init(con)                       # a restart reseeds purposes_json, not the review's
        assert _purposes(con, models.VLM) == ["vision.describe", "vision.extract"]
        r = admin.post("/_hmc/admin/tasks/modelreview/apply", data={"job": jid})
        assert r.status_code == 400 and "no longer open" in r.text
    finally:
        con.close()


def test_discard_closes_the_proposal_and_writes_nothing(admin):
    con = _con()
    try:
        jid = _finished(con, {"at": "x", "reviewer": "r", "dropped": [], "changes": [
            {"model": models.VLM, "backend": "ollama", "new": False, "purposes": [], "add": [],
             "remove": ["vision.describe"], "kept": [], "reason": ""}]})
        assert admin.post("/_hmc/admin/tasks/modelreview/discard", data={"job": jid},
                          follow_redirects=False).status_code == 303
        assert modelreview.pending(con) is None and _purposes(con, models.VLM) == ["vision.describe"]
    finally:
        con.close()


def _at(*a):
    return datetime.datetime(*a).timestamp()


def test_the_schedule_uses_calendar_slots_at_four():
    assert modelreview.slot_start("monthly", _at(2026, 11, 12, 9)) == _at(2026, 11, 1, 4)
    assert modelreview.slot_start("monthly", _at(2026, 11, 1, 3)) == _at(2026, 10, 1, 4)
    assert modelreview.slot_start("weekly", _at(2026, 11, 12, 9)) == _at(2026, 11, 9, 4)     # a Monday
    assert modelreview.slot_start("quarterly", _at(2026, 11, 12, 9)) == _at(2026, 10, 1, 4)
    assert modelreview.slot_start("quarterly", _at(2026, 1, 1, 2)) == _at(2025, 10, 1, 4)
    assert not modelreview.due("on", "monthly", None, _at(2026, 11, 12))                       # not armed
    assert modelreview.due("on", "monthly", _at(2026, 10, 20), _at(2026, 11, 2))
    assert not modelreview.due("on", "monthly", _at(2026, 11, 1, 5), _at(2026, 11, 20))
    assert not modelreview.due("off", "monthly", _at(2026, 10, 20), _at(2026, 11, 2))


def test_the_schedule_is_on_monthly_by_default_arms_first_and_needs_the_key(admin, monkeypatch):
    con = _con()
    try:
        assert settings.get("ai.review_auto", con) == "on" and settings.get("ai.review_every", con) == "monthly"
        queued = lambda: con.execute("SELECT actor FROM jobs WHERE kind='modelreview'").fetchall()   # noqa: E731
        modelreview.tick(_at(2026, 10, 20))
        assert modelreview._meta(con, modelreview.LAST) and queued() == []                     # armed only
        monkeypatch.setattr(house, "openai_key", lambda con: None)
        modelreview.tick(_at(2026, 11, 2))
        assert queued() == []
        monkeypatch.setattr(house, "openai_key", lambda con: "sk-synthetic")
        modelreview._put(con, modelreview.LAST, str(_at(2026, 10, 20)))
        modelreview.tick(_at(2026, 11, 2))
        assert [r["actor"] for r in queued()] == [jobs.SCHEDULED]
        assert jobs._scheduled({"actor": jobs.SCHEDULED, "kind": "modelreview"})
        assert not jobs._scheduled({"actor": jobs.SCHEDULED, "kind": "loadrun"})
    finally:
        con.close()


def test_the_schedule_form_is_a_checkbox_and_a_dropdown(admin):
    r = admin.post("/_hmc/admin/models/review-schedule", data={"every": "quarterly"})
    assert r.status_code == 200
    con = _con()
    try:
        assert settings.get("ai.review_auto", con) == "off" and settings.get("ai.review_every", con) == "quarterly"
        assert admin.post("/_hmc/admin/models/review-schedule", data={"auto": "on", "every": "daily"}).status_code == 400
    finally:
        con.close()


def test_local_only_greys_the_cloud_models_of_its_row(admin):
    con = _con()
    try:
        _hold_key(con)
        html = web._models_fold(con)
        # vision.describe is local only by default: sol is listed, greyed and not selectable
        row = html.split('id="mg-household-vision-describe"')[1].split("</select>")[0]
        assert f'value="openai|{models.CLOUD_VISION}" data-cloud disabled' in row
        assert f'value="ollama|{models.VLM}"' in row and f'ollama|{models.VLM}" data-cloud' not in row
        assert "Review the catalogue" in html and 'name="auto" value="on" checked' in html
    finally:
        con.close()


class _Ctx:
    def __init__(self, con):
        self.con, self.job, self.phases = con, {"actor": jobs.SCHEDULED}, []

    def progress(self, phase, completed=0, total=None):
        self.phases.append(phase)

    def check(self):
        pass


def test_the_job_asks_the_households_cloud_model_with_what_hmc_can_connect(admin, monkeypatch):
    con = _con()
    try:
        asked = {}
        monkeypatch.setattr(house, "openai_key", lambda con: "sk-synthetic")
        monkeypatch.setattr(modelreview, "openai_models", lambda key: [models.CLOUD_TEXT, models.CLOUD_VISION])
        monkeypatch.setattr(models, "ollama_models", lambda ep, timeout=3.0: ([models.VLM], ""))

        def fake(key, model, system, user, schema, timeout):
            asked.update(model=model, user=json.loads(user))
            return _answer((models.CLOUD_TEXT, "openai", ["text.extract", "text.ask", "vision.extract"]))
        monkeypatch.setattr(house, "_openai", fake)
        result = modelreview.run(_Ctx(con))
        assert asked["model"] == models.CLOUD_VISION
        assert set(asked["user"]["functions"]) == set(modelreview.REVIEWED)
        assert asked["user"]["ollama_held"] == [models.VLM]
        assert all(m["backend"] in modelreview.BACKENDS for m in asked["user"]["catalogue"])
        # the recommendation's inputs: capability, cost per 1000 jobs, reachable, local only
        assert asked["user"]["local_only"] == {p: p in models.LOCAL_ONLY for p in modelreview.REVIEWED}
        vlm = next(m for m in asked["user"]["catalogue"] if m["model"] == models.VLM)
        assert set(vlm["capability"]) == set(vlm["cost_per_1000_jobs"]) == set(vlm["functions"]) and vlm["reachable"]
        assert [(c["model"], c["add"]) for c in result["changes"]] == [(models.CLOUD_TEXT, ["vision.extract"])]
        assert asked["user"]["anthropic_available"] == []       # no Anthropic key held
        monkeypatch.setattr(house, "key", lambda con, provider: "sk-ant-synthetic" if provider == "anthropic" else None)
        monkeypatch.setattr(modelreview, "anthropic_models", lambda key: ["claude-synthetic"])
        modelreview.run(_Ctx(con))
        assert asked["user"]["anthropic_available"] == ["claude-synthetic"]
        monkeypatch.setattr(house, "openai_key", lambda con: None)
        try:
            modelreview.run(_Ctx(con))
            assert False, "no key must fail the job"
        except jobs.Failure as e:
            assert "OpenAI key" in str(e)
    finally:
        con.close()


def test_openai_retries_without_temperature(monkeypatch):
    """gpt-6.1-sol answers 400 to temperature 0.2 (2026-11-12): the call is asked again without it,
    and any other 400 carries OpenAI's own message instead of a bare "HTTP 400"."""
    import io
    import urllib.error
    sent = []

    def refusal(param, message):
        body = json.dumps({"error": {"message": message, "param": param}}).encode()
        return urllib.error.HTTPError(house.OPENAI, 400, "Bad Request", {}, io.BytesIO(body))

    def urlopen(req, timeout=None):
        body = json.loads(req.data)
        sent.append(body)
        if "temperature" in body:
            raise refusal("temperature", "Only the default (1) value is supported.")
        if body["model"] == "broken":
            raise refusal("messages", "messages is malformed")
        answer = {"choices": [{"message": {"content": json.dumps({"models": []})}}]}
        return io.BytesIO(json.dumps(answer).encode())

    monkeypatch.setattr(house.urllib.request, "urlopen", urlopen)
    assert house._openai("k", models.CLOUD_VISION, "s", "u", modelreview.SCHEMA) == {"models": []}
    assert ["temperature" in b for b in sent] == [True, False]
    sent.clear()
    try:
        house._openai("k", "broken", "s", "u", modelreview.SCHEMA)
        assert False, "a refusal of another field must not be retried"
    except house.Unavailable as e:
        assert str(e) == "HTTP 400: messages is malformed"
    assert len(sent) == 2      # the temperature retry, then the real refusal raises


def test_a_review_prices_new_and_unpriced_cloud_models_only(admin):
    """An applied review added gpt-4o and three more without a price, and the overview said
    "no price" for each (2026-11-12): the reviewer's estimate comes with a new or unpriced OpenAI
    model, is shown before Apply, and never replaces a price the household holds."""
    ans = {"models": [
        {"model": "gpt-new", "backend": "openai", "functions": ["text.ask"], "reason": "r", "price_in": 2.5, "price_out": 10},
        {"model": "gpt-bare", "backend": "openai", "functions": ["text.ask"], "reason": "r", "price_in": 0.15, "price_out": 0.6},
        {"model": models.CLOUD_TEXT, "backend": "openai", "functions": ["text.extract", "text.ask"], "reason": "r",
         "price_in": 9, "price_out": 9},
        {"model": "gpt-odd", "backend": "openai", "functions": ["text.ask"], "reason": "r", "price_in": -1, "price_out": None}]}
    cat = {**CAT, ("gpt-bare", "openai"): ["text.ask"]}
    out = modelreview.check(ans, cat, [], ["gpt-new", "gpt-bare", "gpt-odd", models.CLOUD_TEXT], set(),
                            bare={("gpt-bare", "openai")})
    price = {c["model"]: c["price"] for c in out["changes"]}
    assert price == {"gpt-new": [2.5, 10.0], "gpt-bare": [0.15, 0.6], "gpt-odd": None}
    con = _con()
    try:
        con.execute("INSERT OR IGNORE INTO models_catalogue(model, backend, purposes_json) VALUES ('gpt-bare','openai','[\"text.ask\"]')")
        assert ("gpt-bare", "openai") in modelreview.unpriced(con)
        held = con.execute("SELECT price_in FROM models_catalogue WHERE model=?", (models.CLOUD_TEXT,)).fetchone()[0]
        out["changes"].append({"model": models.CLOUD_TEXT, "backend": "openai", "new": False, "purposes": ["text.ask"],
                               "add": [], "remove": [], "kept": [], "reason": "", "price": [9.0, 9.0]})
        jid = _finished(con, {"at": "2026-11-12", "reviewer": "r", "dropped": [], **out})
        page = admin.get("/_hmc/admin/tasks/modelreview").text
        assert "2.5 in / 10 out USD per 1M tokens" in page
        assert admin.post("/_hmc/admin/tasks/modelreview/apply", data={"job": jid}, follow_redirects=False).status_code == 303
        row = {r["model"]: r for r in modelcat.view(con)["rows"]}
        assert (row["gpt-new"]["price_in"], row["gpt-new"]["price_out"], row["gpt-new"]["price_as_of"]) == (2.5, 10.0, "2026-11-12")
        assert row["gpt-bare"]["price_in"] == 0.15 and row["gpt-odd"]["price_in"] is None
        assert row[models.CLOUD_TEXT]["price_in"] == held       # the household's price wins
        assert modelcat.cost_text(row["gpt-new"]["cost"]["text.ask"], modelcat.view(con)["currency"]) != "no price"
    finally:
        con.close()


# --- the recommendation by price and performance (docs/architecture.md 3) -------------------

def _rec(p, pick, cheaper=None, stronger=None):
    ref = lambda m: m and {"model": m[0], "backend": m[1], "reason": f"synthetic {m[0]}"}
    return {"function": p, "pick": ref(pick), "cheaper": ref(cheaper), "stronger": ref(stronger)}


def test_a_recommendation_is_kept_only_for_a_model_the_catalogue_lists_for_it_after_apply():
    answer = _answer((models.VLM, "ollama", ["vision.describe", "vision.extract"]),
                     ("llava:13b", "ollama", ["vision.describe"]))
    answer["recommendations"] = [
        # an existing row gaining the function in this proposal: kept; a stronger one not listed for it: dropped
        _rec("vision.extract", (models.VLM, "ollama"), stronger=(models.CLOUD_TEXT, "openai")),
        # a new model of this proposal: kept; its cheaper alternative is listed for the function: kept
        _rec("vision.describe", ("llava:13b", "ollama"), cheaper=(models.VLM, "ollama")),
        # a model the catalogue does not hold at all: the function gets no recommendation
        _rec("text.ask", ("made-up:1b", "ollama")),
        # cloud for a local-only function: dropped
        _rec("text.extract", (models.CLOUD_TEXT, "openai")),
    ]
    out = modelreview.check(answer, CAT, [models.VLM], [models.CLOUD_TEXT], set(), exists=lambda m: True,
                            local_only={"text.extract": True})
    rec = out["recommend"]
    assert set(rec) == {"vision.extract", "vision.describe"}
    assert rec["vision.extract"]["pick"]["model"] == models.VLM and rec["vision.extract"]["stronger"] is None
    assert rec["vision.describe"]["pick"]["model"] == "llava:13b" and rec["vision.describe"]["cheaper"]["model"] == models.VLM
    why = {d["model"]: d["why"] for d in out["dropped"]}
    assert "does not list" in why["made-up:1b"] and "local only" in why[models.CLOUD_TEXT]
    # an answer without recommendations (an older reviewer) still checks
    assert modelreview.check(_answer(), CAT, [], [], set())["recommend"] == {}


CLAUDES = {(m, "anthropic"): ["text.ask"] for m in
           ("claude-sonnet-5-5", "claude-sonnet-5-6", "claude-opus-5-5", "claude-opus-5-6", "claude-haiku-5-5")}


def _claude(pick, stronger=None, prices=None, ending=frozenset(), cat=CLAUDES):
    a = lambda m: m and (m, "anthropic")
    out = modelreview.check({"models": [], "recommendations": [_rec("text.ask", a(pick), stronger=a(stronger))]},
                            cat, [], [], set(), anthropic_ids=[], held_prices=prices, ending=ending)
    rec = out["recommend"]["text.ask"]
    return rec["pick"]["model"], rec["stronger"] and rec["stronger"]["model"], rec


def test_a_recommendation_moves_to_the_newest_version_of_its_line():
    same = {k: (2.0, 10.0) for k in CLAUDES}
    pick, stronger, rec = _claude("claude-haiku-5-5", "claude-sonnet-5-5", same)
    assert (pick, stronger) == ("claude-haiku-5-5", "claude-sonnet-5-6")      # Haiku has no newer one
    assert rec["stronger"]["reason"] == "Newer version of claude-sonnet-5-5. synthetic claude-sonnet-5-5"
    assert rec["pick"]["reason"] == "synthetic claude-haiku-5-5"
    # the older version as the pick and the newer as its alternative: one model, named once
    assert _claude("claude-opus-5-5", "claude-opus-5-6", same)[:2] == ("claude-opus-5-6", None)


def test_a_newer_version_that_costs_more_ends_or_lacks_the_function_is_not_moved_to():
    new = ("claude-sonnet-5-6", "anthropic")
    dearer = {("claude-sonnet-5-5", "anthropic"): (2.0, 10.0), new: (2.0, 12.0)}
    assert _claude("claude-sonnet-5-5", prices=dearer)[0] == "claude-sonnet-5-5"
    assert _claude("claude-sonnet-5-5", ending={new})[0] == "claude-sonnet-5-5"
    assert _claude("claude-sonnet-5-5", cat={**CLAUDES, new: ["text.label"]})[0] == "claude-sonnet-5-5"
    assert _claude("claude-sonnet-5-5")[0] == "claude-sonnet-5-6"             # a price not known does not hold it back


def test_a_version_older_than_one_held_is_not_proposed():
    out = modelreview.check(_answer(("claude-sonnet-5", "anthropic", ["text.ask"]), ("claude-haiku-5-6", "anthropic", ["text.ask"])),
                            CLAUDES, [], [], set(), anthropic_ids=["claude-sonnet-5", "claude-haiku-5-6"])
    assert [c["model"] for c in out["changes"] if c["new"]] == ["claude-haiku-5-6"]
    assert {d["model"]: d["why"] for d in out["dropped"]} == \
        {"claude-sonnet-5": "older than claude-sonnet-5-6, which the catalogue has"}


def test_the_table_marks_the_newest_pick_once_the_catalogue_lists_it(admin):
    """Shown on the review page and as a mark in By purpose; the household's model is unchanged."""
    con = _con()
    try:
        _hold_key(con)
        before = models.current(con)
        pick = {"model": models.CLOUD_TEXT, "backend": "openai", "reason": "cheapest that extracts well"}
        stronger = {"model": models.CLOUD_VISION, "backend": "openai", "reason": "best measured"}
        new = {"model": "gpt-listed", "backend": "openai", "reason": "new"}
        jid = _finished(con, {"at": "2026-11-14", "reviewer": models.CLOUD_VISION, "dropped": [], "changes": [
            {"model": "gpt-listed", "backend": "openai", "new": True, "purposes": ["text.label"],
             "add": ["text.label"], "remove": [], "kept": [], "reason": "new"}],
            "recommend": {"text.extract": {"pick": pick, "cheaper": None, "stronger": stronger},
                          "text.label": {"pick": new, "cheaper": None, "stronger": None}}})
        view = modelcat.view(con)
        # gpt-listed is not in the catalogue until Apply: only text.extract is marked
        assert modelreview.recommended(con, view) == {"text.extract": ("openai", models.CLOUD_TEXT)}
        page = admin.get("/_hmc/admin/tasks/modelreview").text
        assert "<h3>Recommended</h3>" in page and "cheapest that extracts well" in page and "Stronger: <strong>" in page
        html = web._models_fold(con)
        cell = html.split('id="mg-household-text-extract"')[1].split("</fieldset>")[0]
        assert f"{models.CLOUD_TEXT} (openai) · recommended</option>" in cell
        assert models.current(con) == before          # a recommendation applies nothing
        assert admin.post("/_hmc/admin/tasks/modelreview/apply", data={"job": jid}, follow_redirects=False).status_code == 303
        assert modelreview.recommended(con, modelcat.view(con)) == {"text.extract": ("openai", models.CLOUD_TEXT),
                                                                     "text.label": ("openai", "gpt-listed")}
        assert models.current(con) == before
        # still shown after Apply, without the Apply button
        page = admin.get("/_hmc/admin/tasks/modelreview").text
        assert "Recommended, review of 2026-11-14" in page and "/apply" not in page.split("Recommended, review of")[1]
    finally:
        con.close()


def test_hmcs_own_row_picks_the_model_its_requests_and_the_review_use(admin, monkeypatch):
    """HMC is a row of By purpose (models.own): its own choice wins over the household's, and a
    cloud one of any provider whose key is held reviews the catalogue and answers house checks."""
    con = _con()
    try:
        assert models.HMC in models.declared(con)[models.OWN]
        assert models.HMC not in models.unlinked(con)[models.OWN]
        models.set_override(con, "test", models.HMC, models.OWN,
                            {"backend": "anthropic", "model": "claude-x", "endpoint": None}, False)
        assert models.own(con)["backend"] == "anthropic"
        monkeypatch.setattr(house, "key", lambda con, p: "sk-ant-synthetic" if p == "anthropic" else None)
        sent = []

        def post(url, body, headers, timeout=0):
            sent.append((url, headers, body))
            return {"content": [{"type": "text", "text": '```json\n{"ok": true}\n```'}], "stop_reason": "end_turn"}
        monkeypatch.setattr(house, "_post", post)
        who, ask = modelreview.reviewer(con)
        assert who == "claude-x (Anthropic)" and ask("sys", "user", {"type": "object"}) == {"ok": True}
        url, headers, body = sent[0]
        assert url == house.ANTHROPIC and headers["x-api-key"] == "sk-ant-synthetic" and '"type": "object"' in body["system"]
        assert [label for label, _ in house.providers(con)] == ["claude-x (Anthropic)"]
        models.clear_override(con, "test", models.HMC, models.OWN)
        assert modelreview.reviewer(con) is None          # no OpenAI key either: nothing reviews
    finally:
        con.close()
