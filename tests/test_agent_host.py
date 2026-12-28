"""hmc-agent host.state / host.schedule / host.cancel (docs/architecture.md Part A):
the host buttons. Runs against the fake driver, a temporary <root> and a fake /proc."""
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from driver.fake import FakeDriver  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "uptime").write_text("12345.67 99.0\n")
    (proc / "loadavg").write_text("0.50 0.25 0.10 1/200 999\n")
    (proc / "meminfo").write_text("MemTotal: 1000 kB\nMemFree: 10 kB\nMemAvailable: 400 kB\n")
    monkeypatch.setattr(A, "PROC_UPTIME", proc / "uptime")
    monkeypatch.setattr(A, "PROC_LOADAVG", proc / "loadavg")
    monkeypatch.setattr(A, "PROC_MEMINFO", proc / "meminfo")
    cfg = {**A.DEFAULT_CONFIG, "root": str(tmp_path)}
    drv = FakeDriver(tmp_path / "units")

    def call(verb, **req):
        return A.handle(cfg, {}, drv, {"verb": verb, **req})
    return drv, call


def test_state_reads_proc_and_disk(env):
    _, call = env
    r = call("host.state")
    assert r["ok"], r
    o = r["out"]
    assert o["uptime"] == 12345 and o["load"] == [0.5, 0.25, 0.1]
    assert o["memory"] == {"total": 1024000, "available": 409600}
    assert o["disk"]["total"] > 0 and o["pending"] is None


def test_schedule_then_pending_then_cancel(env):
    drv, call = env
    r = call("host.schedule", action="reboot")
    assert r["ok"] and r["out"]["delay"] == 60
    assert ("power_schedule", "reboot", 60, "hmc") in drv.calls
    assert call("host.state")["out"]["pending"]["action"] == "reboot"
    again = call("host.schedule", action="shutdown")
    assert not again["ok"] and "already scheduled" in again["error"]
    c = call("host.cancel")
    assert c["out"] == {"cancelled": "reboot"} and ("power_cancel", "reboot") in drv.calls
    assert call("host.state")["out"]["pending"] is None


def test_restart_hmc_is_short(env):
    _, call = env
    assert call("host.schedule", action="restart_hmc")["out"]["delay"] == 5


def test_unknown_action_refused(env):
    drv, call = env
    r = call("host.schedule", action="halt")
    assert not r["ok"] and "one of" in r["error"]
    assert not any(c[0] == "power_schedule" for c in drv.calls)


def test_timer_gone_means_nothing_pending(env):
    drv, call = env
    call("host.schedule", action="reboot")
    drv.power.clear()          # the host rebooted, or the timer was stopped by hand
    assert call("host.state")["out"]["pending"] is None
    assert call("host.cancel")["out"] == {"cancelled": None}


def test_updates_is_the_drivers_answer(env):
    drv, call = env
    assert call("host.updates")["out"] == {"manager": "zypper", "count": 3}
    drv.updates = None
    assert call("host.updates")["out"]["count"] is None


# --- oom.kills: the kernel's OOM kills, each named by its container ----------------------------

APP_ID = "577e4526ee4f712dc31123bfaa220823563e4c65d96af572df1ed89a80fc9cad"
ROOT_ID = "a" * 64


def _oom_pair(at, memcg, task, pid, rss_kb):
    return [(at, f"oom-kill:constraint=CONSTRAINT_MEMCG,nodemask=(null),cpuset=x,mems_allowed=0,"
                 f"oom_memcg={memcg},task_memcg={memcg},task={task},pid={pid},uid=896603"),
            (at, f"Memory cgroup out of memory: Killed process {pid} ({task}) total-vm:6838212kB, "
                 f"anon-rss:{rss_kb}kB, file-rss:69532kB, shmem-rss:0kB, UID:896603 pgtables:9320kB")]


def test_oom_kills_names_containers_in_each_store_and_the_host(env):
    import time
    drv, call = env
    now = int(time.time())
    user = ("/user.slice/user-10145.slice/user@10145.service/user.slice/user-libpod_pod_eb0e.slice/"
            f"libpod-{APP_ID}.scope")
    drv.oom_lines = (_oom_pair(now - 100, user, "uvicorn", 280636, 4181980)
                     + _oom_pair(now - 50, f"/machine.slice/libpod-{ROOT_ID}.scope/container", "ffmpeg", 7, 1024)
                     + _oom_pair(now - 10, "/system.slice/foo.service", "foo", 9, 2048)
                     + [(now - 5, "an unrelated line")])
    drv.stores = {10145: {APP_ID: ("hmfoto-app", "hmfoto", "hmfoto.service")}, None: {}}
    r = call("oom.kills")
    assert r["ok"], r
    k = r["out"]["kills"]
    assert k[0] == {"at": now - 100, "task": "uvicorn", "pid": 280636, "rss": 4181980 * 1024,
                    "container": "hmfoto-app", "pod": "hmfoto", "store": "uid 10145", "by_hand": False}
    assert (k[1]["container"], k[1]["pod"], k[1]["store"]) == (ROOT_ID[:12], None, "rootful")
    assert (k[2]["container"], k[2]["store"], k[2]["task"]) == (None, None, "foo")
    assert len(k) == 3


def test_oom_kills_window_is_bounded(env):
    drv, call = env
    assert not call("oom.kills", seconds=0)["ok"]
    assert not call("oom.kills", seconds="1")["ok"]
    r = call("oom.kills", seconds=10 ** 9)
    import time
    assert r["ok"] and r["out"]["since"] >= int(time.time()) - A.OOM_WINDOW_MAX - 2


def test_oom_kills_names_a_replaced_container_from_the_journal(env):
    import time
    drv, call = env
    now = int(time.time())
    user = f"/user.slice/user-10145.slice/user@10145.service/libpod-{APP_ID}.scope"
    drv.oom_lines = _oom_pair(now - 100, user, "uvicorn", 5, 100)
    drv.stores = {10145: {}}                       # the update replaced the container
    drv.journal_names = {APP_ID: ("hmfoto-app", "hmfoto")}
    (k,) = call("oom.kills")["out"]["kills"]
    assert (k["container"], k["pod"]) == ("hmfoto-app", "hmfoto")


def test_oom_kills_tells_a_container_run_by_hand_from_a_service(env):
    import time
    drv, call = env
    now = int(time.time())
    ids = {"b" * 64: ("silly_shockley", "", ""), "c" * 64: ("hmc-hmc", "", "hmc.service")}
    drv.oom_lines = [x for i, cid in enumerate([*ids, "d" * 64])
                     for x in _oom_pair(now - 100 + i, f"/machine.slice/libpod-{cid}.scope", "python", 5 + i, 100)]
    drv.stores, drv.journal_names = {None: {}}, ids
    kills = call("oom.kills")["out"]["kills"]
    assert [(k["container"], k["by_hand"]) for k in kills] == [
        ("silly_shockley", True), ("hmc-hmc", False), ("d" * 12, False)]


# --- load.sample: an inflow run's look at every pod (HMC#507) ----------------------------------

def _scope(root, slice_, cid, **files):
    d = root / slice_ / f"libpod-{cid}.scope"
    (d / "container").mkdir(parents=True)
    for name, text in files.items():
        (d / name.replace("_", ".", 1)).write_text(text)


def test_load_sample_reads_each_pod_from_the_cgroups(env, tmp_path, monkeypatch):
    drv, call = env
    cg = tmp_path / "cgroup"
    monkeypatch.setattr(A, "CGROUPS", cg)
    monkeypatch.setattr(A, "PROC_STAT", tmp_path / "stat")
    monkeypatch.setattr(A, "PROC_PRESSURE", tmp_path / "pressure")
    (tmp_path / "stat").write_text("cpu  100 0 50 800 50 0 0 0 0 0\ncpu0 1 1 1 1\n")
    files = {"memory_peak": "900\n", "memory_current": "500\n", "memory_max": "1000\n", "memory_stat": "anon 300\ninactive_file 120\n",
             "memory_events": "low 0\noom 2\noom_kill 1\n",
             "cpu_stat": "usage_usec 7000\nnr_periods 10\nnr_throttled 3\nthrottled_usec 40\n"}
    _scope(cg, "user.slice/user-10145.slice/user@10145.service", APP_ID, **files)
    _scope(cg, "machine.slice", ROOT_ID, **{**files, "memory_max": "max\n"})
    drv.stores = {10145: {APP_ID: ("hmfinload-app", "hmfinload")}, None: {ROOT_ID: ("other-app", "other")}}
    o = call("load.sample", apps=["hmfinload"])["out"]
    assert o["containers"] == [{"app": "hmfinload", "container": "hmfinload-app", "id": APP_ID[:12],
                                "peak": 900, "current": 500, "used": 380, "limit": 1000, "oom": 1, "cpu_us": 7000,
                                "throttled_us": 40, "periods": 10, "throttled": 3}]
    assert o["ticks"] == {"total": 1000, "idle": 850} and o["load"] == [0.5, 0.25, 0.1]
    assert o["pressure"] is None                      # booted without psi=1
    (tmp_path / "pressure").mkdir()
    (tmp_path / "pressure/cpu").write_text("some avg10=1.00 avg60=12.50 avg300=3.00 total=9\n")
    o = call("load.sample", apps=["other"])["out"]
    assert o["pressure"] == {"cpu": {"some": 12.5}}
    assert o["containers"][0]["limit"] is None


def test_load_sample_wants_app_names(env):
    _, call = env
    for bad in (None, [], ["../x"], "hmfin"):
        assert not call("load.sample", apps=bad)["ok"]
