"""Central secrets at rest (HMC#60): AES-256-GCM under `config.SECRETS_KEY`.

Stored form `v1:` + base64(nonce + ciphertext), a fresh random 12-byte nonce per seal.
The associated data is the ref id, so a blob copied onto another ref row does not open
(a swap in the database file must not make HMC push one secret under another's name).
No key configured means nothing is sealed and nothing opens: callers fall back to the
admin typing the value. Neither function raises and neither logs, because the inputs
are the secret and the key.
"""
from __future__ import annotations

import base64
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import config

PREFIX = "v1:"


def seal(ref_id: str, secret: str) -> str | None:
    key = config.SECRETS_KEY
    if not key:
        return None
    nonce = os.urandom(12)
    blob = AESGCM(key).encrypt(nonce, secret.encode(), ref_id.encode())
    return PREFIX + base64.b64encode(nonce + blob).decode()


def open_(ref_id: str, blob: str | None) -> str | None:
    key = config.SECRETS_KEY
    if not key or not blob or not blob.startswith(PREFIX):
        return None
    try:
        raw = base64.b64decode(blob[len(PREFIX):], validate=True)
        if len(raw) < 12 + 16:
            return None
        return AESGCM(key).decrypt(raw[:12], raw[12:], ref_id.encode()).decode()
    except (InvalidTag, ValueError, TypeError):
        return None
