"""HMC#36 (app/gdrive.py): the off-host copy to Google Drive. The device flow, the rclone remote
HMC writes, zerobyte reading it (env override, same-tag update), the repository and a mirror on
every schedule, Disconnect, and the System fold."""
import json
import os
import stat

import pytest

from app import web  # noqa: F401  (first: the import order the module cycle needs)
from app import config, db, gdrive, keys, ops, services
from app import settings as hmcset
from conftest import section

ZB_MANIFEST = {"image": "ghcr.io/nicotsx/zerobyte:v0.43.0", "env": {"TZ": "UTC"}, "host": {"paths": [
    {"path": "/", "mount": "/host_root", "readonly": True},
    {"path": "/data/backups", "mount": "/host_data/backups", "readonly": False}]}}
TOKEN = {"access_token": "ya29.test", "refresh_token": "1//refresh", "expires_in": 3599, "token_type": "Bearer"}


class Google:
    """A fake Google: the device flow, Drive files in one folder tree, every request kept."""

    def __init__(self):
        self.calls, self.files, self.token_answers, self.revoked = [], {}, [], []
        self.n = 0

    def __call__(self, method, url, form=None, token=None, body=None, ctype=None):
        self.calls.append((method, url.split("?")[0]))
        if url == gdrive.DEVICE_URL:
            return 200, {"device_code": "dev-1", "user_code": "ABCD-EFGH",
                         "verification_url": "https://www.google.com/device", "expires_in": 1800, "interval": 5}
        if url == gdrive.TOKEN_URL:
            return self.token_answers.pop(0)
        if url == gdrive.REVOKE_URL:
            self.revoked.append(form["token"])
            return 200, {}
        assert token == "ya29.test"
        if url.startswith(gdrive.UPLOAD.split("?")[0]):
            self.n += 1
            self.files[f"f{self.n}"] = {"name": "hmc-probe.txt"}
            return 200, {"id": f"f{self.n}"}
        path = url[len(gdrive.DRIVE):]
        if method == "POST" and path.startswith("files"):
            self.n += 1
            self.files[f"f{self.n}"] = json.loads(body)
            return 200, {"id": f"f{self.n}"}
        if method == "DELETE":
            self.files.pop(path.split("/")[1])
            return 204, {}
        if method == "GET" and path.startswith("files/"):
            fid = path.split("/")[1].split("?")[0]
            return (200, {"id": fid, "trashed": False}) if fid in self.files else (404, {"error": {"message": "nf"}})
        if method == "GET" and path.startswith("files?"):
            return 200, {"files": []}
        if path.startswith("about"):
            return 200, {"user": {"emailAddress": "family@example.com"}}
        raise AssertionError((method, url))


class Zerobyte:
    def __init__(self):
        self.calls = []
        self.repos = [{"id": "019e-local", "shortId": "uRisr0Dr", "name": "local_repo",
                       "config": {"backend": "local", "path": "/host_data/backups/x"}}]
        self.backups = [{"shortId": "KdsczRRP", "name": "hmtree"}, {"shortId": "xpi5D6Vp", "name": "hmc"}]
        self.mirrors = {"KdsczRRP": [{"repositoryId": "019e-other", "enabled": False}], "xpi5D6Vp": []}

    def __call__(self, con, svc, method, path, body=None, timeout=None):
        self.calls.append((method, path, body))
        if (method, path) == ("GET", "api/v1/repositories"):
            return self.repos
        if (method, path) == ("POST", "api/v1/repositories"):
            r = {"id": "019e-gdrive", "shortId": "gD000001", "name": body["name"], "config": body["config"]}
            self.repos.append(r)
            return {"message": "created", "repository": r}
        if (method, path) == ("GET", "api/v1/backups"):
            return self.backups
        if (method, path) == ("GET", "api/v1/volumes"):     # the Backup fold beside this one
            return []
        if path.endswith("/mirrors"):
            sid = path.split("/")[3]
            # zerobyte 0.43: a write names the repository by either id and is kept by the
            # long one; a listing names it by the short one
            short = {r["id"]: r["shortId"] for r in self.repos}
            long_ = {r["shortId"]: r["id"] for r in self.repos}
            if method == "GET":
                return [dict(m, repositoryId=short.get(m["repositoryId"], m["repositoryId"]), lastSyncTask=m.get("lastSyncTask"))
                        for m in self.mirrors[sid]]
            self.mirrors[sid] = [dict(m, repositoryId=long_.get(m["repositoryId"], m["repositoryId"]))
                                 for m in body["mirrors"]]
            return self.mirrors[sid]
        raise AssertionError((method, path))


@pytest.fixture
def house(client, monkeypatch):
    monkeypatch.setattr(config, "SECRETS_KEY", os.urandom(32))
    gdrive.save_client("123-abc.apps.googleusercontent.com", "GOCSPX-test", "mikolas")
    monkeypatch.setattr(services, "HOST_ROOT", "")
    monkeypatch.delenv("HMC_HOST_DATA", raising=False)
    g, zb, updates = Google(), Zerobyte(), []
    monkeypatch.setattr(gdrive, "_call", g)
    monkeypatch.setattr(services, "_zb", zb)

    def save_manifest(con, app, wanted, who, image=None):
        eff = {**ops.settings(con, app)["manifest"], **wanted}
        ops.save_settings(con, app, manifest=eff)
        return eff

    def update(app, tag, who, issue, op=None):
        updates.append((app, tag))
        op = ops._start(app, "update", who, None, None)
        ops._set(op, "ok", "healthy")
        return op
    monkeypatch.setattr(ops, "save_manifest", save_manifest)
    monkeypatch.setattr(ops, "update", update)
    con = db.connect()
    try:
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES ('bckp','bckp','http://10.0.0.5:9898/','',?, 'adapter','{}',1)",
                    (json.dumps({"adapter": "zerobyte"}),))
        con.execute("INSERT INTO app_ops(app, manifest) VALUES ('bckp', ?)", (json.dumps(ZB_MANIFEST),))
        keys.hold(con, "bckp", "key", "zb-key", "test")
        hmcset.put(con, "test", "ops.upstream", "10.0.0.5")
    finally:
        con.close()
    gdrive.cancel()
    yield g, zb, updates
    gdrive.cancel()


def _manifest():
    con = db.connect()
    try:
        return ops.settings(con, "bckp")["manifest"]
    finally:
        con.close()


def test_finish_writes_the_remote_and_mirrors_every_schedule(house):
    g, zb, updates = house
    line = gdrive.finish(dict(TOKEN), "mikolas", None)
    assert "family@example.com" in line and "2 schedule(s)" in line and "restarted" in line
    conf = config.DATA / "rclone" / "rclone.conf"
    assert stat.S_IMODE(conf.stat().st_mode) == 0o600
    text = conf.read_text()
    assert "[hmcgdrive]\ntype = drive\n" in text and "scope = drive.file" in text
    assert "client_id = 123-abc.apps.googleusercontent.com" in text
    folder = gdrive.state()["folder_id"]
    assert g.files[folder] == {"name": "HMC backup", "mimeType": gdrive.FOLDER_MIME}
    assert f"root_folder_id = {folder}" in text
    assert json.loads(text.split("token = ")[1])["refresh_token"] == "1//refresh"
    assert list(g.files) == [folder]                     # the probe file was deleted again
    # zerobyte reads HMC's data dir through its read-only host view, applied by a same-tag update
    assert _manifest()["env"] == {"TZ": "UTC", "RCLONE_CONFIG_DIR": "/host_root/data/hmc/rclone"}
    assert updates == [("bckp", "v0.43.0")]
    post = next(b for m, p, b in zb.calls if (m, p) == ("POST", "api/v1/repositories"))
    assert post["config"] == {"backend": "rclone", "remote": "hmcgdrive", "path": "restic",
                              "isExistingRepository": False}
    # the other mirror (disabled) is kept beside the new one
    assert zb.mirrors["KdsczRRP"] == [{"repositoryId": "019e-other", "enabled": False},
                                      {"repositoryId": "019e-gdrive", "enabled": True}]
    assert zb.mirrors["xpi5D6Vp"] == [{"repositoryId": "019e-gdrive", "enabled": True}]


def test_reconnect_reuses_folder_repository_and_needs_no_restart(house):
    g, zb, updates = house
    gdrive.finish(dict(TOKEN), "mikolas", None)
    folder = gdrive.state()["folder_id"]
    gdrive.finish(dict(TOKEN), "mikolas", None)
    assert gdrive.state()["folder_id"] == folder
    assert len(updates) == 1
    assert sum(1 for m, p, _ in zb.calls if (m, p) == ("POST", "api/v1/repositories")) == 1
    assert zb.mirrors["xpi5D6Vp"] == [{"repositoryId": "019e-gdrive", "enabled": True}]


def test_no_refresh_token_is_refused_before_anything_is_written(house):
    with pytest.raises(gdrive.Error, match="no refresh token"):
        gdrive.finish({"access_token": "ya29.test"}, "mikolas", None)
    assert not (config.DATA / "rclone" / "rclone.conf").exists()


def test_poll_waits_slows_down_and_finishes(house, monkeypatch):
    g, zb, _ = house
    g.token_answers = [(428, {"error": "authorization_pending"}), (403, {"error": "slow_down"}),
                       (200, dict(TOKEN))]
    monkeypatch.setattr(gdrive.threading, "Thread", lambda **kw: type("T", (), {"start": lambda s: None})())
    gdrive.start("mikolas", None)
    assert gdrive.pending()["user_code"] == "ABCD-EFGH" and "device_code" not in gdrive.pending()
    waits = []
    gdrive._poll("dev-1", "mikolas", None, sleep=waits.append)
    assert waits == [5, 5, 10]
    assert gdrive.pending()["state"] == "done" and "connected" in gdrive.pending()["note"]


def test_poll_declined(house, monkeypatch):
    g, _, _ = house
    g.token_answers = [(403, {"error": "access_denied"})]
    monkeypatch.setattr(gdrive.threading, "Thread", lambda **kw: type("T", (), {"start": lambda s: None})())
    gdrive.start("mikolas", None)
    gdrive._poll("dev-1", "mikolas", None, sleep=lambda s: None)
    assert gdrive.pending() == {**gdrive.pending(), "state": "error", "error": "The Google sign-in was declined."}


def test_disconnect_takes_the_mirror_off_and_keeps_the_folder(house):
    g, zb, _ = house
    gdrive.finish(dict(TOKEN), "mikolas", None)
    folder = gdrive.state()["folder_id"]
    con = db.connect()
    try:
        line = gdrive.disconnect(con, "mikolas")
    finally:
        con.close()
    assert "2 schedule(s)" in line and "stay" in line
    assert zb.mirrors["KdsczRRP"] == [{"repositoryId": "019e-other", "enabled": False}]
    assert zb.mirrors["xpi5D6Vp"] == []
    assert g.revoked == ["1//refresh"]
    conf = config.DATA / "rclone" / "rclone.conf"
    assert conf.exists() and "hmcgdrive" not in conf.read_text()   # empty, not gone
    assert gdrive.state() == {"folder_id": folder, "repository": "019e-gdrive", "repository_short": "gD000001"}


def test_fold_without_a_client_asks_for_one(admin, house):
    gdrive.remove_client()
    r = section(admin, "system")
    assert "Off-host copy" in r.text and "How to make a Google client" in r.text
    assert 'name="client_id"' in r.text and "Connect Google Drive" not in r.text
    with pytest.raises(gdrive.Error, match="save a Google client first"):
        gdrive.start("mikolas", None)


def test_client_form_saves_refuses_and_never_echoes_the_secret(admin, house):
    gdrive.remove_client()
    r = admin.post("/_hmc/system/offsite", data={"action": "client_save", "client_id": "not-google",
                                                 "client_secret": "GOCSPX-secret-value"})
    assert r.status_code == 400 and "apps.googleusercontent.com" in r.text and not gdrive.available()
    r = admin.post("/_hmc/system/offsite", data={"action": "client_save", "client_secret": "GOCSPX-secret-value",
                                                 "client_id": " 99-own.apps.googleusercontent.com "})
    assert r.status_code == 200 and "Google client saved." in r.text
    r = admin.get("/_hmc/system/offsite?whole=1")
    assert "Connect Google Drive" in r.text
    assert "99-own.apps.googleusercontent.com" in r.text and "GOCSPX-secret-value" not in r.text
    assert gdrive.client() == ("99-own.apps.googleusercontent.com", "GOCSPX-secret-value")
    assert (config.DATA / "rclone" / "client.json").stat().st_mode & 0o777 == 0o600
    assert "GOCSPX-secret-value" not in section(admin, "system")
    r = admin.post("/_hmc/system/offsite", data={"action": "client_remove"})
    assert "Google client removed." in r.text and not gdrive.available()


def test_client_is_locked_while_connected(admin, house):
    gdrive.finish(dict(TOKEN), "mikolas", None)
    assert "client_id = 123-abc.apps.googleusercontent.com" in (config.DATA / "rclone" / "rclone.conf").read_text()
    for data in ({"action": "client_remove"},
                 {"action": "client_save", "client_id": "9.apps.googleusercontent.com", "client_secret": "GOCSPX-x1"}):
        r = admin.post("/_hmc/system/offsite", data=data)
        assert r.status_code == 400 and "Disconnect Google Drive before" in r.text
    assert gdrive.client()[0] == "123-abc.apps.googleusercontent.com"


def test_fold_connect_shows_the_code(admin, house, monkeypatch):
    monkeypatch.setattr(gdrive.threading, "Thread", lambda **kw: type("T", (), {"start": lambda s: None})())
    r = section(admin, "system")
    assert "Connect Google Drive" in r.text
    r = admin.post("/_hmc/system/offsite", data={"action": "connect"})
    assert r.status_code == 200 and "ABCD-EFGH" in r.text and "google.com/device" in r.text
    r = admin.post("/_hmc/system/offsite", data={"action": "cancel"})
    assert "Connect Google Drive" in r.text
    assert admin.post("/_hmc/system/offsite", data={"action": "nope"}).status_code == 400


def test_fold_connected_lists_schedules(admin, house):
    gdrive.finish(dict(TOKEN), "mikolas", None)
    r = section(admin, "system")
    assert "family@example.com" in r.text and "after its next run" in r.text and "Disconnect" in r.text
