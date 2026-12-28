"""The local engine's line (app/ailane.py): whose turn it is, and what a request told Busy keeps."""
import threading

import pytest

from app import aigate, ailane
from test_aigate import _embed_app, embed, gate, run  # noqa: F401
from conftest import ADMIN


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def line(*waiting, last=None, streak=1, chat=None, embed=None, ended=990.0):
    lane = ailane.Lane(Clock())
    mk = lambda w: w and ailane._Ticket(w[0], w[0] != "embed", w[0] == "text", 1000.0 - w[1])
    lane.waiting = [mk(w) for w in waiting]
    lane.last, lane.streak, lane.chat, lane.embed, lane.ended = mk(last), streak, mk(chat), mk(embed), ended
    return lane


def may(lane):
    return [(t.model, 1000 - t.at) for t in lane.waiting if lane._may(t, 1000.0)]


@pytest.mark.parametrize("lane, starts", [
    (line(("vision", 9), ("text", 5)), [("vision", 9)]),                                       # nothing loaded: first come
    (line(("vision", 9), ("text", 5), last=("text", 0)), [("text", 5)]),                       # the loaded model goes on
    (line(("vision", 9), ("text", 5), last=("text", 0), streak=8), [("vision", 9)]),           # until its batch is done
    (line(("vision", 301), ("text", 5), last=("text", 0)), [("vision", 301)]),                 # or the other is overdue
    (line(("vision", 9), last=("text", 0), ended=999.0), []),                                  # its app may ask for the next page
    (line(("vision", 9), last=("text", 0)), [("vision", 9)]),
    (line(("text", 5), ("embed", 1), chat=("vision", 0)), []),                                 # an embed would push a model out
    (line(("text", 5), ("embed", 1), chat=("text", 0)), [("embed", 1)]),
    (line(("vision", 5), ("embed", 1), last=("vision", 0)), [("vision", 5)]),
    (line(("vision", 5), ("embed", 1), last=("vision", 0), streak=8), [("embed", 1)]),
    (line(("vision", 5), ("embed", 301), last=("vision", 0)), [("embed", 301)]),
    (line(("vision", 400), ("embed", 301), last=("vision", 0)), [("vision", 400)]),
    (line(("vision", 5), ("text", 1), embed=("embed", 0), last=("text", 0)), [("text", 1)]),
    (line(("vision", 5), embed=("embed", 0)), []),
    (line(("embed", 5), ("embed", 1)), [("embed", 5)]),
])
def test_whose_turn_it_is(lane, starts):
    assert may(lane) == starts


def test_a_repeat_keeps_its_place_and_one_model_reads_in_a_row():
    lane = ailane.Lane()
    held, go, order = threading.Event(), threading.Event(), []

    def hold():
        with lane.turn("text", True, True, "a", 5):
            held.set()
            go.wait(5)
    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    with pytest.raises(ailane.Busy) as e:
        with lane.turn("vision", True, False, "b", 0.05):
            pass
    assert e.value.after and "b" in lane.arrived and not lane.waiting

    def ask(model, key):
        with lane.turn(model, True, model == "text", key, 20):
            order.append(model)
    asks = [threading.Thread(target=ask, args=a) for a in (("vision", "b"), ("text", "c"), ("vision", "d"), ("text", "e"))]
    for a in asks:
        a.start()
    while len(lane.waiting) < 4:
        pass
    assert min(lane.waiting, key=lambda w: w.at).model == "vision" and "b" not in lane.arrived
    go.set()
    for a in asks + [t]:
        a.join(20)
    assert order == ["text", "text", "vision", "vision"] and lane.chat is None and not lane.waiting


def _local(purpose="text.extract", model="text-model"):
    from app import db, models
    con = db.connect()
    models.set_override(con, ADMIN, "hmfin", purpose, {"backend": "ollama", "model": model, "endpoint": "http://ai.test"}, False)
    con.close()


def _rows():
    from app import db
    con = db.connect()
    try:
        return ([dict(r) for r in con.execute("SELECT * FROM ai_call")], con.execute("SELECT COUNT(*) FROM ai_job").fetchone()[0])
    finally:
        con.close()


def test_a_busy_engine_answers_503_and_leaves_no_trace(gate, monkeypatch):  # noqa: F811
    c, auth, sent, answers = gate
    _local()
    lane = ailane.Lane()
    lane.chat = ailane._Ticket("vision", True, False, 0)
    monkeypatch.setattr(ailane, "of", lambda endpoint: lane)
    real = ailane.Lane.turn
    monkeypatch.setattr(ailane.Lane, "turn", lambda self, m, chat, home, key, wait: real(self, m, chat, home, key, 0.01))
    r = run(c, auth)
    assert r.status_code == 503 and r.json()["error"] == "busy" and int(r.headers["Retry-After"]) >= 1
    _embed_app(gate)
    assert embed(c, auth).status_code == 503
    assert sent == [] and _rows() == ([], 0)
    lane.chat = None
    answers.append({"message": {"content": '{"a": 1}'}, "eval_count": 3, "load_duration": 5 * 10**9})
    assert run(c, auth).status_code == 200
    row = _rows()[0][0]
    assert row["load_ms"] == 5000 and row["wait_ms"] >= 10 and row["ms"] < row["wait_ms"] + 1000


def test_a_local_model_that_ran_out_of_time_is_not_asked_twice(gate):  # noqa: F811
    c, auth, sent, answers = gate
    _local()
    answers += [aigate._Slow("timed out")]
    assert run(c, auth).json()["why"].endswith("timed out") and len(sent) == 1
    answers += [aigate._Retry("refused"), {"message": {"content": "{}"}}]
    assert run(c, auth).status_code == 200 and len(sent) == 3


def test_only_the_text_model_stays_loaded(gate, monkeypatch):  # noqa: F811
    c, auth, sent, answers = gate
    _local()
    answers += [{"message": {"content": "{}"}}] * 2
    run(c, auth)
    monkeypatch.setattr(aigate, "_home", lambda con, app: "text-model")
    run(c, auth)
    assert sent[0][1]["keep_alive"] == aigate.KEEP_OTHER and "keep_alive" not in sent[1][1]


def test_a_timeout_is_told_from_a_refused_connection(monkeypatch):
    import urllib.error
    for err, kind in ((TimeoutError("timed out"), aigate._Slow), (urllib.error.URLError(TimeoutError("timed out")), aigate._Slow),
                      (ConnectionRefusedError("no"), aigate._Retry)):
        monkeypatch.setattr(aigate.urllib.request, "urlopen", lambda *a, err=err, **k: (_ for _ in ()).throw(err))
        with pytest.raises(aigate._Retry) as e:
            aigate._post("http://ai.test/api/chat", {}, {})
        assert type(e.value) is kind
