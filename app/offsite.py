"""Off-host targets beside Google Drive, and which schedule goes where (docs/architecture.md).

**Each target is one zerobyte repository**, added as a mirror to schedules; zerobyte copies after
each run. The mirrors are the only record of what goes where ("not every job
needs it"), so the table on the page reads and writes them and HMC keeps no second copy.

- **S3-compatible** and **SFTP** are zerobyte's own backends: the credential goes to zerobyte's
  repository entry and nowhere else. SFTP takes a key, never a password (zerobyte 0.43's schema),
  so HMC makes one ed25519 key and shows its public half.
- **MEGA** is an rclone remote beside Drive's, its password in rclone's obscured form. Obscured is
  not encrypted: the file is 0600, as Drive's token is. An account with two-step login works
 : rclone's mega backend logs in once with the code and keeps the session
  (`session_id`, `master_key`), and a run that has them never asks for a code. zerobyte reads
  this file read-only, so HMC does that one login itself, in a one-off container of zerobyte's
  own image (agent `run`: the same rclone that copies), and writes the remote with the session.
  Every account logs in that way, so a wrong password is refused at Connect, not at the first copy.
- **Disconnect** deletes zerobyte's repository entry, which holds the credential; zerobyte's
  delete removes only its own row, never the copies. A reconnect finds them and reuses them.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import agent, db, gdrive, services

KINDS = ("gdrive", "s3", "sftp", "mega")
LABEL = {"gdrive": "Google Drive", "s3": "S3-compatible", "sftp": "SFTP", "mega": "MEGA"}
REPO_NAME = {"s3": "hmc-s3", "sftp": "hmc-sftp", "mega": "hmc-mega"}
MEGA_REMOTE = "hmcmega"
MEGA_PATH = "HMC backup/restic"
SFTP_KEY = "sftp_ed25519"
Error = gdrive.Error

_HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:]+\]")
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_TOKEN = re.compile(r"[\x21-\x7e]{1,200}")
_USER = re.compile(r"[A-Za-z0-9._@+-]{1,100}")
_EMAIL = re.compile(r"[^@\s]{1,100}@[^@\s]{1,200}\.[^@\s]{1,50}")
_KNOWN = re.compile(r"\S+ (ssh-[a-z0-9-]+|ecdsa-[a-z0-9-]+) [A-Za-z0-9+/]+=*( .*)?")


def state(kind: str) -> dict:
    if kind == "gdrive":
        return gdrive.state()
    try:
        return json.loads((gdrive._dir() / f"{kind}.json").read_text())
    except (OSError, ValueError):
        return {}


def _save(kind: str, st: dict) -> None:
    gdrive._write(gdrive._dir() / f"{kind}.json", json.dumps(st, indent=1))


def connected(kind: str) -> bool:
    st = state(kind)
    return bool(st.get("connected_at") and st.get("repository"))


# --- rclone's obscured form ----------------------------------------------------------------

# rclone's fixed key (fs/config/obscure). Checked against `rclone reveal` in zerobyte's image,
# rclone 1.75.1, 2026-10-19.
_OBSCURE_KEY = bytes((0x9c, 0x93, 0x5b, 0x48, 0x73, 0x0a, 0x55, 0x4d, 0x6b, 0xfd, 0x7c, 0x63, 0xc8, 0x86, 0xa9, 0x2b,
                      0xd3, 0x90, 0x19, 0x8e, 0xb8, 0x12, 0x8a, 0xfb, 0xf4, 0xde, 0x16, 0x2b, 0x8b, 0x95, 0xf6, 0x38))


def obscure(text: str) -> str:
    iv = os.urandom(16)
    enc = Cipher(algorithms.AES(_OBSCURE_KEY), modes.CTR(iv)).encryptor()
    return base64.urlsafe_b64encode(iv + enc.update(text.encode()) + enc.finalize()).decode().rstrip("=")


# --- the SFTP key ------------------------------------------------------------------------

def _sftp_key() -> Ed25519PrivateKey:
    path = gdrive._dir() / SFTP_KEY
    try:
        return serialization.load_ssh_private_key(path.read_bytes(), password=None)
    except (OSError, ValueError):
        k = Ed25519PrivateKey.generate()
        gdrive._write(path, k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                            serialization.NoEncryption()).decode())
        return k


def sftp_public() -> str:
    """The line to put in the remote's `authorized_keys`. Made on first view, one per HMC."""
    pub = _sftp_key().public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    return pub.decode() + " hmc-backup"


# --- connect -----------------------------------------------------------------------------

def _s3(f: dict) -> tuple[dict, dict, str]:
    endpoint = f.get("endpoint", "").strip().rstrip("/")
    bucket = f.get("bucket", "").strip()
    key_id, secret = f.get("access_key_id", "").strip(), f.get("secret_access_key", "").strip()
    if not re.fullmatch(r"https?://[^\s/]+(/[^\s]*)?", endpoint):
        raise Error("the endpoint is a URL, for example https://s3.eu-central-003.backblazeb2.com")
    if not _BUCKET.fullmatch(bucket):
        raise Error("the bucket name is 3 to 63 lowercase letters, digits, dots or dashes")
    if not _TOKEN.fullmatch(key_id) or not _TOKEN.fullmatch(secret):
        raise Error("the access key ID and the secret are both needed, without spaces")
    cfg = {"backend": "s3", "endpoint": endpoint, "bucket": bucket, "accessKeyId": key_id,
           "secretAccessKey": secret}
    return cfg, {"endpoint": endpoint, "bucket": bucket, "access_key_id": key_id}, f"{endpoint}, bucket {bucket}"


def _sftp(f: dict) -> tuple[dict, dict, str]:
    host, user, path = f.get("host", "").strip(), f.get("user", "").strip(), f.get("path", "").strip()
    port = f.get("port", "").strip() or "22"
    known = "\n".join(x.strip() for x in f.get("known_hosts", "").splitlines()
                      if x.strip() and not x.strip().startswith("#"))
    if not _HOST.fullmatch(host):
        raise Error("the host is a name or an address, for example u12345.your-storagebox.de")
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise Error("the port is a number from 1 to 65535")
    if not _USER.fullmatch(user):
        raise Error("the user is the account name on that machine")
    if not path or any(c.isspace() for c in path) or len(path) > 300:
        raise Error("the folder is a path on that machine, without spaces, for example hmc-backup")
    if known and not all(_KNOWN.fullmatch(x) for x in known.splitlines()):
        raise Error("the host key is a known_hosts line: host, key type, key")
    priv = _sftp_key().private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                     serialization.NoEncryption()).decode()
    cfg = {"backend": "sftp", "host": host, "port": int(port), "user": user, "path": path, "privateKey": priv,
           "skipHostKeyCheck": not known, "allowLegacySshRsa": False}
    if known:
        cfg["knownHosts"] = known + "\n"
    keep = {"host": host, "port": int(port), "user": user, "path": path, "host_key": bool(known)}
    return cfg, keep, f"{user}@{host}:{port}/{path}"


# The login, in the zerobyte image: the remote with the code read from stdin into a 0600 file
# that lives as long as the container, `lsd` makes rclone log in and save the session into it,
# and only the two session lines come back. Neither the password nor the code is printed.
MEGA_LOGIN = ('umask 077; f=$(mktemp); cat > "$f"; '
              'rclone lsd hmcmega: --config "$f" --retries 1 --low-level-retries 1 >/dev/null || exit 3; '
              "grep -E '^(session_id|master_key) = ' \"$f\"")
_CODE = re.compile(r"^[0-9]{6}$")


def mega_login(svc: str, who: str, user: str, password: str, code: str) -> dict:
    """{"session_id", "master_key"} from one rclone login in zerobyte's image; Error says why not."""
    conf = f"[{MEGA_REMOTE}]\ntype = mega\nuser = {user}\npass = {obscure(password)}\n"
    if code:
        conf += f"2fa = {code}\n"
    try:
        r = agent.call(who, "run", svc, argv=["sh", "-c", MEGA_LOGIN], stdin=conf)
    except agent.Error as e:
        raise Error(f"MEGA sign-in could not run: {e}") from None
    if r.get("exit") != 0:
        why = (r.get("stderr") or "").strip().splitlines()
        raise Error("MEGA refused the sign-in" + (f": {why[-1][-200:]}" if why else "")
                    + ("" if code else "; an account with two-step login needs the code"))
    got = dict(line.split(" = ", 1) for line in (r.get("stdout") or "").splitlines() if " = " in line)
    if not got.get("session_id") or not got.get("master_key"):
        raise Error("MEGA signed in but rclone kept no session")
    return {"session_id": got["session_id"].strip(), "master_key": got["master_key"].strip()}


def _mega(f: dict, svc: str, who: str) -> tuple[dict, dict, str]:
    user, password = f.get("mega_user", "").strip(), f.get("mega_password", "")
    code = f.get("mega_code", "").strip().replace(" ", "")
    if not _EMAIL.fullmatch(user):
        raise Error("the MEGA account is its email address")
    if not password or len(password) > 500:
        raise Error("the MEGA password is needed")
    if code and not _CODE.match(code):
        raise Error("the two-step code is the 6 digits the authenticator shows now")
    sess = mega_login(svc, who, user, password, code)
    gdrive.put_remote(MEGA_REMOTE, f"[{MEGA_REMOTE}]\ntype = mega\nuser = {user}\npass = {obscure(password)}\n"
                                   f"session_id = {sess['session_id']}\nmaster_key = {sess['master_key']}\n")
    return {"backend": "rclone", "remote": MEGA_REMOTE, "path": MEGA_PATH}, {"user": user, "two_step": bool(code)}, user


def _drop_named(con, svc: str, name: str) -> None:
    for r in services._zb(con, svc, "GET", "api/v1/repositories"):
        if r.get("name") == name:
            services._zb(con, svc, "DELETE", f"api/v1/repositories/{r['shortId']}")


def _session() -> bool:
    """A MEGA session HMC already holds: kept by an earlier Connect, or put in place by the DR
    drill (hm tools/hmc-testvm --offsite, docs/architecture.md) from homesrv's, so no code is asked."""
    return (gdrive._dir() / "remotes" / f"{MEGA_REMOTE}.conf").is_file()


def _mega_kept() -> tuple[dict, dict, str]:
    text = (gdrive._dir() / "remotes" / f"{MEGA_REMOTE}.conf").read_text()
    user = next((ln.split("=", 1)[1].strip() for ln in text.splitlines() if ln.startswith("user")), "")
    gdrive._join()
    return {"backend": "rclone", "remote": MEGA_REMOTE, "path": MEGA_PATH}, {"user": user, "two_step": False}, user


def _open(con, svc: str, name: str, cfg: dict, password: str) -> dict:
    """The copy another host made (DR, docs/architecture.md): opened, never initialised, with the
    restic password from the recovery kit, since this zerobyte's own password did not make it.
    Nothing is mirrored to it: a restore host must not write over the copy it reads."""
    _drop_named(con, svc, name)
    try:
        r = services._zb(con, svc, "POST", "api/v1/repositories", {
            "name": name, "compressionMode": "auto",
            "config": {**cfg, "isExistingRepository": True, "customPassword": password}},
            timeout=gdrive.INIT_TIMEOUT)
    except services.Step as e:
        raise Error(f"zerobyte could not open the copy there: {e}") from None
    return r.get("repository", r)


def _create(con, svc: str, name: str, cfg: dict) -> dict:
    """zerobyte's repository: `restic init` first; if that fails, the copies a past connect left
    there (restic refuses to init over them). The first error is the one shown."""
    _drop_named(con, svc, name)          # a stale entry of ours, from a disconnect that half failed
    try:
        r = services._zb(con, svc, "POST", "api/v1/repositories", {
            "name": name, "compressionMode": "auto", "config": {**cfg, "isExistingRepository": False}},
            timeout=gdrive.INIT_TIMEOUT)
    except services.Step as first:
        try:
            r = services._zb(con, svc, "POST", "api/v1/repositories", {
                "name": name, "compressionMode": "auto", "config": {**cfg, "isExistingRepository": True}},
                timeout=gdrive.INIT_TIMEOUT)
        except services.Step:
            raise Error(f"zerobyte could not open a repository there: {first}") from None
        return {**r.get("repository", r), "existing": True}
    return r.get("repository", r)


def connect(kind: str, f: dict, who: str, issue) -> str:
    """S3, SFTP or MEGA: the repository, then the target on every schedule. Runs in a thread
    (web.py): `restic init` over the network can take a minute."""
    if kind not in REPO_NAME:
        raise Error("unknown target")
    con = db.connect()
    try:
        svc = gdrive._service(con)
        if connected(kind):
            raise Error(f"{LABEL[kind]} is already connected")
        opening = f.get("restic_password", "")
        if len(opening) > 500:
            raise Error("the restic password is too long")
        if kind == "mega" and opening and not f.get("mega_password") and _session():
            cfg, keep, where = _mega_kept()
        else:
            cfg, keep, where = (_mega(f, svc, who) if kind == "mega" else {"s3": _s3, "sftp": _sftp}[kind](f))
    finally:
        con.close()
    restarted = ""
    try:
        if kind == "mega":
            restarted = gdrive._ensure_env(svc, who, issue)
        con = db.connect()
        try:
            if opening:
                repo = _open(con, svc, REPO_NAME[kind], cfg, opening)
                added, failed = 0, []
            else:
                repo = _create(con, svc, REPO_NAME[kind], cfg)
                added, failed = gdrive._mirror_all(con, svc, repo)
            _save(kind, {**keep, "repository": repo["id"], "repository_short": repo.get("shortId"),
                         "connected_at": int(time.time()), "by": who, **({"opened": True} if opening else {})})
            db.audit(con, who, "backup.offsite.connect", svc, f"{LABEL[kind]} {where}, " +
                     ("opened with its restic password" if opening else f"{added} schedule(s)"))
        finally:
            con.close()
    except (Error, services.Step):
        if kind == "mega":
            gdrive.drop_remote(MEGA_REMOTE)
        raise
    if opening:
        return (f"{LABEL[kind]} opened: the copy another host made, read with its restic password; "
                "no schedule copies there until one is ticked")
    line = f"{LABEL[kind]} connected: {added} schedule(s) copy there after each run"
    if restarted:
        line += f"; {restarted}"
    if failed:
        line += "; not added: " + "; ".join(failed)
    return line


def disconnect(con, kind: str, who: str) -> str:
    if kind == "gdrive":
        return gdrive.disconnect(con, who)
    if kind not in REPO_NAME:
        raise Error("unknown target")
    st = state(kind)
    if not connected(kind):
        raise Error(f"{LABEL[kind]} is not connected")
    svc = gdrive._service(con)
    removed = gdrive._unmirror_all(con, svc, gdrive.rids(st))
    services._zb(con, svc, "DELETE", f"api/v1/repositories/{st['repository_short']}")
    if kind == "mega":
        gdrive.drop_remote(MEGA_REMOTE)
    _save(kind, {k: v for k, v in st.items() if k not in ("repository", "repository_short", "connected_at", "by")})
    db.audit(con, who, "backup.offsite.disconnect", svc, f"{LABEL[kind]}, {removed} schedule(s)")
    return (f"{LABEL[kind]} disconnected: the copy is off {removed} schedule(s) and zerobyte no longer "
            "holds its credential; the copies there stay")


def recreate(con, kind: str, who: str) -> str:
    """The target's repository made again where it was, for the schedules that copied there: the
    folder was emptied on the target's side (MEGA cleaned by hand, 2026-10-20), and every copy then
    fails with restic's "Is there a repository at the following location?". Only for a target
    whose credential zerobyte does not hold: MEGA's lives in HMC's rclone.conf, which stays. S3
    and SFTP are a Disconnect and a Connect, which ask for theirs again."""
    if kind != "mega":
        raise Error(f"{LABEL.get(kind, kind)}: disconnect and connect again")
    st = state(kind)
    if not connected(kind):
        raise Error(f"{LABEL[kind]} is not connected")
    svc = gdrive._service(con)
    old = gdrive.rids(st)
    had = [b["shortId"] for b in services._zb(con, svc, "GET", "api/v1/backups")
           if any(m["repositoryId"] in old and m.get("enabled") for m in gdrive._mirrors(con, svc, b["shortId"]))]
    repo = _create(con, svc, REPO_NAME[kind], {"backend": "rclone", "remote": MEGA_REMOTE, "path": MEGA_PATH})
    for sid in had:
        keep = [m for m in gdrive._mirrors(con, svc, sid) if m["repositoryId"] not in old]
        gdrive._put_mirrors(con, svc, sid, keep + [{"repositoryId": repo["id"], "enabled": True}])
    _save(kind, {**st, "repository": repo["id"], "repository_short": repo.get("shortId")})
    db.audit(con, who, "backup.offsite.recreate", svc, f"{LABEL[kind]}, {len(had)} schedule(s)")
    # Pressed while a repository was still there (minutes after the first
    # Re-create): restic refuses the init and the one there is opened, its copies kept.
    made = "opened again, its copies kept" if repo.get("existing") else "made again"
    return f"{LABEL[kind]}: repository {made}, {len(had)} schedule(s) copy there after their next run"


# --- what goes where ---------------------------------------------------------------------

def _targets() -> list[tuple[str, str, set]]:
    """(kind, the id HMC writes, every id zerobyte may list it by) of each connected target."""
    return [(k, state(k)["repository"], gdrive.rids(state(k))) for k in KINDS if connected(k)]


def _apply(con, svc: str, targets: list, b: dict, kinds: set) -> str | None:
    """One schedule's copies to exactly `kinds`; the line for the audit, or None when it already
    is. Mirrors HMC did not add are kept as they are."""
    ours = set().union(*(ids for _, _, ids in targets))
    cur = gdrive._mirrors(con, svc, b["shortId"])
    want = [(k, rid) for k, rid, _ in targets if k in kinds]
    have = sorted((k, bool(m.get("enabled"))) for k, _, ids in targets for m in cur if m["repositoryId"] in ids)
    if have == sorted((k, True) for k, _ in want):
        return None
    keep = [m for m in cur if m["repositoryId"] not in ours]
    gdrive._put_mirrors(con, svc, b["shortId"], keep + [{"repositoryId": rid, "enabled": True} for _, rid in want])
    return f"{b['name']}: " + (", ".join(LABEL[k] for k, _ in want) or "none")


def set_schedules(con, f: dict, who: str) -> str:
    """The table's Save: field `m-<schedule>-<kind>` ticked means that schedule copies there."""
    targets = _targets()
    if not targets:
        raise Error("no off-host target is connected")
    svc = gdrive._service(con)
    lines = [line for b in services._zb(con, svc, "GET", "api/v1/backups")
             if (line := _apply(con, svc, targets, b, {k for k, _, _ in targets if f.get(f"m-{b['shortId']}-{k}")}))]
    if lines:
        db.audit(con, who, "backup.offsite.schedules", svc, "; ".join(lines))
    return f"Off-host copies saved: {len(lines)} schedule(s) changed" if lines else "Nothing changed"


def set_schedule(con, sid: str, kinds: set, who: str) -> str:
    """One schedule's row, the menu's `set` action (contract 1.22): the other rows stay as
    they are, which the whole-table form cannot promise a client that saw an older table."""
    targets = _targets()
    if not targets:
        raise Error("no off-host target is connected")
    unknown = kinds - {k for k, _, _ in targets}
    if unknown:
        raise Error(f"{sorted(unknown)[0]} is not a connected target")
    svc = gdrive._service(con)
    b = next((b for b in services._zb(con, svc, "GET", "api/v1/backups") if b["shortId"] == sid), None)
    if not b:
        raise Error("no such schedule")
    line = _apply(con, svc, targets, b, kinds)
    if line:
        db.audit(con, who, "backup.offsite.schedules", svc, line)
    return f"Off-host copies saved: {line}" if line else "Nothing changed"


def sizes(con, svc: str, backups: list[dict]) -> dict:
    """Each schedule's newest snapshot size in bytes, from the on-site repositories: what one copy
    of it would send at most. zerobyte tags a snapshot with its schedule's short id. One listing
    per repository; a repository that does not answer gives no sizes rather than zeros."""
    out, seen = {}, set()
    for b in backups:
        rs = (b.get("repository") or {}).get("shortId")
        if not rs or rs in seen:
            continue
        seen.add(rs)
        try:
            snaps = services._zb(con, svc, "GET", f"api/v1/repositories/{rs}/snapshots") or []
        except services.Step:
            continue
        newest = {}
        for s in snaps:
            for t in s.get("tags") or []:
                if t not in newest or (s.get("time") or 0) > (newest[t].get("time") or 0):
                    newest[t] = s
        out |= {t: s.get("size") for t, s in newest.items() if isinstance(s.get("size"), int)}
    return out


def report(con) -> dict:
    """Drive's report (gdrive.report), every target's state, and the schedule table with each
    schedule's size and, per target, the sum of what is ticked for it."""
    out = gdrive.report(con)
    out["targets"] = {k: {"connected": connected(k), "state": state(k)} for k in KINDS}
    out["sftp_public"], out["rows"], out["planned"] = "", [], {}
    if out["mode"] != "enroll":
        return out
    out["sftp_public"] = sftp_public()
    targets = _targets()
    if not targets:
        return out
    try:
        backups = services._zb(con, out["svc"], "GET", "api/v1/backups")
        size = sizes(con, out["svc"], backups)
        for b in backups:           # one after another: zerobyte answers eight at once no sooner (HMC#734)
            mirrors = {m["repositoryId"]: m for m in gdrive._mirrors(con, out["svc"], b["shortId"])}
            cells = {}
            for k, _, ids in targets:
                m = next((mirrors[i] for i in ids if i in mirrors), None)
                last = (m or {}).get("lastSyncTask") or {}
                cells[k] = {"on": bool(m and m.get("enabled")), "status": last.get("status"),
                            "error": last.get("error"), "at": (last.get("finishedAt") or 0) // 1000 or None,
                            "since": ((m or {}).get("createdAt") or 0) // 1000 or None}
                if cells[k]["on"]:
                    out["planned"][k] = out["planned"].get(k, 0) + (size.get(b["shortId"]) or 0)
            out["rows"].append({"name": b["name"], "sid": b["shortId"], "size": size.get(b["shortId"]),
                                "cells": cells})
    except services.Step as e:
        out["error"] = str(e)
    return out


# --- restore from a copy another host made (docs/architecture.md) ----------------------

RESTORE_TIMEOUT = 7200      # a large app over MEGA; ward's 8 MB took 8 s on homesrv
RESTORE_POLL = 3
_APP_DIR = re.compile(r"^/host_root(?:/[^/]+)*/data/([a-z][a-z0-9-]{0,23})$")


def restorable(con) -> dict:
    """{app: {kind, repo, snapshot, time, size}}: the newest snapshot of `<root>/data/<app>` in
    each target opened with a restic password. Only those: a target this host mirrors to holds
    its own apps, and a restore is offered where a disaster put the copy, not on every install.
    The path names the app by its last two parts, `.../data/<app>`: the old host's root (/ on
    homesrv, /srv/hm from hmc-install) need not be this one's. The tag (the old host's schedule)
    means nothing here."""
    opened = [(k, state(k)) for k in REPO_NAME if connected(k) and state(k).get("opened")]
    if not opened:
        return {}
    try:
        svc = gdrive._service(con)
    except Error:                   # no zerobyte: nothing to restore from, the page still opens
        return {}
    out: dict = {}
    for kind, st in opened:
        try:
            snaps = services._zb(con, svc, "GET", f"api/v1/repositories/{st['repository_short']}/snapshots") or []
        except services.Step:
            continue
        for s in snaps:
            paths = s.get("paths") or []
            if len(paths) != 1:
                continue
            m = _APP_DIR.search(paths[0].rstrip("/"))
            if not m:
                continue
            app = m.group(1)
            t = (s.get("time") or 0) // 1000
            if app not in out or t > out[app]["time"]:
                out[app] = {"kind": kind, "repo": st["repository_short"], "snapshot": s.get("short_id"),
                            "time": t, "size": s.get("size")}
    return out


def restore_into(con, app: str, pick: dict, who: str, sleep=time.sleep) -> str:
    """zerobyte restores the snapshot into its restore mount as `hmc-<app>-<epoch>`, the name the
    agent's `seed` takes. Waits for the task: the deploy that follows needs the files there."""
    svc = gdrive._service(con)
    host = f"{services.HOST_ROOT}/data/restore"
    target = next((p["mount"].rstrip("/") for p in ((services.ops.settings(con, svc)["manifest"] or {})
                   .get("host") or {}).get("paths") or []
                   if p.get("readonly") is False and p["path"].rstrip("/") == host), None)
    if not target:
        # /host_root reaches it too, read-only: the restore would fail inside restic
        raise Error(f"zerobyte has no writable mount of {host}, where a restore lands")
    name = f"hmc-{app}-{int(time.time())}"
    try:
        r = services._zb(con, svc, "POST", f"api/v1/repositories/{pick['repo']}/restore",
                         {"snapshotId": pick["snapshot"], "targetPath": f"{target}/{name}",
                          # the source host's SELinux labels: restic cannot set them in the restore
                          # mount (HMC#34 drill, xattr.LSet refused), and they name that host's
                          # policy; files take this host's label for the directory instead
                          "excludeXattr": ["security.*"]})
        task = {}
        for _ in range(RESTORE_TIMEOUT // RESTORE_POLL):
            task = services._zb(con, svc, "GET", f"api/v1/tasks/{r['restoreId']}") or {}
            if task.get("status") not in ("queued", "running", "cancelling"):
                break
            sleep(RESTORE_POLL)
    except services.Step as e:
        raise Error(f"zerobyte could not restore {app}: {e}") from None
    if task.get("status") != "succeeded":
        raise Error(f"zerobyte's restore of {app} {task.get('status') or 'did not finish'}: "
                    f"{(task.get('error') or '')[:200]}".rstrip(": "))
    res = (task.get("result") or {}).get("result") or {}
    db.audit(con, who, "backup.offsite.restore", app,
             f"{LABEL[pick['kind']]} snapshot {pick['snapshot']}: {res.get('files_restored')} file(s)")
    return name


# --- the watch: a failed or stale copy is an attention item and a metric ------------------

WATCH_EVERY = 900           # one look per 15 min: one listing per schedule, as the fold does
STALE_AFTER = 48 * 3600     # a daily copy, plus a day of slack (attention.BACKUP_MAX_AGE)
# The last look: (unix time, [{name, sid, kind, status, error, at, since}] for every ticked copy).
# Written by the attention tick; a failed look keeps the previous answer, as attention.UPDATES does,
# so a zerobyte restart does not read as "every copy fine".
WATCH: dict = {"at": 0.0, "copies": None}
# Both backup reports as that look read them: the Backup row's answer on System, whose list asks no
# other service (HMC#734). An error stays in it: the row then says the backup service is away.
KNOWN: dict = {"at": 0.0, "system": None, "offsite": None}


def watch(con, now: float | None = None) -> None:
    now = time.time() if now is None else now
    WATCH["at"] = now
    try:
        r = report(con)
        KNOWN.update(at=now, system=services.system_report(con), offsite=r)
    except (services.Step, agent.Error, OSError):
        return
    if r["mode"] != "enroll" or r.get("error"):
        return
    WATCH["copies"] = [{"name": row["name"], "sid": row["sid"], "kind": k, **c}
                       for row in r["rows"] for k, c in row["cells"].items() if c["on"]]


def problem(c: dict, now: float) -> str | None:
    """Why a ticked copy needs someone, in words fit for an item, or None. A known error in our
    words; any other as restic's last line, a URL's credentials masked. It said "System > Backup >
    Off-host copy has why", a pointer instead of the reason. A copy that never ran counts from when
    it was ticked."""
    if c["status"] == "failed":
        raw = c.get("error") or ""
        err = raw.lower()
        last = next((ln.strip() for ln in reversed(raw.splitlines()) if ln.strip()), "")
        why = ("the target is over quota" if "over quota" in err else
               "its repository is gone from the target (Re-create it)" if "is there a repository" in err else
               re.sub(r"//[^@/\s]*@", "//", last)[:160].rstrip(".") or "no reason was given")
        return f"failed: {why}"
    last = c["at"] if c["status"] == "succeeded" else None
    start = last or c.get("since")
    if start and now - start > STALE_AFTER:
        return (f"has not succeeded for {int((now - start) // 3600)} hours" if last
                else f"has not run in the {int((now - start) // 3600)} hours since it was ticked")
    return None


def attention_items(now: float) -> list[dict]:
    out = []
    for c in WATCH["copies"] or []:
        why = problem(c, now)
        if why:
            out.append({"key": f"offsite:{c['name']}/{c['kind']}", "severity": "red",
                        "text": f"The off-host copy of {c['name']} to {LABEL[c['kind']]} {why}.",
                        "href": "/_hmc/system/offsite", "subject": c["name"], "status": "Off-host copy failing",
                        "reason": f"The copy to {LABEL[c['kind']]} {why}.",
                        "facts": [{"label": "Destination", "value": LABEL[c["kind"]]}]})
    return out
