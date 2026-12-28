"""hmc-agent move, unmove, finalize (docs/architecture.md), against the fake driver."""
import json
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from driver.fake import FakeDriver  # noqa: E402

TOKEN = "t" * 40
ALLOW = {"registries": ["localhost/", "ghcr.io/"], "rootful": [],
         "host_network": [], "middlewares": [], "postgres_image": "docker.io/library/postgres",
         "cloudflared_image": "docker.io/cloudflare/cloudflared:2026.9.0"}
# What the app was deployed under: the allowlist that let it be rootful. A move is asked of
# the allowlist as it is now, where the app is no longer named.
DEPLOY_ALLOW = {**ALLOW, "rootful": ["hmdemo"], "host_network": ["hmdemo"]}


@pytest.fixture
def env(tmp_path):
    cfg = {**A.DEFAULT_CONFIG, "root": str(tmp_path), "traefik_dir": str(tmp_path / "dyn")}
    (tmp_path / "dyn").mkdir()
    drv = FakeDriver(tmp_path / "units")

    def call(verb, allow=ALLOW, **req):
        return A.handle(cfg, allow, drv, {"verb": verb, **req})
    return cfg, drv, call, tmp_path


def man(**kw):
    return {"image": "localhost/hmdemo:v1000", "ports": [{"container": 3000, "host": 3500}],
            "volumes": [{"name": "data", "mount": "/data"}], "run_as": 1000,
            "rootful": True, **kw}


def deploy(env, sent=None, **kw):
    """hmdemo as an hmc-managed rootful app, as an apply left it."""
    _, drv, call, _ = env
    assert call("fs.ensure", DEPLOY_ALLOW, app="hmdemo", manifest=man(**kw))["ok"]
    r = call("apply", DEPLOY_ALLOW, app="hmdemo", manifest=man(**kw), secrets=sent,
             tunnel_token=TOKEN if "tunnel" in kw.get("resources", {}) else None)
    assert r["ok"], r
    drv.calls.clear()


def move(env, allow=ALLOW):
    return env[2]("move", allow, app="hmdemo")


def mutated(drv):
    return [c for c in drv.calls if c[0] in ("remove_unit", "chown", "copy_image", "install_unit",
                                             "restart", "copy_secret")]


# ------------------------------------------------------------ step 1: the refusals
def set_port_start(drv):
    drv.port_start = 3500               # the host port 3500 is not above it


def no_subuid(drv):
    drv.subuid = False


def no_linger(drv):
    drv.linger = False


def small_disk(drv):
    drv.sizes["localhost/hmdemo:v1000"] = 500
    drv.free_bytes = 999                # 2 x 500 = 1000


@pytest.mark.parametrize("break_it, why", [
    (set_port_start, "host port 3500"),
    (no_subuid, "subuid"),
    (no_linger, "linger"),
    (small_disk, "free disk"),
])
def test_move_refuses_each_host_fact(env, break_it, why):
    cfg, drv, _, _ = env
    deploy(env)
    break_it(drv)
    r = move(env)
    assert not r["ok"] and why in r["error"]
    assert not mutated(drv)
    assert not (A.state_dir(cfg, "hmdemo") / "rootful").exists()
    assert json.loads((A.state_dir(cfg, "hmdemo") / "current.json").read_text())["rootful"]


def test_move_disk_check_is_two_times_the_image_size(env):
    _, drv, _, _ = env
    deploy(env)
    drv.sizes["localhost/hmdemo:v1000"] = 500
    drv.free_bytes = 1000
    assert move(env)["ok"]


def test_move_counts_the_resource_images_in_the_disk_check(env):
    _, drv, _, _ = env
    deploy(env, resources={"postgres": {"version": "17"}}, secrets=["PGPASSWORD"],
           sent={"PGPASSWORD": "x"})
    drv.sizes["localhost/hmdemo:v1000"] = 500
    drv.sizes["docker.io/library/postgres:17"] = 500
    drv.free_bytes = 1999
    assert "free disk" in move(env)["error"]


def test_move_refuses_host_network(env):
    _, drv, _, _ = env
    deploy(env, network="host")
    r = move(env)
    assert not r["ok"] and "network host" in r["error"]
    assert not mutated(drv)


def test_move_names_every_refusal_at_once(env):
    _, drv, _, _ = env
    deploy(env)
    drv.subuid = drv.linger = False
    r = move(env)
    assert "subuid" in r["error"] and "linger" in r["error"]


def test_move_only_an_hmc_app_that_is_rootful(env):
    _, drv, call, root = env
    assert "not deployed" in move(env)["error"]
    assert not call("move", ALLOW, app="nope")["ok"]
    deploy(env, rootful=False)
    assert "already rootless" in move(env)["error"]
    assert not mutated(drv)


def test_move_refuses_a_hand_app(env):
    _, drv, call, root = env
    kube = root / "cnfg/pods/kube/hmdemo.yaml"
    kube.parent.mkdir(parents=True)
    kube.write_text("hand\n")
    r = move(env)
    assert not r["ok"] and "hand-managed" in r["error"]
    assert not mutated(drv)


def test_move_refuses_an_app_named_on_the_rootful_list(env):
    _, drv, _, _ = env
    deploy(env)
    r = move(env, {**ALLOW, "rootful": ["hmdemo"]})
    assert not r["ok"] and "stays rootful" in r["error"]
    assert not mutated(drv)


def test_a_wildcard_does_not_exempt_an_app_from_move(env):
    # "*" lets any app be rootful; only a name keeps one there
    _, drv, _, _ = env
    deploy(env)
    assert move(env, {**ALLOW, "rootful": ["*"]})["ok"]
    assert ("remove_unit", "hmdemo", True) in drv.calls


def test_a_failed_image_copy_costs_no_downtime(env):
    cfg, drv, _, _ = env
    deploy(env)
    drv.fail = {"copy_image"}
    r = move(env)
    assert not r["ok"] and "copy_image" in r["error"]
    assert ("remove_unit", "hmdemo", True) not in drv.calls
    assert not (A.state_dir(cfg, "hmdemo") / "rootful").exists()


# ------------------------------------------------------------ the move itself
def test_move_copies_images_chowns_and_starts_rootless(env):
    cfg, drv, _, root = env
    deploy(env, resources={"postgres": {"version": "17"}, "tunnel": {}},
           secrets=["PGPASSWORD"], sent={"PGPASSWORD": "x"})
    kube_before = A.kube_path(cfg, "hmdemo").read_bytes()
    r = A.handle(cfg, ALLOW, drv, {"verb": "move", "app": "hmdemo"})
    assert r["ok"], r
    copied = [c[1] for c in drv.calls if c[0] == "copy_image"]
    assert copied == ["localhost/hmdemo:v1000", "docker.io/library/postgres:17",
                      ALLOW["cloudflared_image"]]
    # the app's volume and the postgres dir, only what uid n owns, to the mapped uid
    assert [c for c in drv.calls if c[0] == "chown"] == [
        ("chown", str(root / "data/hmdemo/data"), 1000, 51000),
        ("chown", str(root / "data/hmdemo/postgres"), 999, 50999)]
    assert [c[1:] for c in drv.calls if c[0] == "copy_secret"] == [
        ("hmdemo", "hmdemo-secret"), ("hmdemo", "hmdemo-tunnel")]
    names = [c[0] for c in drv.calls]
    assert names.index("remove_unit") < names.index("chown") < names.index("install_unit")
    assert drv.calls[-1] == ("restart", "hmdemo", False)
    assert ("install_unit", "hmdemo", False) in drv.calls
    assert not A.kube_path(cfg, "hmdemo").exists()
    assert A.kube_path(cfg, "hmdemo", False).exists()
    assert "Yaml=" + str(A.kube_path(cfg, "hmdemo", False)) in (drv.unit_dir / "hmdemo.kube").read_text()
    cur = json.loads((A.state_dir(cfg, "hmdemo") / "current.json").read_text())
    assert cur["rootful"] is False
    assert A.owner(cfg, drv, "hmdemo") == "hmc"
    rd = A.state_dir(cfg, "hmdemo") / "rootful"
    assert (rd / "kube.yaml").read_bytes() == kube_before
    for f in ("kube.yaml", "unit.kube", "meta.json"):
        assert (rd / f).stat().st_mode & 0o777 == 0o600
    meta = json.loads((rd / "meta.json").read_text())
    assert meta["mapping"][0] == {"path": str(root / "data/hmdemo/data"), "from": 1000, "to": 51000}
    assert meta["images"] == copied and meta["secrets"] == ["hmdemo-secret", "hmdemo-tunnel"]


def test_move_writes_meta_json_last(env, monkeypatch):
    cfg, drv, _, _ = env
    deploy(env)
    written = []
    real = A._write
    monkeypatch.setattr(A, "_write", lambda path, *a, **k: (written.append(Path(path).name),
                                                           real(path, *a, **k))[1])
    assert move(env)["ok"]
    rd = [n for n in written if n in ("kube.yaml", "unit.kube", "meta.json")]
    assert rd == ["kube.yaml", "unit.kube", "meta.json"]
    # and before the unit stops: a copy that exists is a complete one
    assert written.index("meta.json") < written.index("hmdemo.yaml")


def test_a_failure_after_the_stop_leaves_the_copy_to_unmove_from(env):
    cfg, drv, _, root = env
    deploy(env)
    drv.fail = {"chown"}
    r = move(env)
    assert not r["ok"] and "chown" in r["error"]
    rd = A.state_dir(cfg, "hmdemo") / "rootful"
    assert (rd / "meta.json").exists()
    assert "rootful copy already" in move(env)["error"]
    assert "not running rootless" in env[2]("finalize", app="hmdemo")["error"]
    drv.fail = set()
    assert env[2]("unmove", app="hmdemo")["ok"]
    assert A.kube_path(cfg, "hmdemo").exists() and not rd.exists()


def test_apply_still_refuses_a_rootful_flip(env):
    cfg, drv, call, _ = env
    deploy(env)
    assert move(env)["ok"]
    r = call("apply", DEPLOY_ALLOW, app="hmdemo", manifest=man())
    assert not r["ok"] and "rootful cannot change" in r["error"]
    r = call("apply", ALLOW, app="hmdemo", manifest=man(rootful=False))
    assert r["ok"], r                   # a rootless apply of the moved app is an ordinary one


def test_rollback_and_release_do_not_revive_the_rootful_app(env):
    cfg, drv, call, _ = env
    deploy(env)
    call("apply", DEPLOY_ALLOW, app="hmdemo", manifest=man(image="localhost/hmdemo:v1001"))
    assert move(env)["ok"]
    r = call("rollback", ALLOW, app="hmdemo")
    assert not r["ok"] and "no previous" in r["error"]
    assert "was moved" in call("remove", app="hmdemo", confirm="hmdemo")["error"]


# ------------------------------------------------------------ unmove and finalize
def tree(cfg, root):
    out = {}
    for p in (root / "cnfg").rglob("*"):
        if p.is_file() and "hmc-agent" not in p.parts:
            out[str(p.relative_to(root))] = (p.read_bytes(), p.stat().st_mode & 0o777)
    return out


def test_unmove_restores_the_rootful_files_and_the_ownership_map(env):
    cfg, drv, call, root = env
    deploy(env, secrets=["S"], sent={"S": "v"})
    cur_bytes = (A.state_dir(cfg, "hmdemo") / "current.json").read_bytes()
    unit_before = (drv.unit_dir / "hmdemo.kube").read_bytes()
    before = tree(cfg, root)
    assert move(env)["ok"]
    assert tree(cfg, root) != before
    drv.calls.clear()
    r = call("unmove", app="hmdemo")
    assert r["ok"], r
    assert tree(cfg, root) == before                       # byte for byte, mode included
    assert (drv.unit_dir / "hmdemo.kube").read_bytes() == unit_before
    assert (A.state_dir(cfg, "hmdemo") / "current.json").read_bytes() == cur_bytes
    assert [c for c in drv.calls if c[0] == "chown"] == [
        ("chown", str(root / "data/hmdemo/data"), 51000, 1000)]
    assert ("remove_unit", "hmdemo", False) in drv.calls
    assert ("remove_secret", "hmdemo", "hmdemo-secret") in drv.calls
    assert drv.calls[-1] == ("restart", "hmdemo", True)
    assert not (A.state_dir(cfg, "hmdemo") / "rootful").exists()
    assert not A.kube_path(cfg, "hmdemo", False).exists()
    assert move(env)["ok"]                                  # and it can move again


def test_unmove_needs_a_rootful_copy(env):
    cfg, drv, call, _ = env
    deploy(env)
    r = call("unmove", app="hmdemo")
    assert not r["ok"] and "no rootful copy" in r["error"]
    assert not mutated(drv)


def test_unmove_refuses_a_copy_without_meta(env):
    cfg, drv, call, _ = env
    deploy(env)
    assert move(env)["ok"]
    (A.state_dir(cfg, "hmdemo") / "rootful/meta.json").unlink()
    assert "no rootful copy" in call("unmove", app="hmdemo")["error"]


def test_finalize_drops_the_copy_and_unmove_is_refused_after(env):
    cfg, drv, call, _ = env
    deploy(env, secrets=["S"], sent={"S": "v"})
    assert move(env)["ok"]
    drv.calls.clear()
    r = call("finalize", app="hmdemo")
    assert r["ok"], r
    assert not (A.state_dir(cfg, "hmdemo") / "rootful").exists()
    assert ("remove_image", "localhost/hmdemo:v1000", True) in drv.calls
    assert ("remove_secret", "hmdemo", "hmdemo-secret") in drv.calls
    r = call("unmove", app="hmdemo")
    assert not r["ok"] and "no rootful copy" in r["error"]
    assert "no rootful copy" in call("finalize", app="hmdemo")["error"]
    assert A.kube_path(cfg, "hmdemo", False).exists()      # the rootless app is untouched
    assert json.loads((A.state_dir(cfg, "hmdemo") / "current.json").read_text())["rootful"] is False


def test_the_new_verbs_are_audited_like_the_others(env, capsys):
    cfg, drv, call, _ = env
    deploy(env)
    move(env)
    call("unmove", app="hmdemo")
    call("finalize", app="hmdemo")
    err = capsys.readouterr().err
    for v in ("move", "unmove", "finalize"):
        assert f"verb={v} app=hmdemo args=" in err
    assert "refused: hmdemo has no rootful copy" in err


# ------------------------------------------------------------ dry_run and status (Part C)
def dry(env, allow=ALLOW):
    return env[2]("move", allow, app="hmdemo", dry_run=True)


def test_dry_run_lists_the_steps_and_changes_nothing(env):
    cfg, drv, _, _ = env
    deploy(env)
    r = dry(env)
    assert r["ok"] and r["out"]["dry_run"] and r["out"]["refusals"] == []
    assert len(r["out"]["steps"]) >= 4
    assert not mutated(drv)
    assert not (A.state_dir(cfg, "hmdemo") / "rootful").exists()


def test_dry_run_names_every_soft_refusal(env):
    _, drv, _, _ = env
    deploy(env)
    drv.subuid = drv.linger = False
    set_port_start(drv)
    out = dry(env)["out"]
    assert len(out["refusals"]) == 3
    assert any("subuid" in x for x in out["refusals"]) and any("host port 3500" in x for x in out["refusals"])
    assert not mutated(drv)


def test_dry_run_reports_a_hard_stop_as_a_refusal(env):
    _, drv, _, _ = env
    assert "not deployed" in dry(env)["out"]["refusals"][0]
    deploy(env, rootful=False)
    assert "already rootless" in dry(env)["out"]["refusals"][0]
    assert not mutated(drv)


def test_dry_run_refuses_an_app_named_on_the_rootful_list(env):
    deploy(env)
    out = dry(env, DEPLOY_ALLOW)["out"]
    assert "rootful list" in out["refusals"][0] and out["pinned"]
    assert not dry(env)["out"]["pinned"]


def test_dry_run_must_be_a_bool(env):
    deploy(env)
    assert not env[2]("move", ALLOW, app="hmdemo", dry_run="yes")["ok"]


def test_status_reports_rootful_and_moved(env):
    _, _, call, _ = env
    deploy(env)
    s = call("status", app="hmdemo")["out"]
    assert s["rootful"] is True and s["moved"] is False
    assert move(env)["ok"]
    s = call("status", app="hmdemo")["out"]
    assert s["rootful"] is False and s["moved"] is True
    assert call("finalize", app="hmdemo")["ok"]
    assert call("status", app="hmdemo")["out"]["moved"] is False


# ------------------------------------------- no run_as: every owner found is the app's
def test_move_without_run_as_maps_every_owner_uid(env):
    """An image that starts as root and drops to its own uid (LSIO PUID, forgejo
    USER_UID) has no run_as; mapping uid 0 alone left resilio's 10110 files unmapped."""
    cfg, drv, call, root = env
    deploy(env, run_as=None)
    data = str(root / "data/hmdemo/data")
    drv.owners_of[data] = {(10130, 10130), (0, 0)}
    assert call("move", app="hmdemo")["ok"]
    assert [c for c in drv.calls if c[0] == "chown"] == [
        ("chown", data, 0, 50000), ("chown", data, 10130, 60130)]
    drv.calls.clear()
    assert call("unmove", app="hmdemo")["ok"]
    assert [c for c in drv.calls if c[0] == "chown"] == [
        ("chown", data, 60130, 10130), ("chown", data, 50000, 0)]


def test_move_without_run_as_refuses_mixed_uid_gid(env):
    _, drv, call, root = env
    deploy(env, run_as=None)
    drv.owners_of[str(root / "data/hmdemo/data")] = {(10130, 10130), (10130, 0)}
    r = call("move", app="hmdemo", dry_run=True)
    assert any("10130:0" in w for w in r["out"]["refusals"]), r
    r = call("move", app="hmdemo")
    assert not r["ok"] and "differ" in r["error"]
    assert mutated(drv) == []


def test_move_refuses_files_already_owned_by_a_rootless_uid(env):
    _, drv, call, root = env
    deploy(env, run_as=None)
    drv.owners_of[str(root / "data/hmdemo/data")] = {(0, 0), (50000, 50000)}
    r = call("move", app="hmdemo")
    assert not r["ok"] and "rootless uid" in r["error"]
    assert mutated(drv) == []


# ------------------------------------- what a rootless pod cannot read is refused first
def test_move_refuses_a_named_acl(env):
    """tvblock: data owned 10002, read by its uid through an ACL; a named entry keeps a
    rootful host uid, so the move ran, the app hit Permission denied, and it rolled back."""
    _, drv, call, root = env
    deploy(env)
    data = str(root / "data/hmdemo/data")
    drv.acls_of[data] = [data + "/config.json"]
    r = call("move", app="hmdemo", dry_run=True)
    assert any("named ACL" in w for w in r["out"]["refusals"]), r
    r = call("move", app="hmdemo")
    assert not r["ok"] and "setfacl" in r["error"]
    assert mutated(drv) == []


def test_move_with_run_as_refuses_a_foreign_owner_and_keeps_root(env):
    _, drv, call, root = env
    deploy(env)
    run_as = man()["run_as"]
    data = str(root / "data/hmdemo/data")
    drv.owners_of[data] = {(run_as, run_as), (10002, 10002)}
    r = call("move", app="hmdemo")
    assert not r["ok"] and "10002:10002" in r["error"]
    assert mutated(drv) == []
    drv.owners_of[data] = {(run_as, run_as), (0, 0)}
    assert call("move", app="hmdemo")["ok"]
    assert [c for c in drv.calls if c[0] == "chown"][0][2] == run_as


def test_move_refuses_a_parent_the_rootless_user_cannot_search(env):
    """hmtree: /data/hmtree 0750 owned by its rootful uid; rootless podman could not
    reach the volume and the move rolled back after the app had stopped."""
    _, drv, call, root = env
    deploy(env)
    parent = root / "data/hmdemo"
    parent.chmod(0o750)
    try:
        r = call("move", app="hmdemo", dry_run=True)
        assert any("not searchable" in w and str(parent) in w for w in r["out"]["refusals"]), r
        r = call("move", app="hmdemo")
        assert not r["ok"] and "o+x" in r["error"]
        assert mutated(drv) == []
    finally:
        parent.chmod(0o755)
    assert call("move", app="hmdemo")["ok"]


def test_fs_ensure_makes_the_app_dir_searchable_not_listable(env):
    _, _, _, root = env
    deploy(env)
    assert (root / "data/hmdemo").stat().st_mode & 0o777 == 0o751
