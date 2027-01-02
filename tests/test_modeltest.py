"""The model test (modeltest.py): answers graded by code, a provider's refusal never counted against a
model, the feed's results taken as published, and the pick the cheapest that passes."""
import json
import time
import types

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import aigate, db, models, modeltest as mt

CHEAP, DEAR = (0.1, 0.5), (4.0, 20.0)


def _truth(want):
    """The right answer to a job, as a model would write it."""
    if isinstance(want, list):
        return " ".join(g[0] for g in want)
    first = lambda v: {k: first(x) for k, x in v.items()} if isinstance(v, dict) \
        else [first(r) for r in v] if isinstance(v, list) and isinstance(v[0], dict) \
        else v[0] if isinstance(v, list) else v
    return json.dumps({k: first(v) for k, v in want.items()})


def test_every_job_gives_full_marks_to_its_own_answer():
    for p, cases in mt.EXAM.items():
        for prompt, want, pic in cases:
            assert mt.grade(want, _truth(want)) == 1.0, (p, prompt[:40])
            assert not pic or (mt.PICTURES / pic).is_file()


def test_grading_counts_facts_and_rows():
    want = {"total": 9.88, "iban": None, "rows": [{"n": "Brot", "a": 1.0}, {"n": "Milch", "a": 2.0}]}
    full = {"total": "9.88", "iban": None, "rows": [{"n": "MILCH", "a": 2}, {"n": "Brot", "a": 1.0}]}
    assert mt.grade(want, json.dumps(full)) == 1.0                               # order and case do not matter
    assert mt.grade(want, json.dumps({**full, "iban": "DE00"})) == 0.75          # invented
    assert mt.grade(want, json.dumps({k: v for k, v in full.items() if k != "iban"})) == 0.75   # left out
    assert mt.grade(want, json.dumps({**full, "rows": full["rows"] + [{"n": "Tee", "a": 3}]})) == 0.8   # a row too many
    assert mt.grade(want, json.dumps({**full, "rows": "none"})) == 0.5
    assert mt.grade(want, "[1]") == 0.0 and mt.grade(want, "prose") == 0.0
    assert mt.grade([["tree"], ["red"]], "Three trees, a coloured house.") == 0.5


def _provider(monkeypatch, behave):
    """aigate._engine answering from the exam: behave(model, want) -> text, or an Exception's text as the reason."""
    by = {prompt: want for cases in mt.EXAM.values() for prompt, want, _ in cases}
    calls = []

    def engine(con, app, url, headers, body, key, wait):
        content = body["messages"][-1]["content"]
        prompt = content if isinstance(content, str) else next(c["text"] for c in content if c["type"] == "text")
        calls.append(body["model"])
        text = behave(body["model"], by[prompt])
        if isinstance(text, Exception):
            return None, str(text), 5, 0
        return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 200}}, "", 2000, 0
    monkeypatch.setattr(aigate, "_engine", engine)
    return calls


def _measure(model, p="text.ask"):
    """As hmmodels calls it: no database, and the provider's key."""
    return mt.measure(None, models._row("openai", model), "synthetic", p, mt._pictures())


def _local(model, p="text.extract"):
    return {"model": model, "backend": "ollama", "function": p, "price": None}


def _run(wanted):
    con = db.connect()
    try:
        ctx = types.SimpleNamespace(con=con, progress=lambda *a: None, ends=time.monotonic() + 3600)
        why = mt.run(ctx, wanted, "")
        return mt.recommend(wanted, mt.results(con), why, lambda m, s: None)
    finally:
        con.close()


def test_a_cloud_model_is_measured_without_a_database(monkeypatch):
    calls = _provider(monkeypatch, lambda m, want: "{broken" if m == "broken" else _truth(want))
    good, broken, n = _measure("good"), _measure("broken"), len(mt.EXAM["text.ask"]) * mt.REPEATS
    assert mt.passed(good) and good["score"] == 1.0 and good["jobs"] == n and good["tokens"] == (1000 * n, 200 * n)
    assert broken["unusable"] == n and not mt.passed(broken) and len(calls) == 2 * n


def test_a_refusal_is_no_result_and_costs_one_call(monkeypatch):
    calls = _provider(monkeypatch, lambda m, want: RuntimeError("HTTP 400: usage limit"))
    assert _measure("shut") == {"error": "HTTP 400: usage limit", "tokens": (0, 0)} and len(calls) == 1


def test_the_pick_is_the_cheapest_that_passes():
    row = {"jobs": 8, "unusable": 0, "tokens_in": 1000, "tokens_out": 200, "seconds": 2.0, "at": 0}
    wanted = [{"model": m, "backend": "openai", "function": "text.ask", "price": p}
              for m, p in (("dear", DEAR), ("weak", CHEAP), ("broken", CHEAP), ("good", (1.0, 5.0)))]
    have = {(m, "openai", "text.ask"): {**row, "score": s, "unusable": u}
            for m, s, u in (("dear", 1.0, 0), ("weak", 0.5, 0), ("broken", 1.0, 1), ("good", 0.97, 0))}
    f = mt.recommend(wanted, have, {}, None)["text.ask"]
    assert (f["pick"]["model"], f["stronger"]["model"]) == ("good", "dear") and round(f["pick"]["usd"], 2) == 2.0


def test_a_local_model_that_runs_out_of_time_fails_the_job(admin, monkeypatch):
    monkeypatch.setattr(aigate, "_engine", lambda *a: (None, "timed out", aigate.TIMEOUT * 1000, 0))
    rec = _run([_local("slow:30b")])
    got = rec["text.extract"]["tested"][0]
    assert got["unusable"] == len(mt.EXAM["text.extract"]) and not got["passed"] and rec["text.extract"]["untested"] == []


def test_a_review_calls_no_cloud_model_and_a_stale_local_result_does_not_count(admin, monkeypatch):
    asked = []
    monkeypatch.setattr(aigate, "_engine", lambda *a: asked.append(a[4]["model"]) or (None, "timed out", aigate.TIMEOUT * 1000, 0))
    _run([_local("here:1b", "text.ask"), {"model": "gpt-x", "backend": "openai", "function": "text.ask", "price": CHEAP}])
    assert set(asked) == {"here:1b"}
    con = db.connect()
    try:
        assert len(mt.results(con)) == 1 and mt.results(con, time.time() + (mt.FRESH_DAYS + 1) * 86400) == {}
        con.execute("UPDATE model_test SET exam='another'")
        assert mt.results(con) == {}
    finally:
        con.close()


def test_the_feeds_results_replace_the_cloud_ones_and_keep_the_local(admin):
    row = {"provider": "openai", "id": "gpt-x", "function": "text.ask", "test": "newer", "score": 1.0, "jobs": 12, "unusable": 0,
           "tokens_in": 300.5, "tokens_out": 20, "seconds": 1.2, "at": "2026-01-01"}
    con = db.connect()
    try:
        mt._keep(con, "here:1b", "ollama", "text.ask", mt.exam_id("text.ask"), {**row, "score": 0.5}, int(time.time()))
        assert mt.take(con, [row, {**row, "id": "gpt-y"}]) == 2
        bad = [{**row, "provider": "ollama"}, {**row, "function": "ocr"}, {**row, "score": 7}, {**row, "at": "soon"}, {"id": "x"}, 3]
        assert mt.take(con, [row, *bad]) == 1
        # another test and an old date: hmmodels decides when to ask again
        assert set(mt.results(con)) == {("here:1b", "ollama", "text.ask"), ("gpt-x", "openai", "text.ask")}
    finally:
        con.close()


def test_a_finance_answer_whose_rows_do_not_come_to_the_total_is_worth_nothing():
    for _, want, _ in (c for p in ("text.extract@finance", "vision.extract@finance") for c in mt.EXAM[p]):
        rows, amount = ("transactions", "amount") if "transactions" in want else ("positions", "value")
        right = json.loads(_truth(want))
        off = [{**right[rows][0], amount: right[rows][0][amount] + 0.01}, *right[rows][1:]]
        for wrong in (right[rows][1:], off, None, [{}], [3]):
            assert mt.grade(want, json.dumps({**right, rows: wrong})) == 0.0
        day = "booking_date" if rows == "transactions" else "name"
        assert 0.8 < mt.grade(want, json.dumps({**right, rows: [{**right[rows][0], day: "x"}, *right[rows][1:]]})) < 1.0
    assert mt.split("text.ask") == ("text.ask", "documents") and mt.split("text.ask@x") == ("text.ask", "x")
    assert mt.named("text.ask", "finance") == "text.ask" and mt.named("text.extract", "finance") == "text.extract@finance"
