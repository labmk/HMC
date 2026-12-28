"""Part E step 0: HMC's Cloudflare token is kept only after it proves each permission."""
import os
import stat

from app import cloudflare, config, db
from conftest import login, section

TOKEN = "cf-test-token-not-real-0123456789"


def fake_api(missing=(), active=True):
    """A Cloudflare API that grants every read except those named in `missing`."""
    def get(token, path):
        if path.startswith("/user/tokens/verify"):
            return 200, {"result": {"status": "active" if active else "disabled"}}
        if path.startswith("/zones?"):
            if "zone" in missing:
                return 200, {"result": []}
            return 200, {"result": [{"id": "z1", "name": "example.com", "account": {"id": "a1"}}]}
        if path.startswith("/zones/z1/dns_records"):
            return (403, {"errors": [{"message": "Authentication error"}]}) if "dns" in missing else (200, {"result": []})
        if path.startswith("/accounts/a1/cfd_tunnel"):
            return (403, {"errors": [{"message": "Authentication error"}]}) if "tunnel" in missing else (200, {"result": []})
        return 404, {}
    return get


def _patch(monkeypatch, **kw):
    monkeypatch.setattr(cloudflare, "_get", fake_api(**kw))


def test_check_names_each_missing_permission():
    r = cloudflare.check(TOKEN, "example.com", get=fake_api(missing=("dns", "tunnel")))
    assert not r["ok"] and r["zone_id"] == "z1" and r["account_id"] == "a1"
    assert cloudflare.missing(r) == ["Zone: DNS Edit", "Account: Cloudflare Tunnel Edit"]


def test_inactive_token_stops_before_any_read():
    r = cloudflare.check(TOKEN, "example.com", get=fake_api(active=False))
    assert list(r["checks"]) == ["active"] and cloudflare.missing(r) == ["an active token"]


def test_page_shows_the_token_to_create_and_no_token(admin):
    html = section(admin, "system")
    assert "Cloudflare" in html and "Cloudflare Tunnel: Edit" in html and "DNS: Edit" in html
    assert "Zone: Read" in html and 'placeholder="Not set"' in html
    assert cloudflare.token() is None


def test_good_token_is_kept_write_only(admin, monkeypatch):
    _patch(monkeypatch)
    r = admin.post("/_hmc/admin/cloudflare", data={"zone": "Example.com.", "token": TOKEN})
    assert r.status_code == 200 and "checked and kept" in r.text
    assert TOKEN not in r.text and TOKEN not in section(admin, "system")
    assert cloudflare.token() == TOKEN
    s = cloudflare.state()
    assert s["zone"] == "example.com" and s["account_id"] == "a1" and s["fp"] in admin.get("/_hmc/audit").text
    path = config.DATA / "keys" / "cloudflare.token"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    con = db.connect()
    try:
        rows = con.execute("SELECT action, detail FROM audit WHERE action LIKE 'cloudflare%'").fetchall()
    finally:
        con.close()
    assert [r["action"] for r in rows] == ["cloudflare-set"] and TOKEN not in rows[0]["detail"]


def test_short_token_is_refused_and_the_old_one_stays(admin, monkeypatch):
    _patch(monkeypatch)
    admin.post("/_hmc/admin/cloudflare", data={"zone": "example.com", "token": TOKEN})
    _patch(monkeypatch, missing=("tunnel",))
    r = admin.post("/_hmc/admin/cloudflare", data={"zone": "example.com", "token": "other-token"})
    assert r.status_code == 400 and "Account: Cloudflare Tunnel Edit" in r.text
    assert "missing" in r.text and "previous token stays" in r.text
    assert cloudflare.token() == TOKEN


def test_unknown_zone_is_refused(admin, monkeypatch):
    _patch(monkeypatch, missing=("zone",))
    r = admin.post("/_hmc/admin/cloudflare", data={"zone": "example.org", "token": TOKEN})
    assert r.status_code == 400 and "Zone: Zone Read" in r.text and cloudflare.token() is None


def test_empty_form_is_refused(admin):
    assert admin.post("/_hmc/admin/cloudflare", data={"zone": "", "token": ""}).status_code == 400


def test_tampered_token_file_is_not_used(admin, monkeypatch):
    _patch(monkeypatch)
    admin.post("/_hmc/admin/cloudflare", data={"zone": "example.com", "token": TOKEN})
    (config.DATA / "keys" / "cloudflare.token").write_text("something-else")
    assert cloudflare.token() is None


def test_non_admin_cannot_set_it(admin, monkeypatch):
    _patch(monkeypatch)
    admin.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    admin.cookies.clear()
    login(admin, "marta", "maple river onyx tulip")
    r = admin.post("/_hmc/admin/cloudflare", data={"zone": "example.com", "token": TOKEN})
    assert r.status_code == 404 and cloudflare.token() is None
