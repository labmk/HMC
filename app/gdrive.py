"""Off-host copy to Google Drive (HMC#36, docs/architecture.md).

**The contract is a plain rclone remote.** HMC writes `[hmcgdrive]` to `<HMC data>/rclone/
rclone.conf`; zerobyte reads it through its read-only `/host_root` view (`RCLONE_CONFIG_DIR`, a
manifest override set once) and restic copies every schedule's new snapshot to a repository in the
Drive folder `HMC backup`. Google-specific code is only how the token is obtained, so a change on
Google's side breaks onboarding, never the copies already made or the way to read them back.

**Device flow, scope `drive.file`.** The page shows a code and `google.com/device`; the admin
approves on any device and a thread here polls. No redirect reaches HMC (it sits behind a LAN or a
tunnel) and nothing is installed on a laptop. `drive.file` lets HMC and rclone see only what this
client made, which is also the trap: another client cannot see the copies, so recovery is
"download the folder, point restic at it", never "sign in to HMC again".

**Each HMC brings its own Google client** (docs/architecture.md): the admin
creates it in their own Google Cloud project and types it into the fold, so nothing about one
deployment ships in the image. Its consent screen must be published to production, since a client
in Testing gets refresh tokens that die in 7 days.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config, db, ops, overrides, services

_CLIENT_ID = re.compile(r"[0-9A-Za-z-]{1,100}\.apps\.googleusercontent\.com")
_CLIENT_SECRET = re.compile(r"[\x21-\x7e]{8,200}")
SCOPE = "https://www.googleapis.com/auth/drive.file"
DEVICE_URL = "https://oauth2.googleapis.com/device/code"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
DRIVE = "https://www.googleapis.com/drive/v3/"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id"
FOLDER_MIME = "application/vnd.google-apps.folder"
REMOTE = "hmcgdrive"
FOLDER = "HMC backup"
REPO_NAME = "gdrive"
REPO_PATH = "restic"
ENV = "RCLONE_CONFIG_DIR"
TIMEOUT = 15
# `restic init` over rclone to Drive: a dozen small uploads, each a Drive API round trip
INIT_TIMEOUT = 180


def _dir():
    return config.DATA / "rclone"


def host_dir() -> str:
    """The same directory as the host sees it (HMC's data dir is `<root>/data/hmc`, docs/architecture.md)."""
    return os.environ.get("HMC_HOST_DATA", f"{services.HOST_ROOT}/data/hmc").rstrip("/") + "/rclone"


class Error(RuntimeError):
    """A connect or disconnect step failed; the message says which and why."""


# --- Google ------------------------------------------------------------------------------

def _call(method: str, url: str, form: dict | None = None, token: str | None = None,
          body: bytes | None = None, ctype: str | None = None) -> tuple[int, dict]:
    """One request; (status, JSON). Google's OAuth errors are 4xx with a JSON body the device
    flow reads (`authorization_pending`), so an HTTP error is returned, not raised. Tests
    replace it."""
    if form is not None:
        body, ctype = urllib.parse.urlencode(form).encode(), "application/x-www-form-urlencoded"
    headers = {"Accept": "application/json"}
    if ctype:
        headers["Content-Type"] = ctype
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        raise Error(f"Google is not reachable: {e}") from None
    try:
        return status, (json.loads(raw) if raw else {})
    except ValueError:
        return status, {"error": raw[:200].decode(errors="replace")}


def _api(method: str, path: str, token: str, what: str, **kw) -> dict:
    status, r = _call(method, path if path.startswith("https:") else DRIVE + path, token=token, **kw)
    if status >= 400:
        err = r.get("error")
        msg = err.get("message") if isinstance(err, dict) else err
        raise Error(f"Google Drive, {what}: HTTP {status} {msg or ''}".strip())
    return r


def _folder(token: str, known: str | None) -> str:
    """The folder kept from an earlier connect while it is there and not in the bin (the copies
    in it stay readable), else a new `HMC backup`."""
    if known:
        status, r = _call("GET", f"{DRIVE}files/{known}?fields=id,trashed", token=token)
        if status == 200 and not r.get("trashed"):
            return known
    return _api("POST", "files?fields=id", token, "making the folder",
                body=json.dumps({"name": FOLDER, "mimeType": FOLDER_MIME}).encode(),
                ctype="application/json")["id"]


def _probe(token: str, folder: str) -> None:
    """Write and delete one small file in the folder: the token, the scope and the quota."""
    b = "hmc" + secrets.token_hex(8)
    meta = json.dumps({"name": "hmc-probe.txt", "parents": [folder]})
    body = (f"--{b}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
            f"--{b}\r\nContent-Type: text/plain\r\n\r\nHMC connection test\r\n--{b}--\r\n").encode()
    fid = _api("POST", UPLOAD, token, "test upload", body=body,
               ctype=f"multipart/related; boundary={b}")["id"]
    _call("DELETE", f"{DRIVE}files/{fid}", token=token)


def _has_repo(token: str, folder: str) -> bool:
    """`restic/config` in the folder: a repository from an earlier connect, which zerobyte must
    adopt (`isExistingRepository`) rather than init over."""
    def find(name: str, parent: str) -> str | None:
        q = f"name = '{name}' and '{parent}' in parents and trashed = false"
        r = _api("GET", "files?fields=files(id)&q=" + urllib.parse.quote(q), token, "looking for a repository")
        return (r.get("files") or [{}])[0].get("id")
    sub = find(REPO_PATH, folder)
    return bool(sub and find("config", sub))


def _email(token: str) -> str:
    status, r = _call("GET", f"{DRIVE}about?fields=user(emailAddress)", token=token)
    return ((r.get("user") or {}).get("emailAddress") or "") if status == 200 else ""


# --- the rclone remote and HMC's record ---------------------------------------------------

def _write(path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def put_remote(name: str, text: str) -> None:
    """One rclone remote's section, kept as `remotes/<name>.conf` and joined into rclone.conf, so
    Drive and MEGA (offsite.py) never overwrite each other (docs/architecture.md)."""
    _write(_dir() / "remotes" / f"{name}.conf", text)
    _join()


def drop_remote(name: str) -> None:
    try:
        (_dir() / "remotes" / f"{name}.conf").unlink()
    except FileNotFoundError:
        pass
    _join()


def _join() -> None:
    # never no file: zerobyte checks for it only at start (docs/architecture.md)
    parts = sorted((_dir() / "remotes").glob("*.conf"))
    _write(_dir() / "rclone.conf", "# Written by HMC (gdrive.py, offsite.py): one section per connected remote.\n"
           + "".join(f.read_text() for f in parts))


def conf_text(tok: dict, folder: str) -> str:
    expiry = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + int(tok.get("expires_in", 3599))))
    token = json.dumps({"access_token": tok["access_token"], "token_type": "Bearer",
                        "refresh_token": tok["refresh_token"], "expiry": expiry})
    cid, secret = client()
    return (f"[{REMOTE}]\ntype = drive\nclient_id = {cid}\nclient_secret = {secret}\n"
            f"scope = drive.file\nroot_folder_id = {folder}\ntoken = {token}\n")


def client() -> tuple[str, str]:
    """(id, secret) the admin saved, or ("", ""). Kept 0600 beside rclone.conf, which carries the
    same pair in clear because rclone refreshes with it: sealing one copy would protect nothing."""
    try:
        c = json.loads((_dir() / "client.json").read_text())
        return str(c.get("client_id") or ""), str(c.get("client_secret") or "")
    except (OSError, ValueError, AttributeError):
        return "", ""


def client_info() -> dict:
    """What the page may show: the ID, who saved it and when. Never the secret."""
    try:
        c = json.loads((_dir() / "client.json").read_text())
    except (OSError, ValueError):
        return {}
    return {k: c.get(k) for k in ("client_id", "saved_at", "by")} if c.get("client_id") else {}


def _connected() -> bool:
    return bool(state().get("connected_at"))


def save_client(client_id: str, client_secret: str, who: str) -> str:
    """Keep the admin's own OAuth client. Locked while connected: the copies belong to the client
    (drive.file) and rclone.conf refreshes with this pair, so a new one means Disconnect first."""
    client_id, client_secret = client_id.strip(), client_secret.strip()
    if _connected():
        raise Error("Disconnect Google Drive before changing its client")
    if not _CLIENT_ID.fullmatch(client_id):
        raise Error("that is not a Google OAuth client ID (it ends in .apps.googleusercontent.com)")
    if not _CLIENT_SECRET.fullmatch(client_secret):
        raise Error("the client secret is missing or has spaces in it")
    cancel()
    _write(_dir() / "client.json", json.dumps({"client_id": client_id, "client_secret": client_secret,
                                               "saved_at": int(time.time()), "by": who}, indent=1))
    return "Google client saved"


def remove_client() -> str:
    if _connected():
        raise Error("Disconnect Google Drive before removing its client")
    cancel()
    try:
        (_dir() / "client.json").unlink()
    except FileNotFoundError:
        pass
    return "Google client removed"


def _conf_token() -> dict | None:
    try:
        for line in (_dir() / "remotes" / f"{REMOTE}.conf").read_text().splitlines():
            if line.startswith("token = "):
                return json.loads(line[len("token = "):])
    except (OSError, ValueError):
        pass
    return None


def state() -> dict:
    try:
        return json.loads((_dir() / "gdrive.json").read_text())
    except (OSError, ValueError):
        return {}


def _save_state(st: dict) -> None:
    _write(_dir() / "gdrive.json", json.dumps(st, indent=1))


# --- zerobyte ----------------------------------------------------------------------------

def _service(con) -> str:
    mode, svc, why = services.mode(con, "backup")
    if mode != "enroll":
        raise Error(f"{why}, so HMC cannot add the copy to its schedules")
    return svc


def _ensure_env(svc: str, who: str, issue) -> str:
    """zerobyte reads HMC's rclone.conf: the env override, applied with a same-tag update (its
    snapshot, health check and rollback) when it is not set yet. Returns a note."""
    con = db.connect()
    try:
        want = services.container_path(con, svc, host_dir())
        if not want:
            raise Error(f"zerobyte mounts no host path over {host_dir()}")
        m = ops.settings(con, svc)["manifest"] or {}
        if (m.get("env") or {}).get(ENV) == want:
            return ""
        wanted = overrides.strip(m)
        wanted["env"] = {**(wanted.get("env") or {}), ENV: want}
        try:
            ops.save_manifest(con, svc, wanted, who)
        except ops.SettingsError as e:
            raise Error(f"zerobyte's manifest: {e}") from None
        tag = m["image"].rsplit(":", 1)[1]
    finally:
        con.close()
    try:
        ops._claim(svc)
    except ops.Busy as e:
        raise Error(f"{e}; connect again when it ends") from None
    try:
        op = ops.update(svc, tag, who, issue)
    finally:
        ops._release(svc)
    con = db.connect()
    try:
        r = con.execute("SELECT state, detail FROM ops WHERE id=?", (op,)).fetchone()
    finally:
        con.close()
    if r["state"] != "ok":
        raise Error(f"zerobyte restarted with the rclone config did not come back healthy "
                    f"(operation {op}, {r['state']}: {r['detail']})")
    return f"zerobyte restarted to read it (operation {op})"


def _repo(con, svc: str, existing: bool) -> dict:
    for r in services._zb(con, svc, "GET", "api/v1/repositories"):
        c = r.get("config") or {}
        if c.get("backend") == "rclone" and c.get("remote") == REMOTE:
            return r
    r = services._zb(con, svc, "POST", "api/v1/repositories", {
        "name": REPO_NAME, "compressionMode": "auto",
        "config": {"backend": "rclone", "remote": REMOTE, "path": REPO_PATH, "isExistingRepository": existing}},
        timeout=INIT_TIMEOUT)
    return r.get("repository", r)


def _mirrors(con, svc: str, sid: str) -> list[dict]:
    return services._zb(con, svc, "GET", f"api/v1/backups/{sid}/mirrors") or []


def _put_mirrors(con, svc: str, sid: str, keep: list[dict]) -> None:
    services._zb(con, svc, "PUT", f"api/v1/backups/{sid}/mirrors",
                 {"mirrors": [{"repositoryId": m["repositoryId"], "enabled": bool(m["enabled"])} for m in keep]})


def rids(st: dict) -> set:
    """Every id zerobyte may name a repository by. zerobyte 0.43 takes either on a write but
    lists a mirror by its short id, so a match on the long id alone never found HMC's own
    mirror: the page showed a connected target on no schedule (MEGA, 2026-10-19)."""
    return {i for i in (st.get("repository") or st.get("id"), st.get("repository_short") or st.get("shortId")) if i}


def _mirror_all(con, svc: str, repo: dict) -> tuple[int, list[str]]:
    """The repository as an enabled mirror of every schedule, the other mirrors kept."""
    added, failed = 0, []
    ids = rids(repo)
    for b in services._zb(con, svc, "GET", "api/v1/backups"):
        try:
            cur = [m for m in _mirrors(con, svc, b["shortId"]) if m["repositoryId"] not in ids]
            _put_mirrors(con, svc, b["shortId"], cur + [{"repositoryId": repo["id"], "enabled": True}])
            added += 1
        except services.Step as e:
            failed.append(f"{b['name']}: {e}")
    return added, failed


def _unmirror_all(con, svc: str, ids: set) -> int:
    """The repository off every schedule, the other mirrors kept. Returns how many changed."""
    removed = 0
    for b in services._zb(con, svc, "GET", "api/v1/backups"):
        cur = _mirrors(con, svc, b["shortId"])
        keep = [m for m in cur if m["repositoryId"] not in ids]
        if len(keep) != len(cur):
            _put_mirrors(con, svc, b["shortId"], keep)
            removed += 1
    return removed


# --- connect, in a thread ----------------------------------------------------------------

_lock = threading.Lock()
_pending: dict = {}      # the device code being approved, and the last outcome for the page


def available() -> bool:
    return all(client())


def start(who: str, issue) -> dict:
    """Ask Google for a device code and poll for the approval in a thread."""
    if not available():
        raise Error("save a Google client first")
    with _lock:
        if _pending.get("state") in ("waiting", "finishing") and _pending.get("expires_at", 0) > time.time():
            return dict(_pending)
        status, r = _call("POST", DEVICE_URL, form={"client_id": client()[0], "scope": SCOPE})
        if status != 200 or "device_code" not in r:
            raise Error(f"Google refused the sign-in request: HTTP {status} "
                        f"{r.get('error_description') or r.get('error') or ''}".strip())
        _pending.clear()
        _pending.update(state="waiting", who=who, user_code=r["user_code"],
                        url=r.get("verification_url") or r.get("verification_uri") or "https://www.google.com/device",
                        expires_at=time.time() + int(r.get("expires_in", 1800)),
                        interval=int(r.get("interval", 5)), device_code=r["device_code"])
        out = dict(_pending)
    threading.Thread(target=_poll, args=(r["device_code"], who, issue), name="gdrive-connect", daemon=True).start()
    return out


def _outcome(device_code: str, **kw) -> None:
    with _lock:
        if _pending.get("device_code") == device_code:
            _pending.update(kw)


def _poll(device_code: str, who: str, issue, sleep=time.sleep) -> None:
    interval = _pending.get("interval", 5)
    cid, secret = client()
    while True:
        sleep(interval)
        with _lock:
            if _pending.get("device_code") != device_code:
                return       # cancelled or replaced by a new start
            if _pending.get("expires_at", 0) < time.time():
                _pending.update(state="error", error="The code expired before it was approved; connect again.")
                return
        try:
            status, r = _call("POST", TOKEN_URL, form={
                "client_id": cid, "client_secret": secret, "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        except Error:
            continue         # a network blip is not a refusal; the code's expiry ends the loop
        err = r.get("error")
        if status == 200 and r.get("access_token"):
            break
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        msg = {"access_denied": "The Google sign-in was declined.",
               "expired_token": "The code expired before it was approved; connect again."}.get(
            err, f"Google refused the token: {r.get('error_description') or err or status}")
        _outcome(device_code, state="error", error=msg)
        return
    _outcome(device_code, state="finishing")
    try:
        note = finish(r, who, issue)
    except (Error, services.Step) as e:
        _outcome(device_code, state="error", error=str(e))
        return
    except Exception as e:  # the page must not say "finishing" forever
        print(f"hmc: gdrive connect: {e!r}", flush=True)
        _outcome(device_code, state="error", error=f"internal error: {e}")
        return
    _outcome(device_code, state="done", note=note)


def cancel() -> None:
    with _lock:
        _pending.clear()


def pending() -> dict:
    with _lock:
        return {k: v for k, v in _pending.items() if k != "device_code"}


def finish(tok: dict, who: str, issue) -> str:
    """With the approved token: the folder, a test write, the rclone remote, zerobyte reading
    it, the repository, a mirror on every schedule. Returns the line for the page."""
    access = tok["access_token"]
    if not tok.get("refresh_token"):
        raise Error("Google sent no refresh token, so the copy would stop within an hour; "
                    "remove HMC's access at myaccount.google.com/permissions and connect again")
    con = db.connect()
    try:
        svc = _service(con)
    finally:
        con.close()
    st = state()
    folder = _folder(access, st.get("folder_id"))
    _probe(access, folder)
    existing = _has_repo(access, folder)
    email = _email(access)
    put_remote(REMOTE, conf_text(tok, folder))
    restarted = _ensure_env(svc, who, issue)
    con = db.connect()
    try:
        repo = _repo(con, svc, existing)
        added, failed = _mirror_all(con, svc, repo)
        _save_state({"folder_id": folder, "email": email, "repository": repo["id"],
                     "repository_short": repo.get("shortId"), "connected_at": int(time.time()), "by": who})
        db.audit(con, who, "backup.offsite.connect", svc,
                 f"Google Drive {email or '(account not shown)'}, folder {folder}, {added} schedule(s)")
    finally:
        con.close()
    line = f"Google Drive connected{f' as {email}' if email else ''}: {added} schedule(s) copy there after each run"
    if restarted:
        line += f"; {restarted}"
    if failed:
        line += "; not added: " + "; ".join(failed)
    return line


def disconnect(con, who: str) -> str:
    """Mirrors off every schedule, the token revoked, the remote emptied. The folder, its
    copies and zerobyte's repository entry stay, so a reconnect picks them up."""
    st = state()
    if not st.get("repository"):
        raise Error("Google Drive is not connected")
    svc = _service(con)
    removed = _unmirror_all(con, svc, rids(st))
    tok = _conf_token()
    revoked = False
    if tok and tok.get("refresh_token"):
        try:
            revoked = _call("POST", REVOKE_URL, form={"token": tok["refresh_token"]})[0] == 200
        except Error:
            pass
    drop_remote(REMOTE)
    _save_state({k: st[k] for k in ("folder_id", "repository", "repository_short") if k in st})
    cancel()
    db.audit(con, who, "backup.offsite.disconnect", svc, f"{removed} schedule(s), token revoked: {revoked}")
    return (f"Google Drive disconnected: the copy is off {removed} schedule(s)"
            + ("" if revoked else "; Google did not confirm the revoke, remove HMC at myaccount.google.com/permissions")
            + "; the folder and its copies stay")


def report(con) -> dict:
    """What the fold shows of Drive: availability, the device code being approved, the
    connection. Each schedule's last copy is offsite.report's table, for every target at once."""
    out = {"available": available(), "client": client_info(), "pending": pending(), "state": state(), "error": ""}
    out["mode"], out["svc"], out["why"] = services.mode(con, "backup")
    return out
