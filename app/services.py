"""The Backup and Monitoring folds of every app (HMC#62, docs/architecture.md §7).

**The mode follows the key.** A fold is in enroll mode only when HMC deployed the service
(zerobyte for Backup, the Grafana stack for Monitoring) and holds its key, created by the entry's
key step or carried over at HMC's own redeploy (S7a Part E); otherwise it describes what another
solution has to cover. A fold that offered enrollment and then failed on a missing key would be
worse than one that describes.

**Backup enroll.** zerobyte stays the scheduler and HMC is its pre-backup webhook: before a run
zerobyte calls `POST /_hmc/api/backup/hook/<app>` with a bearer secret HMC made at enroll (only
its hash is kept here), HMC takes the app's `admin.backup` snapshot and answers 200 after the 201.
A failed pre-hook fails zerobyte's run (zerobyte 0.43.0 `runBackupWebhook`), so the order of
contract §8 (snapshot first, then the copy) holds for a run started anywhere, HMC's tick not
involved. Enroll adopts a hand schedule over the same directory rather than making a second one:
one schedule per directory, its history, cron and retention kept. Unenroll disables the schedule
and removes the webhook; it never deletes a schedule or a snapshot.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import yaml

from . import agent, catalogue, config, db, house as housechecks, keys, metrics, ops, registry
from . import settings as hmcset

# <root> of the host layout (contract §8): an app HMC deploys keeps <root>/data/<app>
HOST_ROOT = os.environ.get("HMC_HOST_ROOT", "/").rstrip("/")
TIMEOUT = 10
# the house's usual policy (every hand app schedule of 2026-10-14 is close to it)
RETENTION = {"keepLast": 3, "keepDaily": 3, "keepWeekly": 4, "keepMonthly": 3, "keepYearly": 2}
KINDS = {"backup": "zerobyte", "monitoring": "grafana"}
# folds whose enroll mode is built; the other one describes, said so, until it is (plan §7 part 4)
ENROLLABLE = {"backup", "monitoring"}
PRODUCT = {"backup": "zerobyte", "monitoring": "Grafana"}


class Step(RuntimeError):
    """An enroll step failed; the message says which and why."""


def _deployed(con, app: str) -> bool:
    return ops.settings(con, app)["manifest"] is not None


def service(con, fold: str) -> str | None:
    """The registry app that is the fold's service: a catalogue app whose key step is KINDS[fold]."""
    for r in con.execute("SELECT app FROM apps"):
        found = catalogue.entry_of(r["app"])
        if found and (found[1].get("key") or {}).get("kind") == KINDS[fold]:
            return r["app"]
    return None


def mode(con, fold: str) -> tuple[str, str | None, str]:
    """(mode, service app, why)."""
    svc = service(con, fold)
    product = PRODUCT[fold]
    if not svc:
        return "describe", None, f"HMC does not run {product}"
    if not _deployed(con, svc):
        return "describe", svc, f"{product} was not deployed by HMC"
    if keys.held(con, svc, "key") is None:
        return "describe", svc, f"HMC holds no {product} key"
    if fold not in ENROLLABLE:
        return "describe", svc, f"HMC runs {product} and holds its key; enrolling from here is not built yet"
    return "enroll", svc, f"HMC deployed {product} and holds its key"


def host_dir(app: str) -> str:
    return f"{HOST_ROOT}/data/{app}"


def enrolled(con, app: str, fold: str):
    return con.execute("SELECT * FROM service_enroll WHERE app=? AND fold=?", (app, fold)).fetchone()


# --- zerobyte ---------------------------------------------------------------------------

def _zb(con, svc: str, method: str, path: str, body: dict | None = None, timeout: int = TIMEOUT):
    """One zerobyte API call with the held key. Tests replace it. `timeout` is longer for a
    call that waits on restic (gdrive.py: `restic init` over rclone to Google Drive)."""
    row = registry.get(con, svc)
    url = keys.base_url(row) + path.lstrip("/")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "x-api-key": keys.held(con, svc, "key") or "", "Accept": "application/json",
        **({"Content-Type": "application/json"} if data is not None else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise Step(f"zerobyte {method} {path}: HTTP {e.code} {_zb_error(e.read())}".strip()) from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Step(f"zerobyte {method} {path}: {e}") from None


def _zb_error(raw: bytes) -> str:
    """zerobyte's error without the request it echoes: a validation 400 returns the body as
    `data`, and enroll's body carries the hook's bearer secret, which would land in the audit
    log and the page (HMC#62)."""
    try:
        err = json.loads(raw)
    except ValueError:
        return raw[:200].decode(errors="replace")
    if isinstance(err, dict):
        err.pop("data", None)
        err = err.get("error", err)
        if isinstance(err, dict):
            err = err.get("message", err)
    return (err if isinstance(err, str) else json.dumps(err))[:300]


def _zb_patch(con, svc: str, sid: str, body: dict, b: dict | None = None):
    """PATCH a schedule. zerobyte 0.43.0's update body requires `repositoryId` and
    `cronExpression` even when they do not change (HTTP 400 otherwise), so they are sent as
    the schedule has them."""
    b = b or _zb(con, svc, "GET", f"api/v1/backups/{sid}")
    return _zb(con, svc, "PATCH", f"api/v1/backups/{sid}",
               {"repositoryId": b["repositoryId"], "cronExpression": b["cronExpression"], **body})


def container_path(con, svc: str, host: str) -> str | None:
    """`host` as zerobyte sees it, through its entry's host mounts (longest prefix wins)."""
    m = ops.settings(con, svc)["manifest"] or {}
    best = None
    for p in ((m.get("host") or {}).get("paths") or []):
        src = p["path"].rstrip("/")
        if host == src or host.startswith(src + "/") or src == "":
            if best is None or len(src) > len(best[0]):
                best = (src, p["mount"].rstrip("/"))
    return best[1] + host[len(best[0]):] if best else None


def _under(path: str, base: str) -> bool:
    base = base.rstrip("/")
    return path == base or path.startswith(base + "/") or base == ""


def _volume_path(volume: dict) -> str:
    cfg = volume.get("config") or {}
    if cfg.get("backend") == "directory":
        return cfg.get("path") or ""
    if (volume.get("sourceKind"), volume.get("agentId"), volume.get("trustedRootId")) == (
            "filesystem", "local", "local-filesystem"):
        return "/" + volume["relativePath"].lstrip("/")
    return ""


def _create_backup_volume(con, svc: str, path: str) -> dict:
    try:
        return _zb(con, svc, "POST", "api/v1/volumes", {
            "name": "hmc-data", "config": {"backend": "directory", "path": path, "readOnly": True}})
    except Step as e:
        # New Zerobyte versions use a trusted filesystem source for bind-mounted directories.
        if 'HTTP 400' not in str(e) or '"discriminator": "sourceKind"' not in str(e):
            raise
    return _zb(con, svc, "POST", "api/v1/volumes", {
        "name": "hmc-data", "sourceKind": "filesystem", "agentId": "local",
        "trustedRootId": "local-filesystem", "relativePath": path.lstrip("/")})


def plan_backup(con, app: str, svc: str) -> dict:
    """What enrolling `app` would do: the volume, the relative path, and the schedule to adopt
    (None: one is created). Read only."""
    cpath = container_path(con, svc, host_dir(app))
    if not cpath:
        raise Step(f"zerobyte mounts no host path containing {host_dir(app)}")
    vols = [(v, _volume_path(v)) for v in _zb(con, svc, "GET", "api/v1/volumes")]
    vols = [(v, path) for v, path in vols if path and _under(cpath, path)]
    vols.sort(key=lambda item: len(item[1]), reverse=True)

    def rel_in(path: str) -> str:
        return "/" + cpath[len(path.rstrip("/")):].lstrip("/")

    backups = _zb(con, svc, "GET", "api/v1/backups")
    # the longest volume first, then any other one containing the directory: Resilio's hand
    # schedule copies /data/resilio on the root volume, and looking at `data` alone made a
    # second schedule beside it (plan §7 part 6)
    for v, path in vols:
        rel = rel_in(path)
        for b in backups:
            if b.get("volumeId") == v["id"] and any(_under(p, rel) for p in b.get("includePaths") or []):
                return {"cpath": cpath, "volume": v, "rel": rel, "adopt": b}
    vol, path = vols[0] if vols else (None, "")
    return {"cpath": cpath, "volume": vol, "rel": rel_in(path) if path else None, "adopt": None}


def default_cron(app: str) -> str:
    """One quarter-hour between 01:00 and 05:45, by name: seven schedules at 02:00 together
    were OOM-killed once (hm#188), so new ones spread out."""
    n = int(hashlib.sha256(app.encode()).hexdigest(), 16)
    return f"{(n // 5 % 4) * 15} {1 + n % 5} * * *"


def snapshot_rel(con, app: str) -> str | None:
    """The app's `admin.backup` path when it is an enrolled contract app that declares one."""
    row = registry.get(con, app)
    snap = (_doc(row).get("admin") or {}).get("backup") if row and row["state"] != "adapter" else None
    return snap if isinstance(snap, str) and snap else None


def hook_url(app: str) -> str:
    return f"http://{hmcset.get('ops.upstream')}:{config.LAN_PORT}/_hmc/api/backup/hook/{app}"


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def home_repos(con, svc) -> list[dict]:
    """zerobyte's repositories less the off-host targets HMC made (MEGA, Google Drive, S3,
    SFTP). Those receive copies of a schedule's snapshots; a schedule is made in the on-host
    one. Counting them refused every backup button on a host with an off-host target
    connected ("zerobyte has 2 repositories", hmcrunchy, 2026-11-08)."""
    from . import gdrive, offsite      # offsite imports this module
    off = set().union(*(gdrive.rids(offsite.state(k)) for k in offsite.KINDS))
    return [r for r in _zb(con, svc, "GET", "api/v1/repositories")
            if r.get("id") not in off and r.get("shortId") not in off]


def _backup_repository(con, svc: str) -> dict:
    repos = home_repos(con, svc)
    if len(repos) == 1:
        return repos[0]
    if repos:
        raise Step(f"zerobyte has {len(repos)} on-host repositories; HMC enrolls into exactly one")
    path = container_path(con, svc, f"{HOST_ROOT}/data/backups")
    if path != "/host_data/backups":
        raise Step("Set up an on-host backup repository in zerobyte first")
    result = _zb(con, svc, "POST", "api/v1/repositories", {
        "name": "hmc-local", "config": {"backend": "local", "path": path}}, timeout=60)
    return result.get("repository", result)


def _ensure_hmc_backup(con, svc: str, repo: dict, volume: dict) -> None:
    """The default repository protects HMC's own snapshots before backing up apps."""
    if repo.get("name") != "hmc-local":
        return
    base = _volume_path(volume)
    hmc_path = container_path(con, svc, host_dir("hmc"))
    if not base or not hmc_path or not _under(hmc_path, base):
        return
    if any(b.get("name") == "hmc" for b in _zb(con, svc, "GET", "api/v1/backups")):
        return
    rel = hmc_path[len(base.rstrip("/")):]
    _zb(con, svc, "POST", "api/v1/backups", {
        "name": "hmc", "volumeId": volume["id"], "repositoryId": repo["id"], "enabled": True,
        "cronExpression": default_cron("hmc"), "retentionPolicy": RETENTION,
        "includePaths": [rel + "/backups", rel + "/keys"]})


def enroll_backup(con, app: str, who: str) -> str:
    """Adopt or create the app's zerobyte schedule with HMC's pre-backup webhook."""
    m, svc, why = mode(con, "backup")
    if m != "enroll":
        raise Step(why)
    if not _deployed(con, app):
        raise Step(f"{app} was not deployed by HMC, so its data directory is not HMC's to name")
    p = plan_backup(con, app, svc)
    vol, rel = p["volume"], p["rel"]
    if not vol:
        parent = container_path(con, svc, f"{HOST_ROOT}/data")
        vol = _create_backup_volume(con, svc, parent)
        rel = "/" + p["cpath"][len(parent.rstrip("/")):].lstrip("/")
    # the webhook only for an app with a snapshot to take: without one it is only a way to
    # fail, and Vaultwarden's copy would stop whenever HMC is down (plan §7 part 6)
    secret = secrets.token_urlsafe(32) if snapshot_rel(con, app) else None
    hooks = ({"pre": {"url": hook_url(app), "headers": [f"Authorization: Bearer {secret}"], "body": "{}"},
              "post": None} if secret else None)
    if p["adopt"]:
        b = p["adopt"]
        _zb_patch(con, svc, b["shortId"], {"includePaths": [rel], "backupWebhooks": hooks, "enabled": True}, b)
        sid, detail = b["shortId"], f"adopted schedule {b['name']} ({b['shortId']}), {rel} on {vol['name']}"
    else:
        repo = _backup_repository(con, svc)
        _ensure_hmc_backup(con, svc, repo, vol)
        b = _zb(con, svc, "POST", "api/v1/backups", {
            "name": app, "volumeId": vol["id"], "repositoryId": repo["id"], "enabled": True,
            "cronExpression": default_cron(app), "retentionPolicy": RETENTION,
            "includePaths": [rel], "backupWebhooks": hooks})
        sid, detail = b["shortId"], f"created schedule {app} ({b['shortId']}), {rel} on {vol['name']}"
    con.execute("INSERT OR REPLACE INTO service_enroll(app, fold, ref, hook_hash, detail, at, by) "
                "VALUES (?,?,?,?,?,?,?)", (app, "backup", sid, _hash(secret) if secret else "", detail,
                                          int(time.time()), who))
    db.audit(con, who, "backup-enroll", app, detail)
    return detail


def unenroll_backup(con, app: str, who: str) -> str:
    """The schedule disabled and its webhook removed; the schedule and its snapshots stay."""
    row = enrolled(con, app, "backup")
    if not row:
        return f"{app} is not enrolled"
    _, svc, _ = mode(con, "backup")
    note = ""
    if svc:
        try:
            _zb_patch(con, svc, row["ref"], {"enabled": False, "backupWebhooks": None})
        except Step as e:
            note = f"; zerobyte not changed: {e}"
    con.execute("DELETE FROM service_enroll WHERE app=? AND fold='backup'", (app,))
    detail = f"schedule {row['ref']} disabled, snapshots kept{note}"
    db.audit(con, who, "backup-unenroll", app, detail)
    return detail


CRON_FIELD = re.compile(r"^[0-9*/,-]+$")
KEEP = ("keepLast", "keepHourly", "keepDaily", "keepWeekly", "keepMonthly", "keepYearly")


def parse_schedule(text: str) -> tuple[str, dict]:
    """(cron, retention) from the Change schedule editor's YAML; Step says what is wrong."""
    try:
        doc = yaml.safe_load(text or "")
    except yaml.YAMLError as e:
        raise Step(f"not YAML: {str(e).splitlines()[0]}") from None
    if not isinstance(doc, dict) or set(doc) - {"cron", "retention"}:
        raise Step("the schedule is cron and retention, nothing else")
    cron = str(doc.get("cron") or "").strip()
    if len(cron.split()) != 5 or not all(CRON_FIELD.match(f) for f in cron.split()):
        raise Step("cron: five fields of digits, *, /, - and commas, e.g. 15 04 * * *")
    ret = doc.get("retention") or {}
    if not isinstance(ret, dict) or set(ret) - set(KEEP):
        raise Step("retention: " + ", ".join(KEEP))
    for k, v in ret.items():
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 1000:
            raise Step(f"retention {k}: a whole number from 0 to 1000")
    if not any(ret.values()):
        raise Step("retention keeps nothing: at least one keep above 0")
    return cron, ret


def set_schedule(con, app: str, text: str, who: str) -> str:
    """The enrolled schedule's cron and retention, written to zerobyte."""
    row = enrolled(con, app, "backup")
    if not row:
        raise Step(f"{app} is not backed up by HMC")
    cron, ret = parse_schedule(text)
    _, svc, why = mode(con, "backup")
    if not svc:
        raise Step(why)
    _zb_patch(con, svc, row["ref"], {"cronExpression": cron, "retentionPolicy": ret})
    detail = f"schedule {row['ref']}: {cron}, " + ", ".join(f"{k} {v}" for k, v in ret.items())
    db.audit(con, who, "backup-schedule", app, detail)
    return detail


def hook_ok(con, app: str, auth: str | None) -> bool:
    row = enrolled(con, app, "backup")
    if not row or not row["hook_hash"] or not auth or not auth.startswith("Bearer "):
        return False
    return hmac.compare_digest(row["hook_hash"], _hash(auth[7:]))


def hook(con, app: str, issue) -> tuple[int, dict]:
    """zerobyte's pre-backup call: the app's snapshot, recorded. (status, body)."""
    try:
        snap, note = ops.snapshot(con, app, issue)
        status, line = 200, note
    except RuntimeError as e:
        status, line = 502, str(e)
    con.execute("UPDATE service_enroll SET hook_at=?, hook_note=? WHERE app=? AND fold='backup'",
                (int(time.time()), line, app))
    db.audit(con, "zerobyte", "backup-hook", app, line, result="ok" if status == 200 else "fail")
    return status, {"app": app, "note": line}


def schedule_state(con, app: str) -> dict | None:
    """The enrolled schedule's last and next run, read live; None when not enrolled."""
    row = enrolled(con, app, "backup")
    if not row:
        return None
    _, svc, _ = mode(con, "backup")
    out = {"schedule": row["ref"], "detail": row["detail"], "hook_at": row["hook_at"],
           "hook_note": row["hook_note"]}
    if not svc:
        return out | {"error": "zerobyte is gone"}
    try:
        b = _zb(con, svc, "GET", f"api/v1/backups/{row['ref']}")
    except Step as e:
        return out | {"error": str(e)}
    ms = lambda v: int(v / 1000) if isinstance(v, (int, float)) else None
    return out | {"name": b.get("name"), "cron": b.get("cronExpression"), "enabled": b.get("enabled"),
                  "last_at": ms(b.get("lastBackupAt")), "last_status": b.get("lastBackupStatus"),
                  "last_error": b.get("lastBackupError"), "next_at": ms(b.get("nextBackupAt")),
                  "retention": b.get("retentionPolicy")}


# --- the report ---------------------------------------------------------------------------

def _doc(row) -> dict:
    try:
        return json.loads(row["contract"] or "{}")
    except ValueError:
        return {}


def backup(con, row, live: bool = True) -> dict:
    doc = _doc(row)
    m, svc, why = mode(con, "backup")
    app = row["app"]
    deployed = _deployed(con, app)
    out = {"mode": m, "why": why, "service": svc, "storage": doc.get("storage"),
           "snapshot": (doc.get("admin") or {}).get("backup"),
           "host_dir": host_dir(app) if deployed else None, "deployed_by_hmc": deployed,
           "enrolled": bool(enrolled(con, app, "backup"))}
    if m == "enroll" and not deployed:
        out["why"] = f"{why}, but {app} was not deployed by HMC"
    if live and out["enrolled"]:
        out["schedule"] = schedule_state(con, app)
    return out


def monitoring(con, row) -> dict:
    doc = _doc(row)
    m, svc, why = mode(con, "monitoring")
    obs = doc.get("observability") if isinstance(doc.get("observability"), dict) else {}
    base = row["upstream"] or ""
    health = doc.get("health") if isinstance(doc.get("health"), str) else None
    # probed through the one origin (hm prometheus.yml since HMC#7), so a broken router shows
    # even while the app answers directly
    probe = f"{config.ORIGIN}{row['base_path']}/{health.lstrip('/')}" if health and row["base_path"] else None
    return {"mode": m, "why": why, "service": svc,
            "health": base + health.lstrip("/") if base and health else None,
            "probe": probe, "probe_instance": probe_instance(row) if probe else None,
            "metrics": base + obs["metrics"].lstrip("/") if base and isinstance(obs.get("metrics"), str) else None,
            "series": [s for s in obs.get("series") or [] if isinstance(s, dict)],
            "dashboard": obs.get("dashboard") if isinstance(obs.get("dashboard"), str) else None,
            "off": checks_off(con, row["app"]),
            "enrolled": bool(row_ := enrolled(con, row["app"], "monitoring")),
            "enroll_detail": row_["detail"] if row_ else None,
            "dashboard_url": dashboard_url(con, svc, row["app"]) if row_ and svc else None}


def dashboard_url(con, svc: str, app: str) -> str | None:
    """The enrolled app's dashboard where people reach Grafana: its mount, else nothing (a
    LAN-only Grafana has no link a phone could follow)."""
    g = registry.get(con, svc)
    return f"{g['base_path'].rstrip('/')}/d/hmc-{app}" if g and g["base_path"] else None


def back_link(app: str) -> dict:
    """A Grafana dashboard link to the app's HMC page. Installed, HMC has no browser chrome and
    Grafana has no <hm-bar>, so a dashboard opened from HMC was a one-way trip (part 5)."""
    return {"title": "Back to HMC", "type": "link", "icon": "external link", "tooltip": "",
            "url": f"{config.ORIGIN}/_hmc/registry/{app}", "targetBlank": False,
            "asDropdown": False, "includeVars": False, "keepTime": False, "tags": []}


def report(con, row, live: bool = True) -> dict:
    return {"app": row["app"], "backup": backup(con, row, live), "monitoring": monitoring(con, row)}


# --- Monitoring enroll (plan §7 part 4) ------------------------------------------------------

FOLDER, FOLDER_UID = "HMC apps", "hmc-apps"


def down_rule(app: str, name: str, instance: str, ds_uid: str) -> dict:
    """hm's own "down" shape (rules.yaml hm-down-web): the probe, reduced to its last value,
    below 1 for 5 minutes. A bare `probe_success < 1` with noDataState Alerting, which the
    package had, fires while the app is up: the filter then returns no data."""
    def expr(ref, model):
        return {"refId": ref, "datasourceUid": "__expr__",
                "model": {"refId": ref, **model, "datasource": {"type": "__expr__", "uid": "__expr__"}}}
    return {"uid": f"hmc-{app}-down", "title": f"{name} is down", "orgID": 1,
            "folderUID": FOLDER_UID, "ruleGroup": FOLDER_UID, "condition": "C",
            "data": [{"refId": "A", "relativeTimeRange": {"from": 600, "to": 0}, "datasourceUid": ds_uid,
                      "model": {"refId": "A", "expr": f'probe_success{{instance="{instance}"}}', "instant": True,
                                "datasource": {"type": "prometheus", "uid": ds_uid}}},
                     expr("B", {"type": "reduce", "reducer": "last", "expression": "A"}),
                     expr("C", {"type": "threshold", "expression": "B",
                                "conditions": [{"evaluator": {"type": "lt", "params": [1]}}]})],
            "noDataState": "OK", "execErrState": "Error", "for": "5m",
            "labels": {"severity": "critical", "app": app},
            "annotations": {"summary": f"{name} has not answered its health check through HMC for 5 minutes"}}


def offsite_rule(ds_uid: str) -> dict:
    """A ticked off-host copy failed or went stale (offsite.problem): the worst of hmc_offsite_ok
    below 1. The same item reaches the Alarm chat through attention; this one reaches whoever
    Grafana's policy sends to. No data (nothing ticked, or HMC before its first look) is OK."""
    r = down_rule(SELF, "HMC", "", ds_uid)
    r["data"][0]["model"]["expr"] = "min(hmc_offsite_ok)"
    return r | {"uid": "hmc-offsite-copy", "title": "An off-host copy failed",
                "labels": {"severity": "critical", "app": SELF},
                "annotations": {"summary": "An off-host backup copy failed or has not succeeded for two days: "
                                           "HMC > System > Backup > Off-host copy"}}


def _gf(con, svc: str, method: str, path: str, body=None, missing_ok: bool = False, timeout: int = TIMEOUT):
    """One Grafana API call with the held service account token. Tests replace it."""
    row = registry.get(con, svc)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(keys.base_url(row) + path.lstrip("/"), data=data, method=method, headers={
        "Authorization": f"Bearer {keys.held(con, svc, 'key') or ''}", "Accept": "application/json",
        # rules HMC writes stay editable in Grafana's UI, as the operator's own are
        "X-Disable-Provenance": "true",
        **({"Content-Type": "application/json"} if data is not None else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        if missing_ok and e.code == 404:
            return None
        raise Step(f"Grafana {method} {path}: HTTP {e.code} {_zb_error(e.read())}".strip()) from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Step(f"Grafana {method} {path}: {e}") from None


def _datasource_uid(con, svc: str) -> str:
    dss = [d for d in _gf(con, svc, "GET", "api/datasources") or [] if d.get("type") == "prometheus"]
    ds = next((d for d in dss if d.get("isDefault")), dss[0] if dss else None)
    if not ds:
        raise Step("Grafana has no Prometheus data source")
    return ds["uid"]


def _app_dashboard(row, url: str) -> dict:
    """The app's own dashboard model (contract 1.10 §12), from its upstream like its metrics."""
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as r:
            d = json.loads(r.read())
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Step(f"{row['app']}'s dashboard {url}: {e}") from None
    if not isinstance(d, dict) or not isinstance(d.get("panels"), list):
        raise Step(f"{row['app']}'s dashboard {url} is not a dashboard model (no panels)")
    return d


def monitor_targets(row, mon: dict) -> dict:
    """The agent's monitor.put arguments. Prometheus scrapes the app where HMC's upstream
    reaches it, so a metrics URL on another host is refused, not followed."""
    if not mon.get("probe"):
        raise Step(f"{row['app']} declares no health route under a base path, so there is nothing to probe")
    out = {"probe": {"url": mon["probe"], "instance": mon["probe_instance"]}}
    if mon.get("metrics"):
        u = urllib.parse.urlsplit(mon["metrics"])
        if u.hostname != hmcset.get("ops.upstream") or not u.port:
            raise Step(f"{row['app']}'s metrics are at {u.netloc}, not on HMC's upstream")
        out["scrape"] = {"port": u.port, "path": u.path}
    return out


def enroll_monitoring(con, app: str, who: str) -> str:
    """Scrape and probe targets through the agent, a dashboard and an "app down" rule in Grafana."""
    m, svc, why = mode(con, "monitoring")
    if m != "enroll":
        raise Step(why)
    detail = _apply_monitoring(con, svc, registry.get(con, app), who, f"HMC enroll by {who}")
    db.audit(con, who, "monitoring-enroll", app, detail)
    return detail


def checks_off(con, app: str) -> list[str]:
    return [r[0] for r in con.execute("SELECT check_ FROM monitor_off WHERE app=? ORDER BY check_", (app,))]


def watched(mon: dict) -> dict:
    """The report with the unticked checks taken out: no scrape without metrics, no panel
    for an unticked series. Health is never taken out."""
    off = set(mon.get("off") or [])
    if "metrics" in off:
        return {**mon, "metrics": None, "series": []}
    return {**mon, "series": [s for s in mon.get("series") or [] if s.get("name") not in off]}


def set_checks(con, app: str, on: set[str], who: str) -> str:
    """The Monitoring table's Save: every check not ticked is off. Written now when the app is
    monitored, so the change does not wait for the tick."""
    row = registry.get(con, app)
    if not row:
        raise Step(f"no app {app}")
    mon = monitoring(con, row)
    known = (["metrics"] if mon.get("metrics") else []) + [s.get("name") for s in mon.get("series") or []
                                                           if isinstance(s.get("name"), str)]
    off = sorted(c for c in known if c not in on)
    con.execute("DELETE FROM monitor_off WHERE app=?", (app,))
    con.executemany("INSERT INTO monitor_off(app, check_) VALUES (?,?)", [(app, c) for c in off])
    detail = "off: " + (", ".join(off) or "none")
    db.audit(con, who, "monitoring-checks", app, detail)
    m, svc, _ = mode(con, "monitoring")
    if m == "enroll" and enrolled(con, app, "monitoring"):
        _apply_monitoring(con, svc, row, who, f"HMC checks by {who}: {detail}")
    return detail


def _desired(con, row) -> tuple[dict, dict, dict]:
    """(monitoring report, agent targets, dashboard) HMC would write for an enrolled app now,
    without the checks the operator unticked."""
    app = row["app"]
    mon, name = watched(monitoring(con, row)), row["label"] or row["name"] or app
    targets = monitor_targets(row, mon)
    if mon.get("dashboard"):
        dash = _app_dashboard(row, mon["dashboard"])
    else:
        _EXPO[app] = exposition(mon["metrics"]) if mon.get("metrics") else {}
        dash = dashboard(app, name, mon, _EXPO[app])
    dash = {**dash, "uid": f"hmc-{app}", "title": f"{name} (HMC)", "id": None,
            "tags": sorted({*(dash.get("tags") or []), "hmc", "hmc-app"}),
            "links": [back_link(app)] + [x for x in dash.get("links") or [] if x.get("title") != "Back to HMC"]}
    return mon, targets, dash


def _fingerprint(targets: dict, dash: dict) -> str:
    return _hash(json.dumps([targets, dash], sort_keys=True))


def _apply_monitoring(con, svc: str, row, who: str, message: str) -> str:
    app = row["app"]
    mon, targets, dash = _desired(con, row)
    name = row["label"] or row["name"] or app
    ds = _datasource_uid(con, svc)
    if _gf(con, svc, "GET", f"api/folders/{FOLDER_UID}", missing_ok=True) is None:
        _gf(con, svc, "POST", "api/folders", {"uid": FOLDER_UID, "title": FOLDER})
    _gf(con, svc, "POST", "api/dashboards/db", {"dashboard": dash, "folderUid": FOLDER_UID, "overwrite": True,
                                                 "message": message})
    rule = down_rule(app, name, mon["probe_instance"], ds)
    if _gf(con, svc, "PUT", f"api/v1/provisioning/alert-rules/{rule['uid']}", rule, missing_ok=True) is None:
        _gf(con, svc, "POST", "api/v1/provisioning/alert-rules", rule)
    try:
        agent.call(who, "monitor.put", app, **targets)
    except agent.Error as e:
        raise Step(f"agent monitor.put: {e}") from None
    parts = ["probe"] + (["scrape"] if "scrape" in targets else [])
    detail = (f"{' and '.join(parts)} targets, dashboard hmc-{app} "
              f"({'the app' + chr(39) + 's own' if mon.get('dashboard') else 'generic'}), rule {rule['uid']}")
    # for monitoring `hook_hash` is the fingerprint of what was written: the tick re-syncs on change
    con.execute("INSERT OR REPLACE INTO service_enroll(app, fold, ref, hook_hash, detail, at, by) "
                "VALUES (?,?,?,?,?,?,?)", (app, "monitoring", f"hmc-{app}", _fingerprint(targets, dash), detail,
                                          int(time.time()), who))
    return detail


def monitor_tick() -> None:
    """Enrolled apps kept in step with their contract: what HMC writes is derived state, and the
    consent was given at enroll, so an app that starts declaring `observability` (or a newer HMC
    drawing a better dashboard) reaches Grafana and Prometheus without a second click (part 5).
    Only a changed fingerprint writes; one app's failure leaves the others."""
    con = db.connect(create=False)
    try:
        m, svc, _ = mode(con, "monitoring")
        if m != "enroll":
            return
        _EXPO.clear()
        for e in con.execute("SELECT * FROM service_enroll WHERE fold='monitoring' AND app!=?", (SELF,)).fetchall():
            row = registry.get(con, e["app"])
            if not row or row["state"] == "adapter":
                continue
            try:
                _, targets, dash = _desired(con, row)
                if _fingerprint(targets, dash) == e["hook_hash"]:
                    continue
                detail = _apply_monitoring(con, svc, row, "hmc", "HMC re-sync: the contract or HMC changed")
                db.audit(con, "hmc", "monitoring-resync", row["app"], detail)
            except Step as err:
                print(f"hmc: monitoring re-sync {row['app']}: {err}", flush=True)
        try:
            resync_self(con, svc)
        except Step as err:
            print(f"hmc: monitoring re-sync hmc: {err}", flush=True)
        con.commit()
    finally:
        con.close()


def unenroll_monitoring(con, app: str, who: str) -> str:
    """Targets, dashboard and rule removed: they are HMC's, derived from the contract."""
    if not enrolled(con, app, "monitoring"):
        return f"{app} is not enrolled"
    _, svc, _ = mode(con, "monitoring")
    try:
        agent.call(who, "monitor.delete", app)
    except agent.Error as e:
        raise Step(f"agent monitor.delete: {e}") from None
    note = ""
    if svc:
        try:
            _gf(con, svc, "DELETE", f"api/v1/provisioning/alert-rules/hmc-{app}-down", missing_ok=True)
            _gf(con, svc, "DELETE", f"api/dashboards/uid/hmc-{app}", missing_ok=True)
        except Step as e:
            note = f"; Grafana not changed: {e}"
    con.execute("DELETE FROM service_enroll WHERE app=? AND fold='monitoring'", (app,))
    detail = f"targets, dashboard and rule removed{note}"
    db.audit(con, who, "monitoring-unenroll", app, detail)
    return detail


# --- HMC's own monitoring, the infrastructure and the overview (part 7) --------------------

SELF = "hmc"                 # registry.RESERVED: its service_enroll row, scrape job and dashboard
OVERVIEW, INFRA = "hmc-overview", "hmc-infra"
# The house's own boards: JSON files under Grafana's provisioning/dashboards/site/, read through
# the agent's Files and written by HMC into this folder (2.99.0; Grafana provisioned them in
# 2.98.0, read-only, so HMC could not add the accepted House checks to one). The files are
# carried in the declarations; what they draw is the house's, never HMC's (no device name here)
SITE_UID = "hmc-site"
SITE_DIR = "provisioning/dashboards/site"
_SITE_UID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
# What the infrastructure dashboard draws only when Prometheus has it: the exporters are this
# house's choice (HMC installs them optionally), Traefik and the tunnel are HMC's own edge
OPTIONAL = {"host": "node_load1", "containers": "podman_container_state",
            "edge": "traefik_entrypoint_requests_total", "tunnel": "cloudflared_tunnel_ha_connections"}
_EXPO: dict = {}             # app -> its last exposition, so the overview does not fetch it again


def self_monitoring() -> dict:
    """HMC as a monitored app: its health through its own origin, its metrics on the LAN port."""
    return {"probe": f"{config.ORIGIN}/_hmc/healthz", "probe_instance": urllib.parse.urlsplit(config.ORIGIN).netloc,
            "metrics": f"http://{hmcset.get('ops.upstream')}:{config.LAN_PORT}/_hmc/metrics",
            "series": metrics.SERIES}


def self_report(con) -> dict:
    """The System page's Monitoring fold."""
    m, svc, why = mode(con, "monitoring")
    e = enrolled(con, SELF, "monitoring")
    g = registry.get(con, svc) if svc else None
    base = g["base_path"].rstrip("/") if g and g["base_path"] else None
    links = [(t, f"{base}/d/{u}") for t, u in (("HMC", OVERVIEW), ("HMC Infra", INFRA))] \
        if e and base else []
    return {"mode": m, "why": why, "service": svc, "enrolled": bool(e), "detail": e["detail"] if e else None,
            "at": e["at"] if e else None, "links": links, "metrics": self_monitoring()["metrics"],
            "apps": con.execute("SELECT COUNT(*) FROM service_enroll WHERE fold='monitoring' AND app!=?",
                                (SELF,)).fetchone()[0]}


def _prom(con, svc: str, ds: str, query: str) -> list:
    """An instant query through Grafana's data source, so HMC needs no Prometheus address."""
    r = _gf(con, svc, "GET", f"api/datasources/proxy/uid/{ds}/api/v1/query?query=" + urllib.parse.quote(query))
    return ((r or {}).get("data") or {}).get("result") or []


def sources(con, svc: str, ds: str) -> list[str]:
    names = {x.get("metric", {}).get("__name__") for x in
             _prom(con, svc, ds, 'count by (__name__) ({__name__=~"' + "|".join(OPTIONAL.values()) + '"})')}
    return sorted(k for k, v in OPTIONAL.items() if v in names)


def _site_boards(svc: str) -> tuple[list[dict], list[str]]:
    """([board, ...] by file name, ["file: why", ...]): the house's own boards. A file that is
    not a dashboard, or whose uid is HMC's or another file's, is skipped and named."""
    from . import appfiles
    try:
        keys = appfiles._tree(SELF, svc, SITE_DIR)
    except appfiles.Error as e:
        return [], [] if "No such file" in str(e) else [str(e)]
    boards, bad, seen = [], [], {OVERVIEW, INFRA, housechecks.UID}
    for key in keys:
        name = key.rsplit("/", 1)[-1]
        if not name.endswith(".json"):
            continue
        try:
            d = json.loads("\n".join(appfiles._read(SELF, svc, key)))
        except (appfiles.Error, ValueError) as e:
            bad.append(f"{name}: {e}")
            continue
        if not isinstance(d, dict) or not isinstance(d.get("panels"), list):
            bad.append(f"{name}: not a dashboard")
            continue
        uid = str(d.get("uid") or name[:-5])
        if not _SITE_UID.match(uid) or uid in seen or uid.startswith("hmc-"):
            bad.append(f"{name}: uid {uid} is taken or not a plain name")
            continue
        seen.add(uid)
        boards.append({**d, "uid": uid, "title": str(d.get("title") or uid), "id": None})
    return boards, bad


def _site_links(site: list[dict], base: str) -> list[dict]:
    return [_link(f["title"], f"{base}/d/{f['uid']}") for f in site]


def _site_board(board: dict, site: list[dict], base: str) -> dict:
    """A site board with HMC's links first, then its own ones HMC's do not already name."""
    ours = [_link("Back to HMC", f"{config.ORIGIN}/_hmc/system/house", "external link"),
            _link("HMC", f"{base}/d/{OVERVIEW}"), _link("HMC Infra", f"{base}/d/{INFRA}")] \
        + _site_links([f for f in site if f["uid"] != board["uid"]], base)
    names = {x["title"] for x in ours}
    return {**board, "links": ours + [x for x in board.get("links") or []
                                      if isinstance(x, dict) and x.get("title") not in names]}


def _link(title: str, url: str, icon: str = "dashboard") -> dict:
    return {"title": title, "type": "link", "icon": icon, "tooltip": "", "url": url, "targetBlank": False,
            "asDropdown": False, "includeVars": False, "keepTime": False, "tags": []}


def _key_series(mon: dict, expo: dict) -> tuple[str | None, list]:
    """(build_info name, the first plain gauges) of an app, by the rules the app dashboard uses."""
    declared = [s for s in mon.get("series") or [] if isinstance(s.get("name"), str)]
    build = next((n for n in list(expo) + sorted(s["name"] for s in declared) if n.endswith("_build_info")), None)
    gauges = []
    for s in declared:
        kind, labels = _kind(s["name"], expo)
        if s["name"] != build and kind == "gauge" and not labels:
            gauges.append((s["name"], s.get("meaning") or s["name"]))
    return build, gauges[:2]


def infra(src: list[str], inst: str, site: list[dict], base: str) -> dict:
    """HMC Infra: what any HMC house runs on, its edge and tunnel, Prometheus's targets, and host
    and containers when their exporters are scraped. No device, chip or host name: those are the
    house's own boards (the site folder). Whether HMC and each app answer is on the HMC board, so
    it is not drawn twice (add a panel when one is missed, not in advance)."""
    g = _Grid()
    g.row("HMC's edge")
    g.add(_stat("Certificate, days left", 'min((probe_ssl_earliest_cert_expiry{job="hmc-probe"} - time()) / 86400)',
                "d", "The earliest expiry of the certificates the probes through HMC's origin saw", graph="none",
                color="background", defaults={"decimals": 0, "thresholds": {"mode": "absolute", "steps": [
                    {"color": "red", "value": None}, {"color": "orange", "value": 7}, {"color": "green", "value": 21}]}}),
          6, 4)
    if "tunnel" in src:
        g.add(_stat("Tunnel connections", "sum(cloudflared_tunnel_ha_connections)", desc="Live connections to "
                    "Cloudflare's edge; 0 is no WAN while the container still runs", color="background",
                    defaults={"thresholds": {"mode": "absolute", "steps": [{"color": "red", "value": None},
                                                                           {"color": "green", "value": 1}]}}), 6, 4)
    if "edge" in src:
        g.add(_stat("Server errors, per minute", 'sum(rate(traefik_entrypoint_requests_total{code=~"5.."}[5m])) * 60',
                    desc="Traefik's 5xx answers", defaults={"decimals": 1}), g.width(), 4)
        g.add(_series("Requests per second, by status", [(
            'sum by (class) (label_replace(rate(traefik_entrypoint_requests_total[5m]), "class", "${1}xx", "code", "(.).*"))',
            "{{class}}")], "reqps"), 24, 7)
    g.row("Prometheus")
    # One tile per job that is down, and a single green 0 while none is: an empty bar chart read
    # as broken (2026-11-29)
    g.add(_stat("Targets down, by job", "count by (job) (up == 0) or vector(0)", legend="{{job}}", graph="none",
                color="background", text="value_and_name",
                defaults={"thresholds": {"mode": "absolute", "steps": [{"color": "green", "value": None},
                                                                       {"color": "red", "value": 1}]}}), 24, 4)
    if "host" in src:
        g.row("Host")
        # Load, memory and disk side by side, each a trend on a 0-100 % scale (HMC#369, operator
        # 2026-11-14: disk "not aligned with CPU and memory"). Disk is one line per mount, found by
        # the query, and the tooltip also names the used space: a second query, hidden from the
        # plot and the legend, in bytes.
        g.add(_series("Load per CPU", [('max by (instance) (node_load5) / count by (instance) '
                                        '(node_cpu_seconds_total{mode="idle"})', "{{instance}}")], "percentunit"), 8, 7)
        g.add(_series("Memory used", [("max by (instance) (1 - node_memory_MemAvailable_bytes / "
                                       "node_memory_MemTotal_bytes)", "{{instance}}")], "percentunit",
                      defaults={"min": 0, "max": 1}), 8, 7)
        fs = '{fstype!~"tmpfs|devtmpfs|overlay|squashfs|ramfs|vfat|fuse.*|nsfs|proc|sysfs"}'
        disk = _series("Disk used", [
            (f"max by (instance, mountpoint) (1 - node_filesystem_avail_bytes{fs} / node_filesystem_size_bytes{fs})",
             "{{instance}} {{mountpoint}}"),
            (f"max by (instance, mountpoint) (node_filesystem_size_bytes{fs} - node_filesystem_avail_bytes{fs})",
             "{{instance}} {{mountpoint}} used")], "percentunit",
            "Share of each mount in use; hover for the space it holds",
            options={"tooltip": {"mode": "multi", "sort": "desc"}, "legend": {"displayMode": "list", "placement": "bottom"}})
        disk["fieldConfig"]["overrides"] = [
            {"matcher": {"id": "byFrameRefID", "options": "A"},
             "properties": [{"id": "min", "value": 0}, {"id": "max", "value": 1},
                            {"id": "thresholds", "value": {"mode": "absolute", "steps": [
                                {"color": "green", "value": None}, {"color": "orange", "value": 0.8},
                                {"color": "red", "value": 0.9}]}}]},
            {"matcher": {"id": "byFrameRefID", "options": "B"},
             "properties": [{"id": "unit", "value": "bytes"},
                            {"id": "custom.hideFrom", "value": {"viz": True, "legend": True, "tooltip": False}},
                            {"id": "custom.axisPlacement", "value": "hidden"}]}]
        g.add(disk, 8, 7)
    if "containers" in src:
        g.row("Containers")
        g.add(_bars("Memory, by pod", 'topk(10, sum by (pod_name) (podman_container_mem_usage_bytes{pod_name!=""}))',
                    "{{pod_name}}", "bytes"), 24, 8)
        g.add(_series("CPU, by pod", [('topk(5, sum by (pod_name) (rate(podman_container_cpu_seconds_total'
                                       '{pod_name!=""}[5m])))', "{{pod_name}}")], "percentunit"), 24, 7)
    links = [_link("Back to HMC", f"{config.ORIGIN}/_hmc/system/monitoring", "external link"),
             _link("HMC", f"{base}/d/{OVERVIEW}")] + _site_links(site, base)
    return {"uid": INFRA, "title": "HMC Infra", "tags": ["hmc"], "schemaVersion": 39, "links": links,
            "time": {"from": "now-24h", "to": "now"}, "refresh": "1m", "panels": g.panels, "id": None}


def overview(apps: list[dict], inst: str, site: list[dict], base: str) -> dict:
    """The HMC board, Grafana's home (part 7; HMC's own board merged in 2.98.0): HMC in a line,
    every monitored app as a tile that opens its dashboard, HMC's own loop, copies and sign-ins,
    then one collapsed row per app with its version and first plain numbers."""
    g = _Grid()
    sel = f'{{job="{SELF}"}}'
    g.add(_stat("HMC", f'max(probe_success{{instance="{inst}"}})', graph="none", color="background",
                defaults=UP), 6, 4)
    g.add(_stat("HMC version", f"hmc_build_info{sel}", graph="none", text="name", legend="{{version}}"), 6, 4)
    g.add(_stat("Targets down", "count(up == 0) or vector(0)", color="background", graph="none",
                defaults={"thresholds": {"mode": "absolute", "steps": [{"color": "green", "value": None},
                                                                       {"color": "red", "value": 1}]},
                          "links": [{"title": "HMC Infra", "url": f"{base}/d/{INFRA}"}]}), 6, 4)
    g.add(_stat("Needs attention", 'sum(hmc_attention{severity="red"})', color="background", graph="none",
                defaults={"thresholds": {"mode": "absolute", "steps": [{"color": "green", "value": None},
                                                                       {"color": "red", "value": 1}]},
                          "links": [{"title": "Back to HMC", "url": f"{config.ORIGIN}/_hmc/"}]}), 6, 4)
    if apps:
        g.add(_stat("Apps", f'max by (app) (probe_success{{job="hmc-probe", app!="{SELF}"}})', legend="{{app}}", graph="none",
                    color="background", text="value_and_name",
                    desc="Each app's health check through HMC; a tile opens the app's dashboard",
                    defaults={**UP, "links": [{"title": "${__field.labels.app} dashboard",
                                               "url": f"{base}/d/hmc-${{__field.labels.app}}"}]}), 24, 5)
    g.row("HMC")
    g.add(_stat("Operations running", f"hmc_ops_running{sel}", graph="none"), 6, 4)
    g.add(_stat("Since the loop last finished", f"hmc_loop_age_seconds{sel}", "s",
                "The five-minute loop that applies enrolments and watches copies", graph="none"), 6, 4)
    g.add(_bars("Off-host copies", f"hmc_offsite_ok{sel}", "{{schedule}}",
                desc="Each ticked off-host copy: 1 fine, 0 failed or stale",
                defaults={"min": 0, "max": 1, "thresholds": {"mode": "absolute", "steps": [
                    {"color": "red", "value": None}, {"color": "green", "value": 1}]}}), 12, 4)
    g.add(_series("Failed sign-ins, per hour", [(f"increase(hmc_signin_failures_total{sel}[1h])", "failed")]), 24, 6)
    for a in apps:
        inner = _Grid()
        sel = f'{{job="{a["app"]}"}}'
        link = [{"title": f"{a['name']} dashboard", "url": f"{base}/d/hmc-{a['app']}"}]
        if a["build"]:
            inner.add(_stat("Version", f"{a['build']}{sel}", graph="none", text="name", legend="{{version}}",
                            defaults={"links": link}), 6, 4)
        for n, meaning in a["gauges"]:
            inner.add(_stat(meaning, f"{n}{sel}", _unit(n), n, defaults={"links": link}), 6, 4)
        if not inner.panels:                      # a probe-only app: its tile above says it all
            continue
        g.row(a["name"], inner.panels)
        for p in g.panels[-1]["panels"]:          # inside a row, panels sit below its header
            p["gridPos"]["y"] += g.y + 1
    links = [_link("Back to HMC", f"{config.ORIGIN}/_hmc/", "external link"),
             _link("HMC Infra", f"{base}/d/{INFRA}")] + _site_links(site, base) \
        + [{"title": "Apps", "type": "dashboards", "tags": ["hmc-app"], "asDropdown": True, "icon": "apps",
            "includeVars": False, "keepTime": False, "targetBlank": False, "tooltip": "", "url": ""}]
    return {"uid": OVERVIEW, "title": "HMC", "tags": ["hmc"], "schemaVersion": 39, "links": links,
            "time": {"from": "now-24h", "to": "now"}, "refresh": "1m", "panels": g.panels, "id": None}


def _self_desired(con, svc: str, ds: str) -> tuple[dict, list[dict], list[dict], str]:
    """(agent targets, the dashboards, the House checks' rules, what the detail adds) HMC would
    write for itself now: the HMC board, HMC Infra, then the site boards, the first carrying the
    accepted House checks that return data (HMC#232), or a board of their own when there is none."""
    mon = self_monitoring()
    g = registry.get(con, svc)
    base = g["base_path"].rstrip("/") if g and g["base_path"] else ""
    boards, bad = _site_boards(svc)
    src = sources(con, svc, ds)
    apps = []
    for e in con.execute("SELECT app FROM service_enroll WHERE fold='monitoring' AND app!=? ORDER BY app",
                         (SELF,)).fetchall():
        row = registry.get(con, e["app"])
        if not row:
            continue
        m = monitoring(con, row)
        if e["app"] not in _EXPO:
            _EXPO[e["app"]] = exposition(m["metrics"]) if m.get("metrics") else {}
        build, gauges = _key_series(m, _EXPO[e["app"]])
        apps.append({"app": e["app"], "name": row["label"] or row["name"] or e["app"], "build": build,
                     "gauges": gauges, "instance": m.get("probe_instance") or ""})
    inst = mon["probe_instance"]
    targets = {"scrape": {"port": config.LAN_PORT, "path": "/_hmc/metrics"},
               "probe": {"url": mon["probe"], "instance": inst}}
    checks = housechecks.live(con, svc, ds, housechecks.accepted(con))
    if checks and not boards:
        boards = [housechecks.blank()]
    site = [{"uid": b["uid"], "title": b["title"]} for b in boards]
    boards = [_site_board(b, site, base) for b in boards]
    if checks:
        boards[0] = housechecks.dashboard(checks, boards[0])
    rules = [housechecks.rule(c, ds) for c in checks if c["alert"]]
    note = f", site boards {', '.join(b['uid'] for b in boards)}" if boards else ""
    if checks:
        note += f", House checks with {len(rules)} rule{'s' if len(rules) != 1 else ''} on {boards[0]['uid']}"
    if bad:
        note += "; site files skipped: " + "; ".join(bad)
    return targets, [infra(src, inst, site, base), overview(apps, inst, site, base)] + boards, rules, note


def _write_house(con, svc: str, dashes: list[dict], rules: list[dict], message: str) -> None:
    """The site boards and the House checks' rules written into the site folder, the boards and
    rules no longer wanted removed, and the checks' own folder from before 2.99.0 with them."""
    if dashes and _gf(con, svc, "GET", f"api/folders/{SITE_UID}", missing_ok=True) is None:
        _gf(con, svc, "POST", "api/folders", {"uid": SITE_UID, "title": housechecks.FOLDER})
    for d in dashes:
        _gf(con, svc, "POST", "api/dashboards/db", {"dashboard": d, "folderUid": SITE_UID, "overwrite": True,
                                                     "message": message})
    want = {r["uid"] for r in rules}
    for r in rules:
        if _gf(con, svc, "PUT", f"api/v1/provisioning/alert-rules/{r['uid']}", r, missing_ok=True) is None:
            _gf(con, svc, "POST", "api/v1/provisioning/alert-rules", r)
    for r in _gf(con, svc, "GET", "api/v1/provisioning/alert-rules") or []:
        if r.get("folderUID") in (SITE_UID, housechecks.OLD_FOLDER_UID) and r.get("uid") not in want:
            _gf(con, svc, "DELETE", f"api/v1/provisioning/alert-rules/{r['uid']}", missing_ok=True)
    keep = {d["uid"] for d in dashes}
    for f in _gf(con, svc, "GET", f"api/search?type=dash-db&folderUIDs={SITE_UID}") or []:
        if f.get("uid") and f["uid"] not in keep:
            _gf(con, svc, "DELETE", f"api/dashboards/uid/{f['uid']}", missing_ok=True)
    if _gf(con, svc, "GET", f"api/folders/{housechecks.OLD_FOLDER_UID}", missing_ok=True) is not None:
        _gf(con, svc, "DELETE", f"api/folders/{housechecks.OLD_FOLDER_UID}?forceDeleteRules=true", missing_ok=True)


def exporter_targets(con) -> dict[str, dict | None]:
    """HMC#231: {app: scrape target, or None to remove} for every catalogue entry app that
    declares `scrape` (the node and podman exporters). Prometheus scrapes one while it is
    installed; the job is the app's name, as for an app, and the Infrastructure dashboard's Host
    and Containers rows follow from the series appearing (sources)."""
    from . import catalogue
    have = {r["app"] for r in registry.all_apps(con)}
    out = {}
    for doc in catalogue.entries().values():
        for a in doc["apps"]:
            if a.get("scrape"):
                out[a["name"]] = ({"port": a["port"], "path": a["scrape"]} if a["name"] in have else None)
    return out


def _put_exporters(who: str, exp: dict) -> None:
    """Writes the installed ones' targets; None removes one. The agent's `remove` drops an
    uninstalled app's targets itself, so a tick never has to delete."""
    for app, scrape in sorted(exp.items()):
        try:
            if scrape:
                agent.call(who, "monitor.put", app, scrape=scrape)
            else:
                agent.call(who, "monitor.delete", app)
        except agent.Error as e:
            raise Step(f"agent monitor for {app}: {e}") from None


LOKI_UID = "hmc-loki"


def loki_source(con) -> dict | None:
    """HMC#680: the Grafana data source for the Logs product's Loki while it is installed, else
    None. Host network on both sides, as Prometheus."""
    from . import catalogue
    if "loki" not in {r["app"] for r in registry.all_apps(con)}:
        return None
    port = next(a["port"] for d in catalogue.entries().values() for a in d["apps"] if a["name"] == "loki")
    # not "Loki": a house that ran a Loki before HMC may have one provisioned by that name, read-only,
    # and Grafana refuses a second (homesrv, 2026-12-21)
    return {"uid": LOKI_UID, "name": "Logs (HMC)", "type": "loki", "access": "proxy",
            "url": f"http://localhost:{port}", "jsonData": {"maxLines": 1000}}


def _put_loki(con, svc: str) -> str:
    """The data source in step with the product. A refusal is said in the detail, never raised: the
    dashboards and rules around it must still be written."""
    want = loki_source(con)
    try:
        have = _gf(con, svc, "GET", f"api/datasources/uid/{LOKI_UID}", missing_ok=True)
        if want and have is None:
            _gf(con, svc, "POST", "api/datasources", want)
        elif want and any(have.get(k) != v for k, v in want.items() if k != "jsonData"):
            _gf(con, svc, "PUT", f"api/datasources/uid/{LOKI_UID}", want)
        elif not want and have is not None:
            _gf(con, svc, "DELETE", f"api/datasources/uid/{LOKI_UID}", missing_ok=True)
    except Step as e:
        return f"; Loki data source not written: {e}"
    return ", the Loki data source" if want else ""


def apply_self(con, who: str, message: str) -> str:
    """HMC enrolls itself: its targets, rule hmc-hmc-down, the HMC and HMC Infra dashboards, and
    the HMC board as Grafana's home."""
    m, svc, why = mode(con, "monitoring")
    if m != "enroll":
        raise Step(why)
    ds = _datasource_uid(con, svc)
    targets, dashes, rules, note = _self_desired(con, svc, ds)
    if _gf(con, svc, "GET", f"api/folders/{FOLDER_UID}", missing_ok=True) is None:
        _gf(con, svc, "POST", "api/folders", {"uid": FOLDER_UID, "title": FOLDER})
    _write_house(con, svc, dashes[2:], rules, message)
    for d in dashes[:2]:
        _gf(con, svc, "POST", "api/dashboards/db", {"dashboard": d, "folderUid": FOLDER_UID, "overwrite": True,
                                                     "message": message})
    # HMC's own board until 2.98.0, merged into the HMC board: gone on the first apply after it
    _gf(con, svc, "DELETE", f"api/dashboards/uid/hmc-{SELF}", missing_ok=True)
    _gf(con, svc, "PATCH", "api/org/preferences", {"homeDashboardUID": OVERVIEW})
    rule = down_rule(SELF, "HMC", targets["probe"]["instance"], ds)
    for r in (rule, offsite_rule(ds)):
        if _gf(con, svc, "PUT", f"api/v1/provisioning/alert-rules/{r['uid']}", r, missing_ok=True) is None:
            _gf(con, svc, "POST", "api/v1/provisioning/alert-rules", r)
    try:
        agent.call(who, "monitor.put", SELF, **targets)
    except agent.Error as e:
        raise Step(f"agent monitor.put: {e}") from None
    exp = exporter_targets(con)
    _put_exporters(who, {a: t for a, t in exp.items() if t})
    detail = (f"probe and scrape targets, dashboards {OVERVIEW} (Grafana's home) and {INFRA}, "
              f"rules {rule['uid']} and hmc-offsite-copy")
    if any(exp.values()):
        detail += ", scraping " + ", ".join(a for a, t in sorted(exp.items()) if t)
    detail += _put_loki(con, svc) + note
    con.execute("INSERT OR REPLACE INTO service_enroll(app, fold, ref, hook_hash, detail, at, by) "
                "VALUES (?,?,?,?,?,?,?)", (SELF, "monitoring", OVERVIEW,
                                          _fingerprint(targets, {"d": dashes, "r": rules, "x": exp,
                                                                 "l": loki_source(con)}),
                                          detail, int(time.time()), who))
    return detail


def enroll_self(con, who: str) -> str:
    detail = apply_self(con, who, f"HMC enroll by {who}")
    db.audit(con, who, "monitoring-enroll", SELF, detail)
    return detail


def resync_self(con, svc: str) -> None:
    """The tick's part for HMC: an app enrolled or removed, an exporter appearing, a House
    dashboard added, all change what the overview and the infrastructure draw."""
    e = enrolled(con, SELF, "monitoring")
    if not e:
        return
    targets, dashes, rules, _ = _self_desired(con, svc, _datasource_uid(con, svc))
    if _fingerprint(targets, {"d": dashes, "r": rules, "x": exporter_targets(con),
                              "l": loki_source(con)}) != e["hook_hash"]:
        detail = apply_self(con, "hmc", "HMC re-sync: the apps, sources or HMC changed")
        db.audit(con, "hmc", "monitoring-resync", SELF, detail)


def unenroll_self(con, who: str) -> str:
    if not enrolled(con, SELF, "monitoring"):
        return "HMC is not enrolled"
    _, svc, _ = mode(con, "monitoring")
    try:
        agent.call(who, "monitor.delete", SELF)
    except agent.Error as e:
        raise Step(f"agent monitor.delete: {e}") from None
    _put_exporters(who, {a: None for a, t in exporter_targets(con).items() if t})  # HMC#231: with HMC only
    note = ""
    if svc:
        try:
            if (_gf(con, svc, "GET", "api/org/preferences") or {}).get("homeDashboardUID") == OVERVIEW:
                _gf(con, svc, "PATCH", "api/org/preferences", {"homeDashboardUID": ""})
            _gf(con, svc, "DELETE", f"api/v1/provisioning/alert-rules/hmc-{SELF}-down", missing_ok=True)
            _gf(con, svc, "DELETE", "api/v1/provisioning/alert-rules/hmc-offsite-copy", missing_ok=True)
            for uid in (OVERVIEW, INFRA, f"hmc-{SELF}"):
                _gf(con, svc, "DELETE", f"api/dashboards/uid/{uid}", missing_ok=True)
            _gf(con, svc, "DELETE", f"api/datasources/uid/{LOKI_UID}", missing_ok=True)
            _write_house(con, svc, [], [], "")              # House checks need HMC's monitoring
        except Step as e:
            note = f"; Grafana not changed: {e}"
    con.execute("DELETE FROM service_enroll WHERE app=? AND fold='monitoring'", (SELF,))
    detail = f"targets, dashboards and rule removed{note}"
    db.audit(con, who, "monitoring-unenroll", SELF, detail)
    return detail


# --- the Grafana package (Monitoring, describe mode) ----------------------------------------

def probe_instance(row) -> str:
    return f"{urllib.parse.urlsplit(config.ORIGIN).netloc}{row['base_path']}"


def _target(url: str) -> tuple[str, str]:
    """(host:port, path) of a URL."""
    u = urllib.parse.urlsplit(url)
    return u.netloc, u.path or "/"


def exposition(url: str) -> dict:
    """{family: {"type", "labels"}} from the app's metrics text: the declared names say what to
    chart, the exposition says how (a counter's rate, a gauge's value, one line per label). A
    `_total` name alone would mislead: hmtree_people_total and hmtrip_documents_total are gauges.
    Unreachable metrics give {} and the dashboard falls back to plain value panels."""
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as r:
            return parse_exposition(r.read(2_000_000).decode(errors="replace"))
    except (urllib.error.URLError, OSError, ValueError):
        return {}


def parse_exposition(text: str) -> dict:
    fams: dict = {}
    for line in text.splitlines():
        if line.startswith("# TYPE "):
            parts = line.split()
            if len(parts) >= 4:
                fams.setdefault(parts[2], {"type": parts[3], "labels": set()})["type"] = parts[3]
        elif line and not line.startswith("#"):
            head = line.split(" ", 1)[0]
            name, _, rest = head.partition("{")
            base = next((name[:-len(x)] for x in ("_total", "_created") if name.endswith(x)
                         and name[:-len(x)] in fams), name)
            f = fams.setdefault(base if base in fams else name, {"type": "untyped", "labels": set()})
            f["labels"] |= {kv.split("=", 1)[0] for kv in rest.rstrip("}").split(",") if "=" in kv}
    return {k: {"type": v["type"], "labels": sorted(v["labels"])} for k, v in fams.items()}


def _unit(metric: str) -> str:
    return "bytes" if metric.endswith("_bytes") else "s" if metric.endswith("_seconds") else "short"


def _kind(metric: str, expo: dict) -> tuple[str, list]:
    """("counter"|"gauge", labels). The exposition decides; without it, `_total` is a counter."""
    f = expo.get(metric) or expo.get(metric.removesuffix("_total")) or {}
    kind = f.get("type") or ("counter" if metric.endswith("_total") else "gauge")
    return ("counter" if kind == "counter" else "gauge"), list(f.get("labels") or [])


class _Grid:
    """Panels laid left to right in a 24-wide grid, a new line when the next one does not fit."""

    def __init__(self) -> None:
        self.panels: list[dict] = []
        self.y = 0

    def _line(self) -> list[dict]:
        return [q for q in self.panels if q["gridPos"]["y"] == self.y]

    def add(self, p: dict, w: int, h: int) -> dict:
        line = self._line()
        row_x = sum(q["gridPos"]["w"] for q in line)
        if row_x + w > 24 or any(q["type"] == "row" for q in line):
            self.y = max(q["gridPos"]["y"] + q["gridPos"]["h"] for q in self.panels)
            row_x = 0
        self.panels.append({**p, "gridPos": {"x": row_x, "y": self.y, "w": w, "h": h}})
        return self.panels[-1]

    def row(self, title: str, inner: list | None = None) -> None:
        """A row header. With `inner` it is collapsed and carries its panels (Grafana's model),
        so a long dashboard on a phone is a list of headers until one is opened."""
        self.y = max((q["gridPos"]["y"] + q["gridPos"]["h"] for q in self.panels), default=0)
        self.panels.append({"type": "row", "title": title, "collapsed": inner is not None,
                            "gridPos": {"x": 0, "y": self.y, "w": 24, "h": 1}, "panels": inner or []})

    def width(self) -> int:
        return 24 - sum(q["gridPos"]["w"] for q in self._line())


def _stat(title, expr, unit="short", desc="", **o):
    return {"type": "stat", "title": title, "description": desc,
            "targets": [{"expr": expr, "refId": "A", **({"legendFormat": o.pop("legend")} if "legend" in o else {})}],
            "fieldConfig": {"defaults": {"unit": unit, **o.pop("defaults", {})}, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "graphMode": o.pop("graph", "area"), "colorMode": o.pop("color", "none"),
                        "textMode": o.pop("text", "auto"), "justifyMode": "auto"}}


def _series(title, targets, unit="short", desc="", **o):
    """A time series panel; `targets` is [(expr, legend)]."""
    return {"type": "timeseries", "title": title, "description": desc,
            "targets": [{"expr": x, "refId": chr(65 + i), "legendFormat": lg} for i, (x, lg) in enumerate(targets)],
            "fieldConfig": {"defaults": {"unit": unit, **o.pop("defaults", {})}, "overrides": []}, **o}


def _bars(title, expr, legend, unit="short", desc="", **o):
    """Horizontal bar gauge, one bar per series, the last value."""
    return {"type": "bargauge", "title": title, "description": desc,
            "targets": [{"expr": expr, "refId": "A", "legendFormat": legend, "instant": True}],
            "fieldConfig": {"defaults": {"unit": unit, **o.pop("defaults", {})}, "overrides": []},
            "options": {"orientation": "horizontal", "displayMode": "basic", "showUnfilled": True,
                        "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}}}


UP = {"mappings": [{"type": "value", "options": {"0": {"text": "down", "color": "red"},
                                                 "1": {"text": "up", "color": "green"}}}],
      "thresholds": {"mode": "absolute", "steps": [{"color": "red", "value": None}, {"color": "green", "value": 1}]}}


def dashboard(app: str, name: str, mon: dict, expo: dict | None = None) -> dict:
    """The generic dashboard: whether it answers and its version on top, then the app's declared
    series drawn by kind (part 5). A plain gauge is a number with its trend, a gauge with labels
    one line per value, a counter its increase per hour. A probe-only app keeps the probe panels."""
    expo = expo or {}
    inst = mon.get("probe_instance") or f"{app}_local"
    sel = f'{{job="{app}"}}'
    g = _Grid()
    add, panels, stat, up = g.add, g.panels, _stat, UP
    # max(): one series per panel. Over the 7-day range a retired probe of the same instance (hm's
    # hand `http` job until part 4) drew a second "up" tile and a second line (part 5)
    add(stat("Answering", f'max(probe_success{{instance="{inst}"}})', graph="none", color="background",
             defaults=up), 4, 4)
    declared = {s.get("name") for s in mon.get("series") or []}
    build = next((n for n in list(expo) + sorted(declared) if isinstance(n, str) and n.endswith("_build_info")), None)
    if build:
        add(stat("Version", f"{build}{sel}", graph="none", text="name", legend="{{version}}"), 4, 4)
    if mon.get("metrics"):
        add(stat("Scraped", f"max(up{sel})", graph="none", color="background", defaults=up), 4, 4)
    add({"type": "timeseries", "title": "Health check time", "fieldConfig": {"defaults": {"unit": "s"}, "overrides": []},
         "targets": [{"expr": f'max(probe_duration_seconds{{instance="{inst}"}})', "refId": "A",
                      "legendFormat": "probe"}]},
        g.width(), 4)
    gauges, lists, counters = [], [], []
    for s in mon.get("series") or []:
        n = s.get("name")
        if not isinstance(n, str) or n == build:
            continue
        kind, labels = _kind(n, expo)
        (counters if kind == "counter" else lists if labels else gauges).append((n, s.get("meaning") or n, labels))
    for n, meaning, _ in gauges:
        add(stat(meaning, f"{n}{sel}", _unit(n), n), 6, 4)
    for n, meaning, labels in lists:
        legend = " ".join(f"{{{{{l}}}}}" for l in labels)
        add({"type": "bargauge", "title": meaning, "description": n,
             "targets": [{"expr": f"{n}{sel}", "refId": "A", "legendFormat": legend, "instant": True}],
             "fieldConfig": {"defaults": {"unit": _unit(n)}, "overrides": []},
             "options": {"orientation": "horizontal", "displayMode": "basic", "showUnfilled": True,
                         "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}}}, 12, 8)
    for n, meaning, labels in counters:
        legend = " ".join(f"{{{{{l}}}}}" for l in labels) or meaning
        add({"type": "timeseries", "title": f"{meaning}, per hour", "description": n, "interval": "1h",
             "targets": [{"expr": f"sum by ({', '.join(labels)}) (increase({n}{sel}[1h]))" if labels
                          else f"increase({n}{sel}[1h])", "refId": "A", "legendFormat": legend}],
             "fieldConfig": {"defaults": {"unit": _unit(n), "custom": {"drawStyle": "bars", "fillOpacity": 60}},
                             "overrides": []}}, 12, 7)
    return {"uid": f"hmc-{app}", "title": f"{name} (HMC)", "tags": ["hmc", app], "schemaVersion": 39,
            "time": {"from": "now-7d", "to": "now"}, "refresh": "5m", "panels": panels}


def package(con, row) -> bytes:
    """A zip for another solution: dashboard, alert rule, scrape and probe snippets."""
    app, name = row["app"], row["label"] or row["name"]
    mon = monitoring(con, row)
    scrape = probe = ""
    if mon["metrics"]:
        hp, path = _target(mon["metrics"])
        scrape = (f"- job_name: {app}\n  scrape_interval: 60s\n  metrics_path: {path}\n"
                  f"  static_configs:\n    - targets: ['{hp}']\n  relabel_configs:\n"
                  f"    - {{ target_label: instance, replacement: '{app}' }}\n"
                  # HMC#670: one product's instances share a dashboard by this label; job stays the app
                  f"    - {{ target_label: product, replacement: '{row['product'] or app}' }}\n")
    if mon["probe"]:
        probe = (f"# a target of a blackbox http_2xx job\n"
                 f"- {{ targets: ['{mon['probe']}'], labels: {{ instance: {mon['probe_instance']} }} }}\n")
    r = down_rule(app, name, mon.get("probe_instance") or app, "prometheus")
    rule = {"apiVersion": 1, "groups": [{"orgId": 1, "name": FOLDER_UID, "folder": FOLDER,
            "interval": "1m", "rules": [{k: v for k, v in r.items() if k not in ("folderUID", "ruleGroup", "orgID")}]}]}
    lines = [f"{name}: monitoring package from HMC, {time.strftime('%Y-%m-%d')}", "",
             f"Health: {mon['health'] or 'not declared'}", f"Metrics: {mon['metrics'] or 'not declared'}"]
    lines += [f"  {s.get('name')}: {s.get('meaning', '')}" for s in mon["series"]]
    lines += ["", "dashboard.json        import in Grafana (Dashboards, New, Import)",
              "alert-rules.yaml      Grafana alerting provisioning file; set datasourceUid to your Prometheus uid"]
    lines += ["prometheus-scrape.yml a scrape_configs entry"] if scrape else []
    lines += ["prometheus-probe.yml  a static target for a blackbox http_2xx job"] if probe else []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        # one fixed entry time: the same package is the same bytes, whichever second it is built in
        put = lambda name, text: z.writestr(zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0)), text,
                                            compress_type=zipfile.ZIP_DEFLATED)
        put("README.txt", "\n".join(lines) + "\n")
        put("dashboard.json", json.dumps(dashboard(app, name, mon, exposition(mon["metrics"])
                                                           if mon["metrics"] else None), indent=2))
        put("alert-rules.yaml", json.dumps(rule, indent=2))
        if scrape:
            put("prometheus-scrape.yml", scrape)
        if probe:
            put("prometheus-probe.yml", probe)
    return buf.getvalue()


# --- System schedules (plan §7 part 6) ------------------------------------------------------
#
# The house's backups that are not one app's (configuration, /etc, home directories, the SMB
# share, HMC itself, the forge). "Own" records a schedule as zerobyte has it, so owning changes
# nothing on disk; the recorded values are what "Put back" restores when it drifts or goes.
# They live in HMC's database, not in the repository: the paths are the house's, not HMC's.
# A schedule neither owned here nor enrolled by an app is listed as not HMC's, with Delete.

SPEC = ("volumeId", "includePaths", "excludePatterns", "cronExpression", "retentionPolicy", "enabled")


def _spec(b: dict) -> dict:
    return {k: b.get(k) for k in SPEC} | {"includePaths": b.get("includePaths") or [],
                                          "excludePatterns": b.get("excludePatterns") or []}


def _sid(x: dict) -> str:
    return str(x.get("shortId") or x.get("id"))


def _own_volumes(con, svc: str) -> list[str]:
    """zerobyte's own writable host mounts (backups, restore): their volumes are its tools."""
    m = ops.settings(con, svc)["manifest"] or {}
    return [p["mount"].rstrip("/") for p in ((m.get("host") or {}).get("paths") or [])
            if p.get("readonly") is False]


def _app_of(con, svc: str, b: dict, vols: dict) -> str | None:
    """The deployed app whose data directory the schedule copies, if any."""
    vpath = ((vols.get(b.get("volumeId")) or {}).get("config") or {}).get("path")
    if not vpath:
        return None
    paths = [vpath.rstrip("/") + "/" + p.lstrip("/") for p in b.get("includePaths") or []]
    for r in con.execute("SELECT app FROM apps ORDER BY app"):
        if not _deployed(con, r["app"]):
            continue
        cpath = container_path(con, svc, host_dir(r["app"]))
        if cpath and paths and all(_under(p.rstrip("/"), cpath) for p in paths):
            return r["app"]
    return None


def system_report(con) -> dict:
    """The System page's Backup fold: owned schedules with their state, the ones nobody owns,
    and volumes no schedule uses."""
    m, svc, why = mode(con, "backup")
    out = {"mode": m, "why": why, "owned": [], "foreign": [], "volumes": [], "apps": 0}
    if m != "enroll":
        return out
    try:
        vlist = _zb(con, svc, "GET", "api/v1/volumes")
        backups = _zb(con, svc, "GET", "api/v1/backups")
    except Step as e:
        return out | {"error": str(e)}
    vols = {v["id"]: v for v in vlist}
    by_sid = {_sid(b): b for b in backups}
    app_refs = {r["ref"] for r in con.execute("SELECT ref FROM service_enroll WHERE fold='backup'")}
    owned_refs = set()
    ms = lambda v: int(v / 1000) if isinstance(v, (int, float)) else None
    for r in con.execute("SELECT * FROM system_backup ORDER BY name"):
        want = json.loads(r["spec"])
        b = by_sid.get(r["ref"])
        owned_refs.add(r["ref"])
        row = {"name": r["name"], "ref": r["ref"], "want": want,
               "volume": (vols.get(want["volumeId"]) or {}).get("name", f"volume {want['volumeId']} (gone)")}
        if not b:
            row["state"] = "missing"
        else:
            have = _spec(b)
            row["differs"] = [k for k in SPEC if have[k] != want[k]]
            row["state"] = "differs" if row["differs"] else "as owned"
            row |= {"last_at": ms(b.get("lastBackupAt")), "last_status": b.get("lastBackupStatus"),
                    "next_at": ms(b.get("nextBackupAt"))}
        out["owned"].append(row)
    for b in backups:
        if _sid(b) in app_refs:
            out["apps"] += 1
        elif _sid(b) not in owned_refs:
            out["foreign"].append({
                "ref": _sid(b), "name": b.get("name"), "cron": b.get("cronExpression"),
                "volume": (vols.get(b.get("volumeId")) or {}).get("name"), "paths": b.get("includePaths") or [],
                "enabled": b.get("enabled"), "last_status": b.get("lastBackupStatus"),
                "app": _app_of(con, svc, b, vols)})
    used = {b.get("volumeId") for b in backups}
    tools = _own_volumes(con, svc)
    for v in vlist:
        path = (v.get("config") or {}).get("path") or ""
        if v["id"] not in used and not any(path and _under(path, t) for t in tools):
            out["volumes"].append({"ref": _sid(v), "name": v.get("name"), "path": path or None,
                                   "backend": (v.get("config") or {}).get("backend")})
    return out


def _system_svc(con) -> str:
    m, svc, why = mode(con, "backup")
    if m != "enroll":
        raise Step(why)
    return svc


def _run(con, svc: str, ref: str, name: str, who: str, subject: str) -> str:
    """zerobyte runs the schedule now, as its cron would: an app's pre-hook asks the app for its
    snapshot first, and the off-host copies ticked for it follow the run. zerobyte answers once
    the run is queued; the Last copy cell shows how it ended."""
    _zb(con, svc, "POST", f"api/v1/backups/{ref}/run", {})
    detail = f"backup {name} ({ref}) started now"
    db.audit(con, who, "backup-run", subject, detail)
    return detail


def run_app(con, app: str, who: str) -> str:
    """Back up now, on the app's Backup fold."""
    row = enrolled(con, app, "backup")
    if not row:
        raise Step(f"{app} is not backed up by HMC")
    _, svc, why = mode(con, "backup")
    if not svc:
        raise Step(why)
    return _run(con, svc, row["ref"], app, who, app)


def run_system(con, ref: str, who: str) -> str:
    """Back up now on System > Backup: a schedule HMC owns or one nobody owns, never an app's
    (that one runs from the app's page, where its snapshot hook is shown)."""
    svc = _system_svc(con)
    if con.execute("SELECT 1 FROM service_enroll WHERE fold='backup' AND ref=?", (ref,)).fetchone():
        raise Step(f"schedule {ref} belongs to an app; run it on that app's page")
    b = _zb(con, svc, "GET", f"api/v1/backups/{ref}")
    return _run(con, svc, ref, b.get("name") or ref, who, f"system:{b.get('name') or ref}")


def own_schedule(con, ref: str, who: str) -> str:
    """Record a schedule nobody owns as HMC's, with its values as they are."""
    svc = _system_svc(con)
    if con.execute("SELECT 1 FROM service_enroll WHERE fold='backup' AND ref=?", (ref,)).fetchone():
        raise Step(f"schedule {ref} belongs to an app; it is enrolled on that app's page")
    b = _zb(con, svc, "GET", f"api/v1/backups/{ref}")
    vols = {v["id"]: v for v in _zb(con, svc, "GET", "api/v1/volumes")}
    app = _app_of(con, svc, b, vols)
    if app:
        raise Step(f"schedule {b['name']} copies {app}'s directory; enroll it on {app}'s page")
    name = b["name"]
    if con.execute("SELECT 1 FROM system_backup WHERE name=? AND ref<>?", (name, ref)).fetchone():
        raise Step(f"HMC already owns a schedule named {name}")
    con.execute("INSERT OR REPLACE INTO system_backup(name, ref, spec, at, by) VALUES (?,?,?,?,?)",
                (name, ref, json.dumps(_spec(b)), int(time.time()), who))
    detail = f"owned schedule {name} ({ref}) as it is"
    db.audit(con, who, "backup-own", f"system:{name}", detail)
    return detail


def put_back(con, name: str, who: str) -> str:
    """The owned schedule back to its recorded values: PATCHed, or made again when gone."""
    svc = _system_svc(con)
    r = con.execute("SELECT * FROM system_backup WHERE name=?", (name,)).fetchone()
    if not r:
        raise Step(f"HMC owns no schedule named {name}")
    want = json.loads(r["spec"])
    by_sid = {_sid(b): b for b in _zb(con, svc, "GET", "api/v1/backups")}
    body = {k: want[k] for k in SPEC if k != "volumeId"}
    if r["ref"] in by_sid:
        b = by_sid[r["ref"]]
        if b.get("volumeId") != want["volumeId"]:
            raise Step(f"schedule {name} now copies another volume; zerobyte cannot move it, "
                       "release it and own the one you want")
        _zb_patch(con, svc, r["ref"], body, b)
        detail, ref = f"schedule {name} ({r['ref']}) put back to its owned values", r["ref"]
    else:
        if want["volumeId"] not in {v["id"] for v in _zb(con, svc, "GET", "api/v1/volumes")}:
            raise Step(f"volume {want['volumeId']} of schedule {name} is gone; make it in zerobyte first")
        repos = home_repos(con, svc)
        if len(repos) != 1:
            raise Step(f"zerobyte has {len(repos)} on-host repositories; HMC makes schedules in exactly one")
        b = _zb(con, svc, "POST", "api/v1/backups", {"name": name, "volumeId": want["volumeId"],
                                                     "repositoryId": repos[0]["id"], **body})
        ref = _sid(b)
        con.execute("UPDATE system_backup SET ref=? WHERE name=?", (ref, name))
        detail = f"schedule {name} was gone, made again ({ref})"
    db.audit(con, who, "backup-put-back", f"system:{name}", detail)
    return detail


def release(con, name: str, who: str) -> str:
    """HMC stops owning the schedule; zerobyte is not changed."""
    if not con.execute("DELETE FROM system_backup WHERE name=?", (name,)).rowcount:
        raise Step(f"HMC owns no schedule named {name}")
    detail = f"schedule {name} released, zerobyte not changed"
    db.audit(con, who, "backup-release", f"system:{name}", detail)
    return detail


def delete_schedule(con, ref: str, who: str) -> str:
    """Delete a schedule nobody owns. zerobyte 0.43.0 removes the schedule's row only; its
    snapshots stay in the repository."""
    svc = _system_svc(con)
    foreign = {f["ref"]: f for f in system_report(con)["foreign"]}
    f = foreign.get(ref)
    if not f:
        raise Step(f"schedule {ref} is owned by HMC or an app, or does not exist; nothing deleted")
    if f["app"]:
        raise Step(f"schedule {f['name']} copies {f['app']}'s directory; enroll it on {f['app']}'s page")
    _zb(con, svc, "DELETE", f"api/v1/backups/{ref}")
    detail = f"deleted schedule {f['name']} ({ref}), snapshots kept"
    db.audit(con, who, "backup-delete", f"zerobyte:{f['name']}", detail)
    return detail


def delete_volume(con, ref: str, who: str) -> str:
    """Delete a volume no schedule uses. zerobyte unmounts it and drops its row; for a
    directory volume no file is touched."""
    svc = _system_svc(con)
    v = {x["ref"]: x for x in system_report(con)["volumes"]}.get(ref)
    if not v:
        raise Step(f"volume {ref} is in use, zerobyte's own, or does not exist; nothing deleted")
    _zb(con, svc, "DELETE", f"api/v1/volumes/{ref}")
    detail = f"deleted volume {v['name']} ({v['path'] or v['backend']}), no file touched"
    db.audit(con, who, "backup-delete-volume", f"zerobyte:{v['name']}", detail)
    return detail
