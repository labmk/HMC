"""Passkeys at HMC sign-in (HMC#337, docs/architecture.md).

A software authenticator built from `cryptography` (ES256, attestation `none`) enrols and signs in
against the real routes. The cases are the ones the plan names: wrong RP ID and origin refused, the
sign-count rule with 0 exempt, a disabled account and a switched-off one refused with the epoch
bumped, a delete bumping the epoch, and the whole feature absent when no RP ID is set."""
import base64
import hashlib
import json
import os
import struct

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from conftest import ADMIN, ADMIN_PW, login, setup_admin

RP = "example.test"
HOST = "hmc.example.test"
ORIGIN = "https://hmc.example.test"
BOB, BOB_PW = "bob", "violet harbor maple stone"


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def unb64(txt: str) -> bytes:
    return base64.urlsafe_b64decode(txt + "=" * (-len(txt) % 4))


class Authenticator:
    """One software device: a P-256 key, a credential id and a counter."""

    def __init__(self, rp=RP, origin=ORIGIN, uv=True, counter=1):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.rp, self.origin, self.uv, self.counter = rp, origin, uv, counter
        self.user_handle = b""

    def _flags(self, attested=False):
        return 0x01 | (0x04 if self.uv else 0) | (0x40 if attested else 0)

    def _cose(self) -> bytes:
        n = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})

    def create(self, opts: dict) -> dict:
        self.user_handle = unb64(opts["user"]["id"])
        client = json.dumps({"type": "webauthn.create", "challenge": opts["challenge"],
                             "origin": self.origin, "crossOrigin": False}).encode()
        auth = (hashlib.sha256(self.rp.encode()).digest() + bytes([self._flags(True)])
                + struct.pack(">I", self.counter) + bytes(16) + struct.pack(">H", len(self.cred_id))
                + self.cred_id + self._cose())
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(client), "attestationObject": b64(att),
                             "transports": ["internal"]},
                "clientExtensionResults": {}}

    def get(self, opts: dict, counter=None, handle=None) -> dict:
        self.counter = self.counter + 1 if counter is None else counter
        client = json.dumps({"type": "webauthn.get", "challenge": opts["challenge"],
                             "origin": self.origin, "crossOrigin": False}).encode()
        auth = (hashlib.sha256(self.rp.encode()).digest() + bytes([self._flags()])
                + struct.pack(">I", self.counter))
        sig = self.key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        uh = self.user_handle if handle is None else handle
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(client), "authenticatorData": b64(auth),
                             "signature": b64(sig), "userHandle": b64(uh) if uh else None},
                "clientExtensionResults": {}}


@pytest.fixture
def pk(client, monkeypatch):
    """HMC reached as https://hmc.example.test with passkeys on at example.test; the admin set up."""
    from app import config
    monkeypatch.setattr(config, "ORIGIN", ORIGIN)
    monkeypatch.setenv("HMC_PASSKEY_RP_ID", RP)
    client.headers.update({"Host": HOST, "Origin": ORIGIN})
    setup_admin(client)
    return client


def enrol(c, auth=None, name="Phone"):
    auth = auth or Authenticator()
    r = c.post("/_hmc/passkeys/register/begin")
    assert r.status_code == 200, r.text
    r = c.post("/_hmc/passkeys/register/finish", json={"credential": auth.create(r.json()), "nickname": name})
    assert r.status_code == 200, r.text
    return auth


def sign_in(c, auth, **kw):
    """A fresh browser: no cookies. The response of login/finish."""
    c.cookies.clear()
    r = c.post("/_hmc/passkeys/login/begin")
    assert r.status_code == 200, r.text
    return c.post("/_hmc/passkeys/login/finish", json={"credential": auth.get(r.json(), **kw), "next": "/_hmc/people"})


def db_one(sql, *args):
    from app import db
    con = db.connect()
    try:
        return con.execute(sql, args).fetchone()
    finally:
        con.close()


def epoch(handle=ADMIN):
    return db_one("SELECT epoch FROM users WHERE handle=?", handle)[0]


def add_bob(c):
    from app import accounts, db
    con = db.connect()
    try:
        assert accounts.create(con, ADMIN, BOB, "Bob", BOB_PW, False) is None
    finally:
        con.close()


# --- the working path

def test_enrol_then_sign_in_with_nothing_typed(pk):
    login(pk)
    opts = pk.post("/_hmc/passkeys/register/begin").json()
    # UV required, discoverable, and the user handle is random bytes, never the person's name
    assert opts["authenticatorSelection"]["userVerification"] == "required"
    assert opts["authenticatorSelection"]["residentKey"] == "required"
    # P-256 offered last, still offered (HMC#564): EdDSA first, ES256 (-7) the fallback this
    # soft authenticator and iCloud Keychain use
    algs = [p["alg"] for p in opts["pubKeyCredParams"]]
    assert algs[0] == -8 and algs[-1] == -7 and algs.count(-7) == 1
    assert opts["rp"]["id"] == RP and len(unb64(opts["user"]["id"])) == 16
    assert ADMIN.encode() not in unb64(opts["user"]["id"])
    auth = Authenticator()
    r = pk.post("/_hmc/passkeys/register/finish", json={"credential": auth.create(opts), "nickname": "  My   phone "})
    assert r.status_code == 200
    row = db_one("SELECT * FROM passkeys")
    assert row["handle"] == ADMIN and row["nickname"] == "My phone" and row["transports"] == "internal"

    r = sign_in(pk, auth)
    assert r.status_code == 200 and r.json() == {"next": "/_hmc/people"}
    assert pk.get("/_hmc/account").status_code == 200       # the cookies it set are a session
    assert db_one("SELECT last_used FROM passkeys")[0] > 0
    assert db_one("SELECT 1 FROM audit WHERE action='login' AND target='passkey' AND actor=?", ADMIN)


def test_the_passphrase_still_signs_in_with_passkeys_on(pk):
    enrol(login(pk) and pk)
    pk.cookies.clear()
    r = pk.post("/_hmc/login", data={"user": ADMIN, "passphrase": ADMIN_PW}, follow_redirects=False)
    assert r.status_code == 303


def test_several_passkeys_per_account_and_the_same_device_twice_is_refused(pk):
    login(pk)
    a, b = enrol(pk, name="Phone"), enrol(pk, name="Laptop")
    assert db_one("SELECT COUNT(*) FROM passkeys")[0] == 2
    # the options exclude the devices already enrolled, so a second press cannot add the same one
    opts = pk.post("/_hmc/passkeys/register/begin").json()
    assert {c["id"] for c in opts["excludeCredentials"]} == {b64(a.cred_id), b64(b.cred_id)}
    r = pk.post("/_hmc/passkeys/register/finish", json={"credential": a.create(opts), "nickname": "again"})
    assert r.status_code == 409
    page = pk.get("/_hmc/account").text
    assert "Phone" in page and "Laptop" in page and "Add a passkey" in page


def test_rename_and_the_account_fold_lists_when_added_and_last_used(pk):
    login(pk)
    a = enrol(pk)
    pid = b64(a.cred_id)
    r = pk.post(f"/_hmc/passkeys/{pid}/rename", data={"nickname": "Kitchen iPad"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/_hmc/account?m=pk-renamed"
    page = pk.get("/_hmc/account").text
    assert "Kitchen iPad" in page and "last used never" in page
    assert pk.post(f"/_hmc/passkeys/{pid}/rename", data={"nickname": "  "}).status_code == 400


def test_a_challenge_is_single_use_and_expires(pk, monkeypatch):
    from app import passkeys
    login(pk)
    auth = enrol(pk)
    pk.cookies.clear()
    opts = pk.post("/_hmc/passkeys/login/begin").json()
    body = {"credential": auth.get(opts)}
    assert pk.post("/_hmc/passkeys/login/finish", json=body).status_code == 200
    pk.cookies.set("hm_pk", pk.cookies.get("hm_pk") or "x", path="/_hmc/passkeys/")
    # the same assertion again: the challenge was spent
    again = pk.post("/_hmc/passkeys/login/finish", json={"credential": auth.get(opts, counter=2)})
    assert again.status_code == 401
    # and one older than five minutes is refused
    pk.cookies.clear()
    opts = pk.post("/_hmc/passkeys/login/begin").json()
    real = passkeys.time.time
    monkeypatch.setattr(passkeys.time, "time", lambda: real() + passkeys.CHALLENGE_TTL + 1)
    r = pk.post("/_hmc/passkeys/login/finish", json={"credential": auth.get(opts, counter=3)})
    assert r.status_code == 401


# --- refused

def test_user_verification_is_required_at_both_ends(pk):
    login(pk)
    weak = Authenticator(uv=False)
    opts = pk.post("/_hmc/passkeys/register/begin").json()
    r = pk.post("/_hmc/passkeys/register/finish", json={"credential": weak.create(opts)})
    assert r.status_code == 400 and db_one("SELECT COUNT(*) FROM passkeys")[0] == 0
    auth = enrol(pk)
    auth.uv = False
    assert sign_in(pk, auth).status_code == 401


def test_a_wrong_rp_id_is_refused(pk):
    login(pk)
    opts = pk.post("/_hmc/passkeys/register/begin").json()
    r = pk.post("/_hmc/passkeys/register/finish", json={"credential": Authenticator(rp="other.test").create(opts)})
    assert r.status_code == 400
    auth = enrol(pk)
    auth.rp = "other.test"
    assert sign_in(pk, auth).status_code == 401


def test_a_wrong_origin_is_refused(pk):
    login(pk)
    opts = pk.post("/_hmc/passkeys/register/begin").json()
    evil = Authenticator(origin="https://evil.example.test")
    assert pk.post("/_hmc/passkeys/register/finish", json={"credential": evil.create(opts)}).status_code == 400
    auth = enrol(pk)
    auth.origin = "https://evil.example.test"
    assert sign_in(pk, auth).status_code == 401


def test_a_request_from_outside_the_rp_id_is_not_offered(pk):
    """A look-alike host, a bare IP and plain http all answer 404, as if the routes did not exist."""
    login(pk)
    assert "Add a passkey" in pk.get("/_hmc/account").text
    for host, origin in (("evilexample.test", "https://evilexample.test"),
                         ("192.168.1.9:8144", "http://192.168.1.9:8144"),
                         ("hmc.example.test", "http://hmc.example.test")):
        r = pk.post("/_hmc/passkeys/register/begin", headers={"Host": host, "Origin": origin})
        assert r.status_code == 404, (host, r.status_code)
        if host != HOST:      # a page has no Origin to look at: the scheme is HMC_ORIGIN's
            page = pk.get("/_hmc/account", headers={"Host": host}).text
            assert "Add a passkey" not in page and "passkey.js" not in page
    login_page = pk.get("/_hmc/login", headers={"Host": "evilexample.test"}).text
    assert "data-passkey-login" not in login_page


def test_an_unknown_credential_answers_like_a_bad_signature(pk):
    stranger = Authenticator()
    r = sign_in(pk, stranger)
    assert r.status_code == 401 and r.json() == {"error": "Could not sign you in.", "code": "signin_failed"}


def test_the_returned_user_handle_must_be_the_owners(pk):
    login(pk)
    auth = enrol(pk)
    assert sign_in(pk, auth, handle=os.urandom(16)).status_code == 401
    assert sign_in(pk, auth).status_code == 200      # and the right one still works


def test_failures_count_on_the_sign_in_throttle(pk):
    login(pk)
    auth = enrol(pk)
    codes = []
    for n in range(6):
        pk.cookies.clear()
        opts = pk.post("/_hmc/passkeys/login/begin").json()
        auth.rp = "other.test"
        codes.append(pk.post("/_hmc/passkeys/login/finish", json={"credential": auth.get(opts)}).status_code)
    assert codes[:3] == [401, 401, 401] and codes[-1] == 429
    assert db_one("SELECT failures FROM throttle WHERE handle=?", ADMIN)[0] >= 3


# --- the sign-count rule: refuse only when both are non-zero and it did not grow

@pytest.mark.parametrize("stored, presented, ok", [
    (5, 5, False), (5, 4, False), (5, 6, True),     # a real counter must grow
    (5, 0, True), (0, 7, True), (0, 0, True),       # 0 is exempt at both ends (synced passkeys)
])
def test_sign_count_rule(pk, stored, presented, ok):
    login(pk)
    auth = enrol(pk)
    from app import db
    con = db.connect()
    con.execute("UPDATE passkeys SET sign_count=?", (stored,))
    con.close()
    assert (sign_in(pk, auth, counter=presented).status_code == 200) is ok
    if ok and presented:
        assert db_one("SELECT sign_count FROM passkeys")[0] == presented


# --- accounts

def test_a_disabled_account_is_refused(pk):
    login(pk)
    add_bob(pk)
    pk.cookies.clear()
    login(pk, BOB, BOB_PW)
    auth = enrol(pk)
    login(pk)
    from app import accounts, db
    con = db.connect()
    assert accounts.update(con, ADMIN, BOB, disabled=True) is None
    con.close()
    assert sign_in(pk, auth).status_code == 401


def test_a_person_without_sign_in_is_refused(pk):
    """Defence in depth: a row marked as not signing in is refused even with a passkey on file."""
    login(pk)
    add_bob(pk)
    pk.cookies.clear()
    login(pk, BOB, BOB_PW)
    auth = enrol(pk)
    from app import db
    con = db.connect()
    con.execute("UPDATE users SET sign_in=0 WHERE handle=?", (BOB,))
    con.close()
    assert sign_in(pk, auth).status_code == 401


def test_admin_switch_off_refuses_keeps_rows_bumps_epoch_and_back_on_restores(pk):
    add_bob(pk)
    login(pk, BOB, BOB_PW)
    auth = enrol(pk)
    before = epoch(BOB)
    pk.cookies.clear()
    login(pk)
    r = pk.post(f"/_hmc/people/{BOB}/passkeys", data={"allow": "off"}, follow_redirects=False)
    assert r.status_code == 303
    assert epoch(BOB) == before + 1 and db_one("SELECT passkeys_off FROM users WHERE handle=?", BOB)[0] == 1
    assert db_one("SELECT COUNT(*) FROM passkeys")[0] == 1                    # the rows stay
    refused = sign_in(pk, auth)
    assert refused.status_code == 403 and "turned off" in refused.json()["error"]
    # it cannot enrol another either, and the Account fold says why instead of offering Add
    login(pk, BOB, BOB_PW)
    assert pk.post("/_hmc/passkeys/register/begin").status_code == 403
    assert "turned passkeys off" in pk.get("/_hmc/account").text
    pk.cookies.clear()
    login(pk)
    assert pk.post(f"/_hmc/people/{BOB}/passkeys", data={"allow": "on"}, follow_redirects=False).status_code == 303
    assert sign_in(pk, auth, counter=9).status_code == 200


def test_switch_off_is_the_admins_alone(pk):
    add_bob(pk)
    login(pk, BOB, BOB_PW)
    assert pk.post(f"/_hmc/people/{BOB}/passkeys", data={"allow": "off"}).status_code == 404
    login(pk)
    assert pk.post("/_hmc/people/nobody/passkeys", data={"allow": "off"}).status_code == 404
    assert pk.post(f"/_hmc/people/{BOB}/passkeys", data={"allow": "maybe"}).status_code == 404


def test_the_people_page_has_the_toggle_beside_the_passphrase_reset(pk):
    login(pk)
    page = pk.get("/_hmc/people").text
    assert "Turn passkeys off" in page
    pk.post(f"/_hmc/people/{ADMIN}/passkeys", data={"allow": "off"})
    assert "Allow passkeys" in pk.get("/_hmc/people").text      # the admin's own switch kept them signed in


def test_deleting_a_passkey_bumps_the_epoch_and_keeps_this_device_signed_in(pk):
    login(pk)
    a, b = enrol(pk), enrol(pk)
    before = epoch()
    r = pk.post(f"/_hmc/passkeys/{b64(a.cred_id)}/delete", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/_hmc/account?m=pk-removed"
    assert epoch() == before + 1 and db_one("SELECT COUNT(*) FROM passkeys")[0] == 1
    assert pk.get("/_hmc/account").status_code == 200
    # the last one goes too: the passphrase is the floor, nothing stops it
    assert pk.post(f"/_hmc/passkeys/{b64(b.cred_id)}/delete", follow_redirects=False).status_code == 303
    pk.cookies.clear()
    assert pk.post("/_hmc/login", data={"user": ADMIN, "passphrase": ADMIN_PW}, follow_redirects=False).status_code == 303
    assert sign_in(pk, a).status_code == 401                                  # and a removed one is gone


def test_a_person_cannot_remove_or_rename_someone_elses(pk):
    login(pk)
    a = enrol(pk)
    add_bob(pk)
    login(pk, BOB, BOB_PW)
    assert pk.post(f"/_hmc/passkeys/{b64(a.cred_id)}/delete").status_code == 404
    pk.post(f"/_hmc/passkeys/{b64(a.cred_id)}/rename", data={"nickname": "mine"})
    assert db_one("SELECT nickname FROM passkeys")[0] == "Phone"


def test_a_stranger_cannot_enrol(pk):
    pk.cookies.clear()
    assert pk.post("/_hmc/passkeys/register/begin").status_code == 401
    assert pk.post("/_hmc/passkeys/register/finish", json={}).status_code == 401


# --- offered

def test_the_login_page_offers_the_button_and_the_script(pk):
    page = pk.get("/_hmc/login").text
    assert "Sign in with a passkey" in page and "passkey." in page and f'data-rp="{RP}"' in page
    assert 'name="passphrase"' in page                                          # the form stays
    assert "hidden" in page.split("data-passkey-login")[1].split(">")[0]       # shown by the script only


def test_the_feature_is_absent_when_the_setting_is_empty(client, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "ORIGIN", ORIGIN)
    monkeypatch.delenv("HMC_PASSKEY_RP_ID", raising=False)
    client.headers.update({"Host": HOST, "Origin": ORIGIN})
    setup_admin(client)
    login(client)
    assert "passkey" not in client.get("/_hmc/login").text.lower()
    assert "passkey" not in client.get("/_hmc/account").text.lower()
    assert "passkey" not in client.get("/_hmc/people").text.lower()
    for path in ("/_hmc/passkeys/register/begin", "/_hmc/passkeys/register/finish",
                 "/_hmc/passkeys/login/begin", "/_hmc/passkeys/login/finish",
                 "/_hmc/passkeys/abc/rename", "/_hmc/passkeys/abc/delete", f"/_hmc/people/{ADMIN}/passkeys"):
        assert client.post(path, data={"allow": "off"}).status_code == 404, path


# --- the setting

def test_rp_id_must_be_the_origin_host_or_a_parent_with_the_dot(monkeypatch):
    from app import config, settings
    monkeypatch.setattr(config, "ORIGIN", "https://hmc.example.com")
    assert settings.check("auth.passkey_rp_id", "example.com") == "example.com"
    assert settings.check("auth.passkey_rp_id", " HMC.Example.com ") == "hmc.example.com"
    assert settings.check("auth.passkey_rp_id", "") == ""
    for bad in ("evilexample.com", "x.com/example.com", "other.com", "10.0.0.1", "a b", "sub.hmc.example.com"):
        with pytest.raises(ValueError):
            settings.check("auth.passkey_rp_id", bad)


def test_a_seed_that_does_not_fit_the_origin_is_ignored(monkeypatch):
    from app import config, settings
    monkeypatch.setattr(config, "ORIGIN", "https://hmc.example.com")
    monkeypatch.setenv("HMC_PASSKEY_RP_ID", "evilexample.com")
    assert settings.get("auth.passkey_rp_id") == ""
    monkeypatch.setenv("HMC_PASSKEY_RP_ID", "example.com")
    assert settings.get("auth.passkey_rp_id") == "example.com"


def test_covers_has_the_dot():
    from app import passkeys
    assert passkeys.covers("example.com", "example.com") and passkeys.covers("hmc.example.com", "example.com")
    assert not passkeys.covers("evilexample.com", "example.com") and not passkeys.covers("x.com", "")


def test_switch_as_json(pk):
    """HMC#554: the per-account switch for a native app. A member's off ends their sessions; the
    admin's own off answers a fresh token pair, which keeps working."""
    add_bob(pk)
    login(pk)
    assert pk.get(f"/_hmc/api/people/{BOB}").json()["passkeys"] is True
    before = epoch(BOB)
    r = pk.put(f"/_hmc/api/people/{BOB}/passkeys", json={"allowed": False})
    assert r.json() == {"handle": BOB, "passkeys": False} and epoch(BOB) == before + 1
    assert pk.get(f"/_hmc/api/people/{BOB}").json()["passkeys"] is False
    assert pk.put(f"/_hmc/api/people/{BOB}/passkeys", json={"allowed": "off"}).status_code == 400
    assert pk.put("/_hmc/api/people/nobody/passkeys", json={"allowed": True}).status_code == 404
    r = pk.put(f"/_hmc/api/people/{ADMIN}/passkeys", json={"allowed": False})
    tok = r.json()["access_token"]
    pk.cookies.clear()
    assert pk.get("/_hmc/api/people", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    login(pk, BOB, BOB_PW)
    assert pk.put(f"/_hmc/api/people/{BOB}/passkeys", json={"allowed": True}).status_code == 404
