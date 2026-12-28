"""The ops API and its tokens (docs/architecture.md, C1), on the fake driver of
test_ops.py: a call crosses the same agent JSON a real one does."""
import json
import re
import time

import pytest

from app import apitokens, config, db, ops
from conftest import ADMIN, ADMIN_PW, login, setup_admin, section
from test_ops import GOOD, MAN, NOBOOT, deployed, hand, host, state, wait_idle  # noqa: F401

TOKEN = re.compile(r"hmc_[A-Za-z0-9_-]{43}")
READ, UPDATE, RESTART = "apps.read", "apps.update", "apps.restart"
BASE = "/_hmc/api/ops/apps"


def make(name, *scopes):
    con = db.connect()
    try:
        return apitokens.create(con, ADMIN, name, list(scopes))
    finally:
        con.close()


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


def wait_op(c, tok, op, app="hmdemo"):
    wait_idle(app)
    return c.get(f"{BASE}/{app}/operations/{op}", headers=H(tok)).json()


@pytest.fixture
def live(admin, host):
    """An admin session, the fake host with hmdemo deployed, and a client with no cookies."""
    deployed(host)
    host.boots["localhost/hmdemo:v2"], host.health["localhost/hmdemo:v2"] = True, 200
    admin.cookies.clear()
    return admin


def test_token_shape_and_unknown_scope_refused(client):
    con = db.connect()
    tok = apitokens.create(con, ADMIN, "hmctl", [READ, UPDATE])
    assert TOKEN.fullmatch(tok)
    with pytest.raises(ValueError, match="Unknown scope"):
        apitokens.create(con, ADMIN, "x", ["apps.destroy"])
    with pytest.raises(ValueError):
        apitokens.create(con, ADMIN, "x", [])
    with pytest.raises(ValueError, match="exists"):
        apitokens.create(con, ADMIN, "hmctl", [READ])
    con.close()


# (method, path under BASE, body, scope needed)
CALLS = [("get", "", None, READ), ("get", "/hmdemo/operations", None, READ),
         ("post", "/hmdemo/update", {"tag": "v2"}, UPDATE), ("post", "/hmdemo/rollback", None, UPDATE),
         ("post", "/hmdemo/restart", None, RESTART), ("post", "/hmdemo/stop", None, RESTART),
         ("post", "/hmdemo/move", None, UPDATE),
         ("post", "/hmdemo/unmove", None, UPDATE), ("post", "/hmdemo/finalize", None, UPDATE)]


def call(c, tok, method, path, body):
    return getattr(c, method)(BASE + path, headers=H(tok), **({"json": body} if body is not None else {}))


def test_scopes_matrix(live):
    toks = {s: make(f"only-{s.split('.')[1]}", s) for s in (READ, UPDATE, RESTART)}
    for method, path, body, need in CALLS:
        for scope, tok in toks.items():
            con = db.connect()
            con.execute("DELETE FROM throttle")          # a 403 is counted; the matrix is not the throttle test
            con.close()
            r = call(live, tok, method, path, body)
            if scope == need:
                assert r.status_code in (200, 202), (path, scope, r.text)
                wait_idle()
            else:
                assert r.status_code == 403 and "error" in r.json(), (path, scope)


def test_cookie_is_not_a_token_and_a_token_is_not_a_session(admin, host):
    deployed(host)
    jwt = login(admin)["access_token"]
    tok = make("hmctl", READ, UPDATE, RESTART)
    # the session cookie is refused on the ops API: every mounted app's script carries it
    assert admin.get(BASE).status_code == 401
    # an admin's access token as a Bearer HEADER is accepted (contract 1.12, HMC#269)
    admin.cookies.clear()
    assert admin.get(BASE, headers=H(jwt)).status_code == 200
    # a valid token of a person who is not an admin is 404, as the person API (hmkit 5.34.3)
    assert admin.post("/_hmc/people/new", headers=H(jwt), data={"handle": "marta", "display": "Marta",
                      "passphrase": "birch amber river stone"}, follow_redirects=False).status_code == 303
    admin.cookies.clear()
    pjwt = login(admin, "marta", "birch amber river stone")["access_token"]
    admin.cookies.clear()
    assert admin.get(BASE, headers=H(pjwt)).status_code == 404
    assert admin.post(f"{BASE}/hmdemo/restart", headers=H(pjwt)).status_code == 404
    # a token opens nothing else
    for path in ("/_hmc/api/me", "/_hmc/api/apps"):
        assert admin.get(path, headers=H(tok)).status_code == 401
    for path in ("/_hmc/audit", "/_hmc/admin/refs", "/_hmc/ops/hmdemo", "/_hmc/people"):
        r = admin.get(path, headers=H(tok), follow_redirects=False)
        assert r.status_code in (302, 303, 307), path          # to the login, as signed out
    assert admin.post("/_hmc/admin/api-tokens", headers=H(tok), data={"name": "y", "scope": READ},
                      follow_redirects=False).status_code in (302, 303, 307)
    # and a token in a cookie is nothing
    admin.cookies.set("hm_access", tok)
    assert admin.get(BASE).status_code == 401


def test_token_text_is_never_stored_or_logged(admin, host, capsys, caplog):
    deployed(host)
    r = admin.post("/_hmc/admin/api-tokens", data={"name": "hmctl", "scope": [READ, RESTART]})
    assert r.status_code == 200
    tok = TOKEN.search(r.text).group(0)
    admin.cookies.clear()
    assert admin.post(f"{BASE}/hmdemo/restart", headers=H(tok)).status_code == 202
    wait_idle()
    assert admin.get(BASE, headers=H("hmc_" + "x" * 43)).status_code == 401      # a failure is logged too
    con = db.connect()
    row = con.execute("SELECT * FROM api_tokens").fetchone()
    assert len(row["hash"]) == 64 and tok not in " ".join(map(str, row))
    dump = " ".join(" ".join(map(str, r)) for t in ("audit", "ops", "throttle", "app_ops")
                    for r in con.execute(f"SELECT * FROM {t}"))
    con.execute("PRAGMA wal_checkpoint(PASSIVE)")
    con.close()
    assert tok not in dump
    # the file and its journal, as bytes: 0 occurrences in hmc.sqlite and -wal
    for f in (config.DATA / "hmc.sqlite", config.DATA / "hmc.sqlite-wal"):
        if f.exists():
            assert tok.encode() not in f.read_bytes(), f.name
    out = capsys.readouterr()
    assert tok not in out.out + out.err + caplog.text
    # shown once: the page does not carry it again
    admin.cookies.clear()
    login(admin)
    assert tok not in section(admin, "system")


def test_update_answers_202_with_an_op_id_that_reports_its_state(live):
    tok = make("hmctl", READ, UPDATE)
    r = live.post(f"{BASE}/hmdemo/update", headers=H(tok), json={"tag": "v2"})
    assert r.status_code == 202 and isinstance(r.json()["op"], int)
    op = r.json()["op"]
    assert state(op)["who"] == "token:hmctl"                       # the row existed at once
    one = wait_op(live, tok, op)
    assert one["state"] == "ok" and one["kind"] == "update" and one["to_image"].endswith(":v2")
    assert one["state"] in ops.STATES
    assert live.get(f"{BASE}/hmdemo/operations/{op}", headers=H(tok)).status_code == 200
    assert live.get(f"{BASE}/other/operations/{op}", headers=H(tok)).status_code == 404
    assert live.get(f"{BASE}/hmdemo/operations/abc", headers=H(tok)).status_code == 404
    hist = live.get(f"{BASE}/hmdemo/operations", headers=H(tok)).json()["operations"]
    assert hist[0]["op"] == op and len(hist) <= 10
    # the number the API answered is the one the app's page lists, so it can be found there
    login(live)
    assert f"<td>{op}</td>" in live.get("/_hmc/ops/hmdemo/status", follow_redirects=True).text
    con = db.connect()
    actors = {a["actor"] for a in con.execute("SELECT actor FROM audit WHERE action LIKE 'agent.%'")}
    con.close()
    assert "token:hmctl" in actors


def test_update_carries_the_no_snapshot_choice(live, monkeypatch):
    seen = []
    monkeypatch.setattr(ops, "snapshot", lambda con, app, issue, unsaved=False: (seen.append(unsaved), (None, "x"))[1])
    tok = make("hmctl", READ, UPDATE)
    for body in ({"tag": "v2"}, {"tag": "v2", "unsaved": True}, {"tag": "v2", "unsaved": "yes"}):
        wait_op(live, tok, live.post(f"{BASE}/hmdemo/update", headers=H(tok), json=body).json()["op"])
    assert seen == [False, True, False]


def test_update_that_does_not_start_is_rolled_back_through_the_api(live, host):
    tok = make("hmctl", READ, UPDATE)
    op = live.post(f"{BASE}/hmdemo/update", headers=H(tok), json={"tag": "noboot"}).json()["op"]
    assert wait_op(live, tok, op)["state"] == "rolled_back" and host.image() == GOOD
    op = live.post(f"{BASE}/hmdemo/update", headers=H(tok), json={"tag": "v2"}).json()["op"]
    assert wait_op(live, tok, op)["state"] == "ok"
    op = live.post(f"{BASE}/hmdemo/rollback", headers=H(tok)).json()["op"]
    one = wait_op(live, tok, op)
    assert one["state"] == "ok" and one["kind"] == "rollback" and host.image() == GOOD


def test_move_of_a_rootless_app_is_a_failed_op_that_changed_nothing(live, host):
    tok = make("hmctl", READ, UPDATE)
    op = live.post(f"{BASE}/hmdemo/move", headers=H(tok)).json()["op"]
    one = wait_op(live, tok, op)
    assert one["state"] == "failed" and one["kind"] == "move" and "nothing was changed" in one["detail"]


def test_move_keep_and_move_back_through_the_api(admin, host):
    from test_ops import cur_rootful, rootful_app
    rootful_app(host)
    tok = make("hmctl", READ, UPDATE)
    admin.cookies.clear()
    op = admin.post(f"{BASE}/hmdemo/move", headers=H(tok)).json()["op"]
    one = wait_op(admin, tok, op)
    assert one["state"] == "ok" and one["kind"] == "move" and not cur_rootful(host)
    op = admin.post(f"{BASE}/hmdemo/unmove", headers=H(tok)).json()["op"]
    one = wait_op(admin, tok, op)
    assert one["state"] == "ok" and one["kind"] == "unmove" and cur_rootful(host)
    admin.post(f"{BASE}/hmdemo/move", headers=H(tok))
    wait_idle()
    op = admin.post(f"{BASE}/hmdemo/finalize", headers=H(tok)).json()["op"]
    one = wait_op(admin, tok, op)
    assert one["state"] == "ok" and one["kind"] == "finalize"
    con = db.connect()
    assert con.execute("SELECT 1 FROM audit WHERE action='agent.finalize' AND actor='token:hmctl'").fetchone()
    con.close()


def test_move_is_busy_409_and_unknown_404(live, host):
    tok = make("hmctl", UPDATE)
    ops._claim("hmdemo")
    try:
        for path in ("move", "unmove", "finalize"):
            assert live.post(f"{BASE}/hmdemo/{path}", headers=H(tok)).status_code == 409, path
    finally:
        ops._release("hmdemo")
    assert live.post(f"{BASE}/nope/move", headers=H(tok)).status_code == 404
    assert not [q for q in host.reqs if q["verb"] in ("move", "unmove", "finalize")]


def test_restart_is_audited_waits_for_running_and_never_rolls_back(live, host):
    tok = make("hmctl", RESTART, READ)
    host.reqs.clear()
    op = live.post(f"{BASE}/hmdemo/restart", headers=H(tok)).json()["op"]
    one = wait_op(live, tok, op)
    assert one["state"] == "ok" and one["kind"] == "restart" and one["from_image"] == one["to_image"] == GOOD
    verbs = [q["verb"] for q in host.reqs]
    assert "restart" in verbs and "rollback" not in verbs
    con = db.connect()
    assert con.execute("SELECT 1 FROM audit WHERE action='agent.restart' AND actor='token:hmctl'").fetchone()
    con.close()
    host.boots[GOOD] = False                      # now it does not come back: failed, not rolled back
    op = live.post(f"{BASE}/hmdemo/restart", headers=H(tok)).json()["op"]
    one = wait_op(live, tok, op)
    assert one["state"] == "failed" and "not running" in one["detail"]
    assert not [q for q in host.reqs if q["verb"] == "rollback"]


def test_busy_is_409_and_nothing_is_started(live, host):
    tok = make("hmctl", UPDATE, RESTART)
    ops._claim("hmdemo")
    try:
        host.reqs.clear()
        for path, body in (("update", {"tag": "v2"}), ("rollback", None), ("restart", None)):
            r = live.post(f"{BASE}/hmdemo/{path}", headers=H(tok), **({"json": body} if body else {}))
            assert r.status_code == 409, path
        assert not [q for q in host.reqs if q["verb"] in ("pull", "apply", "restart", "rollback")]
    finally:
        ops._release("hmdemo")
    con = db.connect()
    assert con.execute("SELECT COUNT(*) FROM ops WHERE kind IN ('restart','rollback')").fetchone()[0] == 0
    con.close()


def test_bad_tag_400_hand_and_unknown_404(live, host):
    tok = make("hmctl", READ, UPDATE, RESTART)
    for body in ({}, {"tag": ""}, {"tag": "../x"}, {"tag": 5}, [1]):
        assert live.post(f"{BASE}/hmdemo/update", headers=H(tok), json=body).status_code == 400
    assert live.post(f"{BASE}/hmdemo/update", headers=H(tok), content=b"nope").status_code == 400
    assert live.post(f"{BASE}/nosuch/restart", headers=H(tok)).status_code == 404
    assert live.post(f"{BASE}/Bad..Name/restart", headers=H(tok)).status_code == 404
    # hand-managed: listed, never acted on
    con = db.connect()
    con.execute("DELETE FROM app_ops")
    con.close()
    host.drv.__init__(host.drv.unit_dir)           # a fresh host: hmdemo is not deployed any more
    hand(host)
    con = db.connect()
    ops.save_settings(con, "hmdemo", deadline_s=1)
    con.close()
    listed = live.get(BASE, headers=H(tok)).json()["apps"]
    assert [(a["app"], a["owner"], a["tags_available"], a["last_op"]) for a in listed] == \
        [("hmdemo", "hand", [], None)]
    for path in ("update", "rollback", "restart"):
        r = live.post(f"{BASE}/hmdemo/{path}", headers=H(tok), json={"tag": "v2"})
        assert r.status_code == 404, path


def test_listing_answers_the_per_pod_update_question(live, host):
    tok = make("hmctl", READ, UPDATE)
    (a,) = live.get(BASE, headers=H(tok)).json()["apps"]
    assert a["app"] == "hmdemo" and a["owner"] == "hmc" and a["image"] == GOOD and a["tag"] == "good"
    assert a["state"] == "running" and a["busy"] is False and a["last_op"]["kind"] == "deploy"
    assert set(a["tags_available"]) == {"sick", "noboot"}           # the tag it runs is not an update
    # ChatOps' /pods reads these: running, total and the summed restart count per app
    c = a["containers"]
    assert set(c) == {"running", "total", "restarts"} and c["running"] <= c["total"]
    assert isinstance(c["restarts"], int)


def test_wrong_revoked_and_missing_tokens_are_refused_and_counted(live):
    tok = make("hmctl", READ)
    assert live.get(BASE).status_code == 401                          # no header: 401, not counted
    con = db.connect()
    assert con.execute("SELECT COUNT(*) FROM throttle").fetchone()[0] == 0
    assert live.get(BASE, headers=H(tok)).status_code == 200
    con.execute("UPDATE api_tokens SET revoked_at=? WHERE name='hmctl'", (int(time.time()),))
    r = live.get(BASE, headers=H(tok))
    assert r.status_code == 401 and r.json()["error"]
    assert live.get(BASE, headers=H("hmc_" + "A" * 43)).status_code == 401
    rows = con.execute("SELECT handle, address, failures FROM throttle").fetchall()
    con.close()
    assert {r["handle"] for r in rows} == {apitokens.throttle_key(tok), apitokens.throttle_key("hmc_" + "A" * 43)}
    assert all(r["address"] and r["failures"] == 1 for r in rows)
    # past the free failures the same (prefix, address) is throttled with Retry-After
    for _ in range(apitokens.accounts.FREE_FAILURES):
        live.get(BASE, headers=H(tok))
    r = live.get(BASE, headers=H(tok))
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1


def test_last_used_is_updated(live):
    tok = make("hmctl", READ)
    con = db.connect()
    assert con.execute("SELECT last_used_at FROM api_tokens").fetchone()[0] is None
    live.get(BASE, headers=H(tok))
    assert con.execute("SELECT last_used_at FROM api_tokens").fetchone()[0] >= int(time.time()) - 5
    con.close()


# --- the admin fold -------------------------------------------------------

def test_admin_fold_create_list_revoke(admin):
    page = section(admin, "system")
    assert "API tokens" in page and "No tokens yet." in page and 'name="scope"' in page
    for s in apitokens.SCOPES:
        assert f'value="{s}"' in page
    bad = admin.post("/_hmc/admin/api-tokens", data={"name": "x", "scope": ["apps.destroy"]})
    assert bad.status_code == 400 and "Unknown scope" in bad.text
    assert admin.post("/_hmc/admin/api-tokens", data={"name": "x"}).status_code == 400   # no scope
    r = admin.post("/_hmc/admin/api-tokens", data={"name": "hmctl", "scope": [READ, UPDATE]})
    assert r.status_code == 200 and "shown once" in r.text and TOKEN.search(r.text)
    assert '<h1>API tokens</h1>' in r.text and '<p class="hmc-back"><a href="/_hmc/system">' in r.text      # answers on the node's page, the token shown
    listing = section(admin, "system")
    assert "hmctl" in listing and "apps.read apps.update" in listing and "never" in listing
    tid = re.search(r"/_hmc/admin/api-tokens/(\d+)/revoke", listing).group(1)
    assert admin.post(f"/_hmc/admin/api-tokens/{tid}/revoke").status_code == 200
    assert "revoked" in section(admin, "system")
    assert admin.post(f"/_hmc/admin/api-tokens/{tid}/revoke").status_code == 404      # already revoked
    con = db.connect()
    acts = [a["action"] for a in con.execute("SELECT action FROM audit WHERE action LIKE 'api_token.%'")]
    con.close()
    assert acts == ["api_token.create", "api_token.revoke"]


def test_admin_edits_scopes_in_place(admin):
    """The operator widens hmctl without a new token: the same text gains the scope."""
    admin.post("/_hmc/admin/api-tokens", data={"name": "hmctl", "scope": [READ]})
    con = db.connect()
    tid = con.execute("SELECT id FROM api_tokens WHERE name='hmctl'").fetchone()[0]
    page = section(admin, "system")
    assert f"/_hmc/admin/api-tokens/{tid}/scopes" in page and "Edit scopes" in page
    assert re.search(rf'value="{READ}" checked', page) and not re.search(rf'value="{UPDATE}" checked', page)
    r = admin.post(f"/_hmc/admin/api-tokens/{tid}/scopes", data={"scope": [READ, UPDATE, "apps.remove"]})
    assert r.status_code == 200 and "Scopes saved" in r.text
    assert con.execute("SELECT scopes FROM api_tokens WHERE id=?", (tid,)).fetchone()[0] == \
        "apps.read apps.update apps.remove"
    hold = con.execute("SELECT hash FROM api_tokens WHERE id=?", (tid,)).fetchone()[0]
    assert admin.post(f"/_hmc/admin/api-tokens/{tid}/scopes", data={}).status_code == 400          # none left
    assert admin.post(f"/_hmc/admin/api-tokens/{tid}/scopes",
                      data={"scope": ["apps.destroy"]}).status_code == 400
    assert con.execute("SELECT hash FROM api_tokens WHERE id=?", (tid,)).fetchone()[0] == hold   # same text
    admin.post(f"/_hmc/admin/api-tokens/{tid}/scopes", data={"scope": [READ, UPDATE, "apps.remove"]})  # no change
    admin.post(f"/_hmc/admin/api-tokens/{tid}/revoke")
    assert admin.post(f"/_hmc/admin/api-tokens/{tid}/scopes", data={"scope": [READ]}).status_code == 404
    assert admin.post("/_hmc/admin/api-tokens/999/scopes", data={"scope": [READ]}).status_code == 404
    acts = [(a["action"], a["detail"]) for a in con.execute(
        "SELECT action, detail FROM audit WHERE action LIKE 'api_token.%' ORDER BY id")]
    con.close()
    assert acts[1] == ("api_token.scopes", "apps.read -> apps.read apps.update apps.remove")
    assert [a for a, _ in acts] == ["api_token.create", "api_token.scopes", "api_token.revoke"]


def test_widened_token_is_accepted_with_the_same_text(live):
    tok = make("hmctl", READ)
    assert live.get("/_hmc/api/audit", headers=H(tok)).status_code == 403
    con = db.connect()
    tid = con.execute("SELECT id FROM api_tokens WHERE name='hmctl'").fetchone()[0]
    apitokens.edit_scopes(con, ADMIN, tid, [READ, "audit.read"])
    con.close()
    assert live.get("/_hmc/api/audit", headers=H(tok)).status_code == 200


def test_admin_fold_is_admin_only(admin):
    admin.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    admin.cookies.clear()
    login(admin, "marta", "maple river onyx tulip")
    assert admin.post("/_hmc/admin/api-tokens", data={"name": "x", "scope": READ}).status_code == 404
    assert admin.post("/_hmc/admin/api-tokens/1/revoke").status_code == 404
    assert admin.post("/_hmc/admin/api-tokens/1/scopes", data={"scope": READ}).status_code == 404
    assert "API tokens" not in section(admin, "system")
    admin.cookies.clear()
    assert admin.post("/_hmc/admin/api-tokens", data={"name": "x", "scope": READ},
                      follow_redirects=False).status_code in (302, 303, 307)
    con = db.connect()
    assert con.execute("SELECT COUNT(*) FROM api_tokens").fetchone()[0] == 0
    con.close()


def test_reinstall_over_the_api_only_with_the_data_back(live):
    """docs/architecture.md: a token may start a Fresh only with keep_data true and the name repeated;
    the emptying one stays on the page."""
    tok = make("hmctl", READ, UPDATE)
    url = f"{BASE}/hmdemo/reinstall"
    assert live.post(url, json={"tag": "v2", "confirm": "hmdemo", "keep_data": True}).status_code == 401
    assert live.post(url, headers=H(make("ro", READ)),
                     json={"tag": "v2", "confirm": "hmdemo", "keep_data": True}).status_code == 403
    r = live.post(url, headers=H(tok), json={"tag": "v2", "confirm": "hmdemo"})
    assert r.status_code == 400 and "keep_data" in r.json()["error"]
    r = live.post(url, headers=H(tok), json={"tag": "v2", "confirm": "nope", "keep_data": True})
    assert r.status_code == 400 and "confirm" in r.json()["error"]
    r = live.post(url, headers=H(tok), json={"tag": "v2", "confirm": "hmdemo", "keep_data": True})
    assert r.status_code == 202, r.text
    o = wait_op(live, tok, r.json()["op"])
    # hmdemo runs a local image here: refused before anything is touched, and that is the route
    # reaching ops.reinstall with its own op row.
    assert o["kind"] == "reinstall" and o["state"] == "failed" and "local" in o["detail"]


def test_uninstall_over_the_api_needs_apps_remove_and_keeps_the_data(live, host):
    """S7a Part F: a token with apps.remove uninstalls; HMC forgets the app, the data stays,
    the ops history stays."""
    url = f"{BASE}/hmdemo/uninstall"
    assert live.post(url, headers=H(make("upd", READ, UPDATE)),
                     json={"confirm": "hmdemo"}).status_code == 403
    tok = make("rm", READ, "apps.remove")
    r = live.post(url, headers=H(tok), json={"confirm": "nope"})
    assert r.status_code == 400 and "confirm" in r.json()["error"]
    r = live.post(url, headers=H(tok), json={"confirm": "hmdemo", "data": "drop"})
    assert r.status_code == 400 and "keep or aside" in r.json()["error"]
    r = live.post(url, headers=H(tok), json={"confirm": "hmdemo", "data": "aside"})
    assert r.status_code == 202, r.text
    o = wait_op(live, tok, r.json()["op"])
    assert o["kind"] == "uninstall" and o["state"] == "ok", o
    assert "moved aside" in o["detail"] and "old setup kept" in o["detail"]
    from app import agent
    assert agent.call("t", "status", "hmdemo")["owner"] == "absent"
    assert not (host.root / "data/hmdemo").exists()
    assert any((host.root / "data/.wiped").iterdir())
    con = db.connect()
    try:
        assert not con.execute("SELECT 1 FROM app_ops WHERE app='hmdemo'").fetchone()
        assert con.execute("SELECT count(*) FROM ops WHERE app='hmdemo'").fetchone()[0] >= 2
    finally:
        con.close()
    # gone from HMC: a second uninstall finds nothing to act on
    assert live.post(url, headers=H(tok), json={"confirm": "hmdemo"}).status_code == 404


def test_uninstall_unenrolls_services_and_stops_rules_into_the_app(live, host):
    """hmart and hmfood, 2026-11-14: a backup schedule, monitoring and an enabled rule into the
    app outlived it."""
    con = db.connect()
    try:
        con.execute("INSERT INTO service_enroll(app,fold,ref,at,by) VALUES ('hmdemo','backup','s1',1,'t')")
        con.execute("INSERT INTO rulesets(id,label,source,target,threshold,enabled,state) "
                    "VALUES ('demo','Demo','hmfoto','hmdemo',.5,1,'Trying')")
    finally:
        con.close()
    tok = make("rm", READ, "apps.remove")
    r = live.post(f"{BASE}/hmdemo/uninstall", headers=H(tok), json={"confirm": "hmdemo"})
    assert r.status_code == 202, r.text
    assert wait_op(live, tok, r.json()["op"])["state"] == "ok"
    con = db.connect()
    try:
        assert not con.execute("SELECT 1 FROM service_enroll WHERE app='hmdemo'").fetchone()
        assert tuple(con.execute("SELECT enabled, state FROM rulesets WHERE id='demo'").fetchone()) == (0, "Stopped")
    finally:
        con.close()


def test_uninstall_finishes_hmcs_half_when_the_host_half_already_ran(live, host):
    """resilio, 2026-10-11: the agent's remove outlived HMC's 10 s wait, so the op failed with
    the app gone from the host and still in HMC. The retry finishes HMC's half."""
    from app import agent
    assert agent.SLOW["remove"] >= 600 and agent.SLOW["restart"] >= 600
    agent.call("t", "remove", "hmdemo", confirm="hmdemo", data="keep")
    tok = make("rm", READ, "apps.remove")
    url = f"{BASE}/hmdemo/uninstall"
    r = live.post(url, headers=H(tok), json={"confirm": "hmdemo"})
    assert r.status_code == 202, r.text
    o = wait_op(live, tok, r.json()["op"])
    assert o["state"] == "ok" and "already run" in o["detail"], o
    con = db.connect()
    try:
        assert not con.execute("SELECT 1 FROM app_ops WHERE app='hmdemo'").fetchone()
    finally:
        con.close()
    assert live.post(url, headers=H(tok), json={"confirm": "hmdemo"}).status_code == 404


@pytest.mark.parametrize("answer,note", [
    ((201, {"id": "snap-9"}), "snapshot snap-9; uninstalled"),
    ((500, None), "no last snapshot: admin.backup answered 500; uninstalled")])
def test_uninstall_takes_a_last_snapshot_and_a_broken_app_stays_removable(live, host, monkeypatch, answer, note):
    """HMC#670: archiving an instance is removing it, its last snapshot in the data it leaves."""
    row = {"state": "enrolled", "upstream": "http://x/", "contract": json.dumps(
        {"admin": {"backup": "api/v1/admin/backup"}, "health": "health"})}
    got = ops.registry.get
    monkeypatch.setattr(ops.registry, "get", lambda con, app: got(con, app) or row)
    monkeypatch.setattr(ops.registry, "fetch_json", lambda url, *a, **kw: answer)
    tok = make("rm", READ, "apps.remove")
    r = live.post(f"{BASE}/hmdemo/uninstall", headers=H(tok), json={"confirm": "hmdemo"})
    assert r.status_code == 202, r.text
    o = wait_op(live, tok, r.json()["op"])
    assert o["state"] == "ok" and o["detail"].startswith(note), o


def test_uninstall_from_the_page_needs_the_typed_name(admin, host):
    deployed(host)
    page = admin.get("/_hmc/ops/hmdemo/redeploy").text
    assert 'action="/_hmc/ops/hmdemo/uninstall"' in page and 'value="aside"' in page
    r = admin.post("/_hmc/ops/hmdemo/uninstall", data={"confirm": "x"}, follow_redirects=False)
    assert r.status_code == 400 and "Type hmdemo" in r.text
    r = admin.post("/_hmc/ops/hmdemo/uninstall", data={"confirm": "hmdemo"}, follow_redirects=False)
    assert r.status_code == 303
    wait_idle()
    con = db.connect()
    try:
        row = con.execute("SELECT state, detail FROM ops WHERE app='hmdemo' AND kind='uninstall'").fetchone()
    finally:
        con.close()
    assert row["state"] == "ok" and "data kept at" in row["detail"], dict(row)
    assert (host.root / "data/hmdemo").is_dir()


def test_stop_stops_the_unit_and_restart_starts_it(live, host):
    """ChatOps' /stop (docs/architecture.md): no health wait, no rollback; the op says
    how to undo it."""
    tok = make("hmchatops", RESTART, READ)
    host.reqs.clear()
    op = live.post(f"{BASE}/hmdemo/stop", headers=H(tok)).json()["op"]
    one = wait_op(live, tok, op)
    assert one["state"] == "ok" and one["kind"] == "stop" and one["detail"].startswith("stopped;")
    verbs = [q["verb"] for q in host.reqs]
    assert "stop" in verbs and "rollback" not in verbs and "restart" not in verbs
    con = db.connect()
    assert con.execute("SELECT 1 FROM audit WHERE action='agent.stop' AND actor='token:hmchatops'").fetchone()
    con.close()
    assert live.post(f"{BASE}/nope/stop", headers=H(tok)).status_code == 404
