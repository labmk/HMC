"""A compatible copy linked to a failed upload resolves it in Attention, keeps both receipts and
gives the copy none of the original's identity (contract 1.68, #544)."""
import hashlib
import time
from contextlib import closing

import pytest

from app import attention, backup, db, routing
from conftest import ADMIN

HEIC = hashlib.sha256(b"invented heic").hexdigest()
JPEG = hashlib.sha256(b"invented jpeg export").hexdigest()
OTHER = hashlib.sha256(b"invented unrelated file").hexdigest()


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(attention, "UPDATES", {"at": 0.0, "hmc": [], "apps": {}, "plan": {}})
    monkeypatch.setattr(attention, "OOM", {"at": 0.0, "kills": []})
    monkeypatch.setattr(backup, "LAST_ERROR", None)


def receipt(con, **changes):
    row = dict(at=int(time.time()), handle=ADMIN, sha256=HEIC, filename="photo.heic", app="hmfoto",
               via="upload", result="refused", source="ios-local:invented-1", file_op="{}")
    row.update(changes)
    marks = ",".join("?" for _ in row)
    return con.execute(f"INSERT INTO receipts({','.join(row)}) VALUES ({marks})", tuple(row.values())).lastrowid


def copy(con, **changes):
    return receipt(con, **{"sha256": JPEG, "filename": "photo.jpg", "source": None, "result": "delivered",
                           "uri": "hm://hmfoto/item/1", **changes})


def flagged(con):
    return [i["key"] for i in routing.attention_items(con)]


def link(client, original, by):
    return client.post(f"/_hmc/api/receipts/{original}/recovery", json={"by": by})


def test_linked_copy_resolves_its_file_only_and_undo_brings_it_back(admin):
    with closing(db.connect()) as con:
        unrelated = receipt(con, sha256=OTHER, source="ios-local:invented-2", filename="other.heic")
        first = receipt(con, result="failed")
        second = receipt(con)
        jpeg = copy(con)
    r = link(admin, second, jpeg)
    assert r.status_code == 200 and r.json() == {"original": second, "by": jpeg, "state": "resolved"}
    with closing(db.connect()) as con:
        # Both attempts of the HEIC are resolved; the unrelated refusal keeps Attention open.
        assert flagged(con) == [f"uploads:{ADMIN}"]
        con.execute("DELETE FROM receipts WHERE id=?", (unrelated,))
        assert flagged(con) == []
        receipt(con, sha256=OTHER, source="ios-local:invented-2", filename="other.heic")
        receipt(con, sha256=OTHER, source="ios-local:invented-2", result="delivered", uri="hm://hmfoto/item/2")
        assert flagged(con) == []
        # History keeps both, and the copy has no part of the original's identity.
        rows = {r["id"]: r for r in routing.receipts(con, ADMIN)}
        assert rows[first]["result"] == "failed" and rows[second]["result"] == "refused"
        assert (rows[jpeg]["sha256"], rows[jpeg]["source"]) == (JPEG, None)
        assert routing.sources(con, ADMIN)[0] and HEIC not in [s["sha256"] for s in routing.sources(con, ADMIN)[0]]
        con.execute("UPDATE receipts SET result='undone' WHERE id=?", (jpeg,))
        assert flagged(con) == [f"uploads:{ADMIN}"]
    assert link(admin, second, jpeg).json()["state"] == "lapsed"
    with closing(db.connect()) as con:
        # Another live copy linked to the same file keeps it resolved after an undo.
        again = copy(con, uri="hm://hmfoto/item/3")
    assert link(admin, second, again).json()["state"] == "resolved"
    with closing(db.connect()) as con:
        assert flagged(con) == []
    got = {r["id"]: r for r in admin.get("/_hmc/api/receipts").json()["receipts"]}
    assert got[jpeg]["recovers"] == second and got[again]["recovers"] == second and got[first]["recovers"] is None


def test_a_later_failure_of_the_same_file_shows_on_its_own(admin):
    with closing(db.connect()) as con:
        original = receipt(con)
        jpeg = copy(con)
    assert link(admin, original, jpeg).status_code == 200
    with closing(db.connect()) as con:
        assert flagged(con) == []
        receipt(con)
        assert flagged(con) == [f"uploads:{ADMIN}"]


def test_pending_copy_waits_and_a_duplicate_resolves(admin):
    with closing(db.connect()) as con:
        original = receipt(con)
        jpeg = copy(con, result="pending", uri=None)
    assert link(admin, original, jpeg).json()["state"] == "waiting"
    with closing(db.connect()) as con:
        assert flagged(con) == [f"uploads:{ADMIN}"]
        con.execute("UPDATE receipts SET result='failed' WHERE id=?", (jpeg,))
        # The copy failed; its own failure and the original both stay.
        assert flagged(con) == [f"uploads:{ADMIN}"]
        con.execute("UPDATE receipts SET result='duplicate', uri='hm://hmfoto/item/1' WHERE id=?", (jpeg,))
        assert flagged(con) == []
    assert link(admin, original, jpeg).json()["state"] == "resolved"


def test_refusals(admin):
    with closing(db.connect()) as con:
        original = receipt(con)
        foreign = copy(con, handle="synthetic-other")
        wrong_app = copy(con, app="archive")
        wrong_op = copy(con, file_op='{"overwrite_manual": false, "place": null, "taken": null}')
        wrong_into = copy(con, into_uri="hm://hmfoto/album/1")
        undone = copy(con, result="undone")
        delivered = receipt(con, sha256=OTHER, result="delivered", uri="hm://hmfoto/item/9")
        later = copy(con)
        taken = copy(con)
    assert link(admin, original, foreign).status_code == 404
    assert link(admin, 999999, later).status_code == 404
    assert link(admin, original, "x").status_code == 400
    assert admin.post(f"/_hmc/api/receipts/{original}/recovery", content=b"not json").status_code == 400
    for by, error in ((wrong_app, "mismatch"), (wrong_op, "mismatch"), (wrong_into, "mismatch"),
                      (undone, "not_live"), (original, "same")):
        r = link(admin, original, by)
        assert (r.status_code, r.json()) == (409, {"error": error})
    assert link(admin, delivered, later).json() == {"error": "not_failed"}
    with closing(db.connect()) as con:
        newer = receipt(con)
    assert link(admin, newer, later).json() == {"error": "order"}
    # Replay is the same answer and one row; one copy recovers one file.
    assert link(admin, original, taken).status_code == link(admin, original, taken).status_code == 200
    assert link(admin, newer, taken).json() == {"error": "linked"}
    with closing(db.connect()) as con:
        assert con.execute("SELECT count(*) FROM receipt_recoveries").fetchone()[0] == 1


def test_retention_drops_links_with_their_receipts(admin, monkeypatch):
    monkeypatch.setattr(routing.settings, "get", lambda k, con=None: "30" if k == "routing.retention_days" else None)
    with closing(db.connect()) as con:
        original = receipt(con, at=1, source=None)
        jpeg = copy(con, at=2)
    assert link(admin, original, jpeg).status_code == 200
    with closing(db.connect()) as con:
        assert routing.retention(con) == 2
        assert con.execute("SELECT count(*) FROM receipt_recoveries").fetchone()[0] == 0


def test_receipt_queries_search_by_content_not_by_person(admin):
    """Attention (every page's bar) and the upload index ran a person's whole history per row
    when the planner picked a handle-only search: HMC stopped answering on 39k receipts
    (2026-12-04). A lookup by person alone, or by a source range, is that scan again."""
    with closing(db.connect()) as con:
        traced = []
        con.set_trace_callback(traced.append)
        routing.attention_items(con)
        routing.sources(con, ADMIN)
        con.set_trace_callback(None)
        bad = []
        for q in traced:
            if not q.lstrip().upper().startswith("SELECT") or "receipts" not in q:
                continue
            for row in con.execute("EXPLAIN QUERY PLAN " + q):
                detail = row[3]
                if "INDEX receipts_" in detail and (detail.endswith("(handle=?)") or "source>?" in detail):
                    bad.append(detail)
        assert not bad
