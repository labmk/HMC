"""The inflow run (HMC#507): when it runs, that it stays local, what it removes and how it judges."""
import datetime
import json
import zlib
import zoneinfo

import pytest

from app import agent, aigate, attention, inflow, inflowfiles, jobs, loadrun, tasks
from test_operational_buttons import ACTOR, PERSON, store  # noqa: F401

BERLIN = zoneinfo.ZoneInfo("Europe/Berlin")
NIGHT = {"when": "01:00", "scale": "full"}


def at(text):
    return int(datetime.datetime.fromisoformat(text).replace(tzinfo=BERLIN).timestamp())


@pytest.fixture
def berlin(monkeypatch):
    monkeypatch.setattr(attention, "_household_tz", lambda con: BERLIN)


def instance(con, app="hmfinload", contract=None):
    con.execute("INSERT INTO inflow_apps (app, live, upstream, contract, manifest, job, at) VALUES (?,?,?,?,'{}','j',0)",
                (app, app[:-4], "http://x.invalid/", json.dumps(contract or {})))


# ------------------------------------------------------------ when
def test_it_starts_at_the_next_hour_asked_for(store, berlin):
    assert inflow.start_at(store, "01:00", at("2026-12-22 21:00")) == at("2026-12-23 01:00")
    assert inflow.start_at(store, "01:00", at("2026-12-22 00:30")) == at("2026-12-22 01:00")
    # the night the clock goes forward is an hour shorter, the start is still 01:00
    assert inflow.start_at(store, "01:00", at("2026-03-28 02:00")) == at("2026-03-29 01:00")


def test_a_night_run_feeds_nothing_after_five():
    two, one = 7200, 3600
    assert inflow.feed_end(at("2026-12-22 01:00"), two, BERLIN) == at("2026-12-22 03:00")
    assert inflow.feed_end(at("2026-12-22 04:30"), two, BERLIN) == at("2026-12-22 05:00")
    assert inflow.feed_end(at("2026-12-22 23:30"), 6 * one, BERLIN) == at("2026-12-23 05:00")
    assert inflow.feed_end(at("2026-12-22 14:00"), two, BERLIN) == at("2026-12-22 16:00")


def test_it_waits_in_its_own_lane_and_holds_nothing_up(store):
    jid = tasks.start(store, ACTOR, "inflow", NIGHT)
    job = jobs.get(store, jid)
    now = job["not_before"]
    assert job["progress"]["phase"].startswith("Planned at ")
    assert jobs._pick(store, jobs.OWN_LANE, now - 60) is None and jobs._pick(store, "main", now) is None
    other = jobs.enqueue(store, "benchmark", "ollama", ACTOR, {})
    assert jobs._pick(store, "main", now)["id"] == other
    assert jobs._pick(store, jobs.OWN_LANE, now)["id"] == jid
    # a job that measures the host never runs beside it
    store.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,))
    assert jobs._pick(store, "main", now) is None
    store.execute("UPDATE jobs SET state='queued' WHERE id=?", (jid,))
    store.execute("UPDATE jobs SET state='running' WHERE id=?", (other,))
    assert jobs._pick(store, jobs.OWN_LANE, now) is None


def test_a_missed_night_is_not_made_up_by_day(store):
    jid = tasks.start(store, ACTOR, "inflow", NIGHT)
    assert jobs._pick(store, jobs.OWN_LANE, jobs.get(store, jid)["not_before"] + jobs.LATE + 1) is None
    assert jobs.get(store, jid)["state"] == "failed"


@pytest.mark.parametrize("payload", [{}, {"when": "25:00", "scale": "full"}, {"when": "now", "scale": "huge"},
                                     {"when": "", "scale": "full"}, {**NIGHT, "app": "hmfin"}])
def test_payload_is_bounded(store, payload):
    with pytest.raises(ValueError):
        tasks.start(store, ACTOR, "inflow", payload)


# ------------------------------------------------------------ local only
def test_an_instance_never_gets_a_cloud_model(store, monkeypatch):
    monkeypatch.setattr("app.models.engine_endpoint", lambda con: "http://ollama.invalid:11434")
    instance(store)
    for purpose in ("text.extract", "text.label", "text.ask", "vision.describe", "vision.extract", "embed.text"):
        value = aigate.resolve(store, "hmfinload", purpose)
        assert value["backend"] == "ollama", purpose
    doc = {"settings": [{"key": "m", "type": "purpose", "ref": "ai/vision.extract", "default": None,
                         "choices": ["ollama", "openai"]},
                        {"key": "lang", "type": "string", "ref": "hm/language", "default": "en"}],
           "profile": ["birth_date"]}
    store.execute("UPDATE inflow_apps SET contract=?", (json.dumps(doc),))
    state = inflow.app_state(store, inflow.row(store, "hmfinload"))
    assert state["settings"]["m"]["backend"] == "ollama" and state["settings"]["lang"] == "en"
    assert [p["handle"] for p in state["people"]] == [PERSON] and state["version"]
    assert state["household"][0]["birth_date"] is None


# ------------------------------------------------------------ removal
def test_removal_takes_the_rows_and_keeps_what_the_agent_could_not_remove(store, monkeypatch):
    for app in ("hmfinload", "hmtripload", "hmbiload"):
        instance(store, app)
        aigate.meter(store, app, "text.ask", "j", "", "ollama", "m", 1, 1, None, "", "ok", 1)
    asked = []

    def call(who, verb, app=None, **kw):
        asked.append((verb, app, kw))
        if app == "hmtripload":
            raise agent.Error("agent unreachable")
        if app == "hmbiload":
            raise agent.Error("hmbiload is not a throwaway app")
        return {}
    monkeypatch.setattr(agent, "call", call)
    assert inflow.remove_all(store, ACTOR) == ["hmtripload"]
    assert inflow.names(store) == {"hmtripload"}
    assert {r[0] for r in store.execute("SELECT app FROM ai_call")} == {"hmtripload"}
    assert all(v == "remove" and kw == {"confirm": a, "data": "delete"} for v, a, kw in asked)


def test_a_failed_run_is_cleaned_up_too(store, monkeypatch):
    jid = tasks.start(store, ACTOR, "inflow", {"when": "now", "scale": "short"})
    store.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,))
    ctx = jobs.Context(store, jobs.get(store, jid), lambda p: "t")

    def broken(ctx):
        instance(store)
        raise jobs.Cancelled("Cancelled.")
    monkeypatch.setattr(inflow, "_run", broken)
    monkeypatch.setattr(agent, "call", lambda *a, **k: {})
    with pytest.raises(jobs.Cancelled):
        inflow.run(ctx)
    assert not inflow.names(store)


def test_a_kill_in_an_instance_is_the_verdicts_and_no_attention_item(monkeypatch):
    monkeypatch.setitem(attention.OOM, "kills", [{"at": 100, "pod": "hmfinload", "container": "hmfinload-app"},
                                                 {"at": 100, "pod": "hmfin", "container": "hmfin-app"}])
    (item,) = attention._oom_items({"hmfin": "HMFin"}, 160, BERLIN)
    assert "HMFin" in json.dumps(item)


# ------------------------------------------------------------ figures
def test_read_times_follow_the_queue():
    sent = [{"at": t, "status": s, "read": None} for t, s in ((0, 201), (10, 0), (20, 201), (30, 201))]
    inflow.mark_read(sent, 2, 50)
    assert [i["read"] for i in sent] == [50, None, None, None]
    inflow.mark_read(sent, 0, 90)
    assert [i["read"] for i in sent] == [50, None, 70, 60]


def sample(oom=0, used=500, cpu=0):
    return {"load": [3.0], "cores": 6, "ticks": {"total": 1000 + cpu, "idle": 900}, "pressure": {"cpu": {"some": 60.0}},
            "containers": [{"app": "hmfinload", "container": "hmfinload-app", "id": "a", "used": used, "current": 990,
                            "peak": 990, "limit": 1000, "oom": oom, "cpu_us": cpu * 1000000, "throttled_us": 0}]}


def test_samples_sum_since_the_run_began():
    s = inflow.Samples()
    for x in (sample(oom=1), sample(oom=3, used=700, cpu=100), sample(oom=3, used=100, cpu=100)):
        s.add(x)
    pod = s.pods["hmfinload"]
    assert (pod["oom"], pod["used"], pod["cpu_s"], s.pressure, s.cpu_share()) == (2, 700, 100.0, 60.0, 100.0)


FEED = {"app": "hmfin", "sent": 9, "refused": 0, "statuses": [], "read_1x_max": 100, "unread_1x": 0}
MODEL = {"backend": "ollama", "model": "qwen3:30b", "calls": 9, "loads": 1, "tokens_s": 1.4, "cloud": False}


def test_the_first_failed_budget_is_the_named_bottleneck():
    s = inflow.Samples()
    s.add(sample(used=100))
    reads = [{"label": "hmfoto", "action": "page", "s": 0.1, "ok": True}] * loadrun.MIN_SAMPLES
    v = inflow.judge([{**FEED, "read_1x_max": 900}], s, [MODEL], reads, "", False)
    assert not v["pass"] and v["bottleneck"] == "the model: qwen3:30b at 1.4 tokens/s"
    failed = {c["check"] for c in v["checks"] if c["result"] == "fail"}
    assert failed == {"slowest model", "hmfin read at 1x", "CPU pressure"}
    s.add(sample(oom=2, used=950))
    v = inflow.judge([FEED], s, [{**MODEL, "tokens_s": 5}], reads, "", False)
    assert v["bottleneck"].startswith("memory: hmfinload x2")
    s = inflow.Samples()
    s.add({**sample(used=100), "pressure": None})
    v = inflow.judge([FEED], s, [{**MODEL, "tokens_s": 5}], reads, "", False)
    assert v["pass"] and v["bottleneck"] is None
    assert not inflow.judge([FEED], s, [{**MODEL, "cloud": True}], reads, "", False)["pass"]
    bad = {**MODEL, "tokens_s": 5, "failed": 4, "why": [{"why": "ollama/qwen3:30b: timed out", "n": 4}]}
    v = inflow.judge([FEED], s, [bad], reads, "", False)
    assert v["bottleneck"] == "the model: qwen3:30b failed 4 of 9 calls"
    assert "timed out x4" in next(c for c in v["checks"] if c["check"] == "failed model calls")["value"]
    late = {**MODEL, "tokens_s": 5, "busy_s": 1200}
    assert inflow.judge([{**FEED, "read_1x_max": 900}], s, [late], reads, "", False)["bottleneck"] \
        == "hmfin falls behind its inflow: qwen3:30b worked 20 min"


def test_loads_are_what_came_into_the_engine_and_failures_keep_their_reason(store, monkeypatch):
    monkeypatch.setattr("app.models.engine_endpoint", lambda con: "http://ollama.invalid:11434")
    s = inflow.Samples()
    for names in ({"text", "vlm"}, {"text"}, {"text", "vlm"}, set(), {"text"}):
        s.add_models(names)
    assert s.loads == {"vlm": 1, "text": 1}
    instance(store)
    for outcome, why, load in (("ok", "", 2000), ("error", "timed out", None), ("error", "timed out", None), ("ok", "", 5)):
        aigate.meter(store, "hmfinload", "text.ask", "j", "basic", "ollama", "vlm", 1, 1, None, "", outcome, 1, why,
                     load_ms=load, wait_ms=4000)
    m, = inflow.model_figures(store, ["hmfinload"], {"vlm": 3})
    assert (m["loads"], m["failed"], m["why"], m["wait_s"], m["wait_max_s"], m["home"]) \
        == (3, 2, [{"why": "timed out", "n": 2}], 16, 4, False)


def test_the_page_shows_the_verdict(store):
    jid = tasks.start(store, ACTOR, "inflow", NIGHT)
    s = inflow.Samples()
    s.add(sample(used=950))
    result = {"verdict": inflow.judge([FEED], s, [MODEL], [], "no <b>person</b>", False), "left": ["hmbiload"], "skipped": {}}
    store.execute("UPDATE jobs SET state='succeeded', result=? WHERE id=?", (json.dumps(result), jid))
    html = tasks.loadtests(store)
    assert "Bottleneck: memory: hmfinload at 95% of its limit" in html and "hmbiload" in html
    assert 'value="01:00"' in html and "no &lt;b&gt;" in html


# ------------------------------------------------------------ the files
def test_every_item_is_new_and_well_formed():
    import random
    for live, (_, make, _q) in inflow.FEEDS.items():
        if make is None or live == "hmfoto":
            continue
        rnd = random.Random(1)
        items = [make(rnd, n) for n in range(1, 5)]
        assert len({i[3] for i in items}) == 4, live
        for _, name, mime, data in items:
            assert {"application/pdf": data.startswith(b"%PDF"), "image/png": data.startswith(b"\x89PNG")}.get(mime, data.isascii()), name


def test_a_photo_is_camera_sized_and_a_scan_has_no_text():
    pic = inflowfiles.jpeg(1, 640, 480)
    assert pic[:2] == b"\xff\xd8" and pic[-2:] == b"\xff\xd9" and pic != inflowfiles.jpeg(2, 640, 480)
    pdf = inflowfiles.scan_pdf([["TOTAL"]])
    body = pdf[pdf.index(b"/Filter/FlateDecode"):]
    body = body[body.index(b"stream\n") + 7:]
    assert len(zlib.decompressobj().decompress(body)) == inflowfiles.SCAN[0] * inflowfiles.SCAN[1] and b"/Font" not in pdf
