"""The native apps' web sign-in hand-off (docs/architecture.md A, hmobile#182).

The app opens `/_hmc/app/signin` in ASWebAuthenticationSession, the person signs in on HMC's own
page (passkey or passphrase), and HMC sends a one-time code back to the app's URL scheme. The app
trades it, with the PKCE verifier, for the same token pair `POST /_hmc/api/login` gives. A custom
URL scheme can be claimed by any app, so the code is worthless without the verifier.

Codes live in memory like the passkey challenges: single process, 60 s, single use. A restart
loses the ones in flight, and the app simply starts over."""
from __future__ import annotations

import base64
import hashlib
import secrets
import time

# Exact matches only. A fixed list in code, not a setting: widening where sign-in codes go is a
# reviewed change. A new client (Android) adds its own URI here.
REDIRECTS = frozenset({"hmobile://signin"})
CODE_TTL = 60.0

_codes: dict[str, tuple[str, str, str, float]] = {}   # sha256(code) -> (handle, redirect, challenge, born)


class Refused(Exception):
    pass


def _h(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def check(q: dict) -> str:
    """The redirect URI when the request may be answered by redirecting to it. Raises Refused."""
    uri = q.get("redirect_uri") or ""
    if uri not in REDIRECTS:
        raise Refused("this app address is not one HMC knows")
    if q.get("code_challenge_method") != "S256":
        raise Refused("code_challenge_method must be S256")
    if not 43 <= len(q.get("code_challenge") or "") <= 128:
        raise Refused("code_challenge: 43 to 128 characters")
    return uri


def issue(handle: str, q: dict) -> str:
    now = time.time()
    for k, v in list(_codes.items()):
        if now - v[3] > CODE_TTL:
            _codes.pop(k, None)
    code = secrets.token_urlsafe(32)
    _codes[_h(code)] = (handle, q["redirect_uri"], q["code_challenge"], now)
    return code


def redeem(code: str, verifier: str, redirect_uri: str) -> str:
    """The handle the code was issued to. The code is spent whatever the outcome. Raises Refused."""
    got = _codes.pop(_h(code or ""), None)
    if not got or time.time() - got[3] > CODE_TTL:
        raise Refused("unknown or expired code")
    if redirect_uri != got[1]:
        raise Refused("redirect_uri does not match")
    want = base64.urlsafe_b64encode(hashlib.sha256((verifier or "").encode()).digest()).decode().rstrip("=")
    if not 43 <= len(verifier or "") <= 128 or not secrets.compare_digest(want, got[2]):
        raise Refused("code_verifier does not match")
    return got[0]
