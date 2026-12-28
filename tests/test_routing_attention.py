"""Recovered uploads leave history intact and disappear from every Attention read (refs #539)."""
import hashlib
import json
import time
from contextlib import closing

import pytest

from app import attention, backup, db, routing
from conftest import ADMIN


def con_():
    return closing(db.connect())


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(attention, "UPDATES", {"at": 0.0, "hmc": [], "apps": {}, "plan": {}})
    monkeypatch.setattr(attention, "OOM", {"at": 0.0, "kills": []})
    monkeypatch.setattr(backup, "LAST_ERROR", None)


def receipt(con, **changes):
    row = dict(at=int(time.time()), handle=ADMIN, sha256=hashlib.sha256(b"invented video").hexdigest(),
               filename="clip.mov", app="archive", via="upload", result="failed")
    row.update(changes)
    columns = ",".join(row)
    marks = ",".join("?" for _ in row)
    return con.execute(f"INSERT INTO receipts({columns}) VALUES ({marks})", tuple(row.values())).lastrowid


def assert_attention(client, expected):
    response = client.get("/_hmc/api/attention")
    assert response.status_code == 200
    found = response.json()
    assert {i["key"] for i in found["items"]} == ({f"uploads:{ADMIN}"} if expected else set())
    assert found["summary"] == dict(level="yellow" if expected else "green", red=0,
                                    yellow=int(bool(expected)), acked=0)
    badge = client.get("/_hmc/api/badges")
    assert badge.status_code == 200
    assert badge.json()["total"] == badge.json()["hmc"]["attention"] == int(bool(expected))
    assert badge.json()["apps"] == []
    page = client.get("/_hmc/attention")
    assert page.status_code == 200
    assert (f'uploads:{ADMIN}' in page.text) == bool(expected)
    if expected:
        [item] = found["items"]
        assert item["subject"] == "Failed uploads"
        assert item["facts"] == []
        assert not any(char.isdigit() for char in item["text"] + item["status"] + item["reason"])



@pytest.mark.parametrize("result", ["delivered", "duplicate"])
def test_independent_resend_recovers_only_matching_file_and_preserves_history(admin, result):
    with con_() as con:
        # Legacy failure: no resend link, no operation metadata. The other file still needs help.
        failed = receipt(con)
        still_failing = receipt(con, sha256=hashlib.sha256(b"another video").hexdigest(), filename="other.mov")
    assert_attention(admin, [failed, still_failing])
    with con_() as con:
        recovered = receipt(con, result=result, filename="renamed.mov", uri="hm://archive/file/recovered",
                            file_op="{}")
        before = routing.receipts(con, ADMIN)
    assert_attention(admin, [still_failing])
    # A second fresh read changes no receipt and does not acknowledge the failure.
    assert_attention(admin, [still_failing])
    with con_() as con:
        assert routing.receipts(con, ADMIN) == before
        assert [(r["id"], r["result"]) for r in before] == [
            (recovered, result), (still_failing, "failed"), (failed, "failed")]
        assert not con.execute("SELECT 1 FROM attention_ack").fetchone()
    history = admin.get("/_hmc/api/receipts")
    assert history.status_code == 200
    assert {r["id"]: r["result"] for r in history.json()["receipts"]} == {
        recovered: result, still_failing: "failed", failed: "failed"}


@pytest.mark.parametrize("changes", [
    {"result": "pending"}, {"result": "refused"}, {"result": "undone"}, {"result": "failed"},
    {"handle": "synthetic-other"}, {"app": "another-archive"},
    {"into_uri": "hm://archive/album/other"}, {"hint": "different-kind"},
    {"sha256": hashlib.sha256(b"different content, same filename").hexdigest()},
    {"sha256": None}, {"sha256": ""}, {"at": 1},
])
def test_unfinished_or_unrelated_resend_keeps_failure(admin, changes):
    with con_() as con:
        failed = receipt(con)
        newer = receipt(con, **({"result": "delivered"} | changes))
    assert_attention(admin, [failed, newer] if changes.get("result") == "failed" else [failed])


@pytest.mark.parametrize("sha", [None, ""])
def test_unknown_original_content_cannot_be_recovered_by_filename(admin, sha):
    with con_() as con:
        failed = receipt(con, sha256=sha)
        receipt(con, sha256=sha, result="delivered")
    assert_attention(admin, [failed])


@pytest.mark.parametrize("field,value", [("into_uri", "hm://archive/album/one"), ("hint", "label:one")])
def test_target_and_hint_must_match_in_both_directions(admin, field, value):
    with con_() as con:
        failed = receipt(con, **{field: value})
        receipt(con, result="delivered")
    assert_attention(admin, [failed])
    with con_() as con:
        receipt(con, result="duplicate", **{field: value})
    assert_attention(admin, [])


def test_prior_success_does_not_hide_new_failure_and_undo_reopens_it(admin):
    with con_() as con:
        receipt(con, result="delivered")
        failed = receipt(con)
    assert_attention(admin, [failed])
    with con_() as con:
        recovered = receipt(con, result="delivered")
    assert_attention(admin, [])
    with con_() as con:
        routing._result(con, recovered, "undone", "")
    assert_attention(admin, [failed])


def test_three_failures_are_one_item_until_the_last_success(admin):
    with con_() as con:
        failures = [receipt(con, source=f"synthetic-source:{n}",
                            sha256=hashlib.sha256(f"synthetic-{n}".encode()).hexdigest(),
                            result="refused" if n == 2 else "failed") for n in range(3)]
    assert_attention(admin, failures)
    for n in range(3):
        with con_() as con:
            receipt(con, source=f"synthetic-source:{n}", result="delivered",
                    sha256=hashlib.sha256(f"synthetic-{n}".encode()).hexdigest())
        assert_attention(admin, failures[n + 1:])
    with con_() as con:
        assert con.execute("SELECT count(*) FROM receipts").fetchone()[0] == 6


@pytest.mark.parametrize("result", ["delivered", "duplicate"])
def test_same_source_resend_can_change_bytes_without_hiding_another_source(admin, result):
    with con_() as con:
        failed = receipt(con, source="synthetic-source:one", at=int(time.time()) - 9 * 86400)
        receipt(con, source="synthetic-source:other", result=result,
                sha256=hashlib.sha256(b"fresh export").hexdigest())
    assert_attention(admin, [failed])
    with con_() as con:
        receipt(con, source="synthetic-source:one", result=result,
                sha256=hashlib.sha256(b"fresh export").hexdigest())
    assert_attention(admin, [])


def test_another_accounts_failure_is_absent_and_cannot_be_acknowledged(admin):
    from app import accounts
    with con_() as con:
        accounts.create(con, ADMIN, "synthetic-other", "Synthetic Other", "invented passphrase", is_admin=True)
        receipt(con, handle="synthetic-other")
    assert_attention(admin, [])
    assert admin.get("/_hmc/attention/item?key=uploads:synthetic-other").status_code == 404
    assert admin.post("/_hmc/api/attention/ack", json={"key": "uploads:synthetic-other"}).status_code == 400
    with con_() as con:
        failed = receipt(con)
    assert_attention(admin, [failed])
    with con_() as con:
        receipt(con, result="delivered")
    assert_attention(admin, [])             # the other account remains unresolved
    with con_() as con:
        assert len(routing.attention_items(con)) == 1
        assert attention.light(ADMIN)["yellow"] == 0
        assert attention.light("synthetic-other")["yellow"] == 1


def test_upload_acknowledgement_clears_and_a_new_failure_returns(admin):
    with con_() as con:
        receipt(con)
    key = f"uploads:{ADMIN}"
    response = admin.post("/_hmc/api/attention/ack", json={"key": key, "dismiss": True})
    assert response.status_code == 200 and response.json()["items"] == []
    assert admin.get("/_hmc/api/badges").json()["total"] == 0
    with con_() as con:
        receipt(con, result="delivered")
    assert_attention(admin, [])
    with con_() as con:
        receipt(con)
    assert_attention(admin, [key])


def test_send_keeps_overwrite_intent_after_spool_cleanup(admin, monkeypatch):
    """An overwrite and an ordinary copy of the same bytes are different operations."""
    with con_() as con:
        doc = {"app": "archive", "ingest": {"url": "ingest", "accepts": ["video/*"]}}
        con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                    "VALUES ('archive','Archive','http://example.invalid/','/archive',?,'enrolled','{}',0)",
                    (json.dumps(doc),))
        outcome = [503, None]
        monkeypatch.setattr(routing, "_call", lambda *a, **kw: tuple(outcome))

        def send(**metadata):
            sp = routing.spool(con, ADMIN, "clip.mov", "video/quicktime", b"invented video")
            for key, value in metadata.items():
                con.execute(f"UPDATE ingest_spool SET {key}=? WHERE id=?", (value, sp["id"]))
            [rid] = routing.send(con, lambda who: "test-token", ADMIN, sp["id"], [{"app": "archive"}])
            if outcome[0] == 503:
                routing._result(con, rid, "failed", "synthetic outage")
                routing.finish_spool(con, sp["id"])
            assert not (routing.spool_dir() / sp["id"]).exists()
            return rid

        failed = send(overwrite="1", taken="2026-01-02T03:04:05Z", place="12.3,45.6")
        outcome[:] = [201, {"from": {"uri": "hm://archive/file/one"}}]
        send()                         # delivering bytes alone did not retry the overwrite
        assert [i["key"] for i in routing.attention_items(con)] == [f"uploads:{ADMIN}"]
        send(overwrite="1", taken="2026-01-02T03:04:05Z", place="12.3,45.6", overwrite_manual="1")
        assert [i["key"] for i in routing.attention_items(con)] == [f"uploads:{ADMIN}"]
        send(overwrite="1", taken="2026-02-02T03:04:05Z", place="12.3,45.6")
        assert [i["key"] for i in routing.attention_items(con)] == [f"uploads:{ADMIN}"]
        send(overwrite="1", taken="2026-01-02T03:04:05Z", place="12.3,45.7")
        assert [i["key"] for i in routing.attention_items(con)] == [f"uploads:{ADMIN}"]
        send(overwrite="1", taken="2026-01-02T03:04:05Z", place="12.3,45.6", overwrite_manual="0")
        assert routing.attention_items(con) == []


def test_legacy_schema_migrates_without_changing_receipts(admin):
    with con_() as con:
        failed = receipt(con)
        # Recreate the pre-fix schema, then exercise the same migration used at startup.
        con.execute("ALTER TABLE receipts DROP COLUMN file_op")
        before = routing.receipts(con, ADMIN)
        routing.init(con)
        routing.init(con)                # startup is repeatable
        assert [{k: v for k, v in r.items() if k != "file_op"}
                for r in routing.receipts(con, ADMIN)] == before
        receipt(con, result="delivered", file_op="{}")
        assert failed not in [int(i["key"].split(":")[1]) for i in routing.attention_items(con)]
