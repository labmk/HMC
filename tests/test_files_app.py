"""The Files app (catalogue/files.yaml): FileBrowser Quantum behind HMC's sign-in, the Resilio
tree as its main source, and a person's further host folders (app/mounts.py, agent root grants)."""
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent"))

import hmc_agent as A  # noqa: E402

from app import appfiles, catalogue as C, mounts  # noqa: E402

ROOTS = ["/data", "/mnt", "/media"]


def entry():
    doc = C.entries()["files"]
    return doc, doc["apps"][0]


def test_entry_is_admins_only_oidc_with_a_pinned_image_and_the_resilio_tree():
    doc, a = entry()
    assert doc["people"] == "admins" and doc["signin"]["kind"] == "oidc" and doc["tile"]
    assert C.entry_errors(doc, "files") == []
    m = a["manifest"]
    assert a["name"] == "files" and a["path"] is True
    assert m["image"].rpartition(":")[2] not in ("", "latest") and m["image"].endswith("-stable")
    assert m["rootful"] is True
    assert m["host"]["paths"] == [{"path": "{root}/data/resilio/data", "mount": "/srv/resilio", "readonly": False}]
    # the grant that admits those paths ships with the release, roots included
    g = C.grants()["host"]["files"]
    assert g["paths"] == {"{root}/data/resilio/data": "rw"} and "{root}/data" in g["roots"]


def test_starter_config_signs_in_through_hmc_and_only_for_admins():
    lines = C.starters("files")["data/config.yaml"]
    cfg = yaml.safe_load("\n".join(lines))
    oidc = cfg["auth"]["methods"]["oidc"]
    assert cfg["auth"]["methods"]["password"]["enabled"] is False
    assert oidc["enabled"] and oidc["adminGroup"] == "admin" and oidc["userGroups"] == ["admin"]
    assert oidc["issuerUrl"].endswith("/_hmc/oidc") and "{origin}" not in oidc["issuerUrl"]
    assert cfg["http"]["baseURL"] == "/files/"
    assert cfg["server"]["sources"] == [{"path": "/srv/resilio", "name": "Resilio", "config": {"defaultEnabled": True}}]


@pytest.mark.parametrize("bad", [
    {"mounts": {"file": "data/mounts", "config": "data/config.yaml", "under": "/srv", "roots": ["/"]}},
    {"mounts": {"file": "data/other", "config": "data/config.yaml", "under": "/srv", "roots": ["/data"]}},
    {"mounts": {"file": "data/mounts", "config": "data/config.yaml", "under": "/srv", "roots": ["/data/../etc"]}},
    {"mounts": {"file": "data/mounts", "config": "data/config.yaml", "under": "srv", "roots": ["/data"]}},
    {"mounts": {"file": "data/mounts"}},
])
def test_a_wrong_mounts_declaration_is_refused(bad):
    doc, a = entry()
    doc = {**doc, "apps": [{**a, **bad}]}
    assert any("mounts" in e for e in C.entry_errors(doc, "files"))


# ---------------------------------------------------------------- the folder list
def ok(text):
    items = mounts.parse(text.splitlines())
    mounts.check(items, ROOTS, {"resilio"})
    return items


def test_a_good_list_parses_with_comments_and_blanks():
    assert ok("# mine\n\nPhotos /data/pics\nusb /mnt/usb/share") == [("Photos", "/data/pics"), ("usb", "/mnt/usb/share")]


@pytest.mark.parametrize("text", [
    "Root /", "Etc /etc", "Home /root/x", "Conf /cnfg/apps", "Data /data", "Out /srv/other",
    "Up /data/../etc", "Dbl /data//pics", "Rel data/pics", "Sys /proc/1", "Var /var/lib",
    "Resilio /data/pics", "1bad /data/pics", "A /data/a\nA /data/b", "A /data/a\nB /data/a",
    "Name only", "Many /data/a /data/b", "Space /data/my pics",
])
def test_a_folder_the_app_may_not_have_is_refused(text):
    with pytest.raises(mounts.Error):
        ok(text)


def test_more_than_five_folders_are_refused():
    with pytest.raises(mounts.Error, match="at most 5"):
        ok("\n".join(f"F{i} /data/f{i}" for i in range(6)))


def test_sources_block_is_rewritten_and_the_rest_kept():
    cfg = C.starters("files")["data/config.yaml"]
    out = mounts.rewrite(cfg, [("Resilio", "/srv/resilio"), ("Pics", "/srv/pics")])
    got = yaml.safe_load("\n".join(out))
    assert [s["name"] for s in got["server"]["sources"]] == ["Resilio", "Pics"]
    assert got["http"] == yaml.safe_load("\n".join(cfg))["http"]
    assert mounts.rewrite(out, [("Resilio", "/srv/resilio")]) == mounts.rewrite(cfg, [("Resilio", "/srv/resilio")])
    with pytest.raises(mounts.Error, match="hmc:sources"):
        mounts.rewrite(["server:", "  sources: []"], [])


@pytest.fixture
def held(monkeypatch):
    """The two files the app's volume holds, as appfiles reads them."""
    files = {"data/mounts": ["Pics /data/pics"], "data/config.yaml": C.starters("files")["data/config.yaml"]}

    def read(who, app, key):
        if key not in files:
            raise appfiles.Error("missing")
        return files[key]
    monkeypatch.setattr(appfiles, "_read", read)
    monkeypatch.setattr(C, "_tz", lambda: "Europe/Berlin")
    return files


def test_applied_adds_each_folder_to_the_manifest_and_the_sources(held):
    _, a = entry()
    base = C.app_manifest(a, "Europe/Berlin")
    m, lines = mounts.applied("mikolas", "files", base)
    assert m["host"]["paths"][-1] == {"path": "/data/pics", "mount": "/srv/pics", "readonly": False}
    assert m["host"]["paths"][0]["mount"] == "/srv/resilio" and len(m["host"]["paths"]) == 2
    assert [s["name"] for s in yaml.safe_load("\n".join(lines))["server"]["sources"]] == ["Resilio", "Pics"]


def test_applied_with_no_list_keeps_only_resilio_and_refuses_a_bad_one(held):
    _, a = entry()
    base = C.app_manifest(a, "Europe/Berlin")
    del held["data/mounts"]
    m, _ = mounts.applied("mikolas", "files", base)
    assert [p["mount"] for p in m["host"]["paths"]] == ["/srv/resilio"]
    held["data/mounts"] = ["Bad /etc/ssh"]
    with pytest.raises(mounts.Error, match="system folders"):
        mounts.applied("mikolas", "files", base)


def test_an_app_without_mounts_is_left_alone():
    m = {"image": "x:1"}
    assert mounts.applied("mikolas", "grafana", m) == (m, None)


# ---------------------------------------------------------------- the agent's half
def granted(tmp_path, **kw):
    g = {"paths": {}, "roots": {str(tmp_path): "rw"}, **kw}
    return {**A.DEFAULT_ALLOW, "rootful": ["files"], "host": {"files": g}}


def man(path, readonly=False, **kw):
    return {"image": "localhost/x:1", "ports": [], "rootful": True,
            "host": {"paths": [{"path": str(path), "mount": "/srv/pics", "readonly": readonly}]}, **kw}


def test_a_folder_below_a_granted_root_is_admitted_when_it_exists(tmp_path):
    (tmp_path / "pics").mkdir()
    allow = granted(tmp_path)
    v = A.validate("files", man(tmp_path / "pics"), allow)
    assert v["host"]["paths"][0]["path"] == str(tmp_path / "pics")
    with pytest.raises(A.Refused, match="not a directory"):
        A.validate("files", man(tmp_path / "gone"), allow)


@pytest.mark.parametrize("rel", ["../outside", "a/../../outside"])
def test_a_path_that_climbs_out_of_the_root_is_refused(tmp_path, rel):
    (tmp_path / "a").mkdir()
    with pytest.raises(A.Refused):
        A.validate("files", man(f"{tmp_path}/{rel}"), granted(tmp_path))


@pytest.mark.parametrize("path", ["/", "/etc", "/etc/ssh", "/root", "/cnfg/apps", "/var/lib"])
def test_a_system_folder_is_refused_even_under_a_root_that_holds_it(path):
    allow = {**A.DEFAULT_ALLOW, "rootful": ["files"], "host": {"files": {"paths": {}, "roots": {"/": "rw"}}}}
    with pytest.raises(A.Refused, match="not in files's host grant"):
        A.validate("files", man(path), allow)


def test_the_root_itself_and_a_read_only_root_are_not_a_way_to_write(tmp_path):
    (tmp_path / "pics").mkdir()
    with pytest.raises(A.Refused, match="not in files's host grant"):
        A.validate("files", man(tmp_path), granted(tmp_path))
    with pytest.raises(A.Refused, match="granted read-only"):
        A.validate("files", man(tmp_path / "pics"), granted(tmp_path, roots={str(tmp_path): "ro"}))


def test_a_rootful_app_may_run_as_a_host_uid_a_rootless_one_may_not(tmp_path):
    (tmp_path / "pics").mkdir()
    allow = granted(tmp_path)
    assert A.validate("files", man(tmp_path / "pics", run_as=887431), allow)["run_as"] == 887431
    with pytest.raises(A.Refused, match="run_as"):
        A.validate("plain", {"image": "localhost/x:1", "ports": [], "run_as": 887431}, A.DEFAULT_ALLOW)


def test_root_grants_are_rooted_like_path_grants():
    g = A._rooted({"files": {"paths": {"{root}/data/r": "rw"}, "roots": {"{root}/data": "rw"}}}, "/srv/hm")
    assert g["files"]["roots"] == {"/srv/hm/data": "rw"} and g["files"]["paths"] == {"/srv/hm/data/r": "rw"}
