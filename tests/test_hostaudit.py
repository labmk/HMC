"""Host secret reads in the audit trail (HMC#295): the agent's parser and HMC's collector."""
import json
import pwd
import sys
from pathlib import Path

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from app import agent, attention, db, hostaudit  # noqa: E402

RAW = """\
type=SYSCALL msg=audit(1793394000.100:11): arch=c000003e syscall=257 success=yes exit=3 items=1 auid=1000 uid=0 comm="cat" exe="/usr/bin/cat" key="hm-secret"
type=CWD msg=audit(1793394000.100:11): cwd="/root"
type=PATH msg=audit(1793394000.100:11): item=0 name="/cnfg/pods/.env" inode=1 nametype=NORMAL
type=SYSCALL msg=audit(1793394060.200:12): arch=c000003e syscall=257 success=yes exit=3 items=1 auid=10145 uid=10145 comm="grep" exe="/usr/bin/grep" key="hm-secret"
type=PATH msg=audit(1793394060.200:12): item=0 name="/data/config.json" inode=2 nametype=NORMAL
type=SYSCALL msg=audit(1793394120.300:13): arch=c000003e syscall=257 success=no exit=-13 items=1 auid=1000 uid=1000 comm=6D7920636174 exe="/usr/bin/cat" key="hm-secret"
type=PATH msg=audit(1793394120.300:13): item=0 name=2F646174612F776172642F646174612F7273615F6B65792E70656D inode=3 nametype=NORMAL
"""


def _pw(name, shell):
    return pwd.struct_passwd((name, "x", 0, 0, "", "/", shell))


def accounts(monkeypatch):
    table = {1000: _pw("mikolas", "/bin/bash"), 10145: _pw("hmapps", "/usr/sbin/nologin")}
    monkeypatch.setattr(A.pwd, "getpwuid", lambda uid: table[uid])


def test_one_event_per_record_people_only(monkeypatch):
    accounts(monkeypatch)
    events, last = A.secret_reads(RAW)
    assert [(e["file"], e["user"], e["comm"], e["success"]) for e in events] == [
        ("/cnfg/pods/.env", "mikolas", "cat", True),
        ("/data/ward/data/rsa_key.pem", "mikolas", "my cat", False)]
    # The service account's read is skipped, and the cursor still moves past it.
    assert last == (1793394120, 13)


def test_after_skips_what_was_handed_over(monkeypatch):
    accounts(monkeypatch)
    events, last = A.secret_reads(RAW, after=(1793394000, 11))
    assert [e["serial"] for e in events] == [13] and last == (1793394120, 13)
    assert A.secret_reads(RAW, after=last) == ([], last)


def test_the_verb_refuses_a_bad_cursor(monkeypatch):
    monkeypatch.setattr(A, "_ausearch", lambda start: RAW)
    accounts(monkeypatch)
    out = A.v_host_secret_reads(None, None, None, {"after": "1793394000:11"})
    assert out["last"] == "1793394120:13" and not out["more"] and len(out["events"]) == 1
    try:
        A.v_host_secret_reads(None, None, None, {"after": "yesterday"})
    except A.Refused:
        pass
    else:
        raise AssertionError("a bad cursor was accepted")


def _fake_agent(monkeypatch, pages):
    asked = []

    def transport(req, timeout):
        asked.append(req.get("after"))
        return {"ok": True, "out": pages.pop(0)}
    monkeypatch.setattr(agent, "transport", transport)
    return asked


def test_collect_writes_events_and_moves_the_cursor(client, monkeypatch):
    now = 1793394120
    ev = {"at": now, "serial": 13, "file": "/cnfg/pods/.env", "user": "mikolas", "auid": "1000",
          "comm": "cat", "success": True}
    asked = _fake_agent(monkeypatch, [{"events": [ev], "last": f"{now}:13", "more": False},
                                      {"events": [], "last": f"{now}:13", "more": False}])
    con = db.connect()
    try:
        assert hostaudit.collect(con) == 1
        assert hostaudit.collect(con) == 0
        assert asked == ["", f"{now}:13"]
        row = con.execute("SELECT * FROM audit WHERE action='host.secret_read'").fetchone()
        assert (row["actor"], row["target"], row["ts"], row["result"]) == ("host:mikolas", "/cnfg/pods/.env", now, "ok")
        assert json.loads(row["fields_json"])["comm"] == "cat"
        items = hostaudit.attention_items(con, now=now + 60)
        assert [i["severity"] for i in items] == ["yellow"] and "by mikolas" in items[0]["text"]
        # HMC#332: the audit item's header (contract 1.27)
        assert (items[0]["subject"], items[0]["status"]) == ("/cnfg/pods/.env", "Secret read on the host")
        assert items[0]["reason"] == "Read by mikolas in the last day."
        assert items[0]["facts"] == [{"label": "Read by", "value": "mikolas"},
                                     {"label": "Reads in the last day", "value": "1"}]
        assert hostaudit.attention_items(con, now=now + 2 * 86400) == []
        assert any(i["key"].startswith("secret-read:") for i in attention.items(con, now=now + 60))
    finally:
        con.close()


def test_a_failed_write_keeps_the_cursor(client, monkeypatch):
    bad = {"at": 1, "serial": 1, "file": "/cnfg/pods/.env", "user": "mikolas", "success": True}
    _fake_agent(monkeypatch, [{"events": [bad], "last": "1:1", "more": False}])
    monkeypatch.setattr(hostaudit, "store", lambda con, events: 1 / 0)
    con = db.connect()
    try:
        try:
            hostaudit.collect(con)
        except ZeroDivisionError:
            pass
        assert hostaudit._cursor(con) == ""
    finally:
        con.close()


def test_ausearch_gets_a_two_digit_year_and_a_refusal_is_not_empty(monkeypatch):
    """2.01.0: "10/23/2026" made ausearch print "Error parsing start date" and exit 1, which
    read as no matches; under LC_ALL=C its date is %x, mm/dd/yy."""
    import subprocess
    import time as _t
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, seen.get("rc", 1), "", seen.get("err", "<no matches>\n"))
    monkeypatch.setattr(subprocess, "run", run)
    start = _t.mktime((2026, 10, 23, 9, 5, 0, 0, 0, -1))
    assert A._ausearch(start) == ""
    assert seen["cmd"][-2:] == ["10/23/26", "09:05:00"]
    seen.update(err="Error parsing start date (10/23/2026)\n")
    try:
        A._ausearch(start)
    except A.Refused:
        pass
    else:
        raise AssertionError("a refused date read as no matches")
