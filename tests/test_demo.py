"""A demo HMC: app/demo.py's rules, its pages, and the host's reset script run against a sysroot."""
import datetime
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app import accounts, backup, config, db, demo, onboard, restore, searchindex, web
from conftest import ADMIN_PW, login, setup_admin

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "install/hmc-demo-reset"
BERLIN = {"every": 24, "at": "03:00", "tz": "Europe/Berlin"}


def con():
    return db.connect()


@pytest.fixture
def demo_client(client, monkeypatch):
    """A demo as the installer leaves it: set up over the API, signed in as its admin."""
    monkeypatch.setenv("HMC_DEMO", "1")
    monkeypatch.setenv("HMC_DEMO_TZ", "Europe/Berlin")
    monkeypatch.setattr(web, "_apply_apps", lambda who, wanted: None)
    r = client.post("/_hmc/setup/api", json={"passphrase": ADMIN_PW})
    assert r.status_code == 201, r.text
    client.setup = r.json()
    login(client, demo.ADMIN)
    return client


# --- the schedule ----------------------------------------------------------------

def at(text):
    return datetime.datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("Europe/Berlin")).timestamp()


@pytest.mark.parametrize("every, now, last, following", [
    (24, "2026-12-10T02:59", "2026-12-09T03:00", "2026-12-10T03:00"),
    (24, "2026-12-10T03:00", "2026-12-10T03:00", "2026-12-11T03:00"),
    (1, "2026-12-10T14:20", "2026-12-10T14:00", "2026-12-10T15:00"),
    (6, "2026-12-10T22:00", "2026-12-10T21:00", "2026-12-11T03:00"),
    (24, "2026-03-29T12:00", "2026-03-29T03:00", "2026-03-30T03:00"),   # the clock moved that night
])
def test_reset_times(every, now, last, following):
    s = {**BERLIN, "every": every}
    assert demo.HOST.slot(at(now), s) == at(last)
    assert demo.HOST.next_slot(at(now), s) == at(following)


def test_a_schedule_that_is_not_one_reads_as_the_default():
    for doc in ({}, {"every": 5}, {"every": True, "at": "3"}, {"at": "24:00", "tz": "../etc/passwd"}, []):
        assert demo.HOST.schedule(doc) == demo.HOST.DEFAULT


# --- setup -------------------------------------------------------------------------

def test_setup_asks_for_the_passphrase_only(client, monkeypatch):
    monkeypatch.setenv("HMC_DEMO", "1")
    page = client.get("/_hmc/setup").text
    assert 'name="passphrase"' in page and 'name="handle"' not in page
    r = client.post("/_hmc/setup/api", json={"passphrase": ADMIN_PW, "handle": "someone"})
    assert r.status_code == 400


def test_setup_makes_the_three_people_and_the_flow_is_done(demo_client):
    c = con()
    assert [tuple(r) for r in c.execute("SELECT handle, is_admin FROM users ORDER BY handle")] == \
        [("admin", 1), ("demo1", 0), ("demo2", 0)]
    assert onboard.step(c) == "done" and demo.on(c)
    assert demo_client.setup["next"] == "done" and demo_client.setup["recovery_code"]
    for handle in ("demo1", "demo2"):
        login(demo_client, handle, "demo@hmc")


def test_demo_offers_supported_apps_on_arm(client, monkeypatch):
    from app import catalogue

    monkeypatch.setenv("HMC_DEMO", "1")
    monkeypatch.setattr(catalogue, "arm_unavailable", lambda who, names: {"hmbi": "no Linux arm64 image"})
    chosen = []
    monkeypatch.setattr(web, "_apply_apps", lambda who, wanted: chosen.extend(wanted))
    assert client.post("/_hmc/setup/api", json={"passphrase": ADMIN_PW}).status_code == 201
    assert {name for name, _ in chosen} == set(catalogue.NAMES) - {"hmbi"}


def test_the_marker_decides_not_the_environment(demo_client, monkeypatch):
    monkeypatch.delenv("HMC_DEMO")
    assert demo.on(con())


def test_a_production_hmc_does_not_become_a_demo(admin, monkeypatch):
    monkeypatch.setenv("HMC_DEMO", "1")
    assert not demo.on(con())
    assert admin.get("/_hmc/api/system/demo").status_code == 404
    assert admin.post("/_hmc/system/demo", data={"action": "reset"}).status_code == 404
    assert "demo1" not in admin.get("/_hmc/login").text
    assert not any(x["href"] == "/_hmc/system/demo" for x in searchindex.entries(con()))


# --- the people are fixed -------------------------------------------------------------

def test_nobody_is_added_changed_or_promoted(demo_client):
    c = con()
    assert demo.FIXED in str(accounts.create(c, "admin", "eve", "Eve", ADMIN_PW, False))
    assert not c.execute("SELECT 1 FROM users WHERE handle='eve'").fetchone()
    login(demo_client, "demo1", demo.PASSWORD)
    before = c.execute("SELECT pw_hash FROM users WHERE handle='demo1'").fetchone()[0]
    assert accounts.change_own(c, "demo1", demo.PASSWORD, ADMIN_PW + " two") is not None
    assert c.execute("SELECT pw_hash FROM users WHERE handle='demo1'").fetchone()[0] == before


def test_the_sign_in_page_names_the_open_accounts(demo_client):
    demo_client.cookies.clear()
    page = demo_client.get("/_hmc/login").text
    assert "demo1" in page and "demo2" in page and demo.PASSWORD in page


def test_the_admins_new_passphrase_outlives_a_reset(demo_client):
    c = con()
    kept = c.execute("SELECT pw_hash FROM users WHERE handle='admin'").fetchone()[0]
    assert accounts.change_own(c, "admin", ADMIN_PW, "another long passphrase here") is None
    c.execute("UPDATE users SET pw_hash=? WHERE handle='admin'", (kept,))       # what a reset does
    demo.restore_admin(c)
    c.commit()
    login(demo_client, "admin", "another long passphrase here")


# --- no way to production ---------------------------------------------------------------

def test_a_demo_is_neither_restored_nor_restored_into(demo_client, tmp_path, monkeypatch):
    backup.snapshot()
    snap = restore.offered()[0]["name"]
    with pytest.raises(restore.Refused, match="demo"):
        restore.check(restore.named(snap))


# --- System, Demo -------------------------------------------------------------------------

def test_system_demo_page_and_api(demo_client):
    page = demo_client.get("/_hmc/system/demo").text
    assert 'name="every"' in page and 'name="at"' in page
    r = demo_client.put("/_hmc/api/system/demo", json={"every": 1})
    assert r.status_code == 200 and r.json()["values"]["every"] == 1 and r.json()["values"]["at"] == "03:00"
    assert demo_client.put("/_hmc/api/system/demo", json={"every": 5}).status_code == 400
    assert demo_client.put("/_hmc/api/system/demo", json={"at": "25:00"}).status_code == 400
    r = demo_client.post("/_hmc/api/system/demo/reset")
    assert r.status_code == 200 and r.json()["values"]["waiting"] == "reset"
    assert demo_client.post("/_hmc/api/system/demo/keep").status_code == 400     # one at a time
    assert demo_client.post("/_hmc/api/system/demo/production").status_code == 400
    login(demo_client, "demo1", demo.PASSWORD)
    assert demo_client.post("/_hmc/api/system/demo/reset").status_code in (403, 404)


def test_the_first_keep_is_asked_once(demo_client):
    doc = config.DATA / "demo.json"
    demo.tick()
    first = json.loads(doc.read_text())
    assert first["request"]["action"] == "keep" and first["tz"] == "Europe/Berlin"
    assert doc.stat().st_mode & 0o777 == 0o600
    (config.DATA / "demo-state.json").write_text(json.dumps({"kept_at": 1, "handled": first["request"]["id"]}))
    demo.tick()
    assert json.loads(doc.read_text())["request"] == first["request"]


# --- the host's script ------------------------------------------------------------------------

STUB = r'''#!/usr/bin/env python3
"""systemctl and runuser: units are files under $STUB_UNITS, active while they exist."""
import os, sys
from pathlib import Path
a = sys.argv[1:]
if Path(sys.argv[0]).name == "runuser":
    a = a[a.index("systemctl") + 1:]
a = [x for x in a if not x.startswith("-")]
d = Path(os.environ["STUB_UNITS"])
with open(d.parent / "calls.log", "a") as f:
    f.write(" ".join(a) + "\n")
if a[0] == "is-active":
    sys.exit(0 if (d / a[1]).exists() else 3)
if a[0] == "start":
    (d / a[1]).touch()
if a[0] == "stop":
    (d / a[1]).unlink(missing_ok=True)
'''


@pytest.fixture
def host(tmp_path):
    if os.geteuid():
        pytest.skip("the script runs as root only")
    S = tmp_path / "sys"
    for d in ("etc/hmc-agent", "etc/containers/systemd", "srv/hm/data/hmc", "srv/hm/data/app", "srv/hm/cnfg",
              "usr/local/lib/hmc-agent"):
        (S / d).mkdir(parents=True)
    (S / "etc/hmc-install.env").write_text("# answers\nIMAGE=x\nROOT=/srv/hm\nDEMO=1\n")
    for u in ("hmc-traefik", "hmc-cloudflared"):
        (S / f"etc/containers/systemd/{u}.container").write_text("[Container]\n")
    (S / "srv/hm/data/app/notes").write_text("kept")
    units, bindir = tmp_path / "units", tmp_path / "bin"
    units.mkdir()
    bindir.mkdir()
    for u in ("hmc-agent", "hmc-traefik", "hmc-cloudflared"):
        (units / u).touch()
    for n in ("systemctl", "runuser"):
        (bindir / n).write_text(STUB)
        (bindir / n).chmod(0o755)
    # the script asks the password database for the two service users
    shim = tmp_path / "run.py"
    shim.write_text("import pwd, runpy, sys, types\n"
                    "pwd.getpwnam = lambda n: types.SimpleNamespace(pw_dir='/var/lib/' + n)\n"
                    f"sys.argv = [{str(SCRIPT)!r}, *sys.argv[1:]]\n"
                    f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n")

    def run(action):
        return subprocess.run([sys.executable, str(shim), action], capture_output=True, text=True, env={
            "PATH": f"{bindir}:{os.environ['PATH']}", "HMC_INSTALL_SYSROOT": str(S), "STUB_UNITS": str(units)})
    run.S, run.units, run.hmc, run.calls = S, units, S / "srv/hm/data/hmc", tmp_path / "calls.log"
    return run


def host_state(host):
    return json.loads((host.hmc / "demo-state.json").read_text())


def test_script_puts_back_what_was_kept(host):
    app = host.S / "srv/hm/data/app"
    assert host("keep").returncode == 0
    (app / "notes").write_text("a visitor's")
    (app / "upload").write_text("x")
    (host.S / "etc/hmc-agent/allow.json").write_text("{}")
    (host.S / "etc/containers/systemd/new.kube").write_text("")
    (host.units / "new").touch()
    (host.hmc / "demo.json").write_text(json.dumps({"every": 1, "admin_hash": "h", "request": {"id": "1"}}))
    r = host("reset")
    assert r.returncode == 0, r.stderr
    assert (app / "notes").read_text() == "kept" and not (app / "upload").exists()
    assert not (host.S / "etc/hmc-agent/allow.json").exists()
    assert not (host.S / "etc/containers/systemd/new.kube").exists()
    assert {p.name for p in host.units.iterdir()} == {"hmc-agent", "hmc-traefik", "hmc-cloudflared"}
    # the schedule and the admin's passphrase are not the visitors'
    assert json.loads((host.hmc / "demo.json").read_text()) == {"every": 1, "admin_hash": "h"}
    assert host_state(host)["last_reset"] and "error" not in host_state(host)
    assert "stop hmc-cloudflared" not in host.calls.read_text()


def test_script_tick_resets_when_due_and_only_then(host):
    assert host("keep").returncode == 0
    st = host.S / "srv/hm/demo/state.json"
    note = host.S / "srv/hm/data/app/notes"
    note.write_text("changed")
    now = time.time()
    st.write_text(json.dumps({"kept_at": int(now)}))
    assert host("tick").returncode == 0 and note.read_text() == "changed"
    st.write_text(json.dumps({"kept_at": int(now - 90000)}))
    assert host("tick").returncode == 0 and note.read_text() == "kept"


def test_script_takes_a_request_once_and_finishes_a_broken_reset(host):
    assert host("reset").returncode == 1                       # nothing kept yet
    assert "no start state" in host_state(host)["error"]
    req = host.hmc / "demo.json"
    req.write_text(json.dumps({"request": {"id": "a1", "action": "keep"}}))
    assert host("tick").returncode == 0
    assert host_state(host)["handled"] == "a1" and "error" not in host_state(host)
    kept = host_state(host)["kept_at"]
    assert host("tick").returncode == 0 and host_state(host)["kept_at"] == kept
    note = host.S / "srv/hm/data/app/notes"
    note.unlink()
    st = host.S / "srv/hm/demo/state.json"
    st.write_text(json.dumps({**json.loads(st.read_text()), "busy": "reset", "carry": {"every": 2}}))
    assert host("tick").returncode == 0 and note.read_text() == "kept"
    assert json.loads(req.read_text()) == {"every": 2}


def test_script_does_not_follow_a_link_hmc_planted(host):
    secret = host.S / "secret"
    secret.write_text(json.dumps({"request": {"id": "a1", "action": "keep"}}))
    (host.hmc / "demo.json").symlink_to(secret)
    assert host("tick").returncode == 0
    assert not (host.S / "srv/hm/demo/baseline").exists()


def test_script_refuses_a_host_that_is_not_a_demo(host):
    (host.S / "etc/hmc-install.env").write_text("ROOT=/srv/hm\n")
    r = host("reset")
    assert r.returncode == 1 and "not a demo" in r.stderr
    assert not (host.S / "srv/hm/demo").exists()
