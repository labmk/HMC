"""Links (HMC#25 minimal enrollment) and the launcher's empty states (HMC#28)."""
from conftest import ADMIN, ADMIN_PW, login


def _person(c, handle="marta", pw="birch amber river stone"):
    r = c.post("/_hmc/people/new", data={"handle": handle, "display": handle.title(), "passphrase": pw},
               follow_redirects=False)
    assert r.status_code == 303, r.text
    return pw


def test_link_hidden_until_shown_per_person(admin):
    r = admin.post("/_hmc/registry/links", data={"id": "grafana", "name": "Grafana",
                                                 "url": "https://grafana.example.com/"}, follow_redirects=False)
    assert r.status_code == 303
    pw = _person(admin)
    assert admin.get("/_hmc/api/apps").json()["links"] == []
    r = admin.post("/_hmc/people/marta/link", data={"link": "grafana", "shown": "on"}, follow_redirects=False)
    assert r.status_code == 303
    admin.cookies.clear()
    login(admin, "marta", pw)
    assert admin.get("/_hmc/api/apps").json()["links"] == [
        {"id": "grafana", "name": "Grafana", "url": "https://grafana.example.com/", "icon": None}]
    assert 'href="https://grafana.example.com/"' in admin.get("/_hmc/").text
    admin.cookies.clear()
    login(admin)
    admin.post("/_hmc/people/marta/link", data={"link": "grafana", "shown": "off"})
    admin.cookies.clear()
    login(admin, "marta", pw)
    assert admin.get("/_hmc/api/apps").json()["links"] == []


def test_link_refuses_bad_input_and_taken_id(admin):
    for data in ({"id": "Bad Id", "name": "x", "url": "https://a/"},
                 {"id": "ok", "name": "x", "url": "javascript:alert(1)"},
                 {"id": "ok", "name": "", "url": "https://a/"}):
        assert admin.post("/_hmc/registry/links", data=data).status_code == 400
    admin.post("/_hmc/registry/links", data={"id": "ok", "name": "Ok", "url": "https://a/"})
    assert admin.post("/_hmc/registry/links", data={"id": "ok", "name": "Ok", "url": "https://b/"}).status_code == 400


def test_link_delete_removes_tile_and_grants(admin):
    admin.post("/_hmc/registry/links", data={"id": "unifi", "name": "UniFi", "url": "https://hmfi.example.com/"})
    admin.post(f"/_hmc/people/{ADMIN}/link", data={"link": "unifi", "shown": "on"})
    assert admin.get("/_hmc/api/apps").json()["links"]
    r = admin.post("/_hmc/registry/links/unifi/delete", follow_redirects=False)
    assert r.status_code == 303
    assert admin.get("/_hmc/api/apps").json()["links"] == []
    assert admin.post("/_hmc/registry/links/unifi/delete").status_code == 404


def test_link_routes_are_admin_only(admin):
    pw = _person(admin)
    admin.cookies.clear()
    login(admin, "marta", pw)
    assert admin.post("/_hmc/registry/links", data={"id": "x", "name": "X", "url": "https://x/"}).status_code == 404
    assert admin.post("/_hmc/people/marta/link", data={"link": "x", "shown": "on"}).status_code == 404


def test_person_without_grants_sees_an_empty_launcher(admin):
    pw = _person(admin)
    admin.cookies.clear()
    login(admin, "marta", pw)
    page = admin.get("/_hmc/").text
    assert "No app is enrolled" not in page and "administrator enrolls" not in page
    assert "hmc-apps" not in page


def test_admin_empty_launcher_points_at_the_catalogue(admin):
    """HMC#311: an empty Home is the + tile alone, for an admin."""
    page = admin.get("/_hmc/").text
    assert 'class="hmc-tile hmc-tile--add" href="/_hmc/registry/catalogue"' in page


def test_one_bar_no_hm_bar_on_hmc_pages(admin):
    page = admin.get("/_hmc/people").text
    assert "<hm-bar" not in page and page.count('class="hmc-bar"') == 1
    assert 'aria-current="page">People' in page
    assert "hmc-back" not in page
    assert 'href="/_hmc/registry">&larr; Back' not in admin.get("/_hmc/registry").text


def test_no_bar_inside_hmobile(admin):
    """HMC#269: HMobile's web view names itself in the User-Agent; its native bar is the chrome."""
    ua = {"User-Agent": "Mozilla/5.0 (iPhone) AppleWebKit/605.1.15 HMobile/1.4.0"}
    for path in ("/_hmc/", "/_hmc/people", "/_hmc/account"):
        page = admin.get(path, headers=ua).text
        assert "hmc-bar" not in page and 'class="app-frame hmc hmc-native"' in page
    page = admin.get("/_hmc/people").text
    assert page.count('class="hmc-bar"') == 1 and "hmc-native" not in page


# --- HMC#32 -----------------------------------------------------------------
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
SVG = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def _add(admin, source="none", files=None, link_id="grafana", url="https://grafana.example.com/"):
    return admin.post("/_hmc/registry/links", data={"id": link_id, "name": "Grafana", "url": url,
                                                    "icon_source": source},
                      files=files, follow_redirects=False)


def test_id_rule_is_a_hint_not_a_capitalised_label(admin):
    page = admin.get("/_hmc/registry").text
    assert "lowercase, e.g. grafana" not in page          # the kit uppercases labels
    assert "Lowercase letters, digits and dashes, e.g. grafana." in page
    assert 'aria-describedby="l-id-hint"' in page
    assert ">Apps</a>" in page and ">Settings</a>" in page and ">System</a>" in page
    assert "<title>Apps · HMC</title>" in page
    assert "<title>Settings · HMC</title>" in admin.get("/_hmc/admin/refs").text   # the old URL redirects


def test_uploaded_icon_is_sniffed_and_served_only_to_who_sees_the_tile(admin):
    r = _add(admin, "upload", {"icon_file": ("x.txt", PNG, "text/plain")})  # declared type is ignored
    assert r.status_code == 303 and r.headers["location"].endswith("m=linked")
    admin.post(f"/_hmc/people/{ADMIN}/link", data={"link": "grafana", "shown": "on"})
    url = admin.get("/_hmc/api/apps").json()["links"][0]["icon"]
    assert url.startswith("/_hmc/links/grafana/icon?v=")
    got = admin.get(url)
    assert got.status_code == 200 and got.content == PNG
    assert got.headers["content-type"] == "image/png" and got.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in got.headers["content-security-policy"]
    assert f'src="{url}"' in admin.get("/_hmc/").text.replace("&amp;", "&")
    pw = _person(admin)
    admin.cookies.clear()
    login(admin, "marta", pw)
    assert admin.get(url).status_code == 404            # not shown to her: no icon either
    admin.cookies.clear()
    assert admin.get(url).status_code == 404            # signed out


def test_bad_upload_keeps_the_link_and_says_why(admin):
    r = _add(admin, "upload", {"icon_file": ("x.png", b"not an image", "image/png")})
    assert r.status_code == 400 and "Link added; icon: PNG" in r.text
    r = _add(admin, "upload", {"icon_file": ("x.png", PNG + b"\x00" * (256 * 1024), "image/png")}, link_id="big")
    assert r.status_code == 400 and "256 KB" in r.text
    assert "grafana" in admin.get("/_hmc/registry").text and "big" in admin.get("/_hmc/registry").text


def test_icon_from_the_site_prefers_the_touch_icon(admin, monkeypatch):
    from app import links
    seen = []
    def fake_get(url, limit, timeout=5.0):
        seen.append(url)
        if url == "https://grafana.example.com/":
            return (b'<html><head><link rel="icon" href="/fav.png">'
                    b'<link rel="apple-touch-icon" href="/touch.png"></head></html>')
        if url.endswith("/touch.png"):
            return PNG
        raise OSError("no")
    monkeypatch.setattr(links, "_get", fake_get)
    r = _add(admin, "site")
    assert r.status_code == 303 and r.headers["location"].endswith("m=linked")
    assert seen[:2] == ["https://grafana.example.com/", "https://grafana.example.com/touch.png"]
    assert 'src="/_hmc/links/grafana/icon?v=' in admin.get("/_hmc/registry").text


def test_site_without_icon_still_links_and_says_so(admin, monkeypatch):
    from app import links
    monkeypatch.setattr(links, "_get", lambda url, limit, timeout=5.0: b"<html></html>" if url.endswith(".com/") else b"nope")
    r = _add(admin, "site")
    assert r.status_code == 303 and r.headers["location"].endswith("m=linked-noicon")


def test_icon_can_be_changed_and_removed_after_enrollment(admin, monkeypatch):
    _add(admin)
    base = "/_hmc/registry/links/grafana/icon"
    r = admin.post(base, data={"action": "upload"}, files={"icon_file": ("i.svg", SVG, "image/svg+xml")},
                   follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("m=icon")
    admin.post(f"/_hmc/people/{ADMIN}/link", data={"link": "grafana", "shown": "on"})
    url = admin.get("/_hmc/api/apps").json()["links"][0]["icon"]
    got = admin.get(url)
    assert got.headers["content-type"].startswith("image/svg+xml")
    assert "default-src 'none'" in got.headers["content-security-policy"]   # the script never runs
    assert "Remove the icon" in admin.get("/_hmc/registry").text
    r = admin.post(base, data={"action": "remove"}, follow_redirects=False)
    assert r.headers["location"].endswith("m=icon-removed")
    assert admin.get("/_hmc/api/apps").json()["links"][0]["icon"] is None
    assert admin.post(base, data={"action": "bogus"}).status_code == 404
    assert admin.post("/_hmc/registry/links/nope/icon", data={"action": "remove"}).status_code == 404


def test_link_name_and_address_editable_after_add(admin):
    admin.post("/_hmc/registry/links", data={"id": "graf", "name": "Graf", "url": "https://a/"})
    r = admin.post("/_hmc/registry/links/graf/edit", data={"name": "Grafana", "url": "https://grafana.example.com/"},
                   follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("m=link-saved")
    admin.post(f"/_hmc/people/{ADMIN}/link", data={"link": "graf", "shown": "on"})
    assert admin.get("/_hmc/api/apps").json()["links"] == [
        {"id": "graf", "name": "Grafana", "url": "https://grafana.example.com/", "icon": None}]
    assert 'value="Grafana"' in admin.get("/_hmc/registry").text
    assert admin.post("/_hmc/registry/links/graf/edit", data={"name": "G", "url": "javascript:x"}).status_code == 400
    assert admin.post("/_hmc/registry/links/graf/edit", data={"name": "", "url": "https://a/"}).status_code == 400
    assert admin.post("/_hmc/registry/links/nope/edit", data={"name": "N", "url": "https://a/"}).status_code == 404


def test_people_one_save_applies_every_changed_select(admin):
    """People has one Save: selects of several people and links in one POST."""
    for lid in ("grafana", "unifi"):
        admin.post("/_hmc/registry/links", data={"id": lid, "name": lid.title(), "url": f"https://{lid}.example/"})
    _person(admin)
    page = admin.get("/_hmc/people").text
    assert 'id="people-access"' in page and page.count(">Save</button>") >= 1
    assert f'name="ln:marta:grafana" form="people-access"' in page
    r = admin.post("/_hmc/people/_save", data={"ln:marta:grafana": "on", "ln:marta:unifi": "off",
                                               f"ln:{ADMIN}:unifi": "on", "ln:nobody:grafana": "on"},
                   follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("m=saved")
    page = admin.get("/_hmc/people").text
    assert '<select id="ln-marta-grafana" name="ln:marta:grafana" form="people-access"><option value="off">off</option><option value="on" selected>' in page
    r = admin.post("/_hmc/people/_save", data={"ln:marta:grafana": "on"}, follow_redirects=False)
    assert r.headers["location"].endswith("m=unchanged")
