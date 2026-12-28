"""The AI gateway (contract 2.21, app/aigate.py): an app's AI call through HMC with its own key,
metered one row per call, drawn per provider and month in Settings › AI tokens."""
import base64
import json

import pytest

from conftest import ADMIN, section

MODEL = "claude-test-1"


@pytest.fixture
def gate(admin, monkeypatch):
    """hmfin at 2.19 declaring text.extract on the gateway, its own row an Anthropic model priced
    3 and 15 USD per million tokens, the key held; the provider is a stand-in that answers ANSWERS."""
    from app import aigate, appstate, config, db, house, models
    monkeypatch.setattr(config, "SECRETS_KEY", b"k" * 32)
    doc = {"contract": "2.19", "app": "hmfin", "name": "HMFin", "version": "1", "base_path": "/hmfin",
           "settings": [], "ai": {"purposes": ["text.extract"], "gateway": True}}
    con = db.connect()
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES ('hmfin','HMFin','http://127.0.0.1:9/hmfin/','/hmfin',?, 'enrolled', '{}', 0)", (json.dumps(doc),))
    con.execute("INSERT INTO access(app, handle, level, at, applied) VALUES ('hmfin', ?, 'admin', 0, 1)", (ADMIN,))
    models.set_override(con, ADMIN, "hmfin", "text.extract", {"backend": "anthropic", "model": MODEL, "endpoint": ""}, False)
    con.execute("INSERT INTO models_catalogue (backend, model, purposes_json, capability_json, price_in, price_out, price_unit) "
                "VALUES ('anthropic', ?, '[\"text.extract\"]', '{}', 3, 15, 'USD per 1M tokens')", (MODEL,))
    key = appstate.mint(con, "hmfin")
    con.close()
    monkeypatch.setattr(house, "key", lambda con, p: "sk-test" if p == "anthropic" else None)
    sent, answers = [], []

    def post(url, headers, body):
        sent.append((url, body))
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    monkeypatch.setattr(aigate, "_post", post)
    return admin, {"Authorization": "Bearer " + key}, sent, answers


def said(text, stop="end_turn", tin=1000, tout=200):
    return {"content": [{"type": "text", "text": text}], "stop_reason": stop,
            "usage": {"input_tokens": tin, "output_tokens": tout}}


def run(c, auth, **over):
    body = {"purpose": "text.extract", "job": "doc:1",
            "input": {"prompt": "read it", "images": [base64.b64encode(b"\x89PNG\r\n\x1a\nxx").decode()]}, **over}
    return c.post("/_hmc/ai/run", headers=auth, json=body)


def test_a_call_answers_with_the_output_the_model_and_its_cost(gate):
    c, auth, sent, answers = gate
    answers.append(said('```json\n{"ok": 1}\n```'))
    r = run(c, auth)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["output"] == '{"ok": 1}' and got["model"] == f"anthropic/{MODEL}" and got["rung"] == "basic"
    assert got["usage"] == {"in": 1000, "out": 200} and got["cost"] == {"amount": 0.006, "currency": "USD"}
    url, body = sent[0]
    assert url.endswith("/v1/messages") and body["model"] == MODEL
    assert body["messages"][0]["content"][0]["source"]["media_type"] == "image/png"


def test_every_call_is_one_row_and_never_the_prompt(gate):
    from app import db
    c, auth, _, answers = gate
    answers += [said('{"a": 1}'), said("not json"), said('{"a"', stop="max_tokens")]
    assert run(c, auth).status_code == 200
    r = run(c, auth)
    assert r.status_code == 422 and r.json()["why"].endswith("not JSON: no object in it")
    assert "cut at the output limit" in run(c, auth).json()["why"]
    con = db.connect()
    rows = [dict(x) for x in con.execute("SELECT * FROM ai_call ORDER BY at, rowid")]
    con.close()
    assert [r["outcome"] for r in rows] == ["ok", "unusable", "unusable"]
    assert {r["app"] for r in rows} == {"hmfin"} and "read it" not in json.dumps(rows)


def test_a_provider_hiccup_is_tried_once_more_then_refused(gate):
    from app import aigate
    c, auth, sent, answers = gate
    answers += [aigate._Retry("HTTP 529"), said('{"a": 1}')]
    assert run(c, auth).status_code == 200 and len(sent) == 2
    answers += [aigate._Retry("HTTP 529"), aigate._Retry("HTTP 529")]
    r = run(c, auth)
    assert r.status_code == 502 and r.json()["error"] == "provider" and r.json()["why"].endswith("HTTP 529")
    assert r.json()["attempts"] == [{"rung": "basic", "model": f"anthropic/{MODEL}", "outcome": "error", "why": r.json()["why"]}]


def test_the_gateway_refuses_what_it_cannot_answer(gate):
    from app import db, models
    c, auth, _, _ = gate
    assert c.post("/_hmc/ai/run", json={}).status_code == 401
    assert run(c, {"Authorization": "Bearer hma_" + "x" * 43}).status_code == 401
    assert run(c, auth, purpose="text.ask").status_code == 403          # not declared
    assert run(c, auth, job="").status_code == 400
    assert run(c, auth, rung="top").status_code == 400
    assert run(c, auth, input={"prompt": "x", "images": ["%%%"]}).status_code == 400
    con = db.connect()
    models.set_override(con, ADMIN, "hmfin", "text.extract", {"backend": "none", "model": "", "endpoint": ""}, False)
    con.close()
    assert run(c, auth).json()["error"] == "no_model"


def test_ai_tokens_draws_a_bar_per_provider_and_month(gate):
    c, auth, _, answers = gate
    assert "No call has gone through HMC yet" in section(c, "settings")
    answers.append(said('{"a": 1}'))
    run(c, auth)
    page = section(c, "settings")
    assert 'class="spend-card"><h3>Anthropic <span class="muted">$0.006</span>' in page
    assert page.count('class="spend-bar"') == 13


# --- the ladder (contract 2.20) ----------------------------------------------

def _rungs(advanced=None, best=None, scope=""):
    """The household's (or an app's) upper rungs, each an Anthropic model priced like MODEL."""
    from app import db, ladder
    con = db.connect()
    for rung, m in (("advanced", advanced), ("best", best)):
        if m:
            con.execute("INSERT OR IGNORE INTO models_catalogue (backend, model, purposes_json, capability_json, price_in, "
                        "price_out, price_unit) VALUES ('anthropic', ?, '[\"text.extract\"]', '{}', 3, 15, 'USD per 1M tokens')", (m,))
        ladder.set_rung(con, ADMIN, scope, "text.extract", rung,
                        {"backend": "anthropic", "model": m, "endpoint": None} if m else {"backend": "none", "model": None, "endpoint": None})
    con.close()


def test_an_unusable_answer_climbs_in_the_same_request(gate):
    from app import db
    c, auth, sent, answers = gate
    _rungs("claude-mid", "claude-top")
    answers += [said("not json"), said('{"a": 1}')]
    got = run(c, auth).json()
    assert got["rung"] == "advanced" and got["model"] == "anthropic/claude-mid" and got["next"] == "best"
    assert [(a["rung"], a["outcome"]) for a in got["attempts"]] == [("basic", "unusable"), ("advanced", "ok")]
    assert [b["model"] for _, b in sent] == [MODEL, "claude-mid"]
    con = db.connect()
    assert [r["rung"] for r in con.execute("SELECT rung FROM ai_call ORDER BY rowid")] == ["basic", "advanced"]
    con.close()


def test_next_climbs_one_above_the_job_then_ends(gate):
    c, auth, sent, answers = gate
    _rungs("claude-mid", "claude-top")
    answers += [said('{"a": 1}'), said('{"a": 2}'), said('{"a": 3}')]
    assert run(c, auth).json()["rung"] == "basic"
    assert run(c, auth, rung="next").json()["rung"] == "advanced"
    top = run(c, auth, rung="next").json()
    assert top["rung"] == "best" and top["next"] is None
    end = run(c, auth, rung="next")
    assert end.status_code == 409 and end.json()["error"] == "ladder_end"
    answers.append(said('{"a": 4}'))
    assert run(c, auth, job="doc:2", rung="next").json()["rung"] == "advanced"     # a job HMC does not know


def test_a_rung_is_skipped_with_its_reason(gate):
    from app import db, ladder, models
    c, auth, sent, answers = gate
    _rungs(MODEL, "claude-top")                       # advanced is basic's model: same_model
    con = db.connect()
    ladder.set_limit(con, ADMIN, "anthropic", 0.001)
    con.close()
    answers += [said("not json"), said('{"a": 1}')]
    r = run(c, auth)                                  # basic spends 0.006 USD, then best is over the limit
    assert r.status_code == 422
    assert r.json()["skipped"] == [{"rung": "advanced", "reason": "same_model"}, {"rung": "best", "reason": "over_limit"}]
    assert "Monthly limit reached" in c.get("/_hmc/attention").text
    con = db.connect()
    ladder.set_limit(con, ADMIN, "anthropic", None)
    models.set_override(con, ADMIN, "hmfin", "text.extract", {"backend": "anthropic", "model": MODEL, "endpoint": None}, False)
    con.execute("UPDATE ai_overrides SET local_only=1")
    con.close()
    r = run(c, auth)
    assert r.status_code == 409 and r.json()["skipped"][0] == {"rung": "basic", "reason": "local_only"}


def test_a_tier_fills_the_ladder_from_the_key_held(admin, monkeypatch):
    from app import central, db, ladder, models
    con = db.connect()
    monkeypatch.setattr(central, "get_ref", lambda con, rid: {"secret_fp": "fp"} if rid == "llm/anthropic" else None)
    models.apply_tier(con, ADMIN, "external")
    hh = ladder.household(con)
    assert hh["text.extract"]["best"]["model"] == "claude-opus-5-6"
    assert hh["text.label"]["advanced"]["model"] == "claude-haiku-5-5" and hh["text.label"]["best"]["backend"] == "none"
    assert hh["vision.describe"]["advanced"]["backend"] == "none"      # local only
    con.close()


def test_the_ladder_and_the_limits_are_saved_from_settings(gate, monkeypatch):
    from app import db, ladder, modelcat
    c, auth, _, _ = gate
    monkeypatch.setattr(modelcat, "held_providers", lambda con: {"anthropic"})
    _rungs("claude-mid", None)
    page = section(c, "settings")
    assert 'action="/_hmc/admin/models/ladder"' in page and 'name="hmfin:text.extract:best"' in page
    r = c.post("/_hmc/admin/models/ladder", data={"-:text.extract:best": "anthropic|claude-mid", "hmfin:text.extract:advanced": "none|"})
    assert r.status_code == 200, r.text
    assert c.post("/_hmc/admin/models/ladder", data={"-:text.extract:best": "anthropic|nope"}).status_code == 400
    assert c.post("/_hmc/admin/ai-tokens", data={"limit:anthropic": "12,5", "limit:openai": ""}).status_code == 200
    assert c.post("/_hmc/admin/ai-tokens", data={"limit:gemini": "lots"}).status_code == 400
    con = db.connect()
    assert ladder.household(con)["text.extract"]["best"]["model"] == "claude-mid"
    assert ladder.own(con)[("hmfin", "text.extract", "advanced")]["backend"] == "none"
    assert ladder.limits(con) == {"anthropic": 12.5}
    con.close()


def _embed_app(gate, backend="ollama", model="embed-test"):
    """hmfin also declaring embed.text, its own row on `backend`."""
    from app import db, models
    con = db.connect()
    doc = json.loads(con.execute("SELECT contract FROM apps WHERE app='hmfin'").fetchone()[0])
    doc["ai"]["purposes"].append("embed.text")
    con.execute("UPDATE apps SET contract=? WHERE app='hmfin'", (json.dumps(doc),))
    models.set_override(con, ADMIN, "hmfin", "embed.text", {"backend": backend, "model": model, "endpoint": ""}, False)
    con.close()


def embed(c, auth, **over):
    return c.post("/_hmc/ai/embed", headers=auth, json={"purpose": "embed.text", "job": "doc:1",
                                                        "input": {"texts": ["a", "b"]}, **over})


def test_embed_answers_unit_vectors_in_order_one_row(gate):
    from app import db
    c, auth, sent, answers = gate
    _embed_app(gate)
    answers.append({"embeddings": [[3, 4], [0, 2]], "prompt_eval_count": 7})
    r = embed(c, auth)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["vectors"] == [[0.6, 0.8], [0.0, 1.0]] and got["model"] == "ollama/embed-test"
    assert got["usage"] == {"in": 7, "out": 0}
    url, body = sent[0]
    assert url.endswith("/api/embed") and body == {"model": "embed-test", "input": ["a", "b"], "keep_alive": "10m"}
    con = db.connect()
    rows = con.execute("SELECT purpose, rung, outcome, tokens_in FROM ai_call").fetchall()
    con.close()
    assert [tuple(r) for r in rows] == [("embed.text", "basic", "ok", 7)]


def test_embed_on_openai_calls_with_the_held_key(gate, monkeypatch):
    from app import house
    c, auth, sent, answers = gate
    _embed_app(gate, "openai", "text-embedding-test")
    monkeypatch.setattr(house, "key", lambda con, p: "sk-test" if p == "openai" else None)
    answers.append({"data": [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}],
                    "usage": {"prompt_tokens": 4}})
    got = embed(c, auth).json()
    assert got["vectors"] == [[1.0, 0.0], [0.0, 1.0]] and got["usage"]["in"] == 4
    assert sent[0][0] == "https://api.openai.com/v1/embeddings"


def test_embed_refuses_what_it_cannot_answer(gate):
    from app import aigate, db, models
    c, auth, _, answers = gate
    assert embed(c, auth).status_code == 403                     # not declared yet
    _embed_app(gate)
    assert embed(c, auth, purpose="text.extract").status_code == 400
    assert embed(c, auth, input={"texts": []}).status_code == 400
    assert embed(c, auth, input={"texts": ["x"] * 65}).status_code == 400
    answers.append({"embeddings": [[1, 0]]})                     # one vector for two texts
    assert embed(c, auth).json()["error"] == "provider"
    answers.append(aigate.Refused(502, {"error": "provider", "why": "HTTP 400: input exceeds the context length"}))
    r = embed(c, auth)
    assert (r.status_code, r.json()["error"]) == (413, "too_long")
    con = db.connect()
    models.set_override(con, ADMIN, "hmfin", "embed.text", {"backend": "onnx", "model": "m", "endpoint": ""}, False)
    con.close()
    assert embed(c, auth).json()["error"] == "no_model"


def test_a_row_keeps_why_it_failed_and_the_cached_tokens(gate):
    from app import aigate, db
    c, auth, _, answers = gate
    hit = said('{"a": 1}', tin=100)
    hit["usage"] |= {"cache_read_input_tokens": 1000, "cache_creation_input_tokens": 500}
    answers += [aigate.Refused(502, {"error": "provider", "why": "HTTP 400: " + "x" * 500}), said("no"), hit, hit]
    for _ in range(3):
        run(c, auth)
    con = db.connect()
    con.execute("UPDATE models_catalogue SET price_cache_read=0.3, price_cache_write=3.75 WHERE model=?", (MODEL,))
    run(c, auth)
    rows = [dict(r) for r in con.execute("SELECT * FROM ai_call ORDER BY rowid")]
    assert len(rows[0]["why"]) == aigate.WHY_MAX and rows[1]["why"].startswith("not JSON: ") and rows[2]["why"] is None
    assert [(r["tokens_in"], r["tokens_cache_read"], r["tokens_cache_write"]) for r in rows[2:]] == [(1600, 1000, 500)] * 2
    assert rows[2]["cost"] == pytest.approx((3 * 1600 + 15 * 200) / 1e6)      # no cache price: the input price
    assert rows[3]["cost"] == pytest.approx((3 * 100 + 0.3 * 1000 + 3.75 * 500 + 15 * 200) / 1e6)
    con.execute("UPDATE ai_call SET at=0")
    aigate.fold(con, 500 * 86400)
    assert con.execute("SELECT SUM(tokens_cache_read), SUM(tokens_cache_write) FROM ai_month").fetchone()[:] == (2000, 1000)
    con.close()


@pytest.mark.parametrize("model,takes", [
    ("claude-sonnet-5-5", True), ("claude-haiku-5-5", True), ("claude-opus-5", True), ("claude-opus-4-6", True),
    ("claude-sonnet-4-6-20260101", True), ("claude-sonnet-4-5", False), ("claude-haiku-4-5-20251001", False),
    ("claude-sonnet-4-20250514", False), ("claude-3-5-sonnet-20241022", False)])
def test_effort_is_sent_to_the_models_that_take_one(model, takes):
    from app import aigate
    assert bool(aigate._EFFORT.match(model)) is takes


@pytest.mark.parametrize("said,kept", [
    ('{"a": 1}', '{"a": 1}'),
    ('Here it is:\n{"a": {"b": 2}}\nThe lots add up.', '{"a": {"b": 2}}'),
    ('{"a": 1 + 2, "b": {"c": 3}}', None),            # broken: the object inside is not the answer
    ('{"a": 1}\nCorrected:\n{"a": 2}', None),         # which one is meant?
    ("I cannot read this.", None)])
def test_words_around_the_object_are_dropped_and_broken_json_says_where(said, kept):
    from app import aigate
    text, why = aigate._json(said)
    assert (text, why) == (kept, "") if kept else why.startswith("not JSON: ") and "Corrected" not in why
