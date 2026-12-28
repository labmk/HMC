"""The settings search's index (app/searchindex.py) against the pages it names: a label drawn on an
admin page and missing from the index cannot be found by anyone."""
import html
import json
import re
import time

import pytest
from app import agent, appmenu, db, ops, registry, searchindex
from test_app_page import run  # noqa: F401
from test_ops import host  # noqa: F401
from test_ops_refresh import reg  # noqa: F401

FORM = re.compile(r"<form\b.*?</form>", re.S)
LABEL = re.compile(r"<label\b[^>]*>(.*?)</label>", re.S)
SUMMARY = re.compile(r'<details\b[^>]*class="[^"]*foldsec[^"]*"[^>]*>\s*<summary[^>]*>(.*?)</summary>', re.S)
INSIDE = re.compile(r'<(select|textarea|button)\b.*?</\1>|<span class="(?:fold-sub|hmc-muted|chip)[^"]*"[^>]*>.*?</span>'
                    r'|<span[^>]*aria-hidden="true"[^>]*>.*?</span>', re.S)
MENU = {"children": [
    {"id": "app/mail", "title": {"en": "Post box"}, "kind": "form", "read": "api/mail", "path": "api/mail", "form": [
        {"key": "address", "type": "string", "label": {"en": "Mail server"}, "help": {"en": "Where letters arrive"}}]},
    {"id": "plugins/plugins", "title": {"en": "Plugins"}, "kind": "group", "place": "plugins", "children": [
        {"id": "plugins/bird", "title": {"en": "Bird"}, "kind": "group", "load": "api/bird"}]}]}


def words(markup: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", INSIDE.sub("", markup))).split())


def index(client) -> list[dict]:
    r = client.get("/_hmc/search/index")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    return r.json()["entries"]


def drawn(page: str) -> set[str]:
    main = page.split("<main", 1)[1].split("</main>")[0]
    return {w for w in [words(m) for m in SUMMARY.findall(main)]
            + [words(m) for f in FORM.findall(main) for m in LABEL.findall(f)] if w}


def test_every_label_on_a_page_is_in_the_index(run):  # noqa: F811
    found = index(run)
    labels = {w for x in found for w in (x["label"], x.get("hint"))}    # both are searched
    seen = 0
    missing = {}
    for path in dict.fromkeys(x["href"].partition("#")[0] for x in found):
        r = run.get(path)
        assert r.status_code == 200, path
        on = drawn(r.text)
        seen += len(on)
        if on - labels:
            missing[path] = sorted(on - labels)
    assert not missing, missing
    assert seen > 120, seen


def test_the_index_is_one_answer_that_asks_nobody_and_holds_no_value(run, monkeypatch):  # noqa: F811
    con = db.connect()
    try:
        from app import settings
        settings.put(con, "tester", "location.city", "Synthetic-by-the-Sea")
        con.commit()
    finally:
        con.close()

    def nobody(*a, **k):
        raise AssertionError("the index asked someone")
    for owner, name in ((agent, "call"), (appmenu, "call"), (appmenu, "read"), (ops, "tags")):
        monkeypatch.setattr(owner, name, nobody)
    text = json.dumps(index(run))
    assert "City" in text and "Synthetic-by-the-Sea" not in text


def test_only_an_administrator_gets_the_index(client):
    assert client.get("/_hmc/search/index").status_code == 401


def test_an_apps_menu_is_read_once_per_version_and_its_fields_are_found(run, monkeypatch):  # noqa: F811
    row = {"app": "hmdemo", "name": "HMDemo", "label": None, "state": "enrolled",
           "contract": json.dumps({"version": "1.0.0", "settings": [
               {"key": "title", "type": "string", "layer": "instance", "group": "Display", "label": "Archive title",
                "help": "Shown above the list"},
               {"key": "where", "type": "string", "ref": "hm/location", "label": "Held by HMC"}]})}
    asked = []

    def call(method, r, path, token, **k):
        asked.append(path)
        return (200, MENU) if path == "menu" else (200, {"children": [
            {"id": "plugins/bird/song", "title": {"en": "Song"}, "kind": "form", "read": "api/song", "path": "api/song",
             "form": [{"key": "tune", "type": "string", "label": {"en": "Tune"}}]}]})
    monkeypatch.setattr(appmenu, "call", call)
    monkeypatch.setattr(appmenu, "declared", lambda r: "menu")
    monkeypatch.setattr(appmenu, "check", lambda body: [])
    monkeypatch.setattr(appmenu, "_LAST", {})
    monkeypatch.setattr(appmenu, "_LOADS", {})
    monkeypatch.setattr(searchindex, "_READ", {})
    monkeypatch.setattr(registry, "all_apps", lambda con: [row])
    searchindex.tick()
    searchindex.tick()
    assert asked == ["menu", "api/bird"]
    found = {x["label"]: x for x in index(run)}
    assert found["Mail server"]["hint"] == "Where letters arrive"
    assert found["Mail server"]["href"] == "/_hmc/registry/hmdemo/menu/app/mail#hmc-find=Mail%20server"
    assert found["Archive title"]["href"] == "/_hmc/admin/apps/hmdemo?place=app#hmc-find=Archive%20title"
    assert found["Archive title"]["path"].endswith("Settings › Display") and "Display" in found
    assert "Held by HMC" not in found       # HMC's Settings holds it, the app's page does not draw it
    assert found["Tune"]["path"].endswith("Plugins › Bird › Song")


def test_an_app_that_does_not_answer_is_asked_again_later(monkeypatch, client):
    row = {"app": "hmdemo", "state": "enrolled", "contract": json.dumps({"version": "1.0.0"})}
    asked = []
    monkeypatch.setattr(registry, "all_apps", lambda con: [row])
    monkeypatch.setattr(appmenu, "declared", lambda r: "menu")
    monkeypatch.setattr(appmenu, "read", lambda r, token: asked.append(1))
    monkeypatch.setattr(searchindex, "_READ", {})
    searchindex.tick()
    searchindex.tick()
    assert len(asked) == 1
    searchindex._READ["hmdemo"] = (None, time.time() - searchindex.AGAIN_S - 1)
    searchindex.tick()
    assert len(asked) == 2


@pytest.mark.parametrize("lang", ["de", "ru"])
def test_every_name_has_its_words_in_each_language(admin, lang):
    from app import i18n
    table = i18n.tables()[lang]
    for title, _, labels in (*searchindex.SETTINGS.values(), *searchindex.SYSTEM.values()):
        for key in (title, *labels):
            assert key.startswith(("=", "set:")) or key in table, key
    for title, labels in searchindex.RUN.values():
        assert all(k in table for k in (title, *labels)), title
    assert all(k in table for k in (*searchindex.PEOPLE, *searchindex.LINK))
