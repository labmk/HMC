"""Passkeys at HMC sign-in (HMC#337, docs/architecture.md; rules: hmkit blocks/accounts.md).

A passkey is a second DOOR beside the passphrase, never a replacement: the passphrase stays the
floor, so no setting or lost phone can leave an account with no way in. HMC holds the household's
passkeys at the RP ID `auth.passkey_rp_id` (the apex), because HMC is the one sign-in; a governed
app offers none. Empty RP ID means the whole feature is ABSENT (no button, no Account section, no
People toggle, routes 404), never greyed.

What is enforced here, each with the reason it exists:
- user verification REQUIRED, in the options and in the flag check: a passkey signs in alone, and
  without UV a security key with no PIN, or a phone somebody else holds unlocked, is one factor.
- the origin is checked against the request: it must be this host, under the RP ID (with the dot),
  and https (http only for localhost, the one plain origin a browser treats as secure). That
  check is the phishing resistance; nothing else in WebAuthn provides it.
- the sign count is refused only when BOTH the stored and the presented one are non-zero and the
  presented one did not grow. Synced passkeys (iCloud Keychain) report 0 forever and mean it.
  py_webauthn refuses when EITHER is non-zero, so it is handed 0 and the rule is applied here.
- the WebAuthn user handle is 16 random bytes per person (`users.webauthn_id`), not the handle
  text: a passkey in a phone's keychain must not carry a household member's name.
- challenges are kept here, single use, five minutes, keyed by a random id in a short-lived cookie.
  In process memory: a challenge is worthless after one exchange, and a restart costs one retry.
"""
from __future__ import annotations

import base64
import json
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

from . import accounts, config, db, demo, settings

CHALLENGE_TTL = 300.0
COOKIE = "hm_pk"
MAX_NICKNAME = 60
RP_NAME = "HMC"
# Throttle key for an assertion naming no known credential. A handle starts with a letter
# (accounts.HANDLE), so this can never be a person's.
ANON = "-passkey-"

_challenges: dict[str, tuple[str, str, bytes, float]] = {}   # id -> (purpose, handle, challenge, born)


class Refused(Exception):
    """An answer to give instead of a result: the HTTP status, a message that is safe to show, and
    its code. The message stays English for the API; a page shows `js.passkey_<code>` in the
    reader's language (passkey.js), with `vars` filled in (docs/architecture.md)."""

    def __init__(self, status: int, message: str, code: str = "failed", **vars):
        super().__init__(message)
        self.status, self.message, self.code, self.vars = status, message, code, vars

    def body(self) -> dict:
        return {"error": self.message, "code": self.code, **({"vars": self.vars} if self.vars else {})}


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def unb64(txt: str) -> bytes:
    return base64.urlsafe_b64decode(txt + "=" * (-len(txt) % 4))


# --- where it can work

def rp_id() -> str:
    return settings.get("auth.passkey_rp_id")


def covers(host: str, rp: str) -> bool:
    """The host is the RP ID or a subdomain of it. The dot matters: `endswith(rp)` alone accepts
    `evilexample.com`, and an `in` test accepts `x.com/example.com`."""
    host = (host or "").lower()
    return bool(rp) and (host == rp or host.endswith("." + rp))


def origin_ok(origin: str | None, host_header: str, rp: str) -> bool:
    """`origin` is this server's own (its netloc is the Host the request came to), https or the
    plain-http localhost a browser treats as a secure context, and under the RP ID."""
    u = urlsplit(origin or "")
    if not rp or u.scheme not in ("https", "http") or not u.hostname or u.netloc != host_header:
        return False
    if u.scheme == "http" and u.hostname != "localhost":
        return False
    return covers(u.hostname, rp)


def offered(host_header: str) -> str:
    """The RP ID when passkeys are offered to a request that came to `host_header`, else ''.
    A page has no Origin to look at, so the scheme is the one HMC_ORIGIN states."""
    rp = rp_id()
    scheme = urlsplit(config.ORIGIN).scheme
    return rp if origin_ok(f"{scheme}://{host_header}", host_header, rp) else ""


# --- challenges

def stash(purpose: str, handle: str, challenge: bytes) -> str:
    now = time.time()
    for k, v in list(_challenges.items()):
        if now - v[3] > CHALLENGE_TTL:
            _challenges.pop(k, None)
    cid = secrets.token_urlsafe(24)
    _challenges[cid] = (purpose, handle, challenge, now)
    return cid


def take(cid: str | None, purpose: str) -> tuple[str, bytes] | None:
    """(handle, challenge), once. A challenge presented for the wrong purpose is spent too."""
    got = _challenges.pop(cid or "", None)
    if not got or got[0] != purpose or time.time() - got[3] > CHALLENGE_TTL:
        return None
    return got[1], got[2]


# --- rows

def rows(con, handle: str):
    return con.execute("SELECT * FROM passkeys WHERE handle=? ORDER BY created, id", (handle,)).fetchall()


def count(con, handle: str) -> int:
    return con.execute("SELECT COUNT(*) FROM passkeys WHERE handle=?", (handle,)).fetchone()[0]


def webauthn_id(con, user) -> bytes:
    cur = con.execute("SELECT webauthn_id FROM users WHERE handle=?", (user["handle"],)).fetchone()[0]
    if cur:
        return bytes(cur)
    new = secrets.token_bytes(16)
    # only if still empty: two first enrolments racing must settle on one id
    con.execute("UPDATE users SET webauthn_id=? WHERE handle=? AND webauthn_id IS NULL", (new, user["handle"]))
    return bytes(con.execute("SELECT webauthn_id FROM users WHERE handle=?", (user["handle"],)).fetchone()[0])


def _bump(con, handle: str) -> None:
    """A credential change ends live sessions (users.epoch kills every refresh token)."""
    con.execute("UPDATE users SET epoch=epoch+1 WHERE handle=?", (handle,))


def _nickname(raw) -> str:
    return " ".join(str(raw or "").split())[:MAX_NICKNAME]


# --- enrolment (the account holder, signed in)

def pub_key_algs():
    """P-256 LAST (HMC#564, 2026-12-06: reported weaknesses; Chrome distrusts P-256 CA keys from
    2027-03-15). py_webauthn offers ES256 first, so every authenticator took it; one picks the first
    entry it supports, so one that can do Ed25519, P-521 or RSA now does. ES256 stays accepted:
    iCloud Keychain passkeys are ES256 only."""
    from webauthn.helpers.cose import COSEAlgorithmIdentifier as A
    return [A.EDDSA, A.ECDSA_SHA_512, A.RSASSA_PSS_SHA_256, A.RSASSA_PKCS1_v1_5_SHA_256, A.ECDSA_SHA_256]



def register_begin(con, user, rp: str) -> tuple[str, dict]:
    if not user["sign_in"]:
        raise Refused(403, "This person does not sign in", "no_signin")
    if user["passkeys_off"]:
        raise Refused(403, "Passkeys are turned off for this account", "off")
    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                          ResidentKeyRequirement, UserVerificationRequirement)
    opts = generate_registration_options(
        rp_id=rp, rp_name=RP_NAME, user_id=webauthn_id(con, user), user_name=user["handle"],
        user_display_name=user["display"] or user["handle"],
        # discoverable (sign-in types no name) and UV required (a passkey is a whole sign-in)
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED),
        # the same device twice would be a second credential and a revocation list nobody can read
        exclude_credentials=[PublicKeyCredentialDescriptor(id=unb64(r["id"])) for r in rows(con, user["handle"])],
        supported_pub_key_algs=pub_key_algs())
    return stash("register", user["handle"], opts.challenge), json.loads(options_to_json(opts))


def register_finish(con, user, rp: str, origin: str, cid: str | None, credential: dict, nickname) -> str:
    """The new credential's id. Raises Refused."""
    if user["passkeys_off"]:
        raise Refused(403, "Passkeys are turned off for this account", "off")
    got = take(cid, "register")
    if not got or got[0] != user["handle"]:
        raise Refused(400, "That took too long. Try again.", "expired")
    from webauthn import verify_registration_response
    try:
        v = verify_registration_response(credential=credential, expected_challenge=got[1], expected_rp_id=rp,
                                         expected_origin=origin, require_user_verification=True,
                                         supported_pub_key_algs=pub_key_algs())
    except Exception:
        raise Refused(400, "That passkey could not be verified.", "unverified") from None
    cid_ = b64(v.credential_id)
    if con.execute("SELECT 1 FROM passkeys WHERE id=?", (cid_,)).fetchone():
        raise Refused(409, "That passkey is already enrolled.", "enrolled")
    tr = credential.get("response", {}).get("transports") if isinstance(credential, dict) else None
    transports = ",".join(t for t in (tr if isinstance(tr, list) else []) if isinstance(t, str) and t.isalnum())
    con.execute("INSERT INTO passkeys(id, handle, public_key, sign_count, nickname, created, transports) "
                "VALUES (?,?,?,?,?,?,?)",
                (cid_, user["handle"], v.credential_public_key, v.sign_count or 0,
                 _nickname(nickname) or "Passkey", int(time.time()), transports))
    db.audit(con, user["handle"], "passkey-add", user["handle"], cid_[:8])
    return cid_


def rename(con, handle: str, pid: str, nickname: str) -> bool:
    nick = _nickname(nickname)
    if not nick:
        return False
    return con.execute("UPDATE passkeys SET nickname=? WHERE id=? AND handle=?", (nick, pid, handle)).rowcount > 0


def remove(con, actor: str, handle: str, pid: str) -> bool:
    """Removing the last one removes no way in: the passphrase is the floor."""
    if con.execute("DELETE FROM passkeys WHERE id=? AND handle=?", (pid, handle)).rowcount == 0:
        return False
    _bump(con, handle)
    db.audit(con, actor, "passkey-remove", handle, pid[:8])
    return True


def set_allowed(con, actor: str, handle: str, allowed: bool) -> None:
    """The admin's per-account switch. The rows stay, so switching it back on restores the devices.
    Off changes what can sign in, so it ends live sessions like a revocation. demo1 and demo2 have
    none: a visitor's passkey on a shared account would be the next visitor's."""
    allowed = allowed and not demo.fixed(con, handle)
    con.execute("UPDATE users SET passkeys_off=? WHERE handle=?", (0 if allowed else 1, handle))
    if not allowed:
        _bump(con, handle)
    db.audit(con, actor, "passkeys-on" if allowed else "passkeys-off", handle)


# --- sign-in (anyone; discoverable, no name typed)

def login_begin(rp: str) -> tuple[str, dict]:
    from webauthn import generate_authentication_options, options_to_json
    from webauthn.helpers.structs import UserVerificationRequirement
    opts = generate_authentication_options(rp_id=rp, user_verification=UserVerificationRequirement.REQUIRED)
    return stash("login", "", opts.challenge), json.loads(options_to_json(opts))


def login_finish(con, rp: str, origin: str, cid: str | None, credential: dict, address: str):
    """The signed-in person's user row. Every failure is counted on the sign-in throttle and
    answers alike (401), so an unauthenticated caller learns nothing about which credentials or
    accounts exist; the two exceptions are said plainly, after the signature proved the caller
    holds the key (a person told only 'could not sign you in' would just retry)."""
    raw = credential.get("id") if isinstance(credential, dict) else None
    row = con.execute("SELECT * FROM passkeys WHERE id=?", (raw,)).fetchone() if isinstance(raw, str) else None
    key = row["handle"] if row else ANON

    def refuse(status: int = 401, message: str = "Could not sign you in.", code: str = "signin_failed") -> Refused:
        accounts.failed(con, key, address)
        return Refused(status, message, code)

    wait = max(accounts.throttled(con, key, address), accounts.throttled(con, ANON, address))
    if wait:
        s = max(1, int(wait + 0.999))
        raise Refused(429, f"Too many failed sign-ins. Try again in {s} s.", "throttled", s=s)
    got = take(cid, "login")           # spent even when the rest fails: single use
    if row is None or not got:
        raise refuse()
    from webauthn import verify_authentication_response
    try:
        v = verify_authentication_response(
            credential=credential, expected_challenge=got[1], expected_rp_id=rp, expected_origin=origin,
            credential_public_key=bytes(row["public_key"]), credential_current_sign_count=0,
            require_user_verification=True)
    except Exception:
        raise refuse() from None
    user = accounts.get(con, row["handle"])
    if user is None:
        raise refuse()
    # a discoverable credential names its owner: the handle it returns must be this person's
    returned = (credential.get("response") or {}).get("userHandle")
    if returned and (not user["webauthn_id"] or returned != b64(bytes(user["webauthn_id"]))):
        raise refuse()
    stored, presented = row["sign_count"], v.new_sign_count
    if stored and presented and presented <= stored:
        raise refuse()                 # a clone, or a replay
    if user["disabled"] or not user["sign_in"]:
        raise refuse()
    if user["passkeys_off"]:
        raise refuse(403, "Passkeys are turned off for this account.", "off")
    con.execute("UPDATE passkeys SET sign_count=?, last_used=? WHERE id=?",
                (max(stored, presented), int(time.time()), row["id"]))
    accounts.cleared(con, key, address)
    db.audit(con, user["handle"], "login", "passkey")
    return user
