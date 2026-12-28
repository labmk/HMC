"""The native apps' sign-in (docs/architecture.md, hmobile#182).

A: the web hand-off with PKCE. B: the native passkey API, with the software authenticator from
test_passkeys at the origin iOS uses for a native ceremony (`https://<rp id>`). C: discovery and
the association file."""
import base64
import hashlib
import os
from urllib.parse import parse_qs, urlsplit

import pytest

from conftest import ADMIN, ADMIN_PW, login
from test_passkeys import HOST, ORIGIN, RP, Authenticator, enrol, epoch

NATIVE = f"https://{RP}"
REDIRECT = "hmobile://signin"


def pkce():
    verifier = base64.urlsafe_b64encode(os.urandom(40)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def handoff(c, challenge, redirect=REDIRECT, state="s1"):
    return c.get("/_hmc/app/signin", params={"redirect_uri": redirect, "state": state,
                                             "code_challenge": challenge, "code_challenge_method": "S256"},
                 follow_redirects=False)


def code_of(r):
    assert r.status_code == 302, r.text
    u = urlsplit(r.headers["location"])
    assert f"{u.scheme}://{u.netloc}" == REDIRECT
    q = parse_qs(u.query)
    return q["code"][0], q["state"][0]


@pytest.fixture
def hmc(client, monkeypatch):
    """https://hmc.example.test with passkeys at example.test; the admin set up and signed in."""
    from app import config
    from conftest import setup_admin
    monkeypatch.setattr(config, "ORIGIN", ORIGIN)
    monkeypatch.setenv("HMC_PASSKEY_RP_ID", RP)
    client.headers.update({"Host": HOST, "Origin": ORIGIN})
    setup_admin(client)
    login(client)
    return client


def native(c):
    """The app's HTTP client: no cookies, no Origin."""
    c.cookies.clear()
    c.headers.pop("Origin", None)
    return c


# --- A. web hand-off

def test_handoff_issues_a_code_the_verifier_redeems(hmc):
    verifier, challenge = pkce()
    code, state = code_of(handoff(hmc, challenge))
    assert state == "s1"
    r = native(hmc).post("/_hmc/api/login/code", json={"code": code, "code_verifier": verifier,
                                                        "redirect_uri": REDIRECT})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["user"] == ADMIN and out["refresh_token"] and out["token_type"] == "Bearer"
    assert "set-cookie" not in r.headers
    me = hmc.get("/_hmc/api/me", headers={"Authorization": f"Bearer {out['access_token']}"})
    assert me.json()["sub"] == ADMIN
    # single use
    again = hmc.post("/_hmc/api/login/code", json={"code": code, "code_verifier": verifier,
                                                    "redirect_uri": REDIRECT})
    assert again.status_code == 400


def test_a_wrong_verifier_or_redirect_spends_the_code(hmc):
    verifier, challenge = pkce()
    code, _ = code_of(handoff(hmc, challenge))
    other, _ = pkce()
    c = native(hmc)
    assert c.post("/_hmc/api/login/code", json={"code": code, "code_verifier": other,
                                                "redirect_uri": REDIRECT}).status_code == 400
    assert c.post("/_hmc/api/login/code", json={"code": code, "code_verifier": verifier,
                                                "redirect_uri": REDIRECT}).status_code == 400
    login(hmc)
    code, _ = code_of(handoff(hmc, challenge))
    assert native(hmc).post("/_hmc/api/login/code", json={"code": code, "code_verifier": verifier,
                                                          "redirect_uri": "evil://signin"}).status_code == 400


def test_an_expired_code_is_refused(hmc, monkeypatch):
    from app import appsignin
    verifier, challenge = pkce()
    code, _ = code_of(handoff(hmc, challenge))
    monkeypatch.setattr(appsignin, "CODE_TTL", -1.0)
    assert native(hmc).post("/_hmc/api/login/code", json={"code": code, "code_verifier": verifier,
                                                          "redirect_uri": REDIRECT}).status_code == 400


def test_a_stranger_is_sent_to_sign_in_and_back(hmc):
    _, challenge = pkce()
    hmc.cookies.clear()
    r = handoff(hmc, challenge)
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("/_hmc/login?")
    nxt = parse_qs(urlsplit(loc).query)["next"][0]
    assert nxt.startswith("/_hmc/app/signin?")
    login(hmc)
    code_of(hmc.get(nxt, follow_redirects=False))


@pytest.mark.parametrize("redirect", ["evil://signin", "hmobile://signin/x", "https://evil.example/cb", ""])
def test_an_unknown_redirect_is_never_redirected_to(hmc, redirect):
    _, challenge = pkce()
    r = handoff(hmc, challenge, redirect=redirect)
    assert r.status_code == 400 and "location" not in r.headers


def test_plain_or_missing_pkce_is_refused(hmc):
    r = hmc.get("/_hmc/app/signin", params={"redirect_uri": REDIRECT, "code_challenge": "x" * 43,
                                            "code_challenge_method": "plain"}, follow_redirects=False)
    assert r.status_code == 400
    r = hmc.get("/_hmc/app/signin", params={"redirect_uri": REDIRECT, "code_challenge_method": "S256"},
                follow_redirects=False)
    assert r.status_code == 400


def test_a_disabled_person_gets_no_tokens(hmc):
    from app import db
    verifier, challenge = pkce()
    code, _ = code_of(handoff(hmc, challenge))
    con = db.connect()
    try:
        con.execute("UPDATE users SET disabled=1 WHERE handle=?", (ADMIN,))
    finally:
        con.close()
    assert native(hmc).post("/_hmc/api/login/code", json={"code": code, "code_verifier": verifier,
                                                          "redirect_uri": REDIRECT}).status_code == 401


# --- B. native passkey API

def bearer(c):
    r = native(c).post("/_hmc/api/login", json={"user": ADMIN, "passphrase": ADMIN_PW})
    assert r.status_code == 200, r.text
    c.cookies.clear()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def native_enrol(c, h, name="iPhone"):
    auth = Authenticator(origin=NATIVE)
    r = c.post("/_hmc/api/passkeys/register/begin", headers=h)
    assert r.status_code == 200, r.text
    b = r.json()
    r = c.post("/_hmc/api/passkeys/register/finish", headers=h,
               json={"challenge_id": b["challenge_id"], "credential": auth.create(b["options"]), "nickname": name})
    assert r.status_code == 200, r.text
    return auth, r.json()["id"]


def native_sign_in(c, auth):
    b = native(c).post("/_hmc/api/passkeys/login/begin").json()
    return c.post("/_hmc/api/passkeys/login/finish",
                  json={"challenge_id": b["challenge_id"], "credential": auth.get(b["options"])})


def test_native_enrol_list_sign_in_rename_delete(hmc):
    h = bearer(hmc)
    auth, pid = native_enrol(hmc, h)
    lst = hmc.get("/_hmc/api/passkeys", headers=h).json()
    assert lst["rp_id"] == RP and lst["allowed"] is True
    assert [p["nickname"] for p in lst["passkeys"]] == ["iPhone"]
    r = native_sign_in(hmc, auth)
    assert r.status_code == 200, r.text
    assert r.json()["user"] == ADMIN and "set-cookie" not in r.headers
    assert hmc.post(f"/_hmc/api/passkeys/{pid}/rename", headers=h, json={"nickname": "Phone"}).status_code == 204
    assert hmc.get("/_hmc/api/passkeys", headers=h).json()["passkeys"][0]["nickname"] == "Phone"
    before = epoch()
    r = hmc.post(f"/_hmc/api/passkeys/{pid}/delete", headers=h)
    assert r.status_code == 200 and r.json()["refresh_token"]
    assert epoch() == before + 1
    assert hmc.get("/_hmc/api/passkeys", headers=h).json()["passkeys"] == []
    assert native_sign_in(hmc, auth).status_code == 401


def test_a_web_passkey_signs_in_natively_too(hmc):
    """One credential per person: enrolled in Safari, used by the app. The origin differs
    (hmc.<rp> vs <rp>); the RP ID is what binds it."""
    auth = enrol(hmc)
    auth.origin = NATIVE
    assert native_sign_in(hmc, auth).status_code == 200


def test_native_refuses_the_web_origin(hmc):
    h = bearer(hmc)
    auth, _ = native_enrol(hmc, h)
    auth.origin = "https://evil.example"
    assert native_sign_in(hmc, auth).status_code == 401


def test_a_cookie_does_not_drive_the_native_routes(hmc):
    login(hmc)
    assert hmc.get("/_hmc/api/passkeys").status_code == 401
    assert hmc.post("/_hmc/api/passkeys/register/begin").status_code == 401


def test_native_routes_are_absent_without_an_rp_id(hmc, monkeypatch):
    h = bearer(hmc)
    monkeypatch.setenv("HMC_PASSKEY_RP_ID", "")
    assert hmc.get("/_hmc/api/passkeys", headers=h).status_code == 404
    assert hmc.post("/_hmc/api/passkeys/login/begin").status_code == 404
    assert hmc.get("/_hmc/version").json()["passkey_rp_id"] == ""


def test_passkeys_off_refuses_native_enrolment(hmc):
    from app import db, passkeys
    con = db.connect()
    try:
        passkeys.set_allowed(con, ADMIN, ADMIN, False)
    finally:
        con.close()
    h = bearer(hmc)
    assert hmc.get("/_hmc/api/passkeys", headers=h).json()["allowed"] is False
    assert hmc.post("/_hmc/api/passkeys/register/begin", headers=h).status_code == 403


# --- C. discovery and association

def test_version_names_the_rp_id(hmc):
    v = hmc.get("/_hmc/version").json()
    assert v["passkey_rp_id"] == RP and v["app_signin"] is True


def test_association_file(hmc, monkeypatch):
    assert hmc.get("/.well-known/apple-app-site-association").status_code == 404
    monkeypatch.setenv("HMC_APPLE_APP_IDS", "ABCDE12345.com.example.hmobile")
    r = hmc.get("/.well-known/apple-app-site-association")
    assert r.status_code == 200
    assert r.json() == {"webcredentials": {"apps": ["ABCDE12345.com.example.hmobile"]}}


@pytest.mark.parametrize("bad", ["com.example.app", "abcde12345.com.x", "ABCDE12345."])
def test_apple_app_ids_validated(bad):
    from app import settings
    with pytest.raises(ValueError):
        settings._apple_app_ids(bad)
