"""Settings › Models for native clients (HMC#408): the catalogue, each app's choices and measuring
as hm-menu nodes. Every node validates with hmkit's checker, its reads answer an admin and 404 a
member, GET menu reads no catalogue and carries no model or value, the household and one app's
choice round-trip with the other app unchanged, a refusal stores and sends nothing, and a
measurement submits once and reads back what it measured and what it could not. Synthetic apps
(test_models) and a synthetic Ollama (test_benchmark); no live configuration."""
import json
import re

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import db, jobs, menu, modelcat, models, settings
from conftest import ADMIN
from test_benchmark import Fake
from test_menu import API, member, nodes, reads
from test_models import OLLAMA, apps  # noqa: F401  (fixture)
from test_person_api import H, _bearer

import hmcontract

P = "text-extract"


def _node(doc, nid):
    return next(n for n in nodes(doc["sections"] if "sections" in doc else doc["children"]) if n["id"] == nid)


def test_the_nodes_validate_load_lazily_and_carry_no_values(admin, apps):
    c = admin
    tok = _bearer(c)
    doc = c.get(API + "menu", headers=H(tok)).json()
    assert hmcontract.menu_errors(doc) == []
    ids = [n["id"] for n in _node(doc, "settings/models")["children"]]
    assert ids[-3:] == ["settings/models/catalogue", "settings/models/apps", "settings/models/measurement"]
    assert [c["id"] for c in _node(doc, "settings/models/engine")["commands"]] == ["pull"]
    assert [c["id"] for c in _node(doc, "settings/models/measurement")["commands"]] == ["measure"]
    apps_node = _node(doc, "settings/models/apps")
    assert apps_node["load"] == "menu/models/apps" and "children" not in apps_node     # read when it opens
    text = json.dumps(_node(doc, "settings/models"))
    for m in (models.QWEN25, models.CLOUD_TEXT, "trip", "bi", "USD", "EUR"):          # no model, app or price
        assert m not in text, m
    body = c.get(API + "menu/models/apps", headers=H(tok)).json()
    assert hmcontract.menu_children_errors(body, "settings/models/apps") == []
    assert [n["id"] for n in body["children"]] == ["settings/models/apps/text-extract", "settings/models/apps/ocr"]
    form = body["children"][0]["actions"][0]["form"]
    choice = form[0]
    assert choice["choices"][0] == "default" and choice["choices"][-1] == "off"
    assert modelcat.model_id("ollama", models.QWEN3) in choice["choices"] and form[1]["key"] == "local_only"
    # every read an admin may make answers; a member gets 404 for each, and Account only
    itok = member(c, tok)
    paths = [p for n in nodes(_node(doc, "settings/models")["children"] + body["children"]) for p in reads(n)]
    paths += ["menu/models/apps", "models/choices/ocr"]
    for p in paths:
        assert c.get(API + p, headers=H(tok)).status_code == 200, p
        assert c.get(API + p, headers=H(itok)).status_code == 404, p
    assert [s["id"] for s in c.get(API + "menu", headers=H(itok)).json()["sections"]] == ["account"]
    assert c.put(API + f"models/choices/{P}/trip", headers=H(itok), json={"choice": "off", "local_only": False}).status_code == 404
    assert c.post(API + "tasks/benchmark", headers=H(itok), json={}).status_code in (403, 404)


def test_the_catalogue_reads_ids_ratings_and_provenance(admin, apps):
    c = admin
    tok = _bearer(c)
    items = {i["id"]: i for i in c.get(API + "models/catalogue", headers=H(tok)).json()["items"]}
    qwen = items[modelcat.model_id("ollama", models.QWEN3)]
    assert qwen["title"] == models.QWEN3
    f = qwen["facts"]
    assert f["local"] == "yes" and f["key"] == "not needed" and f["privacy"] == "on this host"
    assert all(f[f"capability_{p.replace('.', '-')}"] for p in f["functions"].split(", "))
    assert f["capability_text-ask"].endswith("2026-10-08") or f["capability_text-ask"] == "unmeasured"
    cloud = items[modelcat.model_id("openai", models.CLOUD_TEXT)]["facts"]
    assert cloud["local"] == "no" and cloud["currency"] == "EUR" and cloud["price_as_of"].endswith("(seeded estimate)")
    assert "USD" in cloud["price"] and cloud["power"].startswith("not applicable")
    tess = items[modelcat.model_id("onnx", models.TESSERACT)]["facts"]
    assert tess["speed"] == "unmeasured" and tess["power"] == "unmeasured"                 # explicit, never 0


def test_a_price_round_trips_and_a_refusal_writes_nothing(admin, apps):
    c = admin
    tok = _bearer(c)
    mid = modelcat.model_id("openai", models.CLOUD_TEXT)
    r = c.put(API + f"models/catalogue/{mid}/price", headers=H(tok), json={"price_in": "0,35", "price_out": 1.4, "as_of": ""})
    assert r.status_code == 200 and r.json() == {"done": True, "changed": True}
    facts = next(i for i in c.get(API + "models/catalogue", headers=H(tok)).json()["items"] if i["id"] == mid)["facts"]
    assert facts["price"] == "0.35 in / 1.4 out EUR per 1M tokens"
    with db.connect() as con:
        before = con.execute("SELECT price_in, price_out, price_as_of FROM models_catalogue WHERE model=?",
                             (models.CLOUD_TEXT,)).fetchone()
    for bad in ({"price_in": "abc", "price_out": "1"}, {"price_in": "1", "price_out": ""}, {}):
        r = c.put(API + f"models/catalogue/{mid}/price", headers=H(tok), json=bad)
        assert r.status_code == 400 and r.json()["error"], bad
    local = modelcat.model_id("ollama", models.QWEN3)
    assert c.put(API + f"models/catalogue/{local}/price", headers=H(tok), json={"price_in": "1", "price_out": "1"}).status_code == 400
    assert c.put(API + "models/catalogue/openai:nothing/price", headers=H(tok), json={}).status_code == 404
    with db.connect() as con:
        assert con.execute("SELECT price_in, price_out, price_as_of FROM models_catalogue WHERE model=?",
                           (models.CLOUD_TEXT,)).fetchone() == before


def test_default_and_one_app_round_trip_and_a_refusal_sends_nothing(admin, apps):
    trip, bi = apps
    c = admin
    tok = _bearer(c)
    with db.connect() as con:
        settings.put(con, ADMIN, "ai.ollama", OLLAMA)
    # the household default, through the purposes settings node
    r = c.put(API + "models/config", headers=H(tok), json={P: {"value": {"backend": "ollama", "model": models.QWEN25}}})
    assert r.status_code == 200, r.text
    assert trip.values["ai_text_extract"]["value"]["model"] == bi.values["ai_text_extract"]["value"]["model"] == models.QWEN25
    items = {i["id"]: i["facts"] for i in c.get(API + f"models/choices/{P}", headers=H(tok)).json()["items"]}
    assert items["trip"]["choice"] == items["bi"]["choice"] == "household default"
    assert items["trip"]["local_only_from"] == "household" and items["trip"]["handed_over"] == "yes"
    # one app's own model: trip only
    q3 = modelcat.model_id("ollama", models.QWEN3)
    r = c.put(API + f"models/choices/{P}/trip", headers=H(tok), json={"choice": q3, "local_only": True})
    assert r.status_code == 200 and r.json()["changed"] and r.json()["facts"]["choice"] == "own"
    assert r.json()["facts"]["model_id"] == q3 and r.json()["facts"]["local_only_from"] == "this app"
    assert trip.values["ai_text_extract"]["value"]["model"] == models.QWEN3
    assert bi.values["ai_text_extract"]["value"]["model"] == models.QWEN25                # unchanged
    # refused: a cloud model while local only; an id the catalogue does not list for it; nothing moves
    sent = (json.dumps(trip.values), json.dumps(bi.values))
    with db.connect() as con:
        own = models.overrides(con)
    for body in ({"choice": modelcat.model_id("openai", models.CLOUD_TEXT), "local_only": True},
                 {"choice": modelcat.model_id("onnx", models.PPOCR), "local_only": False},
                 {"choice": "ollama:not-listed", "local_only": False}, {"choice": 3}):
        r = c.put(API + f"models/choices/{P}/trip", headers=H(tok), json=body)
        assert r.status_code == 400 and r.json()["error"], body
    assert (json.dumps(trip.values), json.dumps(bi.values)) == sent
    with db.connect() as con:
        assert models.overrides(con) == own
    assert c.put(API + "models/choices/ocr/bi", headers=H(tok), json={"choice": "off"}).status_code == 404   # bi has no OCR
    # back to the household default
    r = c.put(API + f"models/choices/{P}/trip", headers=H(tok), json={"choice": "default", "local_only": False})
    assert r.status_code == 200 and r.json()["facts"]["choice"] == "household default"
    assert trip.values["ai_text_extract"]["value"]["model"] == models.QWEN25


def test_reads_change_nothing(admin, apps):
    """Cancel sends nothing: a client that opens every node and closes it unsent leaves HMC as it was."""
    c = admin
    tok = _bearer(c)
    with db.connect() as con:
        n = con.execute("SELECT count(*) FROM audit").fetchone()[0]
        own = models.overrides(con)
    doc = c.get(API + "menu", headers=H(tok)).json()
    body = c.get(API + "menu/models/apps", headers=H(tok)).json()
    for nd in nodes(_node(doc, "settings/models")["children"] + body["children"]):
        for p in reads(nd):
            c.get(API + p, headers=H(tok))
    with db.connect() as con:
        assert con.execute("SELECT count(*) FROM audit").fetchone()[0] == n and models.overrides(con) == own
        assert con.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0


def test_measurement_submits_once_and_reads_what_it_could_not_measure(admin, apps, monkeypatch):
    c = admin
    tok = _bearer(c)
    Fake(monkeypatch)                              # Ollama holds qwen3 only
    with db.connect() as con:
        settings.put(con, ADMIN, "ai.ollama", "http://ollama.invalid:11434")
    assert c.get(API + "models/measurement", headers=H(tok)).json()["values"]["state"] == "never measured"
    r = c.post(API + "tasks/benchmark", headers=H(tok), json={})
    assert r.status_code == 202, r.text
    again = c.post(API + "tasks/benchmark", headers=H(tok), json={})
    assert again.status_code == 400 and "already" in again.json()["error"]     # one at a time
    with db.connect() as con:
        assert con.execute("SELECT count(*) FROM jobs WHERE kind='benchmark'").fetchone()[0] == 1
    assert c.get(API + "models/measurement", headers=H(tok)).json()["values"]["state"] == "queued"
    assert jobs.run_one(lambda _: None)
    v = c.get(API + "models/measurement", headers=H(tok)).json()["values"]
    assert v["state"] == "succeeded" and v["finished"]
    assert re.fullmatch(r".+ \((\d+) of \1\)", v["progress"]), v["progress"]      # bounded: completed of total
    assert f"{models.QWEN3}: 12 s per job, 30 W (RAPL, whole CPU package)" in v["result"]
    assert f"{models.QWEN25}: unmeasured, not pulled on this Ollama" in v["result"]
