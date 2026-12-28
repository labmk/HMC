"""The audit trail as structured events (HMC#76, docs/architecture.md)."""
import json
import re
import stat
import time

import pytest

from app import apitokens, auditlog, db, settings
from conftest import ADMIN

KEYS = set(auditlog.SCHEMA)


def _token(*scopes):
    con = db.connect()
    try:
        return apitokens.create(con, ADMIN, "reader", list(scopes))
    finally:
        con.close()


def _lines(tmp_path):
    out = []
    for p in sorted((tmp_path / "audit").glob("audit-*.jsonl")):
        out += [json.loads(x) for x in p.read_text().splitlines()]
    return out


def test_event_has_the_schema_and_line_equals_row(admin, tmp_path):
    con = db.connect()
    try:
        db.audit(con, ADMIN, "setting-set", "x", "a->b")
        db.audit(con, "token:hmctl", "agent.restart", "hmdemo", "args=abc refused: busy")
        db.audit(con, "system", "restore", "f.sqlite", "failed: boom")
        rows = con.execute("SELECT * FROM audit ORDER BY id").fetchall()
    finally:
        con.close()
    lines = {ev["id"]: ev for ev in _lines(tmp_path)}
    for r in rows:
        ev = auditlog.event(r)
        assert set(ev) == KEYS and isinstance(ev["fields"], dict)
        assert lines[r["id"]] == ev               # the file and the table say the same
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", ev["ts"])
    last3 = [auditlog.event(r) for r in rows[-3:]]
    assert [(e["actor_kind"], e["result"]) for e in last3] == [("user", "ok"), ("token", "denied"),
                                                               ("system", "fail")]
    assert last3[0]["fields"] == {"detail": "a->b"}


def test_file_is_append_only_0600_in_a_0700_dir(admin, tmp_path):
    f = auditlog.file_for(int(time.time()))
    assert f.exists()
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert stat.S_IMODE(f.parent.stat().st_mode) == 0o700


def test_request_address_and_id_are_recorded(admin, tmp_path):
    r = admin.post("/_hmc/audit/settings", data={"audit.retain_months": "12"}, follow_redirects=False)
    assert r.status_code == 303
    rid = r.headers["x-request-id"]
    ev = [e for e in _lines(tmp_path) if e["action"] == "setting-set"][-1]
    assert ev["request_id"] == rid and ev["src"] and ev["target"] == "audit.retain_months"
    assert ev["fields"] == {"detail": "24->12"} and ev["hmc_version"]


def test_agent_call_records_args_hash_and_result(admin, tmp_path, monkeypatch):
    from app import agent
    monkeypatch.setattr(agent, "transport", lambda req, t: {"ok": False, "error": "busy"})
    with pytest.raises(agent.Error):
        agent.call(ADMIN, "restart", "hmdemo")
    ev = [e for e in _lines(tmp_path) if e["action"] == "agent.restart"][-1]
    assert ev["result"] == "denied" and ev["args_hash"] and ev["fields"]["verb"] == "restart"


def test_old_rows_are_backfilled(client):
    con = db.connect()
    try:
        con.execute("INSERT INTO audit(ts, actor, action, target, detail) VALUES (1,'mikolas','login','web','')")
        con.execute("INSERT INTO audit(ts, actor, action, target, detail) VALUES (2,'hmc','enroll-gate','x','fail')")
    finally:
        con.close()
    db.init()
    con = db.connect()
    try:
        a, b = [auditlog.event(r) for r in con.execute("SELECT * FROM audit WHERE ts<3 ORDER BY id")]
    finally:
        con.close()
    assert a["fields"] == {} and a["result"] == "ok" and a["actor_kind"] == "user"
    assert b["fields"] == {"detail": "fail"} and b["result"] == "fail" and b["actor_kind"] == "system"


def test_parse_time():
    now = 1_700_000_000
    assert auditlog.parse_time("1d", now=now) == now - 86400
    assert auditlog.parse_time("30m", now=now) == now - 1800
    assert auditlog.parse_time("2026-10-01") == 1790812800
    assert auditlog.parse_time("2026-10-01", end=True) == 1790812800 + 86400
    assert auditlog.parse_time("2026-10-01T00:00:00Z") == 1790812800
    assert auditlog.parse_time("") is None
    with pytest.raises(ValueError):
        auditlog.parse_time("yesterday")


def _seed(n=5):
    con = db.connect()
    try:
        for i in range(n):
            db.audit(con, "marta" if i % 2 else ADMIN, f"link.{'create' if i % 2 else 'delete'}", f"hmtrip:{i}")
        db.audit(con, ADMIN, "oidc-refused", "hmtree", "no grant")
    finally:
        con.close()


def test_viewer_filters_and_pages(admin, monkeypatch):
    from app import web
    _seed(7)
    page = admin.get("/_hmc/audit?actor=marta").text
    assert page.count("<td>marta</td>") == 3 and "<td>mikolas</td>" not in page
    page = admin.get("/_hmc/audit?action=link.cr").text
    assert page.count("<td>link.create</td>") == 3 and "link.delete" not in page
    page = admin.get("/_hmc/audit?result=denied").text
    assert "oidc-refused" in page and "link.create" not in page
    assert "&quot;detail&quot;: &quot;no grant&quot;" in page        # the row detail shows fields
    pre = re.search(r"<pre>(.*?)</pre>", page, re.S)[1].replace("&quot;", '"')
    ev = json.loads(pre)                                               # and the whole event
    assert {"actor", "action", "target", "result", "ts", "fields"} <= set(ev) and ev["result"] == "denied"
    assert admin.get("/_hmc/audit?since=nonsense").status_code == 400
    monkeypatch.setattr(web, "AUDIT_PAGE", 3)
    first = admin.get("/_hmc/audit?action=link.").text
    older = re.search(r'href="/_hmc/audit\?([^"]*before=\d+)"', first)
    assert older and "action=link." in older[1].replace("&amp;", "&")
    second = admin.get("/_hmc/audit?" + older[1].replace("&amp;", "&")).text
    ids = lambda t: re.findall(r"<td>hmtrip:(\d)</td>", t)            # noqa: E731
    assert ids(first) == ["6", "5", "4"] and ids(second) == ["3", "2", "1"]


def test_download_is_the_filtered_range_as_jsonl(admin):
    _seed(4)
    r = admin.get("/_hmc/audit.jsonl?actor=marta")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    evs = [json.loads(x) for x in r.text.splitlines()]
    assert [e["target"] for e in evs] == ["hmtrip:1", "hmtrip:3"]   # oldest first


def test_non_admin_and_signed_out_get_no_audit(admin):
    admin.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    admin.cookies.clear()
    assert admin.get("/_hmc/audit.jsonl", follow_redirects=False).status_code in (302, 303, 307)
    from conftest import login
    login(admin, "marta", "maple river onyx tulip")
    assert admin.get("/_hmc/audit").status_code == 404
    assert admin.get("/_hmc/audit.jsonl").status_code == 404


def test_api_scope_matrix(admin):
    _seed(2)
    good, other = _token("audit.read"), None
    con = db.connect()
    try:
        other = apitokens.create(con, ADMIN, "ops", ["apps.read"])
    finally:
        con.close()
    session = admin.get("/_hmc/api/audit")
    assert session.status_code == 401                       # a session is not accepted
    admin.cookies.clear()
    assert admin.get("/_hmc/api/audit").status_code == 401
    assert admin.get("/_hmc/api/audit", headers={"Authorization": f"Bearer {other}"}).status_code == 403
    r = admin.get("/_hmc/api/audit?since=1d&action=link.", headers={"Authorization": f"Bearer {good}"})
    assert r.status_code == 200
    first = json.loads(r.text.splitlines()[0])
    assert first["ts"] and first["actor_kind"] and first["action"].startswith("link.")
    assert first["result"] and isinstance(first["fields"], dict)    # the issue's verify, in jq terms
    # an audit.read token opens nothing under /ops/
    assert admin.get("/_hmc/api/ops/apps", headers={"Authorization": f"Bearer {good}"}).status_code == 403
    assert admin.get("/_hmc/api/audit?result=maybe",
                     headers={"Authorization": f"Bearer {good}"}).status_code == 400


def test_retention_prunes_rows_and_files_and_audits_it(admin, tmp_path):
    con = db.connect()
    try:
        settings.put(con, ADMIN, "audit.retain_months", "2")
        now = time.time()
        con.execute("INSERT INTO audit(ts, actor, action, target, detail) VALUES (?,?,?,?,?)",
                    (int(now - 200 * 86400), ADMIN, "old", "x", ""))
        d = tmp_path / "audit"
        (d / "audit-2001-01.jsonl").write_text("{}\n")
        keep = auditlog.file_for(int(now))
        rows, files = auditlog.prune(con, now)
        assert (rows, files) == (1, 1) and keep.exists() and not (d / "audit-2001-01.jsonl").exists()
        ev = auditlog.event(con.execute("SELECT * FROM audit WHERE action='audit.prune'").fetchone())
        assert ev["actor_kind"] == "system" and ev["fields"]["rows"] == 1 and ev["fields"]["files"] == 1
        assert auditlog.prune(con, now) == (0, 0)
        assert con.execute("SELECT COUNT(*) FROM audit WHERE action='audit.prune'").fetchone()[0] == 1
    finally:
        con.close()


def test_retention_setting_is_validated(admin):
    r = admin.post("/_hmc/audit/settings", data={"audit.retain_months": "0"})
    assert r.status_code == 400 and "Audit kept, months" in r.text
