"""S7a Part C: scoped forwardAuth (/_hmc/auth/verify/<app>, docs/architecture.md)."""
import time

import pytest

from conftest import ADMIN, login

OTHER, OTHER_PW = "anna", "linden harbour copper lantern"


def _app(app="cal", header="X-Remote-User"):
    from app import db
    con = db.connect()
    try:
        con.execute("INSERT OR REPLACE INTO apps(app, name, upstream, base_path, contract, state, gate,"
                    " enrolled_at, auth_header) VALUES (?,?,?,?,'{}','enrolled','{}',0,?)",
                    (app, app.title(), f"http://h/{app}/", f"/{app}/", header))
    finally:
        con.close()


def _grant(handle, level, app="cal"):
    from app import db
    con = db.connect()
    try:
        con.execute("INSERT OR REPLACE INTO access(app, handle, level, applied, at) VALUES (?,?,?,1,?)",
                    (app, handle, level, int(time.time())))
    finally:
        con.close()


def _verify(c, app="cal", **headers):
    return c.get(f"/_hmc/auth/verify/{app}", headers=headers, follow_redirects=False)


def test_granted_person_gets_the_header_and_level(admin):
    _app()
    _grant(ADMIN, "admin")
    r = _verify(admin)
    assert r.status_code == 200
    assert r.headers["x-remote-user"] == ADMIN
    assert r.headers["x-remote-groups"] == "admin"
    assert "set-cookie" not in r.headers


def test_header_name_is_the_apps(admin):
    _app(header="X-Forwarded-User")
    _grant(ADMIN, "user")
    r = _verify(admin)
    assert r.headers["x-forwarded-user"] == ADMIN and "x-remote-user" not in r.headers


def test_no_grant_is_403(admin):
    _app()
    r = _verify(admin)
    assert r.status_code == 403 and "x-remote-user" not in r.headers


def test_disabled_person_is_refused(admin):
    from app import accounts, db
    _app()
    con = db.connect()
    try:
        assert accounts.create(con, ADMIN, OTHER, "Anna", OTHER_PW) is None
    finally:
        con.close()
    _grant(OTHER, "user")
    admin.cookies.clear()
    login(admin, OTHER, OTHER_PW)
    assert _verify(admin).status_code == 200
    con = db.connect()
    try:
        con.execute("UPDATE users SET disabled=1 WHERE handle=?", (OTHER,))
    finally:
        con.close()
    assert _verify(admin).status_code == 302


@pytest.mark.parametrize("header", [None, ""])
def test_app_without_header_signin_is_403(admin, header):
    _app(header=header)
    _grant(ADMIN, "admin")
    assert _verify(admin).status_code == 403


def test_unknown_app_is_403(admin):
    assert _verify(admin, app="nosuch").status_code == 403


def test_stranger_goes_to_sign_in_and_comes_back(client):
    _app()
    r = _verify(client, **{"X-Forwarded-Method": "GET", "X-Forwarded-Uri": "/cal/me/calendar/"})
    assert r.status_code == 302
    assert r.headers["location"] == "/_hmc/login?next=%2Fcal%2Fme%2Fcalendar%2F"


@pytest.mark.parametrize("uri", ["//evil.example/", "/_hmc/admin", "/calendar", "https://x/cal/"])
def test_next_stays_inside_the_app(client, uri):
    _app()
    r = _verify(client, **{"X-Forwarded-Uri": uri})
    assert r.headers["location"] == "/_hmc/login?next=%2Fcal%2F"


def test_stranger_post_is_401_not_a_redirect(client):
    _app()
    r = _verify(client, **{"X-Forwarded-Method": "POST", "X-Forwarded-Uri": "/cal/"})
    assert r.status_code == 401


def test_bearer_is_not_a_session(admin):
    """Only HMC's cookie counts: an Authorization header belongs to the product."""
    _app()
    _grant(ADMIN, "admin")
    tok = admin.cookies.get("hm_access")
    admin.cookies.clear()
    assert _verify(admin, Authorization=f"Bearer {tok}").status_code == 302


# ------------------------------------------------------------ ops.route
def test_route_sends_the_header_and_requires_the_agent_to_confirm(admin, monkeypatch):
    from app import agent, ops
    _app()
    calls = []

    def fake(who, verb, app=None, **args):
        calls.append((verb, args))
        return {"app": app, "file": "x", **({"auth": True} if args.get("auth_header") else {})}
    monkeypatch.setattr(agent, "call", fake)
    monkeypatch.setattr(ops, "TRAEFIK_API", None)
    ops.route("cal", ADMIN, {"ports": [{"host": 3600}]})
    assert calls[0][1]["auth_header"] == "X-Remote-User"

    calls.clear()
    monkeypatch.setattr(agent, "call", lambda who, verb, app=None, **a: calls.append(verb) or {})
    with pytest.raises(ops.RouteError, match="older"):
        ops.route("cal", ADMIN, {"ports": [{"host": 3600}]})
    assert calls == ["router.put", "router.delete"]


def test_route_of_a_full_app_has_no_auth_header(admin, monkeypatch):
    from app import agent, ops
    _app(header=None)
    calls = []
    monkeypatch.setattr(agent, "call", lambda who, verb, app=None, **a: calls.append(a) or {})
    monkeypatch.setattr(ops, "TRAEFIK_API", None)
    ops.route("cal", ADMIN, {"ports": [{"host": 3600}]})
    assert "auth_header" not in calls[0]
