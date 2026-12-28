"""HMC#62 part 7: HMC's own metrics, HMC monitored like an app, and the infrastructure and
overview dashboards that come with it (app/metrics.py, services.py)."""
import json
import re

import pytest

from app import web  # noqa: F401  (first: the import order the module cycle needs)
from app import agent, config, db, house as housechecks, metrics, registry, services
from tests.test_services import TREE, Grafana, _app, house  # noqa: F401  (fixtures)
from conftest import section


class HouseGrafana(Grafana):
    """The fake Grafana, plus search, preferences and the data source proxy; `site` stands for
    the site board files HMC reads through the agent."""

    def __init__(self):
        super().__init__()
        self.home, self.site, self.names, self.where = "", [], set(), {}

    def __call__(self, con, svc, method, path, body=None, missing_ok=False):
        if (method, path) == ("POST", "api/dashboards/db"):
            self.where[body["dashboard"]["uid"]] = body["folderUid"]
        if path.startswith("api/search"):
            self.calls.append((method, path))
            folder = path.split("folderUIDs=")[1]
            return [{"uid": u} for u in self.dashboards if self.where.get(u) == folder]
        if path == "api/org/preferences":
            self.calls.append((method, path))
            if method == "PATCH":
                self.home = body["homeDashboardUID"]
                return {}
            return {"homeDashboardUID": self.home}
        if (method, path) == ("GET", "api/v1/provisioning/alert-rules"):
            return list(self.rules.values())
        if path.startswith("api/datasources/proxy/uid/PBFA97/api/v1/metadata"):
            return {"data": {"smartctl_device_temperature": [{"type": "gauge", "help": "Temperature"}]}}
        if path.startswith("api/datasources/proxy/uid/PBFA97/api/v1/query"):
            self.calls.append((method, "query"))
            return {"data": {"result": [{"metric": {"__name__": n}} for n in sorted(self.names)]}}
        return super().__call__(con, svc, method, path, body, missing_ok)


@pytest.fixture
def selfwatch(house, monkeypatch):  # noqa: F811
    gf, calls = HouseGrafana(), []
    monkeypatch.setattr(services, "_gf", gf)
    monkeypatch.setattr(services, "_site_boards", lambda svc: ([json.loads(json.dumps(b)) for b in gf.site], []))
    real = agent.call

    def call(who, verb, app=None, **a):
        if not verb.startswith("monitor."):
            return real(who, verb, app, **a)
        calls.append((verb, app, a))
        return {}
    monkeypatch.setattr(agent, "call", call)
    monkeypatch.setattr(services, "exposition", lambda url: {})
    return gf, calls


def _exprs(d: dict) -> list[str]:
    out = []
    for p in d["panels"]:
        for q in [p] + p.get("panels", []):
            out += [t["expr"] for t in q.get("targets", [])]
    return out


def test_metrics_gate_is_the_lan_without_forwarding():
    assert metrics.allowed("192.168.15.10", {})
    assert metrics.allowed("127.0.0.1", {})
    assert not metrics.allowed("192.168.15.10", {"x-forwarded-for": "10.0.0.1"})      # came through Traefik
    assert not metrics.allowed("192.168.15.10", {"cf-connecting-ip": "1.2.3.4"})      # through the tunnel
    assert not metrics.allowed("8.8.8.8", {})
    assert not metrics.allowed("testclient", {})


def test_metrics_route_refuses_and_answers(client, monkeypatch):
    assert client.get("/_hmc/metrics").status_code == 404        # the test client is no address
    monkeypatch.setattr(metrics, "allowed", lambda host, headers: True)
    r = client.get("/_hmc/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    fams = services.parse_exposition(r.text)
    assert fams["hmc_requests_total"]["type"] == "counter" and fams["hmc_requests_total"]["labels"] == ["code"]
    assert fams["hmc_build_info"]["labels"] == ["version"]
    # every declared series is exposed, the rule the apps' tests hold too (contract 1.10 §12)
    loop_age = "hmc_loop_age_seconds"        # only once the five-minute loop has run once
    offsite_ok = "hmc_offsite_ok"            # only once the tick has looked at the off-host copies
    assert {s["name"] for s in metrics.SERIES} - {loop_age, offsite_ok} <= set(fams) | {f + "_total" for f in fams}


def test_render_counts_what_hmc_holds(house):  # noqa: F811
    metrics.count_request(503)
    con = db.connect()
    try:
        text = metrics.render(con)
    finally:
        con.close()
    assert 'hmc_apps{state="enrolled"} 1' in text and 'hmc_apps{state="adapter"} 2' in text
    assert 'hmc_enrolled{fold="monitoring"} 0' in text and "hmc_ops_running 0" in text
    assert f'hmc_build_info{{version="{config.VERSION}"}} 1' in text
    assert any(line.startswith('hmc_requests_total{code="5xx"} ') and not line.endswith(" 0")
               for line in text.splitlines())


def test_hmc_is_a_reserved_app_name():
    ok, report = registry.gate("hmc", "http://10.0.0.5:1/")
    assert not ok and "HMC's own" in report["error"]


def test_infra_draws_host_and_containers_only_when_scraped():
    base = services.infra([], "hmc.example", [], "/grafana")
    titles = [p["title"] for p in base["panels"]]
    assert "Host" not in titles and "Containers" not in titles and "Tunnel connections" not in titles
    full = services.infra(["containers", "edge", "host", "tunnel"], "hmc.example",
                          [{"uid": "house1", "title": "HMAut"}], "/grafana")
    titles = [p["title"] for p in full["panels"]]
    assert {"Host", "Containers", "Tunnel connections", "Requests per second, by status"} <= set(titles)
    # nothing of one house: no host, chip or device name in a query
    for x in _exprs(full):
        assert not any(w in x for w in ("homesrv", "coretemp", "sda", "nvme", 'instance="hmc_tunnel"'))
    assert full["title"] == "HMC Infra"
    assert [link["title"] for link in full["links"]] == ["Back to HMC", "HMC", "HMAut"]
    # whether HMC and its apps answer is the HMC board's, not drawn twice
    assert not {"HMC answering", "Apps through HMC", "Answering"} & set(titles)
    assert all(p["gridPos"]["x"] + p["gridPos"]["w"] <= 24 for p in full["panels"])


def test_disk_is_a_trend_beside_load_and_memory():
    """HMC#369: one line per mount (found by the query, so any number of disks), 0-100 %, on the
    same row and height as load and memory; the used bytes ride along for the tooltip only."""
    full = services.infra(["host"], "hmc.example", [], "/grafana")
    by = {p["title"]: p for p in full["panels"]}
    load, mem, disk = by["Load per CPU"], by["Memory used"], by["Disk used"]
    assert disk["type"] == "timeseries"
    assert {p["gridPos"]["y"] for p in (load, mem, disk)} == {load["gridPos"]["y"]}
    assert {p["gridPos"]["h"] for p in (load, mem, disk)} == {7}
    pct, used = disk["targets"]
    assert "mountpoint" in pct["expr"] and "mountpoint" in used["expr"] and "instance=" not in pct["expr"]
    assert disk["fieldConfig"]["defaults"]["unit"] == "percentunit"
    a, b = disk["fieldConfig"]["overrides"]
    assert {x["id"]: x["value"] for x in a["properties"]}.keys() >= {"min", "max"}
    props = {x["id"]: x["value"] for x in b["properties"]}
    assert b["matcher"]["options"] == "B" and props["unit"] == "bytes"
    assert props["custom.hideFrom"] == {"viz": True, "legend": True, "tooltip": False}
    assert disk["options"]["tooltip"]["mode"] == "multi"


def test_hmc_board_tiles_hmc_row_and_one_collapsed_row_per_app():
    apps = [{"app": "hmtree", "name": "HMTree", "build": "hmtree_build_info", "instance": "h/hmtree",
             "gauges": [("hmtree_people_total", "People")]},
            {"app": "hmbi", "name": "HMBi", "build": None, "instance": "h/hmbi", "gauges": []}]
    d = services.overview(apps, "h", [], "/grafana")
    assert d["title"] == "HMC"
    rows = [p for p in d["panels"] if p["type"] == "row"]
    # HMC's own panels (its board until 2.98.0) open; a probe-only app has no row, its tile says it
    assert [(r["title"], r["collapsed"]) for r in rows] == [("HMC", False), ("HMTree", True)]
    assert any("hmc_offsite_ok" in x for x in _exprs(d)) and any("hmc_loop_age_seconds" in x for x in _exprs(d))
    tree = rows[1]["panels"]
    assert [p["title"] for p in tree] == ["Version", "People"]
    assert tree[1]["targets"][0]["expr"] == 'hmtree_people_total{job="hmtree"}'
    assert all(p["gridPos"]["y"] > rows[1]["gridPos"]["y"] for p in tree)
    tiles = next(p for p in d["panels"] if p["title"] == "Apps")
    assert tiles["fieldConfig"]["defaults"]["links"][0]["url"] == "/grafana/d/hmc-${__field.labels.app}"
    assert tiles["targets"][0]["expr"] == 'max by (app) (probe_success{job="hmc-probe", app!="hmc"})'   # HMC has its own tile
    assert [link["title"] for link in d["links"]][:2] == ["Back to HMC", "HMC Infra"]
    assert d["links"][0]["url"] == f"{config.ORIGIN}/_hmc/" and d["links"][-1]["tags"] == ["hmc-app"]


def test_enroll_self_writes_two_dashboards_and_the_home(selfwatch, admin):
    gf, calls = selfwatch
    r = admin.post("/_hmc/system/monitoring", data={"enroll": "1"})
    assert r.status_code == 200 and "Monitoring HMC:" in r.text, r.text[-500:]
    assert set(gf.dashboards) == {"hmc-infra", "hmc-overview"} and gf.home == "hmc-overview"
    assert ("DELETE", "api/dashboards/uid/hmc-hmc") in gf.calls         # HMC's own board, merged
    verb, app, a = calls[-1]
    assert (verb, app) == ("monitor.put", "hmc")
    assert a["scrape"] == {"port": config.LAN_PORT, "path": "/_hmc/metrics"}
    assert a["probe"]["url"] == f"{config.ORIGIN}/_hmc/healthz"
    assert gf.rules["hmc-hmc-down"]["title"] == "HMC is down"
    own = gf.dashboards["hmc-overview"]
    assert own["title"] == "HMC" and any("hmc_build_info" in x for x in _exprs(own))
    assert gf.dashboards["hmc-infra"]["links"][0]["url"].endswith("/_hmc/system/monitoring")
    page = section(admin, "system")
    assert 'id="monitoring"' in page and re.search(r'name="enroll" value="1" checked', page) and 'href="/grafana/d/hmc-overview"' in page


def test_tick_follows_apps_sources_and_house(selfwatch, admin):
    gf, calls = selfwatch
    assert admin.post("/_hmc/system/monitoring", data={"enroll": "1"}).status_code == 200
    n = len(calls)
    services.monitor_tick()
    assert len(calls) == n                                   # nothing changed
    gf.names = {"node_load1"}                                # an exporter is scraped now
    gf.site = [SITE]                                         # a site board file appears
    services.monitor_tick()
    assert len(calls) == n + 1
    infra = gf.dashboards["hmc-infra"]
    assert "Host" in [p["title"] for p in infra["panels"]] and infra["links"][-1]["title"] == "HMAut"
    site = gf.dashboards["hmaut"]
    assert gf.where["hmaut"] == "hmc-site" and [x["title"] for x in site["links"]] == ["Back to HMC", "HMC", "HMC Infra", "Mine"]
    gf.site = []                                             # and is deleted: so is its board
    services.monitor_tick()
    assert "hmaut" not in gf.dashboards
    # an app enrolled in monitoring shows on the overview at the next tick
    assert admin.post("/_hmc/registry/hmtree/monitoring", data={"enroll": "1"}, follow_redirects=False).status_code == 303
    services.monitor_tick()
    rows = [p["title"] for p in gf.dashboards["hmc-overview"]["panels"] if p["type"] == "row"]
    assert rows == ["HMC"]                                   # probe-only here: its tile, no row
    assert "hmc-app" in gf.dashboards["hmc-hmtree"]["tags"]


def test_unenroll_self_gives_grafana_its_home_back(selfwatch, admin):
    gf, calls = selfwatch
    admin.post("/_hmc/system/monitoring", data={"enroll": "1"})
    r = admin.post("/_hmc/system/monitoring", data={"enroll": "0"})
    assert r.status_code == 200 and "HMC monitoring stopped" in r.text
    assert gf.home == "" and not gf.dashboards and not gf.rules and calls[-1][:2] == ("monitor.delete", "hmc")
    # a home the operator chose is not HMC's to reset
    admin.post("/_hmc/system/monitoring", data={"enroll": "1"})
    gf.home = "mine"
    admin.post("/_hmc/system/monitoring", data={"enroll": "0"})
    assert gf.home == "mine"
    assert json.dumps(gf.calls).count("PATCH") == 3          # two enrolls, one reset


SITE = {"uid": "hmaut", "title": "HMAut", "panels": [{"type": "stat", "title": "Answering", "gridPos": {"x": 0, "y": 0, "w": 24, "h": 4},
                                                    "targets": [{"expr": "probe_success", "refId": "A"}]}],
        "links": [{"title": "HMC", "url": "/old"}, {"title": "Mine", "url": "/x"}]}


def _prom_fake(con, svc, ds, q):
    """Prometheus for the House checks: one hardware job, one app, HMC's own probes."""
    if q.startswith("count by (job, __name__)"):
        return [{"metric": {"job": j, "__name__": n}} for j, n in (
            ("smart", "smartctl_device_temperature"), ("smart", "go_goroutines"), ("hmtree", "hmtree_people_total"),
            ("hmc-probe", "probe_success"), ("traefik", "traefik_entrypoint_requests_total"))]
    if "bad(" in q:
        raise services.Step("Grafana GET query: HTTP 400")
    if "nothing" in q or q.startswith("count by (__name__)"):
        return []
    if "> 90" in q:
        return []
    if "never_set" in q:                 # Go's zero time, as a chain expiry nobody verified
        return [{"metric": {"__name__": "never_set_timestamp_seconds"}, "value": [0, "-62135596800"]}]
    return [{"metric": {"__name__": "smartctl_device_temperature", "device": "disk0"}, "value": [0, "41"]}]


def test_check_keeps_what_runs_and_cleans_what_it_cannot_trust(monkeypatch):
    monkeypatch.setattr(services, "_prom", _prom_fake)
    assert housechecks._check(None, "g", "d", {"title": "x", "expr": "bad(", "unit": "s", "kind": "stat"}) is None
    assert housechecks._check(None, "g", "d", {"title": "x", "expr": "nothing", "unit": "s", "kind": "stat"}) is None
    c = housechecks._check(None, "g", "d", {"title": " Disk  temperature ", "expr": "smartctl_device_temperature",
                                           "unit": "celsius; drop", "kind": "pie", "reason": "heat",
                                           "alert": {"condition": "smartctl_device_temperature > 90", "for": "soon"}})
    assert c["title"] == "Disk temperature" and c["unit"] == "short" and c["kind"] == "timeseries"
    assert c["series"] == 1 and c["alert"]["for"] == "10m" and c["fires"] == 0
    # what the live run proposed and the check now refuses or mends
    for x in ('node_hwmon_temp_celsius{chip="a"} > 0', "probe_ip_protocol == 4", "a != 0"):
        assert housechecks._filter(x), x
    for x in ('max by (x) (a > 1)', 'a{name=~"eth.*", b!="c"}', "a > bool 1", "rate(a[5m]) * 1000"):
        assert not housechecks._filter(x), x
    assert housechecks.SKIP.match("probe_ip_addr_hash") and not housechecks.SKIP.match("probe_success")
    assert housechecks.SKIP.match("probe_ssl_last_chain_expiry_timestamp_seconds")
    assert housechecks._check(None, "g", "d", {"title": "x", "expr": "never_set_timestamp_seconds"}) is None
    r = housechecks._check(None, "g", "d", {"title": "CPU", "expr": "unpoller_device_cpu_utilization_ratio",
                                           "unit": "percent", "kind": "timeseries"})
    assert r["unit"] == "percentunit"


def test_candidates_leave_out_what_hmc_draws(selfwatch, admin, monkeypatch):  # noqa: F811
    admin.post("/_hmc/system/monitoring", data={"enroll": "1"})
    admin.post("/_hmc/registry/hmtree/monitoring", data={"enroll": "1"}, follow_redirects=False)
    monkeypatch.setattr(services, "_prom", _prom_fake)
    con = db.connect()
    try:
        assert housechecks.candidates(con, "grafana", "PBFA97") == {"smart": ["smartctl_device_temperature"]}
    finally:
        con.close()


def test_run_accept_and_reject_write_house_checks(selfwatch, admin, monkeypatch):
    gf, _ = selfwatch
    admin.post("/_hmc/system/monitoring", data={"enroll": "1"})
    monkeypatch.setattr(services, "_prom", _prom_fake)
    sent = []

    def model(system, user, schema):
        sent.append(user)
        if schema is housechecks.IDS:               # the optimal set: the first line's id, and one made up
            return {"keep": [int(user.split(" | ")[0]), 999]}
        return {"panels": [
            {"title": "Disk temperature", "expr": 'smartctl_device_temperature{job="smart"}', "unit": "celsius",
             "kind": "timeseries", "reason": "Heat wears disks",
             "alert": {"condition": 'smartctl_device_temperature{job="smart"} > 90', "for": "10m", "summary": "Hot"}},
            {"title": "Made up", "expr": "bad(", "unit": "s", "kind": "stat", "reason": "-"}]}
    housechecks.run("admin", [("fake (local)", model)])
    assert "= 41" in sent[0] and "go_goroutines" not in sent[0]         # values are sent, internals are not
    r = section(admin, "system")
    assert 'id="house"' in r, re.findall(r"Monitoring.{0,200}", r)[-1:]
    assert "Disk temperature" in r and "1 proposed, 1 chosen, 1 dropped" in r, housechecks.state()
    assert "Accept these 1" in r and "Advanced" in r                     # one button, the rest folded
    con = db.connect()
    try:
        cid, pick = con.execute("SELECT id, pick FROM house_checks").fetchone()
    finally:
        con.close()
    assert pick == 1
    r = admin.post("/_hmc/system/house", data={"action": "accept-chosen"})
    assert r.status_code == 200 and "1 checks accepted" in r.text and "House checks with 1 rule" in r.text, r.text[-400:]
    assert admin.post("/_hmc/system/house", data={"action": "accept-chosen"}).status_code == 400
    d = gf.dashboards[housechecks.UID]                       # no site board: the checks get one of their own
    assert d["title"] == "Site" and gf.where[d["uid"]] == "hmc-site"
    assert [p["title"] for p in d["panels"]] == ["smart", "Disk temperature"]
    rule = gf.rules[f"{housechecks.UID}-{cid}"]
    assert rule["data"][0]["model"]["expr"].startswith("group without () (") and rule["for"] == "10m"
    assert "Site" in [x["title"] for x in gf.dashboards["hmc-overview"]["links"]]
    # a site board file: the checks move below its own panels, their own board goes
    gf.site = [SITE]
    services.monitor_tick()
    d = gf.dashboards["hmaut"]
    assert [p["title"] for p in d["panels"]] == ["Answering", "smart", "Disk temperature"]
    assert d["panels"][1]["gridPos"]["y"] == 4 and housechecks.UID not in gf.dashboards
    assert rule["folderUID"] == "hmc-site"
    # a second run does not propose what is decided
    housechecks.run("admin", [("fake (local)", model)])
    assert "0 proposed, 2 dropped" in housechecks.state()["line"]           # nothing new: no choosing
    r = admin.post("/_hmc/system/house", data={"action": "reject", "id": str(cid)})
    assert r.status_code == 200 and housechecks.UID not in gf.dashboards and not any(
        u.startswith(housechecks.UID) for u in gf.rules)


def test_site_files_that_are_not_boards_or_take_hmcs_uids_are_skipped(monkeypatch):
    from app import appfiles
    files = {"a.json": json.dumps(SITE), "b.json": "{", "c.json": json.dumps({**SITE, "uid": "hmc-overview"}),
             "d.json": json.dumps({**SITE, "uid": "hmaut"}), "e.json": json.dumps({"panels": []}), "README.md": "x"}
    monkeypatch.setattr(appfiles, "_tree", lambda who, app, d: [f"{d}/{n}" for n in sorted(files)])
    monkeypatch.setattr(appfiles, "_read", lambda who, app, k: files[k.rsplit("/", 1)[1]].split("\n"))
    boards, bad = services._site_boards("grafana")
    assert [(b["uid"], b["title"], b["id"]) for b in boards] == [("hmaut", "HMAut", None), ("e", "e", None)]
    assert [x.split(":")[0] for x in bad] == ["b.json", "c.json", "d.json"]


def test_providers_local_first_and_none_without_a_model(house, monkeypatch):  # noqa: F811
    con = db.connect()
    try:
        row = {"backend": "ollama", "model": "qwen3", "endpoint": "http://10.0.0.5:11434"}
        monkeypatch.setattr(housechecks.models, "current", lambda c: {"text.extract": {"value": row}})
        assert [label for label, _ in housechecks.providers(con)] == ["qwen3 (local)"]
        monkeypatch.setattr(housechecks, "openai_key", lambda c: "k")
        assert [label for label, _ in housechecks.providers(con)][1].endswith("(OpenAI)")
        monkeypatch.setattr(housechecks.models, "current", lambda c: {"text.extract": {"value": None}})
        monkeypatch.setattr(housechecks, "openai_key", lambda c: None)
        assert housechecks.providers(con) == []
    finally:
        con.close()


def test_installed_exporter_is_scraped_with_hmc(selfwatch, admin, monkeypatch):
    """HMC#231: an installed node-exporter gets its scrape target while HMC is monitored, and
    loses it when HMC's monitoring stops; one not installed is never written."""
    gf, calls = selfwatch
    real = registry.all_apps
    monkeypatch.setattr(registry, "all_apps", lambda con: [*real(con), {"app": "nodeexporter"}])
    admin.post("/_hmc/system/monitoring", data={"enroll": "1"})
    puts = {app: a for verb, app, a in calls if verb == "monitor.put"}
    assert puts["nodeexporter"] == {"scrape": {"port": 9100, "path": "/metrics"}}
    assert "podmanexporter" not in puts
    admin.post("/_hmc/system/monitoring", data={"enroll": "0"})
    assert ("monitor.delete", "nodeexporter", {}) in calls


def test_installed_loki_is_a_grafana_data_source_while_hmc_is_monitored(selfwatch, admin, monkeypatch):
    """HMC#680: the Logs product's Loki is added as a data source at the tick after it is
    installed, and goes with the product or with HMC's monitoring."""
    gf, calls = selfwatch
    real, extra = registry.all_apps, []
    monkeypatch.setattr(registry, "all_apps", lambda con: [*real(con), *extra])
    admin.post("/_hmc/system/monitoring", data={"enroll": "1"})
    assert services.LOKI_UID not in gf.sources
    extra.append({"app": "loki"})
    services.monitor_tick()
    assert gf.sources[services.LOKI_UID] == {"uid": "hmc-loki", "name": "Logs (HMC)", "type": "loki", "access": "proxy",
                                             "url": "http://localhost:3100", "jsonData": {"maxLines": 1000}}
    n = len(gf.calls)
    services.monitor_tick()
    assert all(m == "GET" for m, _ in gf.calls[n:])         # nothing changed, nothing written
    extra.clear()
    services.monitor_tick()
    assert services.LOKI_UID not in gf.sources
    extra.append({"app": "loki"})
    services.monitor_tick()
    admin.post("/_hmc/system/monitoring", data={"enroll": "0"})
    assert services.LOKI_UID not in gf.sources


def test_a_refused_loki_source_does_not_stop_the_rest(selfwatch, admin, monkeypatch):
    """homesrv, 2026-12-21: Grafana answered 409 for a name a provisioned source held, and the
    whole resync failed on every tick. The dashboards are written and the detail says why."""
    gf, calls = selfwatch
    real = registry.all_apps
    monkeypatch.setattr(registry, "all_apps", lambda con: [*real(con), {"app": "loki"}])
    inner = gf.__call__

    def refuse(con, svc, method, path, body=None, missing_ok=False):
        if (method, path) == ("POST", "api/datasources"):
            raise services.Step("Grafana POST api/datasources: HTTP 409 data source with the same name already exists")
        return inner(con, svc, method, path, body, missing_ok)
    monkeypatch.setattr(services, "_gf", refuse)
    con = db.connect()
    detail = services.apply_self(con, "admin", "test")
    con.close()
    assert "Loki data source not written: Grafana POST api/datasources: HTTP 409" in detail
    assert "hmc-overview" in gf.dashboards


def test_choose_never_picks_a_skipped_family(selfwatch):
    """A proposal made before its family was skipped stays out of the optimal set, whatever the
    model answers (live, 2026-10-16: a probe's IP hash was chosen)."""
    con = db.connect()
    try:
        for title, expr in (("Hash", 'probe_ip_addr_hash{job="tcp"}'), ("Up", 'probe_success{job="tcp"}')):
            con.execute("INSERT INTO house_checks(job, title, expr, state, at, by) VALUES "
                        "('tcp', ?, ?, 'proposed', 0, 'x')", (title, expr))
        ids = [r[0] for r in con.execute("SELECT id FROM house_checks")]
        seen = []

        def model(system, user, schema):
            seen.append(user)
            return {"keep": ids}
        assert housechecks.choose(con, [("fake", model)]) == (1, "fake")
        assert "Hash" not in seen[0]
        assert [r[0] for r in con.execute("SELECT title FROM house_checks WHERE pick=1")] == ["Up"]
    finally:
        con.close()


def test_accepted_leaves_out_a_check_over_a_skipped_family(house):  # noqa: F811
    con = db.connect()
    try:
        for i, (expr, cond) in enumerate([("probe_ssl_last_chain_expiry_timestamp_seconds", "x < 7"),
                                          ("smartctl_device_temperature", "probe_ip_addr_hash > 0"),
                                          ("smartctl_device_temperature", "smartctl_device_temperature > 60")]):
            con.execute("INSERT INTO house_checks (job, title, expr, unit, kind, alert, state, at, by) "
                        "VALUES ('j', ?, ?, 's', 'stat', ?, 'accepted', 0, 'admin')",
                        (f"t{i}", expr, json.dumps({"condition": cond})))
        con.commit()
        assert [c["title"] for c in housechecks.accepted(con)] == ["t2"]
    finally:
        con.close()


def test_an_accepted_check_that_returns_nothing_is_left_off_and_named(selfwatch, admin, monkeypatch):
    """A job renamed after a check was accepted (unifipoller to unpoller, 2026-11-29) leaves its
    query empty: it is not drawn or alerted on, and the House fold names it."""
    gf, _ = selfwatch
    admin.post("/_hmc/system/monitoring", data={"enroll": "1"})
    con = db.connect()
    try:
        for i, (job, expr) in enumerate((("smart", "smartctl_device_temperature"),
                                         ("unifipoller", 'unpoller_device_cpu_utilization_ratio{job="unifipoller"}'))):
            con.execute("INSERT INTO house_checks(job, title, expr, legend, unit, kind, alert, reason, series, state, at, by) "
                        "VALUES (?,?,?,'','short','stat',NULL,'',1,'accepted',0,'admin')", (job, f"Check {i}", expr))
        monkeypatch.setattr(services, "_prom", lambda c, s, d, q: [] if "unifipoller" in q else [{"value": [0, "1"]}])
        drawn = housechecks.live(con, "grafana", "PBFA97", housechecks.accepted(con))
        assert [c["title"] for c in drawn] == ["Check 0"] and list(housechecks.SILENT.values()) == ["Check 1"]
        assert housechecks.report(con)["silent"] == ["Check 1"]
    finally:
        con.close()
    page = section(admin, "system")
    assert "1 checks are on the site board" in page and "1 return no data and are left off: Check 1" in page
