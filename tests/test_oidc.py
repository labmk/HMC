"""S7a Part B: HMC as an OIDC provider (app/oidc.py, docs/architecture.md)."""
import base64
import hashlib
import json
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from conftest import ADMIN, login

CB = "https://grafana.example.org/login/generic_oauth"


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _client(app="grafana", uri=CB):
    from app import db, oidc
    con = db.connect()
    try:
        return oidc.register(con, ADMIN, app, uri)
    finally:
        con.close()


def _grant(handle, level, app="grafana"):
    from app import db
    con = db.connect()
    try:
        con.execute("INSERT OR REPLACE INTO access(app, handle, level, applied, at) VALUES (?,?,?,1,?)",
                    (app, handle, level, int(time.time())))
    finally:
        con.close()


def _pkce():
    v = secrets.token_urlsafe(48)
    return v, _b64u(hashlib.sha256(v.encode()).digest())


def _authorize(c, cid, challenge, **extra):
    q = {"response_type": "code", "client_id": cid, "redirect_uri": CB, "scope": "openid profile email groups",
         "state": "st4te", "nonce": "n0nce", "code_challenge": challenge, "code_challenge_method": "S256", **extra}
    return c.get("/_hmc/oidc/authorize", params=q, follow_redirects=False)


def _code(r):
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert loc.startswith(CB + "?")
    q = parse_qs(urlsplit(loc).query)
    assert q["state"] == ["st4te"]
    return q["code"][0]


def _server(c):
    """The product's server: same app, no cookies, no Origin (a back-channel call)."""
    from fastapi.testclient import TestClient
    return TestClient(c.app)


def _token(c, cid, sec, code, verifier, **extra):
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": CB,
            "code_verifier": verifier, **extra}
    auth = "Basic " + base64.b64encode(f"{cid}:{sec}".encode()).decode()
    return _server(c).post("/_hmc/oidc/token", data=data, headers={"Authorization": auth})


def _verify(c, id_token):
    jwk = c.get("/_hmc/oidc/jwks").json()["keys"][0]
    pub = rsa.RSAPublicNumbers(int.from_bytes(_unb64u(jwk["e"]), "big"),
                               int.from_bytes(_unb64u(jwk["n"]), "big")).public_key()
    h, p, s = id_token.split(".")
    assert json.loads(_unb64u(h)) == {"alg": "RS256", "typ": "JWT", "kid": jwk["kid"]}
    pub.verify(_unb64u(s), f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return json.loads(_unb64u(p))


def test_discovery_names_rs256_and_s256(client):
    d = client.get("/_hmc/oidc/.well-known/openid-configuration").json()
    assert d["issuer"].endswith("/_hmc/oidc")
    assert d["id_token_signing_alg_values_supported"] == ["RS256"]
    assert d["code_challenge_methods_supported"] == ["S256"]
    assert d["response_types_supported"] == ["code"]
    k = client.get("/_hmc/oidc/jwks").json()["keys"]
    assert len(k) == 1 and k[0]["kty"] == "RSA" and k[0]["alg"] == "RS256"


def test_full_flow_signed_id_token_and_userinfo(admin):
    cid, sec = _client()
    _grant(ADMIN, "admin")
    v, ch = _pkce()
    code = _code(_authorize(admin, cid, ch))
    r = _token(admin, cid, sec, code, v)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    claims = _verify(admin, body["id_token"])
    assert claims["sub"] == ADMIN and claims["aud"] == cid and claims["nonce"] == "n0nce"
    assert claims["iss"].endswith("/_hmc/oidc") and claims["groups"] == ["admin"]
    assert claims["exp"] > claims["iat"]
    u = _server(admin).get("/_hmc/oidc/userinfo",
                           headers={"Authorization": f"Bearer {body['access_token']}"})
    assert u.status_code == 200 and u.json()["sub"] == ADMIN and u.json()["groups"] == ["admin"]


def test_code_is_single_use(admin):
    cid, sec = _client()
    _grant(ADMIN, "user")
    v, ch = _pkce()
    code = _code(_authorize(admin, cid, ch))
    assert _token(admin, cid, sec, code, v).status_code == 200
    r = _token(admin, cid, sec, code, v)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_wrong_verifier_burns_the_code(admin):
    cid, sec = _client()
    _grant(ADMIN, "user")
    v, ch = _pkce()
    code = _code(_authorize(admin, cid, ch))
    assert _token(admin, cid, sec, code, "x" * 50).json()["error"] == "invalid_grant"
    assert _token(admin, cid, sec, code, v).json()["error"] == "invalid_grant"


def test_expired_code(admin, monkeypatch):
    from app import oidc
    cid, sec = _client()
    _grant(ADMIN, "user")
    v, ch = _pkce()
    code = _code(_authorize(admin, cid, ch))
    real = time.time
    monkeypatch.setattr(oidc.time, "time", lambda: real() + oidc.CODE_TTL + 5)
    assert _token(admin, cid, sec, code, v).json()["error"] == "invalid_grant"


def test_no_grant_no_code(admin):
    cid, _ = _client()
    r = _authorize(admin, cid, _pkce()[1])
    assert r.status_code == 403 and "no access to this app" in r.text
    assert "code=" not in r.headers.get("location", "")


def test_grant_removed_between_code_and_token(admin):
    cid, sec = _client()
    _grant(ADMIN, "user")
    v, ch = _pkce()
    code = _code(_authorize(admin, cid, ch))
    _grant(ADMIN, "off")
    assert _token(admin, cid, sec, code, v).json()["error"] == "invalid_grant"


def test_signed_out_goes_to_login_and_back(client):
    cid, _ = _client()
    r = _authorize(client, cid, _pkce()[1])
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("/_hmc/login?next=") and "%2F_hmc%2Foidc%2Fauthorize" in loc


@pytest.mark.parametrize("extra", [{"redirect_uri": "https://evil.example/cb"},
                                   {"client_id": "nobody"}])
def test_unregistered_client_or_uri_is_never_redirected(admin, extra):
    cid, _ = _client()
    r = _authorize(admin, cid, _pkce()[1], **extra)
    assert r.status_code == 400 and "location" not in r.headers


@pytest.mark.parametrize("extra,error", [
    ({"code_challenge_method": "plain"}, "invalid_request"),
    ({"code_challenge": ""}, "invalid_request"),
    ({"response_type": "token"}, "unsupported_response_type"),
    ({"scope": "profile"}, "invalid_scope"),
])
def test_bad_requests_go_back_with_an_error(admin, extra, error):
    cid, _ = _client()
    _grant(ADMIN, "user")
    r = _authorize(admin, cid, _pkce()[1], **extra)
    assert r.status_code == 302
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["error"] == [error] and q["state"] == ["st4te"] and "code" not in q


def test_wrong_client_secret(admin):
    cid, sec = _client()
    _grant(ADMIN, "user")
    v, ch = _pkce()
    code = _code(_authorize(admin, cid, ch))
    r = _token(admin, cid, "wrong", code, v)
    assert r.status_code == 401 and r.json()["error"] == "invalid_client"


def test_client_secret_post_works(admin):
    cid, sec = _client()
    _grant(ADMIN, "user")
    v, ch = _pkce()
    code = _code(_authorize(admin, cid, ch))
    r = _server(admin).post("/_hmc/oidc/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": CB, "code_verifier": v,
        "client_id": cid, "client_secret": sec})
    assert r.status_code == 200, r.text


def test_reregistering_kills_the_old_secret(admin):
    cid, sec = _client()
    _grant(ADMIN, "user")
    v, ch = _pkce()
    code = _code(_authorize(admin, cid, ch))
    _client()
    assert _token(admin, cid, sec, code, v).json()["error"] == "invalid_client"


def test_userinfo_refuses_unknown_token(client):
    r = client.get("/_hmc/oidc/userinfo", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401 and r.json()["error"] == "invalid_token"


def test_register_refuses_plain_http(client):
    from app import db, oidc
    con = db.connect()
    try:
        with pytest.raises(ValueError):
            oidc.register(con, ADMIN, "x", "http://grafana.example.org/cb")
        oidc.register(con, ADMIN, "x", "http://127.0.0.1:3000/cb")
    finally:
        con.close()


def test_nothing_secret_is_stored_in_clear(admin):
    from app import db
    cid, sec = _client()
    _grant(ADMIN, "user")
    v, ch = _pkce()
    code = _code(_authorize(admin, cid, ch))
    tok = _token(admin, cid, sec, code, v).json()["access_token"]
    raw = (db.path()).read_bytes() + b"".join(p.read_bytes() for p in db.path().parent.glob("hmc.sqlite-wal"))
    for s in (sec, code, tok):
        assert s.encode() not in raw


def _client_without_pkce(app="files"):
    from app import db, oidc
    con = db.connect()
    try:
        return oidc.register(con, ADMIN, app, CB, pkce=False)
    finally:
        con.close()


def _authorize_plain(c, cid):
    """What FileBrowser sends: no code_challenge, no nonce."""
    q = {"response_type": "code", "client_id": cid, "redirect_uri": CB,
         "scope": "openid profile email groups", "state": "st4te"}
    return c.get("/_hmc/oidc/authorize", params=q, follow_redirects=False)


def test_client_registered_without_pkce_signs_in_without_it(admin):
    cid, sec = _client_without_pkce()
    _grant(ADMIN, "admin", app="files")
    code = _code(_authorize_plain(admin, cid))
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": CB}
    auth = "Basic " + base64.b64encode(f"{cid}:{sec}".encode()).decode()
    r = _server(admin).post("/_hmc/oidc/token", data=data, headers={"Authorization": auth})
    assert r.status_code == 200, r.text
    assert _verify(admin, r.json()["id_token"])["sub"] == ADMIN
    # still single use and still bound to the client secret
    assert _server(admin).post("/_hmc/oidc/token", data=data,
                               headers={"Authorization": auth}).json()["error"] == "invalid_grant"


def test_client_without_pkce_still_has_a_sent_challenge_checked(admin):
    cid, sec = _client_without_pkce()
    _grant(ADMIN, "admin", app="files")
    v, ch = _pkce()
    code = _code(_authorize(admin, cid, ch))
    assert _token(admin, cid, sec, code, "x" * 50).json()["error"] == "invalid_grant"
    r = _authorize(admin, cid, "short")
    assert parse_qs(urlsplit(r.headers["location"]).query)["error"] == ["invalid_request"]


def test_every_other_client_still_needs_pkce(admin):
    cid, _ = _client()
    _grant(ADMIN, "admin")
    r = _authorize_plain(admin, cid)
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["error"] == ["invalid_request"] and "code" not in q
