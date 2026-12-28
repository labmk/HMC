"""S5 routing (HMC#10, docs/architecture.md) against the vendored mock's demo app, which is
the reference behaviour of contract 1.8 (hmkit spec.md §11). The demo verifies tokens signed
with the mock's published test key, so these tests mint with that key instead of HMC's."""
import hashlib
import io
import html
import json
import re
import secrets
import sys
import time

import pytest

from app import attention, db, routing
from conftest import ADMIN, ROOT, login, section

sys.path.insert(0, str(ROOT / "vendor/hmkit/tools"))
import hmtoken  # noqa: E402

SEED = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")


@pytest.fixture
def con(tmp_path, monkeypatch, mock_hmc):
    from app import config
    monkeypatch.setattr(config, "DATA", tmp_path)
    db.init()
    c = db.connect()
    doc = json.loads(__import__("urllib.request").request.urlopen(f"{mock_hmc}/demo/.well-known/hm-app.json").read())
    for app, d in (("demo", doc), ("art", {**doc, "app": "art"})):
        c.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                  "VALUES (?,?,?,?,?, 'enrolled', '{}', 0)", (app, app.title(), f"{mock_hmc}/demo/", f"/{app}", json.dumps(d)))
        for who in ("alice", "bob", ADMIN):
            c.execute("INSERT INTO access(app, handle, level, at) VALUES (?,?, 'user', 0)", (app, who))
    yield c
    c.close()


@pytest.fixture
def issue(mock_hmc):
    return lambda sub: hmtoken.issue(SEED, "mock-1", "hmc", mock_hmc, sub)


def note(text=None):
    return (text or f"note {secrets.token_hex(6)}").encode()


def test_send_delivers_dedupes_refuses_and_drops_the_spool(con, issue):
    data = note()
    sp = routing.spool(con, "alice", "n.txt", "text/plain", data)
    [rid] = routing.send(con, issue, "alice", sp["id"], [{"app": "demo", "hint": "note"}])
    r = con.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    assert (r["result"], r["via"], r["uri"].startswith("hm://demo/note/")) == ("delivered", "upload", True)
    assert r["sha256"] and r["spool"] is None
    assert not (routing.spool_dir() / sp["id"]).exists()          # never kept past the answer
    sp2 = routing.spool(con, "alice", "n.txt", "text/plain", data)
    [rid2] = routing.send(con, issue, "alice", sp2["id"], [{"app": "demo"}])
    assert con.execute("SELECT result, uri FROM receipts WHERE id=?", (rid2,)).fetchone()[:] == ("duplicate", r["uri"])
    sp3 = routing.spool(con, "alice", "x.pdf", "application/pdf", b"%PDF")
    [rid3] = routing.send(con, issue, "alice", sp3["id"], [{"app": "demo"}])
    got = con.execute("SELECT result, detail FROM receipts WHERE id=?", (rid3,)).fetchone()
    assert got["result"] == "refused" and got["detail"].startswith("HTTP 415")


def _set_cap(con, app, n):
    doc = json.loads(con.execute("SELECT contract FROM apps WHERE app=?", (app,)).fetchone()["contract"])
    doc["ingest"]["max_bytes"] = n
    con.execute("UPDATE apps SET contract=? WHERE app=?", (json.dumps(doc), app))


def test_a_file_over_the_apps_declared_ceiling_is_refused_in_words(con, issue):
    """HMC#259: hmfoto declared 90 MB and the phone saw only "HTTP 413" after the whole video
    had crossed the LAN. HMC reads the ceiling from the contract and says so, without sending."""
    _set_cap(con, "demo", 1 << 20)
    assert [t["max_bytes"] for t in routing.targets(con, "alice", "text/plain") if t["app"] == "demo"] == [1 << 20]
    sp = routing.spool(con, "alice", "big.txt", "text/plain", b"x" * (3 << 20))
    [rid] = routing.send(con, issue, "alice", sp["id"], [{"app": "demo", "hint": "note"}])
    got = con.execute("SELECT result, detail FROM receipts WHERE id=?", (rid,)).fetchone()
    assert got["result"] == "refused" and got["detail"] == "3.0 MB is over Demo's limit of 1.0 MB"
    assert not (routing.spool_dir() / sp["id"]).exists()


def test_preselect_follows_workflows_accepts_and_grants(con):
    assert routing.save_workflows(con, ADMIN, [
        {"label": "notes", "mime": "text/*", "targets": [{"app": "demo", "hint": "note"}]},
        {"label": "scans", "filename": r"^scan_", "targets": [{"app": "art"}]},
        {"label": "bad", "filename": "(", "targets": [{"app": "art"}]}]).startswith("workflow 3")
    assert routing.save_workflows(con, ADMIN, [
        {"label": "notes", "mime": "text/*", "targets": [{"app": "demo", "hint": "note"}]},
        {"label": "scans", "filename": r"^scan_", "targets": [{"app": "art"}]},
        {"label": "canon", "camera": "Canon", "targets": [{"app": "art"}]}]) is None
    pick = lambda name, mime, data=b"x", who="alice": [t["app"] for t in routing.preselect(con, who, name, mime, data)]
    assert pick("a.txt", "text/plain") == ["demo"]
    assert pick("scan_1.txt", "text/plain") == ["demo", "art"]
    assert pick("scan_1.pdf", "application/pdf") == []               # neither accepts a PDF
    con.execute("UPDATE access SET level='off' WHERE app='art' AND handle='bob'")
    assert pick("scan_1.txt", "text/plain", who="bob") == ["demo"]   # no grant, no target
    assert pick("p.jpg", "image/jpeg", jpeg_with_camera("Canon", "EOS R6")) == ["art"]
    assert pick("p.jpg", "image/jpeg", jpeg_with_camera("Apple", "iPhone")) == []


def jpeg_with_camera(make: str, model: str) -> bytes:
    import struct
    vals = [make.encode() + b"\0", model.encode() + b"\0"]
    off = 8 + 2 + 12 * 2 + 4
    ifd, blob = struct.pack("<H", 2), b""
    for tag, v in zip((0x010F, 0x0110), vals):
        ifd += struct.pack("<HHII", tag, 2, len(v), off + len(blob))
        blob += v
    tiff = b"II*\0" + struct.pack("<I", 8) + ifd + b"\0\0\0\0" + blob
    app1 = b"Exif\0\0" + tiff
    return b"\xff\xd8\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + b"\xff\xda\0\x02\xff\xd9"


def test_exif_camera_reads_make_and_model():
    assert routing.exif_camera(jpeg_with_camera("Canon", "EOS R6")) == "Canon EOS R6"
    assert routing.exif_camera(b"\xff\xd8\xff\xda") == ""
    assert routing.exif_camera(b"not a jpeg") == ""


def test_a_down_app_is_retried_then_failed_with_an_attention_item(con, issue):
    con.execute("UPDATE apps SET upstream='http://127.0.0.1:9/' WHERE app='art'")
    sp = routing.spool(con, "alice", "n.txt", "text/plain", note())
    [rid] = routing.send(con, issue, "alice", sp["id"], [{"app": "art"}])
    r = con.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    assert (r["result"], r["attempts"]) == ("pending", 1) and r["next_try"] > time.time()
    assert (routing.spool_dir() / sp["id"]).exists()                # kept while a target is pending
    now = time.time()
    for k in range(2):
        now += 3600
        routing.retry_due(con, issue, now)
    r = con.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    assert (r["result"], r["attempts"]) == ("failed", 3)
    assert not (routing.spool_dir() / sp["id"]).exists()
    assert "uploads:alice" in [i["key"] for i in attention.items(con)]


def test_a_receipt_never_attempted_is_picked_up_by_the_sweep(con, issue):
    sp = routing.spool(con, "alice", "n.txt", "text/plain", note())
    cur = con.execute("INSERT INTO receipts(at, handle, sha256, filename, app, via, result, spool, bytes, changed) "
                      "VALUES (?,?,?,?,?,?,'pending',?,?,?)", (int(time.time()), "alice", sp["sha256"], "n.txt",
                                                               "art", "upload", sp["id"], sp["size"], int(time.time())))
    rid = cur.lastrowid
    assert routing.retry_due(con, issue) == 0                       # may still be in its first attempt
    routing.retry_due(con, issue, time.time() + routing.ORPHAN_AFTER + 1)
    assert con.execute("SELECT result FROM receipts WHERE id=?", (rid,)).fetchone()[0] == "delivered"
    assert not (routing.spool_dir() / sp["id"]).exists()


def readiness(rs, threshold, model="siglip2-vit-b16", precisions=(0.97, 0.96)):
    return {"ruleset": rs, "model": model, "method": "combined", "threshold": threshold,
            "measured_at": int(time.time()), "source_count": 103,
            "estimates": [{"name": f"e{i}", "precision": p, "recall": 0.7, "n": 97} for i, p in enumerate(precisions)]}



def install_measurement(con, actor, record):
    """Synthetic completed-job fixture; integration tests exercise the real worker.

    Legacy routing tests need a known threshold to test copying, not a fabricated
    successful import through the production failure-only fallback gate.
    """
    from app import jobs
    rs = routing.get_ruleset(con, record['ruleset'])
    jid = jobs.enqueue(con, 'measure', rs['id'], actor, {'revision': rs['revision']})
    value = {**record, 'revision': rs['revision'], 'job_id': jid,
             'basis': {rs['id']: {'model': record['model'], 'method': 'zero-shot', 'scales': {}}}}
    con.execute("UPDATE jobs SET state='succeeded', result=? WHERE id=?", (json.dumps(value), jid))
    con.execute("UPDATE rulesets SET readiness=?,threshold=?,state='Trying',enabled=1 WHERE id=?",
                (json.dumps(value), record['threshold'], rs['id']))
    if routing.ready(routing.get_ruleset(con, rs['id'])):
        assert routing.start_copying(con, actor, rs['id'], rs['revision'], jid) is None
    return None

def test_auto_route_copies_only_when_ready(con, issue):
    rs = {"id": "art", "label": "Art", "source": "demo", "target": "art", "prompts": ["apples paintings"]}
    assert routing.save_ruleset(con, ADMIN, rs) is None
    send = lambda: routing.send(con, issue, "alice", routing.spool(
        con, "alice", "n.txt", "text/plain", note(f"apples paintings {secrets.token_hex(4)}"))["id"], [{"app": "demo"}])
    copies = lambda rid: con.execute("SELECT via, app FROM receipts WHERE parent=?", (rid,)).fetchall()
    # enabled, no measurement: scored and logged, never copied
    [rid] = send()
    assert copies(rid) == []
    assert con.execute("SELECT COUNT(*) FROM audit WHERE action='route.scored'").fetchone()[0] == 1
    # one estimate passing is not ready (food on 97 items)
    assert install_measurement(con, ADMIN, readiness("art", 0.1, precisions=(0.99,))) is None
    assert not routing.rulesets(con)[0]["ready"]
    [rid] = send()
    assert copies(rid) == []
    # ready, and the score is above threshold: copied to the target as the same person
    assert install_measurement(con, ADMIN, readiness("art", 0.1)) is None
    assert routing.rulesets(con)[0]["ready"]
    [rid] = send()
    assert [tuple(c) for c in copies(rid)] == [("auto", "art")]
    # ready but the threshold is above the score: nothing
    assert install_measurement(con, ADMIN, readiness("art", 0.9)) is None
    [rid] = send()
    assert copies(rid) == []


def test_a_model_change_stops_a_ruleset_until_measured_again(con, issue):
    routing.save_ruleset(con, ADMIN, {"id": "art", "source": "demo", "target": "art", "prompts": ["apples"]})
    install_measurement(con, ADMIN, readiness("art", 0.0, model="clip-old"))
    assert routing.rulesets(con)[0]["ready"]
    sp = routing.spool(con, "alice", "n.txt", "text/plain", note(f"apples {secrets.token_hex(4)}"))
    [rid] = routing.send(con, issue, "alice", sp["id"], [{"app": "demo"}])
    assert con.execute("SELECT COUNT(*) FROM receipts WHERE parent=?", (rid,)).fetchone()[0] == 0
    rs = routing.rulesets(con)[0]
    assert not rs["ready"] and "clip-old" in rs["readiness"]["stale"]
    item = next(i for i in attention.items(con) if i["key"] == "ruleset:art")
    assert (item["status"], item["subject"].startswith("Ruleset ")) == ("Stopped copying", True)   # HMC#332
    assert "clip-old" in item["reason"] and item["facts"][0]["label"] == "Source"


def test_coupling_group_copies_only_the_best(con, issue):
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "SELECT 'food', 'Food', upstream, '/food', contract, state, gate, 0 FROM apps WHERE app='art'")
    con.execute("INSERT INTO access(app, handle, level, at) VALUES ('food', 'alice', 'user', 0)")
    for rid_, target, prompts in (("art", "art", ["apples paintings oil"]), ("food", "food", ["apples"])):
        routing.save_ruleset(con, ADMIN, {"id": rid_, "source": "demo", "target": target, "prompts": prompts,
                                          "coupling": "pictures"})
        install_measurement(con, ADMIN, readiness(rid_, -1.0))
    sp = routing.spool(con, "alice", "n.txt", "text/plain", note(f"apples {secrets.token_hex(4)}"))
    [rid] = routing.send(con, issue, "alice", sp["id"], [{"app": "demo"}])
    assert [r["app"] for r in con.execute("SELECT app FROM receipts WHERE parent=?", (rid,))] == ["food"]


def test_readiness_import_is_validated():
    assert routing.readiness_errors({"ruleset": "art"})
    assert not routing.readiness_errors(readiness("art", 1.3))


def test_events_become_receipts_once_and_own_deliveries_are_matched(con, issue):
    sp = routing.spool(con, "alice", "n.txt", "text/plain", note())
    [rid] = routing.send(con, issue, "alice", sp["id"], [{"app": "demo"}])
    uri = con.execute("SELECT uri FROM receipts WHERE id=?", (rid,)).fetchone()[0]
    first = routing.poll_events(con, issue, [__import__("app").registry.get(con, "demo")])
    assert first >= 1                                     # the demo's own-UI note, at least
    assert con.execute("SELECT COUNT(*) FROM receipts WHERE uri=?", (uri,)).fetchone()[0] == 1
    assert con.execute("SELECT via FROM receipts WHERE event='e1' AND app='demo'").fetchone()[0] == "ui"
    assert routing.poll_events(con, issue, [__import__("app").registry.get(con, "demo")]) == 0   # from the cursor
    # an undo made in the app arrives as a removed event and marks the receipt
    status, _ = routing._call("DELETE", f"{routing.route(__import__('app').registry.get(con, 'demo'), 'resolve')}"
                              f"?uri={uri}", issue("alice"))
    assert status == 204
    routing.poll_events(con, issue, [__import__("app").registry.get(con, "demo")])
    assert con.execute("SELECT result FROM receipts WHERE id=?", (rid,)).fetchone()[0] == "undone"


def _ev(i, via, type_="added", uri="hm://demo/note/9"):
    return {"id": i, "at": 1, "type": type_, "sha256": None, "person": "alice", "via": via,
            "from": {"app": "demo", "uri": uri, "label": "n"}}


def test_an_event_another_poll_recorded_meanwhile_is_left_to_it(con):
    """Two phones sending at once both polled the feed: both looked before either wrote, and the
    second insert failed the whole send with a 500."""
    assert routing._event(con, "demo", _ev("twice", "ui")) == 1

    class Late:                                   # this poll looked before the other one wrote
        def execute(self, sql, *args):
            if sql.startswith("SELECT 1 FROM receipts WHERE app=? AND event=?"):
                return con.execute("SELECT 1 WHERE 0")
            return con.execute(sql, *args)
    assert routing._event(Late(), "demo", _ev("twice", "ui")) == 0
    assert con.execute("SELECT COUNT(*) FROM receipts WHERE event='twice'").fetchone()[0] == 1


def test_an_added_event_of_a_classify_source_is_routed_but_not_a_removal_or_ingest(con, issue, monkeypatch):
    """Contract 1.62: an archive receives most documents by bot and mail, so its own intake is
    scored like a delivery of HMC's. `mail` is recorded as `mail`."""
    asked = []
    monkeypatch.setattr(routing, "auto_route", lambda c, iss, rid: asked.append(rid) or [])
    got = {}
    for via in ("ui", "bot", "mail"):
        assert routing._event(con, "demo", _ev(f"a-{via}", via), issue, True) == 1
        got[via] = con.execute("SELECT id, via, result FROM receipts WHERE event=?", (f"a-{via}",)).fetchone()
    assert [(r["via"], r["result"]) for r in got.values()] == [("ui", "added"), ("bot", "added"), ("mail", "added")]
    assert asked == [r["id"] for r in got.values()]
    asked.clear()
    assert routing._event(con, "demo", _ev("r-bot", "bot", "removed"), issue, True) == 1       # a removal
    assert routing._event(con, "demo", _ev("i-1", "ingest", uri="hm://demo/note/77"), issue, True) == 1   # HMC's own, unmatched
    assert con.execute("SELECT via FROM receipts WHERE event='i-1'").fetchone()[0] == "ingest"
    assert routing._event(con, "demo", _ev("m-1", "mail"), issue, False) == 1                  # source without classify
    assert routing._event(con, "demo", _ev("x-1", "carrier-pigeon"), issue, True) == 1         # unknown via is `ui`, then routed
    assert asked == [con.execute("SELECT id FROM receipts WHERE event='x-1'").fetchone()[0]]
    assert con.execute("SELECT via FROM receipts WHERE event='x-1'").fetchone()[0] == "ui"
    # a failing scorer never stops the feed
    monkeypatch.setattr(routing, "auto_route", lambda *a: 1 / 0)
    assert routing._event(con, "demo", _ev("boom", "mail"), issue, True) == 1
    assert con.execute("SELECT COUNT(*) FROM audit WHERE action='route.event'").fetchone()[0] == 1


def test_polling_a_classify_source_scores_the_apps_own_items(con, issue):
    """The demo declares classify and its feed has an own-UI note (e1): with a ruleset on it the
    note is scored (route.scored) and, with no bytes in HMC to send, nothing is copied."""
    routing.save_ruleset(con, ADMIN, {"id": "art", "source": "demo", "target": "art", "prompts": ["apples"]})
    assert routing.poll_events(con, issue, [__import__("app").registry.get(con, "demo")]) >= 1
    rid = con.execute("SELECT id FROM receipts WHERE app='demo' AND event='e1'").fetchone()[0]
    assert con.execute("SELECT COUNT(*) FROM audit WHERE action='route.scored' AND detail LIKE ?",
                       (f'%"receipt": {rid}%',)).fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM receipts WHERE parent=?", (rid,)).fetchone()[0] == 0


# --- contract 1.63: copying an app's own intake through its `file` route -----------

def _own_item(con, issue, text="apples paintings of the household"):
    """An item the demo holds that HMC never spooled: its uri and sha, as an event would name them."""
    sp = routing.spool(con, "alice", "own.txt", "text/plain", note(f"{text} {secrets.token_hex(4)}"))
    [rid] = routing.send(con, issue, "alice", sp["id"], [{"app": "demo"}])
    r = con.execute("SELECT uri, sha256 FROM receipts WHERE id=?", (rid,)).fetchone()
    return r["uri"], r["sha256"]


def _live_art(con):
    routing.save_ruleset(con, ADMIN, {"id": "art", "source": "demo", "target": "art", "prompts": ["apples paintings"]})
    assert install_measurement(con, ADMIN, readiness("art", 0.1)) is None
    assert routing.rulesets(con)[0]["state"] == "Live"


def _event_of(con, issue, uri, sha, eid="own-1"):
    assert routing._event(con, "demo", {**_ev(eid, "bot", uri=uri), "sha256": sha}, issue, True) == 1
    return con.execute("SELECT id FROM receipts WHERE event=?", (eid,)).fetchone()[0]


def _no_spool(con):
    assert con.execute("SELECT COUNT(*) FROM ingest_spool").fetchone()[0] == 0
    assert not list(routing.spool_dir().iterdir())


def test_a_live_rule_copies_an_own_intake_item_through_the_file_route(con, issue, monkeypatch):
    """Contract 1.63: the event receipt holds no bytes, so they are read from the source once
    (two rules picking the item share the read), sent as an auto copy of the event receipt and dropped."""
    uri, sha = _own_item(con, issue)
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "SELECT 'food', 'Food', upstream, '/food', contract, state, gate, 0 FROM apps WHERE app='art'")
    con.execute("INSERT INTO access(app, handle, level, at) VALUES ('food', 'alice', 'user', 0)")
    for rid_, target in (("art", "art"), ("food", "food")):
        routing.save_ruleset(con, ADMIN, {"id": rid_, "source": "demo", "target": target, "prompts": ["apples paintings"]})
        assert install_measurement(con, ADMIN, readiness(rid_, 0.1)) is None
    reads = []
    real = routing._fetch_item
    monkeypatch.setattr(routing, "_fetch_item", lambda *a: reads.append(1) or real(*a))
    ev = _event_of(con, issue, uri, sha)
    assert len(reads) == 1
    kids = con.execute("SELECT app, via, result, rule_id, sha256, filename FROM receipts WHERE parent=? ORDER BY app", (ev,)).fetchall()
    assert [(k["app"], k["via"], k["rule_id"]) for k in kids] == [("art", "auto", "art"), ("food", "auto", "food")]
    assert all(k["result"] in ("delivered", "duplicate") and k["sha256"] == sha and k["filename"] == "own.txt" for k in kids)
    _no_spool(con)
    audits = con.execute("SELECT detail FROM audit WHERE action='route.scored'").fetchall()
    assert any('"copied": true' in a[0] for a in audits)


def test_a_file_whose_sha256_is_not_the_events_is_skipped_and_audited(con, issue):
    uri, sha = _own_item(con, issue)
    _live_art(con)
    ev = _event_of(con, issue, uri, "0" * 64)
    assert con.execute("SELECT COUNT(*) FROM receipts WHERE parent=?", (ev,)).fetchone()[0] == 0
    assert con.execute("SELECT detail FROM audit WHERE action='route.file' AND target=?", (uri,)).fetchone()[0] == "sha256 differs from the event"
    _no_spool(con)


def test_a_file_whose_header_digest_is_not_its_bytes_is_skipped_and_audited(con, issue, monkeypatch):
    uri, sha = _own_item(con, issue)
    _live_art(con)
    real = routing.urllib.request.urlopen

    class Lying:
        def __init__(self, r): self.r, self.headers = r, {**dict(r.headers), "X-HM-Sha256": "f" * 64}
        def __enter__(self): return self
        def __exit__(self, *a): self.r.close()
        def read(self, n=-1): return self.r.read(n)
    monkeypatch.setattr(routing.urllib.request, "urlopen", lambda req, timeout=None: (Lying if '/file' in req.full_url else lambda x: x)(real(req, timeout=timeout)))
    ev = _event_of(con, issue, uri, sha)
    assert con.execute("SELECT COUNT(*) FROM receipts WHERE parent=?", (ev,)).fetchone()[0] == 0
    assert con.execute("SELECT detail FROM audit WHERE action='route.file'").fetchone()[0] == "sha256 differs from the header"
    _no_spool(con)


def test_a_source_without_a_file_route_is_scored_and_not_copied(con, issue):
    uri, sha = _own_item(con, issue)
    _live_art(con)
    doc = json.loads(con.execute("SELECT contract FROM apps WHERE app='demo'").fetchone()[0])
    del doc["file"]
    con.execute("UPDATE apps SET contract=? WHERE app='demo'", (json.dumps(doc),))
    ev = _event_of(con, issue, uri, sha)
    assert con.execute("SELECT COUNT(*) FROM receipts WHERE parent=?", (ev,)).fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM audit WHERE action='route.file'").fetchone()[0] == 0
    assert '"copied": false' in con.execute("SELECT detail FROM audit WHERE action='route.scored' AND target=?", (uri,)).fetchone()[0]
    _no_spool(con)


def test_the_file_read_is_bounded_by_the_size_limit(con, issue, monkeypatch):
    """Over the limit by its Content-Length (not read at all), and over it with no length (cut off)."""
    uri, sha = _own_item(con, issue)
    _live_art(con)
    monkeypatch.setattr(routing, "max_bytes", lambda: 8)
    assert uri and _event_of(con, issue, uri, sha, "big-1")
    assert con.execute("SELECT detail FROM audit WHERE action='route.file'").fetchone()[0].startswith("over ")
    real = routing.urllib.request.urlopen

    class Unsized:
        def __init__(self, r): self.r = r; self.headers = {k: v for k, v in dict(r.headers).items() if k.lower() != "content-length"}
        def __enter__(self): return self
        def __exit__(self, *a): self.r.close()
        def read(self, n=-1): return self.r.read(n)
    monkeypatch.setattr(routing.urllib.request, "urlopen", lambda req, timeout=None: (Unsized if '/file' in req.full_url else lambda x: x)(real(req, timeout=timeout)))
    ev = _event_of(con, issue, uri, sha, "big-2")
    assert con.execute("SELECT COUNT(*) FROM audit WHERE action='route.file'").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM receipts WHERE parent IN (SELECT id FROM receipts WHERE event LIKE 'big-%')").fetchone()[0] == 0
    _no_spool(con)


def test_a_classify_app_may_declare_embed_text_alone():
    """Contract 1.62: classify comes with embed.text as well as embed.image, and with neither it fails."""
    from app import measure
    errs = measure._contract.routing_doc_errors
    base = {"contract": "1.62", "app": "xy", "version": "1.0.0", "health": "h", "classify": "c", "entities": ["doc"]}
    assert errs({**base, "ai": {"purposes": ["embed.text"]}}) == []
    assert errs({**base, "ai": {"purposes": ["embed.image"]}}) == []
    assert errs({**base, "ai": {"purposes": ["ocr"]}})


def test_undoing_an_own_ui_receipt_leaves_no_second_receipt(con, issue):
    """HMC's undo of a receipt that came from the app's feed comes back as a `removed`
    event `via: ingest`; it marks that receipt, never a new one."""
    demo = __import__("app").registry.get(con, "demo")
    routing.poll_events(con, issue, [demo])
    rid, uri = con.execute("SELECT id, uri FROM receipts WHERE app='demo' AND via='ui' AND result='added' "
                           "ORDER BY id LIMIT 1").fetchone()
    handle = con.execute("SELECT handle FROM receipts WHERE id=?", (rid,)).fetchone()[0]
    st, _ = routing.undo(con, issue, handle, rid, admin=True)
    routing.poll_events(con, issue, [demo])
    assert con.execute("SELECT COUNT(*) FROM receipts WHERE uri=?", (uri,)).fetchone()[0] == 1
    assert con.execute("SELECT result FROM receipts WHERE id=?", (rid,)).fetchone()[0] == "undone"


def test_receipts_retention(con, monkeypatch):
    con.execute("INSERT INTO receipts(at, handle, app, via, result) VALUES (?, 'a', 'demo', 'ui', 'added')", (100,))
    assert routing.retention(con) == 0                    # 0 = forever, the default
    monkeypatch.setattr(routing.settings, "get", lambda k, con=None: "30" if k == "routing.retention_days" else "200")
    assert routing.retention(con) == 1


# --- the API, as a signed-in person ---------------------------------------------

@pytest.fixture
def api(admin, mock_hmc, monkeypatch, issue):
    from app import web
    monkeypatch.setattr(web, "_issue", issue)
    c = db.connect()
    doc = json.loads(__import__("urllib.request").request.urlopen(f"{mock_hmc}/demo/.well-known/hm-app.json").read())
    c.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
              "VALUES ('demo', 'Demo', ?, '/demo', ?, 'enrolled', '{}', 0)", (f"{mock_hmc}/demo/", json.dumps(doc)))
    c.execute("INSERT INTO access(app, handle, level, at) VALUES ('demo', ?, 'user', 0)", (ADMIN,))
    c.close()
    return admin


def _destination():
    """A rule's destination beside `demo`: one into its own source needs a label hint (HMC#439)."""
    c = db.connect()
    c.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
              "SELECT 'art', 'Art', upstream, '/art', contract, state, gate, 0 FROM apps WHERE app='demo'")
    c.execute("INSERT INTO access(app, handle, level, at) VALUES ('art', ?, 'user', 0)", (ADMIN,))
    c.commit()
    c.close()


def test_api_upload_confirm_receipts_resolve_search_undo(api):
    files = {"file": ("plums.txt", io.BytesIO(note(f"plums {secrets.token_hex(4)}")), "text/plain")}
    r = api.post("/_hmc/api/ingest", files=files)
    assert r.status_code == 201, r.text
    up = r.json()
    assert [t["app"] for t in up["targets"]] == ["demo"] and up["preselected"] == []
    assert api.post(f"/_hmc/api/ingest/{up['spool']}/send", json={"targets": [{"app": "nope"}]}).status_code == 400
    r = api.post(f"/_hmc/api/ingest/{up['spool']}/send", json={"targets": [{"app": "demo", "hint": "note"}]})
    assert r.status_code == 200, r.text
    [rec] = r.json()["receipts"]
    assert rec["result"] == "delivered"
    assert [x["id"] for x in api.get("/_hmc/api/receipts").json()["receipts"]][:1] == [rec["id"]]
    res = api.get("/_hmc/api/resolve", params={"uri": rec["uri"]}).json()
    assert res["app"] == "demo" and res["url"].startswith("/demo/notes/")
    assert api.get("/_hmc/api/resolve", params={"uri": "hm://nope/note/1"}).status_code == 404
    found = api.get("/_hmc/api/search", params={"q": "plums"}).json()["apps"]
    assert found[0]["status"] == "ok" and rec["uri"] in [x["from"]["uri"] for x in found[0]["rows"]]
    assert api.get("/_hmc/api/search", params={"q": ""}).status_code == 400
    assert api.post(f"/_hmc/api/receipts/{rec['id']}/undo").json() == {"result": "undone"}
    assert api.post(f"/_hmc/api/receipts/{rec['id']}/undo").status_code == 409


def test_a_target_names_the_item_it_files_into(api):
    """contract 1.26: `into` per target, checked for its app and a declared kind, passed on;
    the app's 404 for an item that is not the person's is a refused receipt, never retried."""
    def stage(body):
        r = api.post("/_hmc/api/ingest", files={"file": ("t.txt", io.BytesIO(note(body)), "text/plain")})
        assert r.status_code == 201, r.text
        return r.json()
    up = stage("into a trip")
    assert up["targets"][0]["into"] == ["trip"]
    send = lambda sp, into: api.post(f"/_hmc/api/ingest/{sp}/send", json={"targets": [{"app": "demo", "into": into}]})
    for bad in ("hm://other/trip/t1", "hm://demo/place/c1", "trip/t1", 7):
        assert send(up["spool"], bad).status_code == 400, bad
    r = send(up["spool"], "hm://demo/trip/t1")
    assert r.status_code == 200 and r.json()["receipts"][0]["result"] == "delivered"
    c = db.connect()
    assert c.execute("SELECT into_uri FROM receipts WHERE id=?", (r.json()["receipts"][0]["id"],)).fetchone()[0] \
        == "hm://demo/trip/t1"
    c.close()
    up = stage("into a trip that is not there")
    [rec] = send(up["spool"], "hm://demo/trip/t9").json()["receipts"]
    assert rec["result"] == "refused" and "404" in rec["detail"]
    # Sent at once too, and "auto" names none.
    r = api.post("/_hmc/api/ingest", files={"file": ("a.txt", io.BytesIO(note()), "text/plain")},
                 data={"targets": json.dumps([{"app": "demo", "into": "hm://demo/trip/t2"}])})
    assert r.status_code == 200 and r.json()["receipts"][0]["result"] == "delivered"


def test_a_files_date_is_kept_and_sent_to_every_target(api, monkeypatch):
    """contract 1.55 (hmobile#193): `taken` is checked, kept with the spool and sent on; a
    malformed one is 400 before anything is spooled."""
    sent = []
    real = routing.multipart_file
    monkeypatch.setattr(routing, "multipart_file", lambda fields, *a: sent.append(fields) or real(fields, *a))
    up = lambda **data: api.post("/_hmc/api/ingest", data=data,
                                 files={"file": ("t.txt", io.BytesIO(note("dated")), "text/plain")})
    for bad in ("23/03/2020", "2020-02-30T10:00:00", "2020-03-23T15:40:36+1"):
        assert up(taken=bad).status_code == 400, bad
    r = up(taken="2020-03-23T15:40:36+01:00")
    assert r.status_code == 201, r.text
    r = api.post(f"/_hmc/api/ingest/{r.json()['spool']}/send", json={"targets": [{"app": "demo"}]})
    assert r.status_code == 200 and r.json()["receipts"][0]["result"] == "delivered"
    assert sent[-1]["taken"] == "2020-03-23T15:40:36+01:00"
    r = api.post("/_hmc/api/ingest", data={"targets": json.dumps([{"app": "demo"}])},
                 files={"file": ("u.txt", io.BytesIO(note("undated")), "text/plain")})
    assert r.status_code == 200 and sent[-1]["taken"] is None


def test_an_overwrite_is_sent_and_its_undo_restores(api, monkeypatch):
    """contract 1.56 (hmkit#484): `place` and the overwrite flags are checked, kept and sent; a
    duplicate the overwrite changed is delivered, and its undo sends `restore=1`, so the item stays."""
    sent, calls = [], []
    real, call = routing.multipart_file, routing._call
    monkeypatch.setattr(routing, "multipart_file", lambda fields, *a: sent.append(fields) or real(fields, *a))
    monkeypatch.setattr(routing, "_call", lambda m, url, *a, **k: calls.append((m, url)) or call(m, url, *a, **k))
    body = note("overwritten")
    up = lambda **data: api.post("/_hmc/api/ingest", data={"targets": json.dumps([{"app": "demo"}]), **data},
                                 files={"file": ("o.txt", io.BytesIO(body), "text/plain")})
    for bad in ({"place": "91,10"}, {"place": "48.8,"}, {"overwrite": "yes"}, {"overwrite_manual": "1"}):
        assert up(**bad).status_code == 400, bad
    first = up(taken="2020-03-23T15:40:36", place="48.8566,2.3522").json()["receipts"][0]
    assert first["result"] == "delivered" and sent[-1]["place"] == "48.8566,2.3522"
    assert up(taken="2019-01-02T03:04:05").json()["receipts"][0]["result"] == "duplicate"
    fix = up(taken="2019-01-02T03:04:05", overwrite="1", overwrite_manual="1").json()["receipts"][0]
    assert fix["result"] == "delivered", fix
    assert sent[-1]["overwrite"] == "1" and sent[-1]["overwrite_manual"] == "1"
    assert api.post(f"/_hmc/api/receipts/{fix['id']}/undo").json() == {"result": "undone"}
    assert calls[-1][0] == "DELETE" and calls[-1][1].endswith("&restore=1")
    assert up().json()["receipts"][0]["result"] == "duplicate"   # the item is still there


def _into_only(c, app="demo"):
    doc = json.loads(c.execute("SELECT contract FROM apps WHERE app=?", (app,)).fetchone()[0])
    doc["ingest"]["into_only"] = True
    c.execute("UPDATE apps SET contract=? WHERE app=?", (json.dumps(doc), app))


def test_an_into_only_app_is_offered_but_never_chosen(api):
    """contract 1.31 (HMC#335): listed with `into_only`, left out of `automatic` and `auto`, a target
    without `into` is 400, one into its item is delivered, and it cannot be the default."""
    from app import settings
    c = db.connect()
    _into_only(c)
    with pytest.raises(ValueError, match="only into"):
        settings.put(c, ADMIN, "routing.default_app", "demo")
    c.close()
    r = api.post("/_hmc/api/ingest", files={"file": ("p.txt", io.BytesIO(note()), "text/plain")})
    up = r.json()
    assert up["automatic"] == [] and up["preselected"] == []
    assert up["targets"][0]["app"] == "demo" and up["targets"][0]["into_only"] is True
    send = lambda t: api.post(f"/_hmc/api/ingest/{up['spool']}/send", json={"targets": t})
    assert send("auto").status_code == 400
    assert send([{"app": "demo"}]).status_code == 400
    r = send([{"app": "demo", "into": "hm://demo/trip/t1"}])
    assert r.status_code == 200 and r.json()["receipts"][0]["result"] == "delivered"


def test_auto_and_workflows_pass_an_into_only_app_over(con):
    """The first-accepting fallback and a workflow naming it both skip it; the next app takes the file."""
    _into_only(con)
    assert {t["app"]: t.get("into_only") for t in routing.targets(con, "alice", "text/plain")} \
        == {"demo": True, "art": None}
    con.execute("INSERT INTO workflows(pos, label, mime, filename, camera, sender, targets, enabled) "
                "VALUES (0, 'notes', 'text/*', '', '', '', ?, 1)", (json.dumps([{"app": "demo"}]),))
    assert routing.preselect(con, "alice", "a.txt", "text/plain", b"x") == []
    assert routing.auto_picks(con, "alice", "a.txt", "text/plain", b"x") == [{"app": "art", "hint": None}]


def test_api_send_at_once_and_upload_limit(api, monkeypatch):
    r = api.post("/_hmc/api/ingest", files={"file": ("a.txt", io.BytesIO(note()), "text/plain")},
                 data={"targets": "demo:note"})
    assert r.status_code == 200 and r.json()["receipts"][0]["result"] == "delivered"
    monkeypatch.setattr(routing, "max_bytes", lambda: 10)
    r = api.post("/_hmc/api/ingest", files={"file": ("a.txt", io.BytesIO(b"x" * 11), "text/plain")})
    assert r.status_code == 413
    # Published, so a phone can hold a file back instead of sending it into a 413 (HMC#259).
    assert api.get("/_hmc/api/apps").json()["upload"] == {"max_bytes": 10, "hmc_max_bytes": 10,
                                                         "via_edge": False, "parts": True, "parts_above": 10}
    monkeypatch.setattr(routing, "max_bytes", lambda: 2048 << 20)
    up = api.get("/_hmc/api/apps", headers={"cf-ray": "8f00-AMS"}).json()["upload"]
    assert up["via_edge"] is True and up["max_bytes"] < 100 * 1000 * 1000 < up["hmc_max_bytes"]


def test_parts_above_is_the_upload_setting_on_every_path(api):
    """Contract 1.60 (HMC#488): one size, Settings > Upload's, whether or not HMC sees Cloudflare,
    and the part size an upload starts with; the web upload page reads the same value."""
    from app import settings
    plain = api.get("/_hmc/api/apps").json()["upload"]
    edge = api.get("/_hmc/api/apps", headers={"cf-ray": "8f00-AMS"}).json()["upload"]
    assert plain["parts_above"] == edge["parts_above"] == 64 << 20
    assert api.get("/_hmc/settings/upload", follow_redirects=False).headers["location"] == "/_hmc/routing"
    assert "Parts above, MB" in api.get("/_hmc/routing").text
    r = api.post("/_hmc/routing/settings", data={"routing.max_mb": "2048", "upload.part_mb": "96"})
    assert r.status_code == 400 and "Parts above, MB" in r.text and settings.get("upload.part_mb") == "64"
    r = api.post("/_hmc/routing/settings", data={"routing.max_mb": "2048", "upload.part_mb": "32"})
    assert r.status_code == 200 and "Saved." in r.text
    assert api.get("/_hmc/api/apps").json()["upload"]["parts_above"] == 32 << 20
    data = note("one part")
    assert _start(api, data).json()["part_bytes"] == 32 << 20
    assert f'data-parts-above={32 << 20}' in api.get("/_hmc/upload").text


def _start(api, data, **kw):
    b = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "name": "v.txt", "type": "text/plain", **kw}
    return api.post("/_hmc/api/ingest/uploads", json=b)


def _parts(api, uid, data, size, only=None):
    for n in (range(-(-len(data) // size)) if only is None else only):
        r = api.put(f"/_hmc/api/ingest/uploads/{uid}/parts/{n}", content=data[n * size:(n + 1) * size],
                    headers={"Content-Type": "application/octet-stream"})
        assert r.status_code == 204, r.text


def test_upload_in_parts_is_one_ingest(api, monkeypatch):
    """Contract 1.59 (hmkit#493): parts under the edge cap, joined into the ordinary ingest."""
    monkeypatch.setattr(routing, "part_bytes", lambda: 4)
    data = note("plums in parts")
    r = _start(api, data)
    assert r.status_code == 201 and r.json()["part_bytes"] == 4 and r.json()["expires"].endswith("Z"), r.text
    uid = r.json()["upload"]
    _parts(api, uid, data, 4, only=[3, 0, 2])                                    # any order
    r = api.post(f"/_hmc/api/ingest/uploads/{uid}/complete", json={"targets": [{"app": "demo", "hint": "note"}]})
    assert r.status_code == 409 and r.json()["missing"] == [1]
    assert api.get(f"/_hmc/api/ingest/uploads/{uid}").json()["received"] == [0, 2, 3]
    _parts(api, uid, data, 4, only=[1, 1])                                       # a resend replaces
    r = api.post(f"/_hmc/api/ingest/uploads/{uid}/complete",
                 json={"targets": [{"app": "demo", "hint": "note"}], "source": "cam/plums-1"})
    assert r.status_code == 200, r.text
    [rec] = r.json()["receipts"]
    assert rec["result"] == "delivered" and rec["sha256"] == hashlib.sha256(data).hexdigest() and rec["source"] == "cam/plums-1"
    assert api.get(f"/_hmc/api/ingest/uploads/{uid}").status_code == 404           # consumed
    assert not routing.parts_dir(uid).exists()
    assert _timing(rec["id"]).keys() == {"spooled", "start", "end"}               # HMC#506, no body stage


def _timing(rid: int) -> dict:
    con = db.connect()
    try:
        t = json.loads(con.execute("SELECT timing FROM receipts WHERE id=?", (rid,)).fetchone()[0])
    finally:
        con.close()
    stages = [t[k] for k in ("body", "spooled", "start", "end") if k in t]
    assert stages == sorted(stages) and all(isinstance(v, int) and v >= 0 for v in stages)
    return t


def test_a_receipt_names_the_time_of_each_ingest_stage(api):
    """HMC#506: a slow scan names its stage: body parsed, spooled, delivery start and end, in ms
    from the request's arrival. A spool sent later by its own call carries none."""
    r = api.post("/_hmc/api/ingest", files={"file": ("a.txt", io.BytesIO(note("timed")), "text/plain")},
                 data={"targets": json.dumps([{"app": "demo", "hint": "note"}])})
    [rec] = r.json()["receipts"]
    assert _timing(rec["id"]).keys() == {"body", "spooled", "start", "end"}


def test_upload_in_parts_refusals(api, monkeypatch):
    monkeypatch.setattr(routing, "part_bytes", lambda: 4)
    data = note("figs in parts")
    assert _start(api, data, bytes=0).status_code == 400
    assert _start(api, data, sha256="X" * 64).status_code == 400
    monkeypatch.setattr(routing, "max_bytes", lambda: 10)
    assert _start(api, data).status_code == 413
    monkeypatch.setattr(routing, "max_bytes", lambda: 2048 << 20)
    uid = _start(api, data).json()["upload"]
    put = lambda n, body: api.put(f"/_hmc/api/ingest/uploads/{uid}/parts/{n}", content=body)
    assert put(0, b"abc").status_code == 400                                       # short
    assert put(0, b"abcde").status_code == 400                                     # long
    assert put(99, b"abcd").status_code == 400 and put("01", b"abcd").status_code == 400
    assert api.put("/_hmc/api/ingest/uploads/nope/parts/0", content=b"abcd").status_code == 404
    _parts(api, uid, data, 4)
    # one of ingest's own refusals keeps the upload, so the client fixes it without resending
    r = api.post(f"/_hmc/api/ingest/uploads/{uid}/complete", json={"targets": [{"app": "nosuch"}]})
    assert r.status_code == 400
    r = api.post(f"/_hmc/api/ingest/uploads/{uid}/complete", json={"taken": "yesterday"})
    assert r.status_code == 400
    assert not [p for p in routing.spool_dir().iterdir() if p.is_file()]          # no spool left behind
    r = api.post(f"/_hmc/api/ingest/uploads/{uid}/complete", json={})              # spooled, as POST ingest
    assert r.status_code == 201 and r.json()["sha256"] == hashlib.sha256(data).hexdigest()
    assert api.delete(f"/_hmc/api/ingest/{r.json()['spool']}").status_code == 204
    # a sha256 that differs consumes the upload
    uid = _start(api, data, sha256=hashlib.sha256(b"other").hexdigest()).json()["upload"]
    _parts(api, uid, data, 4)
    assert api.post(f"/_hmc/api/ingest/uploads/{uid}/complete", json={}).status_code == 400
    assert api.get(f"/_hmc/api/ingest/uploads/{uid}").status_code == 404
    # cancel, and expiry with its parts
    uid = _start(api, data).json()["upload"]
    assert api.delete(f"/_hmc/api/ingest/uploads/{uid}").status_code == 204
    assert api.delete(f"/_hmc/api/ingest/uploads/{uid}").status_code == 404
    uid = _start(api, data).json()["upload"]
    _parts(api, uid, data, 4, only=[0])
    c = db.connect()
    assert routing.drop_expired_uploads(c, now=time.time() + routing.UPLOAD_TTL + 1) == 1
    c.close()
    assert api.get(f"/_hmc/api/ingest/uploads/{uid}").status_code == 404 and not routing.parts_dir(uid).exists()


def test_diag_target_keeps_a_report_a_day_for_admins_only(api):
    """HMC#265: a client names `diag`; any person may send, only an admin reads, a day later it is gone."""
    report = b"hmobile report\nupload 12 photos.HEIC 192.168.1.5\n"
    r = api.post("/_hmc/api/ingest", files={"file": ("report.txt", io.BytesIO(report), "text/plain")},
                 data={"targets": json.dumps([{"app": "diag"}])})
    assert r.status_code == 200, r.text
    [rec] = r.json()["receipts"]
    assert rec["app"] == "diag" and rec["result"] == "delivered" and rec["uri"].startswith("hm://diag/report/")
    name = rec["uri"].rsplit("/", 1)[1]
    assert f"-{ADMIN}-" in name and name.endswith(".txt") and routing.DIAG_NAME.match(name)
    assert not [p for p in routing.spool_dir().iterdir() if p.is_file()]          # spool emptied
    # never offered: not in a send table, not chosen by auto
    up = api.post("/_hmc/api/ingest", files={"file": ("x.txt", io.BytesIO(b"x"), "text/plain")}).json()
    assert "diag" not in [t["app"] for t in up["targets"]]
    assert api.post(f"/_hmc/api/ingest/{up['spool']}/send",
                    json={"targets": [{"app": "diag"}, {"app": "demo"}]}).status_code == 400   # alone only
    # the admin listing and the download
    assert 'Diagnostic reports<span class="fold-sub">1</span>' in section(api, "system")
    page = api.get("/_hmc/diag").text
    assert name in page and f'href="/_hmc/diag/{name}"' in page
    got = api.get(f"/_hmc/diag/{name}")
    assert got.status_code == 200 and got.content == report and "attachment" in got.headers["content-disposition"]
    assert api.get("/_hmc/diag/..%2Fhmc.sqlite").status_code == 404
    assert api.get("/_hmc/diag/nope").status_code == 404
    listed = api.get("/_hmc/api/diag").json()                                    # HMC#554, the same as JSON
    assert [f["name"] for f in listed["files"]] == [name] and listed["keep_hours"] == routing.DIAG_KEEP // 3600
    got = api.get(f"/_hmc/api/diag/{name}")
    assert got.content == report and "attachment" in got.headers["content-disposition"]
    assert api.get("/_hmc/api/diag/nope").status_code == 404
    # another person may send but not read
    api.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    api.cookies.clear()
    login(api, "marta", "maple river onyx tulip")
    r = api.post("/_hmc/api/ingest", files={"file": ("r.txt", io.BytesIO(b"marta"), "text/plain")},
                 data={"targets": '[{"app":"diag"}]'})
    assert r.status_code == 200 and r.json()["receipts"][0]["result"] == "delivered"
    marta = r.json()["receipts"][0]
    assert api.get("/_hmc/diag").status_code == 404 and api.get(f"/_hmc/diag/{name}").status_code == 404
    assert api.get("/_hmc/api/diag").status_code == 404 and api.get(f"/_hmc/api/diag/{name}").status_code == 404
    # undo removes the file
    assert api.post(f"/_hmc/api/receipts/{marta['id']}/undo").json() == {"result": "undone"}
    assert routing.diag_path(marta["uri"].rsplit("/", 1)[1]) is None
    # a day later the rest is gone
    assert routing.diag_prune(time.time() + routing.DIAG_KEEP - 60) == 0
    assert routing.diag_prune(time.time() + routing.DIAG_KEEP + 60) == 1
    assert routing.diag_files() == []


def test_upload_index_contract_1_11(api, monkeypatch):
    """hmkit#218 / hmobile#39: the upload index lives on HMC. source on ingest, sources paged,
    undo and since, claim by content, receipts paged, retention keeps the index."""
    import hashlib
    assert api.get("/_hmc/api/apps").json()["contract"] == routing.CONTRACT == "2.34"
    tag = secrets.token_hex(4)
    sent = []
    for i in range(5):
        data = note(f"index {tag} {i}")
        r = api.post("/_hmc/api/ingest", files={"file": (f"p{i}.txt", io.BytesIO(data), "text/plain")},
                     data={"targets": "auto", "source": f"ios-cloud:{tag}-{i}"})
        assert r.status_code == 200, r.text
        rec = r.json()["receipts"][0]
        assert (rec["source"], rec["bytes"], rec["result"]) == (f"ios-cloud:{tag}-{i}", len(data), "delivered")
        sent.append((hashlib.sha256(data).hexdigest(), rec["id"]))
    for bad in ("a" * 257, "bad\x01"):
        assert api.post("/_hmc/api/ingest", files={"file": ("x.txt", io.BytesIO(b"x"), "text/plain")},
                        data={"targets": "auto", "source": bad}).status_code == 400
    # a diag report is not an upload
    api.post("/_hmc/api/ingest", files={"file": ("r.txt", io.BytesIO(b"report"), "text/plain")},
             data={"targets": '[{"app":"diag"}]', "source": f"ios-cloud:{tag}-diag"})
    page = api.get("/_hmc/api/ingest/sources", params={"prefix": f"ios-cloud:{tag}", "limit": 2}).json()
    assert len(page["sources"]) == 2 and set(page["sources"][0]) == {"sha256", "bytes", "source", "result", "changed"}
    rows, nxt = page["sources"], page["next"]
    while nxt:
        page = api.get("/_hmc/api/ingest/sources", params={"prefix": f"ios-cloud:{tag}", "limit": 2, "after": nxt}).json()
        rows += page["sources"]
        nxt = page["next"]
    assert sorted(r["sha256"] for r in rows) == sorted(sha for sha, _ in sent)
    assert all(r["result"] == "live" and r["changed"].endswith("Z") for r in rows)
    for bad in ({"limit": 0}, {"limit": 5001}, {"since": "yesterday"}, {"after": "zz"}):
        assert api.get("/_hmc/api/ingest/sources", params=bad).status_code == 400, bad
    # undo drops it from the live list; since reports it undone
    assert api.post(f"/_hmc/api/receipts/{sent[0][1]}/undo").json() == {"result": "undone"}
    live = api.get("/_hmc/api/ingest/sources", params={"prefix": f"ios-cloud:{tag}"}).json()["sources"]
    assert sent[0][0] not in [r["sha256"] for r in live]
    since = api.get("/_hmc/api/ingest/sources", params={"prefix": f"ios-cloud:{tag}",
                                                         "since": "2000-01-01T00:00:00Z"}).json()["sources"]
    assert (sent[0][0], "undone") in [(r["sha256"], r["result"]) for r in since]
    # an upload made before 1.11 (no source) is claimed by content
    data = note(f"older {tag}")
    assert api.post("/_hmc/api/ingest", files={"file": ("o.txt", io.BytesIO(data), "text/plain")},
                    data={"targets": "auto"}).status_code == 200
    sha, other = hashlib.sha256(data).hexdigest(), hashlib.sha256(b"never " + tag.encode()).hexdigest()
    r = api.post("/_hmc/api/ingest/claim", json={"items": [{"sha256": sha, "source": f"android-media:{tag}"},
                                                          {"sha256": other, "source": f"android-media:{tag}x"}]})
    assert r.status_code == 200 and r.json() == {"claimed": [sha], "unknown": [other]}
    rows = api.get("/_hmc/api/ingest/sources", params={"prefix": f"android-media:{tag}"}).json()["sources"]
    assert [(x["sha256"], x["source"]) for x in rows] == [(sha, f"android-media:{tag}")]
    for body in ({"items": [{"sha256": "A" * 64, "source": "x"}]}, {"items": [{"sha256": sha}]},
                 {"items": [{"sha256": sha, "source": "x"}] * 501}, {}):
        assert api.post("/_hmc/api/ingest/claim", json=body).status_code == 400
    # receipts page past the old cap of 200
    p1 = api.get("/_hmc/api/receipts", params={"limit": 2}).json()
    p2 = api.get("/_hmc/api/receipts", params={"limit": 2, "before": p1["next"]}).json()
    assert len(p1["receipts"]) == 2 and p2["receipts"][0]["id"] < p1["receipts"][-1]["id"]
    assert api.get("/_hmc/api/receipts", params={"limit": 1001}).status_code == 400
    # retention never deletes the index
    con = db.connect()
    monkeypatch.setattr(routing.settings, "get", lambda k, con=None: 1 if k == "routing.retention_days" else ("30" if k.startswith("auth.") else None))
    routing.retention(con, now=time.time() + 10 * 86400)
    kept = {r["sha256"] for r in con.execute("SELECT sha256 FROM receipts WHERE source IS NOT NULL")}
    con.close()
    assert {sha for sha, _ in sent[1:]} <= kept and sent[0][0] not in kept     # the undone one went
    # another person sees none of it
    api.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    api.cookies.clear()
    login(api, "marta", "maple river onyx tulip")
    assert api.get("/_hmc/api/ingest/sources").json() == {"sources": [], "next": None}
    assert api.post("/_hmc/api/ingest/claim", json={"items": [{"sha256": sha, "source": "x"}]}).json() == \
        {"claimed": [], "unknown": [sha]}


def test_api_routing_admin(api):
    _destination()
    # A copy into its own source changes nothing without a label hint (contract 1.48, HMC#439).
    r = api.put("/_hmc/api/routing/rulesets/art", json={"source": "demo", "target": "demo", "prompts": ["a painting"]})
    assert r.status_code == 400 and "labels" in r.json()["error"]
    r = api.put("/_hmc/api/routing/rulesets/art", json={"source": "demo", "target": "art", "prompts": ["a painting"]})
    assert r.status_code == 200 and r.json()["ready"] is False
    r = api.post("/_hmc/api/routing/readiness", json=readiness("art", 0.5))
    assert r.status_code == 400 and "only after" in r.json()["error"]
    assert api.post("/_hmc/api/routing/readiness", json={"ruleset": "art"}).status_code == 400
    r = api.put("/_hmc/api/routing/workflows", json={"workflows": [{"mime": "text/*", "targets": [{"app": "demo"}]}]})
    assert r.status_code == 200 and len(r.json()["workflows"]) == 1
    assert len(api.get("/_hmc/api/routing").json()["rulesets"]) == 1


def test_api_needs_a_person(client):
    for path in ("/_hmc/api/receipts", "/_hmc/api/search?q=x", "/_hmc/api/resolve?uri=hm://a/b/c"):
        assert client.get(path).status_code == 401


# --- the pages (S5 Part D): plain forms, JavaScript off -------------------------

def _confirm(api, name="plums.txt", body=None):
    r = api.post("/_hmc/upload", files={"file": (name, io.BytesIO(body or note(f"plums {secrets.token_hex(4)}")), "text/plain")})
    assert r.status_code == 200, r.text
    import re
    sid = re.search(r'name="spool" value="([0-9a-f]+)"', r.text).group(1)
    return r, sid


def test_upload_confirm_send_receipts_open_undo(api):
    assert "Drop files here" in api.get("/_hmc/upload").text
    r, sid = _confirm(api)
    assert f'value="{sid}|demo"' in r.text and "No rule matched" in r.text
    r = api.post("/_hmc/upload/send", data={"spool": sid, "to": f"{sid}|demo", f"hint|{sid}|demo": "note"})
    assert r.status_code == 200 and "<b>delivered</b>" in r.text and "/_hmc/open?uri=hm%3A%2F%2F" in r.text
    [rec] = routing.receipts(db.connect(), ADMIN, via="upload")
    assert rec["hint"] == "note"
    page = api.get("/_hmc/receipts").text
    assert "Today" in page and f'/_hmc/receipts/{rec["id"]}/undo' in page
    assert "Today " in api.get("/_hmc/receipts?via=upload").text
    r = api.get("/_hmc/open", params={"uri": rec["uri"]}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/demo/notes/")
    assert api.get("/_hmc/open", params={"uri": "hm://demo/note/nope"}).status_code == 404
    r = api.post(f"/_hmc/receipts/{rec['id']}/undo", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/_hmc/routing/activity?m=undone"
    page = api.get("/_hmc/receipts?m=undone").text
    assert "Undone: the app removed it." in page and "<b>undone</b>" in page
    r = api.post(f"/_hmc/receipts/{rec['id']}/undo")
    assert r.status_code == 409 and "nothing to undo" in r.text


def test_an_unticked_file_is_deleted_and_a_foreign_target_refused(api):
    _, sid = _confirm(api)
    r = api.post("/_hmc/upload/send", data={"spool": sid})
    assert r.status_code == 200 and "1 file(s) sent nowhere were deleted" in r.text
    assert not db.connect().execute("SELECT 1 FROM ingest_spool WHERE id=?", (sid,)).fetchone()
    _, sid = _confirm(api)
    r = api.post("/_hmc/upload/send", data={"spool": sid, "to": f"{sid}|nope"})
    assert r.status_code == 400 and "cannot send to nope" in r.text


def test_a_workflow_preticks_and_a_type_nobody_takes_goes_nowhere(api):
    api.put("/_hmc/api/routing/workflows", json={"workflows": [{"mime": "text/*", "targets": [{"app": "demo", "hint": "note"}]}]})
    r, sid = _confirm(api)
    assert f'value="{sid}|demo" checked' in r.text and f'name="hint|{sid}|demo" value="note"' in r.text
    r = api.post("/_hmc/upload", files={"file": ("a.pdf", io.BytesIO(b"%PDF-1.4"), "application/pdf")})
    assert "No app you can reach takes this type" in r.text and "Send</button>" not in r.text


def test_share_target_spools_without_an_origin_but_upload_does_not(api):
    files = {"file": ("s.txt", io.BytesIO(note()), "text/plain")}
    assert api.post("/_hmc/upload", files=files, headers={"Origin": ""}).status_code == 403
    files = {"file": ("s.txt", io.BytesIO(note()), "text/plain")}
    r = api.post("/_hmc/share", files=files, headers={"Origin": ""})
    assert r.status_code == 200 and 'name="spool"' in r.text
    sid = __import__("re").search(r'name="spool" value="([0-9a-f]+)"', r.text).group(1)
    assert api.post("/_hmc/upload/send", data={"spool": sid, "to": f"{sid}|demo"}, headers={"Origin": ""}).status_code == 403
    assert api.post("/_hmc/share", data={"text": "hello"}, headers={"Origin": ""}).status_code == 400
    m = api.get("/_hmc/manifest.webmanifest").json()["share_target"]
    assert m["action"] == "/_hmc/share" and m["enctype"] == "multipart/form-data"


def test_search_page_streams_each_app(api):
    word = f"quince{secrets.token_hex(3)}"
    api.post("/_hmc/api/ingest", files={"file": ("q.txt", io.BytesIO(note(f"{word} jam")), "text/plain")},
             data={"targets": "demo:note"})
    r = api.get("/_hmc/search", params={"q": word})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "Content-Security-Policy" in r.headers
    t = r.text
    assert '<section class="hmc-hitgroup"><h2>Demo <span class="fold-n">1</span>' in t
    assert "1 result from 1 app." in t and t.rstrip().endswith("</html>")
    # The sections stream from a worker thread; they keep the request's language.
    de = api.get("/_hmc/search", params={"q": word}, headers={"Accept-Language": "de"}).text
    assert "1 Ergebnis aus 1 App." in de
    t = api.get("/_hmc/search").text
    assert 'name="q"' in t and "hmc-hitgroup" not in t
    home = api.get("/_hmc/").text
    # HMC#298: the bar carries both, the Home body repeats neither
    assert 'href="/_hmc/search"' in home and 'href="/_hmc/upload"' in home
    assert 'action="/_hmc/search"' not in home


def test_routing_page_forms(api):
    page = api.get("/_hmc/routing").text
    # HMC#516: one board, a page per rule, no Advanced fold and no sheet (docs/architecture.md).
    assert 'id="board"' in page and "Advanced" not in page and "Limits and retention" in page
    assert "rb-panel" not in page
    # No Uploads row in From: it read as a source the rules copy from.
    assert 'data-node="s:upload"' not in page and 'data-filter="Filter"' in page
    assert 'href="/_hmc/routing/upload/new"' in page
    new = api.get("/_hmc/routing/upload/new")
    assert new.status_code == 200 and 'href="/_hmc/routing"' in new.text and 'name="w0_label"' in new.text
    assert api.get("/_hmc/routing/upload/9").status_code == 404
    r = api.post("/_hmc/routing/workflows", data={"n": "1", "w0_label": "Notes", "w0_mime": "text/*",
                                                   "w0_filename": "(", "w0_targets": "demo:note", "w0_enabled": "1"})
    assert r.status_code == 400 and "filename pattern" in r.text and 'value="Notes"' in r.text
    r = api.post("/_hmc/routing/workflows", data={"n": "2", "w0_label": "Notes", "w0_mime": "text/*",
                                                   "w0_targets": "demo:note", "w0_enabled": "1", "w1_label": ""},
                 follow_redirects=False)
    assert r.status_code == 303
    [w] = routing.workflows(db.connect())
    assert w["targets"] == [{"app": "demo", "hint": "note"}] and w["enabled"] == 1
    r = api.post("/_hmc/routing/workflows", data={"n": "1", "w0_label": "Notes", "w0_targets": "demo", "w0_drop": "1"},
                 follow_redirects=False)
    assert r.status_code == 303 and routing.workflows(db.connect()) == []
    _destination()
    r = api.post("/_hmc/routing/rulesets", data={"id": "art", "label": "Art", "source": "demo", "target": "art",
                                                  "prompts": "a painting\nкартина", "examples": "not-a-uri", "enabled": "1"})
    assert r.status_code == 400 and "not an hm:// address" in r.text
    r = api.post("/_hmc/routing/rulesets", data={"id": "art", "label": "Art", "source": "demo", "target": "art",
                                                  "prompts": "a painting\nкартина", "enabled": "1"}, follow_redirects=False)
    assert r.status_code == 303
    assert "Not measured" in api.get("/_hmc/routing").text
    assert api.post("/_hmc/routing/readiness", data={"record": "{"}).status_code == 400
    r = api.post("/_hmc/routing/readiness", data={"record": json.dumps(readiness("art", 0.31))}, follow_redirects=False)
    assert r.status_code == 400 and 'only after' in r.text
    c = db.connect()
    install_measurement(c, ADMIN, readiness('art', 0.31))
    c.close()
    page = api.get("/_hmc/routing/rule/art").text
    assert 'class="num">100%</strong>' in page
    r = api.post("/_hmc/routing/settings", data={"routing.retention_days": "x"})
    assert r.status_code == 400
    r = api.post("/_hmc/routing/settings", data={"routing.max_mb": "50", "routing.retention_days": "365"},
                 follow_redirects=False)
    # One form for the upload limits and Routing's own (HMC#731).
    assert r.status_code == 303
    assert routing.max_bytes() == 50 * 1048576
    settings_page = section(api, "settings")
    assert 'href="/_hmc/routing" data-node="settings/routing" id="menu-settings-routing">Routing<span class="fold-sub">1 rule</span></a>' in settings_page
    assert 'href="/_hmc/routing"' in settings_page   # HMC#516: a link, not a second copy of the page


def test_routing_pages_need_a_person(client):
    for path in ("/_hmc/upload", "/_hmc/receipts", "/_hmc/search?q=x", "/_hmc/open?uri=hm://a/b/c", "/_hmc/routing"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/_hmc/login"), path


# --- the send table: a line a file, a column an app -------

def test_the_send_table_has_a_line_a_file_and_a_column_an_app(api):
    page = api.get("/_hmc/upload").text
    assert 'class="hmc-form hmc-up"' in page and "&quot;app&quot;: &quot;demo&quot;" in page
    r = api.post("/_hmc/upload", files=[("file", ("a.txt", io.BytesIO(note("a one")), "text/plain")),
                                        ("file", ("b.txt", io.BytesIO(note("b two")), "text/plain"))])
    assert r.text.count('<tr data-spool=') == 2 and r.text.count('<th scope="col" class="hmc-mx__app"') == 1
    assert '<span class="hmc-mx__img hmc-mx__ext" aria-hidden="true">TXT</span>' in r.text


def test_a_thumbnail_is_its_own_persons_and_only_a_drawable_picture(api):
    c = db.connect()
    jpg = routing.spool(c, ADMIN, "p.jpg", "image/jpeg", b"\xff\xd8\xff fake")
    svg = routing.spool(c, ADMIN, "p.svg", "image/svg+xml", b"<svg/>")
    c.close()
    r = api.get(f"/_hmc/upload/{jpg['id']}/thumb")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert "sandbox" in r.headers["content-security-policy"]
    assert api.get(f"/_hmc/upload/{svg['id']}/thumb").status_code == 404
    assert api.get("/_hmc/upload/0123/thumb").status_code == 404
    api.cookies.clear()
    assert api.get(f"/_hmc/upload/{jpg['id']}/thumb").status_code == 404


def test_an_unticked_line_is_deleted_through_the_api(api):
    up = api.post("/_hmc/api/ingest", files={"file": ("x.txt", io.BytesIO(note("x")), "text/plain")}).json()
    assert api.delete(f"/_hmc/api/ingest/{up['spool']}").status_code == 204
    assert not db.connect().execute("SELECT 1 FROM ingest_spool WHERE id=?", (up["spool"],)).fetchone()
    assert api.delete(f"/_hmc/api/ingest/{up['spool']}").status_code == 404


# --- the close verify (docs/architecture.md Close): runs against the mock, undoes what it made -----

def test_run_check_reports_failed_copy_and_undoes_its_mock_upload(api, issue):
    from app import accounts, jobs

    c = db.connect()
    accounts.create(c, ADMIN, 'alice', 'Synthetic test', 'synthetic amber river stone')
    doc = c.execute("SELECT contract FROM apps WHERE app='demo'").fetchone()[0]
    upstream = c.execute("SELECT upstream FROM apps WHERE app='demo'").fetchone()[0]
    for app in ('art', 'docs'):
        c.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                  "VALUES (?,?,?,?,?,'enrolled','{}',0)",(app,app,upstream,'/'+app,doc))
    for app in ('demo','art','docs'):
        c.execute("INSERT INTO access(app,handle,level,at) VALUES (?,'alice','user',0)",(app,))
    payload = {'person':'nobody','photos':'demo','art':'art','docs':'docs'}
    assert api.post('/_hmc/api/tasks/check',json=payload).status_code==400
    response = api.post('/_hmc/api/tasks/check',json=payload|{'person':'alice'})
    assert response.status_code==202,response.text
    jid = response.json()['job']
    assert jobs.run_one(issue)
    job = jobs.get(c,jid)
    # The new service requires an existing Live rule and stops at the failed
    # copy stage. It never forces a rule Live just to continue the old CLI flow.
    assert job['state']=='failed'
    assert job['result']['checks']==[
        {'stage':'Painting upload','pass':True},
        {'stage':'Automatic copy under an existing Live rule','pass':False}]
    assert job['result']['cleanup'] and all(r['state']=='removed' for r in job['result']['cleanup'])
    assert not c.execute("SELECT 1 FROM receipts WHERE job_id=? AND result='delivered'",(jid,)).fetchone()
    assert not c.execute('SELECT 1 FROM rulesets').fetchone()
    c.close()


def test_api_auto_targets_and_receipt_fields(api):
    """hmkit#196 (contract 1.9): `targets: "auto"` sends without a routing step, to the
    preselection, else the default target, else the first app that takes the type; a receipt
    carries exactly the contract's fields."""
    r = api.post("/_hmc/api/ingest", files={"file": ("a.txt", io.BytesIO(note()), "text/plain")},
                 data={"targets": "auto"})
    assert r.status_code == 200, r.text
    [rec] = r.json()["receipts"]
    assert (rec["app"], rec["result"]) == ("demo", "delivered")
    assert set(rec) == set(routing.RECEIPT_FIELDS)
    assert set(api.get("/_hmc/api/receipts").json()["receipts"][0]) == set(routing.RECEIPT_FIELDS)
    up = api.post("/_hmc/api/ingest", files={"file": ("b.txt", io.BytesIO(note()), "text/plain")}).json()
    r = api.post(f"/_hmc/api/ingest/{up['spool']}/send", json={"targets": "auto"})
    assert r.status_code == 200 and r.json()["receipts"][0]["app"] == "demo"
    r = api.post("/_hmc/api/ingest", files={"file": ("x.bin", io.BytesIO(b"\0" * 8), "application/x-nothing")},
                 data={"targets": "auto"})
    assert r.status_code == 400 and "no app takes" in r.json()["error"]


def test_auto_picks_order(con, monkeypatch):
    from app import settings
    monkeypatch.setattr(routing, "preselect", lambda *a, **k: [])
    first = routing.targets(con, "alice", "text/plain")[0]["app"]
    assert routing.auto_picks(con, "alice", "n.txt", "text/plain", b"x") == [{"app": first, "hint": None}]
    other = "demo" if first == "art" else "art"
    monkeypatch.setattr(settings, "get", lambda k, c=None: other if k == "routing.default_app" else "")
    assert routing.auto_picks(con, "alice", "n.txt", "text/plain", b"x") == [{"app": other, "hint": None}]
    monkeypatch.setattr(routing, "preselect", lambda *a, **k: [{"app": "demo", "hint": "note"}])
    assert routing.auto_picks(con, "alice", "n.txt", "text/plain", b"x") == [{"app": "demo", "hint": "note"}]


class _Zeros(io.RawIOBase):
    """A big upload that never exists in memory: n bytes of zeros, read in steps."""
    def __init__(self, n):
        self.left = n

    def readable(self):
        return True

    def readinto(self, b):
        k = min(len(b), self.left)
        b[:k] = bytes(k)
        self.left -= k
        return k


def test_a_big_upload_is_spooled_and_sent_without_holding_it(con, issue, monkeypatch):
    """2026-10-21: the phone sent videos while HMC (256 MB) held each one four times over
    (read, re-read, joined into a multipart body, sent) and the kernel killed HMC three times.
    Spool and delivery now move 1 MB at a time, so a 64 MB file costs a few MB."""
    import tracemalloc
    size = 64 * 1024 * 1024
    seen = {}

    def fake_call(method, url, token, body=None, ctype=None, timeout=30, length=None):
        n = 0
        for block in body:
            n += len(block)
        seen.update(sent=n, length=length, ctype=ctype)
        return 201, {"from": {"uri": "hm://demo/note/1", "label": "big"}}

    monkeypatch.setattr(routing, "_call", fake_call)
    _set_cap(con, "demo", 2 * size)       # the mock declares less; HMC now holds it to that
    tracemalloc.start()
    try:
        sp = routing.spool_file(con, "alice", "big.mp4", "video/mp4", io.BufferedReader(_Zeros(size), 1 << 20))
        routing.send(con, issue, "alice", sp["id"], [{"app": "demo"}])
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert sp["size"] == size
    assert seen["sent"] == seen["length"] > size and seen["ctype"].startswith("multipart/form-data")
    assert peak < 8 * 1024 * 1024, f"peak {peak // 1048576} MB for a {size // 1048576} MB upload"


def test_the_streamed_body_is_the_same_multipart(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"hello\r\nworld")
    chunks, length, ctype = routing.multipart_file({"hint": "x", "skip": None}, 'a"b.txt', "text/plain", p)
    body = b"".join(chunks)
    assert len(body) == length
    boundary = ctype.split("boundary=")[1].encode()
    assert body.startswith(b"--" + boundary) and body.endswith(b"--" + boundary + b"--\r\n")
    assert b'filename="ab.txt"' in body and b"\r\n\r\nhello\r\nworld\r\n" in body
    assert b'name="hint"\r\n\r\nx\r\n' in body and b"skip" not in body


def test_an_upload_over_the_limit_keeps_nothing(con):
    before = set(routing.spool_dir().iterdir())
    assert routing.spool_file(con, "alice", "big", "video/mp4", io.BytesIO(bytes(3000)), limit=2048) is None
    assert set(routing.spool_dir().iterdir()) == before


def test_uploads_spool_to_disk_not_the_memory_backed_tmp(con, monkeypatch):
    """HMC#259: Starlette spools an upload into tempfile's directory; in the pod that is a
    tmpfs counted against HMC's 256 MiB."""
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
    (routing.spool_dir() / "tmp").mkdir(exist_ok=True)
    (routing.spool_dir() / "tmp" / "left-by-a-kill").write_bytes(b"x")
    d = routing.use_disk_for_temp()
    assert tempfile.gettempdir() == d == str(routing.spool_dir() / "tmp")
    assert not any((routing.spool_dir() / "tmp").iterdir())


@pytest.mark.parametrize('scenario', ['fallback', 'default', 'workflows', 'inaccessible_default', 'unsupported'])
def test_staged_automatic_choices_match_delivery_without_changing_preselection(api, scenario):
    """HMC#283: clients can add declared hints without guessing the auto fallback."""
    from app import settings
    c = db.connect()
    original = c.execute("SELECT * FROM apps WHERE app='demo'").fetchone()
    doc = json.loads(original['contract'])
    doc['app'] = 'archive'
    c.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
              "VALUES ('archive','Archive',?,'/archive',?,'enrolled','{}',0)",
              (original['upstream'], json.dumps(doc)))
    c.execute("INSERT INTO access(app,handle,level,at) VALUES ('archive',?,'user',0)", (ADMIN,))
    first = routing.targets(c, ADMIN, 'text/plain')[0]['app']
    other = 'demo' if first == 'archive' else 'archive'
    preselected = []
    if scenario in ('default', 'inaccessible_default'):
        settings.put(c, ADMIN, 'routing.default_app', other)
        if scenario == 'inaccessible_default':
            c.execute("UPDATE access SET level='off' WHERE app=? AND handle=?", (other, ADMIN))
    if scenario == 'workflows':
        preselected = [{'app': 'demo', 'hint': 'note'}, {'app': 'archive', 'hint': None}]
        assert routing.save_workflows(c, ADMIN, [{'mime': 'text/*', 'targets': preselected}]) is None
    c.close()
    mime = 'application/x-nothing' if scenario == 'unsupported' else 'text/plain'
    data = note()
    response = api.post('/_hmc/api/ingest', files={'file': ('a.txt', io.BytesIO(data), mime)})
    assert response.status_code == 201
    staged = response.json()
    expected = preselected if preselected else ([] if scenario == 'unsupported' else [
        {'app': other if scenario == 'default' else first, 'hint': None}])
    assert staged['preselected'] == preselected
    assert staged['automatic'] == expected
    assert {t['app'] for t in staged['automatic']} <= {t['app'] for t in staged['targets']}
    assert api.get('/_hmc/api/receipts').json()['receipts'] == []  # metadata delivers nothing
    if scenario == 'inaccessible_default':
        assert other not in {t['app'] for t in staged['targets']}
    sent = api.post(f"/_hmc/api/ingest/{staged['spool']}/send", json={'targets': 'auto'})
    if scenario == 'unsupported':
        assert sent.status_code == 400
        assert api.delete(f"/_hmc/api/ingest/{staged['spool']}").status_code == 204
    else:
        assert sent.status_code == 200, sent.text
        assert [{'app': r['app'], 'hint': r['hint']} for r in sent.json()['receipts']] == expected
        assert all(r['result'] in ('delivered', 'duplicate') for r in sent.json()['receipts'])


def test_staged_hint_edits_retain_other_destinations_and_validate_hints(api):
    c = db.connect()
    original = c.execute("SELECT * FROM apps WHERE app='demo'").fetchone()
    doc = json.loads(original['contract'])
    doc['app'] = 'archive'
    c.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
              "VALUES ('archive','Archive',?,'/archive',?,'enrolled','{}',0)",
              (original['upstream'], json.dumps(doc)))
    c.execute("INSERT INTO access(app,handle,level,at) VALUES ('archive',?,'user',0)", (ADMIN,))
    assert routing.save_workflows(c, ADMIN, [{'mime': 'text/*', 'targets': [
        {'app': 'demo', 'hint': 'note'}, {'app': 'archive'}]}]) is None
    c.close()
    staged = api.post('/_hmc/api/ingest', files={'file': ('a.txt', io.BytesIO(note()), 'text/plain')}).json()
    picks = [dict(t) for t in staged['automatic']]
    assert picks == [{'app': 'demo', 'hint': 'note'}, {'app': 'archive', 'hint': None}]
    picks[1]['hint'] = 'undeclared'
    url = f"/_hmc/api/ingest/{staged['spool']}/send"
    assert api.post(url, json={'targets': picks}).status_code == 400
    assert api.get('/_hmc/api/receipts').json()['receipts'] == []
    offered = {t['app']: t for t in staged['targets']}
    assert 'note' in offered['archive']['hints']
    picks[1]['hint'] = 'note'
    # A staging-time selection does not reserve permission for the later send.
    c = db.connect()
    c.execute("UPDATE access SET level='off' WHERE app='archive' AND handle=?", (ADMIN,))
    c.close()
    assert api.post(url, json={'targets': picks}).status_code == 400
    assert api.get('/_hmc/api/receipts').json()['receipts'] == []
    c = db.connect()
    c.execute("UPDATE access SET level='user' WHERE app='archive' AND handle=?", (ADMIN,))
    c.close()
    sent = api.post(url, json={'targets': picks})
    assert sent.status_code == 200, sent.text
    assert [(r['app'], r['hint'], r['result']) for r in sent.json()['receipts']] == [
        # Both fixture targets share one mock backend, so the second delivery deduplicates.
        ('demo', 'note', 'delivered'), ('archive', 'note', 'duplicate')]


# HMC#336: a decision needs one readiness metric, recorded matches and an isolated switch.
@pytest.fixture
def routing_store(tmp_path, monkeypatch):
    """Pure rule/ledger checks need no classifier server or network sockets."""
    from app import config
    monkeypatch.setattr(config, 'DATA', tmp_path)
    db.init()
    c = db.connect()
    for name in ('demo', 'art', 'other'):
        doc = {'classify': '_classify', 'ingest': {'url': '_ingest', 'accepts': ['text/plain']}}
        c.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                  "VALUES (?, ?, 'http://app.invalid/', ?, ?, 'enrolled', '{}', 0)",
                  (name, name.title(), '/' + name, json.dumps(doc)))
    yield c
    c.close()


@pytest.mark.parametrize('precisions, expected', [
    ((), '0%'), ((0.99,), '50%'), ((0.76, 0.99), '80%'),
    ((0.949999, 1), '99%'), ((0.95, 0.95), '100%'),
    ((0.99, 0.99, 0.94), '98%'), ((-1, 0.99), '0%'),
])
def test_readiness_progress_keeps_the_copy_gate(precisions, expected):
    rs = {'threshold': 0.5, 'readiness': readiness('art', 0.5, precisions=precisions)}
    assert routing.readiness_progress(rs) == expected
    assert (expected == '100%') == routing.ready(rs)


def test_readiness_progress_unmeasured_stale_and_mismatched():
    assert routing.readiness_progress({'readiness': None}) == 'Not measured'
    rs = {'threshold': 0.5, 'readiness': readiness('art', 0.4)}
    assert routing.readiness_progress(rs) == 'Check again'
    rs['threshold'] = None
    assert routing.readiness_progress(rs) == 'Check again'
    rs['threshold'] = 0.4
    rs['readiness']['stale'] = 'Different model'
    assert routing.readiness_progress(rs) == 'Check again'
    rs['readiness'].pop('stale')
    rs['readiness']['estimates'] = [{'precision': 1}, None]
    assert not routing.ready(rs)
    assert routing.readiness_progress(rs) == '99%'


@pytest.mark.parametrize('field, value', [
    ('source', 'other'), ('prompts', ['a sculpture']), ('examples', ['hm://demo/note/example']),
])
def test_instruction_changes_require_a_new_measurement(routing_store, field, value):
    con = routing_store
    rs = {'id': 'art', 'source': 'demo', 'target': 'art', 'prompts': ['a painting']}
    routing.save_ruleset(con, ADMIN, rs)
    install_measurement(con, ADMIN, readiness('art', 0.5))
    assert routing.save_ruleset(con, ADMIN, {**rs, field: value}) is None
    [changed] = routing.rulesets(con)
    assert not changed['ready'] and routing.readiness_progress(changed) == 'Check again'
    assert con.execute("SELECT COUNT(*) FROM audit WHERE action='ruleset.trying'").fetchone()[0] == 1
    install_measurement(con, ADMIN, readiness('art', 0.5))
    assert routing.rulesets(con)[0]['ready']


def test_cosmetic_and_enable_changes_preserve_measurements(routing_store):
    con = routing_store
    rs = {'id': 'art', 'source': 'demo', 'target': 'art', 'prompts': ['a painting']}
    routing.save_ruleset(con, ADMIN, rs)
    install_measurement(con, ADMIN, readiness('art', 0.5))
    before = routing.rulesets(con)[0]['readiness']
    assert routing.save_ruleset(con, ADMIN, {**rs, 'label': 'Art', 'enabled': False,
                                           'coupling': 'pictures'}) is None
    [changed] = routing.rulesets(con)
    assert changed['readiness'] == before and changed['ready']


def _preview_receipt(con, number, *, handle='alice', uri=None, label='Painting', filename=None):
    return con.execute(
        "INSERT INTO receipts(at, handle, sha256, filename, app, uri, label, via, result) "
        "VALUES (100, ?, ?, ?, 'demo', ?, ?, 'upload', 'delivered')",
        (handle, f'{number:064x}', filename or f'image-{number}.jpg',
         uri or f'hm://demo/photo/{number}', label)).lastrowid


def _preview_score(con, rid, *, rule='art', score=0.75001, threshold=0.75, copied=False):
    uri = con.execute('SELECT uri FROM receipts WHERE id=?', (rid,)).fetchone()[0]
    db.audit(con, 'hmc', 'route.scored', uri, json.dumps(
        {'rule': rule, 'receipt': rid, 'score': score, 'threshold': threshold, 'copied': copied}))


def test_preview_uses_newest_distinct_structured_matches_only(routing_store):
    con = routing_store
    rs = {'id': 'art', 'source': 'demo', 'target': 'art'}
    ids = [_preview_receipt(con, i) for i in range(8)]
    for rid in ids:
        _preview_score(con, rid)
    # A repeated score moves that item to the front without duplicating it.
    _preview_score(con, ids[3])
    for number, changes in enumerate(({'rule': 'artwork'}, {'score': 0.74999},
                                      {'threshold': None}, {'copied': True}), start=20):
        _preview_score(con, _preview_receipt(con, number), **changes)
    db.audit(con, 'hmc', 'route.scored', 'hm://demo/photo/7', 'art 0.900 / 0.75 not ready')
    db.audit(con, 'hmc', 'route.scored', 'hm://demo/photo/7', '{invalid JSON')
    assert [x['uri'] for x in routing.ruleset_preview(con, rs)] == [
        f'hm://demo/photo/{i}' for i in (3, 7, 6, 5, 4)]
    assert routing.ruleset_preview(con, {**rs, 'id': 'ar'}) == []


@pytest.mark.parametrize('result, visible', [
    ('pending', False), ('delivered', False), ('duplicate', False),
    ('failed', True), ('refused', True), ('undone', True),
])
def test_preview_excludes_live_target_receipts_only(routing_store, result, visible):
    con = routing_store
    rid = _preview_receipt(con, 1)
    _preview_score(con, rid)
    # This can be a separate upload of the same content, not just an automatic child.
    con.execute("INSERT INTO receipts(at, handle, sha256, filename, app, via, result) "
                "SELECT at, handle, sha256, filename, 'art', 'upload', ? FROM receipts WHERE id=?", (result, rid))
    assert bool(routing.ruleset_preview(con, {'id': 'art', 'source': 'demo', 'target': 'art'})) == visible


def test_preview_receipts_are_scoped_to_source_and_person(routing_store):
    con = routing_store
    rid = _preview_receipt(con, 1)
    _preview_score(con, rid)
    other = _preview_receipt(con, 1, handle='bob')
    con.execute("INSERT INTO receipts(parent, at, handle, sha256, filename, app, via, result) "
                "SELECT id, at, handle, sha256, filename, 'art', 'auto', 'delivered' FROM receipts WHERE id=?", (other,))
    assert len(routing.ruleset_preview(con, {'id': 'art', 'source': 'demo', 'target': 'art'})) == 1
    assert routing.ruleset_preview(con, {'id': 'art', 'source': 'art', 'target': 'demo'}) == []


def test_structured_scores_record_actual_copy_outcomes(con, issue):
    routing.save_ruleset(con, ADMIN, {'id': 'art', 'source': 'demo', 'target': 'art', 'prompts': ['apples']})
    install_measurement(con, ADMIN, readiness('art', -1, precisions=(0.99,)))
    def send_item():
        return routing.send(con, issue, 'alice', routing.spool(
            con, 'alice', 'fruit.txt', 'text/plain', note(f'apples {secrets.token_hex(4)}'))['id'], [{'app': 'demo'}])[0]
    first = send_item()
    data = json.loads(con.execute("SELECT detail FROM audit WHERE action='route.scored' ORDER BY id DESC").fetchone()[0])
    assert data['rule'] == 'art' and data['receipt'] == first and data['copied'] is False
    assert data['threshold'] == -1 and isinstance(data['score'], (int, float)) and 'not ready' in data['message']
    assert len(routing.ruleset_preview(con, routing.rulesets(con)[0])) == 1
    install_measurement(con, ADMIN, readiness('art', -1))
    second = send_item()
    data = json.loads(con.execute("SELECT detail FROM audit WHERE action='route.scored' ORDER BY id DESC").fetchone()[0])
    assert data['receipt'] == second and data['copied'] is True and 'not ready' not in data['message']
    assert [r['uri'] for r in routing.ruleset_preview(con, routing.rulesets(con)[0])] == [
        con.execute('SELECT uri FROM receipts WHERE id=?', (first,)).fetchone()[0]]


def test_toggle_updates_only_enabled_and_audits(api):
    _destination()
    api.put('/_hmc/api/routing/rulesets/art', json={
        'source': 'demo', 'target': 'art', 'prompts': ['a painting'], 'examples': ['hm://demo/photo/1']})
    c = db.connect()
    install_measurement(c, ADMIN, readiness('art', 0.5))
    c.close()
    c = db.connect()
    before = dict(c.execute("SELECT * FROM rulesets WHERE id='art'").fetchone())
    response = api.post('/_hmc/routing/rulesets/art/enabled',
                        data={'prompts': 'ignored', 'target': 'missing', 'return_to': 'settings'}, follow_redirects=False)
    assert response.status_code == 303 and response.headers['location'] == '/_hmc/settings?m=saved#routing-rule-art'
    after = dict(c.execute("SELECT * FROM rulesets WHERE id='art'").fetchone())
    assert after == {**before, 'enabled': 0, 'state': 'Stopped', 'revision': before['revision'] + 1}
    assert c.execute("SELECT action FROM audit ORDER BY id DESC LIMIT 1").fetchone()[0] == 'ruleset.toggle'
    response = api.post('/_hmc/routing/rulesets/art/enabled', data={'enabled': '1'}, follow_redirects=False)
    assert response.status_code == 303 and response.headers['location'] == '/_hmc/routing/rule/art?m=saved'
    resumed = dict(c.execute("SELECT * FROM rulesets WHERE id='art'").fetchone())
    assert resumed['state'] == 'Trying' and resumed['revision'] > before['revision']
    assert not routing.ready(routing.get_ruleset(c, 'art'))
    assert api.post('/_hmc/routing/rulesets/missing/enabled').status_code == 404
    c.close()


def test_toggle_requires_an_admin(client):
    r = client.post('/_hmc/routing/rulesets/art/enabled', data={'enabled': '1'}, follow_redirects=False)
    assert r.status_code == 303 and '/login' in r.headers['location']
    from conftest import setup_admin
    setup_admin(client)
    login(client)
    c = db.connect()
    c.execute('UPDATE users SET is_admin=0 WHERE handle=?', (ADMIN,))
    assert client.post('/_hmc/routing/rulesets/art/enabled', data={'enabled': '1'}).status_code == 404
    assert c.execute("SELECT COUNT(*) FROM audit WHERE action='ruleset.toggle'").fetchone()[0] == 0
    c.close()


def test_decision_cards_hide_editing_and_preview_without_writes(api, monkeypatch):
    c = db.connect()
    c.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
              "SELECT 'art', 'Art', upstream, '/art', contract, state, gate, 0 FROM apps WHERE app='demo'")
    api.put('/_hmc/api/routing/rulesets/art', json={
        'label': '<Art>', 'source': 'demo', 'target': 'art', 'prompts': ['a painting']})
    first = _preview_receipt(c, 1, label='<script>name</script>')
    second = _preview_receipt(c, 2, label='', filename='<file>.jpg')
    _preview_score(c, first)
    _preview_score(c, second)
    before = c.execute('SELECT COUNT(*) FROM audit').fetchone()[0]
    def no_calls(*args, **kwargs):
        pytest.fail('A preview must not call an app')
    monkeypatch.setattr(routing, '_call', no_calls)
    page = api.get('/_hmc/routing').text
    rule = api.get('/_hmc/routing/rule/art').text
    card = re.search(r'<section class="hmc-ruleset">.*?</section>', rule, re.S).group(0)
    assert '<h1>&lt;Art&gt;</h1>' in rule
    assert c.execute('SELECT COUNT(*) FROM audit').fetchone()[0] == before
    assert 'demo → art' in card and 'Readiness' in card and 'Not measured' in card
    assert '&lt;script&gt;name&lt;/script&gt;' in card and '&lt;file&gt;.jpg' in card
    assert 'href="/_hmc/open?uri=hm%3A%2F%2Fdemo%2Fphoto%2F1"' in card
    assert '>Measure</button>' in card and '>Stop</button>' in card
    assert '>Start copying</button>' not in card and '<textarea' not in card and '<select' not in card
    assert 'estimates' not in card and 'Coupling' not in card and 'MIME' not in card
    assert 'data-node="r:art"' in page and 'href="/_hmc/routing/rule/art"' in page
    settings_page = api.get('/_hmc/settings').text
    assert 'href="/_hmc/routing"' in settings_page and 'id="routing-rule-art"' not in settings_page
    c.close()


@pytest.mark.parametrize('path, data, retained, opened', [
    ('workflows', {'n': '1', 'show': '0', 'w0_label': 'Kept', 'w0_filename': '(', 'w0_targets': 'demo'}, 'value="Kept"',
     r'<h1>Kept</h1>'),
    ('rulesets', {'id': 'art', 'source': 'demo', 'target': 'demo', 'prompts': 'Kept', 'examples': 'bad'}, '>Kept</textarea>',
     r'<h1>Add copy rule</h1>'),
    ('settings', {'routing.default_app': '', 'routing.retention_days': 'bad'}, 'value="bad"', r'role="alert"'),
])
def test_errors_answer_on_their_rules_page_and_retain_values(api, path, data, retained, opened):
    r = api.post('/_hmc/routing/' + path, data=data)
    assert r.status_code == 400 and retained in r.text
    assert re.search(opened, r.text) and 'role="alert"' in r.text
    if path != 'settings':
        assert 'href="/_hmc/routing"' in r.text and 'id="board"' not in r.text    # the rule's page, Back to the board


def test_rule_cards_render_read_only_without_a_server(routing_store):
    from app import pages
    con = routing_store
    routing.save_ruleset(con, ADMIN, {'id': 'art', 'label': '<Art>', 'source': 'demo', 'target': 'art',
                                     'prompts': ['a painting']})
    rid = _preview_receipt(con, 1, label='', filename='<file>.jpg')
    _preview_score(con, rid)
    before = con.total_changes
    card = pages._rule_card(routing.rule_views(con)[0])
    assert '&lt;file&gt;.jpg' in card     # the label is the panel's summary now
    assert 'Would go to art' in card and 'Readiness' in card and 'Not measured' in card
    assert 'href="/_hmc/open?uri=hm%3A%2F%2Fdemo%2Fphoto%2F1"' in card
    assert '>Start copying</button>' not in card and '<textarea' not in card and '<select' not in card
    assert '>Measure</button>' in card and '>Stop</button>' in card
    assert con.total_changes == before


def test_switch_preserves_data_and_off_skips_classification(routing_store, monkeypatch):
    con = routing_store
    routing.save_ruleset(con, ADMIN, {'id': 'art', 'source': 'demo', 'target': 'art', 'prompts': ['a painting']})
    install_measurement(con, ADMIN, readiness('art', 0.5))
    before = dict(con.execute("SELECT * FROM rulesets WHERE id='art'").fetchone())
    assert routing.toggle_ruleset(con, ADMIN, 'art', False)
    stopped = dict(con.execute("SELECT * FROM rulesets WHERE id='art'").fetchone())
    assert stopped == {**before, 'enabled': 0, 'state': 'Stopped', 'revision': before['revision'] + 1}
    assert not routing.toggle_ruleset(con, ADMIN, 'missing', True)
    monkeypatch.setattr(routing, '_call', lambda *a, **kw: pytest.fail('Off must not classify'))
    rid = _preview_receipt(con, 1)
    assert routing.auto_route(con, lambda _: '', rid) == []
    assert routing.toggle_ruleset(con, ADMIN, 'art', True)
    resumed = routing.get_ruleset(con, 'art')
    assert resumed['state'] == 'Trying' and not resumed['ready']


def test_get_apps_carries_a_declared_scan_and_only_that(api):
    """contract 1.64 (hmkit#504): the phone's Scan quick action lists the apps declaring a scan.
    One that does not, one taking no PDF and an into_only one carry none."""
    _destination()
    c = db.connect()
    c.execute("UPDATE access SET applied=1 WHERE handle=?", (ADMIN,))   # GET apps lists an applied grant
    for app, accepts, extra in (("demo", ["text/plain", "application/pdf"], {}),
                                ("art", ["text/plain"], {})):
        doc = json.loads(c.execute("SELECT contract FROM apps WHERE app=?", (app,)).fetchone()[0])
        doc["ingest"] = {**doc["ingest"], "accepts": accepts, "scan": {"label": "Scan a note", "hint": "note"}, **extra}
        c.execute("UPDATE apps SET contract=? WHERE app=?", (json.dumps(doc), app))
    c.commit()
    got = api.get("/_hmc/api/apps").json()
    by = {a["app"]: a for a in got["apps"]}
    assert "demo" in by, got
    assert by["demo"]["scan"] == {"label": "Scan a note", "hint": "note"}
    assert "scan" not in by["art"]                        # it takes no PDF: the phone sends one
    _into_only(c)
    c.commit()
    c.close()
    assert "scan" not in {a["app"]: a for a in api.get("/_hmc/api/apps").json()["apps"]}["demo"]


def test_a_slow_app_queues_only_its_own_deliveries(monkeypatch):
    """HMC#506: ten photos to a slow HMFoto held every delivery thread, and a scan to HMFin waited
    40-73 s behind them. Each destination now has its own lane."""
    import asyncio
    import threading
    from app import web
    gate = threading.Event()

    def send(handle, sid, picks, stamps=None):
        if picks[0]["app"] == "slow":
            gate.wait(5)
        return [1], ""
    monkeypatch.setattr(web, "_send_checked", send)
    assert web._lane([{"app": "slow"}]) is web._lane([{"app": "slow"}])
    assert web._lane([{"app": "slow"}]) is not web._lane([{"app": "fast"}])

    async def run():
        photos = [asyncio.ensure_future(web._deliver("h", str(i), [{"app": "slow"}])) for i in range(12)]
        await asyncio.sleep(0.05)
        t = time.monotonic()
        scan = await asyncio.wait_for(web._deliver("h", "scan", [{"app": "fast"}]), 2)
        waited = time.monotonic() - t
        gate.set()
        await asyncio.gather(*photos)
        return scan, waited
    scan, waited = asyncio.run(run())
    assert scan == ([1], "") and waited < 1


def test_board_links_set_targets_and_sources_through_the_saves(api):
    """HMC#516 (docs/architecture.md): a wire drawn on the board is the form's save."""
    _destination()
    link = lambda f, t, on="1": api.post("/_hmc/routing/link", data={"from": f, "to": t, "on": on}, follow_redirects=False)
    assert api.post("/_hmc/routing/workflows", data={"n": "1", "w0_label": "Notes", "w0_targets": "demo",
                                                     "w0_enabled": "1"}, follow_redirects=False).status_code == 303
    assert link("w:0", "a:art").status_code == 303
    assert [t["app"] for t in routing.workflows(db.connect())[0]["targets"]] == ["demo", "art"]
    assert link("w:0", "a:demo", "0").status_code == 303
    assert [t["app"] for t in routing.workflows(db.connect())[0]["targets"]] == ["art"]
    r = link("w:0", "a:art", "0")                       # the last target stays
    assert r.status_code == 400 and "at least one app" in r.text
    assert link("w:0", "a:nope").status_code == 400
    assert api.post("/_hmc/routing/rulesets", data={"id": "art", "label": "Art", "source": "demo", "target": "art",
                                                    "prompts": "a painting", "enabled": "1"},
                    follow_redirects=False).status_code == 303
    page = api.get("/_hmc/routing").text
    links = json.loads(html.unescape(re.search(r'data-links="([^"]*)"', page).group(1)))
    assert {"from": "w:0", "to": "a:art", "tone": "person"} in links
    assert {"from": "r:art", "to": "a:art", "tone": "trying"} in links and {"from": "s:demo", "to": "r:art", "tone": "trying"} in links
    assert link("r:art", "a:demo", "0").status_code == 400   # a copy rule always has a target
    assert link("s:upload", "a:demo").status_code == 400     # these two do not link
