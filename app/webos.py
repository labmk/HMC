"""TVs in developer mode (docs/architecture.md).

HMC puts HMTv on an LG webOS TV itself, so nobody runs the webOS CLI. The TV's Developer Mode
app serves its SSH key at `http://<tv>:9991/webos_rsa`, encrypted with the passphrase it shows;
HMC opens it once with that passphrase, keeps it sealed (vault) and forgets the passphrase.

**Install** copies the package over SSH (port 9922, user `prisoner`) into the developer temp
directory, asks the TV's app install service to install it, waits until the TV lists the app,
pairs a device for the chosen person (devices.issue) and launches HMTv with HMC's origin and that
device token as launch parameters: the TV is paired without anyone typing a code. The host key is
pinned on first contact, per TV.

Every step is a fixed argument list (no shell on HMC's side), the device token goes over stdin,
and the key exists in clear only in a 0600 file in a private temporary directory for one run.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

from cryptography.hazmat.primitives import serialization

from . import config, devices, vault

APP_ID = "org.hm.hmtv"
KEY_PORT, SSH_PORT, USER = 9991, 9922, "prisoner"
TEMP = "/media/developer/temp/hmtv.ipk"
IPK_MAX = 64 * 1048576
STEP = 60          # seconds per SSH step
WAIT = 90          # seconds the TV has to list the app after the install call


def init(con) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS webos_tvs (
        id      TEXT PRIMARY KEY,
        name    TEXT NOT NULL,
        host    TEXT NOT NULL UNIQUE,
        handle  TEXT NOT NULL,
        key     TEXT NOT NULL,
        device  TEXT,
        created INTEGER NOT NULL,
        result  TEXT,
        at      INTEGER)""")


def _dir():
    d = config.DATA / "webos"
    d.mkdir(parents=True, exist_ok=True)
    return d


def package() -> dict | None:
    """The uploaded package: {size, sha256, at}, or None."""
    p = _dir() / "hmtv.ipk"
    if not p.exists():
        return None
    return {"size": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            "at": int(p.stat().st_mtime)}


def store(data: bytes) -> tuple[int, dict]:
    """PUT the package: an ipk is an `ar` archive."""
    if len(data) > IPK_MAX or not data.startswith(b"!<arch>\n"):
        return 400, {"error": f"not a webOS package (.ipk), or larger than {IPK_MAX // 1048576} MB"}
    tmp = _dir() / ".hmtv.ipk.new"
    tmp.write_bytes(data)
    os.replace(tmp, _dir() / "hmtv.ipk")
    return 200, package()


def host_ok(host) -> bool:
    """A private address only: the TV is in the house, and HMC must not be a probe for elsewhere."""
    try:
        a = ipaddress.ip_address(host)
    except (TypeError, ValueError):
        return False
    return a.version == 4 and a.is_private and not a.is_loopback


def _fetch_key(host: str) -> bytes | None:
    """The Developer Mode app's encrypted key. Replaced in tests."""
    try:
        with urllib.request.urlopen(f"http://{host}:{KEY_PORT}/webos_rsa", timeout=10) as r:
            return r.read(65536)
    except (urllib.error.URLError, OSError, ValueError):
        return None


def open_key(pem: bytes, passphrase: str) -> str | None:
    """The key in OpenSSH form, unencrypted, or None when the passphrase does not open it."""
    for pw in dict.fromkeys((passphrase, passphrase.upper())):
        try:
            k = serialization.load_pem_private_key(pem, password=pw.encode())
        except (ValueError, TypeError):
            continue
        return k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                               serialization.NoEncryption()).decode()
    return None


def row(r) -> dict:
    return {"id": r["id"], "name": r["name"], "host": r["host"], "handle": r["handle"], "device": r["device"],
            "result": r["result"], "at": r["at"]}


def listed(con) -> list[dict]:
    return [row(r) for r in con.execute("SELECT * FROM webos_tvs ORDER BY created")]


def add(con, name, host, passphrase, handle, now: float | None = None) -> tuple[int, dict]:
    name = name.strip() if isinstance(name, str) else ""
    if not 1 <= len(name) <= devices.NAME_MAX:
        return 400, {"error": f"name is 1 to {devices.NAME_MAX} characters"}
    if not host_ok(host):
        return 400, {"error": "host is the TV's private IPv4 address"}
    if not isinstance(passphrase, str) or not passphrase.strip():
        return 400, {"error": "passphrase is the one the TV's Developer Mode app shows"}
    if not config.SECRETS_KEY:
        return 409, {"error": "HMC has no secrets key, so it cannot keep the TV's key"}
    if con.execute("SELECT 1 FROM webos_tvs WHERE host=?", (host,)).fetchone():
        return 409, {"error": "this TV is already added"}
    pem = _fetch_key(host)
    if not pem:
        return 502, {"error": "the TV did not answer; is Developer Mode on and Key Server switched on?"}
    key = open_key(pem, passphrase.strip())
    if not key:
        return 400, {"error": "the passphrase does not open the TV's key"}
    tid = "tv_" + secrets.token_hex(6)
    now = time.time() if now is None else now
    con.execute("INSERT INTO webos_tvs(id, name, host, handle, key, created) VALUES (?,?,?,?,?,?)",
                (tid, name, host, handle, vault.seal(f"webos:{tid}", key), int(now)))
    return 201, row(con.execute("SELECT * FROM webos_tvs WHERE id=?", (tid,)).fetchone())


def remove(con, tid: str) -> bool:
    r = con.execute("SELECT device FROM webos_tvs WHERE id=?", (tid,)).fetchone()
    if not r:
        return False
    if r["device"]:
        con.execute("DELETE FROM devices WHERE id=?", (r["device"],))
    con.execute("DELETE FROM webos_tvs WHERE id=?", (tid,))
    (_dir() / f"{tid}.known_hosts").unlink(missing_ok=True)
    return True


def _ssh(argv: list, data: bytes | None = None, timeout: float = STEP) -> tuple[int, str]:
    """One SSH call. Replaced in tests; never a shell on this side."""
    try:
        p = subprocess.run(argv, input=data, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 255, str(e)
    return p.returncode, (p.stdout or b"").decode("utf-8", "replace")[-4000:]


def _base(keyfile: str, known: str, host: str) -> list:
    return ["ssh", "-i", keyfile, "-p", str(SSH_PORT), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "IdentitiesOnly=yes", "-o", f"UserKnownHostsFile={known}", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "HostKeyAlgorithms=+ssh-rsa", "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa", f"{USER}@{host}"]


def _luna(uri: str, params: dict) -> str:
    """The remote command: luna-send-pub with one JSON argument, quoted for the TV's shell."""
    arg = json.dumps(params, separators=(",", ":")).replace("'", "'\\''")
    return f"luna-send-pub -n 1 {uri} '{arg}'"


def install(con, tid: str, actor: str, origin: str, now: float | None = None) -> tuple[int, dict]:
    """Copy, install, wait, pair and launch. The result is kept on the TV's row."""
    r = con.execute("SELECT * FROM webos_tvs WHERE id=?", (tid,)).fetchone()
    if not r:
        return 404, {"error": "no such TV"}
    ipk = _dir() / "hmtv.ipk"
    if not ipk.exists():
        return 409, {"error": "upload the HMTv package first"}
    key = vault.open_(f"webos:{tid}", r["key"])
    if not key:
        return 409, {"error": "HMC cannot open the TV's key; remove the TV and add it again"}
    tmp = tempfile.mkdtemp(prefix="hmc-webos-")
    try:
        kf = os.path.join(tmp, "key")
        fd = os.open(kf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key)
        base = _base(kf, str(_dir() / f"{tid}.known_hosts"), r["host"])
        result = _run(con, r, base, ipk.read_bytes(), origin, now)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    con.execute("UPDATE webos_tvs SET result=?, at=? WHERE id=?",
                (result["step"] if not result["ok"] else "installed", int(time.time() if now is None else now), tid))
    return (200 if result["ok"] else 502), result


def _run(con, r, base: list, data: bytes, origin: str, now) -> dict:
    st, out = _ssh(base + [f"cat > {TEMP}"], data)
    if st != 0:
        return {"ok": False, "step": "copy failed: is Developer Mode on and its session not expired?"}
    st, out = _ssh(base + [_luna("luna://com.webos.appInstallService/dev/install",
                                 {"id": APP_ID, "ipkUrl": TEMP, "subscribe": True})])
    if st != 0 or '"returnValue":false' in out.replace(" ", ""):
        return {"ok": False, "step": "the TV refused the install"}
    deadline = time.monotonic() + WAIT
    while True:
        st, out = _ssh(base + [_luna("luna://com.webos.applicationManager/dev/listApps", {})])
        if st == 0 and f'"{APP_ID}"' in out:
            break
        if time.monotonic() > deadline:
            return {"ok": False, "step": "the TV did not list HMTv after installing it"}
        time.sleep(3)
    _ssh(base + [f"rm -f {TEMP}"])
    if r["device"]:
        con.execute("DELETE FROM devices WHERE id=?", (r["device"],))
    dev, token = devices.issue(con, r["handle"], r["name"], "tv", now=now)
    con.execute("UPDATE webos_tvs SET device=? WHERE id=?", (dev["id"], r["id"]))
    # The token rides on stdin, so it is in no argument list on HMC's side.
    params = json.dumps({"id": APP_ID, "params": {"hmc": origin, "token": token}}).encode()
    st, out = _ssh(base + ['luna-send-pub -n 1 luna://com.webos.applicationManager/launch "$(cat)"'], params)
    if st != 0:
        return {"ok": False, "step": "installed, but the TV did not start HMTv"}
    return {"ok": True, "step": "installed", "device": dev["id"]}
