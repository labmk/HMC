"""HMC as an OpenID Connect provider (S7a Part B, docs/architecture.md).

An adapter app (Grafana, Vaultwarden) signs people in through HMC with the
authorization code flow. Built into HMC, not a deployed IdP: HMC is
already the one user store, and a second login service would need users synced into it.

**What it does, and only that:** code flow with PKCE S256 required, `nonce` echoed into the
ID token, client secret by Basic or in the body, `userinfo` by bearer token. No implicit flow,
no refresh tokens, no dynamic registration, no consent screen: a client exists only because HMC
registered it for an app it deployed or enrolled, and the grant is the consent.

**PKCE off for one client only when its catalogue entry says so** (`signin.pkce: false`): a
product that cannot send it (FileBrowser Quantum builds its login URL from `state` alone) would
otherwise never sign in. Such a client still authenticates with its secret at the token endpoint,
and its code is bound to that client and redirect URI, single use, and lives `CODE_TTL`. A
challenge it does send is still checked; every other client is refused without one.

**RS256 from its own key** (`keys/oidc-rs256.pem`), never the Ed25519 key that signs
`hm-access/1`. OIDC Core requires RS256 of every provider and it is the one algorithm every
client here is certain to accept; a separate key means rotating one logs nobody out of the other.

**No grant, no code.** `authorize` checks the person's level for the client's app at that
moment, and `token` checks it again, so a grant removed between the two does not mint a token.
A disabled person gets no new code at once; a session already open in the product ends at the
product's own session expiry, which is weaker than a full app's `active: false` push.

Everything secret is stored hashed (client secrets, codes, access tokens): a copy of the
database must not be a set of live credentials, as for refresh tokens (db.py).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from . import access, accounts, config, db
from .tokens import b64u

CODE_TTL = 60          # seconds; a code is redeemed by the product's server at once
TOKEN_TTL = 300        # the access token is only for one userinfo call after sign-in
ID_TTL = 300
SCOPES = ("openid", "profile", "email", "groups")

class Refused(Exception):
    """An OAuth error: `error` is the RFC 6749 code, the message is for people."""
    def __init__(self, error: str, why: str):
        super().__init__(why)
        self.error = error


def issuer() -> str:
    return f"{config.ORIGIN}/_hmc/oidc"


def _h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# ------------------------------------------------------------ key
class Key:
    def __init__(self, pem: bytes):
        self._key = serialization.load_pem_private_key(pem, password=None)
        if not isinstance(self._key, rsa.RSAPrivateKey) or self._key.key_size < 2048:
            raise SystemExit("keys/oidc-rs256.pem must hold an RSA key of 2048 bits or more")
        pub = self._key.public_key().public_numbers()
        self._n = pub.n.to_bytes((pub.n.bit_length() + 7) // 8, "big")
        self._e = pub.e.to_bytes((pub.e.bit_length() + 7) // 8, "big")
        self.kid = hashlib.sha256(self._n).hexdigest()[:16]

    def jwks(self) -> dict:
        return {"keys": [{"kty": "RSA", "n": b64u(self._n), "e": b64u(self._e), "kid": self.kid,
                          "alg": "RS256", "use": "sig"}]}

    def sign(self, claims: dict) -> str:
        header = {"alg": "RS256", "typ": "JWT", "kid": self.kid}
        signing_input = (b64u(json.dumps(header, separators=(",", ":")).encode()) + "." +
                         b64u(json.dumps(claims, separators=(",", ":")).encode()))
        sig = self._key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        return signing_input + "." + b64u(sig)


_KEY: Key | None = None


def key() -> Key:
    """Read the key, or make it once; O_EXCL as tokens.load_signer, so two workers starting
    together cannot each write a different key."""
    global _KEY
    path = config.DATA / "keys" / "oidc-rs256.pem"
    if _KEY is not None and getattr(_KEY, "_path", None) == path:
        return _KEY
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.exists():
        pem = rsa.generate_private_key(public_exponent=65537, key_size=3072).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as f:
                f.write(pem)
    k = Key(path.read_bytes())
    k._path = path
    _KEY = k
    return k


# ------------------------------------------------------------ clients
def discovery() -> dict:
    iss = issuer()
    return {"issuer": iss,
            "authorization_endpoint": f"{iss}/authorize",
            "token_endpoint": f"{iss}/token",
            "userinfo_endpoint": f"{iss}/userinfo",
            "jwks_uri": f"{iss}/jwks",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": list(SCOPES),
            "claims_supported": ["sub", "name", "preferred_username", "email", "groups",
                                 "nonce", "auth_time"]}


def register(con, actor: str, app: str, redirect_uri: str, pkce: bool = True) -> tuple[str, str]:
    """A client for `app`, replacing any earlier one (its secret stops working at once).
    Returns (client_id, secret); the secret is shown to nobody and goes to the app as a
    secret through the agent. The redirect URI must be https, or http on loopback."""
    u = urllib.parse.urlsplit(redirect_uri)
    if not (u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost"))) \
            or not u.netloc or u.fragment:
        raise ValueError("redirect URI: https, no fragment")
    cid = f"{app}-{secrets.token_hex(4)}"
    secret = secrets.token_urlsafe(32)
    con.execute("DELETE FROM oidc_clients WHERE app=?", (app,))
    con.execute("INSERT INTO oidc_clients(client_id, app, secret_hash, redirect_uri, created, pkce) "
                "VALUES (?,?,?,?,?,?)", (cid, app, _h(secret), redirect_uri, int(time.time()), int(pkce)))
    db.audit(con, actor, "oidc-client", app, redirect_uri if pkce else redirect_uri + " (no PKCE)")
    return cid, secret


def forget(con, actor: str, app: str) -> None:
    con.execute("DELETE FROM oidc_clients WHERE app=?", (app,))
    db.audit(con, actor, "oidc-client-removed", app)


def client(con, client_id: str):
    return con.execute("SELECT * FROM oidc_clients WHERE client_id=?", (client_id,)).fetchone()


def granted(con, app: str, handle: str) -> str | None:
    """'admin' or 'user' when the person is enabled and has a level there, else None."""
    if not accounts.active(con, handle):
        return None
    lvl = access.level(con, app, handle)
    row = con.execute("SELECT * FROM apps WHERE app=?", (app,)).fetchone()
    if row and access.people_kind(row) == "admins":    # S7a D3: only while an HMC admin
        return access.adapter_level(con, row, handle)
    return lvl if lvl in ("user", "admin") else None


# ------------------------------------------------------------ authorize
def check_request(con, q: dict):
    """The client row for a valid authorize request. Raises Refused with `redirect` False
    when the error must not go back to the redirect URI (unknown client or URI: telling an
    unverified address anything makes HMC an open redirect), True when it may."""
    row = client(con, q.get("client_id", ""))
    if not row:
        raise Refused("invalid_request", "unknown client")
    if q.get("redirect_uri") != row["redirect_uri"]:
        raise Refused("invalid_request", "redirect URI is not the registered one")
    return row


def request_errors(q: dict, row=None) -> Refused | None:
    """Errors that go back to the (verified) redirect URI. `row` is the client: one registered
    without PKCE may leave both PKCE parameters out."""
    if q.get("response_type") != "code":
        return Refused("unsupported_response_type", "only the code flow")
    if "openid" not in (q.get("scope") or "").split():
        return Refused("invalid_scope", "scope must include openid")
    if row is not None and not row["pkce"] and "code_challenge" not in q \
            and "code_challenge_method" not in q:
        return None
    if q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
        return Refused("invalid_request", "PKCE with S256 is required")
    if not 43 <= len(q["code_challenge"]) <= 128:
        return Refused("invalid_request", "code_challenge: 43 to 128 characters")
    return None


def back(redirect_uri: str, **params) -> str:
    params = {k: v for k, v in params.items() if v is not None}
    sep = "&" if urllib.parse.urlsplit(redirect_uri).query else "?"
    return redirect_uri + sep + urllib.parse.urlencode(params)


def issue_code(con, row, handle: str, q: dict, now: int | None = None) -> str:
    now = int(time.time()) if now is None else now
    code = secrets.token_urlsafe(32)
    scope = " ".join(s for s in q["scope"].split() if s in SCOPES)
    con.execute("DELETE FROM oidc_codes WHERE exp < ?", (now,))
    con.execute("INSERT INTO oidc_codes(code_hash, client_id, handle, redirect_uri, challenge, "
                "nonce, scope, auth_time, exp) VALUES (?,?,?,?,?,?,?,?,?)",
                (_h(code), row["client_id"], handle, row["redirect_uri"], q.get("code_challenge", ""),
                 q.get("nonce"), scope, now, now + CODE_TTL))
    db.audit(con, handle, "oidc-code", row["app"])
    return code


# ------------------------------------------------------------ token
def authenticate_client(con, basic: str | None, form: dict):
    """client_secret_basic or client_secret_post; constant-time compare of the hashes."""
    cid = sec = None
    if basic and basic.startswith("Basic "):
        try:
            raw = base64.b64decode(basic[6:], validate=True).decode()
        except (ValueError, UnicodeDecodeError):
            raise Refused("invalid_client", "bad Basic credentials")
        cid, _, sec = raw.partition(":")
        cid, sec = urllib.parse.unquote_plus(cid), urllib.parse.unquote_plus(sec)
    elif form.get("client_id") and form.get("client_secret"):
        cid, sec = form["client_id"], form["client_secret"]
    if not cid or not sec:
        raise Refused("invalid_client", "client authentication required")
    row = client(con, cid)
    if not row or not hmac.compare_digest(row["secret_hash"], _h(sec)):
        raise Refused("invalid_client", "unknown client or wrong secret")
    return row


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if not 43 <= len(verifier) <= 128:
        return False
    digest = b64u(hashlib.sha256(verifier.encode("ascii", "replace")).digest())
    return hmac.compare_digest(digest, challenge)


def redeem(con, row, form: dict, now: int | None = None) -> dict:
    """The token response for one code. The code is deleted before anything else is checked,
    so a second try with the same code fails even if the first one did."""
    now = int(time.time()) if now is None else now
    if form.get("grant_type") != "authorization_code":
        raise Refused("unsupported_grant_type", "only authorization_code")
    code = form.get("code") or ""
    c = con.execute("DELETE FROM oidc_codes WHERE code_hash=? RETURNING *", (_h(code),)).fetchone()
    if not c or c["client_id"] != row["client_id"] or c["exp"] < now:
        raise Refused("invalid_grant", "unknown, used or expired code")
    if form.get("redirect_uri") != c["redirect_uri"]:
        raise Refused("invalid_grant", "redirect URI differs from the authorize request")
    # an empty challenge is a code issued without PKCE, which only a pkce=0 client gets
    if (c["challenge"] or row["pkce"]) and not _pkce_ok(form.get("code_verifier") or "", c["challenge"]):
        raise Refused("invalid_grant", "PKCE verifier does not match")
    lvl = granted(con, row["app"], c["handle"])
    if not lvl:
        raise Refused("invalid_grant", "no access to this app")
    tok = secrets.token_urlsafe(32)
    con.execute("DELETE FROM oidc_tokens WHERE exp < ?", (now,))
    con.execute("INSERT INTO oidc_tokens(token_hash, client_id, handle, scope, exp) VALUES (?,?,?,?,?)",
                (_h(tok), row["client_id"], c["handle"], c["scope"], now + TOKEN_TTL))
    claims = {"iss": issuer(), "sub": c["handle"], "aud": row["client_id"], "iat": now,
              "exp": now + ID_TTL, "auth_time": c["auth_time"]}
    if c["nonce"]:
        claims["nonce"] = c["nonce"]
    claims.update(person_claims(con, c["handle"], c["scope"], lvl))
    db.audit(con, c["handle"], "oidc-token", row["app"])
    return {"access_token": tok, "token_type": "Bearer", "expires_in": TOKEN_TTL,
            "id_token": key().sign(claims), "scope": c["scope"]}


def person_claims(con, handle: str, scope: str, lvl: str) -> dict:
    u = con.execute("SELECT handle, display, email FROM users WHERE handle=?", (handle,)).fetchone()
    s = scope.split()
    out = {"sub": handle}
    if "profile" in s:
        out.update(name=u["display"] or handle, preferred_username=handle)
    if "email" in s and u["email"]:
        # HMC sets email on the People page by an admin; there is no verification mail
        out.update(email=u["email"], email_verified=True)
    if "groups" in s:
        out["groups"] = [lvl]
    return out


def userinfo(con, bearer: str | None, now: int | None = None) -> dict:
    now = int(time.time()) if now is None else now
    if not bearer or not bearer.startswith("Bearer "):
        raise Refused("invalid_token", "bearer token required")
    t = con.execute("SELECT t.*, c.app FROM oidc_tokens t JOIN oidc_clients c USING (client_id) "
                    "WHERE t.token_hash=?", (_h(bearer[7:]),)).fetchone()
    if not t or t["exp"] < now:
        raise Refused("invalid_token", "unknown or expired token")
    lvl = granted(con, t["app"], t["handle"])
    if not lvl:
        raise Refused("invalid_token", "no access to this app")
    return person_claims(con, t["handle"], t["scope"], lvl)
