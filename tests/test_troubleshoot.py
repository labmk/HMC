"""HMC#681: Auto-troubleshooting reads exceptions from Loki, analyses new faults under the spend
caps and files reports on the repo that builds the image (troubleshoot.py)."""
import json
import time
import urllib.parse

import pytest

from app import web  # noqa: F401  (first: the import order the module cycle needs)
from test_menu import settings_menu
from app import aigate, db, settings, troubleshoot as ts
from tests.test_services import _app, house  # noqa: F401  (fixtures)

T0 = 1_797_800_000
TRACE = ["Traceback (most recent call last):", '  File "/app/hmbi/store.py", line 88, in save',
         "    con.execute(q)", "sqlite3.OperationalError: database is locked"]


class Loki:
    """Grafana's data source proxy in front of Loki: `finals` answers the exception query,
    `lines` the context query for one service."""

    def __init__(self):
        self.finals, self.lines, self.calls = [], {}, []

    def __call__(self, con, svc, method, path, body=None, missing_ok=False, timeout=None):
        assert path.startswith("api/datasources/proxy/uid/hmc-loki/loki/api/v1/query_range?")
        q = dict(urllib.parse.parse_qsl(path.split("?", 1)[1]))
        self.calls.append(q)
        if q["query"].startswith('{service_name=~'):
            by = {}
            for s, t, line in self.finals:
                by.setdefault(s, []).append([str(t), line])
            return {"data": {"result": [{"stream": {"service_name": s}, "values": v} for s, v in by.items()]}}
        svc_name = next(s for s in self.lines if q["query"] == f'{{service_name="{s}"}}')
        return {"data": {"result": [{"stream": {"service_name": svc_name},
                                     "values": [[str(t), ln] for t, ln in self.lines[svc_name]]}]}}


@pytest.fixture
def logs(house, monkeypatch):  # noqa: F811
    con = db.connect()
    _app(con, "loki", {"adapter": "loki"}, "http://10.0.0.5:3100/", "", state="adapter", manifest={"image": "loki:3"})
    _app(con, "hmbi", {"name": "HMBI"}, "http://10.0.0.5:8143/hmbi/", "/hmbi",
         manifest={"image": "forge.test/fam/hmbi:v3112"})
    settings.put(con, "test", "ops.registry", "forge.test")
    con.commit()
    con.close()
    loki, asked, posted = Loki(), [], []
    monkeypatch.setattr(ts.services, "_gf", loki)

    def run(con, app, contract, req, wait=0):
        asked.append(req)
        assert app == "hmc" and req["input"]["format"] == "json" and req["job"].startswith("troubleshoot:")
        aigate.meter(con, "hmc", req["purpose"], req["job"], "basic", "anthropic", "claude-haiku-5-5", 900, 300,
                     0.40, "EUR", "ok", 1200)
        return {"output": json.dumps({"title": "SQLite write lock held across a slow request",
                                      "summary": "Saves fail while another writer holds the lock.",
                                      "cause": "Likely a long transaction.", "evidence": TRACE[-1:],
                                      "fix": "Shorten the transaction in store.save.", "repo": "elsewhere/x",
                                      "severity": "medium", "actionable": True, "extra": "dropped"}),
                "model": "anthropic/claude-haiku-5-5", "cost": {"amount": 0.40, "currency": "EUR"}}
    monkeypatch.setattr(ts.aigate, "run", run)
    monkeypatch.setattr(ts, "_post", lambda url, token, payload: posted.append((url, token, payload))
                        or {"html_url": "https://forge.test/fam/hmbi/issues/9"})
    return loki, asked, posted


def _trace(loki, at: int, service="hmbi-app", final=TRACE[-1]):
    t = at * 10**9
    loki.finals.append((service, t + 3, final))
    loki.lines.setdefault(service, []).extend((t + i, ln) for i, ln in enumerate(TRACE[:-1] + [final]))


def test_scrub_takes_out_credentials_and_addresses():
    line = ("GET https://bob:hunter2@api.test/x?token=abc123&q=1 Authorization: Bearer eyJhbGciOi.x "
            "bot123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA mail ada@example.test key=" + "Z" * 40)
    out = ts.scrub(line)
    for gone in ("hunter2", "abc123", "eyJhbGciOi", "AAAAAAAAAAAAAAAAAAAA", "ada@example.test", "Z" * 40):
        assert gone not in out
    assert "<cred>@api.test" in out and "bot<token>" in out


def test_one_fault_met_with_other_numbers_is_one_row():
    a = ts.fingerprint("hmbi-app", "KeyError: 'person 41'")
    assert a == ts.fingerprint("hmbi-app", "KeyError: 'person 7'")
    assert a != ts.fingerprint("hmfin-app", "KeyError: 'person 41'")
    assert ts.kind_of("sqlite3.OperationalError: database is locked") == "sqlite3.OperationalError"
    assert ts.kind_of("panic: runtime error: index out of range") == "panic"


def test_a_scan_counts_analyses_and_keeps_the_report(logs):
    loki, asked, posted = logs
    _trace(loki, T0)
    _trace(loki, T0 + 60)                     # the same fault again: counted, not asked twice
    con = db.connect()
    out = ts.scan(con, "admin", now=T0 + 120)
    con.commit()
    assert out["line"].startswith("2 exception lines, 1 new, 1 analysed, ")
    assert len(asked) == 1 and "Repository: fam/hmbi" in asked[0]["input"]["prompt"]
    assert "Traceback (most recent call last):" in asked[0]["input"]["prompt"]
    row = con.execute("SELECT * FROM troubleshoot_issues").fetchone()
    rep = json.loads(row["report"])
    assert row["count"] == 2 and row["state"] == "reported" and row["cost"] == 0.40
    assert rep["repo"] == "fam/hmbi" and "extra" not in rep     # the repo is ours, not the model's
    assert posted == []                                         # mode report: nothing filed
    con.close()


def test_the_run_and_month_caps_hold_analyses_back(logs):
    loki, asked, _ = logs
    for i, final in enumerate(("KeyError: 'a'", "ValueError: bad date", "TypeError: none", "OSError: disk")):
        _trace(loki, T0 + i, final=final)
    con = db.connect()
    settings.put(con, "test", "troubleshoot.run_max", "2")
    settings.put(con, "test", "ai.currency", "EUR")
    ts.scan(con, "admin", now=T0 + 100)
    assert len(asked) == 2
    assert [r[0] for r in con.execute("SELECT state FROM troubleshoot_issues ORDER BY first_at")] == \
        ["reported", "reported", "waiting", "waiting"]
    settings.put(con, "test", "troubleshoot.month_cap", "0.5")   # 0.80 spent already
    ts.scan(con, "admin", now=T0 + 200)
    assert len(asked) == 2 and "0.80 EUR spent this month of 0.50" in ts.last_run(con)["line"]
    settings.put(con, "test", "troubleshoot.month_cap", "5")
    ts.scan(con, "admin", now=T0 + 300)                          # the waiting ones go first
    assert len(asked) == 4
    con.close()


def test_an_approved_report_is_kept_and_only_it_is_filed(logs, monkeypatch):
    loki, asked, posted = logs
    _trace(loki, T0)
    _trace(loki, T0 + 1, service="grafana-app", final="RuntimeError: plugin")   # not built here
    con = db.connect()
    settings.put(con, "test", "troubleshoot.mode", "report")
    ts.set_forge(con, "admin", "https://forge.test", "synthetic-token-0000")
    ts.scan(con, "admin", now=T0 + 60)
    assert posted == []                                          # a scan never files
    fp = ts.fingerprint("hmbi-app", TRACE[-1])
    assert next(i for i in ts.items(con) if i["id"] == fp)["actions"] == ["approve", "dismiss"]
    ts.approve(con, fp, "admin")
    assert next(i for i in ts.items(con) if i["id"] == fp)["actions"] == ["dismiss"]
    with pytest.raises(ts.Unavailable):
        ts.approve(con, fp, "admin")                             # once
    ts.file(con, fp, "admin")
    url, token, payload = posted[0]
    assert url == "https://forge.test/api/v1/repos/fam/hmbi/issues" and token == "synthetic-token-0000"
    assert payload["title"].startswith("SQLite write lock") and "verify:" in payload["body"]
    states = dict(con.execute("SELECT service, state FROM troubleshoot_issues"))
    assert states == {"hmbi-app": "filed", "grafana-app": "reported"}
    with pytest.raises(ts.Unavailable, match="not built here"):
        ts.file(con, ts.fingerprint("grafana-app", "RuntimeError: plugin"), "admin")
    with pytest.raises(ValueError):
        settings.check("troubleshoot.mode", "file")             # filing is a decision, never a mode
    con.close()


def test_the_forge_token_is_sealed_and_never_answered(logs, admin):
    r = admin.put("/_hmc/api/system/troubleshoot/forge",
                  json={"url": "https://forge.test", "hmc_repo": "fam/HMC", "token": "synthetic-token-0000"})
    assert r.status_code == 200 and r.json() == {"url": "https://forge.test", "hmc_repo": "fam/HMC", "token": "held"}
    con = db.connect()
    row = con.execute("SELECT * FROM troubleshoot_forge").fetchone()
    assert "synthetic-token-0000" not in json.dumps(dict(row))
    assert ts.repo_of(con, "hmc-hmc") == "fam/HMC"
    con.close()
    assert admin.put("/_hmc/api/system/troubleshoot/forge", json={"url": "http://forge.test/x"}).status_code == 400


def test_the_system_nodes_read_write_run_and_act(logs, admin, monkeypatch):
    loki, asked, posted = logs
    _trace(loki, int(time.time()) - 30)
    r = admin.put("/_hmc/api/system/troubleshoot", json={"mode": "report", "month_cap": "2,50", "every": 12})
    assert r.status_code == 200 and r.json()["month_cap"] == "2.50" and r.json()["every"] == "12"
    assert admin.put("/_hmc/api/system/troubleshoot", json={"mode": "always"}).status_code == 400
    con = db.connect()
    ts.scan(con, "admin")
    con.commit()
    con.close()
    items = admin.get("/_hmc/api/system/troubleshoot/reports").json()["items"]
    assert len(items) == 1 and items[0]["facts"]["state"] == "reported" and items[0]["facts"]["cost"] == "0.4000 EUR"
    fp = items[0]["id"]
    r = admin.post(f"/_hmc/api/system/troubleshoot/reports/{fp}/file", json={})
    assert r.status_code == 400 and "forge" in r.json()["error"]
    assert admin.post(f"/_hmc/api/system/troubleshoot/reports/{fp}/approve", json={}).json() == {"done": "approved"}
    assert admin.post(f"/_hmc/api/system/troubleshoot/reports/{fp}/dismiss", json={}).json() == {"done": "dismissed"}
    got = admin.get("/_hmc/api/system/troubleshoot").json()
    assert got["mode"] == "report" and got["last_run"] != "never" and got["spent"].endswith("EUR")
    tree = json.dumps(settings_menu())
    assert "system/exceptions" in tree and "system/exceptions-schedule" in tree


def test_due_follows_the_mode_and_the_interval(logs):
    con = db.connect()
    assert not ts.due(con, T0)                                  # off by default
    settings.put(con, "test", "troubleshoot.mode", "report")
    assert ts.due(con, T0)
    con.execute("INSERT INTO troubleshoot_runs (at, until, by, found, new, analysed, filed, line) "
                "VALUES (?,?,?,0,0,0,0,'')", (T0, T0, "t"))
    assert not ts.due(con, T0 + 5 * 3600) and ts.due(con, T0 + 6 * 3600)
    con.close()


def test_exceptions_are_open_on_observability_with_the_schedule_under_them(logs, admin):
    loki, asked, posted = logs
    _trace(loki, int(time.time()) - 30)
    con = db.connect()
    ts.scan(con, "admin")
    con.commit()
    con.close()
    obs = admin.get("/_hmc/system/house").text
    assert "Scan now" in obs and 'name="enroll"' in obs         # both parts, no further tap (#729)
    page = admin.get("/_hmc/system/exceptions").text
    assert "SQLite write lock held across a slow request" in page and "Scan now" in page and "Approve" in page
    assert page.index("Scan now") < page.index("Scan schedule")
    assert "File as an issue" not in page
    r = admin.post("/_hmc/system/exceptions/settings", data={"troubleshoot.mode": "file", "troubleshoot.every": "2",
                                                             "troubleshoot.month_cap": "1", "troubleshoot.run_max": "3"},
                   follow_redirects=False)
    assert r.status_code == 400
    r = admin.post("/_hmc/system/exceptions/settings", data={"troubleshoot.mode": "report", "troubleshoot.every": "2",
                                                             "troubleshoot.month_cap": "1", "troubleshoot.run_max": "3"},
                   follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/_hmc/system/exceptions")
    fp = ts.items(db.connect())[0]["id"]
    assert admin.post("/_hmc/system/exceptions", data={"action": "approve", "id": fp},
                      follow_redirects=False).status_code == 303
    assert ts.items(db.connect())[0]["facts"]["state"] == "approved" and posted == []
