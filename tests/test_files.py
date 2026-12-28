"""HMC#33 Files (docs/architecture.md): the agent's files.* verbs against a temporary <root>, and
the System > Files page through the in-process agent. No root needed except where noted."""
import base64
import os
import sys
from pathlib import Path

import pytest
from conftest import ADMIN, ADMIN_PW

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from driver.fake import FakeDriver  # noqa: E402

from app import agent  # noqa: E402

B64 = lambda b: base64.b64encode(b).decode()  # noqa: E731


@pytest.fixture
def env(tmp_path):
    cfg = {**A.DEFAULT_CONFIG, "root": str(tmp_path)}
    drv = FakeDriver(tmp_path / "units")
    (tmp_path / "data" / "hmtree" / "data").mkdir(parents=True)
    (tmp_path / "data" / "hmc").mkdir()
    (tmp_path / "data" / "hmc" / "hmc.sqlite").write_text("db")
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "shadow").write_text("secret")

    def call(verb, **req):
        return A.handle(cfg, {}, drv, {"verb": verb, **req})
    return call, tmp_path


def ok(r):
    assert r["ok"], r
    return r["out"]


def refused(r, text):
    assert not r["ok"] and text in r["error"], r
    return r["error"]


def test_roots_and_listing(env):
    call, root = env
    assert ok(call("files.list"))["roots"] == [{"name": "data", "path": str(root / "data")}]
    (root / "data" / "hmtree" / "note.txt").write_text("hi")
    os.symlink("/etc", root / "data" / "hmtree" / "etc-link")
    out = ok(call("files.list", root="data", path="hmtree"))
    assert [e["name"] for e in out["entries"]] == ["data", "etc-link", "note.txt"]   # folders first
    link = out["entries"][1]
    assert link["type"] == "link" and link["target"] == "/etc"
    assert out["entries"][2]["size"] == 2 and not out["readonly"]
    assert ok(call("files.list", root="data", path="hmc"))["readonly"]


@pytest.mark.parametrize("path", ["../etc", "hmtree/../../etc", "a/./b", "x\x00y"])
def test_a_path_outside_the_root_is_refused(env, path):
    call, _ = env
    assert not call("files.list", root="data", path=path)["ok"]
    assert not call("files.read", root="data", path=path + "/shadow")["ok"]


def test_no_root_but_the_configured_ones(env):
    call, _ = env
    refused(call("files.list", root="etc"), "no root 'etc'")
    refused(call("files.delete", root="data", path=""), "inside the root")


def test_a_link_is_never_followed(env):
    call, root = env
    os.symlink(root / "etc", root / "data" / "hmtree" / "out")
    refused(call("files.list", root="data", path="hmtree/out"), "a link, not followed")
    refused(call("files.read", root="data", path="hmtree/out/shadow"), "a link, not followed")
    refused(call("files.write", root="data", path="hmtree/out/x", data=B64(b"x"), final=True), "a link")
    refused(call("files.mkdir", root="data", path="hmtree/out/new"), "a link")
    os.symlink(root / "etc" / "shadow", root / "data" / "hmtree" / "shadow")
    refused(call("files.read", root="data", path="hmtree/shadow"), "a link, not followed")
    refused(call("files.chmod", root="data", path="hmtree/shadow", mode="777"), "not a file or folder")
    ok(call("files.chown", root="data", path="hmtree/shadow", uid=os.getuid(), gid=os.getgid()))   # the link itself
    ok(call("files.delete", root="data", path="hmtree/shadow"))          # the link, not its target
    assert (root / "etc" / "shadow").read_text() == "secret"


def test_upload_in_chunks_then_download(env):
    call, root = env
    blob = os.urandom(A.FILES_CHUNK + 1000)
    first, rest = blob[:A.FILES_CHUNK], blob[A.FILES_CHUNK:]
    assert not ok(call("files.write", root="data", path="hmtree/data/a.bin", data=B64(first)))["done"]
    refused(call("files.write", root="data", path="hmtree/data/a.bin", data=B64(rest), offset=5), "start again")
    out = ok(call("files.write", root="data", path="hmtree/data/a.bin", data=B64(rest), offset=len(first),
                  final=True))
    assert out == {"name": "a.bin", "size": len(blob), "done": True, "replaced": False}
    p = root / "data" / "hmtree" / "data" / "a.bin"
    assert p.read_bytes() == blob and oct(p.stat().st_mode & 0o777) == "0o644"
    assert not list(p.parent.glob(".*hmc-part"))
    got, off = b"", 0
    while True:
        r = ok(call("files.read", root="data", path="hmtree/data/a.bin", offset=off))
        got += base64.b64decode(r["data"])
        off = r["offset"] + len(base64.b64decode(r["data"]))
        if r["eof"]:
            break
    assert got == blob


def test_an_existing_file_is_replaced_only_when_asked_keeping_mode(env):
    call, root = env
    p = root / "data" / "hmtree" / "data" / "x.txt"
    p.write_text("old")
    p.chmod(0o600)
    refused(call("files.write", root="data", path="hmtree/data/x.txt", data=B64(b"new"), final=True), "exists")
    assert p.read_text() == "old" and not list(p.parent.glob(".*hmc-part"))
    out = ok(call("files.write", root="data", path="hmtree/data/x.txt", data=B64(b"new"), final=True,
                  overwrite=True))
    assert out["replaced"] and p.read_text() == "new" and oct(p.stat().st_mode & 0o777) == "0o600"


def test_a_planted_part_is_not_reused(env):
    call, root = env
    d = root / "data" / "hmtree" / "data"
    target = root / "etc" / "shadow"
    os.link(target, d / ".y.hmc-part")                      # a hard link left under the part's name
    ok(call("files.write", root="data", path="hmtree/data/y", data=B64(b"mine"), final=True))
    assert target.read_text() == "secret" and (d / "y").read_text() == "mine"
    os.link(target, d / "z")
    refused(call("files.chmod", root="data", path="hmtree/data/z", mode="644"), "hard links")
    refused(call("files.chown", root="data", path="hmtree/data/z", uid=0, gid=0), "hard links")


def test_hmcs_own_state_is_read_only(env):
    call, root = env
    assert base64.b64decode(ok(call("files.read", root="data", path="hmc/hmc.sqlite"))["data"]) == b"db"
    for verb, extra in (("files.delete", {}), ("files.chmod", {"mode": "600"}),
                        ("files.write", {"data": B64(b"x"), "final": True}),
                        ("files.rename", {"to": "hmtree/stolen"})):
        refused(call(verb, root="data", path="hmc/hmc.sqlite", **extra), "HMC's own state")
    refused(call("files.rename", root="data", path="hmtree/data", to="hmc/data"), "HMC's own state")
    refused(call("files.mkdir", root="data", path="hmc/new"), "HMC's own state")
    assert (root / "data" / "hmc" / "hmc.sqlite").read_text() == "db"


def test_mkdir_rename_delete_chmod(env):
    call, root = env
    ok(call("files.mkdir", root="data", path="hmtree/data/new"))
    refused(call("files.mkdir", root="data", path="hmtree/data/new"), "exists")
    (root / "data" / "hmtree" / "data" / "new" / "f").write_text("1")
    refused(call("files.delete", root="data", path="hmtree/data/new"), "not empty")
    (root / "data" / "hmtree" / "g").write_text("2")
    refused(call("files.rename", root="data", path="hmtree/g", to="hmtree/data/new/f"), "exists")
    ok(call("files.rename", root="data", path="hmtree/g", to="hmtree/data/new/g"))
    assert (root / "data" / "hmtree" / "data" / "new" / "g").read_text() == "2"
    out = ok(call("files.chmod", root="data", path="hmtree/data/new/g", mode="640"))
    assert out["mode"] == "0640" and oct((root / "data/hmtree/data/new/g").stat().st_mode & 0o7777) == "0o640"
    for bad in ("4755", "1777", "800", "rwx", ""):
        refused(call("files.chmod", root="data", path="hmtree/data/new/g", mode=bad), "three octal digits")
    for name in ("f", "g"):
        ok(call("files.delete", root="data", path=f"hmtree/data/new/{name}"))
    assert ok(call("files.delete", root="data", path="hmtree/data/new"))["type"] == "dir"


@pytest.mark.skipif(os.geteuid() != 0, reason="chown to another user needs root")
def test_new_files_take_the_folders_owner(env):
    call, root = env
    d = root / "data" / "hmtree" / "data"
    os.chown(d, 10142, 10142)
    ok(call("files.write", root="data", path="hmtree/data/up", data=B64(b"x"), final=True))
    ok(call("files.mkdir", root="data", path="hmtree/data/dir"))
    assert (d / "up").stat().st_uid == 10142 and (d / "dir").stat().st_gid == 10142
    ok(call("files.chown", root="data", path="hmtree/data/up", uid=10143, gid=10144))
    assert ((d / "up").stat().st_uid, (d / "up").stat().st_gid) == (10143, 10144)


def test_file_content_never_enters_the_audit_hash():
    a = {"verb": "files.write", "root": "data", "path": "x", "data": B64(b"one")}
    b = {**a, "data": B64(b"two")}
    assert A.args_hash(a) == A.args_hash(b) == agent.args_hash(a)


def test_files_writes_do_not_hold_the_host_alone():
    held = A._locks("files.write", None)
    assert len(held) == 2 and not held[0].alone_
    assert A._locks("files.list", None) == []


# --- the page --------------------------------------------------------------------------------

@pytest.fixture
def page(admin, env, monkeypatch):
    call, root = env

    def transport(req, timeout):
        return A.handle({**A.DEFAULT_CONFIG, "root": str(root)}, {}, FakeDriver(root / "units"), req)
    monkeypatch.setattr(agent, "transport", transport)
    return admin, root


def test_page_browses_uploads_and_downloads(page):
    c, root = page
    assert 'href="/_hmc/files"' in c.get("/_hmc/system").text
    r = c.get("/_hmc/files")
    assert r.status_code == 200 and 'href="/_hmc/files?root=data"' in r.text
    r = c.get("/_hmc/files?root=data&path=hmtree")
    assert r.status_code == 200 and ">data</a>" in r.text, r.text[-800:]
    r = c.post("/_hmc/files", data={"action": "upload", "root": "data", "path": "hmtree"},
               files={"file": ("hello.html", b"<script>x</script>", "text/html")}, follow_redirects=False)
    assert r.status_code == 303, r.text[-400:]
    assert (root / "data" / "hmtree" / "hello.html").read_bytes() == b"<script>x</script>"
    assert "hello.html" in c.get(r.headers["location"]).text
    d = c.get("/_hmc/files/download?root=data&path=hmtree/hello.html")
    assert d.status_code == 200 and d.content == b"<script>x</script>"
    assert d.headers["content-type"] == "application/octet-stream"
    assert d.headers["x-content-type-options"] == "nosniff" and "attachment" in d.headers["content-disposition"]


def test_page_actions_and_refusals(page):
    c, root = page
    post = lambda **f: c.post("/_hmc/files", data={"root": "data", "path": "hmtree", **f},  # noqa: E731
                              follow_redirects=False)
    assert post(action="mkdir", name="box").status_code == 303 and (root / "data/hmtree/box").is_dir()
    assert post(action="rename", target="box", to="hmtree/crate").status_code == 303
    assert (root / "data/hmtree/crate").is_dir()
    assert post(action="chmod", target="crate", mode="700").status_code == 303
    assert oct((root / "data/hmtree/crate").stat().st_mode & 0o777) == "0o700"
    assert post(action="delete", target="crate").status_code == 303 and not (root / "data/hmtree/crate").exists()
    r = post(action="mkdir", name="../etc")
    assert r.status_code == 400 and "not a name" in r.text
    r = c.post("/_hmc/files", data={"root": "data", "path": "hmc", "action": "delete", "target": "hmc.sqlite"})
    assert r.status_code == 400 and "read-only" in r.text
    assert c.get("/_hmc/files/download?root=data&path=../etc/shadow").status_code == 400


def test_page_is_for_admins_only(client):
    assert client.get("/_hmc/files", follow_redirects=False).status_code in (302, 303, 401, 403, 404)
    assert client.get("/_hmc/files/download?root=data&path=x", follow_redirects=False).status_code in (
        302, 303, 401, 403, 404)


def test_json_twin(page):
    """Contract 1.12 Part C (HMC#269): the same agent calls as the page, as JSON."""
    c, root = page
    tok = c.post("/_hmc/api/login", json={"user": ADMIN, "passphrase": ADMIN_PW}).json()["access_token"]
    c.cookies.clear()
    h = {"Authorization": "Bearer " + tok}
    assert c.get("/_hmc/api/files").status_code == 401
    assert [r["name"] for r in c.get("/_hmc/api/files", headers=h).json()["roots"]] == ["data"]
    lst = c.get("/_hmc/api/files/data?path=hmtree", headers=h).json()
    assert set(lst) == {"root", "path", "entries", "truncated", "readonly"} and lst["path"] == "hmtree"
    r = c.post("/_hmc/api/files/data/upload", headers=h, data={"path": "hmtree"},
               files=[("file", ("a.txt", b"A", "text/plain")), ("file", ("b.txt", b"B", "text/plain"))])
    assert r.status_code == 200 and {"a.txt", "b.txt"} <= {e["name"] for e in r.json()["entries"]}
    d = c.get("/_hmc/api/files/data/download?path=hmtree/a.txt", headers=h)
    assert d.content == b"A" and d.headers["content-type"] == "application/octet-stream"
    r = c.post("/_hmc/api/files/data/act", headers=h, json={"action": "mkdir", "path": "hmtree", "name": "box"})
    assert r.status_code == 200 and (root / "data/hmtree/box").is_dir()
    assert c.post("/_hmc/api/files/data/act", headers=h, json={"action": "explode"}).status_code == 400
    assert c.get("/_hmc/api/files/data?path=../etc", headers=h).status_code == 400
