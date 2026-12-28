"""Contract 1.12 Part A (HMC#269): the person API, a JSON twin of Account, Attention, People and
Settings. Same rules as the pages: 401 signed out, 404 to a non-admin on an admin route."""
import sys
from pathlib import Path

from conftest import ADMIN, ADMIN_PW, enroll_app, login

from app import settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor/hmkit/tools"))
import hmcontract  # noqa: E402

PW = "birch amber river stone"


def H(tok):
    return {"Authorization": "Bearer " + tok}


def _bearer(c, user=ADMIN, pw=ADMIN_PW):
    tok = login(c, user, pw)["access_token"]
    c.cookies.clear()           # Bearer only from here: no cookie, so no CSRF question
    return tok


def test_account(admin):
    tok = _bearer(admin)
    assert admin.get("/_hmc/api/account").status_code == 401
    r = admin.get("/_hmc/api/account", headers=H(tok))
    assert r.status_code == 200 and r.json() == {"handle": ADMIN, "display": r.json()["display"], "email": "",
                                                 "is_admin": True, "language": "", "style": "sketchy",
                                                 "profile": dict.fromkeys(("full_name", "birth_date", "retirement_age",
                                                                           "pension_estimate", "tax_class"))}
    r = admin.patch("/_hmc/api/account", headers=H(tok), json={"email": "Me@Example.org"})
    assert r.status_code == 200 and r.json()["email"] == "me@example.org"
    assert admin.patch("/_hmc/api/account", headers=H(tok), json={"email": "nope"}).status_code == 400
    assert admin.post("/_hmc/api/account/passphrase", headers=H(tok),
                      json={"current": "wrong", "new": PW}).status_code == 400
    r = admin.post("/_hmc/api/account/passphrase", headers=H(tok), json={"current": ADMIN_PW, "new": PW})
    assert r.status_code == 200 and {"access_token", "refresh_token"} <= set(r.json())
    admin.cookies.clear()
    assert admin.post("/_hmc/api/refresh", json={"refresh_token": r.json()["refresh_token"]}).status_code == 200


def test_people(admin):
    tok = _bearer(admin)
    r = admin.post("/_hmc/api/people", headers=H(tok), json={"handle": "marta", "display": "Marta", "passphrase": "x"})
    assert r.status_code == 400
    r = admin.post("/_hmc/api/people", headers=H(tok), json={"handle": "marta", "display": "Marta", "passphrase": PW})
    assert r.status_code == 201
    assert set(r.json()) == {"handle", "display", "email", "is_admin", "disabled", "sign_in", "created", "access",
                             "failed", "links", "passkeys"}
    assert r.json()["created"].endswith("Z") and r.json()["is_admin"] is False
    body = admin.get("/_hmc/api/people", headers=H(tok)).json()
    assert set(body) == {"people", "apps", "links"} and [p["handle"] for p in body["people"]] == ["marta", ADMIN]
    # a non-admin is told nothing exists
    itok = _bearer(admin, "marta", PW)
    for path in ("people", "people/marta", "attention", "settings/schema", "settings/config"):
        assert admin.get("/_hmc/api/" + path, headers=H(itok)).status_code == 404, path
    assert admin.get("/_hmc/api/account", headers=H(itok)).json()["handle"] == "marta"
    # PATCH: profile, then the last-admin rule, then disable (which ends marta's sessions)
    r = admin.patch("/_hmc/api/people/marta", headers=H(tok), json={"display": "Marta K", "email": "i@example.org"})
    assert r.status_code == 200 and (r.json()["display"], r.json()["email"]) == ("Marta K", "i@example.org")
    assert admin.patch("/_hmc/api/people/marta", headers=H(tok), json={"is_admin": "yes"}).status_code == 400
    assert admin.patch(f"/_hmc/api/people/{ADMIN}", headers=H(tok), json={"is_admin": False}).status_code == 400
    assert admin.get("/_hmc/api/people/nobody", headers=H(tok)).status_code == 404
    # access: an unknown app or link is refused whole; links are HMC's own record
    assert admin.put("/_hmc/api/people/marta/access", headers=H(tok),
                     json={"levels": {"nope": "user"}}).status_code == 400
    lid = admin.post("/_hmc/registry/links", headers=H(tok), data={"id": "wiki", "name": "Wiki", "url": "https://wiki.example.org/"},
                     follow_redirects=False)
    assert lid.status_code == 303
    links = admin.get("/_hmc/api/people", headers=H(tok)).json()["links"]
    assert [l["label"] for l in links] == ["Wiki"]
    r = admin.put("/_hmc/api/people/marta/access", headers=H(tok), json={"links": {links[0]["id"]: True}})
    assert r.status_code == 200 and r.json()["links"] == [links[0]["id"]]
    # passphrase: set, then reset (shown once)
    assert admin.post("/_hmc/api/people/marta/passphrase", headers=H(tok), json={"passphrase": "x"}).status_code == 400
    assert admin.post("/_hmc/api/people/marta/passphrase", headers=H(tok),
                      json={"passphrase": "cedar maple stone river"}).status_code == 200
    r = admin.post("/_hmc/api/people/marta/passphrase", headers=H(tok), json={"reset": True})
    assert r.status_code == 200 and set(r.json()) == {"passphrase"}
    r = admin.patch("/_hmc/api/people/marta", headers=H(tok), json={"disabled": True})
    assert r.status_code == 200 and r.json()["disabled"] is True
    assert admin.get("/_hmc/api/account", headers=H(itok)).status_code == 401


def test_attention(admin):
    tok = _bearer(admin)
    r = admin.get("/_hmc/api/attention", headers=H(tok))
    assert r.status_code == 200 and set(r.json()) == {"summary", "items"}
    assert set(r.json()["summary"]) == {"level", "red", "yellow", "acked"}
    for i in r.json()["items"]:
        assert set(i) == {"key", "severity", "text", "href", "subject", "status", "reason", "facts", "ack", "update",
                          "app", "badge"}     # 1.51; fails only when an item exists, so it slept
    r = admin.post("/_hmc/api/attention/ack", headers=H(tok), json={"key": "no-such-item"})
    assert r.status_code == 400 and r.json()["error"]


def test_settings(admin, monkeypatch):
    tok = _bearer(admin)
    sch = admin.get("/_hmc/api/settings/schema", headers=H(tok)).json()
    assert hmcontract.settings_errors(sch) == []          # the §6 shape an app's admin.schema has
    keys = {s["key"] for s in sch["settings"]}
    assert {"timezone", "language", "theme", "openai_key", "alarm_token", "routing_max_mb", "attention_quiet"} <= keys
    cfg = admin.get("/_hmc/api/settings/config", headers=H(tok)).json()
    assert set(cfg["values"]) == keys
    assert hmcontract.config_errors(cfg, sch) == []
    assert "value" not in cfg["values"]["openai_key"] and cfg["values"]["routing_max_mb"]["value"] == 2048
    # all or nothing: one bad key and nothing is written
    for bad in ({"routing_max_mb": {"value": 10}, "nope": {"value": 1}}, {"routing_max_mb": {"value": "10"}},
                {"routing_max_mb": {"value": 0}}, {"theme": {"value": "pink"}}, {"openai_key": {"value": ""}}):
        assert admin.put("/_hmc/api/settings/config", headers=H(tok), json=bad).status_code == 400, bad
    assert admin.get("/_hmc/api/settings/config", headers=H(tok)).json() == cfg
    r = admin.put("/_hmc/api/settings/config", headers=H(tok),
                  json={"routing_max_mb": {"value": 512}, "theme": {"value": "auto"}, "openai_key": {"value": "sk-test"}})
    assert r.status_code == 200
    v = r.json()["values"]
    assert (v["routing_max_mb"]["value"], v["routing_max_mb"]["source"], v["theme"]["value"]) == (512, "page", "auto")
    assert v["openai_key"]["set"] is True and len(v["openai_key"]["fp"]) == 12 and "pushed" not in r.json()
    assert settings.get("routing.max_mb") == "512"
    # the alarm token is kept only after Telegram accepts it
    monkeypatch.setattr(settings, "check_bot", lambda t: {"ok": False, "detail": "Unauthorized", "bot": None})
    assert admin.put("/_hmc/api/settings/config", headers=H(tok),
                     json={"alarm_token": {"value": "123456:abcdefghij"}}).status_code == 400
    monkeypatch.setattr(settings, "check_bot", lambda t: {"ok": True, "detail": "", "bot": "hm_alarm_bot"})
    r = admin.put("/_hmc/api/settings/config", headers=H(tok), json={"alarm_token": {"value": "123456:abcdefghij"}})
    assert r.status_code == 200 and r.json()["values"]["alarm_token"]["set"] is True


def test_cookie_call_must_be_same_origin(admin):
    """The pages' CSRF rule holds for the JSON twin: a cookie write from another site is refused."""
    r = admin.patch("/_hmc/api/account", json={"email": ""}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


# --- Part B: the registry (hmkit 5.31) ---------------------------------------------------------

def test_registry(admin, mock_hmc, monkeypatch):
    from app import agent, ops, registry, services
    tok = _bearer(admin)
    assert admin.get("/_hmc/api/registry/demo", headers=H(tok)).status_code == 404
    monkeypatch.setattr(ops, "app_row", lambda con, who, app, cached=False: (_ for _ in ()).throw(agent.Unreachable("down")))
    assert enroll_app("demo", f"{mock_hmc}/demo/")[0]
    d = admin.get("/_hmc/api/registry/demo", headers=H(tok)).json()
    assert {"app", "name", "label", "version", "state", "base_path", "upstream", "icon", "health",
            "enrolled", "ops", "backup", "monitoring"} <= set(d)
    assert d["state"] == "enrolled" and d["ops"] is None and "governed" not in d
    reg = admin.get("/_hmc/api/registry", headers=H(tok)).json()
    assert set(reg) == {"apps", "managed", "links", "catalogue"} and [a["app"] for a in reg["apps"]] == ["demo"]
    r = admin.patch("/_hmc/api/registry/demo", headers=H(tok), json={"label": "Travel"})
    assert r.status_code == 200 and (r.json()["label"], r.json()["name"]) == ("Travel", "Travel")
    assert admin.post("/_hmc/api/registry/demo/recheck", headers=H(tok)).json()["label"] == "Travel"
    assert admin.put("/_hmc/api/registry/demo/backup", headers=H(tok), json={"enrolled": "yes"}).status_code == 400
    monkeypatch.setattr(services, "enroll_backup", lambda *a: (_ for _ in ()).throw(services.Step("zerobyte is gone")))
    r = admin.put("/_hmc/api/registry/demo/backup", headers=H(tok), json={"enrolled": True})
    assert r.status_code == 400 and r.json()["error"] == "zerobyte is gone"
    assert admin.put("/_hmc/api/registry/demo/monitoring", headers=H(tok), json={}).status_code == 400
    # a non-admin is told nothing exists
    admin.post("/_hmc/api/people", headers=H(tok), json={"handle": "marta", "display": "Marta", "passphrase": PW})
    itok = _bearer(admin, "marta", PW)
    for path in ("registry", "registry/demo"):
        assert admin.get("/_hmc/api/" + path, headers=H(itok)).status_code == 404, path


def test_links(admin):
    tok = _bearer(admin)
    r = admin.post("/_hmc/api/links", headers=H(tok), json={"id": "wiki", "label": "Wiki", "url": "https://wiki.example.org/"})
    assert r.status_code == 201 and r.json() == {"id": "wiki", "label": "Wiki", "url": "https://wiki.example.org/",
                                                 "icon": None}
    assert admin.post("/_hmc/api/links", headers=H(tok), json={"id": "wiki", "url": "https://x.example/"}).status_code == 400
    r = admin.patch("/_hmc/api/links/wiki", headers=H(tok), json={"label": "Family wiki"})
    assert r.status_code == 200 and r.json()["label"] == "Family wiki" and r.json()["url"] == "https://wiki.example.org/"
    png = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
           b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")
    r = admin.put("/_hmc/api/links/wiki/icon", headers={**H(tok), "Content-Type": "image/png"}, content=png)
    assert r.status_code == 200 and r.json()["icon"] == "/_hmc/links/wiki/icon"
    assert admin.put("/_hmc/api/links/wiki/icon", headers={**H(tok), "Content-Type": "image/png"},
                     content=b"not an image").status_code == 400
    assert admin.delete("/_hmc/api/links/wiki/icon", headers=H(tok)).json()["icon"] is None
    assert admin.delete("/_hmc/api/links/wiki", headers=H(tok)).status_code == 204
    assert admin.delete("/_hmc/api/links/wiki", headers=H(tok)).status_code == 404


# --- Part C: System, Audit (hmkit 5.32; Files is in test_files.py) ---------------------------

def test_system_and_tokens(admin, monkeypatch):
    from app import selfupdate
    tok = _bearer(admin)
    r = admin.get("/_hmc/api/system", headers=H(tok))
    assert r.status_code == 200, r.text
    s = r.json()
    assert set(s) == {"version", "backup", "monitoring", "offsite", "house", "attention", "api_tokens", "scopes",
                      "recovery", "pages"}
    assert s["version"]["running"] and "apps.install" in s["scopes"]
    assert admin.post("/_hmc/api/system/update", headers=H(tok), json={"tag": "v0001"}).status_code == 400
    assert admin.post("/_hmc/api/system/backup", headers=H(tok), json={"action": "boom", "ref": "x"}).status_code == 400
    r = admin.post("/_hmc/api/api-tokens", headers=H(tok), json={"name": "grafana", "scopes": ["audit.read"]})
    assert r.status_code == 201 and r.json()["token"].startswith("hmc_") and r.json()["scopes"] == ["audit.read"]
    tid, text = r.json()["id"], r.json()["token"]
    assert admin.post("/_hmc/api/api-tokens", headers=H(tok), json={"name": "x", "scopes": ["nope"]}).status_code == 400
    assert admin.get("/_hmc/api/audit", headers=H(text)).status_code == 200            # the dashboard's export
    r = admin.put(f"/_hmc/api/api-tokens/{tid}/scopes", headers=H(tok), json={"scopes": ["audit.read", "apps.read"]})
    assert r.status_code == 200 and set(r.json()["scopes"]) == {"audit.read", "apps.read"}
    r = admin.delete(f"/_hmc/api/api-tokens/{tid}", headers=H(tok))
    assert r.status_code == 200 and r.json()["revoked"]
    assert admin.delete(f"/_hmc/api/api-tokens/{tid}", headers=H(tok)).status_code == 404
    assert admin.get("/_hmc/api/audit", headers=H(text)).status_code == 401
    # the token text is never in a listing
    assert text not in admin.get("/_hmc/api/system", headers=H(tok)).text


def test_audit_events_page(admin):
    tok = _bearer(admin)
    for i in range(7):
        admin.patch("/_hmc/api/account", headers=H(tok), json={"email": f"me{i}@example.org"})
    p1 = admin.get("/_hmc/api/audit/events?limit=3&action=update-user", headers=H(tok)).json()
    assert len(p1["events"]) == 3 and p1["next"] and all(e["action"] == "update-user" for e in p1["events"])
    p2 = admin.get(f"/_hmc/api/audit/events?limit=3&action=update-user&before={p1['next']}", headers=H(tok)).json()
    assert all(e["id"] < p1["next"] for e in p2["events"])
    assert admin.get("/_hmc/api/audit/events?limit=0", headers=H(tok)).status_code == 400
    assert admin.get("/_hmc/api/audit/events?since=yesterdayish", headers=H(tok)).status_code == 400
    assert admin.get("/_hmc/api/audit", headers=H(tok)).headers["content-type"].startswith("application/x-ndjson")
    assert admin.get("/_hmc/api/apps", headers=H(tok)).json()["contract"] == "2.34"


def test_account_carries_the_household_language_for_anyone(admin):
    """hmkit 5.35.0 (hmkit#228): settings/config is admin only; Account is everyone's."""
    from app import central, db
    tok = _bearer(admin)
    assert admin.post("/_hmc/api/people", headers=H(tok), json={"handle": "marta", "display": "Marta",
                      "passphrase": "birch amber river stone"}).status_code == 201
    con = db.connect()
    try:
        central.upsert_ref(con, ADMIN, "hm/language", {"value": "ru"}, None)
    finally:
        con.close()
    ptok = _bearer(admin, "marta", "birch amber river stone")
    r = admin.get("/_hmc/api/account", headers=H(ptok))
    assert r.status_code == 200 and r.json()["language"] == "ru" and r.json()["is_admin"] is False
    assert admin.get("/_hmc/api/settings/config", headers=H(ptok)).status_code == 404


def test_a_person_who_does_not_sign_in_and_the_switch_to_sign_in(admin):
    """D1 (docs/architecture.md): a child is a household person without sign-in, listed to apps
    in `household`; an admin may later let them sign in, with a passphrase shown once."""
    from app import accounts, appstate, db
    tok = _bearer(admin)
    r = admin.post("/_hmc/api/people", headers=H(tok), json={"handle": "lena", "display": "Lena", "sign_in": False,
                                                            "is_admin": True})
    assert r.status_code == 400                     # never an administrator
    r = admin.post("/_hmc/api/people", headers=H(tok), json={"handle": "lena", "display": "Lena", "sign_in": False})
    assert r.status_code == 201 and r.json()["sign_in"] is False
    assert admin.patch("/_hmc/api/people/lena", headers=H(tok), json={"is_admin": True}).status_code == 400
    assert admin.post("/_hmc/api/login", json={"user": "lena", "passphrase": ""}).status_code == 401
    con = db.connect()
    try:
        assert accounts.active(con, "lena") is None
        assert {"handle": "lena", "display": "Lena", "sign_in": False} in appstate.household(con)
    finally:
        con.close()
    r = admin.post("/_hmc/api/people/lena/passphrase", headers=H(tok), json={"allow_sign_in": True})
    assert r.status_code == 200 and len(r.json()["passphrase"]) >= 12
    pw = r.json()["passphrase"]
    assert admin.post("/_hmc/api/people/lena/passphrase", headers=H(tok), json={"allow_sign_in": True}).status_code == 400
    assert admin.get("/_hmc/api/people/lena", headers=H(tok)).json()["sign_in"] is True
    assert login(admin, "lena", pw)["access_token"]


def test_the_people_page_adds_a_child_and_allows_sign_in(admin):
    r = admin.post("/_hmc/people/new", data={"handle": "tim", "display": "Tim", "passphrase": "", "no_sign_in": "1"},
                   follow_redirects=False)
    assert r.status_code == 303, r.text
    page = admin.get("/_hmc/people").text
    card = page[page.index('id="person-tim"'):]
    card = card[:card.index("</details>")]
    assert "no sign-in" in card and 'value="allow-sign-in"' in card
    assert 'value="setpw"' not in card and 'value="admin"' not in card and 'value="reset"' not in card
    r = admin.post("/_hmc/people/tim", data={"action": "allow-sign-in"})
    assert r.status_code == 200 and "data-copy-text" in r.text
    card = r.text[r.text.index('id="person-tim"'):]
    assert 'value="setpw"' in card[:card.index("</details>")]


def test_manage_profile_sets_a_childs_profile_and_apps_declaring_birth_date_read_it(admin):
    """2.11: People's Manage profile sets anyone's profile, a child's too (no Account page);
    `household` carries birth_date only for an app whose `profile` declares it."""
    from app import appstate, db
    admin.post("/_hmc/people/new", data={"handle": "tim", "display": "Tim", "passphrase": "", "no_sign_in": "1"})
    page = admin.get("/_hmc/people").text
    card = page[page.index('id="person-tim"'):]
    assert 'value="facts"' in card and 'id="pf-tim-birth_date"' in card and 'name="tax_class"' in card
    r = admin.post("/_hmc/people/tim", data={"action": "facts", "birth_date": "2015-04-01", "full_name": "",
                                             "retirement_age": "", "pension_estimate": "", "tax_class": ""},
                   follow_redirects=False)
    assert r.status_code == 303, r.text
    assert admin.post("/_hmc/people/tim", data={"action": "facts", "birth_date": "1800-01-01"}).status_code == 400
    con = db.connect()
    try:
        assert {"handle": "tim", "display": "Tim", "sign_in": False, "birth_date": "2015-04-01"} in appstate.household(con, True)
        assert {"handle": "tim", "display": "Tim", "sign_in": False} in appstate.household(con)
    finally:
        con.close()
    page = admin.get("/_hmc/people").text
    assert 'value="2015-04-01"' in page[page.index('id="person-tim"'):]
