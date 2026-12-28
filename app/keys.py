"""Keys and break-glass secrets of catalogue apps (S7a Part D2, docs/architecture.md).

**The admin secret** an entry names (`admin.secret`: Grafana's admin password, Vaultwarden's
`ADMIN_TOKEN`) is generated at install like every other secret, then held here sealed
(vault.py) and shown once to the person who installed it, as hmadmin's passphrase is
(access.keep_reveal). Held, because the key step signs in with it, and a failed step is run
again from the app page without anyone typing it. Never shown again: a second showing is a
second place it can leak, and the product's own password change is the way back.

**The key** (`key.kind`) is what HMC creates through the product's own API after the first
healthy start (§16: no file edits, no database writes): Grafana's service account token,
zerobyte's API key. A
failed step leaves the app running and records the API's answer; the Monitoring fold stays in
describe mode until a key is held (HMC#62: the mode follows the key).

Without a secrets key (HMC_SECRETS_KEY) nothing is held: the admin secret is lost with the
install (podman still holds it) and the key is created but not kept, said so on the page.
"""
from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import db, registry, vault

KINDS = ("grafana", "zerobyte")
TIMEOUT = 10


def _ref(app: str, what: str) -> str:
    return f"appkey:{app}:{what}"


def hold(con, app: str, what: str, value: str | None, detail: str) -> bool:
    """Record `what` ("admin" or "key") for `app`: sealed when there is a value and a secrets
    key, else only the detail. True when the value is held."""
    blob = vault.seal(_ref(app, what), value) if value else None
    if value and not blob:
        detail = "not kept: HMC has no secrets key"
    con.execute("INSERT OR REPLACE INTO app_keys(app, what, blob, detail, at) VALUES (?,?,?,?,?)",
                (app, what, blob, detail, int(time.time())))
    return blob is not None


def held(con, app: str, what: str) -> str | None:
    r = con.execute("SELECT blob FROM app_keys WHERE app=? AND what=?", (app, what)).fetchone()
    return vault.open_(_ref(app, what), r["blob"]) if r else None


def state(con, app: str) -> dict:
    """{what: {"held": bool, "detail": str, "at": int}} for the page; no values."""
    out = {}
    for r in con.execute("SELECT what, blob, detail, at FROM app_keys WHERE app=?", (app,)):
        out[r["what"]] = {"held": vault.open_(_ref(app, r["what"]), r["blob"]) is not None,
                          "detail": r["detail"], "at": r["at"]}
    return out


def forget(con, app: str) -> None:
    con.execute("DELETE FROM app_keys WHERE app=?", (app,))


class StepError(Exception):
    """The product's API refused or did not answer; the text goes on the app page."""


def _call(method: str, url: str, user: str | None, password: str | None,
          body: dict | None = None, cookies: dict | None = None) -> dict:
    """One JSON request: basic auth with `user`, or (user None) the session `cookies`, which
    the answer's Set-Cookie updates. Carried by hand, not by a cookie jar: the product's
    public address is https, so its session cookie is `Secure`, and a jar never sends that to
    the http LAN address HMC asks on."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if user is not None:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode())
    req.add_header("Accept", "application/json")
    if cookies is not None:
        # better-auth refuses a cookie session's POST without an Origin it trusts; ours is the
        # address asked, which the entry lists (zerobyte: TRUSTED_ORIGINS {lan})
        u = urllib.parse.urlsplit(url)
        req.add_header("Origin", f"{u.scheme}://{u.netloc}")
        if cookies:
            req.add_header("Cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()))
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            if cookies is not None:
                for c in r.headers.get_all("Set-Cookie") or []:
                    k, _, v = c.split(";", 1)[0].partition("=")
                    cookies[k.strip()] = v.strip()
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        # The body is the product's message ("service account already exists"); never ours.
        msg = e.read()[:200].decode(errors="replace")
        raise StepError(f"{method} {urllib.parse.urlsplit(url).path}: HTTP {e.code} {msg}".strip()) from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise StepError(f"{method} {urllib.parse.urlsplit(url).path}: {e}") from None


def grafana(base: str, user: str, password: str, name: str) -> str:
    """A service account `name` with role Admin, then a new token of it. Admin, because the
    Monitoring fold's enroll mode (HMC#62) writes folders, dashboards and alert rules. An
    account left by an earlier try is reused: Grafana refuses a second one of the same name."""
    try:
        sa = _call("POST", base + "api/serviceaccounts", user, password,
                   {"name": name, "role": "Admin", "isDisabled": False})
    except StepError as e:
        if "HTTP 400" not in str(e) and "HTTP 409" not in str(e):
            raise
        found = _call("GET", base + "api/serviceaccounts/search?query=" + urllib.parse.quote(name),
                      user, password)
        sa = next((a for a in found.get("serviceAccounts") or [] if a.get("name") == name), None)
        if not sa:
            raise
    tok = _call("POST", base + f"api/serviceaccounts/{sa['id']}/tokens", user, password,
                {"name": f"{name}-{int(time.time())}"})
    if not tok.get("key"):
        raise StepError("token created without a key in the answer")
    return tok["key"]


def zerobyte(base: str, user: str, password: str, name: str) -> str:
    """An API key of the admin `user` that never expires. zerobyte reads no admin from its
    environment: a new instance has no user until the first sign-up, which becomes its admin, so
    the step makes that sign-up when /api/v1/auth/status says there is none. Creating a key needs a
    browser session (an API key cannot make another) and the password a second time.
    `hasDownloadedResticPassword: false` sends the first person who signs in to download the
    restic password, as a manual setup does. A key left by an earlier try stays: zerobyte allows
    several of one name, and a key is never shown twice, so it cannot be reused."""
    jar: dict = {}
    if not _call("GET", base + "api/v1/auth/status", None, None, cookies=jar).get("hasUsers"):
        _call("POST", base + "api/auth/sign-up/email", None, None, cookies=jar, body={
            "email": f"{user}@hmc.invalid", "password": password, "name": user,
            "username": user, "displayUsername": user, "hasDownloadedResticPassword": False})
    _call("POST", base + "api/auth/sign-in/username", None, None, cookies=jar,
          body={"username": user, "password": password})
    key = _call("POST", base + "api/v1/auth/api-keys", None, None, cookies=jar,
                body={"name": name, "password": password, "expiresIn": None})
    if not key.get("key"):
        raise StepError("key created without a key in the answer")
    return key["key"]


STEPS = {"grafana": grafana, "zerobyte": zerobyte}


def base_url(row) -> str:
    """The product on its own port, under its base path: the API is asked where HMC's health
    check asks, never through HMC's origin (Traefik would add HMC's sign-in in front)."""
    return (row["upstream"] or "").rstrip("/") + (row["base_path"] or "") + "/"


def run_step(app: str, spec: dict, admin_user: str | None, who: str) -> str:
    """The entry's key step for `app`, with the held admin secret. Returns the line for the
    page and the audit; the outcome is recorded whatever happened."""
    con = db.connect()
    try:
        row = registry.get(con, app)
        password = held(con, app, "admin")
        if not row or not row["upstream"]:
            line = "no address to ask"
        elif password is None:
            line = "no admin secret held to sign in with"
        else:
            line = ""
    finally:
        con.close()
    key = None
    if not line:
        try:
            key = STEPS[spec["kind"]](base_url(row), admin_user or "admin", password, spec["name"])
            line = "key created"
        except StepError as e:
            line = str(e)
    con = db.connect()
    try:
        kept = hold(con, app, "key", key, line)
        if key and not kept:
            line = "key created, not kept: HMC has no secrets key"
        db.audit(con, who, "app-key", app, line[:300])
    finally:
        con.close()
    return line
