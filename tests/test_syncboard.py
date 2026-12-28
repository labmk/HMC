"""Contract 1.66 §4 (HMC#545): the sync board, one photo-library policy per person. Conditional
writes, presets clamped to what the photo app declares, `since` as the activation baseline, and
nobody reads another person's board."""
import json

from conftest import ADMIN, ADMIN_PW, login

from app import appstate, db, syncboard

PW = "birch amber river stone"
PHOTO = {"contract": "1.66", "app": "hmfoto", "photo_sync": {
    "path": "api/hm/photo-sync", "rows": {"new_items": ["to_hmfoto", "to_device"],
                                          "deleted_items": ["to_hmfoto", "to_device"]}}}


def H(tok, rev=None):
    h = {"Authorization": "Bearer " + tok}
    if rev is not None:
        h["If-Match"] = f'"{rev}"'
    return h


def _bearer(c, user=ADMIN, pw=ADMIN_PW):
    tok = login(c, user, pw)["access_token"]
    c.cookies.clear()
    return tok


def _photo_app():
    con = db.connect()
    try:
        con.execute("INSERT INTO apps (app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES ('hmfoto', 'HMFoto', 'http://x', '/hmfoto', ?, 'enrolled', '', 0)", (json.dumps(PHOTO),))
        con.commit()
    finally:
        con.close()


def test_without_a_photo_app_every_row_is_off(admin):
    tok = _bearer(admin)
    assert admin.get("/_hmc/api/sync-board").status_code == 401
    b = admin.get("/_hmc/api/sync-board", headers=H(tok)).json()
    assert b["revision"] == 0 and b["app"] is None and b["sync"] is False and b["updated"] is None
    assert all(r == {"value": "off", "allowed": ["off"], "since": None} for r in b["rows"].values())
    assert set(b["rows"]) == set(syncboard.ROWS) and b["devices"] == []


def test_conditional_writes(admin):
    _photo_app()
    tok = _bearer(admin)
    assert admin.put("/_hmc/api/sync-board", headers=H(tok), json={"sync": True}).status_code == 428
    r = admin.put("/_hmc/api/sync-board", headers=H(tok, 0), json={"sync": True, "rows": {"deleted_items": "both"}})
    assert r.status_code == 200 and r.json()["revision"] == 1 and r.json()["rows"]["deleted_items"]["value"] == "both"
    stale = admin.put("/_hmc/api/sync-board", headers=H(tok, 0), json={"sync": False})
    assert stale.status_code == 412 and stale.json()["current"]["revision"] == 1
    assert admin.get("/_hmc/api/sync-board", headers=H(tok)).json()["sync"] is True     # nothing written


def test_refusals_write_nothing(admin):
    _photo_app()
    tok = _bearer(admin)
    for body in ({"rows": {"new_items": "to_device"}},          # never offered for new items
                 {"rows": {"new_albums": "both"}},               # not declared by the app
                 {"rows": {"nope": "off"}}, {"preset": "nope"}, {"sync": "yes"},
                 {"cleanup": {"after_days": 0}}, {"cleanup": {"after_days": 3651}}, {"other": 1}):
        assert admin.put("/_hmc/api/sync-board", headers=H(tok, 0), json=body).status_code == 400, body
    assert admin.get("/_hmc/api/sync-board", headers=H(tok)).json()["revision"] == 0


def test_presets_clamp_to_what_is_allowed(admin):
    _photo_app()
    tok = _bearer(admin)
    b = admin.put("/_hmc/api/sync-board", headers=H(tok, 0), json={"preset": "hmfoto_primary"}).json()
    assert b["preset"] == "hmfoto_primary" and b["cleanup"]["after_days"] == 30
    assert {k: v["value"] for k, v in b["rows"].items()} == {
        "new_items": "to_hmfoto", "new_albums": "off", "album_contents": "off",
        "deleted_items": "to_device", "deleted_albums": "off"}
    assert b["rows"]["new_items"]["allowed"] == ["off", "to_hmfoto"]
    b = admin.put("/_hmc/api/sync-board", headers=H(tok, 1), json={"rows": {"deleted_items": "both"}}).json()
    assert b["preset"] == "custom"
    b = admin.put("/_hmc/api/sync-board", headers=H(tok, 2), json={"preset": "equal"}).json()
    assert b["preset"] == "equal" and b["cleanup"]["after_days"] is None and b["cleanup"]["since"] is None


def test_since_moves_only_when_the_value_does(admin, monkeypatch):
    _photo_app()
    tok = _bearer(admin)
    monkeypatch.setattr(syncboard, "_now", lambda: 1_800_000_000)
    b = admin.put("/_hmc/api/sync-board", headers=H(tok, 0), json={"rows": {"deleted_items": "to_hmfoto"}}).json()
    first = b["rows"]["deleted_items"]["since"]
    monkeypatch.setattr(syncboard, "_now", lambda: 1_800_000_100)
    b = admin.put("/_hmc/api/sync-board", headers=H(tok, 1), json={"sync": True}).json()
    assert b["rows"]["deleted_items"]["since"] == first
    b = admin.put("/_hmc/api/sync-board", headers=H(tok, 2), json={"rows": {"deleted_items": "off"}}).json()
    assert b["rows"]["deleted_items"]["since"] is None
    b = admin.put("/_hmc/api/sync-board", headers=H(tok, 3), json={"rows": {"deleted_items": "to_hmfoto"}}).json()
    assert b["rows"]["deleted_items"]["since"] != first        # turned on again: earlier deletes stay out


def test_one_board_per_person(admin):
    _photo_app()
    tok = _bearer(admin)
    assert admin.post("/_hmc/api/people", headers=H(tok),
                      json={"handle": "marta", "display": "Marta", "passphrase": PW}).status_code == 201
    admin.put("/_hmc/api/sync-board", headers=H(tok, 0), json={"preset": "device_primary"})
    admin.put("/_hmc/api/sync-board/devices/phone-1", headers=H(tok), json={"name": "Mine"})
    itok = _bearer(admin, "marta", PW)
    b = admin.get("/_hmc/api/sync-board", headers=H(itok)).json()
    assert b["revision"] == 0 and b["devices"] == []


def test_devices_report_their_own_last_run(admin):
    tok = _bearer(admin)
    run = {"kind": "force", "finished": "2026-12-04T08:00:00Z", "uploaded": 3, "freed": 2, "freed_bytes": 9}
    r = admin.put("/_hmc/api/sync-board/devices/phone-1", headers=H(tok), json={"name": "Phone", "last_run": run})
    assert r.status_code == 200 and r.json()["last_run"] == {**run, "deleted": 0, "failed": 0}
    # a report without last_run keeps the previous one
    assert admin.put("/_hmc/api/sync-board/devices/phone-1", headers=H(tok),
                     json={"name": "Phone"}).json()["last_run"]["kind"] == "force"
    for dev, body in (("bad id!", {}), ("p", {"last_run": {"kind": "x", "finished": "2026-12-04T08:00:00Z"}}),
                      ("p", {"last_run": {"kind": "sync", "finished": "today"}}), ("p", {"name": "x" * 81})):
        assert admin.put(f"/_hmc/api/sync-board/devices/{dev}", headers=H(tok), json=body).status_code in (400, 404)
    assert [d["device"] for d in admin.get("/_hmc/api/sync-board", headers=H(tok)).json()["devices"]] == ["phone-1"]


def test_the_photo_app_reads_every_saved_board(admin):
    _photo_app()
    tok = _bearer(admin)
    admin.put("/_hmc/api/sync-board", headers=H(tok, 0), json={"sync": True, "rows": {"deleted_items": "to_hmfoto"}})
    con = db.connect()
    try:
        row = con.execute("SELECT * FROM apps WHERE app='hmfoto'").fetchone()
        st = appstate.state(con, row)
    finally:
        con.close()
    b = st["sync_boards"][ADMIN]
    assert b["revision"] == 1 and b["sync"] is True and b["rows"]["deleted_items"]["value"] == "to_hmfoto"
    assert "allowed" not in b["rows"]["deleted_items"] and "devices" not in b


def test_the_page_saves_through_the_same_rules(admin):
    """`/_hmc/sync`, the board a phone opens in a web view: forms only, a stale save shows the
    current board instead of merging."""
    _photo_app()
    page = admin.get("/_hmc/sync")
    assert page.status_code == 200 and 'name="row:deleted_items"' in page.text
    assert 'name="row:new_albums"' not in page.text and "Not available yet" in page.text
    r = admin.post("/_hmc/sync", data={"revision": "0", "preset": "hmfoto_primary"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/_hmc/sync?m=sync"
    form = {"revision": "1", "sync": "on", "row:deleted_items": "both", "after_days": "7", "action": "save"}
    stale = admin.post("/_hmc/sync", data={**form, "revision": "0"})
    assert stale.status_code == 409 and "Changed on another device" in stale.text
    assert admin.post("/_hmc/sync", data={**form, "after_days": "x"}).status_code == 400
    assert admin.post("/_hmc/sync", data=form, follow_redirects=False).status_code == 303
    b = syncboard.read(db.connect(), ADMIN)
    assert b["revision"] == 2 and b["sync"] is True and b["preset"] == "custom"
    assert b["rows"]["deleted_items"]["value"] == "both" and b["cleanup"] == {**b["cleanup"], "after_days": 7, "keep_favourites": False}
