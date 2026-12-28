"""Space (HMC#338, docs/architecture.md): the settings, the schedule, the job and what it sends,
the attention items, the System fold, and the menu and API nodes. The agent's classification is
tests/test_agent_space.py; here the agent is a stub that records what HMC asks."""
import datetime
import json
import sys
import time
from pathlib import Path

import pytest

from app import agent, attention, db, settings, space
from conftest import ADMIN, login, section
from test_menu import API, member, nodes, reads
from test_person_api import H, _bearer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "hmkit" / "tools"))
import hmcontract  # noqa: E402

GB = 10 ** 9


def report(pct=92, backups_pct=40, freeable=(5 * GB, 44 * GB)):
    def fs(mount, p):
        return {"mount": mount, "size": 1000 * GB, "used": p * 10 * GB, "avail": (100 - p) * 10 * GB}
    cand = {"dangling": {"count": 47, "bytes": freeable[0]}, "old_images": {"count": 390, "bytes": freeable[1]},
            "journal": {"count": 1, "bytes": 3 * GB}, "unused_images": {"count": 500, "bytes": 49 * GB},
            "stopped_containers": {"count": 2, "bytes": 4000}}
    return {"filesystems": [fs("/", pct), fs("/data/backups", backups_pct)],
            "stores": [{"store": "root", "images": 2772, "size": 52 * GB, "reclaimable": 49 * GB},
                       {"store": "rootless", "images": None, "size": None, "reclaimable": None, "error": "no user"}],
            "apps": [{"app": "hmedia", "bytes": 9 * GB}, {"app": "hmtrip", "bytes": None}, {"app": "hmtree", "bytes": GB}],
            "journal": 4 * GB, "volumes": [{"store": "root", "name": "trivy-cache", "bytes": GB, "in_use": False}],
            "candidates": cand}


class Agent:
    """Records every call; answers space.report with `rep` and space.clean with `clean`."""
    def __init__(self, rep=None):
        self.calls = []
        self.rep = rep or report()
        self.clean = lambda req: {"dry_run": False, "truncated": False, "classes": {
            c: {"removed": 3, "bytes": 2 * GB, "kept_in_use": 1, "failed": 0} for c in req["classes"]}}

    def __call__(self, who, verb, app=None, **kw):
        self.calls.append((who, verb, kw))
        if verb == "space.report":
            return json.loads(json.dumps(self.rep))
        if verb == "space.clean":
            out = self.clean(kw)
            if isinstance(out, Exception):
                raise out
            return out
        raise agent.Unreachable("no agent in tests")

    def verbs(self):
        return [c[1] for c in self.calls]


@pytest.fixture(autouse=True)
def fresh_space(monkeypatch):
    monkeypatch.setattr(space, "REPORT", {"at": 0.0, "sizes_at": 0.0, "data": None, "error": ""})
    monkeypatch.setattr(space, "RUNNING", {"name": None})
    for k in ("AUTO", "IMAGE_DAYS", "KEEP_TAGS", "JOURNAL_MAX", "WARN_PERCENT"):
        monkeypatch.delenv(f"HMC_SPACE_{k}", raising=False)


@pytest.fixture
def stub(monkeypatch):
    a = Agent()
    monkeypatch.setattr(agent, "call", a)
    return a


def ts(y, mo, d, h=12, mi=0):
    return datetime.datetime(y, mo, d, h, mi).timestamp()


# ------------------------------------------------------------ settings
def test_settings_defaults_and_validation(admin):
    got = {k: settings.get(k) for k in settings.SPACE}
    assert got == {"space.auto": "weekly", "space.image_days": "14", "space.keep_tags": "2",
                   "space.journal_max": "1G", "space.warn_percent": "90", "space.grade": "S"}
    ok = {"space.auto": [("Daily", "daily"), (" off ", "off")], "space.image_days": [("1", "1"), ("365", "365")],
          "space.keep_tags": [("1", "1"), ("20", "20")], "space.journal_max": [("500m", "500M"), ("2G", "2G")],
          "space.warn_percent": [("50", "50"), ("99", "99")]}
    bad = {"space.auto": ["", "hourly", "on"], "space.image_days": ["0", "366", "x", "-1", "1.5"],
           "space.keep_tags": ["0", "21"], "space.journal_max": ["", "1T", "0G", "1", "G", "1000000G", "-1G"],
           "space.warn_percent": ["49", "100", ""]}
    for key, pairs in ok.items():
        for raw, want in pairs:
            assert settings.check(key, raw) == want
    for key, raws in bad.items():
        for raw in raws:
            with pytest.raises(ValueError):
                settings.check(key, raw)


def test_a_bad_seed_is_ignored_and_a_good_one_is_read(monkeypatch):
    monkeypatch.setenv("HMC_SPACE_AUTO", "hourly")
    assert settings.get("space.auto") == "weekly"
    monkeypatch.setenv("HMC_SPACE_AUTO", "daily")
    assert settings.get("space.auto") == "daily"


def test_the_fold_saves_all_or_nothing(admin):
    f = {"space.auto": "daily", "space.image_days": "30", "space.keep_tags": "3", "space.journal_max": "2g",
         "space.warn_percent": "85", "space.grade": "m"}
    r = admin.post("/_hmc/system/space/settings", data=f, follow_redirects=False)
    assert r.status_code == 303
    assert [settings.get(k) for k in settings.SPACE] == ["daily", "30", "3", "2G", "85", "M"]
    r = admin.post("/_hmc/system/space/settings", data={**f, "space.auto": "off", "space.keep_tags": "0"})
    assert r.status_code == 400 and "Tags kept per repository" in r.text
    assert settings.get("space.auto") == "daily"          # the good one was not saved either
    assert 'value="0"' in r.text                          # what was typed comes back


# ------------------------------------------------------------ the schedule
def test_due_off_daily_weekly():
    sat_noon = ts(2026, 11, 7)                       # a Saturday
    sun_2am, sun_4am = ts(2026, 11, 8, 2), ts(2026, 11, 8, 4)
    assert datetime.date(2026, 11, 8).weekday() == 6
    assert not space.due("off", 0.0, sun_4am) and not space.due("bogus", 0.0, sun_4am)
    assert not space.due("daily", None, sun_4am)                  # never armed: not due
    # daily: due once 03:00 has passed since the last run
    assert space.due("daily", ts(2026, 11, 7, 3, 5), sun_4am)
    assert not space.due("daily", ts(2026, 11, 8, 3, 5), sun_4am)
    assert not space.due("daily", ts(2026, 11, 7, 3, 5), sun_2am)  # before tonight's slot
    assert not space.due("daily", sat_noon, ts(2026, 11, 7, 23))
    # weekly: the slot is Sunday 03:00
    assert space.due("weekly", ts(2026, 11, 1, 3, 5), sun_4am)
    assert not space.due("weekly", ts(2026, 11, 8, 3, 5), ts(2026, 11, 12))
    assert not space.due("weekly", sat_noon, ts(2026, 11, 7, 23))
    assert not space.due("weekly", sat_noon, sun_2am)
    assert space.due("weekly", sat_noon, sun_4am)
    assert space.slot_start("weekly", ts(2026, 11, 11)) == ts(2026, 11, 8, 3)


def tick_at(now):
    space.tick(now, background=False)


def test_the_first_tick_arms_and_does_not_clean(admin, stub):
    tick_at(ts(2026, 11, 8, 4))
    con = db.connect()
    assert space.job_at(con) == ts(2026, 11, 8, 4) and space.last(con) is None
    con.close()
    assert "space.clean" not in stub.verbs()


def test_auto_off_never_arms_and_never_cleans(admin, stub):
    con = db.connect()
    settings.put(con, "t", "space.auto", "off")
    con.close()
    tick_at(ts(2026, 11, 8, 4))
    tick_at(ts(2026, 12, 8, 4))
    con = db.connect()
    assert space.job_at(con) is None
    con.close()
    assert "space.clean" not in stub.verbs()


def test_the_job_runs_the_three_safe_classes_without_manual_and_is_audited(admin, stub):
    tick_at(ts(2026, 11, 1, 12))                         # armed on a Sunday noon
    tick_at(ts(2026, 11, 8, 4))                          # the next Sunday after 03:00
    who, verb, kw = next(c for c in stub.calls if c[1] == "space.clean")
    assert kw["classes"] == ["dangling", "old_images", "journal"] and kw["manual"] is False
    assert kw["dry_run"] is False and kw["image_days"] == 14 and kw["keep_tags"] == 2 and kw["journal_max"] == "1G"
    con = db.connect()
    try:
        rec = space.last(con)
        assert rec["by"] == "system" and rec["classes"]["old_images"]["removed"] == 3 and rec["error"] == ""
        row = con.execute("SELECT * FROM audit WHERE action='space-clean'").fetchone()
        assert row["actor"] == "system" and row["result"] == "ok"
        assert "classes=dangling,old_images,journal" in row["detail"] and "removed=9" in row["detail"]
        assert "bytes=6000000000" in row["detail"] and "manual=false" in row["detail"]
        assert space.job_at(con) == ts(2026, 11, 8, 4)
    finally:
        con.close()
    n = stub.verbs().count("space.clean")
    tick_at(ts(2026, 11, 8, 4, 5))                       # same slot: not again
    assert stub.verbs().count("space.clean") == n


def test_the_job_never_sends_a_manual_class_whatever_the_settings(admin, stub):
    con = db.connect()
    for k, v in (("space.auto", "daily"), ("space.image_days", "1"), ("space.keep_tags", "1")):
        settings.put(con, "t", k, v)
    con.close()
    tick_at(ts(2026, 11, 1, 12))
    for day in range(2, 9):
        tick_at(ts(2026, 11, day, 4))
    sent = [c[2] for c in stub.calls if c[1] == "space.clean"]
    assert len(sent) >= 5
    assert all(set(k["classes"]) == set(space.SAFE) and k["manual"] is False for k in sent)


def test_a_failed_job_is_audited_and_waits_for_the_next_slot(admin, stub):
    stub.clean = lambda req: agent.Error("host: rmi blew up")
    tick_at(ts(2026, 11, 1, 12))
    tick_at(ts(2026, 11, 8, 4))
    tick_at(ts(2026, 11, 8, 5))
    assert stub.verbs().count("space.clean") == 1
    con = db.connect()
    try:
        assert space.last(con)["error"] == "host: rmi blew up"
        assert con.execute("SELECT result FROM audit WHERE action='space-clean'").fetchone()["result"] == "fail"
    finally:
        con.close()


def test_the_idle_tick_measures_hourly_and_sizes_daily(admin, stub):
    t = ts(2026, 11, 3, 10)
    tick_at(t)                                           # arms
    tick_at(t + 10)                                      # nothing measured yet: a full look
    assert stub.calls[-1][2]["sizes"] is True and space.REPORT["data"]
    tick_at(t + 600)
    assert stub.verbs().count("space.report") == 1       # under an hour
    tick_at(t + 3700)
    assert stub.calls[-1][2]["sizes"] is False
    assert space.REPORT["data"]["apps"][0]["app"] == "hmedia"     # the sizes carried over


def test_a_busy_worker_is_not_started_twice(admin, stub):
    assert space._busy.acquire(blocking=False)
    try:
        assert space.start_clean("marta", ["dangling"], False, background=False) is False
    finally:
        space._busy.release()
    assert "space.clean" not in stub.verbs()


# ------------------------------------------------------------ attention
def test_attention_item_appears_at_the_threshold_and_clears(admin, stub):
    con = db.connect()
    try:
        assert not [i for i in attention.items(con) if i["key"].startswith("space:")]
        space.measure()
        got = {i["key"]: i for i in attention.items(con) if i["key"].startswith("space:")}
        assert list(got) == ["space:/"]                       # the backups mount at 40 % is quiet
        i = got["space:/"]
        assert i["text"] == "/ is 92 % full, 49 GB of images can be freed." and i["severity"] == "yellow"
        assert i["href"] == "/_hmc/system/space"
        stub.rep = report(pct=89)
        space.measure()
        assert not [i for i in attention.items(con) if i["key"].startswith("space:")]
        settings.put(con, "t", "space.warn_percent", "80")
        assert [i["key"] for i in attention.items(con) if i["key"].startswith("space:")] == ["space:/"]
        stub.rep = report(pct=50, backups_pct=95)
        space.measure()
        got = [i for i in attention.items(con) if i["key"].startswith("space:")]
        assert [i["key"] for i in got] == ["space:/data/backups"] and "can be freed" not in got[0]["text"]
    finally:
        con.close()


def test_a_failed_cleanup_is_an_item_until_a_later_one_succeeds(admin, stub):
    stub.rep = report(pct=10, backups_pct=10)
    stub.clean = lambda req: {"dry_run": False, "truncated": False, "classes": {
        "dangling": {"removed": 0, "bytes": 0, "kept_in_use": 0, "failed": 2, "error": "rmi: storage busy"}}}
    space.run_clean("system", ["dangling"])
    con = db.connect()
    try:
        items = [i for i in attention.items(con) if i["key"].startswith("space:")]
        assert len(items) == 1 and "rmi: storage busy" in items[0]["text"]
        stub.clean = Agent().clean
        space.run_clean("system", ["dangling"])
        assert not [i for i in attention.items(con) if i["key"].startswith("space:")]
    finally:
        con.close()


def test_a_refused_agent_call_is_a_failed_cleanup(admin, stub):
    stub.clean = lambda req: agent.Unreachable("agent unreachable: gone")
    rec = space.run_clean("marta", ["journal"])
    assert rec["error"].startswith("agent unreachable")
    con = db.connect()
    try:
        assert [i for i in attention.items(con) if i["key"].startswith("space:clean@")]
    finally:
        con.close()


# ------------------------------------------------------------ the System page
def test_the_space_fold_renders_for_an_admin(admin, stub):
    page = section(admin, "system")
    assert 'data-node="system/space"' in page and "<summary>Space<span" not in page and "not measured" in page
    space.measure()
    space.run_clean("system", ["dangling"])
    page = section(admin, "system")
    assert "92 %" in page                                                    # the closed count
    for word in ("Image stores", "Largest apps", "Safe to clean", "Not safe, manual", "Untagged images",
                 "All unused images", "Stopped containers", "Last cleanup", "Space settings", "<progress",
                 "Rollback needs a pull", "Their logs and layers go",
                 "never deletes data"):
        assert word in page, word
    assert page.index("hmedia") < page.index("hmtree")                       # largest first
    assert 'placeholder="unused_images"' in page and 'placeholder="stopped_containers"' in page
    assert 'name="space.auto"' in page and "Automatic cleanup" in page


def test_the_page_clean_asks_for_the_right_word(admin, stub):
    space.measure()
    r = admin.post("/_hmc/system/space", data={"action": "clean", "cls": "dangling", "confirm": "yes"})
    assert r.status_code == 400 and "Type clean to confirm" in r.text
    r = admin.post("/_hmc/system/space", data={"action": "clean", "cls": "unused_images", "confirm": "clean"})
    assert r.status_code == 400 and "Type unused_images to confirm" in r.text
    r = admin.post("/_hmc/system/space", data={"action": "clean", "cls": "volumes", "confirm": "volumes"})
    assert r.status_code == 400
    assert "space.clean" not in stub.verbs()
    for cls, word, manual in (("dangling", "clean", False), ("unused_images", "unused_images", True),
                              ("stopped_containers", "stopped_containers", True)):
        r = admin.post("/_hmc/system/space", data={"action": "clean", "cls": cls, "confirm": word})
        assert r.status_code == 200 and "Cleaning" in r.text
        deadline = time.time() + 5
        while space.RUNNING["name"] and time.time() < deadline:
            time.sleep(0.02)
        kw = [c[2] for c in stub.calls if c[1] == "space.clean"][-1]
        assert kw["classes"] == [cls] and kw["manual"] is manual


def test_measure_now_starts_a_report(admin, stub):
    r = admin.post("/_hmc/system/space", data={"action": "measure"})
    assert r.status_code == 200
    deadline = time.time() + 5
    while space.RUNNING["name"] and time.time() < deadline:
        time.sleep(0.02)
    sent = [c for c in stub.calls if c[1] == "space.report"]
    assert len(sent) == 1 and sent[0][2]["sizes"] is True


def test_a_member_gets_404_on_every_space_route(admin, stub):
    tok = _bearer(admin)
    itok = member(admin, tok)
    for path in ("system/space", "system/space/cleanable", "system/space/manual/unused_images",
                 "system/space/settings/schema", "system/space/settings/config"):
        assert admin.get(API + path, headers=H(tok)).status_code == 200, path
        assert admin.get(API + path, headers=H(itok)).status_code == 404, path
    for path, body in (("system/space/measure", {}), ("system/space/cleanable/dangling/clean", {"confirm": "clean"}),
                       ("system/space/manual/unused_images/unused_images/clean", {"confirm": "unused_images"})):
        assert admin.post(API + path, headers=H(itok), json=body).status_code == 404, path
    assert admin.put(API + "system/space/settings/config", headers=H(itok),
                     json={"space_auto": {"value": "off"}}).status_code == 404
    assert "space.clean" not in stub.verbs()


def test_the_page_routes_404_for_a_member(admin, stub):
    admin.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    admin.post("/_hmc/logout")
    login(admin, "marta", "maple river onyx tulip")
    assert admin.get("/_hmc/system").status_code == 404
    for path, data in (("/_hmc/system/space", {"action": "clean", "cls": "dangling", "confirm": "clean"}),
                       ("/_hmc/system/space/settings", {"space.auto": "off"})):
        assert admin.post(path, data=data).status_code == 404, path
    assert "space.clean" not in stub.verbs()


# ------------------------------------------------------------ menu and API
def test_menu_nodes_validate_and_the_reads_answer_without_the_agent(admin):
    tok = _bearer(admin)
    doc = admin.get(API + "menu", headers=H(tok)).json()
    assert hmcontract.menu_errors(doc) == []
    found = {n["id"]: n for n in nodes(doc["sections"]) if n["id"].startswith("system/space")}
    assert set(found) == {"system/space", "system/space/state", "system/space/cleanable",
                          "system/space/unused-images", "system/space/stopped-containers", "system/space/settings"}
    assert found["system/space/settings"]["kind"] == "settings"
    measure = found["system/space/state"]["commands"][0]
    assert measure["id"] == "measure" and measure["path"] == "system/space/measure" and measure["form"] == []
    act = found["system/space/cleanable"]["actions"][0]
    assert act["confirm"]["word"] == "clean" and act["path"] == "system/space/cleanable/{id}/clean"
    for cls, leaf in (("unused_images", "unused-images"), ("stopped_containers", "stopped-containers")):
        a = found[f"system/space/{leaf}"]["actions"][0]
        assert a["confirm"]["word"] == cls and a["path"] == f"system/space/manual/{cls}/{{id}}/clean"
        assert cls in a["confirm"]["label"]["en"] or "Type" in a["confirm"]["label"]["en"]
    for n in found.values():
        for path in reads(n):
            r = admin.get(API + path, headers=H(tok))
            assert r.status_code == 200, (n["id"], path, r.text)
            if n["kind"] == "facts":
                assert {f["key"] for f in n["fields"]} <= set(r.json()["values"]), n["id"]
            if path.endswith("schema"):
                assert hmcontract.settings_errors(r.json()) == []


def test_api_shapes_from_a_measurement(admin, stub):
    tok = _bearer(admin)
    space.measure()
    vals = admin.get(API + "system/space", headers=H(tok)).json()["values"]
    assert all(isinstance(v, str) for v in vals.values())
    assert "/ 92 % full" in vals["filesystems"] and "hmedia 9.0 GB" in vals["apps"] and vals["journal"] == "4.0 GB"
    items = admin.get(API + "system/space/cleanable", headers=H(tok)).json()["items"]
    assert [i["id"] for i in items] == ["dangling", "old_images", "journal"]
    assert items[1]["facts"] == {"count": "390", "size": "44 GB", "consequence": space.CONSEQUENCE["old_images"]}
    man = admin.get(API + "system/space/manual/stopped_containers", headers=H(tok)).json()["items"]
    assert [i["id"] for i in man] == ["stopped_containers"] and man[0]["facts"]["count"] == "2"
    assert admin.get(API + "system/space/manual/dangling", headers=H(tok)).status_code == 404


def test_api_clean_needs_the_class_word(admin, stub):
    tok = _bearer(admin)
    p = "system/space/cleanable/dangling/clean"
    assert admin.post(API + p, headers=H(tok), json={}).status_code == 400
    assert admin.post(API + p, headers=H(tok), json={"confirm": "dangling"}).status_code == 400
    assert admin.post(API + "system/space/cleanable/unused_images/clean", headers=H(tok),
                      json={"confirm": "clean"}).status_code == 404       # a manual class has no safe route
    m = "system/space/manual/unused_images/unused_images/clean"
    assert admin.post(API + m, headers=H(tok), json={"confirm": "clean"}).status_code == 400
    assert admin.post(API + "system/space/manual/dangling/dangling/clean", headers=H(tok),
                      json={"confirm": "dangling"}).status_code == 404
    assert "space.clean" not in stub.verbs()
    assert admin.post(API + m, headers=H(tok), json={"confirm": "unused_images"}).json() == {"started": True}
    deadline = time.time() + 5
    while space.RUNNING["name"] and time.time() < deadline:
        time.sleep(0.02)
    kw = [c[2] for c in stub.calls if c[1] == "space.clean"][0]
    assert kw["classes"] == ["unused_images"] and kw["manual"] is True


def test_api_settings_config_is_all_or_nothing(admin):
    tok = _bearer(admin)
    cfg = admin.get(API + "system/space/settings/config", headers=H(tok)).json()["values"]
    assert cfg["space_auto"]["value"] == "weekly" and cfg["space_image_days"] == {
        "value": 14, "owner": "hmc", "ref": None, "source": "default"}
    r = admin.put(API + "system/space/settings/config", headers=H(tok),
                  json={"space_auto": {"value": "daily"}, "space_keep_tags": {"value": 99}})
    assert r.status_code == 400 and settings.get("space.auto") == "weekly"
    assert admin.put(API + "system/space/settings/config", headers=H(tok),
                     json={"space_keep_tags": {"value": "3"}}).status_code == 400      # an integer
    assert admin.put(API + "system/space/settings/config", headers=H(tok),
                     json={"audit_retain_months": {"value": 3}}).status_code == 400    # not a Space key
    r = admin.put(API + "system/space/settings/config", headers=H(tok),
                  json={"space_auto": {"value": "daily"}, "space_journal_max": {"value": "500m"}})
    assert r.status_code == 200 and r.json()["values"]["space_journal_max"]["value"] == "500M"
    assert settings.get("space.auto") == "daily"


def test_space_keys_are_not_in_the_household_settings(admin):
    tok = _bearer(admin)
    keys = {s["key"] for s in admin.get(API + "settings/schema", headers=H(tok)).json()["settings"]}
    assert not {k for k in keys if k.startswith("space_")}


