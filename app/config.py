"""What HMC reads from its environment at import: where it lives and who it trusts.
The operator-facing settings (registry, discovery range, plain-http hosts, health-check host,
alarm chat) are NOT here: they live in settings.py, saved on Settings or System, with the old
HMC_* variables as seeds only (G14, docs/architecture.md).

HMC_ORIGIN      the origin people use, and the `aud` of every hm-access token
                (hmkit contract/spec.md §3: the audience is HMC's origin, not an app)
HMC_DATA        directory holding `hmc.sqlite` and `keys/`
HMC_ADMIN_USER  retired in 1.22.0 (and HMC_ADMIN_HASH): ignored with one log line. A lost
                last admin comes back with the recovery code (onboard.py, REQUIREMENTS G15)
HMC_SECRETS_KEY base64 of exactly 32 bytes (standard or urlsafe): the AES-256-GCM key that
                seals central secrets at rest (vault.py, HMC#60). Lives in the stack's Secret,
                NOT under HMC_DATA, so a copy of the data dir alone holds only ciphertext.
                Absent or invalid: nothing is stored, secrets are typed per holding
HMC_INSECURE_COOKIE=1   TEST ONLY: drops Secure so a plain-http client can sign in
"""
from __future__ import annotations

import base64
import binascii
import logging
import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
KIT = ROOT / "vendor" / "hmkit"

ORIGIN = os.environ.get("HMC_ORIGIN", "http://localhost:8144").rstrip("/")
DATA = Path(os.environ.get("HMC_DATA", str(ROOT / "data")))
INSECURE_COOKIE = os.environ.get("HMC_INSECURE_COOKIE") == "1"
# HMC on its own LAN port, where a product calls it back (zerobyte's pre-backup webhook, HMC#62)
LAN_PORT = int(os.environ.get("HMC_LAN_PORT", "8144"))


def _secrets_key(raw: str | None) -> bytes | None:
    """The 32-byte vault key, or None. A bad value is treated as absent and named by
    variable only: the value itself must never reach a log (it is the key)."""
    if not raw:
        return None
    raw = raw.strip()
    for decode in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            key = decode(raw + "=" * (-len(raw) % 4))
        except (binascii.Error, ValueError):
            continue
        if len(key) == 32:
            return key
    logging.getLogger("hmc").warning("HMC_SECRETS_KEY is not base64 of 32 bytes; "
                                     "central secrets will not be stored")
    return None


SECRETS_KEY: bytes | None = _secrets_key(os.environ.get("HMC_SECRETS_KEY"))


ADMIN_ENV_SET = bool(os.environ.get("HMC_ADMIN_USER") or os.environ.get("HMC_ADMIN_HASH"))


def version() -> str:
    override = os.environ.get("HMC_VERSION")
    if override:
        return override
    return (ROOT / "VERSION").read_text().strip()


VERSION = version()
ACCESS_TTL = 900                # hmkit contract/spec.md §3: at most 900 s
REFRESH_TTL = 30 * 24 * 3600    # the default of settings auth.idle_days; read refresh_ttl()
