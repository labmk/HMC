"""Deploy/update/rollback (docs/architecture.md B2) against the real agent code,
in process, on the fake driver: HMC's transport is swapped for hmc_agent.handle,
so every request crosses the same JSON shape the socket carries.

`Host` stands in for podman: which images start (`boots`) and what each one's
health answers (`health`)."""
import json
import re
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent"))

import hmc_agent as A  # noqa: E402
from driver.fake import FakeDriver  # noqa: E402

from app import agent, db, ops  # noqa: E402

from test_agent import UNIT  # noqa: E402

GOOD, NOBOOT, SICK = (f"localhost/hmdemo:{t}" for t in ("good", "noboot", "sick"))
MAN = {"image": GOOD, "ports": [{"container": 3000, "host": 3500}],
       "volumes": [{"name": "data", "mount": "/data"}], "run_as": 1000}


class Host:
    def __init__(self, root):
        self.cfg = {**A.DEFAULT_CONFIG, "root": str(root), "traefik_dir": str(root / "dyn")}
        self.drv = FakeDriver(root / "units")
        self.drv.tags = {"localhost/hmdemo": ["sick", "noboot", "good"]}
        # the fake driver has one unit dir, the rootful one
        self.allow = {**A.DEFAULT_ALLOW, "rootful": ["hmdemo"]}
        self.boots = {GOOD: True, NOBOOT: False, SICK: True}
        self.health = {GOOD: 200, NOBOOT: 0, SICK: 500}
        self.reqs = []
        self.loops = 0
        self.root = root

    def transport(self, req, timeout):
        self.reqs.append(req)
        resp = A.handle(self.cfg, self.allow, self.drv, json.loads(json.dumps(req)))
        if req["verb"] == "status" and resp["ok"]:
            img = resp["out"]["image"]
            up = self.boots.get(img, False) if img else resp["out"]["owner"] == "hand"
            c = {"name": "app", "image": img, "state": "running" if up else "exited", "restarts": 0}
            if up == "loop":         # podman under restartPolicy Always: running, count moves
                self.loops += 1
                c["restarts"] = self.loops
            resp["out"]["containers"] = [c]
        return resp

    def image(self):
        return A._read_json(A.state_dir(self.cfg, "hmdemo") / "current.json")["image"]


@pytest.fixture
def host(tmp_path, monkeypatch, client):
    h = Host(tmp_path / "host")
    (h.root / "dyn").mkdir(parents=True)
    monkeypatch.setattr(agent, "transport", h.transport)
    monkeypatch.setattr(ops, "POLL", 0.01)
    monkeypatch.setattr(ops, "SETTLE", 0.05)
    monkeypatch.setattr(ops, "HEALTH_INTERVAL", 0)
    monkeypatch.setattr(ops, "_status", lambda url: h.health.get(h.image(), 0))
    h.alarms = []
    monkeypatch.setattr(ops, "alarm", h.alarms.append)
    con = db.connect()
    ops.save_settings(con, "hmdemo", deadline_s=1)
    con.close()
    return h


def state(op):
    con = db.connect()
    try:
        return con.execute("SELECT * FROM ops WHERE id=?", (op,)).fetchone()
    finally:
        con.close()


def deployed(host):
    op = ops.deploy("hmdemo", MAN, {}, "mikolas")
    assert state(op)["state"] == "ok", state(op)["detail"]
    return op


def no_token(sub):
    raise AssertionError("no snapshot is asked of an app that declares none")


def test_update_ok(host):
    deployed(host)
    host.boots["localhost/hmdemo:v2"], host.health["localhost/hmdemo:v2"] = True, 200
    op = ops.update("hmdemo", "v2", "mikolas", no_token)
    r = state(op)
    assert r["state"] == "ok" and r["from_image"] == GOOD and r["to_image"] == "localhost/hmdemo:v2"
    assert "no snapshot" in r["detail"]
    assert host.image() == "localhost/hmdemo:v2"
    con = db.connect()
    assert ops.settings(con, "hmdemo")["manifest"]["image"] == "localhost/hmdemo:v2"
    verbs = [a["action"] for a in con.execute("SELECT action FROM audit ORDER BY id")]
    con.close()
    # every agent call that changes something is audited, HMC's half of A7; a read that
    # answered is not (HMC#327)
    assert {"agent.fs.ensure", "agent.apply", "agent.pull"} <= set(verbs)
    assert "agent.status" not in verbs


def test_a_read_is_audited_only_when_it_fails(host):
    deployed(host)
    con = db.connect()
    before = con.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
    agent.forget()
    agent.call("mikolas", "status", "hmdemo")
    assert con.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == before
    with pytest.raises(agent.Error):
        agent.call("mikolas", "logs", "nosuchapp")
    rows = con.execute("SELECT action, result FROM audit WHERE id > ?", (before,)).fetchall()
    con.close()
    assert [tuple(r) for r in rows] == [("agent.logs", "denied")]


def test_update_that_does_not_start_is_rolled_back(host):
    deployed(host)
    op = ops.update("hmdemo", "noboot", "mikolas", no_token)
    r = state(op)
    assert r["state"] == "rolled_back" and "rolled back to good" in r["detail"]
    assert host.image() == GOOD
    assert host.alarms and "rolled back to good" in host.alarms[0]


def test_crash_loop_reads_running_but_is_rolled_back(host):
    # podman keeps a container that exits at start "running" and bumps its
    # restart count; only the count tells it apart from an image that is up.
    host.boots[NOBOOT] = "loop"
    deployed(host)
    op = ops.update("hmdemo", "noboot", "mikolas", no_token)
    assert state(op)["state"] == "rolled_back"
    assert host.image() == GOOD and host.loops > 1


def test_update_running_but_sick_alarms_and_does_not_roll_back(host):
    deployed(host)
    op = ops.update("hmdemo", "sick", "mikolas", no_token)
    r = state(op)
    assert r["state"] == "unhealthy" and "health 500 3 times" in r["detail"]
    assert host.image() == SICK
    assert not [q for q in host.reqs if q["verb"] == "rollback"]
    assert host.alarms and "unhealthy" in host.alarms[0]
    # the one-click rollback it offers
    op = ops.rollback("hmdemo", "mikolas")
    assert state(op)["state"] == "ok" and host.image() == GOOD


def test_rollback_that_does_not_start_either_is_failed(host):
    deployed(host)
    host.boots[GOOD] = False
    op = ops.update("hmdemo", "noboot", "mikolas", no_token)
    assert state(op)["state"] == "failed" and "did not start either" in state(op)["detail"]


def test_update_keeps_the_secret_without_sending_values(host):
    ops.deploy("hmdemo", {**MAN, "secrets": ["HMDEMO_SECRET"]}, {"HMDEMO_SECRET": "v4lue-x"}, "mikolas")
    host.reqs.clear()
    op = ops.update("hmdemo", "good", "mikolas", no_token)
    assert state(op)["state"] == "ok"
    apply = next(q for q in host.reqs if q["verb"] == "apply")
    assert apply["keep_secret"] is True and "secrets" not in apply
    con = db.connect()
    rows = " ".join(" ".join(map(str, r)) for r in con.execute("SELECT * FROM audit"))
    rows += " ".join(" ".join(map(str, r)) for r in con.execute("SELECT * FROM ops"))
    rows += " ".join(" ".join(map(str, r)) for r in con.execute("SELECT * FROM app_ops"))
    con.close()
    assert "v4lue-x" not in rows


def test_snapshot_failure_stops_the_update_before_anything_changes(host, monkeypatch):
    deployed(host)
    row = {"state": "enrolled", "upstream": "http://x/", "contract": json.dumps(
        {"admin": {"backup": "api/v1/admin/backup"}, "health": "health"})}
    monkeypatch.setattr(ops.registry, "get", lambda con, app: row)
    monkeypatch.setattr(ops.registry, "fetch_json", lambda *a, **k: (409, None))
    host.reqs.clear()
    op = ops.update("hmdemo", "v2", "mikolas", lambda sub: f"tok-{sub}")
    assert state(op)["state"] == "failed" and "409" in state(op)["detail"]
    assert not [q for q in host.reqs if q["verb"] in ("pull", "apply")]


def test_a_down_app_updates_without_a_snapshot_only_when_asked(host, monkeypatch):
    """hmtrip 2.42.0 could not start, so it could not answer admin.backup, so no Update could
    replace it (op 716). The operator's explicit choice lets it through; a refusal does not."""
    deployed(host)
    row = {"state": "enrolled", "upstream": "http://x/", "contract": json.dumps(
        {"admin": {"backup": "api/v1/admin/backup"}, "health": "health"})}
    monkeypatch.setattr(ops.registry, "get", lambda con, app: row)
    answer = [502]
    monkeypatch.setattr(ops.registry, "fetch_json", lambda *a, **k: (answer[0], None))
    host.reqs.clear()
    op = ops.update("hmdemo", "v2", "mikolas", lambda sub: f"tok-{sub}")
    assert state(op)["state"] == "failed" and not [q for q in host.reqs if q["verb"] == "apply"]
    op = ops.update("hmdemo", "good", "mikolas", lambda sub: f"tok-{sub}", unsaved=True)
    assert state(op)["state"] == "ok" and state(op)["snapshot"] is None
    assert "without one by choice" in state(op)["detail"]
    answer[0] = 409
    op = ops.update("hmdemo", "good", "mikolas", lambda sub: f"tok-{sub}", unsaved=True)
    assert state(op)["state"] == "failed" and "409" in state(op)["detail"]


def test_the_form_offers_no_snapshot_only_after_a_down_app_stopped_it():
    from app import pages
    form = pages._update("/_hmc/ops/hmdemo", "r/hmdemo:v0100", ["v0101"], "", False, down=True)
    assert 'name="unsaved"' in form and 'name="unsaved" value="1" checked' not in form
    assert 'name="unsaved"' not in pages._update("/_hmc/ops/hmdemo", "r/hmdemo:v0100", ["v0101"], "", False)


def test_snapshot_is_recorded_and_taken_as_hmc(host, monkeypatch):
    deployed(host)
    row = {"state": "enrolled", "upstream": "http://x/", "contract": json.dumps(
        {"admin": {"backup": "api/v1/admin/backup"}, "health": "health"})}
    seen = {}

    def fetch(url, token=None, **kw):
        seen.update(url=url, token=token, **kw)
        return 201, {"id": "snap-1"}
    monkeypatch.setattr(ops.registry, "get", lambda con, app: row)
    monkeypatch.setattr(ops.registry, "fetch_json", fetch)
    op = ops.update("hmdemo", "good", "mikolas", lambda sub: f"tok-{sub}")
    assert state(op)["snapshot"] == "snap-1" and state(op)["state"] == "ok"
    assert seen["url"] == "http://x/api/v1/admin/backup" and seen["token"] == "tok-hmc"
    assert seen["method"] == "POST" and seen["timeout"] == 300


def test_one_operation_per_app():
    ops._claim("hmdemo")
    try:
        with pytest.raises(ops.Busy):
            ops.run_in_thread("hmdemo", lambda: None)
    finally:
        ops._release("hmdemo")


# A pod somebody wrote by hand: HMC lists it and never operates it.
HAND = """# a comment the converter ignores
apiVersion: v1
kind: ConfigMap
metadata:
  name: hmdemo-config
data:
  TZ: Europe/Berlin
  HMDEMO_DB: /data/hmdemo.sqlite
  HMDEMO_CHATS: "-1:1"
---
apiVersion: v1
kind: Pod
metadata:
  name: hmdemo
  labels:
    app: hmdemo
    hm-stack: hmdemo
spec:
  restartPolicy: Always
  enableServiceLinks: false
  containers:
    - name: app
      image: localhost/hmdemo:v1000
      envFrom:
        - configMapRef: { name: hmdemo-config }
        - secretRef: { name: hmdemo-secret }
      securityContext:
        runAsUser: 10150
        runAsGroup: 10150
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities: { drop: ["ALL"] }
      ports:
        - { containerPort: 3000, hostPort: 3500 }
      livenessProbe:
        exec: { command: ["curl", "-fsS", "http://localhost:3000/health"] }
        initialDelaySeconds: 20
        periodSeconds: 30
      resources: { limits: { memory: "1Gi", cpu: "2000m" } }
      volumeMounts:
        - { name: data,    mountPath: /data }
        - { name: storage, mountPath: /storage }
        - { name: tmp,     mountPath: /tmp }
  volumes:
    - { name: data,    hostPath: { path: /data/hmdemo/data,    type: Directory } }
    - { name: storage, hostPath: { path: /data/hmdemo/storage, type: Directory } }
    - { name: tmp, emptyDir: { medium: Memory, sizeLimit: 512Mi } }
---
apiVersion: v1
kind: Secret
metadata:
    name: hmdemo-secret
type: Opaque
stringData:
    HMDEMO_SECRET: "REDACTED"
    HMDEMO_ADMIN_HASH: "REDACTED"
"""


def hand(host):
    kube = host.root / "cnfg/pods/kube/hmdemo.yaml"
    kube.parent.mkdir(parents=True, exist_ok=True)
    kube.write_text(HAND.replace("localhost/hmdemo:v1000", GOOD)
                    .replace("path: /data/hmdemo/", f"path: {host.root}/data/hmdemo/")
                    .replace('HMDEMO_SECRET: "REDACTED"', "HMDEMO_SECRET: plain-v4lue")
                    .replace('HMDEMO_ADMIN_HASH: "REDACTED"', "HMDEMO_ADMIN_HASH: h4sh-v4lue"))
    u = host.drv.unit_dir / "hmdemo.kube"
    u.parent.mkdir(parents=True, exist_ok=True)
    u.write_text(UNIT.format(kube=kube))
    for d in ("data", "storage"):
        (host.root / "data/hmdemo" / d).mkdir(parents=True, exist_ok=True)
    return kube


# --- the pages -----------------------------------------------------------

def wait_idle(app="hmdemo"):
    for _ in range(500):
        if not ops.busy(app):
            return
        time.sleep(0.01)
    raise AssertionError("operation did not finish")


def test_fold_says_agent_unreachable_and_nothing_else_breaks(admin, monkeypatch):
    def gone(req, timeout):
        raise agent.Unreachable("agent unreachable: No such file or directory")
    monkeypatch.setattr(agent, "transport", gone)
    r = admin.get("/_hmc/ops/hmdemo")
    assert r.status_code == 200 and "agent unreachable" in r.text
    assert admin.get("/_hmc/registry").status_code == 200


def test_ops_pages_are_admin_only(client):
    assert client.get("/_hmc/ops/hmdemo", follow_redirects=False).status_code in (302, 303, 307)
    assert client.get("/_hmc/ops/Bad..Name").status_code == 404


def test_deploy_update_through_the_pages(admin, host):
    r = admin.get("/_hmc/ops/hmdemo/status")
    assert "Deploy" in r.text
    r = admin.post("/_hmc/ops/hmdemo/deploy", data={"manifest": json.dumps(MAN), "secrets": ""},
                   follow_redirects=False)
    assert r.status_code == 303
    wait_idle()
    page = admin.get("/_hmc/ops/hmdemo/status").text
    assert '<th scope="row">Unit</th>' in page
    assert "noboot" in admin.get("/_hmc/ops/hmdemo/redeploy").text          # tags offered
    r = admin.post("/_hmc/ops/hmdemo/update", data={"tag": "noboot"}, follow_redirects=False)
    assert r.status_code == 303
    wait_idle()
    assert "rolled back" in admin.get("/_hmc/ops/hmdemo/status").text
    r = admin.post("/_hmc/ops/hmdemo/settings", data={"health_path": "/health", "deadline_s": "15"},
                   follow_redirects=False)
    assert r.status_code == 303
    assert admin.post("/_hmc/ops/hmdemo/settings", data={"health_path": "x", "deadline_s": "5"}).status_code == 400
    # empty: no HTTP check (resilio's GUI answers 401 on every path)
    r = admin.post("/_hmc/ops/hmdemo/settings", data={"health_path": "", "deadline_s": "15"},
                   follow_redirects=False)
    assert r.status_code == 303
    con = db.connect()
    try:
        assert ops.settings(con, "hmdemo")["health_path"] == ""
        assert ops.health_url(con, "hmdemo", {"ports": [{"container": 3000, "host": 3500}]}) is None
        ops.save_settings(con, "hmdemo", health_path="/health")
        assert ops.health_url(con, "hmdemo", {"ports": [{"container": 3000, "host": 3500}]}).endswith(":3500/health")
    finally:
        con.close()


def test_registry_links_an_app_that_is_not_installed(admin, host):
    # run by HMC, never registered: the operations page must still be linked
    assert "/_hmc/ops/hmdemo" not in admin.get("/_hmc/registry").text
    admin.post("/_hmc/ops/hmdemo/deploy", data={"manifest": json.dumps(MAN), "secrets": ""})
    wait_idle()
    page = admin.get("/_hmc/registry").text
    assert 'href="/_hmc/ops/hmdemo"' in page and "not installed" in page
    enroll()
    assert 'href="/_hmc/ops/hmdemo"' not in admin.get("/_hmc/registry").text


def test_a_hand_made_pod_is_shown_and_cannot_be_taken_over(admin, host):
    """An app is HMC's from its install or it runs standalone: there is no way in between."""
    kube = hand(host)
    before = kube.read_bytes()
    page = admin.get("/_hmc/ops/hmdemo/status").text
    assert "set up by hand" in page and "takeover" not in page and "Take over" not in page
    assert admin.get("/_hmc/ops/hmdemo/takeover").status_code == 404
    assert admin.post("/_hmc/ops/hmdemo/takeover", data={"sha256": "0" * 64}).status_code == 405
    assert admin.post("/_hmc/ops/hmdemo/adopt").status_code == 405
    for verb in ("read", "takeover", "release", "adopt"):
        assert verb not in A.VERBS
    assert kube.read_bytes() == before and A.owner(host.cfg, host.drv, "hmdemo") == "hand"


def test_hmc_is_a_reserved_handle():
    # contract §8: sub "hmc" is HMC itself, on admin.backup
    from app import accounts
    assert accounts.handle_problem("hmc")


# ------------------------------------------------------------ Part D: router, postgres
def enroll(base="/hmdemo"):
    con = db.connect()
    try:
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, "
                    "enrolled_at) VALUES ('hmdemo','hmdemo','http://192.168.15.10:3500',?,'{}',"
                    "'enrolled','{}',0)", (base,))
    finally:
        con.close()


@pytest.fixture
def traefik(host, monkeypatch):
    host.allow["middlewares"] = ["intranet", "hmc-edge"]
    monkeypatch.setattr(ops, "TRAEFIK_API", "http://traefik.test")
    monkeypatch.setattr(ops, "ROUTE_WAIT", 0)
    monkeypatch.setattr(ops.config, "ORIGIN", "https://hmc.example.org")
    t = {"status": "enabled"}
    monkeypatch.setattr(ops, "router_state", lambda app: t["status"])
    return t


def test_deploy_puts_the_router_and_waits_for_traefik(host, traefik):
    enroll()
    op = deployed(host)
    assert "router loaded" in state(op)["detail"]
    y = (host.root / "dyn/hmc-hmdemo.yml").read_text()
    assert "hmc-agent-hmdemo:" in y and "PathPrefix(`/hmdemo`)" in y and ":3500" in y
    assert '"intranet"' in y and '"hmc-edge"' in y   # HSTS, as on the hand routers


def test_deploy_pulls_before_it_applies(host, traefik):
    """kube play would otherwise pull inside systemd's start timeout (homesrv ai, op 55)."""
    enroll()
    deployed(host)
    verbs = [q["verb"] for q in host.reqs]
    assert "pull" in verbs and verbs.index("pull") < verbs.index("apply")


def test_a_seeded_deploy_moves_the_restore_in_before_it_applies(host, traefik):
    """docs/architecture.md: the data from the copy is in place before the first start."""
    enroll()
    src = host.root / "data/restore/hmc-hmdemo-1792487592/data"
    src.mkdir(parents=True)
    (src / "app.sqlite").write_text("restored")
    op = ops.deploy("hmdemo", MAN, {}, "mikolas", seed="hmc-hmdemo-1792487592")
    assert state(op)["state"] == "ok", state(op)["detail"]
    verbs = [q["verb"] for q in host.reqs]
    assert verbs.index("fs.ensure") < verbs.index("seed") < verbs.index("apply")
    assert (host.root / "data/hmdemo/data/app.sqlite").read_text() == "restored"


def test_a_router_traefik_does_not_load_fails_the_deploy(host, traefik):
    enroll()
    traefik["status"] = None
    op = ops.deploy("hmdemo", MAN, {}, "mikolas")
    assert state(op)["state"] == "failed" and "router" in state(op)["detail"]
    assert host.alarms


def test_no_router_for_an_app_not_enrolled_or_mounted_at_root(host, traefik):
    op = deployed(host)
    assert "not installed" in state(op)["detail"]
    assert not (host.root / "dyn/hmc-hmdemo.yml").exists()


def test_unroute_removes_only_the_agents_file(host, traefik):
    enroll()
    deployed(host)
    assert ops.unroute("hmdemo", "mikolas") == "router removed"
    assert not (host.root / "dyn/hmc-hmdemo.yml").exists()
    assert ops.unroute("hmdemo", "mikolas") == ""


def test_postgres_password_is_generated_and_never_recorded(host):
    host.allow["postgres_image"] = "docker.io/library/postgres"
    m = {**MAN, "secrets": ["PGPASSWORD"], "resources": {"postgres": {"version": "17"}}}
    op = ops.deploy("hmdemo", m, {}, "mikolas")
    assert state(op)["state"] == "ok", state(op)["detail"]
    pw = host.drv.secrets["hmdemo-secret"]["PGPASSWORD"]
    assert len(pw) >= 40
    con = db.connect()
    try:
        dump = "\n".join(str(tuple(r)) for t in ("ops", "app_ops")
                         for r in con.execute(f"SELECT * FROM {t}"))
    finally:
        con.close()
    assert pw not in dump
    assert (host.root / "data/hmdemo/postgres").is_dir()


# ------------------------------------------------------------ move to rootless (docs/architecture.md)
RMAN = {**MAN, "rootful": True}


def rootful_app(host):
    """hmdemo deployed rootful (it was on the allowlist), then taken off the list: the
    operator's step before the app can be moved."""
    op = ops.deploy("hmdemo", RMAN, {}, "mikolas")
    assert state(op)["state"] == "ok", state(op)["detail"]
    host.allow = {**A.DEFAULT_ALLOW, "rootful": []}


def kinds(app="hmdemo"):
    con = db.connect()
    try:
        return [(r["kind"], r["state"]) for r in con.execute("SELECT * FROM ops WHERE app=? ORDER BY id", (app,))]
    finally:
        con.close()


def cur_rootful(host):
    return A._read_json(A.state_dir(host.cfg, "hmdemo") / "current.json")["rootful"]


def held_rootful():
    con = db.connect()
    try:
        return ops.settings(con, "hmdemo")["manifest"]["rootful"]
    finally:
        con.close()


def test_move_ok_is_one_row_and_asks_for_the_snapshot_first(host):
    rootful_app(host)
    asked = []
    def issue(sub):
        asked.append(sub)
        return "tok"
    op = ops.move("hmdemo", "mikolas", issue)
    r = state(op)
    assert r["state"] == "ok" and "no snapshot" in r["detail"] and "rootless" in r["detail"]
    assert not cur_rootful(host) and held_rootful() is False
    assert [q["verb"] for q in host.reqs if q["verb"] in ("move", "unmove", "finalize")] == ["move"]
    assert kinds()[-1] == ("move", "ok")
    st = host.transport({"verb": "status", "app": "hmdemo"}, 1)["out"]
    assert st["moved"] and st["rootful"] is False
    con = db.connect()
    assert con.execute("SELECT 1 FROM audit WHERE action='agent.move' AND target='hmdemo'").fetchone()
    con.close()


def test_move_snapshots_before_the_agent_moves(host, monkeypatch):
    rootful_app(host)
    order = []
    monkeypatch.setattr(ops, "snapshot", lambda con, app, issue: (order.append("snapshot"), ("snap-1", "snapshot snap-1"))[1])
    op = ops.move("hmdemo", "mikolas", no_token)
    assert state(op)["snapshot"] == "snap-1" and state(op)["state"] == "ok"
    assert order == ["snapshot"]
    verbs = [q["verb"] for q in host.reqs]
    assert verbs.index("move") > 0 and state(op)["detail"].startswith("snapshot snap-1")


def test_move_snapshot_failure_changes_nothing(host, monkeypatch):
    rootful_app(host)
    def boom(con, app, issue):
        raise RuntimeError("admin.backup answered 500; nothing was changed")
    monkeypatch.setattr(ops, "snapshot", boom)
    op = ops.move("hmdemo", "mikolas", no_token)
    assert state(op)["state"] == "failed" and cur_rootful(host)
    assert not [q for q in host.reqs if q["verb"] == "move"]


def test_move_that_is_not_running_is_moved_back_and_reported(host):
    rootful_app(host)

    class DownRootless(dict):
        def get(self, img, default=False):
            return cur_rootful(host)            # up only while rootful
    host.boots = DownRootless()
    op = ops.move("hmdemo", "mikolas", no_token)
    r = state(op)
    assert r["state"] == "rolled_back" and "not running" in r["detail"] and "moved back" in r["detail"]
    assert cur_rootful(host) and held_rootful() is True
    assert [q["verb"] for q in host.reqs if q["verb"] == "unmove"] == ["unmove"]
    assert kinds()[-2:] == [("move", "rolled_back"), ("unmove", "ok")]
    assert host.alarms and "moved back" in host.alarms[0]
    st = host.transport({"verb": "status", "app": "hmdemo"}, 1)["out"]
    assert not st["moved"]


def test_move_that_is_running_but_unhealthy_is_moved_back_too(host, monkeypatch):
    rootful_app(host)
    monkeypatch.setattr(ops, "_status", lambda url: 200 if cur_rootful(host) else 500)
    op = ops.move("hmdemo", "mikolas", no_token)
    r = state(op)
    assert r["state"] == "rolled_back" and "health 500" in r["detail"]
    assert cur_rootful(host) and held_rootful() is True
    assert kinds()[-1] == ("unmove", "ok") and host.alarms


def test_move_back_failing_too_is_failed_and_alarmed(host, monkeypatch):
    rootful_app(host)
    monkeypatch.setattr(ops, "_status", lambda url: 200 if cur_rootful(host) else 500)
    host.drv.fail = set()
    real = host.drv.restart
    def restart(app, rootful):
        if rootful:
            raise host.drv.Failed("restart failed")
        return real(app, rootful)
    host.drv.restart = restart
    op = ops.move("hmdemo", "mikolas", no_token)
    assert state(op)["state"] == "failed" and "move back failed" in state(op)["detail"]
    assert kinds()[-1] == ("unmove", "failed") and "ALSO FAILED" in host.alarms[-1]


def test_move_refused_by_the_agent_changes_nothing(host):
    rootful_app(host)
    host.drv.subuid = False
    op = ops.move("hmdemo", "mikolas", no_token)
    r = state(op)
    assert r["state"] == "failed" and "subuid" in r["detail"] and "nothing was changed" in r["detail"]
    assert cur_rootful(host) and held_rootful() is True
    assert not [q for q in host.reqs if q["verb"] == "unmove"]


def test_move_never_unmoves_an_app_that_is_already_moved(host):
    rootful_app(host)
    assert state(ops.move("hmdemo", "mikolas", no_token))["state"] == "ok"
    host.reqs.clear()
    r = state(ops.move("hmdemo", "mikolas", no_token))
    assert r["state"] == "failed" and "nothing was changed" in r["detail"]
    assert not [q for q in host.reqs if q["verb"] in ("move", "unmove")]
    assert not cur_rootful(host)


def test_a_rootless_app_is_not_moved(host):
    deployed(host)                          # MAN is rootless
    r = state(ops.move("hmdemo", "mikolas", no_token))
    assert r["state"] == "failed" and "nothing was changed" in r["detail"]


def test_unmove_and_finalize_are_their_own_rows(host):
    rootful_app(host)
    ops.move("hmdemo", "mikolas", no_token)
    op = ops.unmove("hmdemo", "mikolas")
    r = state(op)
    assert r["state"] == "ok" and r["kind"] == "unmove" and "moved back" in r["detail"]
    assert cur_rootful(host) and held_rootful() is True
    # a second unmove has no copy to restore from
    assert state(ops.unmove("hmdemo", "mikolas"))["state"] == "failed"
    ops.move("hmdemo", "mikolas", no_token)
    op = ops.finalize("hmdemo", "mikolas")
    r = state(op)
    assert r["state"] == "ok" and r["kind"] == "finalize" and "deleted" in r["detail"]
    assert not host.transport({"verb": "status", "app": "hmdemo"}, 1)["out"]["moved"]
    r = state(ops.unmove("hmdemo", "mikolas"))
    assert r["state"] == "failed" and "no rootful copy" in r["detail"]
    assert not cur_rootful(host)
    con = db.connect()
    acts = {a["action"] for a in con.execute("SELECT action FROM audit")}
    con.close()
    assert {"agent.move", "agent.unmove", "agent.finalize"} <= acts


def test_finalize_without_a_copy_is_refused(host):
    rootful_app(host)
    r = state(ops.finalize("hmdemo", "mikolas"))
    assert r["state"] == "failed" and "no rootful copy" in r["detail"]



def test_held_rootful_follows_the_agent(host):
    """hmtrip: failed moves stored rootful true, Keep rootless left it, the agent ran it
    rootless, and every plan asked for a rootful app it refuses (2026-10-09)."""
    rootful_app(host)
    ops.move("hmdemo", "mikolas", no_token)
    con = db.connect()
    m = ops.settings(con, "hmdemo")["manifest"]
    ops.save_settings(con, "hmdemo", manifest={**m, "rootful": True})       # the drift
    con.close()
    assert state(ops.finalize("hmdemo", "mikolas"))["state"] == "ok"
    assert held_rootful() is False
    con = db.connect()
    ops.save_settings(con, "hmdemo", manifest={**m, "rootful": True})
    host.allow = {**host.allow, "rootful": []}       # off the allowlist, as hmtrip is
    ops.save_manifest(con, "hmdemo", {**m, "rootful": False}, "mikolas")
    con.close()
    assert held_rootful() is False

# ---- the page
def deployed_rootful_through_page(admin, host):
    rootful_app(host)
    return admin.get("/_hmc/ops/hmdemo/redeploy").text


def test_page_shows_steps_and_enables_the_button_when_nothing_refuses(admin, host):
    page = deployed_rootful_through_page(admin, host)
    assert "Move to rootless</h" in page
    assert "Refused" not in page
    assert re.search(r'<button class="btn-primary" type="submit">Move to rootless</button>', page)
    assert "Keep rootless" not in page
    assert not [q for q in host.reqs if q["verb"] == "move" and not q.get("dry_run")]   # a dry run only


def test_page_lists_the_refusals_and_disables_the_button(admin, host):
    rootful_app(host)
    host.drv.subuid = host.drv.linger = False
    page = admin.get("/_hmc/ops/hmdemo/redeploy").text
    assert "Refused" in page and "subuid" in page and "linger" in page
    assert re.search(r'<button class="btn-primary" type="submit" disabled>Move to rootless</button>', page)


def test_page_offers_no_move_for_a_rootless_app(admin, host):
    deployed(host)
    assert "Move to rootless" not in admin.get("/_hmc/ops/hmdemo/redeploy").text


def test_page_offers_no_move_for_an_app_named_on_the_rootful_list(admin, host):
    assert state(ops.deploy("hmdemo", RMAN, {}, "mikolas"))["state"] == "ok"     # allow keeps hmdemo
    assert '<th scope="row">Unit</th>' in admin.get("/_hmc/ops/hmdemo/status").text
    assert "Move to rootless" not in admin.get("/_hmc/ops/hmdemo/redeploy").text


def test_page_move_route_moves_and_a_moved_app_shows_keep_and_move_back(admin, host):
    rootful_app(host)
    r = admin.post("/_hmc/ops/hmdemo/move", follow_redirects=False)
    assert r.status_code == 303
    wait_idle()
    assert not cur_rootful(host)
    page = admin.get("/_hmc/ops/hmdemo/redeploy").text
    assert "Keep rootless" in page and "Move back" in page and "Move to rootless" not in page
    page = admin.get("/_hmc/ops/hmdemo/status").text
    assert ">move<" in page and "ok" in page
    r = admin.post("/_hmc/ops/hmdemo/unmove", follow_redirects=False)
    assert r.status_code == 303
    wait_idle()
    assert cur_rootful(host)
    assert "Keep rootless" not in admin.get("/_hmc/ops/hmdemo/redeploy").text
    admin.post("/_hmc/ops/hmdemo/move")
    wait_idle()
    assert admin.post("/_hmc/ops/hmdemo/finalize", follow_redirects=False).status_code == 303
    wait_idle()
    page = admin.get("/_hmc/ops/hmdemo/redeploy").text
    assert "Keep rootless" not in page and "Move back" not in page
    assert [k for k, _ in kinds()][1:] == ["move", "unmove", "move", "finalize"]


def test_busy_refuses_a_move_and_hides_its_button(admin, host):
    rootful_app(host)
    ops._claim("hmdemo")
    try:
        assert "An operation is running" in admin.get("/_hmc/ops/hmdemo/status").text
        r = admin.post("/_hmc/ops/hmdemo/move")
        assert r.status_code == 400 and "another operation" in r.text
        assert not [q for q in host.reqs if q["verb"] == "move" and not q.get("dry_run")]
    finally:
        ops._release("hmdemo")


def test_move_routes_are_admin_only(client, admin, host):
    rootful_app(host)
    admin.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    admin.cookies.clear()
    from conftest import login
    login(admin, "marta", "maple river onyx tulip")
    host.reqs.clear()
    for path in ("move", "unmove", "finalize"):
        assert admin.post(f"/_hmc/ops/hmdemo/{path}").status_code == 404, path
    admin.cookies.clear()
    for path in ("move", "unmove", "finalize"):
        assert admin.post(f"/_hmc/ops/hmdemo/{path}", follow_redirects=False).status_code in (302, 303, 307)
    assert not [q for q in host.reqs if q["verb"] in ("move", "unmove", "finalize")]
    assert cur_rootful(host)


def test_move_routes_refuse_a_cross_origin_post(admin, host):
    rootful_app(host)
    r = admin.post("/_hmc/ops/hmdemo/move", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert cur_rootful(host)


def test_page_asks_the_agent_nothing_while_an_operation_runs(admin, monkeypatch):
    seen = []

    def record(req, timeout):
        seen.append(req["verb"])
        raise AssertionError("the page called the agent during an operation")
    monkeypatch.setattr(agent, "transport", record)
    monkeypatch.setattr(ops, "_busy", {"hmdemo"})
    r = admin.get("/_hmc/ops/hmdemo/status")
    assert r.status_code == 200 and seen == []
    assert "An operation is running" in r.text and "agent unreachable" not in r.text


def test_another_apps_operation_does_not_hold_this_page(admin, monkeypatch):
    """The agent serves each app in its own thread (2026-10-19): only this app's operation waits."""
    seen = []

    def record(req, timeout):
        seen.append(req["verb"])
        return {"ok": True, "out": {"owner": "absent"}}
    monkeypatch.setattr(agent, "transport", record)
    monkeypatch.setattr(ops, "_busy", {"other"})
    r = admin.get("/_hmc/ops/hmdemo")
    assert r.status_code == 200 and "status" in seen and "An operation is running" not in r.text


def _enrolled_hmdemo(doc):
    con = db.connect()
    try:
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES ('hmdemo','hmdemo','http://127.0.0.1:3500','/hmdemo',?,'enrolled','{}',0)",
                    (json.dumps(doc),))
    finally:
        con.close()


def test_update_rechecks_the_contract(host, monkeypatch):
    # hmedia 6.05.0 declared ai.purposes; HMC kept the document from enroll (R-54)
    from app import registry
    deployed(host)
    _enrolled_hmdemo({"contract": "1.2", "managed_by": registry.GOVERNOR})
    new = {"contract": "1.6", "managed_by": registry.GOVERNOR, "ai": {"purposes": ["ocr"]}}
    monkeypatch.setattr(registry, "gate", lambda app, up: (True, {"contract": new}))
    host.boots["localhost/hmdemo:v2"], host.health["localhost/hmdemo:v2"] = True, 200
    op = ops.update("hmdemo", "v2", "mikolas", no_token)
    assert state(op)["state"] == "ok"
    con = db.connect()
    try:
        row = registry.get(con, "hmdemo")
        assert json.loads(row["contract"])["ai"]["purposes"] == ["ocr"] and row["state"] == "enrolled"
    finally:
        con.close()


def test_update_whose_gate_fails_says_so(host, monkeypatch):
    from app import registry
    deployed(host)
    _enrolled_hmdemo({"contract": "1.2", "managed_by": registry.GOVERNOR})
    monkeypatch.setattr(registry, "gate", lambda app, up: (False, {"error": "no /hm-app.json"}))
    host.boots["localhost/hmdemo:v2"], host.health["localhost/hmdemo:v2"] = True, 200
    op = ops.update("hmdemo", "v2", "mikolas", no_token)
    r = state(op)
    assert r["state"] == "ok" and "app set to pending: no /hm-app.json" in r["detail"]
    assert any("contract gate failed" in a for a in host.alarms)


def test_an_op_left_running_by_a_killed_process_is_closed_at_start(host):
    """HMC#259: an OOM kill mid-update left op 219 `running` for ever; the claim
    is in memory and went with the process, the row did not."""
    con = db.connect()
    con.execute("INSERT INTO ops(app, kind, who, state, started) VALUES('hmfoto','update','t','running',1)")
    con.execute("INSERT INTO ops(app, kind, who, state, started, finished) VALUES('hmfoto','update','t','ok',1,2)")
    con.commit()
    assert ops.sweep_interrupted() == 1
    rows = con.execute("SELECT state, detail FROM ops ORDER BY id").fetchall()
    assert [r["state"] for r in rows][-2:] == ["failed", "ok"]
    assert rows[-2]["detail"].startswith("interrupted")
    assert ops.sweep_interrupted() == 0
    con.close()


def test_deploy_publish_retire_as_json(admin, host, monkeypatch):
    """HMC#554: the Apps page's Deploy, Publish and Retire for a native app: 202, then the work
    runs as from the page; a bad body is 400 and a member gets 404."""
    from app import edge
    from conftest import ADMIN, ADMIN_PW
    from test_person_api import H, _bearer
    tok = _bearer(admin, ADMIN, ADMIN_PW)
    api = "/_hmc/api/ops/apps/hmdemo/"
    assert admin.post(api + "deploy", headers=H(tok), json={"manifest": "x"}).status_code == 400
    r = admin.post(api + "deploy", headers=H(tok), json={"manifest": MAN, "secrets": {}})
    assert r.status_code == 202, r.text
    wait_idle()
    assert "noboot" in admin.get(api, headers=H(tok)).text
    seen = []
    monkeypatch.setattr(edge, "publish", lambda app, host, who: seen.append(("publish", app, host, who)))
    monkeypatch.setattr(edge, "retire", lambda app, who: seen.append(("retire", app, who)))
    assert admin.post(api + "publish", headers=H(tok), json={"host": "not a host"}).status_code == 400
    assert admin.post(api + "publish", headers=H(tok), json={"host": "Demo.Example.org"}).status_code == 202
    wait_idle()
    assert admin.post(api + "retire", headers=H(tok)).status_code == 202
    wait_idle()
    assert seen == [("publish", "hmdemo", "demo.example.org", ADMIN), ("retire", "hmdemo", ADMIN)]
    assert admin.post(api + "retire").status_code == 401


def test_update_applies_a_persons_folders_before_the_agent_and_stops_when_they_are_refused(host, monkeypatch):
    """An app with a folder list (app/mounts.py): the sources are written once the agent's plan
    accepted the manifest and before apply, and a refused list changes nothing."""
    from app import mounts
    deployed(host)
    host.boots["localhost/hmdemo:v2"], host.health["localhost/hmdemo:v2"] = True, 200
    seen = []
    monkeypatch.setattr(mounts, "applied", lambda who, app, m: (m, ["# sources"]))
    monkeypatch.setattr(mounts, "plan", lambda who, app, m: seen.append("plan"))
    monkeypatch.setattr(mounts, "write", lambda who, app, lines: seen.append(("write", lines)))
    assert state(ops.update("hmdemo", "v2", "mikolas", no_token))["state"] == "ok"
    assert seen == ["plan", ("write", ["# sources"])]

    def refuse(who, app, m):
        raise mounts.Error("/etc: system folders are never offered")
    monkeypatch.setattr(mounts, "applied", refuse)
    host.boots["localhost/hmdemo:v3"], host.health["localhost/hmdemo:v3"] = True, 200
    r = state(ops.update("hmdemo", "v3", "mikolas", no_token))
    assert r["state"] == "failed" and "folders: /etc" in r["detail"] and "nothing applied" in r["detail"]
    assert host.image() == "localhost/hmdemo:v2"
