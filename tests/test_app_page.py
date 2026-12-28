"""An app's page: one flat list whose rows are pages, the same for an HM app and a catalogue app."""
import re

import pytest
from app import apppage, ops
from test_ops import host  # noqa: F401
from test_ops_refresh import install, reg  # noqa: F401


@pytest.fixture
def run(reg, admin, monkeypatch):  # noqa: F811
    install(reg)
    monkeypatch.setattr(ops, "tags", lambda *a, **k: ["v3", "v2", "v1"])
    return admin


def rows(page: str) -> dict:
    return dict(re.findall(r'id="part-(\w+)" [^>]*href="([^"]+)"', page))


def test_every_row_is_a_page_and_every_form_belongs_to_the_page_that_draws_it(run):
    found = rows(run.get("/_hmc/ops/hmdemo").text)
    forms = 0
    for part, href in found.items():
        r = run.get(href.replace("&amp;", "&"))
        body = r.text.split("<main", 1)[1].split("</main>")[0]
        assert r.status_code == 200 and re.sub(r"<[^>]+>", "", body).strip(), part
        for action in re.findall(r'<form method="post" action="([^"]+)"', body):
            # an update by tag stands on the status page and on Redeploy: either may answer it
            if action.split("/")[-1] not in ("update", "refresh"):
                assert apppage.posted(action.split("?")[0]) == part, (part, action)
            forms += 1
    assert forms > 8, forms


def test_an_unknown_part_is_no_page_and_an_absent_one_is_the_status(run):
    assert run.get("/_hmc/ops/hmdemo/nope").status_code == 404
    r = run.get("/_hmc/ops/hmdemo/keys", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/_hmc/ops/hmdemo/status"


def test_a_form_answers_on_its_own_page(run):
    r = run.post("/_hmc/ops/hmdemo/manifest/yaml", data={"yaml": "a: [unclosed"})
    assert r.status_code == 400 and "Not YAML" in r.text and "<h1>hmdemo: Deployment settings" in r.text
    r = run.post("/_hmc/ops/hmdemo/uninstall", data={"confirm": "x"})
    assert r.status_code == 400 and "<h1>hmdemo: Redeploy" in r.text


def test_the_menu_document_and_the_page_name_the_same_parts():
    """The iPhone app draws app/menu.py's tree, the web this page: one list, one order."""
    from app import i18n, menu
    keys = {"status": "ops.status", "deployment": "dep.title", "plugins": "sec.title", "web": "app.web",
            "backup": "app.backup", "observability": "app.observability"}
    for part, title in menu.SECTIONS:
        if part in keys:
            assert i18n.t(keys[part]) == title, part
    order = ["secrets" if p == "plugins" else p for p, _ in menu.SECTIONS]
    assert order == [p for p in apppage.PARTS if p in order]


def test_a_name_is_set_in_the_apps_settings(admin):
    from test_menu_rework import add_app
    add_app()
    page = admin.get("/_hmc/admin/apps/appx?place=app")
    assert page.status_code == 200 and 'name="label"' in page.text
    r = admin.post("/_hmc/admin/apps/appx?place=app", data={"label": "Papers"}, follow_redirects=False)
    assert r.status_code == 303
    assert "Papers" in admin.get("/_hmc/registry").text
