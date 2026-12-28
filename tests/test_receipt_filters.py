"""Receipts by status and file-name pattern, filtered before paging; a row opens its exact item or
its own page (contract 1.69, #543)."""
import time
from contextlib import closing

from fastapi.testclient import TestClient

from app import accounts, db
from app.web import app
from conftest import ADMIN, login

OTHER, OTHER_PW = "synthetic-anna", "birch lantern ember pond"


def receipt(con, **changes):
    row = dict(at=int(time.time()), handle=ADMIN, sha256="0" * 64, filename="note.txt", app="hmfoto",
               via="upload", result="delivered", uri=None, label=None)
    row.update(changes)
    marks = ",".join("?" for _ in row)
    return con.execute(f"INSERT INTO receipts({','.join(row)}) VALUES ({marks})", tuple(row.values())).lastrowid


def ids(response):
    assert response.status_code == 200, response.text
    return [r["id"] for r in response.json()["receipts"]], response.json()["next"]


def test_status_and_pattern_together_walk_every_match_once(admin):
    with closing(db.connect()) as con:
        old = receipt(con, filename="IMG_9412.HEIC", result="refused", detail="cannot read")
        for i in range(30):
            receipt(con, filename=f"IMG_{9500 + i}.HEIC", uri=f"hm://hmfoto/item/{i}")
        mid = receipt(con, filename="img_9413.heic", result="failed")
        receipt(con, filename="IMG_9414.JPG", result="failed")
        new = receipt(con, filename="IMG_9415.HEIC", result="refused")
        receipt(con, filename="IMG_9416.HEIC", result="refused", handle="synthetic-other")
    seen, before = [], None
    while True:
        got, before = ids(admin.get("/_hmc/api/receipts", params={
            "result": "failed,refused", "q": "*.heic", "limit": 1, **({"before": before} if before else {})}))
        seen += got
        if before is None:
            break
    assert seen == [new, mid, old]
    assert ids(admin.get("/_hmc/api/receipts", params={"q": "IMG_94??.*", "result": "failed"}))[0] == [mid + 1, mid]
    # Substring, case-folded, on the label too; a delivered match is not a failure.
    assert ids(admin.get("/_hmc/api/receipts", params={"q": "img_950", "limit": 5}))[1] is not None
    assert ids(admin.get("/_hmc/api/receipts", params={"q": "9412", "result": "delivered"}))[0] == []
    # No filter: the response before 1.69.
    assert len(ids(admin.get("/_hmc/api/receipts"))[0]) == 34
    assert admin.get("/_hmc/api/receipts", params={"result": "lost"}).status_code == 400
    assert admin.get("/_hmc/api/receipts", params={"q": "x" * 201}).status_code == 400
    # An admin's everyone view filters the same way and says whose.
    got = admin.get("/_hmc/api/receipts", params={"all": "1", "q": "IMG_9416*"}).json()["receipts"]
    assert [r["handle"] for r in got] == ["synthetic-other"]


def test_pattern_rules(admin):
    with closing(db.connect()) as con:
        umlaut = receipt(con, filename="ÄPFEL.jpg")
        bracket = receipt(con, filename="trip [1].jpg")
        label = receipt(con, filename="", label="Holiday album", uri="hm://hmfoto/album/1")
        percent = receipt(con, filename="100%_done.png")
    q = lambda text: ids(admin.get("/_hmc/api/receipts", params={"q": text}))[0]
    assert q("äpfel") == [umlaut]
    assert q("*[1].jpg") == [bracket]
    assert q("holiday") == [label]
    assert q("100%") == [percent] and q("_") == [percent]
    assert q("*.JP?") == [bracket, umlaut]
    assert q("pfel") == [umlaut] and q("pfel*") == [umlaut]


def test_words_each_match_anywhere(admin):
    """Contract 2.18: `kontoauszug 2025` and `kontoauszug*2025` both find one year's statements."""
    with closing(db.connect()) as con:
        jan = receipt(con, filename="Kontoauszug_20250101.pdf", app="hmfin")
        dec = receipt(con, filename="Kontoauszug_20261201.pdf", app="hmfin")
        receipt(con, filename="Lohn_2025.pdf", app="hmfin")
    q = lambda text: ids(admin.get("/_hmc/api/receipts", params={"q": text}))[0]
    assert q("kontoauszug 2025") == [jan] and q("2025 KONTOAUSZUG") == [jan]
    assert q("kontoauszug*2025") == [jan] and q("auszug_202?12") == [dec]
    assert q("kontoauszug lohn") == []
    page = admin.get("/_hmc/routing/activity", params={"q": "kontoauszug  2025"}).text
    assert "Kontoauszug_20250101.pdf" in page and "Kontoauszug_20261201.pdf" not in page
    assert "1 item found" in page
    assert "2 items found" in admin.get("/_hmc/routing/activity", params={"q": "kontoauszug"}).text


def test_file_content_keeps_the_copies_of_items_the_apps_find(admin, monkeypatch):
    """File content asks every app's `search` and keeps the receipts copied from what they found."""
    from app import routing
    with closing(db.connect()) as con:
        item = receipt(con, filename="Kontoauszug_1.pdf", app="hmarchivist", via="event", result="added",
                       uri="hm://hmarchivist/item/1")
        hit = receipt(con, filename="Kontoauszug_1.pdf", app="hmfin", via="auto", parent=item)
        other = receipt(con, filename="Kontoauszug_2.pdf", app="hmarchivist", via="event", result="added",
                        uri="hm://hmarchivist/item/2")
        receipt(con, filename="Kontoauszug_2.pdf", app="hmfin", via="auto", parent=other)
    asked = []

    def search(con, issue, handle, text, limit=10, deadline=3):
        asked.append((text, limit))
        yield {"app": "hmarchivist", "label": "HMArchive", "status": "ok", "partial": False,
               "rows": [{"from": {"app": "hmarchivist", "uri": "hm://hmarchivist/item/1"}}]}
        yield {"app": "slow", "label": "Slow", "status": "late", "partial": True, "rows": []}
    monkeypatch.setattr(routing, "search", search)
    page = admin.get("/_hmc/routing/activity", params={"text": "DE89 3704"}).text
    assert asked == [("DE89 3704", routing.CONTENT_LIMIT)]
    assert page.count("Kontoauszug_1.pdf") >= 2 and "Kontoauszug_2.pdf" not in page
    assert "some matches may be missing" in page and 'name="text" value="DE89 3704"' in page
    assert len(ids(admin.get("/_hmc/api/receipts"))[0]) == 4   # the API has no content filter
    assert hit
    monkeypatch.setattr(routing, "search", lambda *a, **k: iter(()))
    assert "Kontoauszug_1.pdf" not in admin.get("/_hmc/routing/activity", params={"text": "nowhere"}).text


def test_web_filters_page_and_rows_open_the_right_place(admin):
    with closing(db.connect()) as con:
        failed = receipt(con, filename="IMG_0001.HEIC", result="failed", detail="hmfoto answered HTTP 503")
        for i in range(201):
            receipt(con, filename=f"IMG_{i:04}.HEIC", result="refused")
        delivered = receipt(con, filename="IMG_9999.HEIC", uri="hm://hmfoto/item/9")
        duplicate = receipt(con, filename="IMG_9998.HEIC", result="duplicate", uri="hm://hmfoto/item/8")
        undone = receipt(con, filename="IMG_9997.HEIC", result="undone", uri="hm://hmfoto/item/7")
    page = admin.get("/_hmc/receipts", params={"result": "failed,refused", "q": "*.heic"})
    assert page.status_code == 200
    assert page.text.count('class="card tagged hmc-receipt"') == 200 and "Next 200" in page.text
    assert "IMG_9999" not in page.text
    nxt = [h.split('"')[0] for h in page.text.split('href="') if "before=" in h.split('"')[0]][0].replace("&amp;", "&")
    page2 = admin.get(nxt)
    assert page2.text.count('class="card tagged hmc-receipt"') == 2 and "Next 2" not in page2.text and "Next " not in page2.text.split("hmc-list")[-1]
    assert f'href="/_hmc/receipts/{failed}"' in page2.text
    # the time range: a preset back from now, a From/To of days, a bad one refused
    con = db.connect()
    with con:
        con.execute("UPDATE receipts SET at=at-40*86400 WHERE id=?", (failed,))
    con.close()
    recent = admin.get("/_hmc/receipts", params={"q": "IMG_*", "range": "30d", "person": "*"}).text
    assert f'href="/_hmc/receipts/{failed}"' not in recent and "IMG_9999" in recent
    assert "<summary>Last 30 days</summary>" in recent
    day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 40 * 86400))
    old = admin.get("/_hmc/receipts", params={"q": "IMG_*", "from": day, "to": day, "person": "*"}).text
    assert f'href="/_hmc/receipts/{failed}"' in old and "IMG_9999" not in old
    assert admin.get("/_hmc/receipts", params={"range": "2w"}).status_code == 400
    assert admin.get("/_hmc/receipts", params={"from": "2026-12-02", "to": "2026-12-01"}).status_code == 400
    full = admin.get("/_hmc/receipts", params={"q": "IMG_99"}).text
    assert 'href="/_hmc/open?uri=hm%3A%2F%2Fhmfoto%2Fitem%2F9"' in full
    assert 'href="/_hmc/open?uri=hm%3A%2F%2Fhmfoto%2Fitem%2F8"' in full
    assert f'href="/_hmc/receipts/{undone}"' in full and "item%2F7" not in full
    detail = admin.get(f"/_hmc/receipts/{failed}")
    assert detail.status_code == 200 and "HMC could not deliver it" in detail.text and "HTTP 503" in detail.text
    assert "/_hmc/open" not in detail.text and "Undo" not in detail.text
    dup = admin.get(f"/_hmc/receipts/{duplicate}").text
    assert "already had this file" in dup and "item%2F8" in dup and "Undo" not in dup
    assert "Undo: remove from hmfoto" in admin.get(f"/_hmc/receipts/{delivered}").text
    assert admin.get("/_hmc/receipts", params={"result": "lost"}).status_code == 400


def test_a_member_sees_only_their_own_receipt_pages(admin):
    with closing(db.connect()) as con:
        assert accounts.create(con, ADMIN, OTHER, "Anna", OTHER_PW) is None
        mine = receipt(con)
        theirs = receipt(con, handle=OTHER, result="refused")
    member = TestClient(app)
    login(member, OTHER, OTHER_PW)
    assert member.get(f"/_hmc/receipts/{mine}").status_code == 404
    assert member.get(f"/_hmc/receipts/{theirs}").status_code == 200
    assert member.get("/_hmc/receipts/nope").status_code == 404
    assert member.post("/_hmc/routing/activity/again", data={"result": "refused"},
                       headers={"Origin": "http://testserver"}).status_code == 404
    assert ids(member.get("/_hmc/api/receipts", params={"all": "1"}))[0] == [theirs]
    assert "<dt>By</dt><dd>synthetic-anna</dd>" in admin.get(f"/_hmc/receipts/{theirs}").text


def test_routing_is_one_page_with_two_views_and_a_member_gets_activity_alone(admin):
    """Receipts are Routing's Activity view (hmkit blocks/ui.md "Views are icons"): an admin switches
    between the rule board and everyone's receipts, each row saying whose; a member lands on their own."""
    with closing(db.connect()) as con:
        assert accounts.create(con, ADMIN, OTHER, "Anna", OTHER_PW) is None
        receipt(con)
        receipt(con, handle=OTHER, filename="anna.txt")
    page = admin.get("/_hmc/routing/activity").text
    assert '<nav class="views"' in page and 'href="/_hmc/routing" aria-label="Rules"' in page
    assert 'href="/_hmc/routing/activity" aria-current="page" aria-label="Activity"' in page
    assert "by synthetic-anna" in page and 'name="person"' not in page
    assert 'href="/_hmc/routing/activity" aria-label="Activity"' in admin.get("/_hmc/routing").text
    old = admin.get("/_hmc/receipts?result=delivered", follow_redirects=False)
    assert old.status_code == 301 and old.headers["location"] == "/_hmc/routing/activity?result=delivered"
    member = TestClient(app)
    login(member, OTHER, OTHER_PW)
    r = member.get("/_hmc/routing", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/_hmc/routing/activity"
    mine = member.get("/_hmc/routing/activity").text
    assert "anna.txt" in mine and "note.txt" not in mine and '<nav class="views"' not in mine
