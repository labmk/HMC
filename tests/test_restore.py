"""Restore from a snapshot before the first admin (HMC#34, docs/architecture.md, app/restore.py)."""
import base64
import hashlib
import shutil

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import accounts, backup, central, config, db, onboard, restore, settings, vault
from conftest import ADMIN, ADMIN_PW, login, setup_admin

KEY_OLD = bytes(range(32))          # synthetic keys, never a real one
KEY_NEW = bytes(range(32, 64))
SECRET = "sk-test-not-a-real-key"
CODE = "0a1b2c3d4e5f6789"


def _empty_again():
    """The same data folder, its database gone: a fresh HMC with the old backups/ in place."""
    for suffix in ("", "-wal", "-shm"):
        (config.DATA / f"hmc.sqlite{suffix}").unlink(missing_ok=True)
    db.init()
    con = db.connect()
    try:
        onboard.cutover(con)
    finally:
        con.close()


@pytest.fixture
def snap(client, monkeypatch):
    """A set-up HMC with a stored secret under KEY_OLD, snapshotted, then emptied."""
    monkeypatch.setattr(config, "SECRETS_KEY", KEY_OLD)
    setup_admin(client)
    con = db.connect()
    try:
        con.execute("INSERT INTO refs(id, kind, secret_fp, secret_enc, updated_at) VALUES (?,?,?,?,?)",
                    ("llm/openai", "secret", central.fp(SECRET), vault.seal("llm/openai", SECRET), 0))
        con.execute("INSERT INTO settings(key, value, at, by) VALUES ('net.local_hosts', '192.0.2.10', 0, 'system')")
    finally:
        con.close()
    assert not list((config.DATA / "backups").glob("*.sqlite"))   # none before the first admin
    name = backup.snapshot()
    client.cookies.clear()
    _empty_again()
    return name


def _key(k):
    return base64.b64encode(k).decode()


def test_setup_page_offers_restore(client):
    assert 'href="/_hmc/setup/restore"' in client.get("/_hmc/setup").text
    r = client.get("/_hmc/setup/restore")
    assert r.status_code == 200 and "Restore HMC" in r.text


def test_restore_from_backups_signs_in_as_the_old_admin_and_keeps_secrets(client, snap, monkeypatch):
    monkeypatch.setattr(config, "SECRETS_KEY", KEY_NEW)
    assert snap in client.get("/_hmc/setup/restore").text
    r = client.post("/_hmc/setup/restore", data={"snapshot": snap, "secrets_key": _key(KEY_OLD)})
    assert r.status_code == 200 and "Restored" in r.text, r.text
    assert ADMIN in r.text and "1 of 1 opened" in r.text
    login(client)
    con = db.connect()
    try:
        assert central.stored_state(central.get_ref(con, "llm/openai")) == "stored"   # resealed under KEY_NEW
        assert "192.0.2.10" not in settings.local_hosts() and "127.0.0.1" in settings.local_hosts()
        assert onboard.step(con) == "policy"
        assert onboard.advance(con, ADMIN, "policy") == "sizing"   # household, alarm, AI came back
        assert onboard.advance(con, ADMIN, "sizing") == "apps"     # the host is new: sizing again
        assert onboard.advance(con, ADMIN, "apps") == "done"
    finally:
        con.close()
    # Closed once an admin exists.
    assert client.get("/_hmc/setup/restore", follow_redirects=False).status_code == 303
    r = client.post("/_hmc/setup/restore", data={"snapshot": snap})
    assert r.status_code == 409


def test_the_old_key_is_taken_as_its_whole_line_too():
    assert restore.key_from(f"HMC_SECRETS_KEY={_key(KEY_OLD)}\n") == KEY_OLD == restore.key_from(_key(KEY_OLD))


def test_without_the_old_key_secrets_are_typed_again(client, snap, monkeypatch):
    monkeypatch.setattr(config, "SECRETS_KEY", KEY_NEW)
    r = client.post("/_hmc/setup/restore", data={"snapshot": snap})
    assert "0 of 1 opened" in r.text
    con = db.connect()
    try:
        assert central.stored_state(central.get_ref(con, "llm/openai")) == "not-stored-yet"
    finally:
        con.close()


def test_upload_is_restored(client, snap, tmp_path_factory):
    copy = tmp_path_factory.mktemp("up") / "hmc-old.sqlite"
    shutil.copy(config.DATA / "backups" / snap, copy)
    (config.DATA / "backups" / snap).unlink()
    with open(copy, "rb") as f:
        r = client.post("/_hmc/setup/restore", files={"file": ("hmc-old.sqlite", f, "application/octet-stream")})
    assert r.status_code == 200 and "Restored" in r.text, r.text
    login(client)
    assert not list(config.DATA.glob(".restore-*"))


@pytest.mark.parametrize("content,words", [
    (b"not a database at all", "not an SQLite file"),
    (None, "not an HMC snapshot"),
])
def test_refused_file_changes_nothing(client, content, words):
    import sqlite3
    path = config.DATA / "backups"
    path.mkdir(exist_ok=True)
    bad = path / "hmc-20260101.sqlite"
    if content is None:
        sqlite3.connect(bad).execute("CREATE TABLE other(x)").connection.close()
    else:
        bad.write_bytes(content)
    r = client.post("/_hmc/setup/restore", data={"snapshot": bad.name})
    assert r.status_code == 400 and words in r.text, r.text
    con = db.connect()
    try:
        assert not accounts.has_admin(con)
    finally:
        con.close()


def test_snapshot_without_admin_is_refused(client, snap):
    import sqlite3
    path = config.DATA / "backups" / snap
    con = sqlite3.connect(path)
    con.execute("UPDATE users SET disabled=1")
    con.commit()
    con.close()   # checkpointed into the file: a snapshot is read as immutable
    r = client.post("/_hmc/setup/restore", data={"snapshot": snap})
    assert r.status_code == 400 and "no enabled administrator" in r.text


def test_name_is_never_a_path(client, snap):
    r = client.post("/_hmc/setup/restore", data={"snapshot": "../hmc.sqlite"})
    assert r.status_code == 400 and "No such snapshot" in r.text


def test_setup_code_is_required_and_spent(client, snap):
    (config.DATA / "setup-code").write_text(hashlib.sha256(CODE.encode()).hexdigest())
    r = client.post("/_hmc/setup/restore", data={"snapshot": snap, "code": "ffffffffffffffff"})
    assert r.status_code == 403
    r = client.post("/_hmc/setup/restore", data={"snapshot": snap, "code": CODE})
    assert r.status_code == 200, r.text
    assert not (config.DATA / "setup-code").exists()


def test_headless(client, snap):
    (config.DATA / "setup-code").write_text(hashlib.sha256(CODE.encode()).hexdigest())
    r = client.post("/_hmc/setup/restore/api", json={"snapshot": snap, "code": "nope"})
    assert r.status_code == 403
    r = client.post("/_hmc/setup/restore/api", json={"snapshot": snap, "code": CODE, "secrets_key": "short"})
    assert r.status_code == 400 and "32 bytes" in r.json()["error"]
    r = client.post("/_hmc/setup/restore/api", json={"snapshot": snap, "code": CODE})
    assert r.status_code == 201, r.text
    assert r.json()["admins"] == [ADMIN] and r.json()["next"] == "policy"
    login(client, ADMIN, ADMIN_PW)
    r = client.post("/_hmc/setup/restore/api", json={"snapshot": snap})
    assert r.status_code == 409


def test_first_admin_after_restore_is_refused(client, snap):
    client.post("/_hmc/setup/restore", data={"snapshot": snap})
    r = client.post("/_hmc/setup", data={"handle": "other", "display": "", "passphrase": "x" * 16})
    assert r.status_code == 409


def test_signing_key_lost_names_the_apps_that_trust_the_old_one(client, snap):
    """HMC#157: a snapshot restored without keys/ gets a new signing key; an app deployed under
    the old one is named, one deployed under this one is not."""
    import json
    from app import tokens
    kid = tokens.load_signer().kid
    src = config.DATA / "backups" / snap
    s = __import__("sqlite3").connect(src)
    for app, k in (("hmold", "0000000000000000"), ("hmnow", kid)):
        s.execute("INSERT INTO app_ops(app, manifest) VALUES (?, ?)",
                  (app, json.dumps({"env": {"HMX_HMC_JWKS": json.dumps({"keys": [{"kid": k}]})}})))
    s.commit()
    s.close()
    (config.DATA / "setup-code").write_text(hashlib.sha256(CODE.encode()).hexdigest())
    r = client.post("/_hmc/setup/restore/api", json={"snapshot": snap, "code": CODE})
    assert r.status_code == 201, r.text
    assert r.json()["untrusted"] == ["hmold"]
