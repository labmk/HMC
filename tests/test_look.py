"""The page rules tests/browser/look_acceptance.py measures in a browser, where the server decides them."""
from app import pages


def test_headings_follow_the_pages_order():
    assert pages.outline("<h3>a</h3><h4>b</h4><h3>c</h3>") == "<h2>a</h2><h3>b</h3><h2>c</h2>"
    assert pages.outline('<h2 class="x">a</h2><h4>b</h4><h4>c</h4>') == '<h2 class="x">a</h2><h3>b</h3><h3>c</h3>'


def test_a_folds_summary_is_the_title_above_its_headings():
    html = "<h2>a</h2><details><summary>s</summary><h2>b</h2><details><h5>c</h5></details></details><h3>d</h3>"
    assert pages.outline(html) == ("<h2>a</h2><details><summary>s</summary><h3>b</h3><details><h4>c</h4></details>"
                                   "</details><h3>d</h3>")


def test_a_gateway_status_keeps_its_reason_behind_cloudflare(admin, monkeypatch):  # noqa: F811
    from app import web
    monkeypatch.setattr(web.pages, "registry_page", lambda *a, **k: "why")
    monkeypatch.setattr(web, "_html", lambda body, *a, **k: web.HTMLResponse(body, 502))
    assert admin.get("/_hmc/registry").status_code == 502
    behind = admin.get("/_hmc/registry", headers={"cf-ray": "1"})
    assert behind.status_code == 503 and behind.text == "why"
