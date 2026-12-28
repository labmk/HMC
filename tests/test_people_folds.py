"""People is a stack of folds, one per person."""
import re


def _fold(page, handle):
    m = re.search(rf'<details class="folditem hmc-person" id="person-{handle}"( open)?>'
                  r'<summary>(.*?)</summary>', page, re.S)
    assert m, handle
    return m.group(1) == " open", m.group(2)


def test_closed_line_is_name_handle_role(admin):
    r = admin.post("/_hmc/people/new", data={"handle": "zed", "display": "Zed Example",
                                             "passphrase": "maple river onyx tulip"},
                   follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("&p=zed")
    page = admin.get("/_hmc/people").text
    opened, summary = _fold(page, "zed")
    assert not opened
    assert "Zed Example" in summary and ">zed<" in summary and ">member<" in summary
    assert "<form" not in summary


def test_a_post_reopens_that_person_only(admin):
    admin.post("/_hmc/people/new", data={"handle": "zed", "display": "Zed",
                                         "passphrase": "maple river onyx tulip"})
    r = admin.post("/_hmc/people/zed", data={"action": "admin"}, follow_redirects=False)
    assert r.status_code == 303
    page = admin.get(r.headers["location"]).text if r.status_code == 303 else r.text
    opened, summary = _fold(page, "zed")
    assert opened and ">admin<" in summary
    handles = re.findall(r'id="person-([^"]+)"', page)
    assert len(handles) >= 2 and sum(_fold(page, h)[0] for h in handles) == 1


def test_an_error_keeps_the_person_open(admin):
    admin.post("/_hmc/people/new", data={"handle": "zed", "display": "Zed",
                                         "passphrase": "maple river onyx tulip"})
    r = admin.post("/_hmc/people/zed", data={"action": "setpw", "passphrase": "short"})
    assert r.status_code == 400 and _fold(r.text, "zed")[0]
