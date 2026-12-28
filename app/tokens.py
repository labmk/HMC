"""hm-access/1: issue and verify (hmkit contract/spec.md §3).

The signing key is generated on first start into HMC_DATA/keys/signing.key,
mode 0600, and never leaves the pod: apps get the public half as a JWKS from
/_hmc/api/keys. Signing uses `cryptography`, never the kit's pure-Python
reference (hmtoken.py says so itself: not constant-time).

`verify` implements the spec's eleven rules in the spec's order, verdict names
exactly as `vectors.json` expects them. HMC verifies its own tokens with it
(`me`, `apps`, the pages), and tests/test_tokens.py holds it to the vectors so
HMC and every app reach the same verdict on the same bytes.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from . import config

ISS = "hmc"
LEEWAY = 30


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Signer:
    def __init__(self, seed: bytes):
        self._key = Ed25519PrivateKey.from_private_bytes(seed)
        self.public = self._key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.kid = hashlib.sha256(self.public).hexdigest()[:16]

    def jwk(self) -> dict:
        return {"kty": "OKP", "crv": "Ed25519", "x": b64u(self.public),
                "kid": self.kid, "alg": "EdDSA", "use": "sig"}

    def jwks(self) -> dict:
        return {"keys": [self.jwk()]}

    def issue(self, sub: str, aud: str | None = None, now: int | None = None,
              ttl: int = config.ACCESS_TTL, apps: dict | None = None) -> str:
        now = int(time.time()) if now is None else now
        header = {"alg": "EdDSA", "typ": "JWT", "kid": self.kid}
        claims = {"iss": ISS, "aud": aud or config.ORIGIN, "sub": sub,
                  "iat": now, "exp": now + ttl, "jti": secrets.token_urlsafe(12)}
        if apps is not None:
            claims["apps"] = apps        # contract 1.65 §3: {app: "user"|"admin"}
        signing_input = (b64u(json.dumps(header, separators=(",", ":")).encode()) + "." +
                         b64u(json.dumps(claims, separators=(",", ":")).encode()))
        return signing_input + "." + b64u(self._key.sign(signing_input.encode()))


def load_signer() -> Signer:
    """Read the key, or make it once. O_EXCL so two workers starting together
    cannot each write a different key and sign with it."""
    keys = config.DATA / "keys"
    keys.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = keys / "signing.key"
    if not path.exists():
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as f:
                f.write(secrets.token_bytes(32))
    seed = path.read_bytes()
    if len(seed) != 32:
        raise SystemExit(f"{path} must hold a 32-byte Ed25519 seed, holds {len(seed)} bytes")
    return Signer(seed)


def _public_keys(jwks: dict) -> dict[str, bytes]:
    out = {}
    for k in jwks.get("keys", []):
        if k.get("kty") == "OKP" and k.get("crv") == "Ed25519" and "kid" in k:
            out[k["kid"]] = unb64u(k["x"])
    return out


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def verify(token: str, jwks: dict, aud: str, now: int) -> tuple[str, dict]:
    """(verdict, claims). Verdict "valid" or the first failing rule's name."""
    parts = token.split(".") if isinstance(token, str) else []
    if len(parts) != 3:
        return "malformed", {}
    try:
        header = json.loads(unb64u(parts[0]))
        claims = json.loads(unb64u(parts[1]))
        sig = unb64u(parts[2])
    except (ValueError, UnicodeDecodeError):
        return "malformed", {}
    if not isinstance(header, dict) or not isinstance(claims, dict):
        return "malformed", {}
    if header.get("alg") != "EdDSA":
        return "alg", {}
    pubs = _public_keys(jwks)
    kid = header.get("kid")
    if not isinstance(kid, str) or kid not in pubs:
        return "kid", {}
    try:
        Ed25519PublicKey.from_public_bytes(pubs[kid]).verify(
            sig, (parts[0] + "." + parts[1]).encode())
    except (InvalidSignature, ValueError):
        return "signature", {}
    if claims.get("iss") != ISS:
        return "iss", {}
    if claims.get("aud") != aud:
        return "aud", {}
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        return "sub", {}
    iat, exp = claims.get("iat"), claims.get("exp")
    if not _is_int(iat) or not _is_int(exp):
        return "exp", {}
    if exp - iat > config.ACCESS_TTL:
        return "ttl", {}
    if now > exp + LEEWAY:
        return "expired", {}
    if iat > now + LEEWAY:
        return "iat", {}
    return "valid", claims
