"""docs/architecture.md (app/offsite.py): S3, SFTP and MEGA beside Google Drive, rclone.conf
joined from one section per remote, and the table that says which schedule is copied where."""
import base64
import stat

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app import web  # noqa: F401  (first: the import order the module cycle needs)
from app import config, db, gdrive, offsite, ops, services
from test_gdrive import TOKEN, Zerobyte, house  # noqa: F401  (the fixture)
from conftest import section

S3 = {"endpoint": "https://s3.example.test/", "bucket": "hmc-copies", "access_key_id": "K005abc",
      "secret_access_key": "s3-secret-value"}
SFTP = {"host": "u1.example.test", "port": "23", "user": "u1", "path": "hmc-backup",
        "known_hosts": "[u1.example.test]:23 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"}
MEGA = {"mega_user": "backup@example.com", "mega_password": "mega-pass-value"}


class ZB(Zerobyte):
    """The gdrive fake, with a repository per name, DELETE, and a restic init that can refuse."""

    def __init__(self):
        super().__init__()
        self.exists = set()          # names whose remote already holds a restic repository
        self.refuse = ""             # an error every POST answers with
        self.snaps = []              # the on-site repository's snapshots

    def __call__(self, con, svc, method, path, body=None, timeout=None):
        if (method, path) == ("POST", "api/v1/repositories"):
            self.calls.append((method, path, body))
            if self.refuse:
                raise services.Step(self.refuse)
            if body["name"] in self.exists and not body["config"]["isExistingRepository"]:
                raise services.Step("config file already exists")
            n = len(self.repos)
            r = {"id": f"019e-{body['name']}", "shortId": f"sh{n:06d}", "name": body["name"], "config": body["config"]}
            self.repos.append(r)
            return {"message": "created", "repository": r}
        if method == "GET" and path == "api/v1/repositories/onsite/snapshots":
            return self.snaps
        if method == "DELETE" and path.startswith("api/v1/repositories/"):
            self.calls.append((method, path, body))
            self.repos = [r for r in self.repos if r["shortId"] != path.rsplit("/", 1)[1]]
            return {"message": "Repository deleted"}
        return super().__call__(con, svc, method, path, body, timeout)


class Run:
    """The agent's `run` of rclone in zerobyte's image: a login that answers with a session, or
    refuses (`refuse`: rclone's stderr). `asked` keeps each config rclone was given."""

    def __init__(self, real):
        self.asked, self.refuse, self.real = [], "", real

    def __call__(self, who, verb, app=None, **a):
        if verb != "run":
            return self.real(who, verb, app, **a)
        assert app == "bckp" and a["argv"][:2] == ["sh", "-c"]
        self.asked.append(a["stdin"])
        if self.refuse:
            return {"app": app, "exit": 3, "stdout": "", "stderr": self.refuse}
        return {"app": app, "exit": 0, "stdout": "session_id = sess-synthetic\nmaster_key = mk-synthetic\n",
                "stderr": ""}


@pytest.fixture
def zb(house, monkeypatch):
    z = ZB()
    monkeypatch.setattr(services, "_zb", z)
    z.run = Run(offsite.agent.call)
    monkeypatch.setattr(offsite.agent, "call", z.run)
    return z


def _con():
    return db.connect()


def test_obscure_is_rclones():
    o = offsite.obscure("synthetic pass")
    raw = base64.urlsafe_b64decode(o + "=" * (-len(o) % 4))
    dec = Cipher(algorithms.AES(offsite._OBSCURE_KEY), modes.CTR(raw[:16])).decryptor()
    assert dec.update(raw[16:]) + dec.finalize() == b"synthetic pass"
    assert offsite.obscure("synthetic pass") != o          # a fresh IV each time


def test_s3_connects_on_every_schedule_and_keeps_no_secret(zb):
    line = offsite.connect("s3", dict(S3), "mikolas", None)
    assert "S3-compatible connected: 2 schedule(s)" in line
    post = [c for c in zb.calls if c[0] == "POST"][-1][2]
    assert post["config"] == {"backend": "s3", "endpoint": "https://s3.example.test", "bucket": "hmc-copies",
                              "accessKeyId": "K005abc", "secretAccessKey": "s3-secret-value",
                              "isExistingRepository": False}
    assert {"repositoryId": "019e-hmc-s3", "enabled": True} in zb.mirrors["KdsczRRP"]
    assert {"repositoryId": "019e-other", "enabled": False} in zb.mirrors["KdsczRRP"]   # not ours, kept
    saved = (config.DATA / "rclone" / "s3.json").read_text()
    assert "s3-secret-value" not in saved and offsite.connected("s3")
    with pytest.raises(gdrive.Error, match="already connected"):
        offsite.connect("s3", dict(S3), "mikolas", None)


def test_reconnect_reuses_the_copies_already_there(zb):
    zb.exists.add("hmc-s3")
    offsite.connect("s3", dict(S3), "mikolas", None)
    assert [c[2]["config"]["isExistingRepository"] for c in zb.calls if c[0] == "POST"] == [False, True]


def test_refused_init_shows_the_first_error_and_saves_nothing(zb):
    zb.refuse = "Fatal: unable to open config file: Access Denied"
    with pytest.raises(gdrive.Error, match="Access Denied"):
        offsite.connect("s3", dict(S3), "mikolas", None)
    assert not offsite.connected("s3") and zb.mirrors["xpi5D6Vp"] == []


@pytest.mark.parametrize("bad, msg", [({"endpoint": "s3.example.test"}, "endpoint is a URL"),
                                       ({"bucket": "Bad_Bucket"}, "bucket name"),
                                       ({"secret_access_key": ""}, "both needed")])
def test_s3_form_is_checked_before_zerobyte_is_called(zb, bad, msg):
    with pytest.raises(gdrive.Error, match=msg):
        offsite.connect("s3", {**S3, **bad}, "mikolas", None)
    assert not [c for c in zb.calls if c[0] == "POST"]


def test_sftp_uses_hmcs_own_key_and_pins_the_host(zb):
    pub = offsite.sftp_public()
    assert pub.startswith("ssh-ed25519 ") and pub == offsite.sftp_public()       # made once
    assert stat.S_IMODE((config.DATA / "rclone" / offsite.SFTP_KEY).stat().st_mode) == 0o600
    offsite.connect("sftp", dict(SFTP), "mikolas", None)
    cfg = [c for c in zb.calls if c[0] == "POST"][-1][2]["config"]
    assert cfg["privateKey"].startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert cfg["port"] == 23 and cfg["skipHostKeyCheck"] is False and cfg["knownHosts"].startswith("[u1.example.test]:23")
    assert offsite.state("sftp")["host_key"] is True


def test_sftp_without_a_host_key_skips_the_check(zb):
    offsite.connect("sftp", {**SFTP, "known_hosts": "", "port": ""}, "mikolas", None)
    cfg = [c for c in zb.calls if c[0] == "POST"][-1][2]["config"]
    assert cfg["skipHostKeyCheck"] is True and "knownHosts" not in cfg and cfg["port"] == 22
    con = _con()
    try:
        offsite.disconnect(con, "sftp", "mikolas")
    finally:
        con.close()
    with pytest.raises(gdrive.Error, match="known_hosts line"):
        offsite.connect("sftp", {**SFTP, "known_hosts": "not a key"}, "mikolas", None)


def test_mega_joins_drive_in_rclone_conf_and_leaves_with_its_repository(zb):
    gdrive.finish(dict(TOKEN), "mikolas", None)
    offsite.connect("mega", dict(MEGA), "mikolas", None)
    conf = (config.DATA / "rclone" / "rclone.conf").read_text()
    assert "[hmcgdrive]" in conf and "[hmcmega]" in conf and "user = backup@example.com" in conf
    assert "mega-pass-value" not in conf
    assert "session_id = sess-synthetic" in conf and "master_key = mk-synthetic" in conf and "2fa" not in conf
    assert "2fa" not in zb.run.asked[0]                  # no code: a plain login, its session kept
    cfg = [c for c in zb.calls if c[0] == "POST"][-1][2]["config"]
    assert cfg == {"backend": "rclone", "remote": "hmcmega", "path": "HMC backup/restic", "isExistingRepository": False}
    con = _con()
    try:
        line = offsite.disconnect(con, "mega", "mikolas")
    finally:
        con.close()
    assert "off 2 schedule(s)" in line
    assert not any(r["name"] == "hmc-mega" for r in zb.repos)
    conf = (config.DATA / "rclone" / "rclone.conf").read_text()
    assert "[hmcgdrive]" in conf and "hmcmega" not in conf
    assert offsite.state("mega") == {"user": "backup@example.com", "two_step": False}                 # prefills a reconnect
    assert all(m["repositoryId"] != "019e-hmc-mega" for ms in zb.mirrors.values() for m in ms)


def test_mega_refused_drops_its_section(zb):
    zb.refuse = "Fatal: couldn't login: Object (typically, node or user) not found"
    with pytest.raises(gdrive.Error):
        offsite.connect("mega", dict(MEGA), "mikolas", None)
    assert "hmcmega" not in (config.DATA / "rclone" / "rclone.conf").read_text()


def test_mega_two_step_code_is_used_once_and_never_kept(zb):
    offsite.connect("mega", {**MEGA, "mega_code": "123 456"}, "mikolas", None)
    assert "2fa = 123456" in zb.run.asked[0] and "mega-pass-value" not in zb.run.asked[0]
    conf = (config.DATA / "rclone" / "rclone.conf").read_text()
    assert "session_id = sess-synthetic" in conf and "2fa" not in conf and "123456" not in conf
    assert offsite.state("mega")["two_step"] is True


def test_mega_login_refused_says_why_and_writes_nothing(zb):
    zb.run.refuse = "Failed to create file system: couldn't login: Multi-factor authentication required"
    with pytest.raises(gdrive.Error, match="Multi-factor.*needs the code"):
        offsite.connect("mega", dict(MEGA), "mikolas", None)
    with pytest.raises(gdrive.Error, match="6 digits"):
        offsite.connect("mega", {**MEGA, "mega_code": "12ab"}, "mikolas", None)
    assert not [c for c in zb.calls if c[0] == "POST"]             # zerobyte never asked
    conf = config.DATA / "rclone" / "rclone.conf"
    assert not conf.exists() or "hmcmega" not in conf.read_text()


def test_the_table_decides_which_schedule_goes_where(zb):
    gdrive.finish(dict(TOKEN), "mikolas", None)
    offsite.connect("s3", dict(S3), "mikolas", None)
    con = _con()
    try:
        # hmtree only to S3, hmc only to Drive
        line = offsite.set_schedules(con, {"m-KdsczRRP-s3": "1", "m-xpi5D6Vp-gdrive": "1"}, "mikolas")
        assert line == "Off-host copies saved: 2 schedule(s) changed"
        assert zb.mirrors["KdsczRRP"] == [{"repositoryId": "019e-other", "enabled": False},
                                          {"repositoryId": "019e-hmc-s3", "enabled": True}]
        assert zb.mirrors["xpi5D6Vp"] == [{"repositoryId": "019e-gdrive", "enabled": True}]
        assert offsite.set_schedules(con, {"m-KdsczRRP-s3": "1", "m-xpi5D6Vp-gdrive": "1"}, "mikolas") == "Nothing changed"
        row = con.execute("SELECT detail FROM audit WHERE action='backup.offsite.schedules'").fetchone()
        assert "hmtree: S3-compatible" in row["detail"] and "hmc: Google Drive" in row["detail"]
    finally:
        con.close()


def test_fold_shows_the_table_and_every_target(admin, zb):
    whole = lambda: admin.get("/_hmc/system/offsite?whole=1").text     # the page itself is filled in later
    r = section(admin, "system")
    for t in ("Google Drive", "S3-compatible", "SFTP", "MEGA", "ssh-ed25519 ", "Two-step code"):
        assert t in r.text
    assert 'name="m-' not in r.text
    r = admin.post("/_hmc/system/offsite", data={"action": "connect", "target": "s3", **S3})
    assert r.status_code == 200 and "S3-compatible connected" in r.text and "s3-secret-value" not in r.text
    assert 'name="m-KdsczRRP-s3" value="1" checked' in whole() and "after its next run" in whole()
    r = admin.post("/_hmc/system/offsite", data={"action": "schedules", "m-xpi5D6Vp-s3": "1"})
    assert "1 schedule(s) changed" in r.text and 'name="m-KdsczRRP-s3" value="1" aria' in whole()
    r = admin.post("/_hmc/system/offsite", data={"action": "connect", "target": "s3", **S3})
    assert r.status_code == 400 and "already connected" in r.text
    r = admin.post("/_hmc/system/offsite", data={"action": "disconnect", "target": "s3"})
    assert "S3-compatible disconnected" in r.text and 'name="m-' not in whole()
    assert 'value="hmc-copies"' in whole()                                      # prefilled again
    r = admin.post("/_hmc/system/offsite", data={"action": "connect", "target": "s3", **S3, "bucket": "X"})
    assert r.status_code == 400 and "bucket name" in r.text


GB = 1024 ** 3


def _sized(zb):
    """Both schedules in one on-site repository; hmtree's newest snapshot is 2 GB, hmc's 1 GB."""
    for b in zb.backups:
        b["repository"] = {"shortId": "onsite"}
    zb.snaps = [{"tags": ["KdsczRRP"], "time": 1, "size": 5 * GB}, {"tags": ["KdsczRRP"], "time": 3, "size": 2 * GB},
                {"tags": ["xpi5D6Vp"], "time": 2, "size": GB}]


def test_sizes_come_from_each_schedules_newest_snapshot_and_sum_per_target(admin, zb):
    _sized(zb)
    offsite.connect("s3", dict(S3), "mikolas", None)
    con = _con()
    try:
        offsite.set_schedules(con, {"m-KdsczRRP-s3": "1"}, "mikolas")
        r = offsite.report(con)
    finally:
        con.close()
    assert {row["name"]: row["size"] for row in r["rows"]} == {"hmtree": 2 * GB, "hmc": GB}
    assert r["planned"] == {"s3": 2 * GB}
    page = section(admin, "system")
    assert "<th>Size</th>" in page and '<td class="num">2.0&nbsp;GB</td>' in page
    assert '<tfoot><tr><th>Ticked</th><td></td><td class="num">2.0&nbsp;GB</td>' in page


def _watched(zb, task, since=1000):
    offsite.connect("s3", dict(S3), "mikolas", None)
    con = _con()
    try:
        offsite.set_schedules(con, {"m-KdsczRRP-s3": "1"}, "mikolas")
        for m in zb.mirrors["KdsczRRP"]:
            m |= {"lastSyncTask": task, "createdAt": since * 1000}
        offsite.watch(con, now=2000)
    finally:
        con.close()


def test_a_failed_copy_is_a_red_item_and_a_zero_metric(zb):
    from app import attention, metrics
    _watched(zb, {"status": "failed", "error": "Save(<lock/x>) ... upload: Request over quota", "finishedAt": 1500000})
    con = _con()
    try:
        found = [i for i in attention.items(con, now=2000) if i["key"].startswith("offsite:")]
        expo = metrics.render(con, now=2000)
    finally:
        con.close()
    assert [(i["key"], i["severity"]) for i in found] == [("offsite:hmtree/s3", "red")]
    assert "over quota" in found[0]["text"] and "lock" not in found[0]["text"]
    assert (found[0]["subject"], found[0]["status"]) == ("hmtree", "Off-host copy failing")   # HMC#332
    assert "over quota" in found[0]["reason"]
    assert 'hmc_offsite_ok{schedule="hmtree",target="s3"} 0' in expo


def test_a_copy_that_succeeded_is_quiet_until_it_goes_stale(zb):
    from app import metrics
    _watched(zb, {"status": "succeeded", "finishedAt": 1900 * 1000})
    assert offsite.attention_items(2000) == []
    con = _con()
    try:
        assert 'hmc_offsite_ok{schedule="hmtree",target="s3"} 1' in metrics.render(con, now=2000)
    finally:
        con.close()
    later = 1900 + offsite.STALE_AFTER + 3600
    assert "has not succeeded for 49 hours" in offsite.attention_items(later)[0]["text"]


def test_a_copy_that_never_ran_counts_from_when_it_was_ticked(zb):
    _watched(zb, {}, since=1000)
    assert offsite.attention_items(2000) == []
    assert "since it was ticked" in offsite.attention_items(1000 + offsite.STALE_AFTER + 1)[0]["text"]


def test_a_failed_look_keeps_the_previous_answer(zb):
    _watched(zb, {"status": "failed", "error": "x", "finishedAt": 1})
    zb.refuse = "zerobyte down"

    def down(*a, **k):
        raise services.Step("zerobyte down")
    services._zb, real = down, services._zb
    try:
        con = _con()
        try:
            offsite.watch(con, now=3000)
        finally:
            con.close()
    finally:
        services._zb = real
    assert [c["name"] for c in offsite.WATCH["copies"]] == ["hmtree"]


def test_the_rule_alerts_on_the_worst_copy():
    r = services.offsite_rule("prom")
    assert r["uid"] == "hmc-offsite-copy" and r["data"][0]["model"]["expr"] == "min(hmc_offsite_ok)"
    assert r["noDataState"] == "OK" and r["data"][2]["model"]["conditions"][0]["evaluator"] == {"type": "lt", "params": [1]}


def test_recreate_makes_megas_repository_again_for_the_schedules_that_copied(admin, zb):
    offsite.connect("mega", dict(MEGA), "mikolas", None)
    con = _con()
    try:
        offsite.set_schedules(con, {"m-KdsczRRP-mega": "1"}, "mikolas")
        line = offsite.recreate(con, "mega", "mikolas")
    finally:
        con.close()
    assert line.startswith("MEGA: repository made again, 1 schedule(s)")
    init = [c for c in zb.calls if c[0] == "POST"][-1][2]
    assert init["config"]["isExistingRepository"] is False and init["name"] == "hmc-mega"
    assert sum(c[:2] == ("POST", "api/v1/repositories") for c in zb.calls) == 2            # connect, recreate
    assert [m["repositoryId"] for m in zb.mirrors["KdsczRRP"] if m["enabled"]] == ["019e-hmc-mega"]
    assert zb.mirrors["xpi5D6Vp"] == []
    assert "[hmcmega]" in (config.DATA / "rclone" / "rclone.conf").read_text()   # no password asked
    assert "Re-create repository" in section(admin, "system")
    zb.exists.add("hmc-mega")                       # pressed again: the repository is there
    con = _con()
    try:
        assert "repository opened again, its copies kept" in offsite.recreate(con, "mega", "mikolas")
    finally:
        con.close()
    with pytest.raises(offsite.Error, match="disconnect and connect again"):
        offsite.recreate(None, "s3", "mikolas")


def test_a_repository_gone_from_the_target_says_so():
    c = {"status": "failed", "error": "Fatal: unable to open config file\nIs there a repository at the following "
                                       "location?\nrclone:hmcmega:HMC backup/restic", "at": 1}
    assert "gone from the target" in offsite.problem(c, 2) and "rclone:" not in offsite.problem(c, 2)


def test_any_other_failure_gives_its_own_last_line_not_a_pointer():
    c = {"status": "failed", "at": 1, "error": "rclone: copy\nFatal: unable to save snapshot: "
                                                "https://u:pw@g.mega.example/x: 429 Too Many Requests.\n"}
    why = offsite.problem(c, 2)
    assert why == "failed: Fatal: unable to save snapshot: https://g.mega.example/x: 429 Too Many Requests"
    assert offsite.problem({"status": "failed", "at": 1, "error": ""}, 2) == "failed: no reason was given"


def test_a_copy_another_host_made_is_opened_with_its_password_and_never_mirrored(admin, zb):
    """docs/architecture.md: the restore host opens the copy, and writes nothing to it."""
    gdrive.put_remote("hmcmega", "[hmcmega]\ntype = mega\nuser = backup@example.com\npass = x\n"
                                 "session_id = sess-synthetic\nmaster_key = mk-synthetic\n")
    line = offsite.connect("mega", {"restic_password": "kit-restic-synthetic"}, "mikolas", None)
    assert line.startswith("MEGA opened:") and zb.run.asked == []                   # no login, no code
    body = [c for c in zb.calls if c[:2] == ("POST", "api/v1/repositories")][-1][2]
    assert body["config"]["isExistingRepository"] is True and body["config"]["customPassword"] == "kit-restic-synthetic"
    assert all(m["repositoryId"] != "019e-hmc-mega" for ms in zb.mirrors.values() for m in ms)
    st = offsite.state("mega")
    assert st["opened"] and st["user"] == "backup@example.com" and "kit-restic-synthetic" not in str(st)
    con = _con()
    try:
        offsite.disconnect(con, "mega", "mikolas")
    finally:
        con.close()
    assert 'name="restic_password"' in section(admin, "system")           # the form, for a disaster


# --- docs/architecture.md: restore from an opened copy -----------------------------------

def _opened(zb, monkeypatch, snaps, task=None):
    """A MEGA copy opened with its restic password, its snapshots, and zerobyte's restore task.
    The shapes are zerobyte 0.43's, read on homesrv 2026-10-20 (ward from the MEGA copy)."""
    offsite._save("mega", {"repository": "019e-hmc-mega", "repository_short": "tGN5YtWH",
                           "connected_at": 1, "by": "mikolas", "opened": True})
    real, posted = services._zb, []

    def fake(con, svc, method, path, body=None, timeout=None):
        if path == "api/v1/repositories/tGN5YtWH/snapshots":
            return snaps
        if method == "POST" and path == "api/v1/repositories/tGN5YtWH/restore":
            posted.append(body)
            return {"restoreId": "01a15896", "status": "started"}
        if path == "api/v1/tasks/01a15896":
            return task.pop(0) if len(task) > 1 else task[0]
        return real(con, svc, method, path, body, timeout)
    monkeypatch.setattr(services, "_zb", fake)
    return posted


def _snap(sid, t, path):
    return {"short_id": sid, "time": t * 1000, "paths": [path], "size": 8491159, "tags": ["kvnhSysh"]}


def test_restorable_is_the_newest_snapshot_per_app_of_an_opened_copy(zb, monkeypatch):
    _opened(zb, monkeypatch, [_snap("aaaa1111", 100, "/host_root/data/ward"),
                              _snap("bbbb2222", 200, "/host_root/data/ward"),
                              _snap("cccc3333", 150, "/host_root/srv/hm/data/hmtree"),  # another root
                              _snap("dddd4444", 300, "/host_root/etc"),            # names no app dir
                              _snap("eeee5555", 300, "/host_root/data/ward/data")])
    con = _con()
    try:
        got = offsite.restorable(con)
    finally:
        con.close()
    assert got == {"ward": {"kind": "mega", "repo": "tGN5YtWH", "snapshot": "bbbb2222", "time": 200, "size": 8491159},
                   "hmtree": {"kind": "mega", "repo": "tGN5YtWH", "snapshot": "cccc3333", "time": 150,
                              "size": 8491159}}


def test_a_copy_this_host_mirrors_to_offers_no_restore(zb, monkeypatch):
    _opened(zb, monkeypatch, [_snap("bbbb2222", 200, "/host_root/data/ward")])
    offsite._save("mega", {**offsite.state("mega"), "opened": False})
    con = _con()
    try:
        assert offsite.restorable(con) == {}
    finally:
        con.close()


def _with_restore_mount():
    con = _con()
    try:
        m = ops.settings(con, "bckp")["manifest"]
        m["host"]["paths"].append({"path": "/data/restore", "mount": "/host_data/restore", "readonly": False})
        ops.save_settings(con, "bckp", manifest=m)
    finally:
        con.close()


PICK = {"kind": "mega", "repo": "tGN5YtWH", "snapshot": "4c318a92", "time": 200, "size": 8491159}


def test_restore_into_lands_in_zerobytes_restore_mount_and_waits(zb, monkeypatch):
    _with_restore_mount()
    posted = _opened(zb, monkeypatch, [], [{"status": "queued"}, {"status": "running"}, {
        "status": "succeeded", "result": {"kind": "restore", "result": {"files_restored": 352}}}])
    monkeypatch.setattr(offsite.time, "time", lambda: 1792487592)
    slept = []
    con = _con()
    try:
        name = offsite.restore_into(con, "ward", PICK, "mikolas", sleep=slept.append)
        row = con.execute("SELECT detail FROM audit WHERE action='backup.offsite.restore'").fetchone()
    finally:
        con.close()
    assert name == "hmc-ward-1792487592" and len(slept) == 2
    assert posted == [{"snapshotId": "4c318a92", "targetPath": "/host_data/restore/hmc-ward-1792487592",
                       "excludeXattr": ["security.*"]}]
    assert row["detail"] == "MEGA snapshot 4c318a92: 352 file(s)"


def test_a_failed_restore_says_why(zb, monkeypatch):
    _with_restore_mount()
    _opened(zb, monkeypatch, [], [{"status": "failed", "error": "Fatal: wrong password or no key found"}])
    con = _con()
    try:
        with pytest.raises(gdrive.Error, match="restore of ward failed: Fatal: wrong password"):
            offsite.restore_into(con, "ward", PICK, "mikolas", sleep=lambda s: None)
    finally:
        con.close()


def test_no_writable_restore_mount_is_refused_before_zerobyte_is_asked(zb, monkeypatch):
    posted = _opened(zb, monkeypatch, [], [{"status": "succeeded"}])
    con = _con()
    try:
        with pytest.raises(gdrive.Error, match="no writable mount of /data/restore"):
            offsite.restore_into(con, "ward", PICK, "mikolas", sleep=lambda s: None)
    finally:
        con.close()
    assert posted == []
