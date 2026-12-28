"""hmkit contract/spec.md §4 against the real HMC; the mock is the reference."""
from conftest import ADMIN, ADMIN_PW, login, setup_admin


def test_setup_works_once_and_returns_no_session(client):
    assert client.get("/_hmc/", follow_redirects=False).headers["location"] == "/_hmc/setup"
    r = setup_admin(client)
    assert "hm_access" not in r.cookies and "hm_refresh" not in r.cookies
    again = client.post("/_hmc/setup", data={"handle": "eve", "passphrase": "x" * 20}, follow_redirects=False)
    assert again.status_code == 409
    assert client.get("/_hmc/setup", follow_redirects=False).status_code == 303


def test_setup_refuses_short_passphrase(client):
    r = client.post("/_hmc/setup", data={"handle": "mikolas", "passphrase": "short"})
    assert r.status_code == 400


def test_login_sets_the_two_cookies_as_the_spec_says(client):
    setup_admin(client)
    r = client.post("/_hmc/api/login", json={"user": ADMIN, "passphrase": ADMIN_PW})
    assert r.status_code == 200
    body = r.json()
    assert body["token_type"] == "Bearer" and body["expires_in"] == 900 and body["user"] == ADMIN
    cookies = r.headers.get_list("set-cookie")
    acc = next(c for c in cookies if c.startswith("hm_access="))
    ref = next(c for c in cookies if c.startswith("hm_refresh="))
    assert "Path=/;" in acc and "HttpOnly" in acc and "SameSite=lax" in acc
    assert "Path=/_hmc/" in ref and "HttpOnly" in ref and "SameSite=strict" in ref


def test_me_apps_keys(admin):
    me = admin.get("/_hmc/api/me").json()
    assert me["sub"] == ADMIN
    body = admin.get("/_hmc/api/apps").json()
    assert body["apps"] == [] and body["links"] == []
    assert body["me"]["handle"] == ADMIN and body["me"]["is_admin"] is True
    keys = admin.get("/_hmc/api/keys").json()["keys"]
    assert keys[0]["kty"] == "OKP" and keys[0]["crv"] == "Ed25519"


def test_bearer_header_works_without_cookies(client):
    setup_admin(client)
    tok = login(client)["access_token"]
    client.cookies.clear()
    assert client.get("/_hmc/api/me").status_code == 401
    assert client.get("/_hmc/api/me", headers={"Authorization": f"Bearer {tok}"}).json()["sub"] == ADMIN


def test_wrong_passphrase_401(client):
    setup_admin(client)
    r = client.post("/_hmc/api/login", json={"user": ADMIN, "passphrase": "wrong wrong wrong"})
    assert r.status_code == 401 and r.json() == {"error": "invalid credentials"}


def _refresh(client, token):
    client.cookies.clear()
    r = client.post("/_hmc/api/refresh", json={"refresh_token": token})
    return r.status_code, (r.json().get("refresh_token") if r.status_code == 200 else None)


def test_refresh_rotates_and_reuse_kills_the_family(client, monkeypatch):
    from app import accounts
    setup_admin(client)
    first = login(client)["refresh_token"]
    code, second = _refresh(client, first)
    assert code == 200 and second != first
    # Within the grace window a parallel request gets a sibling, not a revocation.
    assert _refresh(client, first)[0] == 200
    code, third = _refresh(client, second)
    assert code == 200
    monkeypatch.setattr(accounts, "reuse_grace", lambda con=None: -1)
    # The family moved on after `first` was used: two holders, so the family dies,
    # including the legitimate successor.
    assert _refresh(client, first)[0] == 401
    assert _refresh(client, third)[0] == 401


def test_lost_response_resumes_and_a_replay_is_still_caught(client, monkeypatch):
    """docs/architecture.md: the laptop slept before the rotated cookie arrived."""
    from app import accounts, db
    setup_admin(client)
    first = login(client)["refresh_token"]
    code, lost = _refresh(client, first)          # the response never reached the laptop
    assert code == 200
    monkeypatch.setattr(accounts, "reuse_grace", lambda con=None: -1)
    code, resumed = _refresh(client, first)
    assert code == 200 and resumed not in (first, lost)
    assert _refresh(client, resumed)[0] == 200    # the person carries on
    # The replacement that never arrived was spent: presented now, the family moved on.
    assert _refresh(client, lost)[0] == 401
    con = db.connect()
    try:
        acts = [r[0] for r in con.execute("SELECT action FROM audit WHERE action LIKE 'refresh-%'")]
    finally:
        con.close()
    assert acts.count("refresh-resume") == 1 and acts.count("refresh-reuse") == 1


def test_idle_days_and_grace_are_settings(client):
    from app import accounts, db, settings
    setup_admin(client)
    con = db.connect()
    try:
        assert accounts.refresh_ttl(con) == 30 * 86400 and accounts.reuse_grace(con) == 30
        settings.put(con, ADMIN, "auth.idle_days", "90")
        con.commit()
        assert accounts.refresh_ttl(con) == 90 * 86400
        try:
            settings.put(con, ADMIN, "auth.reuse_grace", "0")
            assert False, "a zero grace would revoke every parallel refresh"
        except ValueError:
            pass
    finally:
        con.close()
    r = client.post("/_hmc/api/login", json={"user": ADMIN, "passphrase": ADMIN_PW})
    assert any(c.startswith("hm_refresh=") and f"Max-Age={90 * 86400}" in c for c in r.headers.get_list("set-cookie"))


def test_logout_revokes_and_clears(client):
    setup_admin(client)
    ref = login(client)["refresh_token"]
    r = client.post("/_hmc/api/logout")
    assert r.status_code == 204
    assert any(c.startswith("hm_access=") and "Max-Age=0" in c for c in r.headers.get_list("set-cookie"))
    client.cookies.clear()
    assert client.post("/_hmc/api/refresh", json={"refresh_token": ref}).status_code == 401


def test_throttle_counts_unknown_names_and_says_when(client):
    setup_admin(client)
    for name in (ADMIN, "nobody"):
        codes = [client.post("/_hmc/api/login", json={"user": name, "passphrase": "bad passphrase!"}).status_code
                 for _ in range(5)]
        assert codes[:4] == [401] * 4 and codes[4] == 429, (name, codes)
    r = client.post("/_hmc/api/login", json={"user": ADMIN, "passphrase": ADMIN_PW})
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1


def test_cross_origin_post_refused(client):
    setup_admin(client)
    r = client.post("/_hmc/api/login", json={"user": ADMIN, "passphrase": ADMIN_PW},
                    headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_cookie_form_post_without_origin_or_referer_refused(admin):
    r = admin.post("/_hmc/logout", headers={"Origin": ""}, follow_redirects=False)
    # An empty Origin is falsy: no Origin, no Referer, cookies present.
    assert r.status_code == 403


def test_html_carries_the_mount_gate_csp(client):
    r = client.get("/_hmc/setup")
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "object-src 'none'" in csp and "unsafe" not in csp
    import re
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", r.text), "inline script"
    assert not re.search(r"\son[a-z]+\s*=", r.text, re.I), "on* handler"
    assert not re.search(r"\sstyle\s*=", r.text, re.I), "inline style"


def test_open_redirect_refused(client):
    setup_admin(client)
    r = client.post("/_hmc/login", data={"user": ADMIN, "passphrase": ADMIN_PW, "next": "//evil.example/"},
                    follow_redirects=False)
    assert r.headers["location"] == "/_hmc/"


def test_expired_access_is_renewed_from_the_refresh_cookie_on_a_page(admin):
    admin.cookies.delete("hm_access")
    r = admin.get("/_hmc/account")
    assert r.status_code == 200
    assert any(c.startswith("hm_access=") for c in r.headers.get_list("set-cookie"))


def test_disabling_ends_the_session_and_last_admin_stays(admin):
    r = admin.post("/_hmc/people/mikolas", data={"action": "disable"})
    assert "the last enabled admin stays" in r.text
    admin.post("/_hmc/people/new", data={"handle": "marta", "display": "Marta",
                                         "passphrase": "maple river onyx tulip"})
    other = login(admin, "marta", "maple river onyx tulip")
    login(admin)
    admin.post("/_hmc/people/marta", data={"action": "disable"})
    admin.cookies.clear()
    assert admin.post("/_hmc/api/refresh", json={"refresh_token": other["refresh_token"]}).status_code == 401
    assert admin.get("/_hmc/api/apps", headers={"Authorization": f"Bearer {other['access_token']}"}).status_code == 401


def test_non_admin_gets_404_on_admin_pages(admin):
    admin.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    admin.cookies.clear()
    login(admin, "marta", "maple river onyx tulip")
    for path in ("/_hmc/people", "/_hmc/registry", "/_hmc/audit", "/_hmc/registry/hmtrip"):
        assert admin.get(path).status_code == 404, path


def test_reset_passphrase_shown_once_and_works(admin):
    admin.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    r = admin.post("/_hmc/people/marta", data={"action": "reset"})
    import re
    pw = re.search(r"<code data-copy-text>([a-z ]+)</code>", r.text).group(1)
    assert "<dt>User</dt><dd>„marta“</dd>" in r.text
    # no prose around the two values
    assert "shown once" not in r.text and "hand it over" not in r.text
    admin.cookies.clear()
    login(admin, "marta", pw)


def test_apps_carry_the_settings_link_for_an_admin(admin):
    """HMC#61: <hm-bar>'s drawer links the current app's settings (HMC#44's page) for an admin,
    where the app declares `settings`, the rows that page reads (contract 2.0)."""
    import json
    from app import db
    con = db.connect()
    for app_, extra in (("appa", {"settings": []}), ("appb", {})):
        doc = {"contract": "2.0", "app": app_, "name": app_, "version": "1", "base_path": f"/{app_}", **extra}
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES (?,?,?,?,?, 'enrolled', '{}', 0)", (app_, app_, f"http://127.0.0.1:9/{app_}/", f"/{app_}", json.dumps(doc)))
        con.execute("INSERT INTO access(app, handle, level, at, applied) VALUES (?,?, 'user', 0, 1)", (app_, ADMIN))
    con.commit()
    con.close()
    apps = {a["app"]: a for a in admin.get("/_hmc/api/apps").json()["apps"]}
    assert apps["appa"]["settings"] == "/_hmc/admin/apps/appa"
    assert "settings" not in apps["appb"]


def test_info_versions(admin):
    """Contract 1.57: `GET apps` carries HMC's version, a catalogue app
    reports the tag HMC installed, and the account menu's Info lists the same numbers."""
    import json
    from app import config, db
    con = db.connect()
    doc = {"contract": "1.1", "app": "appa", "name": "AppA", "version": "1.02.0", "base_path": "/appa"}
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES ('appa','AppA','http://127.0.0.1:9/appa/','/appa',?, 'enrolled', '{}', 0)", (json.dumps(doc),))
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES ('graf','Graf','http://127.0.0.1:9/','/graf',?, 'adapter', '{}', 0)",
                (json.dumps({"people": "role"}),))
    con.execute("INSERT INTO app_ops(app, manifest) VALUES ('graf', ?)",
                (json.dumps({"image": "docker.io/grafana/grafana:13.3.1"}),))
    for a in ("appa", "graf"):
        con.execute("INSERT INTO access(app, handle, level, at, applied) VALUES (?,?, 'user', 0, 1)", (a, ADMIN))
    con.commit()
    con.close()
    body = admin.get("/_hmc/api/apps").json()
    assert body["hmc"] == config.VERSION
    assert {a["app"]: a["version"] for a in body["apps"]} == {"appa": "1.02.0", "graf": "13.3.1"}
    page = admin.get("/_hmc/info").text
    assert config.VERSION in page and "1.02.0" in page and "13.3.1" in page
    assert 'href="/_hmc/info"' in admin.get("/_hmc/account").text


def test_catalogue_icon(admin):
    """Contract 1.58 (HMC#483): a catalogue app's `icon` in `GET apps` is the picture its entry
    names, an absolute hashed path that answers without a cookie; Home keeps drawing it too."""
    import json
    from fastapi.testclient import TestClient
    from app import db, web
    con = db.connect()
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES ('grafana','Grafana','http://127.0.0.1:9/','/grafana',?, 'adapter', '{}', 0)",
                (json.dumps({"people": "role"}),))
    con.execute("INSERT INTO access(app, handle, level, at, applied) VALUES ('grafana',?, 'user', 0, 1)", (ADMIN,))
    con.commit()
    con.close()
    icon = {a["app"]: a["icon"] for a in admin.get("/_hmc/api/apps").json()["apps"]}["grafana"]
    assert icon.startswith("/_hmc/static/icon-sketchy-grafana.") and icon.endswith(".svg")
    r = TestClient(web.app).get(icon)
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert "immutable" in r.headers["cache-control"]
    assert f'src="{icon}"' in admin.get("/_hmc/").text
