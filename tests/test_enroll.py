"""Reports carry Copy and a level filter, and HMC's name for an app is editable."""
from app import registry
from conftest import enroll_app


def test_log_box_hides_pass_by_default_but_only_behind_js():
    from app import pages
    html = pages.log_box([("pass", "a"), ("fail", "b")])
    assert 'value="pass">' in html and 'value="fail" checked>' in html
    assert 'class="hmc-log__bar" hidden' in html and "data-copy" in html
    assert 'value="pass" checked>' in pages.log_box([("pass", "a")])


def test_rename_survives_recheck_and_empty_restores(admin, mock_hmc, monkeypatch):
    enroll_app("demo", f"{mock_hmc}/demo/")
    own = admin.get("/_hmc/registry/demo").text
    r = admin.post("/_hmc/registry/demo/name", data={"label": "Travel"}, follow_redirects=False)
    assert r.status_code == 303
    admin.post("/_hmc/registry/demo/recheck")
    assert "<title>Travel" in admin.get("/_hmc/registry/demo").text
    admin.post("/_hmc/registry/demo/name", data={"label": "  "})
    assert admin.get("/_hmc/registry/demo").text.split("<title>")[1][:20] == own.split("<title>")[1][:20]
