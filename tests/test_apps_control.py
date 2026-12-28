"""Apps control (HMC#391): the Status fold's last two hours, its log, Start/Stop/Restart and
limits. Prometheus is a fake behind appcontrol.fetch, the agent the real one on the fake
driver (test_ops.Host): every assertion is about what was read, what was refused with nothing
written, and exactly which operation ran."""
import json
import time

import pytest

from app import appcontrol as ac, db, ops, pages, services
from test_ops import state
from test_secrets_ui import host, wait_idle  # noqa: F401  (host is a fixture)

NOW = 1_800_000_000


def ops_rows():
    con = db.connect()
    try:
        return [dict(r) for r in con.execute("SELECT id, kind, state, detail FROM ops ORDER BY id")]
    finally:
        con.close()


def manifest():
    con = db.connect()
    try:
        return ops.settings(con, "hmdemo")["manifest"]
    finally:
        con.close()


class Prom:
    """Grafana's data source proxy: per query substring, the points it answers (or raises)."""

    def __init__(self, answers=None, ds=True):
        self.answers = answers or {}
        self.asked = []
        self.ds = ds

    def __call__(self, con, svc, path):
        self.asked.append(path)
        if path == "api/datasources":
            return [{"type": "prometheus", "uid": "p1", "isDefault": True}] if self.ds else []
        from urllib.parse import parse_qs, urlsplit
        q = parse_qs(urlsplit(path).query)["query"][0]
        for key, pts in self.answers.items():
            if key in q:
                if isinstance(pts, Exception):
                    raise pts
                if callable(pts):
                    return pts()
                return {"data": {"result": [{"values": [[t, str(v)] for t, v in pts]}]}}
        return {"data": {"result": []}}


@pytest.fixture
def prom(monkeypatch):
    p = Prom()
    monkeypatch.setattr(ac, "fetch", p)
    monkeypatch.setattr(ac, "_DS", {})
    monkeypatch.setattr(services, "mode", lambda con, fold: ("hmc", "grafana", ""))
    return p


def full(v, every=60, upto=NOW):
    return [(t, v) for t in range(upto - ac.WINDOW, upto + 1, every)]


# --- logs ---------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, gone", [
    ("connect mongodb://unifi:s3cr3tpass@127.0.0.1:27117/ace", "s3cr3tpass"),
    ("GET /x Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc.def", "eyJhbGciOiJIUzI1NiJ9"),
    ("config password=hunter2hunter2 user=bob", "hunter2hunter2"),
    ('{"api_key": "sk-live-1234567890"}', "sk-live-1234567890"),
    ("DB_PASSWORD: correct-horse", "correct-horse"),
    ("set-cookie session=abcdef0123456789", "abcdef0123456789"),
])
def test_log_lines_mask_credentials(raw, gone):
    out = ac.mask(raw)
    assert gone not in out and ac.MASK in out


def test_log_lines_keep_ordinary_text():
    line = "GET /hmdemo/healthz 200 in 3 ms, 12 tokens counted"
    assert ac.mask(line) == line


# --- Prometheus reads --------------------------------------------------------------------

def test_series_ok_stale_and_none_are_told_apart(client, prom):
    prom.answers = {"cpu_seconds": full(0.5), "mem_usage": full(2 ** 27, upto=NOW - 900),
                    "probe_success": full(1)}
    con = db.connect()
    try:
        d = ac.series(con, "hmdemo", now=NOW)
    finally:
        con.close()
    by = {s["key"]: s for s in d["series"]}
    assert d["state"] == "ok" and d["end"] - d["start"] == 2 * 3600
    assert by["cpu"]["state"] == "ok" and by["cpu"]["latest"] == 0.5 and by["cpu"]["at"] == NOW
    assert by["memory"]["state"] == "stale" and "stale since" in ac.state_text(by["memory"])
    assert by["net_rx"]["state"] == "none" and by["net_rx"]["latest"] is None
    assert ac.state_text(by["net_rx"]).startswith("no data")
    assert ac.show(by["up"]["latest"], "up") == "up"
    # every query is a range over the window, a point a minute, the app's own labels only
    ranged = [p for p in prom.asked if "query_range" in p]
    assert len(ranged) == 6 and all("step=60" in p and f"start={NOW - 7200}" in p for p in ranged)
    assert all("hmdemo" in p for p in ranged)


def test_no_data_is_never_drawn_as_zero(client, prom):
    prom.answers = {"cpu_seconds": full(0.0)}
    con = db.connect()
    try:
        body = pages.metrics_body("hmdemo", ac.series(con, "hmdemo", now=NOW))
    finally:
        con.close()
    rows = body.split('<li class="hmc-spark__row"')[1:]
    cpu = next(r for r in rows if 'data-series="cpu"' in r)
    mem = next(r for r in rows if 'data-series="memory"' in r)
    assert "<polyline" in cpu and "0.0%" in cpu                  # a measured zero is a line
    assert "<svg" not in mem and "no data in the last 2 hours" in mem
    assert "a point a minute" in body


def test_a_gap_in_samples_breaks_the_line(client, prom):
    pts = full(1.0, upto=NOW - 3600)[-30:] + full(2.0)[-10:]   # two runs inside the window, an hour apart
    prom.answers = {"cpu_seconds": pts}
    con = db.connect()
    try:
        body = pages.metrics_body("hmdemo", ac.series(con, "hmdemo", now=NOW))
    finally:
        con.close()
    cpu = next(r for r in body.split("<li")[1:] if 'data-series="cpu"' in r)
    assert cpu.count("<polyline") == 2


def test_monitoring_off_says_so(client, monkeypatch):
    monkeypatch.setattr(services, "mode", lambda con, fold: ("off", None, "Monitoring is off."))
    monkeypatch.setattr(ac, "fetch", lambda *a: (_ for _ in ()).throw(AssertionError("no read")))
    con = db.connect()
    try:
        d = ac.series(con, "hmdemo", now=NOW)
    finally:
        con.close()
    assert d["state"] == "off" and d["series"] == []
    assert "Monitoring is off." in pages.metrics_body("hmdemo", d)


def test_one_failing_query_does_not_hide_the_others(client, prom):
    prom.answers = {"cpu_seconds": OSError("timed out"), "mem_usage": full(10 ** 8)}
    con = db.connect()
    try:
        d = ac.series(con, "hmdemo", now=NOW)
    finally:
        con.close()
    by = {s["key"]: s for s in d["series"]}
    assert by["cpu"]["state"] == "none" and "timed out" in ac.state_text(by["cpu"])
    assert by["memory"]["state"] == "ok"


def test_reads_share_one_deadline(client, prom, monkeypatch):
    monkeypatch.setattr(ac, "DEADLINE", 0.3)

    def slow():
        time.sleep(2)
        return {"data": {"result": []}}
    prom.answers = {"": slow}
    con = db.connect()
    t0 = time.monotonic()
    try:
        d = ac.series(con, "hmdemo", now=NOW)
    finally:
        con.close()
    assert time.monotonic() - t0 < 1.5
    assert d["state"] == "error" and "no answer within" in d["detail"]


def test_series_workers_read_the_database_on_their_own_thread(client, prom, monkeypatch):
    # live 2026-11-16: the real fetch reads Grafana's token through `con` inside the pool, and
    # the caller's connection refused the worker thread; the fake never touched it
    def touching(con, svc, path):
        con.execute("SELECT 1").fetchone()
        return Prom.__call__(prom, con, svc, path)
    monkeypatch.setattr(ac, "fetch", touching)
    prom.answers = {"cpu_seconds": full(0.5)}
    con = db.connect()
    try:
        d = ac.series(con, "hmdemo", now=NOW)
    finally:
        con.close()
    assert d["state"] == "ok" and not [s["error"] for s in d["series"] if s["error"]]


def test_declared_gauges_are_the_app_specific_series(client, prom):
    con = db.connect()
    try:
        con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    ("hmdemo", "HMDemo", "http://x/", "/hmdemo", json.dumps({"observability": {"series": [
                        {"name": "hmdemo_requests_total", "meaning": "requests"},
                        {"name": "hmdemo_queue_depth", "meaning": "Jobs waiting"},
                        {"name": "hmdemo_build_info", "meaning": "build"},
                        {"name": "bad name{}", "meaning": "x"},
                        {"name": "hmdemo_db_bytes", "meaning": "Database size"},
                        {"name": "hmdemo_third", "meaning": "not shown"}]}}), "enrolled", "{}", 0))
        prom.answers = {"hmdemo_queue_depth": full(3)}
        d = ac.series(con, "hmdemo", now=NOW)
    finally:
        con.close()
    apps = [s for s in d["series"] if s["key"].startswith("app")]
    assert [(s["title"], s["unit"]) for s in apps] == [("Jobs waiting", "short"), ("Database size", "bytes")]
    assert apps[0]["latest"] == 3 and apps[1]["state"] == "none"


# --- the page -----------------------------------------------------------------------------

@pytest.fixture
def stoppable(host, monkeypatch):
    """The fake driver's unit reads active always; this one reads inactive after a stop."""
    from app import agent
    inner = agent.transport
    flag = {"stopped": False}

    def transport(req, timeout):
        if req["verb"] == "stop":
            flag["stopped"] = True
        elif req["verb"] in ("restart", "apply"):
            flag["stopped"] = False
        resp = inner(req, timeout)
        if req["verb"] == "status" and resp["ok"] and flag["stopped"]:
            resp["out"]["unit"] = "inactive"
            for c in resp["out"].get("containers") or []:
                c["state"] = "exited"
        return resp
    monkeypatch.setattr(agent, "transport", transport)
    host.flag = flag
    return host


def test_status_fold_has_controls_lazy_reads_and_limits(stoppable, prom):
    c = stoppable.client
    page = c.get("/_hmc/ops/hmdemo/status").text
    assert 'action="/_hmc/ops/hmdemo/stop"' in page and 'action="/_hmc/ops/hmdemo/restart"' in page
    assert 'action="/_hmc/ops/hmdemo/start"' not in page            # running: no Start
    assert 'data-panel-src="/_hmc/ops/hmdemo/metrics?fragment=1"' in page
    assert 'data-panel-src="/_hmc/ops/hmdemo/logs?fragment=1"' in page
    assert 'action="/_hmc/ops/hmdemo/limits"' in page
    assert prom.asked == []                       # the page itself never waits on Prometheus
    prom.answers = {"cpu_seconds": full(1.0, upto=int(time.time()))}
    frag = c.get("/_hmc/ops/hmdemo/metrics?fragment=1")
    assert frag.status_code == 200 and "<polyline" in frag.text and "<html" not in frag.text


def test_logs_fold_is_masked_and_bounded(stoppable):
    stoppable.drv.log_tail = "\nlogin postgres://app:pa55word-here@db:5432/app"
    body = stoppable.client.get("/_hmc/ops/hmdemo/logs?fragment=1").text
    assert "pa55word-here" not in body and "&lt;masked&gt;@db" in body
    assert body.count("\n") <= pages.LOG_LINES + 2


def test_stop_needs_its_word_and_writes_nothing_without_it(stoppable):
    c, before = stoppable.client, len(ops_rows())
    n = len(stoppable.drv.calls)
    for word in ("", "Stop", "restart"):
        r = c.post("/_hmc/ops/hmdemo/stop", data={"confirm": word})
        assert r.status_code == 400
    assert len(ops_rows()) == before
    assert not [x for x in stoppable.drv.calls[n:] if x[0] in ("stop", "restart")]
    r = c.post("/_hmc/ops/hmdemo/stop", data={"confirm": "stop"}, follow_redirects=False)
    assert r.status_code == 303
    wait_idle()
    last = ops_rows()[-1]
    assert (last["kind"], last["state"]) == ("stop", "ok")
    assert [x[0] for x in stoppable.drv.calls[n:] if x[0] in ("stop", "restart")] == ["stop"]
    page = c.get("/_hmc/ops/hmdemo/status").text
    assert 'action="/_hmc/ops/hmdemo/start"' in page and 'action="/_hmc/ops/hmdemo/stop"' not in page


def test_start_and_restart_are_their_own_rows(stoppable):
    c = stoppable.client
    c.post("/_hmc/ops/hmdemo/stop", data={"confirm": "stop"})
    wait_idle()
    n = len(stoppable.drv.calls)
    assert c.post("/_hmc/ops/hmdemo/start", data={}, follow_redirects=False).status_code == 303
    wait_idle()
    assert ops_rows()[-1]["kind"] == "start" and ops_rows()[-1]["state"] == "ok"
    assert c.post("/_hmc/ops/hmdemo/restart", data={"confirm": "nope"}).status_code == 400
    assert c.post("/_hmc/ops/hmdemo/restart", data={"confirm": "restart"}, follow_redirects=False).status_code == 303
    wait_idle()
    assert ops_rows()[-1]["kind"] == "restart" and ops_rows()[-1]["state"] == "ok"
    assert [x[0] for x in stoppable.drv.calls[n:] if x[0] in ("stop", "restart")] == ["restart", "restart"]


def test_hmc_is_not_controlled_here(admin):
    assert admin.post("/_hmc/ops/hmc/stop", data={"confirm": "stop"}).status_code == 400
    assert admin.post("/_hmc/ops/hmc/restart", data={"confirm": "restart"}).status_code == 400
    assert "Restart HMC" in pages.control_row("/_hmc/ops/hmc", "hmc", True, False)


def test_controls_are_admin_only(client):
    for path in ("stop", "restart", "start", "limits"):
        r = client.post(f"/_hmc/ops/hmdemo/{path}", data={"confirm": path}, follow_redirects=False)
        assert r.status_code in (302, 303, 401, 403, 404)
        assert ops_rows() == []
    assert client.get("/_hmc/ops/hmdemo/metrics", follow_redirects=False).status_code in (302, 303, 307)


@pytest.mark.parametrize("memory, cpu", [("512M", ""), ("1.5Gi", ""), ("0Mi", ""), ("", "1"), ("", "0m"), ("abc", "500m")])
def test_limits_refused_keep_what_was_typed_and_write_nothing(stoppable, memory, cpu):
    before, rows = manifest(), len(ops_rows())
    r = stoppable.client.post("/_hmc/ops/hmdemo/limits", data={"memory": memory, "cpu": cpu})
    assert r.status_code == 400
    assert manifest() == before and len(ops_rows()) == rows
    assert f'value="{cpu}"' in r.text           # memory is the grade's, not typed (HMC#258)
    assert 'role="alert"' in r.text


def test_limits_the_agent_refuses_keep_input_too(stoppable, monkeypatch):
    # a tmpfs over the agent's 4096 MB: its plan refuses the whole manifest (the memory limit
    # it used to miss is now always the grade's, HMC#258)
    con = db.connect()
    try:
        m = ops.settings(con, "hmdemo")["manifest"]
        ops.save_settings(con, "hmdemo", manifest={**m, "tmpfs": [{"mount": "/tmp", "size_mb": 5000}],
                                                   "limits": {"memory": "256Mi"}})
    finally:
        con.close()
    before, rows = manifest(), len(ops_rows())
    r = stoppable.client.post("/_hmc/ops/hmdemo/limits", data={"memory": "", "cpu": "250m"})
    assert r.status_code == 400 and "agent refuses" in r.text and 'value="250m"' in r.text
    assert manifest() == before and len(ops_rows()) == rows


def test_limits_apply_is_one_update_of_the_running_tag(stoppable):
    tag = manifest()["image"].rpartition(":")[2]
    r = stoppable.client.post("/_hmc/ops/hmdemo/limits", data={"memory": "256Mi", "cpu": "1500m"},
                              follow_redirects=False)
    assert r.status_code == 303
    wait_idle()
    last = ops_rows()[-1]
    assert (last["kind"], last["state"]) == ("limits", "ok"), last
    assert manifest()["limits"] == {"cpu": "1500m"}       # stored as typed, sent sized
    assert manifest()["image"].endswith(":" + tag)
    applies = [r for r in stoppable.reqs if r["verb"] == "apply"]
    assert applies[-1]["manifest"]["limits"] == {"memory": "256Mi", "cpu": "1500m"}
    page = stoppable.client.get("/_hmc/ops/hmdemo/status").text
    assert "256Mi memory · 1500m CPU" in page and "Memory from the solution size S" in page
    assert 'id="f-lim-mem"' in page and 'value="256Mi"' in page
    # an empty CPU takes its limit off; the pod keeps the grade's memory
    stoppable.client.post("/_hmc/ops/hmdemo/limits", data={"memory": "256Mi", "cpu": ""})
    wait_idle()
    assert "limits" not in manifest()
    assert [r for r in stoppable.reqs if r["verb"] == "apply"][-1]["manifest"]["limits"] == {"memory": "256Mi"}


def test_a_typed_memory_wins_over_the_solution_size(stoppable):
    """a memory typed in Limits wins over app/sizing-grades.txt's grade, is kept
    out of the manifest, survives the next update, and empty gives the grade's back."""
    from app import sizing
    r = stoppable.client.post("/_hmc/ops/hmdemo/limits", data={"memory": "768Mi", "cpu": ""},
                              follow_redirects=False)
    assert r.status_code == 303
    wait_idle()
    assert [r for r in stoppable.reqs if r["verb"] == "apply"][-1]["manifest"]["limits"] == {"memory": "768Mi"}
    assert "limits" not in manifest()
    assert sizing.override("hmdemo") == "768Mi"
    page = stoppable.client.get("/_hmc/ops/hmdemo/status").text
    assert "768Mi memory" in page and "Memory yours; solution size S says 256Mi" in page
    # a malformed one is refused, nothing written
    r = stoppable.client.post("/_hmc/ops/hmdemo/limits", data={"memory": "lots", "cpu": ""})
    assert r.status_code == 400 and sizing.override("hmdemo") == "768Mi"
    # empty is the solution size's again
    stoppable.client.post("/_hmc/ops/hmdemo/limits", data={"memory": "", "cpu": ""})
    wait_idle()
    assert sizing.override("hmdemo") is None
    assert [r for r in stoppable.reqs if r["verb"] == "apply"][-1]["manifest"]["limits"] == {"memory": "256Mi"}
