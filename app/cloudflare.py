"""HMC's own Cloudflare API token (docs/architecture.md step 0, docs/architecture.md).

The operator creates the token in the Cloudflare dashboard and enters it on System, Cloudflare.
Before HMC keeps it, `check` proves it: `/user/tokens/verify` must say `active`, then one read per
permission the edge needs (the zone, its DNS records, the account's tunnels). A token missing any
of them is refused, naming which. The token is write-only from the page's side: the page shows
its fingerprint and the checks, never the text. HMC needs the text itself for Part E step 1, so
it lives in HMC_DATA/keys/cloudflare.token (0600, beside the signing key, in the `hmc` backup).

Limits, said on the page too: a read proves DNS Read, not DNS Edit (there is no dry-run write),
and excess rights cannot be listed by the API, so "exactly these three" is asked, not enforced.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config
from .central import fp

API = os.environ.get("HMC_CF_API", "https://api.cloudflare.com/client/v4").rstrip("/")

# What the operator creates, in the dashboard's own words, and the read that shows each is there.
PERMISSIONS = (
    ("tunnel", "Account", "Cloudflare Tunnel", "Edit",
     "create a tunnel, write its ingress, read its connector token"),
    ("dns", "Zone", "DNS", "Edit", "the CNAME from the app's host to its tunnel"),
    ("zone", "Zone", "Zone", "Read", "find the zone id from the hostname"),
)


def _keys():
    return config.DATA / "keys"


def _token_path():
    return _keys() / "cloudflare.token"


def _state_path():
    return _keys() / "cloudflare.json"


def default_zone() -> str:
    """The household zone, guessed from HMC's own host: the last two labels."""
    host = urllib.parse.urlsplit(config.ORIGIN).hostname or ""
    return ".".join(host.split(".")[-2:]) if host.count(".") >= 1 else ""


def _get(token: str, path: str) -> tuple[int, dict]:
    return call(token, "GET", path)


def call(token: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """One API request; (status, JSON body). Status 0 = no answer."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return 0, {"errors": [{"message": str(e)}]}


def why(status: int, body: dict) -> str:
    msgs = [m.get("message", "") for m in body.get("errors") or [] if isinstance(m, dict)]
    return f"{status or 'no answer'}: {'; '.join(m for m in msgs if m) or 'refused'}"


def check(token: str, zone: str, get=None) -> dict:
    """Prove the token. Returns {ok, checks: {key: (passed, detail)}, zone, zone_id, account_id}.
    Stops at the first failure a later read depends on, and marks the rest not checked."""
    get = get or _get
    checks: dict[str, tuple[bool, str]] = {}
    out = {"ok": False, "checks": checks, "zone": zone, "zone_id": None, "account_id": None}
    status, body = get(token, "/user/tokens/verify")
    if status != 200 or (body.get("result") or {}).get("status") != "active":
        checks["active"] = (False, "not active: " + why(status, body))
        return out
    checks["active"] = (True, "active")
    status, body = get(token, "/zones?" + urllib.parse.urlencode({"name": zone}))
    zones = (body.get("result") or []) if status == 200 else []
    if not zones:
        checks["zone"] = (False, f"cannot read zone {zone}: " + (why(status, body) if status != 200
                                                                  else "not visible to this token"))
        return out
    z = zones[0]
    out["zone_id"], out["account_id"] = z.get("id"), (z.get("account") or {}).get("id")
    checks["zone"] = (True, f"reads {zone}")
    status, body = get(token, f"/zones/{out['zone_id']}/dns_records?per_page=1")
    checks["dns"] = ((True, "reads DNS records") if status == 200 else
                     (False, "cannot read DNS records: " + why(status, body)))
    status, body = get(token, f"/accounts/{out['account_id']}/cfd_tunnel?per_page=1&is_deleted=false")
    checks["tunnel"] = ((True, "reads tunnels") if status == 200 else
                        (False, "cannot read tunnels: " + why(status, body)))
    out["ok"] = all(passed for passed, _ in checks.values())
    return out


def missing(result: dict) -> list[str]:
    """The permission names a failed check stands for, for the refusal message."""
    names = {p[0]: f"{p[1]}: {p[2]} {p[3]}" for p in PERMISSIONS}
    names["active"] = "an active token"
    return [names[k] for k, (passed, _) in result["checks"].items() if not passed]


def save(token: str, result: dict) -> None:
    """Keep a verified token. Both files are written whole and renamed in, token first, so a
    crash leaves either the old pair or a token whose state still names the old fingerprint."""
    keys = _keys()
    keys.mkdir(parents=True, exist_ok=True, mode=0o700)
    state = {"fp": fp(token), "zone": result["zone"], "zone_id": result["zone_id"],
             "account_id": result["account_id"], "verified_at": int(time.time()),
             "checks": {k: list(v) for k, v in result["checks"].items()}}
    for path, text in ((_token_path(), token), (_state_path(), json.dumps(state, indent=1))):
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)


def state() -> dict | None:
    """What the page shows: fingerprint, zone, checks. None until a token is kept."""
    try:
        s = json.loads(_state_path().read_text())
    except (FileNotFoundError, ValueError):
        return None
    return s if _token_path().exists() else None


def token() -> str | None:
    """The kept token, for Part E's calls; None means no Cloudflare call is made."""
    s = state()
    if not s:
        return None
    t = _token_path().read_text().strip()
    return t if fp(t) == s["fp"] else None
