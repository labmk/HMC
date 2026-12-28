"""hmc-agent space.report / space.clean (HMC#338): the classification of what is safe to
delete, dry_run, and podman's refusal. Runs against the fake driver and a temporary <root>."""
import json
import sys
import time
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from driver.fake import FakeDriver  # noqa: E402

DAY = 86400
NOW = time.time()
ALL = ["dangling", "old_images", "journal"]


def img(id_, tags=(), age_days=30, size=10 ** 8, in_use=False):
    return {"id": id_, "tags": list(tags), "created": int(NOW - age_days * DAY), "size": size,
            "in_use": in_use}


@pytest.fixture
def env(tmp_path):
    cfg = {**A.DEFAULT_CONFIG, "root": str(tmp_path), "space_mounts": []}
    drv = FakeDriver(tmp_path / "units")

    def call(verb, **req):
        return A.handle(cfg, {}, drv, {"verb": verb, **req})
    return cfg, drv, call, tmp_path


def clean(call, classes=ALL, **kw):
    r = call("space.clean", classes=classes, **kw)
    assert r["ok"], r
    return r["out"]["classes"]


def rmis(drv):
    return [c[1] for c in drv.calls if c[0] == "rmi"]


# ------------------------------------------------------------ classification
def test_dangling_is_untagged_and_unused():
    imgs = [img("d1"), img("d2", in_use=True), img("t1", ["localhost/a:v1"], age_days=1)]
    got = A.space_classify(imgs, 14, 2, set(), NOW)
    assert [i["id"] for i in got["dangling"]] == ["d1"]
    assert got["old_images"] == []


def test_an_image_a_container_uses_is_never_a_candidate():
    imgs = [img(f"i{n}", [f"localhost/a:v{n}"], age_days=100 + n, in_use=n == 5) for n in range(6)]
    got = A.space_classify(imgs, 14, 1, set(), NOW)
    assert "i5" not in [i["id"] for i in got["old_images"]]
    assert len(got["old_images"]) == 4          # i0 is the newest and kept; i5 is in use


def test_newest_keep_tags_of_each_repository_are_kept():
    imgs = [img(f"a{n}", [f"localhost/a:v{n}"], age_days=30 + n) for n in range(5)]
    imgs += [img("b0", ["localhost/b:v0"], age_days=300), img("b1", ["localhost/b:v1"], age_days=400)]
    got = A.space_classify(imgs, 14, 2, set(), NOW)
    assert sorted(i["id"] for i in got["old_images"]) == ["a2", "a3", "a4"]   # b has only two: both kept


def test_two_tags_on_one_image_count_once_toward_keep():
    # v2 and latest are one image; "keep 2" keeps two images, so v1 stays and v0 goes
    imgs = [img("x2", ["localhost/a:v2", "localhost/a:latest"], age_days=30),
            img("x1", ["localhost/a:v1"], age_days=40), img("x0", ["localhost/a:v0"], age_days=50)]
    got = A.space_classify(imgs, 14, 2, set(), NOW)
    assert [i["id"] for i in got["old_images"]] == ["x0"]


def test_a_registry_port_is_not_a_tag():
    assert A._tag_repo("localhost:5000/a/b:v1") == "localhost:5000/a/b"
    assert A._tag_repo("localhost/hmtree:v1") == "localhost/hmtree"
    assert A._tag_repo("nginx:1") == "nginx"


def test_age_threshold():
    imgs = [img("n", ["localhost/a:v9"], age_days=1), img("m", ["localhost/a:v8"], age_days=13),
            img("o", ["localhost/a:v7"], age_days=15)]
    assert [i["id"] for i in A.space_classify(imgs, 14, 1, set(), NOW)["old_images"]] == ["o"]
    assert [i["id"] for i in A.space_classify(imgs, 14, 1, set(), NOW + 10 * DAY)["old_images"]] == ["m", "o"]
    assert A.space_classify(imgs, 365, 1, set(), NOW)["old_images"] == []


def test_an_image_an_app_recorded_is_protected(env):
    cfg, drv, call, root = env
    st = A.state_dir(cfg, "hmdemo")
    st.mkdir(parents=True)
    (st / "current.json").write_text(json.dumps({"image": "localhost/a:v1"}))
    (st / "previous.json").write_text(json.dumps({"image": "localhost/a:v0"}))
    drv.images[True] = [img(f"i{n}", [f"localhost/a:v{n}"], age_days=100 + n) for n in range(4)]
    out = clean(call, ["old_images"], keep_tags=1)
    # v3 is the oldest, v2 sits between: only these two are neither newest, current nor previous
    assert sorted(rmis(drv)) == ["localhost/a:v2", "localhost/a:v3"]
    assert out["old_images"]["removed"] == 2


def test_an_image_a_unit_names_or_pinned_by_digest_is_protected(env):
    """A hand unit's pod stopped for a restart, and HMC pinned by digest, have no container for a
    moment: their images must not look unused then."""
    cfg, drv, call, root = env
    drv.unit_refs = {"localhost/h:v1", "reg/x@sha256:abc"}
    pinned = {**img("d", ["reg/x:v1"], age_days=100), "digests": ["reg/x@sha256:abc"]}
    drv.images[True] = [img("n", ["localhost/h:v2"], age_days=1), img("h", ["localhost/h:v1"], age_days=100),
                        img("x2", ["reg/x:v2"], age_days=1), pinned]
    out = clean(call, ["old_images"], keep_tags=1)
    assert rmis(drv) == [] and out["old_images"]["removed"] == 0


# ------------------------------------------------------------ the verbs
def test_dry_run_removes_nothing_and_counts(env):
    cfg, drv, call, _ = env
    drv.images[True] = [img("d1"), img("o1", ["localhost/a:v1"], age_days=90),
                        img("o2", ["localhost/a:v2"], age_days=95), img("o3", ["localhost/a:v3"], age_days=99)]
    drv.journal = 3 << 30
    r = call("space.clean", classes=ALL, dry_run=True)
    assert r["ok"] and r["out"]["dry_run"] is True
    c = r["out"]["classes"]
    assert c["dangling"]["removed"] == 1 and c["old_images"]["removed"] == 1 and c["journal"]["bytes"] == 2 << 30
    assert rmis(drv) == [] and len(drv.images[True]) == 4 and drv.journal == 3 << 30
    assert not [c for c in drv.calls if c[0] == "journal_vacuum"]


def test_clean_removes_and_reports_bytes_from_the_store(env):
    cfg, drv, call, _ = env
    drv.images[True] = [img("d1", size=5 * 10 ** 8), img("n", ["localhost/a:v9"], age_days=1),
                        img("k", ["localhost/a:v8"], age_days=60),
                        img("o1", ["localhost/a:v1"], age_days=90, size=7 * 10 ** 8)]
    drv.images[False] = [img("rd", size=10 ** 8)]
    drv.journal = 3 << 30
    out = clean(call, keep_tags=2)
    assert out["dangling"] == {"removed": 2, "bytes": 6 * 10 ** 8, "kept_in_use": 0, "failed": 0}
    assert out["old_images"]["removed"] == 1 and out["old_images"]["bytes"] == 7 * 10 ** 8
    assert out["journal"]["removed"] == 1 and out["journal"]["bytes"] == 2 << 30
    assert sorted(i["id"] for i in drv.images[True]) == ["k", "n"]
    assert drv.images[False] == []


def test_rmi_refusal_is_kept_not_failed(env):
    cfg, drv, call, _ = env
    drv.images[True] = [img("d1"), img("d2")]
    drv.refuse = {"d2"}
    out = clean(call, ["dangling"])
    assert out["dangling"]["removed"] == 1 and out["dangling"]["kept_in_use"] == 1
    assert out["dangling"]["failed"] == 0


def test_an_error_is_failed_with_the_text_and_the_loop_goes_on(env):
    cfg, drv, call, _ = env
    drv.images[True] = [img("d1")]
    drv.fail = {"rmi"}
    out = clean(call, ["dangling"])
    assert out["dangling"]["failed"] == 1 and "rmi failed" in out["dangling"]["error"]


def test_a_tag_that_is_refused_keeps_the_whole_image(env):
    cfg, drv, call, _ = env
    drv.images[True] = [img("o1", ["localhost/a:v1", "localhost/a:old"], age_days=90),
                        img("n", ["localhost/a:v9"], age_days=1)]
    drv.refuse = {"localhost/a:old"}
    out = clean(call, ["old_images"], keep_tags=1)
    assert out["old_images"]["kept_in_use"] == 1 and out["old_images"]["removed"] == 0


def test_a_store_that_cannot_be_read_is_a_failure_for_that_store(env):
    cfg, drv, call, _ = env
    drv.images[True] = [img("d1")]
    real = drv.space_images

    def flaky(rootful):
        if not rootful:
            raise drv.Failed("rootless user hmapps does not exist")
        return real(rootful)
    drv.space_images = flaky
    out = clean(call, ["dangling"])
    assert out["dangling"]["removed"] == 1 and out["dangling"]["failed"] == 1


def test_a_long_clean_stops_at_its_budget(env, monkeypatch):
    cfg, drv, call, _ = env
    drv.images[True] = [img(f"d{n}") for n in range(5)]
    monkeypatch.setattr(A, "SPACE_CLEAN_BUDGET", -1)
    r = call("space.clean", classes=["dangling"])["out"]
    assert r["truncated"] is True and rmis(drv) == []


@pytest.mark.parametrize("req", [
    {}, {"classes": []}, {"classes": "dangling"}, {"classes": ["volumes"]}, {"classes": ["dangling", "dangling"]},
    {"classes": ["dangling"], "dry_run": "yes"}, {"classes": ["dangling"], "image_days": 0},
    {"classes": ["dangling"], "image_days": True}, {"classes": ["dangling"], "keep_tags": 21},
    {"classes": ["journal"], "journal_max": "1T"}, {"classes": ["journal"], "journal_max": "0G"},
    {"classes": ["journal"], "journal_max": 5},
])
def test_clean_refuses_what_it_does_not_know(env, req):
    cfg, drv, call, _ = env
    drv.images[True] = [img("d1")]
    assert not call("space.clean", **req)["ok"] and rmis(drv) == []


def test_no_id_or_path_from_the_caller_reaches_podman(env):
    cfg, drv, call, _ = env
    drv.images[True] = [img("d1")]
    r = call("space.clean", classes=["dangling"], images=["x"], ids=["d1"], ref="localhost/a:v1")
    assert r["ok"] and rmis(drv) == ["d1"]


def test_journal_under_the_limit_is_left(env):
    cfg, drv, call, _ = env
    drv.journal = 1 << 29
    out = clean(call, ["journal"], journal_max="1G")
    assert out["journal"] == {"removed": 0, "bytes": 0, "kept_in_use": 0, "failed": 0}
    assert not [c for c in drv.calls if c[0] == "journal_vacuum"]


# ------------------------------------------------------------ the report
def test_report_shape_and_candidates(env):
    cfg, drv, call, root = env
    drv.images[True] = [img("d1", size=10 ** 9), img("n", ["localhost/a:v9"], age_days=1),
                        img("k", ["localhost/a:v8"], age_days=60),
                        img("o1", ["localhost/a:v1"], age_days=90, size=2 * 10 ** 9),
                        img("u", ["localhost/b:v1"], age_days=90, in_use=True)]
    drv.volumes[True] = [{"name": "cache", "path": "/v/cache", "in_use": False}]
    drv.dir_sizes["/v/cache"] = 1234
    drv.journal = 3 << 30
    r = call("space.report", journal_max="1G")
    assert r["ok"]
    o = r["out"]
    assert set(o) == {"filesystems", "stores", "apps", "journal", "volumes", "candidates"}
    assert o["filesystems"][0]["mount"] == "/" and {"size", "used", "avail"} <= set(o["filesystems"][0])
    assert [s["store"] for s in o["stores"]] == ["root", "rootless"]
    assert o["stores"][0]["images"] == 5 and o["stores"][1]["images"] == 0
    assert o["volumes"] == [{"store": "root", "name": "cache", "bytes": 1234, "in_use": False}]
    c = o["candidates"]
    assert c["dangling"]["count"] == 1 and c["old_images"]["count"] == 1
    assert c["journal"] == {"count": 1, "bytes": 2 << 30}
    assert o["journal"] == 3 << 30


def test_report_scales_image_bytes_to_what_the_store_holds(env):
    # four 1 GB images that share their layers: the store reclaims 1 GB, not 4
    cfg, drv, call, _ = env
    drv.images[True] = [img(f"d{n}", size=10 ** 9) for n in range(4)]
    drv.store_df = lambda rootful: {"total": 4, "size": 2 * 10 ** 9, "reclaimable": 10 ** 9}
    out = call("space.report")["out"]
    assert out["candidates"]["dangling"] == {"count": 4, "bytes": 10 ** 9}


def test_report_apps_are_the_owned_ones_and_a_slow_du_is_null(env):
    cfg, drv, call, root = env
    for app in ("hmdemo", "handapp", "slowapp"):
        (root / "data" / app).mkdir(parents=True)
    # an app is "owned" when every file of it carries the agent's marker
    for app in ("hmdemo", "slowapp"):
        kube = A.kube_path(cfg, app)
        kube.parent.mkdir(parents=True, exist_ok=True)
        kube.write_text(A.MARKER + "\n")
        (drv.unit_dir).mkdir(parents=True, exist_ok=True)
        (drv.unit_dir / f"{app}.kube").write_text(A.MARKER + "\n")
    (root / "data" / "shared").mkdir()
    k = A.kube_path(cfg, "handapp")
    k.parent.mkdir(parents=True, exist_ok=True)
    k.write_text("not ours\n")
    drv.dir_sizes[str(A.data_dir(cfg, "hmdemo"))] = 777
    drv.du_timeout.add(str(A.data_dir(cfg, "slowapp")))
    apps = {a["app"]: a["bytes"] for a in call("space.report")["out"]["apps"]}
    assert apps == {"hmdemo": 777, "slowapp": None}


def test_report_skips_an_absent_mount_and_dedups_one_device(env):
    cfg, drv, call, root = env
    cfg["space_mounts"] = ["/data/backups", "/nowhere"]
    (root / "data" / "backups").mkdir(parents=True)
    # root, data and backups are one device under tmp_path: one row
    assert [f["mount"] for f in call("space.report")["out"]["filesystems"]] == ["/"]
    assert [f["mount"] for f in A._space_mounts({**cfg, "root": "/", "space_mounts": []})][0] == "/"


def test_report_names_a_store_it_could_not_read(env):
    cfg, drv, call, _ = env
    real = drv.space_images

    def flaky(rootful):
        if not rootful:
            raise drv.Failed("rootless user hmapps does not exist (installer step)")
        return real(rootful)
    drv.space_images = flaky
    st = call("space.report")["out"]["stores"]
    assert st[0]["images"] == 0 and st[1]["images"] is None and "hmapps" in st[1]["error"]


def test_space_verbs_are_read_and_write_as_the_page_expects():
    assert "space.report" in A.READ_VERBS and "space.clean" not in A.READ_VERBS
    # clean holds the host lock shared and its own: apps keep running beside it
    held = A._locks("space.clean", None)
    assert len(held) == 2
    assert A._locks("space.report", None) == []


# ------------------------------------------------------------ manual-only classes
def box(id_, state="exited", pod="", unit=False, infra=False, size=1000):
    return {"id": id_, "state": state, "pod": pod, "unit": unit, "infra": infra, "size": size}


@pytest.mark.parametrize("classes", [["unused_images"], ["stopped_containers"], ["dangling", "unused_images"]])
def test_a_manual_class_is_refused_without_manual_true(env, classes):
    cfg, drv, call, _ = env
    drv.images[True] = [img("d1"), img("o1", ["localhost/a:v1"], age_days=1)]
    drv.containers[True] = [box("c1")]
    for extra in ({}, {"manual": False}, {"dry_run": True}):
        r = call("space.clean", classes=classes, **extra)
        assert not r["ok"] and "manual" in r["error"]
    assert rmis(drv) == [] and not [c for c in drv.calls if c[0] == "rm_container"]
    assert not call("space.clean", classes=classes, manual="yes")["ok"]


def test_the_job_shaped_request_cannot_reach_a_manual_class(env):
    # what HMC's job sends: the three safe classes, no manual flag
    cfg, drv, call, _ = env
    drv.images[True] = [img("d1")]
    assert call("space.clean", classes=list(A.SAFE_CLASSES))["ok"]
    assert not call("space.clean", classes=list(A.SAFE_CLASSES) + ["unused_images"])["ok"]


def test_unused_images_ignores_age_and_keep_tags_but_not_use(env):
    cfg, drv, call, _ = env
    drv.images[True] = [img("n", ["localhost/a:v9"], age_days=0), img("k", ["localhost/a:v8"], age_days=1),
                        img("u", ["localhost/a:v7"], age_days=90, in_use=True), img("d", [])]
    out = clean(call, ["unused_images"], manual=True)
    assert out["unused_images"]["removed"] == 3 and out["unused_images"]["failed"] == 0
    assert [i["id"] for i in drv.images[True]] == ["u"]


def test_safe_and_manual_classes_together_do_not_count_an_image_twice(env):
    cfg, drv, call, _ = env
    drv.images[True] = [img("d1"), img("o1", ["localhost/a:v1"], age_days=90), img("n", ["localhost/a:v9"], age_days=1)]
    out = clean(call, ["dangling", "old_images", "unused_images"], manual=True, keep_tags=1)
    assert out["dangling"]["removed"] == 1 and out["old_images"]["removed"] == 1
    assert out["unused_images"]["removed"] == 1 and out["unused_images"]["failed"] == 0


def test_unused_images_dry_run_changes_nothing(env):
    cfg, drv, call, _ = env
    drv.images[True] = [img("d1"), img("n", ["localhost/a:v9"], age_days=0)]
    out = clean(call, ["unused_images"], manual=True, dry_run=True)
    assert out["unused_images"]["removed"] == 2 and rmis(drv) == []


def test_stopped_containers_only_those_nobody_owns(env):
    cfg, drv, call, root = env
    kube = A.kube_path(cfg, "hmdemo")
    kube.parent.mkdir(parents=True, exist_ok=True)
    kube.write_text(A.MARKER + "\n")
    drv.containers[True] = [
        box("lone"), box("created", state="created"), box("running", state="running"),
        box("unit", unit=True), box("infra", infra=True), box("known", pod="hmdemo"),
        box("orphan", pod="gone", size=500)]
    out = clean(call, ["stopped_containers"], manual=True)
    assert out["stopped_containers"]["removed"] == 3 and out["stopped_containers"]["bytes"] == 2500
    assert sorted(c["id"] for c in drv.containers[True]) == ["infra", "known", "running", "unit"]


def test_a_container_podman_refuses_is_kept(env):
    cfg, drv, call, _ = env
    drv.containers[True] = [box("a"), box("b")]
    drv.refuse = {"b"}
    out = clean(call, ["stopped_containers"], manual=True)["stopped_containers"]
    assert (out["removed"], out["kept_in_use"], out["failed"]) == (1, 1, 0)


def test_stopped_containers_dry_run_and_report(env):
    cfg, drv, call, _ = env
    drv.containers[False] = [box("a", size=70)]
    assert clean(call, ["stopped_containers"], manual=True, dry_run=True)["stopped_containers"]["removed"] == 1
    assert len(drv.containers[False]) == 1
    cand = call("space.report")["out"]["candidates"]
    assert cand["stopped_containers"] == {"count": 1, "bytes": 70} and set(cand) == set(A.SPACE_CLASSES)


def test_report_without_sizes_skips_every_du(env):
    cfg, drv, call, root = env
    (root / "data" / "hmdemo").mkdir(parents=True)
    kube = A.kube_path(cfg, "hmdemo")
    kube.parent.mkdir(parents=True, exist_ok=True)
    kube.write_text(A.MARKER + "\n")
    (drv.unit_dir).mkdir(parents=True, exist_ok=True)
    (drv.unit_dir / "hmdemo.kube").write_text(A.MARKER + "\n")
    drv.volumes[True] = [{"name": "v", "path": "/v", "in_use": False}]
    out = call("space.report", sizes=False)["out"]
    assert out["apps"] == [] and out["volumes"][0]["bytes"] is None
    assert not [c for c in drv.calls if c[0] == "dir_bytes"]
    assert not call("space.report", sizes="no")["ok"]


def test_volumes_are_not_a_class(env):
    cfg, drv, call, _ = env
    assert not call("space.clean", classes=["volumes"], manual=True)["ok"]
