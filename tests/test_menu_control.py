"""Apps control for native clients (HMC#391, hm-menu/1): the Status group's Start/Stop/Restart,
Last 2 hours and Limits. Per the issue's verify: invented running, stopped and unhealthy apps,
admin and member; bounded metric and log reads with missing and stale said; Cancel (reading
the menu and every read it names) is zero operations; each submit makes exactly its mutation;
a refusal is 400 with nothing written, so the client keeps the person's draft."""
import json
import sys
import time
from pathlib import Path

from app import ops
from test_apps_control import full, manifest, ops_rows, prom, stoppable  # noqa: F401  (fixtures)
from test_menu import API, member, nodes, reads
from test_person_api import H, _bearer
from test_secrets_ui import host, wait_idle  # noqa: F401  (host is a fixture)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "hmkit" / "tools"))
import hmcontract  # noqa: E402

BASE = "apps/catalogue/hmdemo"
MUTATING = {"stop", "restart", "apply", "pull", "secret.set", "remove", "wipe", "move", "rollback"}


def status_group(c, tok):
    body = c.get(API + "menu/apps/hmdemo", headers=H(tok)).json()
    assert hmcontract.menu_children_errors(body, BASE) == []
    return next(n for n in body["children"] if n["id"] == f"{BASE}/status")


def group(c, tok, section):
    body = c.get(API + "menu/apps/hmdemo", headers=H(tok)).json()
    return next(n for n in body["children"] if n["id"] == f"{BASE}/{section}")


def ids(group):
    return [n["id"][len(BASE) + 1:] for n in group["children"]]


def commands(g):
    return {x["id"]: x for x in g["children"][0]["commands"]}


def mutations(host, since):
    """The agent verbs that change the host, sent since `since` (an index into host.reqs)."""
    return [r["verb"] for r in host.reqs[since:] if r["verb"] in MUTATING]


def test_running_app_offers_stop_restart_metrics_limits(stoppable, prom):
    c = stoppable.client
    tok = _bearer(c)
    g = status_group(c, tok)
    assert ids(g)[:3] == ["status/facts", "status/update", "status/limits"]
    cmds = commands(g)
    assert list(cmds) == ["rollback", "stop", "restart"] and all(x["poll"] for x in cmds.values())
    assert "observability/metrics" in ids(group(c, tok, "observability"))     # metrics read as observing
    by = {n["id"][len(BASE) + 1:]: n for n in g["children"] + group(c, tok, "observability")["children"]}
    assert cmds["stop"]["confirm"]["word"] == "stop" and cmds["restart"]["confirm"]["word"] == "restart"
    assert by["observability/metrics"]["kind"] == "series" and by["status/limits"]["submit"]["method"] == "PUT"
    assert prom.asked == []                      # the menu never waits on Prometheus


def test_stopped_app_offers_start_not_stop(stoppable):
    c = stoppable.client
    tok = _bearer(c)
    stoppable.flag["stopped"] = True
    from app import agent
    agent.forget()
    cmds = commands(status_group(c, tok))
    assert "start" in cmds and "stop" not in cmds


def test_cancel_is_zero_operations(stoppable, prom):
    """Opening every node and reading everything it names, then closing unsent, changes nothing."""
    c = stoppable.client
    tok = _bearer(c)
    rows, n = len(ops_rows()), len(stoppable.reqs)
    body = c.get(API + "menu/apps/hmdemo", headers=H(tok)).json()
    for node in nodes(body["children"]):
        for path in reads(node):
            assert c.get(API + path.replace("{app}", "hmdemo"), headers=H(tok)).status_code == 200, path
    assert len(ops_rows()) == rows and mutations(stoppable, n) == []


def test_member_gets_404_for_every_control_route(stoppable):
    c = stoppable.client
    tok = _bearer(c)
    itok = member(c, tok)
    rows, n = len(ops_rows()), len(stoppable.reqs)
    for method, path, body in [("get", "metrics", None), ("get", "limits", None), ("get", "logs", None),
                               ("put", "limits", {"memory": "1Gi", "cpu": ""}),
                               ("post", "start", {}), ("post", "stop", {"confirm": "stop"}),
                               ("post", "restart", {"confirm": "restart"})]:
        r = getattr(c, method)(API + f"ops/apps/hmdemo/{path}", headers=H(itok),
                               **({"json": body} if body is not None else {}))
        assert r.status_code == 404, (path, r.status_code)
    assert len(ops_rows()) == rows and mutations(stoppable, n) == []


def test_stop_and_restart_need_their_word_then_do_exactly_that(stoppable):
    c = stoppable.client
    tok = _bearer(c)
    rows, n = len(ops_rows()), len(stoppable.reqs)
    for verb in ("stop", "restart"):
        for body in ({}, {"confirm": ""}, {"confirm": verb.upper()}, {"confirm": "start"}):
            r = c.post(API + f"ops/apps/hmdemo/{verb}", headers=H(tok), json=body)
            assert r.status_code == 400 and "confirm" in r.json()["error"]
    assert len(ops_rows()) == rows and mutations(stoppable, n) == []
    r = c.post(API + "ops/apps/hmdemo/stop", headers=H(tok), json={"confirm": "stop"})
    assert r.status_code == 202
    wait_idle()
    assert mutations(stoppable, n) == ["stop"] and ops_rows()[-1]["kind"] == "stop"
    # start on a stopped app: one restart call, its own row; again while it runs: refused
    r = c.post(API + "ops/apps/hmdemo/start", headers=H(tok), json={})
    assert r.status_code == 202
    wait_idle()
    assert mutations(stoppable, n) == ["stop", "restart"] and ops_rows()[-1]["kind"] == "start"
    rows = len(ops_rows())
    r = c.post(API + "ops/apps/hmdemo/start", headers=H(tok), json={})
    assert r.status_code == 400 and "already running" in r.json()["error"]
    assert len(ops_rows()) == rows
    r = c.post(API + "ops/apps/hmdemo/restart", headers=H(tok), json={"confirm": "restart"})
    assert r.status_code == 202
    wait_idle()
    assert mutations(stoppable, n) == ["stop", "restart", "restart"] and ops_rows()[-1]["kind"] == "restart"


def test_a_token_keeps_its_unconfirmed_restart(stoppable):
    """HMChatOps' /stop and /restart confirm in the chat; the token routes stay as they were."""
    from app import apitokens, db
    con = db.connect()
    try:
        secret = apitokens.create(con, "mikolas", "chatops", ["apps.restart"])
    finally:
        con.close()
    stoppable.client.cookies.clear()
    r = stoppable.client.post(API + "ops/apps/hmdemo/restart", headers=H(secret))
    assert r.status_code == 202
    wait_idle()
    assert ops_rows()[-1]["kind"] == "restart"


def test_hmc_has_no_control_nodes_or_routes(admin):
    tok = _bearer(admin)
    for verb, body in (("start", {}), ("stop", {"confirm": "stop"}), ("restart", {"confirm": "restart"})):
        assert admin.post(API + f"ops/apps/hmc/{verb}", headers=H(tok), json=body).status_code == 404


def test_metrics_resource_is_bounded_and_says_missing_and_stale(stoppable, prom):
    c = stoppable.client
    tok = _bearer(c)
    now = int(time.time())
    prom.answers = {"cpu_seconds": full(0.25, upto=now), "mem_usage": full(2 ** 28, upto=now - 1200),
                    "probe_success": full(0, upto=now)}          # unhealthy: the probe fails
    r = c.get(API + "ops/apps/hmdemo/metrics", headers=H(tok))
    assert r.status_code == 200
    d = r.json()
    items = {i["id"]: i for i in d["items"]}
    assert set(items) == {"cpu", "memory", "net_rx", "net_tx", "probe", "up"}
    assert all(set(i) == {"id", "title", "facts"} and all(isinstance(v, str) for v in i["facts"].values())
               for i in d["items"])
    assert items["cpu"]["facts"]["state"] == "current" and items["cpu"]["facts"]["unit"] == "%"
    assert items["cpu"]["facts"]["window"] == "2 hours" and items["cpu"]["facts"]["latest_at"]
    assert items["memory"]["facts"]["state"] == "stale" and "stale since" in items["memory"]["facts"]["value"]
    assert items["net_tx"]["facts"]["state"] == "no data" and items["net_tx"]["facts"]["low"] == ""
    assert items["up"]["facts"]["value"].startswith("down")
    assert d["end"] - d["start"] == 7200 and d["step"] == 60
    assert all(len(s["points"]) <= 121 for s in d["series"])
    by = {s["id"]: s for s in d["series"]}
    assert by["net_tx"]["points"] == [] and by["cpu"]["points"][-1][1] == 0.25
    assert (by["cpu"]["state"], by["memory"]["state"], by["net_tx"]["state"]) == ("current", "stale", "no data")
    assert hmcontract.series_errors(d) == []     # contract 1.45, the pinned checker


def test_metrics_with_monitoring_off_is_an_answer_not_an_error(stoppable, monkeypatch):
    from app import services
    monkeypatch.setattr(services, "mode", lambda con, fold: ("off", None, "Monitoring is off."))
    tok = _bearer(stoppable.client)
    d = stoppable.client.get(API + "ops/apps/hmdemo/metrics", headers=H(tok)).json()
    assert d["items"] == [] and d["state"] == "off" and d["detail"] == "Monitoring is off."
    assert hmcontract.series_errors(d) == []


def test_logs_are_masked_and_bounded(stoppable):
    stoppable.drv.log_tail = "\nboot redis://default:r3dis-secret-value@cache:6379"
    tok = _bearer(stoppable.client)
    lines = stoppable.client.get(API + "ops/apps/hmdemo/logs?lines=5000", headers=H(tok)).json()["lines"]
    assert len(lines) <= 1000 and not any("r3dis-secret-value" in x for x in lines)
    assert lines[-1] == "boot redis://<masked>@cache:6379"


def test_limits_read_edit_apply_and_refusal_writes_nothing(stoppable):
    c = stoppable.client
    tok = _bearer(c)
    # the install applied the grade's memory (HMC#258)
    assert c.get(API + "ops/apps/hmdemo/limits", headers=H(tok)).json() == {"values": {"memory": "256Mi", "cpu": ""}}
    before, rows, n = manifest(), len(ops_rows()), len(stoppable.reqs)
    for body in ({"memory": "512M", "cpu": ""}, {"memory": "", "cpu": "0m"}, {"memory": 512, "cpu": ""},
                 {"memory": "1Gi", "cpu": "", "image": "x"}):
        r = c.put(API + "ops/apps/hmdemo/limits", headers=H(tok), json=body)
        assert r.status_code == 400 and r.json()["error"], body
    assert manifest() == before and len(ops_rows()) == rows and mutations(stoppable, n) == []
    # HMC#258: memory is the solution size's; sending back that value applies the CPU
    r = c.put(API + "ops/apps/hmdemo/limits", headers=H(tok), json={"memory": "256Mi", "cpu": "750m"})
    assert r.status_code == 202
    wait_idle()
    last = ops_rows()[-1]
    assert (last["kind"], last["state"]) == ("limits", "ok") and r.json()["op"] == last["id"]
    assert manifest()["limits"] == {"cpu": "750m"}        # stored as typed, sent sized
    assert mutations(stoppable, n) == ["pull", "apply"]
    assert c.get(API + "ops/apps/hmdemo/limits", headers=H(tok)).json()["values"] == {"memory": "256Mi", "cpu": "750m"}
    assert c.get(API + "ops/apps/hmdemo", headers=H(tok)).json()["values"]["limits"] == "memory 256Mi, cpu 750m"
    # a typed memory wins over the solution size's; a PUT without it keeps it
    for body in ({"memory": "768Mi", "cpu": "750m"}, {"cpu": "750m"}):
        r = c.put(API + "ops/apps/hmdemo/limits", headers=H(tok), json=body)
        assert r.status_code == 202, r.text
        wait_idle()
        assert [x for x in stoppable.reqs if x["verb"] == "apply"][-1]["manifest"]["limits"] == {"memory": "768Mi", "cpu": "750m"}
    assert c.get(API + "ops/apps/hmdemo/limits", headers=H(tok)).json()["values"] == {"memory": "768Mi", "cpu": "750m"}
    r = c.put(API + "ops/apps/hmdemo/limits", headers=H(tok), json={"memory": "", "cpu": "750m"})
    assert r.status_code == 202
    wait_idle()
    # GET menu (and so any search index) carries no value of these reads
    assert "750m" not in json.dumps(c.get(API + "menu/apps/hmdemo", headers=H(tok)).json())
