"""The model test (modeltest.py): answers graded by code, a provider's refusal never counted against a
model, results kept and asked once, the spend capped, and the pick the cheapest that passes."""
import json
import time
import types

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import aigate, db, modeltest as mt

CHEAP, DEAR = (0.1, 0.5), (4.0, 20.0)


def _truth(want):
    """The right answer to a job, as a model would write it."""
    if isinstance(want, list):
        return " ".join(g[0] for g in want)
    first = lambda v: [{k: first(x) for k, x in r.items()} for r in v] if isinstance(v, list) and isinstance(v[0], dict) \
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


def _want(model, price, p="text.ask"):
    return {"model": model, "backend": "openai", "function": p, "price": price}


def _run(wanted):
    con = db.connect()
    ctx = types.SimpleNamespace(con=con, progress=lambda *a: None, ends=time.monotonic() + 3600)
    try:
        why, spent = mt.run(ctx, wanted, {"openai": "synthetic"}, "")
        return mt.recommend(wanted, mt.results(con), why, lambda m, s: None), spent
    finally:
        con.close()


def test_the_pick_is_the_cheapest_that_passes_and_results_are_kept(admin, monkeypatch):
    calls = _provider(monkeypatch, lambda m, want: '{"answer": 1}' if m == "weak" else "{broken" if m == "broken" else _truth(want))
    wanted = [_want("good-dear", DEAR), _want("weak", CHEAP), _want("broken", CHEAP), _want("good", (1.0, 5.0))]
    rec, spent = _run(wanted)
    f = rec["text.ask"]
    assert f["pick"]["model"] == "good" and f["stronger"] is None and len(f["tested"]) == 4
    assert round(f["pick"]["usd"], 2) == 2.0 and f["pick"]["score"] == 1.0          # its own tokens, per 1000 jobs
    broken = next(r for r in f["tested"] if r["model"] == "broken")
    assert broken["unusable"] == broken["jobs"] == len(mt.EXAM["text.ask"]) * mt.REPEATS and not broken["passed"]
    assert 0 < spent < mt.BUDGET
    n = len(calls)
    again, spent = _run(wanted)
    assert len(calls) == n and spent == 0 and again["text.ask"]["pick"]["model"] == "good"


def test_a_refusal_is_no_result_and_costs_one_call(admin, monkeypatch):
    calls = _provider(monkeypatch, lambda m, want: RuntimeError("HTTP 400: usage limit"))
    rec, spent = _run([_want("shut", CHEAP), _want("shut", CHEAP, "text.label")])
    assert len(calls) == 1 and spent == 0
    for p in ("text.ask", "text.label"):
        assert rec[p]["pick"] is None and rec[p]["tested"] == [] and rec[p]["untested"][0]["why"] == "HTTP 400: usage limit"


def test_a_local_model_that_runs_out_of_time_fails_the_job(admin, monkeypatch):
    monkeypatch.setattr(aigate, "_engine", lambda *a: (None, "timed out", aigate.TIMEOUT * 1000, 0))
    rec, _ = _run([{"model": "slow:30b", "backend": "ollama", "function": "text.extract", "price": None}])
    got = rec["text.extract"]["tested"][0]
    assert got["unusable"] == len(mt.EXAM["text.extract"]) and not got["passed"] and rec["text.extract"]["untested"] == []


def test_the_budget_keeps_the_cheapest_and_leaves_the_rest(admin, monkeypatch):
    _provider(monkeypatch, lambda m, want: _truth(want))
    monkeypatch.setattr(mt, "BUDGET", mt.estimate("text.ask", DEAR) * 0.9)
    f = _run([_want("dear", DEAR), _want("cheap", CHEAP)])[0]["text.ask"]
    assert [r["model"] for r in f["tested"]] == ["cheap"]
    assert f["untested"] == [{"model": "dear", "backend": "openai", "why": "left for the next review: test budget used"}]


def test_an_old_result_or_one_of_another_test_does_not_count(admin, monkeypatch):
    _provider(monkeypatch, lambda m, want: _truth(want))
    _run([_want("m", CHEAP)])
    con = db.connect()
    try:
        assert len(mt.results(con)) == 1 and mt.results(con, time.time() + (mt.FRESH_DAYS + 1) * 86400) == {}
        con.execute("UPDATE model_test SET exam='another'")
        assert mt.results(con) == {}
    finally:
        con.close()
