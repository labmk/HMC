"""Routing (S5, HMC#10, docs/architecture.md; contract 1.8, hmkit spec.md §11).

HMC sends a file to the apps it belongs in **as the person**, keeps a receipt per delivery with
undo, copies a photo on from HMfoto when a measured ruleset matches, pulls each app's events,
searches every app live and resolves a cross-app `hm://` uri. Apps never call each other; HMC
is the only caller of these routes and never keeps the bytes past the last target's answer.

The person's token comes from `issue(handle)`, the governor's from `issue("hmc")` (the same
signer, sub "hmc", spec.md §8), so this module needs no key of its own and tests pass the mock's.
"""
from __future__ import annotations

import datetime
import fnmatch
import functools
import hashlib
import io
import json
import math
import re
import secrets
import struct
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import quote

from . import access, config, db, instances, registry, settings

Issue = Callable[[str], str]
GOVERNOR = "hmc"
URI = re.compile(r"^hm://([a-z][a-z0-9]{1,23})/([a-z][a-z0-9_-]{0,31})/([A-Za-z0-9._-]{1,64})$")
# Retries while an app is down: after the third failure the receipt is `failed` and an
# Attention item names it (the HMC#47 pattern). Backoff 1, 4, 16 minutes.
MAX_ATTEMPTS = 3
BACKOFF = 60
SEARCH_DEADLINE = 3.0
# Readiness (docs/architecture.md decision): a ruleset copies only while every
# estimate holds this precision at its stored threshold, and at least two estimates exist (the
# source app's "other" and a harder pool). One estimate is how food looked fine on 97 items.
READY_PRECISION = 0.95
READY_ESTIMATES = 2
WRONG_PAUSE_COUNT = 3
WRONG_WINDOW = 20
# An item scored before its source has read it is scored again: 1, 2, 4 ... 30 minutes apart, for a day.
WAIT_FIRST = 60
WAIT_MAX = 1800
WAIT_FOR = 86400
TERMINAL = ("delivered", "duplicate", "failed", "refused", "undone")

SCHEMA = [
    # One upload until every target answered; the bytes live in DATA/spool/<id>, never in SQLite.
    """CREATE TABLE IF NOT EXISTS ingest_spool (
        id       TEXT PRIMARY KEY,
        handle   TEXT NOT NULL,
        sha256   TEXT NOT NULL,
        filename TEXT NOT NULL,
        mime     TEXT NOT NULL,
        size     INTEGER NOT NULL,
        sender   TEXT,
        created  INTEGER NOT NULL)""",
    # The ledger: hash and metadata, never bytes. via: upload (HMC's page/API), auto (a ruleset
    # copy, `parent` is the delivery it came from), ui/bot/ingest (an app's own event).
    """CREATE TABLE IF NOT EXISTS receipts (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        parent   INTEGER,
        at       INTEGER NOT NULL,
        handle   TEXT NOT NULL,
        sha256   TEXT,
        filename TEXT NOT NULL DEFAULT '',
        app      TEXT NOT NULL,
        hint     TEXT,
        uri      TEXT,
        label    TEXT,
        via      TEXT NOT NULL,
        result   TEXT NOT NULL,
        detail   TEXT NOT NULL DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0,
        next_try INTEGER,
        spool    TEXT,
        event    TEXT)""",
    # A receipt whose item the source had not read yet (409 `no_vectors`): `tick` scores it again
    # until `until`, `next_at` further apart each time (`wait_gap`), `tries` made so far.
    """CREATE TABLE IF NOT EXISTS route_wait (
        receipt INTEGER PRIMARY KEY,
        until   INTEGER NOT NULL,
        next_at INTEGER NOT NULL,
        tries   INTEGER NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS receipts_at ON receipts(at)",
    "CREATE INDEX IF NOT EXISTS receipts_uri ON receipts(app, uri)",
    "CREATE UNIQUE INDEX IF NOT EXISTS receipts_event ON receipts(app, event) WHERE event IS NOT NULL",
    # rule -> targets, in order. Empty match fields match anything; a rule matches when all of
    # its set fields do. targets: [{"app", "hint"?}].
    """CREATE TABLE IF NOT EXISTS workflows (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        pos      INTEGER NOT NULL,
        label    TEXT NOT NULL,
        mime     TEXT NOT NULL DEFAULT '',
        filename TEXT NOT NULL DEFAULT '',
        camera   TEXT NOT NULL DEFAULT '',
        sender   TEXT NOT NULL DEFAULT '',
        targets  TEXT NOT NULL,
        enabled  INTEGER NOT NULL DEFAULT 1)""",
    # A ruleset scores items of `source` (an app declaring classify) and copies to `target`.
    # readiness: the imported measurement, JSON; ready only as `ready()` computes it.
    """CREATE TABLE IF NOT EXISTS rulesets (
        id        TEXT PRIMARY KEY,
        label     TEXT NOT NULL,
        source    TEXT NOT NULL,
        target    TEXT NOT NULL,
        prompts   TEXT NOT NULL DEFAULT '[]',
        examples  TEXT NOT NULL DEFAULT '[]',
        threshold REAL,
        coupling  TEXT,
        enabled   INTEGER NOT NULL DEFAULT 1,
        readiness TEXT)""",
    """CREATE TABLE IF NOT EXISTS event_cursors (
        app    TEXT PRIMARY KEY,
        cursor TEXT,
        at     INTEGER NOT NULL,
        error  TEXT)""",
    # contract 2.8: the last `people` answer of each app, replaced whole on every read (app/persons.py);
    # `people` is the JSON list, `label` what its counts count.
    """CREATE TABLE IF NOT EXISTS app_people (
        app    TEXT PRIMARY KEY,
        label  TEXT NOT NULL,
        people TEXT NOT NULL,
        at     INTEGER NOT NULL)""",
    # An upload in parts (contract 1.59) until `complete` spools it; parts in DATA/spool/parts/<id>/<n>.
    """CREATE TABLE IF NOT EXISTS ingest_uploads (
        id         TEXT PRIMARY KEY,
        handle     TEXT NOT NULL,
        bytes      INTEGER NOT NULL,
        sha256     TEXT NOT NULL,
        filename   TEXT NOT NULL,
        mime       TEXT NOT NULL,
        part_bytes INTEGER NOT NULL,
        expires    INTEGER NOT NULL)""",
]


# Contract 1.11 (hmkit#218): the upload index. `source` is the client's own name for a file,
# `bytes` its size, `changed` when the receipt last changed (null: `at`).
# into_uri: the item a target named (contract 1.26); `into` itself is an SQL keyword.
COLUMNS = [("receipts", "source", "TEXT"), ("receipts", "bytes", "INTEGER"), ("receipts", "changed", "INTEGER"),
           ("receipts", "into_uri", "TEXT"),
           ("receipts", "rule_id", "TEXT"), ("receipts", "measurement_id", "TEXT"), ("receipts", "job_id", "TEXT"),
           # HMC#506: ms from the request's arrival to body parsed, spooled, delivery start and end
           # (JSON), so a slow scan names its stage. Only ingest and parts complete write it.
           ("receipts", "timing", "TEXT"),
           ("rulesets", "state", "TEXT NOT NULL DEFAULT 'Trying'"),
           ("rulesets", "revision", "INTEGER NOT NULL DEFAULT 1"),
           # HMC#439, contract 1.48: the hint a rule sends with every copy; a label hint lets
           # the rule target its own source. `labelled`: the copy was a duplicate the hint
           # labelled, so its undo removes the label and never the item.
           ("rulesets", "hint", "TEXT"), ("receipts", "labelled", "INTEGER NOT NULL DEFAULT 0"),
           # hmkit#597, contract 2.4: set only on a kind rule, the source's kind it copies by (NULL
           # for a scored rule). The source app owns the link; HMC reads it from `kinds`.
           ("rulesets", "kind", "TEXT"),
           ("ingest_spool", "source", "TEXT"),
           # contract 1.55: the sender's date for the file, sent with it to every target.
           ("ingest_spool", "taken", "TEXT"),
           # contract 1.56: the sender's place and its overwrite choice, sent as `taken` is.
           # `updated`: the copy was a duplicate the overwrite changed, so its undo restores
           # the replaced date and place and never deletes the item.
           ("ingest_spool", "place", "TEXT"), ("ingest_spool", "overwrite", "TEXT"),
           ("ingest_spool", "overwrite_manual", "TEXT"), ("receipts", "updated", "INTEGER NOT NULL DEFAULT 0"),
           # Keep overwrite intent after spool cleanup: delivering the same bytes without
           # that operation must not clear its failure from Attention (refs #539).
           ("receipts", "file_op", "TEXT")]
CONTRACT = "2.34"     # the version HMC's client API speaks, `GET /_hmc/api/apps` `contract`
LIVE = ("pending", "delivered", "duplicate")
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def init(con) -> None:
    for stmt in SCHEMA:
        con.execute(stmt)
    migrate_states = 'state' not in {r[1] for r in con.execute('PRAGMA table_info(rulesets)')}
    for table, col, typ in COLUMNS:
        if col not in {r[1] for r in con.execute(f"PRAGMA table_info({table})")}:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    # One person's index is grouped by content: 20k photos must not be a scan per row.
    con.execute("CREATE INDEX IF NOT EXISTS receipts_handle_sha ON receipts(handle, sha256)")
    con.execute("CREATE INDEX IF NOT EXISTS receipts_handle_source ON receipts(handle, source)")
    con.execute("CREATE INDEX IF NOT EXISTS receipts_rule ON receipts(rule_id, measurement_id, id)")
    con.execute("CREATE INDEX IF NOT EXISTS receipts_job ON receipts(job_id, id)")
    # attention_items asks for these few on every page's bar (HMC#733)
    con.execute("CREATE INDEX IF NOT EXISTS receipts_failed ON receipts(handle) WHERE result IN ('failed','refused')")
    # Contract 1.68 (#544): a compatible copy linked to the failure it recovers. HMC's own record,
    # so the copy never takes the original's sha256, source or place in the upload index.
    con.execute("""CREATE TABLE IF NOT EXISTS receipt_recoveries (
        original INTEGER NOT NULL, copy INTEGER NOT NULL UNIQUE, handle TEXT NOT NULL,
        at INTEGER NOT NULL, PRIMARY KEY (original, copy))""")
    con.execute("CREATE INDEX IF NOT EXISTS receipt_recoveries_handle ON receipt_recoveries(handle)")
    con.execute("""CREATE TABLE IF NOT EXISTS rule_corrections (
        receipt INTEGER PRIMARY KEY, rule_id TEXT NOT NULL, measurement_id TEXT,
        sha256 TEXT, source_uri TEXT, target_uri TEXT, actor TEXT NOT NULL, at INTEGER NOT NULL,
        undo_error TEXT)""")
    if 'target_uri' not in {r[1] for r in con.execute('PRAGMA table_info(rule_corrections)')}:
        con.execute('ALTER TABLE rule_corrections ADD COLUMN target_uri TEXT')
    # The hand-labelled sample (measure.LABEL_SAMPLE): drawn by each measurement, answered on
    # the rule's Label page. Labels outlive a new draw; only those still in it count.
    con.execute("""CREATE TABLE IF NOT EXISTS rule_label_sample (
        rule_id TEXT NOT NULL, uri TEXT NOT NULL, sha256 TEXT, label TEXT, pos INTEGER NOT NULL,
        PRIMARY KEY(rule_id, uri))""")
    con.execute("""CREATE TABLE IF NOT EXISTS rule_labels (
        rule_id TEXT NOT NULL, uri TEXT NOT NULL, belongs INTEGER NOT NULL, actor TEXT NOT NULL,
        at INTEGER NOT NULL, PRIMARY KEY(rule_id, uri))""")
    if migrate_states:
        for row in con.execute('SELECT * FROM rulesets').fetchall():
            rs = dict(row)
            rs['readiness'] = json.loads(rs['readiness']) if rs['readiness'] else None
            state = 'Stopped' if not rs['enabled'] else 'Live' if ready(rs) else 'Trying'
            con.execute('UPDATE rulesets SET state=? WHERE id=?', (state, rs['id']))


def spool_dir():
    d = config.DATA / "spool"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def use_disk_for_temp() -> str:
    """tempfile's directory -> `<spool>/tmp` on the data disk, emptied (HMC#259).

    The pod's /tmp is a memory-backed emptyDir, and Starlette rolls each multipart part over
    to tempfile's directory past 1 MB: every upload in flight sat inside HMC's 256 MiB, which
    is how 1.80.2's 1 MB streaming still ended in OOM kills (shmem 157 MB at the 20:49:57 kill
    on 2026-10-21, which also orphaned an update op). Emptied at start because a killed process
    leaves its temporary files behind."""
    import shutil
    import tempfile
    d = spool_dir() / "tmp"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(mode=0o700)
    tempfile.tempdir = str(d)
    return str(d)


# --- diag: client reports kept one day (HMC#265) ------------------------------
# A built-in ingest target with no app behind it: a client names it explicitly (never `auto`,
# never in a send table), HMC keeps the file in DATA/diag for a day, admins read it. Not in the
# restic schedule (it takes backups/ and keys/ only) and not indexed: a report carries the
# phone's file names and addresses and is for short-term diagnosis only.
DIAG = "diag"
DIAG_KEEP = 86400
DIAG_NAME = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9._-]{1,40}$")


def diag_dir():
    d = config.DATA / "diag"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def send_diag(con, handle: str, sid: str) -> list[int]:
    """Copy the spooled file into DATA/diag as `<UTC time>-<handle>-<4 hex>.<ext>` and answer one
    `delivered` receipt, as any target would. The name says who and when without opening it."""
    import shutil
    sp = _spooled(con, sid)
    ext = re.sub(r"[^A-Za-z0-9]", "", Path(sp["filename"]).suffix)[:8]
    who = re.sub(r"[^A-Za-z0-9._-]", "_", handle)[:16]
    name = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{who}-{secrets.token_hex(2)}" + (f".{ext}" if ext else "")
    target = diag_dir() / name
    shutil.copyfile(spool_dir() / sid, target)
    target.chmod(0o600)
    cur = con.execute(
        "INSERT INTO receipts(at, handle, sha256, filename, app, uri, label, via, result, detail) "
        "VALUES (?,?,?,?,?,?,?, 'upload', 'delivered', '')",
        (int(time.time()), handle, sp["sha256"], sp["filename"], DIAG, f"hm://{DIAG}/report/{name}",
         "Diagnostic report"))
    finish_spool(con, sid)
    return [cur.lastrowid]


def diag_files() -> list[dict]:
    """Newest first: name, size, mtime."""
    out = [{"name": p.name, "size": p.stat().st_size, "at": int(p.stat().st_mtime)}
           for p in diag_dir().iterdir() if p.is_file() and DIAG_NAME.match(p.name)]
    return sorted(out, key=lambda f: f["name"], reverse=True)


def diag_path(name: str):
    """The file for a listed name, or None: nothing outside DATA/diag is reachable by name."""
    if not DIAG_NAME.match(name or ""):
        return None
    p = diag_dir() / name
    return p if p.is_file() else None


def diag_prune(now: float | None = None) -> int:
    cut = (time.time() if now is None else now) - DIAG_KEEP
    old = [p for p in diag_dir().iterdir() if p.is_file() and p.stat().st_mtime < cut]
    for p in old:
        p.unlink(missing_ok=True)
    return len(old)


# --- what an app declares ----------------------------------------------------

def contract(row) -> dict:
    try:
        doc = json.loads(row["contract"] or "{}")
    except ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


def route(row, key: str) -> str | None:
    """The upstream URL of a routing route the app declares (contract 1.8), else None."""
    doc = contract(row)
    rel = (doc.get("ingest") or {}).get("url") if key == "ingest" else doc.get(key)
    if not isinstance(rel, str) or not rel:
        return None
    return row["upstream"] + rel.lstrip("/")


def apps_with(con, key: str) -> list:
    return [r for r in registry.enrolled(con) if route(r, key)]


def reachable_with(con, key: str, handle: str) -> list:
    """Enrolled apps declaring `key` that this person has a grant in."""
    return [r for r in apps_with(con, key) if reachable(con, r, handle)]


def person_target(con, name: str, handle: str, source: str | None = None, rows: list | None = None):
    """The instance of `name`'s product a person's item goes to (HMC#670 phase 3): one they reach,
    that takes uploads, and is not the item's own app unless the rule names it (a label rule copies
    into its source). None when there is none."""
    able = [r for r in (rows if rows is not None else apps_with(con, "ingest")) if r["app"] != source or name == source]
    return instances.resolve(con, name, handle, able)


def accepts(row, mime: str) -> bool:
    for a in (contract(row).get("ingest") or {}).get("accepts", []):
        if a == mime or (a.endswith("/*") and mime.startswith(a[:-1])):
            return True
    return False


def reachable(con, row, handle: str) -> bool:
    """The person has a grant in the app: HMC never calls an app as someone it shows nothing to."""
    return access.level(con, row["app"], handle) != "off"


# --- HTTP ----------------------------------------------------------------------

def _bounded_read(response, cap, deadline):
    """Bound classify replies by bytes and wall time, including a slow body."""
    chunks, size = [], 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Response deadline exceeded')
        # urllib exposes HTTPResponse here, or HTTPError wrapping that response.
        stream = response.fp
        if not hasattr(stream, 'raw') and hasattr(stream, 'fp'):
            stream = stream.fp
        if stream is None:
            return b''.join(chunks)
        sock = getattr(getattr(stream, 'raw', None), '_sock', None)
        if sock is None:
            raise OSError('Cannot enforce the response deadline')
        sock.settimeout(remaining)
        block = response.read1(min(65536, cap + 1 - size))
        if not block:
            return b''.join(chunks)
        size += len(block)
        if size > cap:
            raise OSError('Response exceeds the service limit')
        chunks.append(block)


def _call(method: str, url: str, token: str, body=None, ctype: str | None = None,
          timeout: float = 30, length: int | None = None, max_reply: int | None = None,
          headers: dict | None = None) -> tuple[int, dict | None]:
    """`body` is bytes, or an iterable of bytes with its `length` (a streamed upload); `headers`
    are added (a person's Accept-Language for their widgets)."""
    headers = {"Accept": "application/json", **(headers or {}), "Authorization": f"Bearer {token}"}
    if ctype:
        headers["Content-Type"] = ctype
    if length is not None:
        headers["Content-Length"] = str(length)
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    deadline = time.monotonic() + timeout
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read() if max_reply is None else _bounded_read(r, max_reply, deadline)
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        try:
            raw = e.read() if max_reply is None else _bounded_read(e, max_reply, deadline)
            return e.code, json.loads(raw or b"null")
        except (ValueError, OSError):
            return e.code, None
    except (urllib.error.URLError, OSError, ValueError) as e:
        return 0, {"error": str(e)}


def multipart(fields: dict, filename: str, mime: str, data: bytes) -> tuple[bytes, str]:
    b = secrets.token_hex(16)
    safe = filename.replace('"', "").replace("\r", "").replace("\n", "") or "upload"
    out = [f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{safe}"\r\n'
           f"Content-Type: {mime}\r\n\r\n".encode() + data + b"\r\n"]
    for k, v in fields.items():
        if v is not None:
            out.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    out.append(f"--{b}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={b}"


CHUNK = 1024 * 1024
# EXIF is an APP1 segment at the start of a JPEG and at most 64 KB: the camera rule reads this
# much of a file, never the whole of it.
HEAD = 128 * 1024


def multipart_file(fields: dict, filename: str, mime: str, path) -> tuple[object, int, str]:
    """multipart() for a file on disk: (chunks, length, content type), read 1 MB at a time.
    HMC's container has 256 MB; a phone sending three videos at once held each one four
    times over (read, re-read, joined, sent) and the kernel killed HMC (2026-10-21)."""
    b = secrets.token_hex(16)
    safe = filename.replace('"', "").replace("\r", "").replace("\n", "") or "upload"
    head = (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{safe}"\r\n'
            f"Content-Type: {mime}\r\n\r\n").encode()
    tail = [b"\r\n"]
    for k, v in fields.items():
        if v is not None:
            tail.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    tail.append(f"--{b}--\r\n".encode())
    tail = b"".join(tail)
    size = path.stat().st_size

    def chunks():
        yield head
        with open(path, "rb") as f:
            while block := f.read(CHUNK):
                yield block
        yield tail
    return chunks(), len(head) + size + len(tail), f"multipart/form-data; boundary={b}"


def head_of(path) -> bytes:
    with open(path, "rb") as f:
        return f.read(HEAD)


# --- rules: preselected targets ----------------------------------------------------

def exif_camera(data: bytes) -> str:
    """'Make Model' from a JPEG's EXIF, '' when there is none. Enough for a workflow rule;
    no imaging library for two strings."""
    if data[:2] != b"\xff\xd8":
        return ""
    i = 2
    while i + 4 <= len(data) and data[i] == 0xFF:
        marker, size = data[i + 1], struct.unpack(">H", data[i + 2:i + 4])[0]
        if marker == 0xE1 and data[i + 4:i + 10] == b"Exif\0\0":
            t = data[i + 10:i + 2 + size]
            try:
                end = "<" if t[:2] == b"II" else ">"
                off = struct.unpack(end + "I", t[4:8])[0]
                n = struct.unpack(end + "H", t[off:off + 2])[0]
                got = {}
                for k in range(n):
                    e = t[off + 2 + 12 * k: off + 14 + 12 * k]
                    tag, typ, cnt = struct.unpack(end + "HHI", e[:8])
                    if tag in (0x010F, 0x0110) and typ == 2:
                        v = e[8:12] if cnt <= 4 else t[struct.unpack(end + "I", e[8:12])[0]:][:cnt]
                        got[tag] = v.split(b"\0")[0].decode(errors="replace").strip()
                return " ".join(x for x in (got.get(0x010F), got.get(0x0110)) if x)
            except (struct.error, IndexError):
                return ""
        if marker == 0xDA:
            break
        i += 2 + size
    return ""


def workflows(con) -> list[dict]:
    out = []
    for r in con.execute("SELECT * FROM workflows ORDER BY pos, id"):
        d = dict(r)
        d["targets"] = json.loads(d["targets"] or "[]")
        out.append(d)
    return out


def save_workflows(con, actor: str, items) -> str | None:
    """Replace the ordered list, all-or-nothing. An invalid filename pattern is refused here,
    not skipped at match time, so a rule never silently stops matching."""
    if not isinstance(items, list):
        return "expected a list of workflows"
    rows = []
    for i, w in enumerate(items):
        if not isinstance(w, dict) or not isinstance(w.get("targets"), list) or not w["targets"]:
            return f"workflow {i + 1}: needs targets"
        if w.get("filename"):
            try:
                re.compile(w["filename"])
            except re.error as e:
                return f"workflow {i + 1}: filename pattern: {e}"
        ts = [{"app": t["app"], **({"hint": t["hint"]} if t.get("hint") else {})}
              for t in w["targets"] if isinstance(t, dict) and registry.get(con, str(t.get("app") or ""))]
        if len(ts) != len(w["targets"]):
            return f"workflow {i + 1}: a target is not an installed app"
        rows.append((i, str(w.get("label") or f"Rule {i + 1}"), str(w.get("mime") or ""),
                     str(w.get("filename") or ""), str(w.get("camera") or ""), str(w.get("sender") or ""),
                     json.dumps(ts), 1 if w.get("enabled", True) else 0))
    con.execute("BEGIN")
    try:
        con.execute("DELETE FROM workflows")
        con.executemany("INSERT INTO workflows(pos, label, mime, filename, camera, sender, targets, enabled) "
                        "VALUES (?,?,?,?,?,?,?,?)", rows)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    db.audit(con, actor, "workflows.save", "routing", f"{len(rows)} rules")
    return None


def preselect(con, handle: str, filename: str, mime: str, data: bytes, sender: str | None = None) -> list[dict]:
    """[{app, hint}] the upload page ticks: every enabled workflow whose set fields all match,
    restricted to apps that accept the MIME type and that the person can reach. The person
    confirms; nothing is sent from here (docs/architecture.md: every MVP flow is sent explicitly)."""
    camera = None
    picked: dict[str, dict] = {}
    for w in workflows(con):
        if not w["enabled"]:
            continue
        if w["mime"] and not fnmatch.fnmatch(mime, w["mime"]):
            continue
        if w["filename"]:
            try:
                if not re.search(w["filename"], filename, re.I):
                    continue
            except re.error:
                continue
        if w["sender"] and w["sender"] != (sender or ""):
            continue
        if w["camera"]:
            camera = exif_camera(data) if camera is None else camera
            if w["camera"].lower() not in camera.lower():
                continue
        for t in w["targets"]:
            picked.setdefault(t["app"], {"app": t["app"], "hint": t.get("hint")})
    out = []
    for app, t in picked.items():
        row = person_target(con, app, handle, rows=[r for r in apps_with(con, "ingest")
                                                    if accepts(r, mime) and not into_only(r)])
        if row and all(o["app"] != row["app"] for o in out):
            out.append({**t, "app": row["app"]})
    return out


def auto_picks(con, handle: str, filename: str, mime: str, data: bytes) -> list[dict]:
    """`targets: "auto"` (hmkit#196, contract 1.9): the preselection, else the default target,
    else the first app that takes the type. Empty only when no reachable app accepts it.
    Reason: silent routing from the phone, one background request per file, and no routing
    rule on the client (everything goes to HMfoto by default)."""
    pre = preselect(con, handle, filename, mime, data)
    if pre:
        return pre
    # contract 1.31: an `into_only` app takes a file only into one of its items, and `auto` names none
    able = [t for t in targets(con, handle, mime) if not t.get("into_only")]
    default = settings.get("routing.default_app", con)
    # HMC#670: the default names a product; the person's own instance of it is the pick
    mine = instances.resolve(con, default, handle, [registry.get(con, t["app"]) for t in able]) if default else None
    pick = next((t for t in able if mine and t["app"] == mine["app"]), able[0] if able else None)
    return [{"app": pick["app"], "hint": None}] if pick else []


# What a client may rely on in a receipt (contract 1.9 §4); the ledger's other columns are HMC's.
RECEIPT_FIELDS = ("id", "parent", "at", "sha256", "filename", "app", "hint", "uri", "label", "via",
                  "result", "detail", "source", "bytes", "recovers")


def receipt_view(row) -> dict:
    """`recovers` (1.68) comes from `receipts()`; a receipt just made recovers nothing yet."""
    return {k: row[k] if k != "recovers" or k in row.keys() else None for k in RECEIPT_FIELDS}


def targets(con, handle: str, mime: str) -> list[dict]:
    """Every app this person could send this type to, for the checkboxes. `max_bytes` is
    the app's declared ceiling (None: it declares none), so a client can tell before sending.
    `into` (contract 1.26) lists the kinds the app files an upload into, only where declared;
    `into_only` (1.31) marks an app that takes an upload only with one."""
    out = []
    for r in apps_with(con, "ingest"):
        if not (accepts(r, mime) and reachable(con, r, handle)):
            continue
        ing = contract(r).get("ingest") or {}
        t = {"app": r["app"], "label": r["label"] or r["name"], "hints": ing.get("hints", []),
             "max_bytes": app_max_bytes(r)}
        if into_kinds(r):
            t["into"] = into_kinds(r)
        if into_only(r):
            t["into_only"] = True
        out.append(t)
    return out


def scans(con, handle: str) -> dict[str, dict]:
    """{app: {label, hint?}}: contract 1.64 `ingest.scan` of every app this person may send a PDF
    to, for `GET apps`. The phone offers these on its Scan quick action and sends one PDF of the
    pages (hmkit#504); an `into_only` app or a malformed declaration is left out, never guessed."""
    out = {}
    for t in targets(con, handle, "application/pdf"):
        if t.get("into_only"):
            continue
        sc = (contract(registry.get(con, t["app"])).get("ingest") or {}).get("scan")
        if not isinstance(sc, dict) or not isinstance(sc.get("label"), str) or not sc["label"].strip():
            continue
        out[t["app"]] = {"label": sc["label"][:40]}
        if isinstance(sc.get("hint"), str) and sc["hint"] in t["hints"]:
            out[t["app"]]["hint"] = sc["hint"]
    return out


def into_kinds(row) -> list[str]:
    v = (contract(row).get("ingest") or {}).get("into")
    return [k for k in v if isinstance(k, str)] if isinstance(v, list) else []


def into_only(row) -> bool:
    """contract 1.31: `ingest.into_only: true`, valid only beside a non-empty `into`. Such an app is
    never preselected, defaulted to or auto-routed to; a target naming it needs an `into`.
    Reason: hmtree answers 400 to a photo with no person, and `auto` fell to it as the first app
    that accepts images."""
    return (contract(row).get("ingest") or {}).get("into_only") is True and bool(into_kinds(row))


INTO = re.compile(r"hm://([a-z0-9-]+)/([a-z0-9_-]+)/(\S+)")


def into_ok(app: str, into: str | None, kinds: list[str]) -> bool:
    """contract 1.26 §4: absent, or the target app's own uri of a kind it declares. Whether the
    item exists and is the person's is the app's to say (its 404 is a refused receipt)."""
    if into is None:
        return True
    m = INTO.fullmatch(into) if isinstance(into, str) else None
    return bool(m) and m[1] == app and m[2] in kinds


def app_max_bytes(row) -> int | None:
    """The largest file an app's contract says its ingest takes."""
    v = (contract(row).get("ingest") or {}).get("max_bytes")
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def _mb(n: int) -> str:
    return f"{n / 1048576:.{0 if n >= 10 << 20 else 1}f} MB"


# --- ingest: spool, deliver, retry ---------------------------------------------

def max_bytes() -> int:
    return int(settings.get("routing.max_mb")) * 1024 * 1024


def spool(con, handle: str, filename: str, mime: str, data: bytes, sender: str | None = None) -> dict:
    return spool_file(con, handle, filename, mime, io.BytesIO(data), sender)


def spool_file(con, handle: str, filename: str, mime: str, src, sender: str | None = None,
               limit: int | None = None) -> dict | None:
    """Copy a file object into the spool 1 MB at a time, hashing as it goes. None, and nothing
    kept, when it passes `limit` bytes."""
    sid = secrets.token_hex(12)
    path = spool_dir() / sid
    digest, size = hashlib.sha256(), 0
    with open(path, "wb") as out:
        path.chmod(0o600)
        while block := src.read(CHUNK):
            size += len(block)
            if limit is not None and size > limit:
                out.close()
                path.unlink()
                return None
            digest.update(block)
            out.write(block)
    row = {"id": sid, "handle": handle, "sha256": digest.hexdigest(),
           "filename": filename or "upload", "mime": mime or "application/octet-stream",
           "size": size, "sender": sender, "created": int(time.time())}
    con.execute("INSERT INTO ingest_spool(id, handle, sha256, filename, mime, size, sender, created) "
                "VALUES (:id,:handle,:sha256,:filename,:mime,:size,:sender,:created)", row)
    return row


def _spooled(con, sid: str):
    return con.execute("SELECT * FROM ingest_spool WHERE id=?", (sid,)).fetchone()


def send(con, issue: Issue, handle: str, sid: str, picks: list[dict], via: str = "upload",
         parent: int | None = None, job_id: str | None = None) -> list[int]:
    """One receipt per target, each tried at once; auto-routing follows a new delivery to an
    app that declares classify. Returns the receipt ids."""
    sp = _spooled(con, sid)
    # Date/place affect an existing file only with overwrite enabled. Absent and explicit
    # false flags mean the same ordinary delivery, including on legacy receipts (NULL).
    file_op = json.dumps({"taken": sp["taken"], "place": sp["place"],
                          "overwrite_manual": sp["overwrite_manual"] == "1"}, sort_keys=True) \
        if sp["overwrite"] == "1" else "{}"
    if parent is not None:
        parent_row = con.execute('SELECT job_id FROM receipts WHERE id=?', (parent,)).fetchone()
        job_id = parent_row['job_id'] if parent_row else None
    ids = []
    # Every receipt exists before the first attempt: an auto-route inside an attempt sends from
    # the same spool, and the spool goes only when no receipt on it is pending.
    for t in picks:
        cur = con.execute(
            "INSERT INTO receipts(parent, at, handle, sha256, filename, app, hint, via, result, spool, source, "
            "bytes, changed, into_uri, file_op) VALUES (?,?,?,?,?,?,?,?, 'pending', ?,?,?,?,?,?)",
            (parent, int(time.time()), handle, sp["sha256"], sp["filename"], t["app"], t.get("hint"), via, sid,
             sp["source"], sp["size"], int(time.time()), t.get("into"), file_op))
        ids.append(cur.lastrowid)
        if job_id:
            con.execute('UPDATE receipts SET job_id=? WHERE id=?', (job_id, cur.lastrowid))
        if via == 'auto':
            con.execute('UPDATE receipts SET rule_id=?, measurement_id=? WHERE id=?',
                        (t.get('rule_id'), t.get('measurement_id'), cur.lastrowid))
    for rid in ids:
        attempt(con, issue, rid)
    finish_spool(con, sid)
    return ids


def attempt(con, issue: Issue, rid: int, now: float | None = None, allow_auto: bool = True) -> str:
    now = time.time() if now is None else now
    r = con.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    if not _auto_allowed(con, r):
        return _result(con, rid, 'refused', 'Rule stopped, corrected or its measurement changed')
    sp = _spooled(con, r["spool"]) if r["spool"] else None
    row = registry.get(con, r["app"])
    url = route(row, "ingest") if row and row["state"] == "enrolled" else None
    if sp is None or url is None:
        return _result(con, rid, "failed", "the file or the app is gone")
    # HMC#259: the app's declared ceiling is checked here, in words, rather than learned from
    # its 413 after the whole file crossed the LAN, which reached the phone as a bare "HTTP 413".
    cap = app_max_bytes(row)
    if cap is not None and sp["size"] > cap:
        return _result(con, rid, "refused", f"{_mb(sp['size'])} is over {row['label'] or row['name']}'s "
                                            f"limit of {_mb(cap)}")
    path = spool_dir() / sp["id"]
    body, length, ctype = multipart_file({"hint": r["hint"], "sha256": sp["sha256"], "filename": sp["filename"],
                                          "into": r["into_uri"], "taken": sp["taken"], "place": sp["place"],
                                          "overwrite": sp["overwrite"], "overwrite_manual": sp["overwrite_manual"]},
                                         sp["filename"], sp["mime"], path)
    st, b = _call("POST", url, issue(r["handle"]), body, ctype, timeout=30 if r['job_id'] else 60,
                  length=length, **({'max_reply':1024*1024} if r['job_id'] else {}))
    if st in (200, 201) and isinstance(b, dict) and isinstance(b.get("from"), dict):
        f = b["from"]
        # A duplicate its hint labelled changed the item (1.48): delivered, so Wrong and Undo
        # reverse it. A plain duplicate is never touched.
        labelled = st == 200 and b.get("labelled") is True and bool(r["hint"])
        # The same for a duplicate whose date or place an overwrite replaced (1.56).
        updated = st == 200 and b.get("updated") is True
        con.execute("UPDATE receipts SET uri=?, label=?, labelled=?, updated=?, attempts=attempts+1, next_try=NULL "
                    "WHERE id=?", (f.get("uri"), f.get("label"), int(labelled), int(updated), rid))
        dup = (st == 200 or b.get("duplicate") is True) and not labelled and not updated
        why = [f"labelled {r['hint']}"] if labelled else []
        _result(con, rid, "duplicate" if dup else "delivered", ", ".join(why + ["updated"] * updated))
        if not dup and not _auto_allowed(con, r):
            # A stop/correction may arrive while the app is receiving bytes.
            # Compensate only for a new attributable copy, never a duplicate.
            st, reason = undo(con, issue, r['handle'], rid)
            if st != 200:
                con.execute('UPDATE receipts SET detail=? WHERE id=?', ('Paused rule copy could not be undone: ' + reason, rid))
            return 'undone' if st == 200 else 'delivered'
        if allow_auto and not dup and not labelled and not updated and r["via"] != "auto" and (not r['job_id'] or con.execute(
                "SELECT 1 FROM jobs WHERE id=? AND state='running' AND cancel_requested=0", (r['job_id'],)).fetchone()):
            auto_route(con, issue, rid)
        return "duplicate" if dup else "delivered"
    # A 404 to an upload naming its item is the app saying the item is not the person's (1.26):
    # final, never retried into a filing somewhere else.
    if st in (400, 403, 413, 415) or (st == 404 and r["into_uri"]):
        err = (b or {}).get("error") if isinstance(b, dict) else None
        return _result(con, rid, "refused", f"HTTP {st}" + (f": {err}" if err else ""))
    if r['job_id']:
        con.execute("UPDATE receipts SET attempts=attempts+1, next_try=NULL, detail='Check delivery outcome unknown; retry cleanup.' WHERE id=?", (rid,))
        return 'pending'
    n = r["attempts"] + 1
    if n >= MAX_ATTEMPTS:
        con.execute("UPDATE receipts SET attempts=?, next_try=NULL WHERE id=?", (n, rid))
        return _result(con, rid, "failed", f"HTTP {st} after {n} attempts")
    con.execute("UPDATE receipts SET attempts=?, next_try=?, detail=? WHERE id=?",
                (n, int(now + BACKOFF * 4 ** (n - 1)), f"HTTP {st}, retrying", rid))
    return "pending"


def _result(con, rid: int, result: str, detail: str) -> str:
    con.execute("UPDATE receipts SET result=?, detail=?, changed=? WHERE id=?", (result, detail, int(time.time()), rid))
    return result


def finish_spool(con, sid: str) -> None:
    """The bytes go once every receipt on them has answered (docs/architecture.md: never kept)."""
    if con.execute("SELECT 1 FROM receipts WHERE spool=? AND result='pending'", (sid,)).fetchone():
        return
    con.execute("UPDATE receipts SET spool=NULL WHERE spool=?", (sid,))
    con.execute("DELETE FROM ingest_spool WHERE id=?", (sid,))
    (spool_dir() / sid).unlink(missing_ok=True)


# A receipt `send` wrote but never attempted: HMC stopped between the insert and the first
# attempt (an update restarts it mid-upload). It has attempts 0 and no next_try, so the sweep
# below never chose it and its spool stayed forever: 52 hmfoto uploads sat pending from
# 2026-10-15 to 2026-12-01. Picked up once it is older than any attempt still running.
ORPHAN_AFTER = 600


def retry_due(con, issue: Issue, now: float | None = None) -> int:
    now = time.time() if now is None else now
    due = con.execute("SELECT id, spool FROM receipts WHERE result='pending' AND ("
                      "(next_try IS NOT NULL AND next_try<=?) OR "
                      "(next_try IS NULL AND attempts=0 AND job_id IS NULL AND at<=?))",
                      (int(now), int(now - ORPHAN_AFTER))).fetchall()
    for r in due:
        attempt(con, issue, r["id"], now)
        if r["spool"]:
            finish_spool(con, r["spool"])
    return len(due)


# --- auto-route: rulesets, readiness -------------------------------------------

def rulesets(con, source: str | None = None) -> list[dict]:
    q, a = "SELECT * FROM rulesets", ()
    if source:
        q, a = q + " WHERE source=?", (source,)
    out = []
    for r in con.execute(q + " ORDER BY id", a):
        d = dict(r)
        d["prompts"], d["examples"] = json.loads(d["prompts"]), json.loads(d["examples"])
        d["readiness"] = json.loads(d["readiness"]) if d["readiness"] else None
        d["ready"] = ready(d)
        out.append(d)
    return out


def route_text(rs: dict) -> str:
    """`<source> → <destination>`, and `· <hint>` when the rule names one (1.48)."""
    return f"{rs['source']} → {rs['target']}" + (f" · {rs['hint']}" if rs.get("hint") else "")


def is_kind_rule(rs: dict) -> bool:
    """A rule the source app set by linking one of its kinds to an app (contract 2.4): copied by the
    kind the source gave the item, never scored, measured or sampled."""
    return bool(rs.get("kind"))


def is_label_rule(rs: dict) -> bool:
    """A rule whose destination is its own source (HMC#439): it labels, it never copies."""
    return rs.get("source") == rs.get("target") and not is_kind_rule(rs)


def wording(rs: dict) -> dict:
    """The words a rule's controls use. A label rule says labelling, since nothing is copied."""
    if is_label_rule(rs):
        return {"start": "Start labelling", "would": "Would label", "doing": "labelling",
                "goes": f"Would be labelled {rs.get('hint') or ''}".rstrip(),
                "yes": (rs.get("hint") or "Yes").capitalize(), "no": f"Not {rs.get('hint') or 'it'}",
                "ask": f"Is this {rs['source']} item {rs.get('hint') or 'it'}?"}
    return {"start": "Start copying", "would": "Would copy", "doing": "copying",
            "goes": f"Would go to {rs['target']}", "yes": f"Belongs in {rs['target']}", "no": "Does not",
            "ask": f"Does this {rs['source']} item belong in {rs['target']}?"}


def ready(rs: dict) -> bool:
    """Every estimate >= 0.95 precision, at least two of them, measured at the threshold in use,
    and not cleared by a model change. A missing record is not ready (HMC never infers it).
    A kind rule has nothing to measure: the source's own kind is the basis, so it is always ready."""
    if is_kind_rule(rs):
        return True
    m = rs.get("readiness")
    if not isinstance(m, dict) or m.get("stale") or rs.get("threshold") is None:
        return False
    if "revision" in m and m["revision"] != rs.get("revision"):
        return False
    est = m.get("estimates") or []
    return (isinstance(est, list) and len(est) >= READY_ESTIMATES and _finite(rs['threshold'])
            and m.get("threshold") == rs["threshold"]
            and all(isinstance(e, dict) and _finite(e.get("precision"))
                    and READY_PRECISION <= e["precision"] <= 1 for e in est))


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _auto_allowed(con, receipt):
    if not receipt['rule_id']:
        return True
    rs = get_ruleset(con, receipt['rule_id'])
    # HMC#670: the copy went to the person's instance of the rule's target product
    if not rs or rs['state'] != 'Live' or not rs['ready'] \
            or instances.product_of(con, rs['target']) != instances.product_of(con, receipt['app']):
        return False
    # A kind rule carries no measurement id (nothing was measured), only the rule's own state.
    if not is_kind_rule(rs) and (rs['readiness'] or {}).get('job_id') != receipt['measurement_id']:
        return False
    parent = con.execute('SELECT uri FROM receipts WHERE id=?', (receipt['parent'],)).fetchone()
    return not con.execute('SELECT 1 FROM rule_corrections WHERE rule_id=? AND (sha256=? OR source_uri=?)',
                           (receipt['rule_id'], receipt['sha256'], parent[0] if parent else None)).fetchone()


@contextmanager
def atomic(con):
    own = not con.in_transaction
    if own:
        con.execute('BEGIN IMMEDIATE')
    try:
        yield
        if own:
            con.commit()
    except Exception:
        if own:
            con.rollback()
        raise


def serialized(fn):
    @functools.wraps(fn)
    def wrapped(con, *args, **kwargs):
        with atomic(con):
            return fn(con, *args, **kwargs)
    return wrapped


def readiness_progress(rs: dict) -> str:
    """Progress toward the existing copy gate, never a predicted success rate."""
    if is_kind_rule(rs):
        return "Not needed"
    m = rs.get("readiness")
    if not m:
        return "Not measured"
    if (m.get("stale") or rs.get("threshold") is None or m.get("threshold") != rs["threshold"]
            or ('revision' in m and m['revision'] != rs.get('revision'))):
        return "Check again"
    if ready(rs):
        return "100%"
    estimates = m.get("estimates") or []
    if not isinstance(estimates, list):
        return '0%'
    precision = min((e.get("precision") if _finite(e.get('precision')) else 0
                     for e in estimates if isinstance(e, dict)), default=0)
    progress = min(1, len(estimates) / READY_ESTIMATES, max(0, min(1, precision)) / READY_PRECISION)
    return f"{min(99, math.floor(100 * progress))}%"


def ruleset_preview(con, rs: dict) -> list[dict]:
    """Only structured scores; the ledger prevents showing an item already in the target.

    A receipt id ties a score to its actual source/person even when two people have the same
    URI. Old human-readable audit rows deliberately contribute no preview.
    """
    return [dict(r) for r in con.execute("""
        WITH scored AS (
            SELECT id, ts, target,
                   CASE WHEN json_valid(detail) THEN detail ELSE '{}' END AS data
            FROM audit WHERE action='route.scored'
        ), matches AS (
            SELECT r.uri, r.label, r.filename, a.ts AS at, a.id AS audit_id,
                   row_number() OVER (PARTITION BY r.uri ORDER BY a.id DESC) AS position
            FROM scored a JOIN receipts r ON r.id=json_extract(a.data, '$.receipt')
            WHERE json_extract(a.data, '$.rule')=? AND r.app=? AND r.uri=a.target
              AND json_type(a.data, '$.copied')='false'
              AND json_type(a.data, '$.score') IN ('integer', 'real')
              AND json_type(a.data, '$.threshold') IN ('integer', 'real')
              AND json_extract(a.data, '$.score')>=json_extract(a.data, '$.threshold')
              AND NOT EXISTS (
                  SELECT 1 FROM receipts t WHERE t.app=? AND t.handle=r.handle
                    AND t.result IN ('pending', 'delivered', 'duplicate')
                    AND (t.parent=r.id OR (r.sha256 IS NOT NULL AND t.sha256=r.sha256))
              )
        ) SELECT uri, label, filename, at FROM matches WHERE position=1 ORDER BY audit_id DESC LIMIT 5
        """, (rs["id"], rs["source"], rs["target"]))]


def kind_preview(con, rs: dict) -> dict:
    """What a Trying kind rule would copy: the items its `route.kind` audit recorded, not already
    in the target, newest first. `count` is all of them, `items` the latest five."""
    rows = [dict(r) for r in con.execute("""
        WITH seen AS (
            SELECT id, ts, target,
                   CASE WHEN json_valid(detail) THEN detail ELSE '{}' END AS data
            FROM audit WHERE action='route.kind'
        ), matches AS (
            SELECT r.uri, r.label, r.filename, a.ts AS at, a.id AS audit_id,
                   row_number() OVER (PARTITION BY r.uri ORDER BY a.id DESC) AS position
            FROM seen a JOIN receipts r ON r.id=json_extract(a.data, '$.receipt')
            WHERE json_extract(a.data, '$.rule')=? AND json_extract(a.data, '$.would')=1 AND r.app=?
              AND NOT EXISTS (
                  SELECT 1 FROM receipts t WHERE t.app=? AND t.handle=r.handle
                    AND t.result IN ('pending', 'delivered', 'duplicate')
                    AND (t.parent=r.id OR (r.sha256 IS NOT NULL AND t.sha256=r.sha256))
              )
        ) SELECT uri, label, filename, at FROM matches WHERE position=1 ORDER BY audit_id DESC
        """, (rs["id"], rs["source"], rs["target"]))]
    return {"count": len(rows), "items": rows[:5]}


def rule_views(con) -> list[dict]:
    """The same rule cards on Routing and its Settings embedding. Kind rules come first (contract 2.4)."""
    from . import jobs
    out = []
    for r in sorted(rulesets(con), key=lambda r: not is_kind_rule(r)):
        if is_kind_rule(r):
            would = kind_preview(con, r) if r['state'] == 'Trying' else {'count': 0, 'items': []}
            out.append({**r, 'progress': readiness_progress(r), 'preview': would['items'], 'would': would['count'],
                        'job': None, 'backfill': jobs.latest(con, 'backfill', r['id']), 'copies': rule_copies(con, r['id']),
                        'labels': {'sample': 0, 'answered': 0}})
            continue
        m = r['readiness'] or {}
        current = not m.get('stale') and m.get('revision', r['revision']) == r['revision']
        preview = (m['preview'] if 'preview' in m else ruleset_preview(con, r)) if current else []
        sample = label_sample(con, r['id'])
        out.append({**r, 'progress': readiness_progress(r), 'preview': preview,
                    'job': jobs.latest(con, 'measure', r['id']),
                    'backfill': jobs.latest(con, 'backfill', r['id']), 'copies': rule_copies(con, r['id']),
                    'labels': {'sample': len(sample), 'answered': sum(s['belongs'] is not None for s in sample)}})
    return out


def get_ruleset(con, rid):
    return next((r for r in rulesets(con) if r["id"] == rid), None)


@serialized
def request_measure(con, actor, rid, reason="Measure again", automatic=False):
    from . import jobs
    rs = get_ruleset(con, rid)
    if not rs:
        return None
    if automatic and rs["state"] == "Stopped":
        return None
    if is_kind_rule(rs):
        # Nothing to measure: back to Trying (a pause, or a resume) and only Start copying goes on.
        return _kind_trying(con, actor, rs, reason)
    old = rs["readiness"] or {}
    old["stale"] = reason
    con.execute("UPDATE rulesets SET state='Trying', enabled=1, revision=revision+1, readiness=? WHERE id=?",
                (json.dumps(old), rid))
    revision = rs["revision"] + 1
    jid = jobs.enqueue(con, "measure", rid, actor, {"revision": revision})
    db.audit(con, actor, "ruleset.trying", rid, reason)
    db.audit(con, actor, "ruleset.stale", rid, reason)
    return jid


def _kind_trying(con, actor, rs, reason):
    con.execute("UPDATE rulesets SET state='Trying', enabled=1, revision=revision+1 WHERE id=?", (rs["id"],))
    db.audit(con, actor, "ruleset.trying", rs["id"], reason)
    return None


@serialized
def toggle_ruleset(con, actor: str, rid: str, enabled: bool) -> bool:
    """Legacy enable can enter Trying; only Start copying can enter Live."""
    from . import jobs
    rs = get_ruleset(con, rid)
    if not rs:
        return False
    if not enabled:
        con.execute("UPDATE rulesets SET state='Stopped', enabled=0, revision=revision+1 WHERE id=?", (rid,))
        for job in con.execute("SELECT id FROM jobs WHERE subject=? AND kind IN ('measure','backfill') AND state IN ('queued','running')", (rid,)).fetchall():
            jobs.cancel(con, actor, job[0])
    elif rs["state"] == "Stopped":
        request_measure(con, actor, rid, "Rule resumed for measurement")
    db.audit(con, actor, "ruleset.toggle", rid, json.dumps({"enabled": enabled}))
    return True


@serialized
def start_copying(con, actor, rid, revision, measurement_id):
    """An explicit, revision-checked decision. Never inferred from job completion."""
    from . import jobs
    rs = get_ruleset(con, rid)
    if not rs:
        return "No such rule."
    if is_kind_rule(rs):
        # One explicit decision and no measurement, sample or threshold (contract 2.4): the revision
        # check alone, so a click on a rule that changed since the page was drawn does nothing.
        if rs["state"] != "Trying" or rs["revision"] != revision:
            return "The rule changed. Refresh before continuing."
        con.execute("UPDATE rulesets SET state='Live', enabled=1 WHERE id=?", (rid,))
        db.audit(con, actor, "ruleset.live", rid, json.dumps({"revision": revision, "kind": rs["kind"]}))
        return None
    m = rs["readiness"] or {}
    if (rs["state"] != "Trying" or rs["revision"] != revision or not ready(rs)
            or m.get("revision") != revision or m.get("job_id") != measurement_id
            or not m.get("basis")):
        return "The rule or measurement changed. Measure again before starting."
    job = jobs.get(con, measurement_id)
    if (not job or job['kind'] != 'measure' or job['subject'] != rid
            or job['payload']['revision'] != revision or job["state"] not in ("succeeded", "failed")
            or job["cancel_requested"]):
        return "The measurement is not complete."
    if job["state"] == "failed" and not m.get("fallback"):
        return "The measurement failed."
    con.execute("UPDATE rulesets SET state='Live', enabled=1 WHERE id=?", (rid,))
    db.audit(con, actor, "ruleset.live", rid, json.dumps({"revision": revision, "measurement": measurement_id}))
    return None


@serialized
def request_backfill(con, actor, rid, revision):
    """Copy existing: a job that copies what the source already holds and the live rule would
    have copied (app/backfill.py). Only a Live copy rule with its measured basis; one at a time
    per rule, never a second run beside the first."""
    from . import jobs
    rs = get_ruleset(con, rid)
    if not rs:
        return "No such rule."
    if rs["revision"] != revision:
        return "The rule changed. Refresh before continuing."
    if is_label_rule(rs):
        return "A label rule labels as items arrive; there is nothing to copy."
    if rs["state"] != "Live" or (not is_kind_rule(rs) and (not rs["ready"] or not (rs["readiness"] or {}).get("basis"))):
        return "Copy existing needs a Live rule. Start copying first."
    if (jobs.latest(con, "backfill", rid) or {}).get("state") in jobs.ACTIVE:
        return "Copy existing is already running for this rule."
    jid = jobs.enqueue(con, "backfill", rid, actor, {"revision": revision})
    db.audit(con, actor, "ruleset.backfill", rid, json.dumps({"revision": revision, "job": jid}))
    return None


def request_again(con, actor, rid, results, pattern="", window=(None, None), sources=None):
    """Copy all again: Copy existing's job over the receipts a filtered list shows (backfill.again_ids)."""
    from . import backfill, jobs
    rs = get_ruleset(con, rid)
    if not rs:
        return "No such rule."
    if rs["state"] != "Live":
        return "Copy again needs a Live rule. Start copying first."
    if (jobs.latest(con, "backfill", rid) or {}).get("state") in jobs.ACTIVE:
        return "Copy existing is already running for this rule."
    ids = backfill.again_ids(con, rid, results, pattern, window, sources=sources)
    if not ids:
        return "Nothing here to copy again."
    jid = jobs.enqueue(con, "backfill", rid, actor, {"revision": rs["revision"], "receipts": ids})
    db.audit(con, actor, "ruleset.again", rid, json.dumps({"receipts": len(ids), "job": jid}))
    return None


def request_again_shown(con, actor, f: dict, results, pattern="", window=(None, None), sources=None) -> tuple[int, int, str]:
    """Activity's Copy all: every rule copy the filters match that can be sent again, one Copy existing
    job per rule that made them. (copies queued, rules queued, why the rest were not), each rule as
    request_again checks it."""
    from . import backfill, jobs
    picked = backfill.again_ids(con, None, results, pattern, window, app=f.get("app") or None,
                                via=f.get("via") or None, sources=sources, by_rule=True)
    if not picked:
        return 0, 0, "Nothing here to copy again."
    copies, rules, why = 0, 0, []
    for rid, ids in picked.items():
        rs = get_ruleset(con, rid)
        if not rs or rs["state"] != "Live":
            why.append(f"{rid}: not Live")
            continue
        if (jobs.latest(con, "backfill", rid) or {}).get("state") in jobs.ACTIVE:
            why.append(f"{rid}: Copy existing is already running")
            continue
        jid = jobs.enqueue(con, "backfill", rid, actor, {"revision": rs["revision"], "receipts": ids})
        db.audit(con, actor, "ruleset.again", rid, json.dumps({"receipts": len(ids), "job": jid, "from": "activity"}))
        copies, rules = copies + len(ids), rules + 1
    return copies, rules, "; ".join(why)


def undo_shown(con, issue, actor, rid, pattern="", window=(None, None), sources=None):
    """Undo all: the rule's delivered copies a filtered list shows, each through its target's resolve.
    The rule keeps running (Undo rule copies stops it)."""
    rows = receipts(con, None, None, "auto", 500, None, ["delivered"], pattern, rule=rid, window=window, sources=sources)
    undone = sum(undo(con, issue, actor, r["id"], admin=True)[0] == 200 for r in rows)
    db.audit(con, actor, "ruleset.undo_shown", rid, json.dumps({"asked": len(rows), "undone": undone}))
    return undone, len(rows)


def rule_copies(con, rid) -> dict:
    """The rule's copies now, as its card links them: in the target, undone, not copied."""
    n = dict(con.execute("SELECT result, count(*) FROM receipts WHERE rule_id=? AND via='auto' GROUP BY result", (rid,)).fetchall())
    return {"delivered": n.get("delivered", 0) + n.get("duplicate", 0), "pending": n.get("pending", 0),
            "undone": n.get("undone", 0), "not_copied": n.get("refused", 0) + n.get("failed", 0)}


@serialized
def transition(con, actor, rid, action, revision, measurement_id=''):
    rs = get_ruleset(con, rid)
    if not rs or rs['revision'] != revision:
        return 'The rule changed. Refresh before continuing.'
    if action == 'measure':
        if is_kind_rule(rs):
            return 'A kind rule has nothing to measure.'
        request_measure(con, actor, rid)
    elif action == 'stop':
        toggle_ruleset(con, actor, rid, False)
    elif action == 'resume' and is_kind_rule(rs):
        # A stopped kind rule starts again in Trying, with nothing to measure first (a scored
        # rule resumes through Measure).
        if rs['state'] != 'Stopped':
            return 'The rule is not stopped.'
        toggle_ruleset(con, actor, rid, True)
    elif action == 'start':
        return start_copying(con, actor, rid, revision, measurement_id)
    elif action == 'backfill':
        return request_backfill(con, actor, rid, revision)
    else:
        return 'Unknown rule action.'
    return None


def readiness_errors(body) -> list[str]:
    """Finite, bounded recovery records, retaining legacy field diagnostics."""
    if not isinstance(body, dict):
        return ["expected an object"]
    try:
        from . import measure
        if len(json.dumps(body, allow_nan=False).encode()) > measure._contract.CLASSIFY_MAX_BYTES:
            return ['Fallback record exceeds 2 MiB.']
    except (TypeError, ValueError, OverflowError):
        return ['Fallback requires finite JSON data.']
    errs = []
    for k in ("ruleset", "model", "method"):
        if not isinstance(body.get(k), str) or not body[k]:
            errs.append(f"{k}: expected a string")
    if not _finite(body.get("threshold")):
        errs.append("threshold: expected a number")
    if type(body.get("measured_at")) is not int or body["measured_at"] < 0:
        errs.append("measured_at: expected unix seconds")
    est = body.get("estimates")
    if not isinstance(est, list) or not est:
        errs.append("estimates: expected a non-empty array")
    else:
        for i, e in enumerate(est):
            if not isinstance(e, dict) or not isinstance(e.get("name"), str) or \
                    not all(_finite(e.get(k)) for k in ("precision", "recall", "n")):
                errs.append(f"estimates[{i}]: expected name, precision, recall, n")
            elif not (0 <= e['precision'] <= 1 and 0 <= e['recall'] <= 1
                      and type(e['n']) is int and e['n'] > 0):
                errs.append(f"estimates[{i}]: rates must be in range and counts positive")
        names = [e.get('name') for e in est if isinstance(e, dict) and isinstance(e.get('name'), str)]
        if len(names) != len(set(names)):
            errs.append('estimates: names must be distinct')
    return errs


@serialized
def import_readiness(con, actor: str, body: dict) -> str | None:
    """Recovery only after the integrated job failed, bound to that rule revision."""
    from . import jobs, measure
    errs = readiness_errors(body)
    if errs:
        return "; ".join(errs)
    rs = get_ruleset(con, body["ruleset"])
    if not rs:
        return "No such rule."
    if is_kind_rule(rs):
        return "A kind rule has nothing to measure."
    job = jobs.latest(con, "measure", rs["id"])
    if not job or job["state"] != "failed" or job["payload"]["revision"] != rs["revision"]:
        return "Fallback import is available only after the current integrated measurement fails."
    if rs["state"] != "Trying" or body.get("revision") != rs["revision"] or body.get("job_id") != job["id"]:
        return "Fallback must name the current revision and failed job."
    if measure._contract.classify_basis_errors(body.get("basis"), [rs["id"]], body["model"]):
        return "Fallback requires a valid source-issued basis for this model and rule."
    if (body['method'] != body['basis'][rs['id']]['method']
            or {e['name'] for e in body['estimates']} != {'source', 'stress'}
            or type(body.get('source_count')) is not int or type(body.get('source_positive')) is not int
            or not 0 < body['source_positive'] < body['source_count']):
        return "Fallback requires source prevalence, matching method and both independent estimates."
    counts = body.get('counts')
    if (not isinstance(counts, dict) or set(counts) != {'positive', 'source', 'stress'}
            or any(type(v) is not int or v <= 0 for v in counts.values())
            or counts['source'] != body['source_count'] - body['source_positive']
            or counts['stress'] > measure.STRESS_SAMPLE
            or any(e['n'] != counts[e['name']] or e['recall'] <= 0 for e in body['estimates'])
            or body['estimates'][0]['recall'] != body['estimates'][1]['recall']):
        return 'Fallback requires consistent pool counts and recall at one threshold.'
    coverage = body.get('coverage')
    if (not isinstance(coverage, dict) or not {rs['source'], rs['target']} <= set(coverage)
            or len(coverage) < 3 or any(not isinstance(v, dict) or v.get('missing') != 0
               or type(v.get('scored')) is not int or v['scored'] <= 0
               or v.get('total') != v['scored'] for v in coverage.values())):
        return "Fallback requires complete source, destination and stress coverage."
    if (type(body.get('would_copy')) is not int or not 0 <= body['would_copy'] <= body['source_count']
            or not isinstance(body.get('preview'), list) or len(body['preview']) > min(5, body['would_copy'])
            or any(not isinstance(p, dict) or not isinstance(p.get('label'), str)
                   or not URI.fullmatch(p.get('uri') if isinstance(p.get('uri'), str) else '')
                   or p['uri'].split('/')[2] != rs['source'] for p in body['preview'])):
        return 'Fallback requires a proposed-copy count and source preview.'
    rec = {k: body[k] for k in ("model", "method", "threshold", "measured_at", "estimates", "basis", "revision", "job_id")}
    rec.update(source_count=body['source_count'], source_positive=body['source_positive'],
               prevalence=body['source_positive'] / body['source_count'], coverage=coverage,
               counts=counts, would_copy=body['would_copy'], preview=body['preview'],
               recall=min(e['recall'] for e in body['estimates']), fallback=True)
    con.execute("UPDATE rulesets SET readiness=?, threshold=? WHERE id=?",
                (json.dumps(rec, allow_nan=False), body["threshold"], rs["id"]))
    db.audit(con, actor, "ruleset.readiness.fallback", rs["id"], job["error"] or "Integrated measurement failed")
    return None


@serialized
def save_ruleset(con, actor: str, rs: dict) -> str | None:
    if not re.match(r"^[a-z][a-z0-9_-]{0,31}$", rs.get("id") or ""):
        return "id: lowercase word"
    for k in ("source", "target"):
        row = registry.get(con, rs.get(k) or "")
        if not row:
            return f"{k}: no app {rs.get(k)!r}"
    if not route(registry.get(con, rs["source"]), "classify"):
        return f"source: {rs['source']} does not declare classify"
    hint = (rs.get("hint") or "").strip() or None
    ingest = contract(registry.get(con, rs["target"])).get("ingest") or {}
    if hint and hint not in (ingest.get("hints") or []):
        return f"hint: {rs['target']} does not take {hint!r}"
    if rs["source"] == rs["target"] and hint not in (ingest.get("labels") or []):
        # A copy into the app it came from is a duplicate that changes nothing, unless the
        # hint labels it (contract 1.48 ingest.labels).
        return f"target: {rs['target']} is the source; name one of its labels as the hint"
    prompts = [p.strip() for p in rs.get("prompts") or [] if isinstance(p, str) and p.strip()]
    examples = [u for u in rs.get("examples") or [] if isinstance(u, str) and URI.match(u)]
    if not prompts and not examples:
        return "a ruleset needs prompts or examples"
    old = con.execute("SELECT * FROM rulesets WHERE id=?", (rs["id"],)).fetchone()
    if old and old["kind"]:
        return "id: a kind rule is set in its source app"      # the source app owns it; never saved over
    if old and (old["source"] != rs["source"] or old["target"] != rs["target"] or old["hint"] != hint):
        # "Belongs in hmfood" said of an hmfoto photo means nothing for another pair of apps,
        # nor "is food" for another label.
        con.execute("DELETE FROM rule_label_sample WHERE rule_id=?", (rs["id"],))
        con.execute("DELETE FROM rule_labels WHERE rule_id=?", (rs["id"],))
    changed = bool(old and (old["source"] != rs["source"] or old["target"] != rs["target"] or old["hint"] != hint
                   or json.loads(old["prompts"]) != prompts or json.loads(old["examples"]) != examples))
    con.execute(
        "INSERT INTO rulesets(id,label,source,target,prompts,examples,threshold,coupling,enabled,state,hint) "
        "VALUES (?,?,?,?,?,?,NULL,?,1,'Trying',?) ON CONFLICT(id) DO UPDATE SET label=excluded.label, "
        "source=excluded.source,target=excluded.target,prompts=excluded.prompts,examples=excluded.examples, "
        "coupling=excluded.coupling,hint=excluded.hint",
        (rs["id"], rs.get("label") or rs["id"], rs["source"], rs["target"], json.dumps(prompts),
         json.dumps(examples), rs.get("coupling") or None, hint))
    if changed:
        current = get_ruleset(con, rs["id"])
        if current["state"] == "Stopped":
            m = current["readiness"] or {}
            m["stale"] = "Instructions changed"
            con.execute("UPDATE rulesets SET revision=revision+1, readiness=? WHERE id=?", (json.dumps(m), rs["id"]))
        else:
            request_measure(con, actor, rs["id"], "Instructions changed", automatic=True)
    db.audit(con, actor, "ruleset.save", rs["id"], json.dumps({"prompts": len(prompts), "examples": len(examples)}))
    return None


def label_sample(con, rule_id: str) -> list[dict]:
    """The rule's label sample in draw order, each with its label (None while unanswered)."""
    return [dict(r) for r in con.execute(
        "SELECT s.uri, s.label, l.belongs FROM rule_label_sample s LEFT JOIN rule_labels l "
        "ON l.rule_id=s.rule_id AND l.uri=s.uri WHERE s.rule_id=? ORDER BY s.pos", (rule_id,))]


def set_label(con, actor: str, rule_id: str, uri: str, belongs: bool) -> bool:
    """Answer one sample item. Only an item of the current draw takes a label: anything else
    would not be a uniform sample. Takes effect at the next measurement."""
    if not con.execute("SELECT 1 FROM rule_label_sample WHERE rule_id=? AND uri=?", (rule_id, uri)).fetchone():
        return False
    con.execute("INSERT INTO rule_labels(rule_id,uri,belongs,actor,at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(rule_id,uri) DO UPDATE SET belongs=excluded.belongs, actor=excluded.actor, at=excluded.at",
                (rule_id, uri, int(belongs), actor, int(time.time())))
    db.audit(con, actor, "ruleset.label", rule_id, json.dumps({"uri": uri, "belongs": bool(belongs)}))
    return True


def _clear_on_model(con, rs: dict, model: str) -> None:
    m = rs["readiness"]
    if m and not m.get("stale") and model and m.get("model") != model:
        request_measure(con, GOVERNOR, rs["id"], f"Model changed from {m.get('model')} to {model}", automatic=True)
        rs["ready"], rs["state"] = False, "Trying"


FILE_ASCII = re.compile(r'filename="([^"\\]{1,255})"')


def _fetch_item(con, issue: Issue, r, row, picks: list[dict]) -> str | None:
    """Spool an item's bytes from its source's `file` route (contract 1.63) so a rule can copy an
    item the app took in by itself. HMC never stores routed bytes: this spool lives for the
    delivery and goes with it (`send` finishes it). None, with the reason audited, when the
    source declares no `file`, the bytes pass a limit, or their SHA-256 is not the one the
    event named: a copy of bytes nobody vouched for is worse than no copy."""
    url = route(row, "file")
    if not url:
        return None
    uri = r["uri"]
    def skip(why):
        db.audit(con, GOVERNOR, "route.file", uri, why)
    # No target takes more than its ingest `max_bytes`, and HMC takes no more than its upload limit.
    caps = [app_max_bytes(registry.get(con, p["app"])) for p in picks]
    limit = max_bytes() if None in caps else min(max_bytes(), max(caps))
    req = urllib.request.Request(url + "?uri=" + quote(uri), headers={"Authorization": f"Bearer {issue(GOVERNOR)}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            if int(resp.headers.get("Content-Length") or 0) > limit:
                return skip(f"over {_mb(limit)}")       # refused before a byte is read
            claimed = (resp.headers.get("X-HM-Sha256") or "").strip().lower()
            name = FILE_ASCII.search(resp.headers.get("Content-Disposition") or "")
            sp = spool_file(con, r["handle"], name.group(1) if name else "item",
                            (resp.headers.get("Content-Type") or "").split(";")[0].strip(), resp, limit=limit)
    except urllib.error.HTTPError as e:
        return skip(f"HTTP {e.code}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        return skip(f"{type(e).__name__}")
    if sp is None:
        return skip(f"over {_mb(limit)}")
    if sp["sha256"] != claimed or (r["sha256"] and sp["sha256"] != r["sha256"]):
        finish_spool(con, sp["id"])
        return skip("sha256 differs from " + ("the header" if sp["sha256"] != claimed else "the event"))
    return sp["id"]


def auto_route(con, issue: Issue, rid: int) -> list[int]:
    """Trying scores only. Live copies with the exact measured basis. Stopped is idle."""
    from . import measure
    r = con.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    if not r or not r["uri"]:
        return []
    row = registry.get(con, r["app"])
    url = route(row, "classify") if row else None
    # A kind rule copies by the kind the source gave the item (kind_route), never by a score.
    sets = [s for s in rulesets(con, r["app"]) if s["state"] != "Stopped" and not is_kind_rule(s)]
    if not url or not sets:
        return []
    best, scored, unread = {}, [], False
    for s in sets:
        measured = s["readiness"] or {}
        if s["state"] == "Live" and (not ready(s) or not measured.get("basis")):
            request_measure(con, GOVERNOR, s["id"], "A current source basis is required", automatic=True)
            continue
        body = {"uri": r["uri"], "rulesets": [{k: s[k] for k in ("id", "prompts", "examples")}]}
        basis = measured.get("basis") if not measured.get("stale") else None
        if basis:
            body["basis"] = basis
        st, reply = _call("POST", url, issue(GOVERNOR), json.dumps(body).encode(), "application/json")
        if st != 200 or measure._contract.classify_errors(reply, [s["id"]]):
            # ONLY A CHANGED MODEL STOPS A LIVE RULE. Any 409 used to: on hmfoto (2026-11-14) the
            # operator pressed Start copying at 07:31 and at 07:34 one photo whose vector was not
            # there yet (`no_vectors`) put Food back to Trying, so nothing was copied again until
            # someone measured and started it by hand. A missing vector or a busy embedder is
            # about this one item; `basis_model_mismatch` is about every item, and the measured
            # threshold no longer means anything, so that alone asks for a new measurement.
            code = reply.get("code") if isinstance(reply, dict) else None
            if st == 409 and s["state"] == "Live" and code == "basis_model_mismatch":
                request_measure(con, GOVERNOR, s["id"], f"Model or basis unavailable (measured on {measured.get('model')})", automatic=True)
            unread = unread or (st == 409 and code == "no_vectors")
            db.audit(con, GOVERNOR, "route.classify", r["uri"], f"HTTP {st}" + (f" {code}" if code else ""))
            continue
        _clear_on_model(con, s, reply["model"])
        if basis and reply.get("basis", basis) != basis:
            request_measure(con, GOVERNOR, s["id"], "Scoring basis changed", automatic=True)
            s["ready"], s["state"] = False, "Trying"
        score = reply["scores"][s["id"]]
        scored.append((s, score))
        wrong = con.execute("SELECT 1 FROM rule_corrections WHERE rule_id=? AND (sha256=? OR source_uri=?)",
                            (s["id"], r["sha256"], r["uri"])).fetchone()
        current = get_ruleset(con, s["id"])
        if (wrong or s["threshold"] is None or score < s["threshold"] or not s["ready"]
                or not current or current["state"] != "Live" or current["revision"] != s["revision"]):
            continue
        group = s["coupling"] or s["id"]
        if group not in best or score > best[group][0]:
            best[group] = score, s
    # The source has not read this item yet (an upload lands before its text and vector exist): it
    # waits and is scored again (retry_waiting) rather than being lost to a rule that would copy it.
    # Any score ends the wait, since the item has its vector now.
    if scored:
        con.execute("DELETE FROM route_wait WHERE receipt=?", (rid,))
    elif unread:
        now = int(time.time())
        con.execute("INSERT OR IGNORE INTO route_wait(receipt, until, next_at, tries) VALUES (?,?,?,0)",
                    (rid, now + WAIT_FOR, now + wait_gap(0)))
    picks = []
    for _, s in best.values():
        target = person_target(con, s["target"], r["handle"], r["app"])
        if target:
            picks.append({"app": target["app"], "hint": s["hint"], "rule_id": s["id"],
                          "measurement_id": s["readiness"].get("job_id")})
    sid = r["spool"]
    if picks and not sid:
        # An event receipt holds no bytes: the app took the item in by itself (1.62). If it can
        # serve them (`file`, 1.63) they are fetched once for every pick and go with the spool.
        sid = _fetch_item(con, issue, r, row, picks)
    try:
        return send(con, issue, r["handle"], sid, picks, via="auto", parent=rid) if picks and sid else []
    except Exception:
        if sid and not r["spool"]:
            finish_spool(con, sid)      # a spool of ours that no receipt holds would sit until retention
        raise
    finally:
        for s, score in scored:
            copied = con.execute("SELECT 1 FROM receipts WHERE parent=? AND rule_id=? "
                                 "AND result IN ('pending','delivered','duplicate')", (rid, s["id"])).fetchone() is not None
            db.audit(con, GOVERNOR, "route.scored", r["uri"], json.dumps({
                "rule": s["id"], "score": score, "threshold": s["threshold"], "copied": copied, "receipt": rid,
                "message": f"{s['id']} {score:.3f} / {s['threshold']} {'ready' if s['ready'] else 'not ready'}"}))


def wait_gap(tries: int) -> int:
    """Seconds before the next try, after `tries` have been made: 1, 2, 4 ... 30 minutes."""
    return min(WAIT_MAX, WAIT_FIRST * 2 ** min(tries, 16))


def retry_waiting(con, issue: Issue, now: float | None = None, limit: int = 20) -> int:
    """Score again each receipt waiting for its source to read the item (route_wait). One that got
    a score (auto_route ends its wait) or already has a rule's copy leaves the table; one still
    unread after a day is dropped and audited. Returns how many were tried."""
    now = int(time.time() if now is None else now)
    tried = 0
    for w in con.execute("SELECT * FROM route_wait WHERE next_at<=? ORDER BY next_at LIMIT ?", (now, limit)).fetchall():
        r = con.execute("SELECT uri FROM receipts WHERE id=?", (w["receipt"],)).fetchone()
        copied = con.execute("SELECT 1 FROM receipts WHERE parent=? AND rule_id IS NOT NULL "
                             "AND result IN ('pending','delivered','duplicate')", (w["receipt"],)).fetchone()
        if not r or copied:
            con.execute("DELETE FROM route_wait WHERE receipt=?", (w["receipt"],))
            continue
        if w["until"] <= now:
            con.execute("DELETE FROM route_wait WHERE receipt=?", (w["receipt"],))
            db.audit(con, GOVERNOR, "route.wait_expired", r["uri"] or str(w["receipt"]), f"receipt {w['receipt']}")
            continue
        con.execute("UPDATE route_wait SET tries=tries+1, next_at=? WHERE receipt=?",
                    (now + wait_gap(w["tries"] + 1), w["receipt"]))
        tried += 1
        try:
            auto_route(con, issue, w["receipt"])
        except Exception as ex:     # one item's scoring must not hold the others
            db.audit(con, GOVERNOR, "route.event", r["uri"] or str(w["receipt"]), f"{type(ex).__name__}")
    return tried


def wrong_copy(con, issue, actor, rid, admin=False):
    r = con.execute("SELECT r.*, p.uri AS source_uri FROM receipts r LEFT JOIN receipts p ON p.id=r.parent "
                    "WHERE r.id=?", (rid,)).fetchone()
    if not r or (r["handle"] != actor and not admin) or r["via"] != "auto" or not r["rule_id"]:
        return 404, "No attributable rule copy."
    prior = con.execute("SELECT 1 FROM rule_corrections WHERE receipt=?", (rid,)).fetchone()
    if not prior and r["result"] != "delivered":
        return 409, "Only a newly created copy can be marked Wrong."
    with atomic(con):
        inserted = con.execute("INSERT OR IGNORE INTO rule_corrections(receipt,rule_id,measurement_id,sha256,source_uri,target_uri,actor,at) "
                    "VALUES (?,?,?,?,?,?,?,?)", (rid, r["rule_id"], r["measurement_id"], r["sha256"], r["source_uri"], r['uri'],
                                                actor, int(time.time()))).rowcount
        if inserted:
            db.audit(con, actor, "ruleset.wrong", r["rule_id"], json.dumps({"receipt": rid}))
        rs = get_ruleset(con, r["rule_id"])
        if inserted and rs and rs["state"] == "Live" and (rs["readiness"] or {}).get("job_id") == r["measurement_id"]:
            count = con.execute("""SELECT count(DISTINCT coalesce(c.sha256,c.source_uri,cast(c.receipt AS TEXT)))
                FROM rule_corrections c WHERE receipt IN (
                SELECT id FROM receipts WHERE rule_id=? AND measurement_id IS ? AND result IN ('delivered','undone')
                ORDER BY id DESC LIMIT ?)""", (r["rule_id"], r["measurement_id"], WRONG_WINDOW)).fetchone()[0]
            if count >= WRONG_PAUSE_COUNT:
                request_measure(con, actor, r["rule_id"], "Repeated Wrong corrections paused copying", automatic=True)
    if r["result"] == "undone":
        return 200, "Already marked Wrong and undone."
    st, reason = undo(con, issue, actor, rid, admin)
    con.execute("UPDATE rule_corrections SET undo_error=? WHERE receipt=?", (None if st == 200 else reason, rid))
    return st, reason


def undo_rule_copies(con, issue, actor, rid, confirmation):
    if confirmation != "UNDO":
        return None, "Type UNDO to remove this rule's copies."
    if not get_ruleset(con, rid):
        return None, "No such rule."
    # Stop pending deliveries before removing delivered copies. Duplicates were
    # pre-existing destination items and must never be deleted by this operation.
    toggle_ruleset(con, actor, rid, False)
    pending_spools = [r[0] for r in con.execute("SELECT DISTINCT spool FROM receipts WHERE rule_id=? "
                                               "AND result='pending' AND spool IS NOT NULL", (rid,))]
    con.execute("UPDATE receipts SET result='refused', detail='Rule copies undone', next_try=NULL, changed=? "
                "WHERE rule_id=? AND result='pending'", (int(time.time()), rid))
    for sid in pending_spools:
        finish_spool(con, sid)
    results = []
    for row in con.execute("SELECT id FROM receipts WHERE rule_id=? AND via='auto' AND result='delivered' ORDER BY id", (rid,)).fetchall():
        st, reason = undo(con, issue, actor, row[0], admin=True)
        if st != 200:
            con.execute('UPDATE receipts SET detail=? WHERE id=?', ('Rule undo failed: ' + reason, row[0]))
        results.append({"receipt": row[0], "status": st, "result": reason})
    db.audit(con, actor, "ruleset.undo", rid, json.dumps(results))
    return results, None


# --- kind rules (contract 2.4, hmkit#597) ---------------------------------------------

KIND_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def kind_rule_id(con, source: str, kind: str, target: str) -> str:
    """`k-<kind>-<target>`, cut to the id pattern's 32 characters; a digit is appended when another
    rule (a scored one, or the same pair from another source) already holds the id."""
    base = f"k-{kind}-{target}"
    for n in range(1, 100):
        tail = "" if n == 1 else str(n)
        rid = base[:32 - len(tail)] + tail
        if not con.execute("SELECT 1 FROM rulesets WHERE id=?", (rid,)).fetchone():
            return rid
    raise ValueError("no free kind rule id")


def sync_kinds(con, issue: Issue, row) -> int:
    """Read the source's `kinds` and make its links the kind rules: a `route` pair without a rule
    makes one, in Trying; a rule whose pair is gone is removed (its receipts stay). The source app
    is the only place a link is edited, so a failed or invalid answer changes nothing. Returns the
    number of rules added or removed."""
    from . import jobs, measure
    url = route(row, "kinds")
    if not url:
        return 0
    st, b = _call("GET", url, issue(GOVERNOR), timeout=10)
    if st != 200 or not isinstance(b, dict) or measure._contract.kinds_errors(b):
        return 0
    source = row["app"]
    want = {(k["kind"], t) for k in b["kinds"] for t in k["route"] if t != source}
    n = 0
    with atomic(con):
        have = {(r["kind"], r["target"]): r["id"]
                for r in con.execute("SELECT id, kind, target FROM rulesets WHERE source=? AND kind IS NOT NULL", (source,))}
        for kind, target in sorted(want - set(have)):
            # HMC#670: a link names a product; any of its instances that takes uploads will do
            trow = registry.get(con, target)
            if not trow or trow["state"] != "enrolled" or not route(trow, "ingest"):
                trow = next((i for i in instances.of_product(con, instances.product_of(con, target))
                             if route(i, "ingest")), None)
            if not trow:
                continue            # the link waits until the target takes uploads
            hints = (contract(trow).get("ingest") or {}).get("hints") or []
            rid = kind_rule_id(con, source, kind, target)
            con.execute("INSERT INTO rulesets(id,label,source,target,prompts,examples,threshold,coupling,enabled,state,hint,kind) "
                        "VALUES (?,?,?,?,'[]','[]',NULL,NULL,1,'Trying',?,?)",
                        (rid, f"{kind.capitalize()} to {target}", source, target, kind if kind in hints else None, kind))
            db.audit(con, GOVERNOR, "ruleset.kind.add", rid, json.dumps({"source": source, "kind": kind, "target": target}))
            n += 1
        for pair in sorted(set(have) - want):
            rid = have[pair]
            for job in con.execute("SELECT id FROM jobs WHERE subject=? AND kind='backfill' AND state IN ('queued','running')", (rid,)).fetchall():
                jobs.cancel(con, GOVERNOR, job[0])
            con.execute("DELETE FROM rule_label_sample WHERE rule_id=?", (rid,))
            con.execute("DELETE FROM rule_labels WHERE rule_id=?", (rid,))
            con.execute("DELETE FROM rulesets WHERE id=?", (rid,))
            db.audit(con, GOVERNOR, "ruleset.kind.remove", rid, json.dumps({"source": source, "kind": pair[0], "target": pair[1]}))
            n += 1
    send_kind_states(con, issue, row)
    return n


# Contract 2.5: a kind rule's state as the source app is told it.
KIND_STATES = {"Trying": "trying", "Live": "live", "Stopped": "stopped"}


def speaks(row, minor: int) -> bool:
    """The source's declared contract is 2.<minor> or later."""
    try:
        major, mn = (int(x) for x in str(contract(row).get("contract", "")).split(".")[:2])
    except ValueError:
        return False
    return major == 2 and mn >= minor


def send_kind_states(con, issue: Issue, row) -> bool:
    """`POST <kinds>` with each kind rule of this source and its state (contract 2.5), so the link the
    person drew in the app shows whether HMC copies. Only to an app that declares 2.5; a failure
    changes nothing here, and the next read sends it again."""
    url = route(row, "kinds")
    if not url or not speaks(row, 5):
        return False
    rules = [{"kind": r["kind"], "app": r["target"], "state": KIND_STATES.get(r["state"], "trying")}
             for r in con.execute("SELECT kind, target, state FROM rulesets WHERE source=? AND kind IS NOT NULL "
                                  "ORDER BY kind, target", (row["app"],))]
    st, _ = _call("POST", url, issue(GOVERNOR), json.dumps({"rules": rules}).encode(), "application/json", timeout=10)
    return st == 204


def kind_route(con, issue: Issue, rid: int, kind: str) -> list[int]:
    """An `added` event of `kind`: each kind rule of its source for that kind. Trying records a
    would-copy and copies nothing; Live copies through the same fetch and send as a scored rule.
    No `classify` call: the source decided the kind. A copy marked Wrong blocks as for a scored
    rule, and so does a target the person cannot reach."""
    r = con.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    row = registry.get(con, r["app"]) if r else None
    if not r or not r["uri"] or not row:
        return []
    picks, live = [], []
    for s in rulesets(con, r["app"]):
        if s["kind"] != kind or s["state"] == "Stopped":
            continue
        if con.execute("SELECT 1 FROM rule_corrections WHERE rule_id=? AND (sha256=? OR source_uri=?)",
                       (s["id"], r["sha256"], r["uri"])).fetchone():
            continue
        target = person_target(con, s["target"], r["handle"], r["app"])
        if not target:
            continue
        if s["state"] == "Trying":
            db.audit(con, GOVERNOR, "route.kind", r["uri"], json.dumps({
                "rule": s["id"], "kind": kind, "would": True, "copied": False, "receipt": rid,
                "message": f"{kind}: would copy to {target['app']}"}))
            continue
        picks.append({"app": target["app"], "hint": s["hint"], "rule_id": s["id"], "measurement_id": None})
        live.append(s)
    if not picks:
        return []
    sid = r["spool"] or _fetch_item(con, issue, r, row, picks)
    try:
        return send(con, issue, r["handle"], sid, picks, via="auto", parent=rid) if sid else []
    except Exception:
        if sid and not r["spool"]:
            finish_spool(con, sid)
        raise
    finally:
        for s in live:
            copied = con.execute("SELECT 1 FROM receipts WHERE parent=? AND rule_id=? "
                                 "AND result IN ('pending','delivered','duplicate')", (rid, s["id"])).fetchone() is not None
            db.audit(con, GOVERNOR, "route.kind", r["uri"], json.dumps({
                "rule": s["id"], "kind": kind, "would": False, "copied": copied, "receipt": rid,
                "message": f"{kind}: {'copied' if copied else 'not copied'} to {s['target']}"}))


# --- events ------------------------------------------------------------------------

def poll_events(con, issue: Issue, apps: list | None = None, limit: int = 200) -> int:
    """Pull each app's feed from its cursor. An app's own-UI, bot and mail uploads become receipts
    (and, from an app that declares classify, are routed: contract 1.62); `via: ingest` events are
    HMC's own deliveries, matched rather than recorded twice."""
    from . import persons
    n = 0
    rows = apps if apps is not None else {r["app"]: r for r in apps_with(con, "events") + apps_with(con, "people")}.values()
    for row in rows:
        # The links are read before the events, so an item added just after a person links its
        # kind is met by the rule (contract 2.4); a failed read leaves the rules as they are.
        try:
            sync_kinds(con, issue, row)
        except Exception as ex:
            db.audit(con, GOVERNOR, "route.kinds", row["app"], f"{type(ex).__name__}")
        # contract 2.8: the people an app found, read as the links are; an app that declares
        # `people` without `events` is read here too, and a failed read keeps the last answer.
        try:
            persons.read(con, issue, row)
        except Exception as ex:
            db.audit(con, GOVERNOR, "route.people", row["app"], f"{type(ex).__name__}")
        url = route(row, "events")
        if not url:
            continue
        cur = con.execute("SELECT cursor FROM event_cursors WHERE app=?", (row["app"],)).fetchone()
        after = cur["cursor"] if cur else None
        for _ in range(20):       # at most 20 pages a pass; the rest next time
            q = f"?limit={limit}" + (f"&after={quote(after)}" if after else "")
            st, b = _call("GET", url + q, issue(GOVERNOR), timeout=10)
            if st == 410:
                after = None
                continue
            if st != 200 or not isinstance(b, dict) or not isinstance(b.get("events"), list):
                con.execute("INSERT INTO event_cursors(app, cursor, at, error) VALUES (?,?,?,?) "
                            "ON CONFLICT(app) DO UPDATE SET at=excluded.at, error=excluded.error",
                            (row["app"], after, int(time.time()), f"HTTP {st}"))
                break
            for e in b["events"]:
                n += _event(con, row["app"], e, issue, bool(route(row, "classify")))
            after = b.get("cursor") or after
            con.execute("INSERT INTO event_cursors(app, cursor, at, error) VALUES (?,?,?,NULL) "
                        "ON CONFLICT(app) DO UPDATE SET cursor=excluded.cursor, at=excluded.at, error=NULL",
                        (row["app"], after, int(time.time())))
            if len(b["events"]) < limit:
                break
    return n


EVENT_VIA = ("ui", "bot", "mail", "ingest")
ROUTED_VIA = ("ui", "bot", "mail")   # an intake of the app's own; `ingest` is HMC's delivery (1.62)


def _kind_event(con, issue: Issue | None, rid: int, e: dict) -> None:
    """The kind rules of an `added` event that names its kind. A page read twice (HMC stopped before
    its cursor was kept) routes an item once."""
    if issue is None or not isinstance(e.get("kind"), str) or con.execute(
            "SELECT 1 FROM receipts c JOIN rulesets s ON s.id=c.rule_id WHERE c.parent=? AND s.kind IS NOT NULL",
            (rid,)).fetchone():
        return
    try:
        kind_route(con, issue, rid, e["kind"])
    except Exception as ex:
        db.audit(con, GOVERNOR, "route.event", e["from"].get("uri") or str(e.get("id")), f"kind {type(ex).__name__}")


def _event(con, app: str, e: dict, issue: Issue | None = None, classifies: bool = False) -> int:
    if not isinstance(e, dict) or not isinstance(e.get("from"), dict):
        return 0
    f, eid = e["from"], str(e.get("id") or "")
    if not eid or con.execute("SELECT 1 FROM receipts WHERE app=? AND event=?", (app, eid)).fetchone():
        return 0
    # A `removed` event `via: ingest` is HMC's own undo (spec §11), whichever channel the item
    # came in by: match it to any receipt of that uri, or undoing an own-UI upload's receipt
    # leaves a second "removed" receipt beside it (testbox, 2026-10-12).
    removal = e.get("via") == "ingest" and e.get("type") == "removed"
    mine = con.execute("SELECT id, result, via, job_id FROM receipts WHERE app=? AND uri=? AND (via IN ('upload','auto') "
                       "OR (? AND result != 'removed')) ORDER BY id DESC",
                       (app, f.get("uri"), removal)).fetchone()
    if e.get("via") == "ingest" and mine:
        if e.get("type") == "removed" and mine["result"] != "undone":
            _result(con, mine["id"], "undone", "removed in the app")
        # HMC delivered it before the app had read it, so this event is the first to name the kind.
        # Scored rules ran at delivery. A rule's own copy goes no further, nor does a job's check.
        elif e.get("type") != "removed" and mine["via"] == "upload" and not mine["job_id"]:
            _kind_event(con, issue, mine["id"], e)
        return 0
    via = e.get("via") if e.get("via") in EVENT_VIA else "ui"
    added = e.get("type") != "removed"
    cur = con.execute("INSERT INTO receipts(at, handle, sha256, app, uri, label, via, result, event) "
                      "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                      (int(e.get("at") or time.time()), str(e.get("person") or "?"), e.get("sha256"), app,
                       f.get("uri"), f.get("label"), via, "added" if added else "removed", eid))
    if not cur.rowcount:     # two polls at once (the tick and a send) read the same page: the other one has it
        return 0
    # Contract 1.62: an item an app took in by itself is routed like one HMC delivered. An archive
    # receives most documents by bot and mail, so without this its rulesets would never see them.
    # A removal never routes; HMC's own delivery (`ingest`) met the scored rules when it was made.
    if added and via in ROUTED_VIA:
        _kind_event(con, issue, cur.lastrowid, e)
    if issue is not None and classifies and added and via in ROUTED_VIA:
        try:
            auto_route(con, issue, cur.lastrowid)
        except Exception as ex:     # one item's scoring must not stop the feed or hold its cursor
            db.audit(con, GOVERNOR, "route.event", f.get("uri") or eid, f"{type(ex).__name__}")
    return 1


# --- search, resolve, undo ------------------------------------------------------

def search(con, issue: Issue, handle: str, q: str, limit: int = 10,
           deadline: float = SEARCH_DEADLINE) -> Iterator[dict]:
    """Yields {app, label, status, rows, partial} as each app answers, fastest first; an app
    past the deadline yields status 'late' and is never waited on."""
    apps = [r for r in apps_with(con, "search") if reachable(con, r, handle)]
    if not apps or not q.strip():
        return
    token = issue(handle)
    pool = ThreadPoolExecutor(max_workers=min(8, len(apps)))
    futs = {pool.submit(_call, "GET", route(r, "search") + f"?q={quote(q)}&limit={limit}", token,
                        None, None, deadline): r for r in apps}
    seen = set()
    try:
        for fut in as_completed(futs, timeout=deadline + 0.5):
            r = futs[fut]
            seen.add(r["app"])
            st, b = fut.result()
            ok = st == 200 and isinstance(b, dict) and isinstance(b.get("rows"), list)
            rows = [x for x in (b["rows"] if ok else []) if isinstance(x, dict) and isinstance(x.get("from"), dict)]
            yield {"app": r["app"], "label": r["label"] or r["name"], "status": "ok" if ok else f"HTTP {st}",
                   "rows": rows[:limit], "partial": bool(ok and b.get("partial"))}
    except TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    for r in apps:
        if r["app"] not in seen:
            yield {"app": r["app"], "label": r["label"] or r["name"], "status": "late", "rows": [], "partial": True}


def resolve(con, issue: Issue, handle: str, uri: str) -> tuple[int, dict]:
    m = URI.match(uri or "")
    if not m:
        return 400, {"error": "not an hm:// uri"}
    row = registry.get(con, m.group(1))
    url = route(row, "resolve") if row and row["state"] == "enrolled" else None
    if not url or not reachable(con, row, handle):
        return 404, {"error": "no such item"}
    st, b = _call("GET", url + "?uri=" + quote(uri, safe=""), issue(handle), timeout=10)
    if st != 200 or not isinstance(b, dict) or not isinstance(b.get("url"), str):
        return (404 if st in (403, 404) else 502), {"error": "no such item" if st in (403, 404) else f"HTTP {st}"}
    base = (row["base_path"] or f"/{row['app']}").rstrip("/") + "/"
    out = {"uri": uri, "label": b.get("label") or uri, "kind": b.get("kind"),
           "url": base + b["url"].lstrip("/"), "app": row["app"]}
    # 1.47: a picture of the item, relative to the base path like `url`. Served on HMC's origin,
    # so a page draws it under `img-src 'self'`; anything absolute or climbing out is dropped.
    thumb = b.get("thumb")
    if isinstance(thumb, str) and thumb and "://" not in thumb and not thumb.startswith(("/", "../")) \
            and "/../" not in thumb:
        out["thumb"] = base + thumb
    return 200, out


def undo(con, issue: Issue, handle: str, rid: int, admin: bool = False) -> tuple[int, str]:
    """DELETE through the target's resolve, as the person who sent it. A refusal is shown,
    never forced; 404 means already gone and counts as undone."""
    r = con.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    if not r or (r["handle"] != handle and not admin):
        return 404, "no such receipt"
    if r["result"] not in ("delivered", "added") or not r["uri"]:
        return 409, f"nothing to undo ({r['result']})"
    if r["app"] == DIAG:
        p = diag_path(r["uri"].rsplit("/", 1)[1])
        if p:
            p.unlink(missing_ok=True)
        _result(con, rid, "undone", "" if p else "already gone")
        db.audit(con, handle, "receipt.undo", r["uri"], f"receipt {rid}")
        return 200, "undone"
    row = registry.get(con, r["app"])
    url = route(row, "resolve") if row else None
    if not url:
        return 409, f"{r['app']} has no resolve route"
    # The undo of a label takes the label off and leaves the person's item (1.48).
    label = f"&hint={quote(r['hint'], safe='')}" if r["labelled"] and r["hint"] else ""
    # The undo of an overwrite puts the replaced date and place back and keeps the item (1.56).
    label += "&restore=1" if r["updated"] else ""
    st, b = _call("DELETE", url + "?uri=" + quote(r["uri"], safe="") + label, issue(r["handle"]), timeout=15)
    if st in (204, 200, 404):
        _result(con, rid, "undone", "already gone" if st == 404 else "")
        db.audit(con, handle, "receipt.undo", r["uri"], f"receipt {rid}")
        return 200, "undone"
    if st == 403:
        return 403, f"{r['app']} does not let you remove it"
    return 502, f"{r['app']} answered HTTP {st}"


# The same destination and operation: a later live receipt here satisfies a failure (#539).
SAME_WAY = """{s}.handle={r}.handle AND {s}.app={r}.app AND {s}.into_uri IS {r}.into_uri
    AND coalesce({s}.hint,'')=coalesce({r}.hint,'') AND coalesce({s}.file_op,'{{}}')=coalesce({r}.file_op,'{{}}')"""


def recover(con, handle: str, original: int, copy) -> tuple[int, dict]:
    """Contract 1.68 (#544): link a failed receipt to the compatible copy that replaces it. The
    client made both, so it names them; HMC checks they are one person's, one destination and
    one operation, and never moves the original's identity onto the copy. Idempotent."""
    if isinstance(copy, bool) or not isinstance(copy, int):
        return 400, {"error": "by must be a receipt id"}
    o, c = (con.execute("SELECT * FROM receipts WHERE id=? AND handle=? AND app!=?", (i, handle, DIAG)).fetchone()
            for i in (original, copy))
    if not o or not c:
        return 404, {"error": "no such receipt"}
    link = con.execute("SELECT original FROM receipt_recoveries WHERE copy=?", (copy,)).fetchone()
    if not (link and link["original"] == original):
        same = con.execute(f"SELECT 1 FROM receipts o, receipts c WHERE o.id=? AND c.id=? AND "
                           f"{SAME_WAY.format(s='c', r='o')}", (original, copy)).fetchone()
        error = ("same" if copy == original else "not_failed" if o["result"] not in ("failed", "refused")
                 else "linked" if link else "order" if copy < original else "mismatch" if not same
                 else "not_live" if c["result"] not in LIVE else None)
        if error:
            return 409, {"error": error}
        con.execute("INSERT INTO receipt_recoveries(original, copy, handle, at) VALUES (?,?,?,?)",
                    (original, copy, handle, int(time.time())))
        db.audit(con, handle, "receipt.recovery", c["uri"] or "", f"receipt {original} by {copy}")
    state = {"delivered": "resolved", "duplicate": "resolved", "pending": "waiting"}.get(c["result"], "lapsed")
    return 200, {"original": original, "by": copy, "state": state}


# Every result a receipt can carry: the contract's six (1.9) and an app event's own two.
RESULTS = ("pending", "delivered", "duplicate", "refused", "failed", "undone", "added", "removed")


def pattern_matcher(text: str):
    """Contract 2.18 `q`: words, every one in the value; a word matches anywhere, `*` any run, `?` one.
    Python, not SQL LIKE/GLOB: SQLite folds ASCII only, and GLOB would treat `[` as a class."""
    words = [re.compile("".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in w), re.S)
             for w in text.casefold().split()]
    return lambda v: all(w.search((v or "").casefold()) for w in words)


CONTENT_LIMIT = 500   # matches asked of each app's `search` for Activity's File content filter


def content_sources(con, issue: Issue, handle: str, text: str) -> tuple[list[str], bool]:
    """(uris, partial): the items whose text holds `text`, by every reachable app's `search` (§11),
    best effort. Activity keeps the receipts copied from them; partial when an app was late,
    failed or stopped early, or filled the limit."""
    uris, partial = [], False
    for res in search(con, issue, handle, text, CONTENT_LIMIT):
        partial = partial or res["status"] != "ok" or res["partial"] or len(res["rows"]) >= CONTENT_LIMIT
        uris += [r["from"]["uri"] for r in res["rows"] if isinstance(r["from"].get("uri"), str)]
    return uris, partial


def receipts(con, handle: str | None = None, app: str | None = None, via: str | None = None,
             limit: int = 200, before: int | None = None, results: list[str] | None = None,
             pattern: str = "", rule: str | None = None, window: tuple = (None, None),
             sources: list[str] | None = None) -> list[dict]:
    """Newest first. `results` and `pattern` (1.69, #543) filter in SQL before LIMIT, so a cursor
    walks only the matches; `rule` keeps one rule's copies; `window` (since, until) in epoch
    seconds, either None for open, is the time range picker's; `sources`, when not None, keeps those
    items' own receipts and their copies (content_sources)."""
    q, a = _receipts_where(con, handle, app, via, before, results, pattern, rule, window, sources)
    q = ("SELECT *, (SELECT original FROM receipt_recoveries k WHERE k.copy=receipts.id) AS recovers "
         "FROM receipts WHERE 1=1" + q)
    out = []
    for row in con.execute(q + " ORDER BY id DESC LIMIT ?", (*a, limit)):
        item = dict(row)
        correction = con.execute("SELECT undo_error FROM rule_corrections WHERE receipt=?", (row["id"],)).fetchone()
        item["wrong"] = correction is not None
        item["wrong_error"] = correction[0] if correction else None
        out.append(item)
    return out


def receipts_count(con, handle: str | None = None, app: str | None = None, via: str | None = None,
                   results: list[str] | None = None, pattern: str = "", rule: str | None = None,
                   window: tuple = (None, None), sources: list[str] | None = None) -> int:
    """How many receipts the filters keep, every page together (Activity's "n items found")."""
    q, a = _receipts_where(con, handle, app, via, None, results, pattern, rule, window, sources)
    return con.execute("SELECT count(*) FROM receipts WHERE 1=1" + q, a).fetchone()[0]


def _receipts_where(con, handle, app, via, before, results, pattern, rule, window, sources) -> tuple[str, list]:
    q, a = "", []
    for col, v in (("handle", handle), ("app", app), ("via", via), ("rule_id", rule)):
        if v:
            q += f" AND {col}=?"
            a.append(v)
    if results:
        q += f" AND result IN ({','.join('?' for _ in results)})"
        a += list(results)
    if pattern:
        hit = pattern_matcher(pattern)
        con.create_function("hm_receipt_match", 2, lambda f, l: int(hit(f) or hit(l)), deterministic=True)
        q += " AND hm_receipt_match(filename, label)"
    if sources is not None:
        # the item's own receipt (its `uri`) and every copy made from it (`parent`)
        marks = ",".join("?" for _ in sources) or "NULL"
        q += f" AND (uri IN ({marks}) OR parent IN (SELECT id FROM receipts WHERE uri IN ({marks})))"
        a += list(sources) * 2
    if before is not None:
        q += " AND id<?"
        a.append(before)
    since, until = window
    if since is not None:
        q += " AND at>=?"
        a.append(since)
    if until is not None:
        q += " AND at<?"
        a.append(until)
    return q, a


# --- the upload index (contract 1.11, hmkit#218) --------------------------------------

TAKEN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}:\d{2})?")


def taken_error(v) -> str | None:
    """None when `v` is a valid `taken` (contract 1.55) or absent, else why not. HMC only carries
    it: a phone sends its library's creation date, and the app dates a file without EXIF by it
    instead of by the upload (hmobile#193)."""
    if v is None:
        return None
    if not isinstance(v, str) or not TAKEN.fullmatch(v):
        return "taken must be YYYY-MM-DDTHH:MM:SS, optionally Z or +HH:MM"
    try:
        datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return "taken is not a date"
    return None


PLACE = re.compile(r"(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")


def place_error(v) -> str | None:
    """None when `v` is a valid `place` (contract 1.56) or absent, else why not: `<lat>,<lon>`
    in decimal degrees. HMC only carries it, as `taken`: a phone sends its library's location for
    a file without GPS (hmobile#193)."""
    if v is None:
        return None
    m = PLACE.fullmatch(v) if isinstance(v, str) else None
    if not m or abs(float(m[1])) > 90 or abs(float(m[2])) > 180:
        return "place must be <lat>,<lon> in decimal degrees"
    return None


def overwrite_error(overwrite, manual) -> str | None:
    """None when the 1.56 flags are valid, else why not. Each is `0` or `1`; `overwrite_manual`
    replaces a hand-set value only on top of `overwrite`, so alone it is a mistake, not a no-op
    (hmkit#484)."""
    for k, v in (("overwrite", overwrite), ("overwrite_manual", manual)):
        if v not in (None, "0", "1"):
            return f"{k} must be 0 or 1"
    if manual == "1" and overwrite != "1":
        return "overwrite_manual needs overwrite=1"
    return None


def source_error(v) -> str | None:
    """None when `v` is a valid `source` (or absent), else why not. HMC never interprets it."""
    if v is None:
        return None
    if not isinstance(v, str) or not v:
        return "source must be a non-empty string"
    if len(v.encode()) > 256:
        return "source is over 256 bytes"
    if any(ord(c) < 32 or ord(c) == 127 for c in v):
        return "source has a control character"
    return None


def iso(t: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def sources(con, handle: str, prefix: str = "", since: int | None = None, after: str = "",
            limit: int = 1000) -> tuple[list[dict], str | None]:
    """One row per content among this person's receipts (spec §4, 1.11), in sha256 order.
    Without `since` the live ones only; with it, every row changed at or after it. The `diag`
    target's reports are not uploads and are left out. Returns (rows, next cursor)."""
    live = ",".join(f"'{r}'" for r in LIVE)
    # INDEXED BY: the planner took (handle, source) for `s` and walked the person's whole history
    # per content; a phone's index page ran past two minutes on 39k receipts (2026-12-04, 0.14 s now).
    inner = (f"SELECT r.sha256, MAX(r.bytes) AS bytes, MAX(COALESCE(r.changed, r.at)) AS changed, "
             f"MAX(r.result IN ({live})) AS live, "
             f"(SELECT s.source FROM receipts s INDEXED BY receipts_handle_sha WHERE s.handle=r.handle AND s.sha256=r.sha256 AND s.source IS NOT NULL "
             f" ORDER BY (s.result IN ({live})) DESC, s.id DESC LIMIT 1) AS source "
             f"FROM receipts r WHERE r.handle=? AND r.sha256 IS NOT NULL AND r.app!=? AND r.sha256>? GROUP BY r.sha256")
    q, a = f"SELECT * FROM ({inner}) WHERE ", [handle, DIAG, after or ""]
    if since is None:
        q += "live=1"
    else:
        q += "changed>=?"
        a.append(since)
    if prefix:
        q += " AND substr(source, 1, ?)=?"
        a += [len(prefix), prefix]
    rows = con.execute(q + " ORDER BY sha256 LIMIT ?", (*a, limit + 1)).fetchall()
    out = [{"sha256": r["sha256"], "bytes": r["bytes"], "source": r["source"],
            "result": "live" if r["live"] else "undone", "changed": iso(r["changed"])} for r in rows[:limit]]
    return out, (out[-1]["sha256"] if len(rows) > limit else None)


def claim(con, handle: str, items: list[dict]) -> tuple[list[str], list[str]]:
    """Attach each `source` to this person's newest live receipt of that content."""
    claimed, unknown = [], []
    live = ",".join(f"'{r}'" for r in LIVE)
    for it in items:
        r = con.execute(f"SELECT id FROM receipts WHERE handle=? AND sha256=? AND app!=? AND result IN ({live}) "
                        "ORDER BY id DESC LIMIT 1", (handle, it["sha256"], DIAG)).fetchone()
        if r:
            con.execute("UPDATE receipts SET source=?, changed=? WHERE id=?", (it["source"], int(time.time()), r["id"]))
            claimed.append(it["sha256"])
        else:
            unknown.append(it["sha256"])
    return claimed, unknown


# --- periodic --------------------------------------------------------------------

def retention(con, now: float | None = None) -> int:
    days = int(settings.get("routing.retention_days"))
    if days <= 0:
        return 0
    cut = int((time.time() if now is None else now) - days * 86400)
    # A live receipt with a source is the upload index (contract 1.11): deleting it would make
    # every device upload that file again.
    n = con.execute("DELETE FROM receipts WHERE at<? AND result!='pending' AND NOT "
                    "(source IS NOT NULL AND result IN ('delivered','duplicate'))", (cut,)).rowcount
    con.execute("DELETE FROM receipt_recoveries WHERE original NOT IN (SELECT id FROM receipts) "
                "OR copy NOT IN (SELECT id FROM receipts)")
    return n


def attention_items(con) -> list[dict]:
    """Unresolved failed deliveries and rulesets due a re-measurement.

    History is immutable here. A later live success for the same person, content or client
    source and destination/operation satisfies a failure, even without a parent link.
    Never use a filename as identity. Undo reopens the failure. Group unresolved failures
    per person: Attention describes the action, not the number of receipts (refs #539).
    """
    out = []
    match = SAME_WAY.format(s="s", r="r") + """
        AND (s.at, s.id) > (r.at, r.id) AND s.result IN ('delivered','duplicate')"""
    # 1.68 (#544): a live compatible copy linked to this failure, or to a later failure of the
    # same file sent the same way, resolves it. Undo of the copy makes it not live again.
    recovered = SAME_WAY.format(s="o", r="r") + """ AND (o.at, o.id) >= (r.at, r.id)
        AND (o.id=r.id OR (r.sha256!='' AND o.sha256=r.sha256) OR (r.source!='' AND o.source=r.source))"""
    # Separate lookups use the (handle, sha256) and (handle, source) indexes. An OR between
    # identities otherwise scans a person's entire upload history for each failed receipt.
    # The recoveries lookup starts from the links (CROSS JOIN fixes the order): left to the
    # planner it searched `o` by handle first, 12.9 s per call on 39k receipts, and every page's
    # bar runs this, so HMC stopped answering during a phone backup (2026-12-04; 0.008 s now).
    for r in con.execute(f"""SELECT DISTINCT r.handle FROM receipts r
            WHERE r.result IN ('failed','refused') AND NOT EXISTS (
                SELECT 1 FROM receipts s WHERE {match} AND r.sha256!='' AND s.sha256=r.sha256
            ) AND NOT EXISTS (
                SELECT 1 FROM receipts s WHERE {match} AND r.source!='' AND s.source=r.source
            ) AND NOT EXISTS (
                SELECT 1 FROM receipt_recoveries k CROSS JOIN receipts c CROSS JOIN receipts o
                WHERE k.handle=r.handle AND c.id=k.copy AND o.id=k.original
                AND c.result IN ('delivered','duplicate') AND {recovered}
            ) ORDER BY r.handle"""):
        out.append({"key": f"uploads:{r['handle']}", "handle": r['handle'], "severity": "yellow",
                    "text": "Failed uploads. Open Receipts to review delivery results.",
                    "href": "/_hmc/routing/activity", "subject": "Failed uploads", "status": "Not delivered",
                    "reason": "Open Receipts to review delivery results.", "facts": []})
    for s in rulesets(con):
        m = s["readiness"]
        if not s["enabled"] or is_kind_rule(s):
            continue        # a kind rule waits on the operator's Start copying like any, but never needs a measurement
        w = wording(s)
        if s['state'] == 'Trying' and s['ready']:
            out.append({"key": f"ruleset:{s['id']}", "severity": "yellow",
                        "text": f"Ruleset {s['label']} is measured. Review it before starting {w['doing']}.",
                        "href": "/_hmc/routing", "subject": f"Ruleset {s['label']}", "status": "Ready to review",
                        "reason": f"{w['doing'].capitalize()} waits for {w['start']}.",
                        "facts": [{"label": "Source", "value": s['source']}]})
            continue
        if m and m.get("stale"):
            out.append({"key": f"ruleset:{s['id']}", "severity": "yellow",
                        "text": f"Ruleset {s['label']} stopped {w['doing']}: {m['stale']}. Measure it again.",
                        "href": "/_hmc/routing", "subject": f"Ruleset {s['label']}", "status": f"Stopped {w['doing']}",
                        "reason": f"{m['stale']}. Measure it again.",
                        "facts": [{"label": "Source", "value": s["source"]}]})
            continue
    return out


def discard(con, handle: str, sid: str) -> bool:
    """The upload page's file the person sent nowhere: gone now, not after a day."""
    if con.execute("SELECT 1 FROM receipts WHERE spool=?", (sid,)).fetchone():
        return False
    n = con.execute("DELETE FROM ingest_spool WHERE id=? AND handle=?", (sid, handle)).rowcount
    if n:
        (spool_dir() / sid).unlink(missing_ok=True)
    return bool(n)


def drop_unsent(con, now: float | None = None, age: int = 86400) -> int:
    """A file spooled for the upload page whose person never pressed Send goes after a day."""
    cut = int((time.time() if now is None else now) - age)
    old = [r["id"] for r in con.execute(
        "SELECT id FROM ingest_spool s WHERE created<? AND NOT EXISTS "
        "(SELECT 1 FROM receipts WHERE spool=s.id)", (cut,))]
    for sid in old:
        con.execute("DELETE FROM ingest_spool WHERE id=?", (sid,))
        (spool_dir() / sid).unlink(missing_ok=True)
    return len(old)


# --- uploads in parts (contract 1.59, hmkit#493) -------------------------------------------
# Through Cloudflare a request body is capped at 100 MB, so a phone away from home could not send
# a larger video at all. A part stays under the cap; `complete` joins the parts into an ordinary
# spool file and the rest is the same ingest, so no app ever sees a part. Parts live on the data
# disk under spool/parts, outside spool/tmp (emptied at start), so an upload survives a restart.
def part_bytes() -> int:
    """Settings > Upload's part size (HMC#488): also the size above which a file goes in parts."""
    return int(settings.get("upload.part_mb")) * 1024 * 1024


UPLOAD_TTL = 86400
_MIME = re.compile(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def parts_dir(uid: str | None = None) -> Path:
    d = spool_dir() / "parts"
    d.mkdir(mode=0o700, exist_ok=True)
    return d / uid if uid else d


def part_count(u) -> int:
    return -(-u["bytes"] // u["part_bytes"])


def part_len(u, n: int) -> int:
    """The length part `n` must have: `part_bytes`, the last one the remainder."""
    return u["part_bytes"] if n < part_count(u) - 1 else u["bytes"] - u["part_bytes"] * (part_count(u) - 1)


def upload_start_error(b) -> str | None:
    if not isinstance(b, dict):
        return "expected an object"
    n = b.get("bytes")
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        return "bytes: a positive integer"
    if not isinstance(b.get("sha256"), str) or not _SHA256.fullmatch(b["sha256"]):
        return "sha256: 64 lowercase hex"
    name = b.get("name")
    if not isinstance(name, str) or not name or len(name.encode()) > 255 or "/" in name or "\0" in name:
        return "name: a file name, at most 255 bytes"
    if not isinstance(b.get("type"), str) or not _MIME.fullmatch(b["type"].lower()):
        return "type: a media type"
    return None


def upload_start(con, handle: str, b: dict) -> dict:
    row = {"id": secrets.token_hex(12), "handle": handle, "bytes": b["bytes"], "sha256": b["sha256"],
           "filename": b["name"], "mime": b["type"].lower(), "part_bytes": part_bytes(),
           "expires": int(time.time()) + UPLOAD_TTL}
    con.execute("INSERT INTO ingest_uploads(id, handle, bytes, sha256, filename, mime, part_bytes, expires) "
                "VALUES (:id,:handle,:bytes,:sha256,:filename,:mime,:part_bytes,:expires)", row)
    parts_dir(row["id"]).mkdir(mode=0o700)
    return row


def upload_get(con, handle: str, uid: str):
    """The person's live upload, else None: another person's and an expired one are the same."""
    return con.execute("SELECT * FROM ingest_uploads WHERE id=? AND handle=? AND expires>?",
                       (uid, handle, int(time.time()))).fetchone()


def received(u) -> list[int]:
    d = parts_dir(u["id"])
    return sorted(int(p.name) for p in d.iterdir() if p.name.isdigit()) if d.is_dir() else []


def upload_view(u) -> dict:
    return {"bytes": u["bytes"], "part_bytes": u["part_bytes"], "received": received(u),
            "expires": datetime.datetime.fromtimestamp(u["expires"], datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


class _Joined:
    """The parts in order as one file object, for spool_file to copy and hash 1 MB at a time."""
    def __init__(self, paths):
        self.paths, self.f = list(paths), None

    def read(self, n: int) -> bytes:
        while True:
            if self.f is None:
                if not self.paths:
                    return b""
                self.f = open(self.paths.pop(0), "rb")
            block = self.f.read(n)
            if block:
                return block
            self.f.close()
            self.f = None


def upload_join(u):
    return _Joined(parts_dir(u["id"]) / str(n) for n in range(part_count(u)))


def upload_drop(con, uid: str) -> None:
    import shutil
    con.execute("DELETE FROM ingest_uploads WHERE id=?", (uid,))
    shutil.rmtree(parts_dir(uid), ignore_errors=True)


def drop_expired_uploads(con, now: float | None = None) -> int:
    """An upload not completed in its day goes with its parts, and so does a parts directory
    with no row an hour on (a crash between the insert and the commit; younger ones may be an
    upload_start whose row is not committed yet)."""
    import shutil
    cut = int(time.time() if now is None else now)
    old = [r["id"] for r in con.execute("SELECT id FROM ingest_uploads WHERE expires<=?", (cut,))]
    for uid in old:
        upload_drop(con, uid)
    live = {r["id"] for r in con.execute("SELECT id FROM ingest_uploads")}
    for d in parts_dir().iterdir():
        if d.name not in live and d.stat().st_mtime < cut - 3600:
            shutil.rmtree(d, ignore_errors=True)
    return len(old)


def tick(issue: Issue) -> None:
    try:
        con = db.connect(create=False)
    except Exception:
        return
    try:
        retry_due(con, issue)
        poll_events(con, issue)
        retry_waiting(con, issue)
        retention(con)
        drop_unsent(con)
        drop_expired_uploads(con)
        diag_prune()
    finally:
        con.close()
