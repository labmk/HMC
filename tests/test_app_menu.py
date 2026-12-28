"""An app's own menu nodes (contract 1.71 §4 Menu, HMC#557) against the kit's mock demo app:
HMC appends them under apps/hm/<app>/<place>/menu/, proxies only the routes they name as the governor
with X-HM-Actor, checks confirm and files first, and draws nothing when the app fails."""
import importlib.util
import socket
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from app import appmenu, catalogue, db, registry, web
from conftest import ADMIN, enroll_app

ROOT = Path(__file__).resolve().parent.parent
MOCK = ROOT / "vendor/hmkit/tools/mock-hmc"
P = "/_hmc/api/registry/demo/app/api/v1/menu/"


def _mock_module():
    spec = importlib.util.spec_from_loader("mock_hmc_menu", SourceFileLoader("mock_hmc_menu", str(MOCK)))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def demo():
    # Its own instance: these tests approve the demo's chats and fill its jobs log.
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    p = subprocess.Popen([sys.executable, str(MOCK), "--port", str(port)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    p.terminate()


@pytest.fixture
def enrolled(admin, demo, monkeypatch):
    """The demo enrolled; HMC's governor token minted with the mock's key, as the demo trusts
    only its own issuer."""
    mock = _mock_module()
    monkeypatch.setattr(web, "_issue", lambda h: mock.hmtoken.issue(
        mock.SEED, mock.KID, mock.ISS, demo, "hmc" if h == registry.GOVERNOR else "alice"))
    ok, report = enroll_app("demo", f"{demo}/demo/")
    assert ok, report
    appmenu.forget("demo")
    return admin


def _nodes(c):
    r = c.get("/_hmc/api/menu/apps/demo")
    assert r.status_code == 200
    return r.json()


def _walk(ns):
    for n in ns:
        yield n
        yield from _walk(n.get("children", []))


def test_app_nodes_follow_hmcs_prefixed_and_proxied(enrolled):
    body = _nodes(enrolled)
    assert catalogue._reader().menu_children_errors(body, "apps/hm/demo") == []
    ids = [n["id"] for n in _walk(body["children"])]
    own = [i for i in ids if "/menu/" in i]
    assert own and ids.index(own[0]) > ids.index("apps/hm/demo/app/public-name")
    nodes = {n["id"]: n for n in _walk(body["children"])}
    assert nodes["apps/hm/demo/app/menu/status"]["read"] == "registry/{app}/app/api/v1/menu/status"
    assert nodes["apps/hm/demo/app/menu/telegram/chats"]["actions"][0]["path"] == \
        "registry/{app}/app/api/v1/menu/chats/{id}/approve"


def test_reads_and_writes_reach_the_app_with_the_actor(enrolled):
    c = enrolled
    _nodes(c)
    assert c.get(P + "chats").json()["items"]
    assert c.post(P + "chats/c1/approve", json={}).status_code == 200
    assert {i["id"]: i["facts"]["state"] for i in c.get(P + "chats").json()["items"]}["c1"] == "approved"
    assert f"{ADMIN} approved c1" in c.get(P + "jobs").json()["lines"]


def test_only_named_routes_and_only_an_admin(enrolled, client):
    c = enrolled
    _nodes(c)
    assert c.get("/_hmc/api/registry/demo/app/api/v1/search?q=x").status_code == 404
    assert c.post(P + "status", json={}).status_code == 404       # a read is GET only
    assert c.post(P + "chats/c1/x/approve", json={}).status_code == 404
    c.cookies.clear()
    assert c.get(P + "status").status_code == 401


def test_confirm_is_checked_before_the_app_sees_it(enrolled):
    c = enrolled
    _nodes(c)
    r = c.post(P + "reset", json={})
    assert r.status_code == 400 and "reset" in r.json()["error"]
    assert f"{ADMIN} reset" not in c.get(P + "jobs").json()["lines"]
    assert c.post(P + "reset", json={"confirm": "reset"}).status_code == 200


def test_a_file_input_is_streamed_as_multipart_and_checked(enrolled):
    c = enrolled
    _nodes(c)
    r = c.post(P + "import", files={"archive": ("a.zip", b"PK\x03\x04data", "application/zip")},
               data={"body": '{"note": "first"}'})
    assert r.status_code == 200, r.text
    assert (r.json()["bytes"], r.json()["note"]) == (8, "first")
    assert c.post(P + "import", files={"archive": ("a.txt", b"x", "text/plain")}).status_code == 400
    big = b"0" * (1048576 + 1)
    assert c.post(P + "import", files={"archive": ("b.zip", big, "application/zip")}).status_code == 400
    assert c.post(P + "import", json={"note": "x"}).status_code == 400


def test_an_app_that_fails_adds_nothing(enrolled, monkeypatch):
    monkeypatch.setattr(appmenu, "call", lambda *a, **k: (0, {"error": "down"}))
    body = _nodes(enrolled)
    ids = [n["id"] for n in _walk(body["children"])]
    assert "apps/hm/demo/app/public-name" in ids and not [i for i in ids if "/menu/" in i]
    monkeypatch.setattr(appmenu, "call", lambda *a, **k: (200, {"children": [{"id": "x", "title": {"en": "x"},
                                                                               "kind": "settings", "schema": "a", "config": "b"}]}))
    assert not [n for n in _walk(_nodes(enrolled)["children"]) if "/menu/" in n["id"]]


W = "/_hmc/registry/demo/menu/"


def test_the_app_page_draws_its_nodes_as_rows(enrolled):
    html = enrolled.get("/_hmc/registry/demo").text
    # every node is a row to its page: a leaf at its own path, a group at /_hmc/apps/<app>/menu/<id>
    assert f'href="{W}import"' in html and f'href="{W}status"' in html and f'href="{W}jobs"' in html
    assert 'href="/_hmc/apps/demo/menu/telegram"' in html and ">Telegram<" in html
    assert 'name="archive"' not in html and f'{W}telegram/chats' not in html
    assert f'data-panel-src="{W}' not in html and "menu/status?fragment" not in html
    assert html.index("Redeploy and uninstall") < html.index(">Telegram<") if "Redeploy" in html else ">Run by HMC<" in html


def test_a_group_is_a_page_listing_its_children(enrolled):
    c = enrolled
    c.get("/_hmc/registry/demo")
    page = c.get("/_hmc/apps/demo/menu/telegram")
    assert page.status_code == 200 and "data-panel-src" not in page.text and "hmc-lazy" not in page.text
    assert f'class="foldsec foldlink" data-node="telegram/chats" id="menu-telegram-chats" href="{W}telegram/chats"' in page.text
    assert 'href="/_hmc/registry/demo"' in page.text and "<h1>Telegram</h1>" in page.text     # Back to the app
    # a leaf goes Back to its group; one node has one path
    leaf = c.get(W + "telegram/chats").text
    assert 'href="/_hmc/apps/demo/menu/telegram"' in leaf and "Family" in leaf
    moved = c.get(W + "telegram", follow_redirects=False)
    assert moved.status_code == 303 and moved.headers["location"] == "/_hmc/apps/demo/menu/telegram"
    moved = c.get("/_hmc/apps/demo/menu/status", follow_redirects=False)
    assert moved.status_code == 303 and moved.headers["location"] == W + "status"
    assert c.get("/_hmc/apps/demo/menu/nope").status_code == 404


def test_a_plugin_group_page_draws_every_part_and_the_card_its_state(enrolled, monkeypatch):
    """The app's `plugins` place: the state node is on the app page, read while it renders; a plugin
    group's page holds all its parts at once, each in its own data-menu-node, none fetched after load."""
    real = appmenu.call

    def call(method, row, rel, token, *a, **k):
        st, body = real(method, row, rel, token, *a, **k)
        if rel == "api/v1/menu" and st == 200:
            kids = [dict(n, place="plugins") if n["id"] == "telegram" else n for n in body["children"]]
            kids[1]["children"].append(dict(next(n for n in kids if n["id"] == "status"), id="telegram/state"))
            kids.append(dict(next(n for n in kids if n["id"] == "status"), id="state", place="plugins"))
            body = {**body, "children": kids}
        return st, body
    monkeypatch.setattr(appmenu, "call", call)
    c = enrolled
    assert 'href="/_hmc/registry/demo/plugins"' in c.get("/_hmc/registry/demo").text
    card = c.get("/_hmc/registry/demo/plugins").text
    assert 'id="menu-state"' in card and "Chats waiting" in card
    assert 'href="/_hmc/apps/demo/menu/telegram"' in card and 'data-panel-src="/_hmc/registry/demo/menu' not in card
    page = c.get("/_hmc/apps/demo/menu/telegram").text
    assert page.count('class="hmc-part"') == 2 and page.count("<div data-menu-node>") == 2
    assert "Chats waiting" in page and "Family" in page and "data-panel-src" not in page
    assert f'action="{W}telegram/chats?action=approve&amp;item=c1"' in page
    leaf = c.get(W + "telegram/chats").text
    assert 'href="/_hmc/apps/demo/menu/telegram"' in leaf


def test_node_pages_read_the_app(enrolled):
    c = enrolled
    c.get("/_hmc/registry/demo")
    assert "Chats waiting" in c.get(W + "status").text
    chats = c.get(W + "telegram/chats").text
    assert "Family" in chats and f'action="{W}telegram/chats?action=approve&amp;item=c1"' in chats
    # the node's own page marks its node, so hmc.js answers Accept or Skip in place
    assert "<div data-menu-node>" in chats
    assert c.get(W + "nope").status_code == 404


def test_forms_post_without_javascript(enrolled):
    c = enrolled
    c.get("/_hmc/registry/demo")
    r = c.post(W + "telegram/chats?action=approve&item=c1")
    assert r.status_code == 200 and '<div data-menu-node><p role="status">Done.</p>' in r.text
    assert f"{ADMIN} approved c1" in c.get(W + "jobs").text
    r = c.post(W + "reset", data={"confirm": "nope"})
    assert r.status_code == 400 and "confirm: type reset" in r.text
    assert c.post(W + "reset", data={"confirm": "reset"}).status_code == 200
    r = c.post(W + "import", files={"archive": ("a.zip", b"PK\x03\x04data", "application/zip")}, data={"note": "web"})
    assert r.status_code == 200, r.text
    assert "imported a.zip (8 bytes)" in c.get(W + "jobs").text
    r = c.post(W + "import", files={"archive": ("a.txt", b"x", "text/plain")})
    assert r.status_code == 400 and "archive: not application/zip" in r.text
    assert c.post(W + "telegram/chats?action=nope&item=c1").status_code == 404
    assert c.post(W + "status").status_code == 404


def test_a_nodes_commands_are_prefixed_and_proxied(enrolled):
    """contract 2.7: a command is an action with no item; HMC prefixes its path and forwards exactly
    its method and path, and nothing the menu does not name."""
    c = enrolled
    nodes = {n["id"]: n for n in _walk(_nodes(c)["children"])}
    want = "registry/{app}/app/api/v1/menu/chats/approve"
    assert nodes["apps/hm/demo/app/menu/status"]["commands"][0]["path"] == want
    assert nodes["apps/hm/demo/app/menu/telegram/chats"]["commands"][0]["path"] == want
    assert c.post(P + "chats/approve", json={}).status_code == 200
    assert f"{ADMIN} approved all" in c.get(P + "jobs").json()["lines"]
    assert c.get(P + "chats/approve").status_code == 404           # a command is its method only
    assert c.post(P + "chats/approve/x", json={}).status_code == 404
    assert c.put(P + "chats/approve", json={}).status_code == 404


def test_commands_are_buttons_posting_to_the_node(enrolled):
    c = enrolled
    c.get("/_hmc/registry/demo")
    facts = c.get(W + "status").text
    post = f'action="{W}status?command=approve-all"'
    assert post in facts and "Approve all" in facts
    assert facts.index("Chats waiting") < facts.index('class="hmc-commands"')     # under the values
    chats = c.get(W + "telegram/chats").text
    assert f'action="{W}telegram/chats?command=approve-all"' in chats
    assert chats.index('class="hmc-commands"') < chats.index("<table")            # above the list
    assert chats.index('class="hmc-commands"') < chats.index("Family")


def test_a_command_posts_its_method_and_path(enrolled):
    c = enrolled
    c.get("/_hmc/registry/demo")
    r = c.post(W + "status?command=approve-all")
    assert r.status_code == 200 and "Done." in r.text
    assert f"{ADMIN} approved all" in c.get(W + "jobs").text
    assert c.post(W + "telegram/chats?command=approve-all").status_code == 200
    assert c.post(W + "status?command=nope").status_code == 404
    assert c.post(W + "telegram/chats?command=approve").status_code == 404       # an item action's id
    assert c.post(W + "reset?command=approve-all").status_code == 404            # a form has no commands


def test_a_command_with_a_form_or_confirm_asks_first():
    from app import pages
    node = {"id": "x", "commands": [
        {"id": "a", "label": {"en": "Plain"}, "method": "POST", "path": "p", "form": []},
        {"id": "b", "label": {"en": "Stop all"}, "method": "POST", "path": "q", "form": [],
         "confirm": {"word": "stop"}},
        {"id": "c", "label": {"en": "Name it"}, "method": "POST", "path": "r",
         "form": [{"key": "name", "type": "string", "label": "Name"}]}]}
    html = pages.menu_commands("demo", node)
    assert html.startswith('<div class="hmc-commands">') and html.count("<form") == 3
    # the confirm command: a danger summary that opens its form, the form's own button danger too
    assert html.count('<details class="hmc-command">') == 2 and html.count("btn-danger") == 2
    assert 'name="confirm"' in html and 'name="name"' in html
    assert pages.menu_commands("demo", {"id": "x"}) == ""


def test_an_open_command_is_the_form_under_the_values_and_once_stays_on_the_page():
    """contract 2.13: a settings form drawn open, its label on the submit button, its secret with the eye; a
    command answered once posts as a full page, never swapped into the fold (hmc.js data-full-page)."""
    from app import pages
    node = {"id": "plugins/mail-server", "commands": [
        {"id": "settings", "label": {"en": "Save"}, "method": "POST", "path": "s", "open": True,
         "form": [{"key": "on", "type": "bool", "label": "On"}, {"key": "password", "type": "secret", "label": "Pw"}]},
        {"id": "show", "label": {"en": "Show password"}, "method": "POST", "path": "w", "once": "password"}]}
    html = pages.menu_commands("demo", node)
    assert "<details" not in html and html.index('name="password"') < html.index('class="hmc-commands"')
    assert '<button class="btn-primary" type="submit">Save</button>' in html and 'data-reveal=' in html
    show = html[html.index('class="hmc-commands"'):]
    assert "data-full-page" in show and "Show password" in show


def test_plain_commands_sit_beside_an_open_forms_button():
    """An open form's submit and the node's plain commands are one row: each plain button posts its
    own command (formaction, hmc.js follows it), never the form's inputs; a form or confirm command
    stays a button in the row below."""
    from app import pages
    node = {"id": "read", "commands": [
        {"id": "read", "label": {"en": "Read"}, "method": "POST", "path": "r", "open": True,
         "form": [{"key": "folders", "type": "set", "tree": True, "label": "F", "choices": ["A", "A/x.pdf"]}]},
        {"id": "read-all", "label": {"en": "Read all"}, "method": "POST", "path": "a"},
        {"id": "wipe", "label": {"en": "Wipe"}, "method": "POST", "path": "w", "confirm": {"word": "WIPE"}}]}
    html = pages.menu_commands("demo", node)
    form = html[:html.index("</form>")]
    row = form[form.index('<div class="hmc-commands">'):]
    assert row.index(">Read</button>") < row.index(">Read all</button>")
    assert 'formaction="/_hmc/registry/demo/menu/read?command=read-all" formnovalidate' in row
    assert "Wipe" in html[html.index("</form>"):]


def test_place_puts_a_node_in_its_section():
    """contract 2.1: a top-level node's `place` picks its card; its children follow it, and the key
    itself is not passed on. contract 2.9: HMC's sections and the app's own nodes are captioned
    apart, the app's one level up under its name. contract 2.12: a `plugins` node is the app's, in
    a Plugins card before its other nodes, with its id unchanged; HMC's Secrets stays HMC's."""
    from app import appmenu, menu
    t = {"en": "x"}
    own = appmenu.rewrite("demo", [{"id": "feeds", "title": t, "kind": "group", "place": "plugins",
                                    "children": [{"id": "feeds/ics", "title": t, "kind": "log", "read": "f"}]},
                                   {"id": "layout", "title": t, "kind": "log", "read": "l"}])
    hmc = [{"id": "apps/hm/demo/secrets", "title": t, "kind": "resource", "list": "s"},
           {"id": "apps/hm/demo/plugins/configuration", "title": t, "kind": "settings", "schema": "s", "config": "c"}]
    top = menu.sections("apps/hm/demo", hmc + own, "Demo")
    assert [(n["id"], n["section"]["en"]) for n in top] == [("apps/hm/demo/plugins/secrets", "Run by HMC"),
                                                           ("apps/hm/demo/plugins/configuration", "Plugins"),
                                                           ("apps/hm/demo/plugins/menu/feeds", "Plugins"),
                                                           ("apps/hm/demo/app/menu/layout", "Demo")]
    assert top[0]["kind"] == "resource"          # Secrets alone is the section itself, no group around it
    keys = [{"id": "apps/hm/demo/keys", "title": t, "kind": "group", "children": []}]
    assert [c["id"] for c in menu.sections("apps/hm/demo", hmc + keys, "Demo")[0]["children"]] == [
        "apps/hm/demo/plugins/secrets", "apps/hm/demo/plugins/keys"]
    assert "place" not in own[0] and own[0]["children"][0]["id"] == "apps/hm/demo/plugins/menu/feeds/ics"


def test_place_status_and_observability():
    """contract 2.2: an app's own Status joins section 1 after HMC's status facts, its
    Diagnostics joins Observability; HMC's own status leaves are spread as before."""
    from app import appmenu, menu
    t = {"en": "x"}
    hmc = [{"id": "apps/hm/demo/status", "title": t, "kind": "group",
            "children": [{"id": "apps/hm/demo/status/facts", "title": t, "kind": "facts", "read": "f"}]}]
    own = appmenu.rewrite("demo", [{"id": "status", "title": t, "kind": "log", "read": "s", "place": "status"},
                                   {"id": "diagnostics", "title": t, "kind": "log", "read": "d",
                                    "place": "observability"}])
    tree = {s["id"]: [c["id"] for c in s["children"]] for s in menu.sections("apps/hm/demo", hmc + own, "Demo")}
    assert tree == {"apps/hm/demo/status": ["apps/hm/demo/status/facts", "apps/hm/demo/status/menu/status"],
                    "apps/hm/demo/observability": ["apps/hm/demo/observability/menu/diagnostics"]}


def test_status_facts_are_a_part_of_hmcs_status_card():
    """contract 2.27: an app's `place: status` facts are drawn in HMC's status card (its children,
    2.10), on the web in the Status and update fold; there is no Status page of the app's own."""
    from app import appmenu, menu
    t = {"en": "x"}
    hmc = [{"id": "apps/hm/demo/status", "title": t, "kind": "group", "children": [
        {"id": "apps/hm/demo/status/facts", "title": t, "kind": "facts", "read": "f"},
        {"id": "apps/hm/demo/status/update", "title": t, "kind": "form"}]}]
    own = appmenu.rewrite("demo", [{"id": "status", "title": t, "kind": "facts", "read": "s", "place": "status"}])
    [status] = menu.sections("apps/hm/demo", hmc + own, "Demo")
    assert [c["id"] for c in status["children"]] == ["apps/hm/demo/status/facts", "apps/hm/demo/status/update"]
    assert [c["id"] for c in status["children"][0]["children"]] == ["apps/hm/demo/status/menu/status"]


def test_the_contract_is_a_fold_open_only_when_it_failed():
    from app import pages
    def rep(ok):
        return {"contract-check": {"passed": ok, "results": [{"status": "warn", "check": "a"}, {"status": "pass", "check": "b"}]}}
    good, bad = pages.contract_item("demo", rep(True)), pages.contract_item("demo", rep(False))
    assert good.startswith('<details class="folditem"><summary>Contract<span class="fold-sub">pass · warnings: 1</span>')
    assert bad.startswith('<details class="folditem" open>') and "FAIL · warnings: 1" in bad
    assert "fold-sub" not in pages.contract_item("demo", {})


def test_an_address_fact_is_a_link():
    """4.05.0: hmbi's Exposures named each wall display's address as text (
    "I need links to test"). A path on this origin or an http(s) URL is a link; nothing else is."""
    from app import pages
    assert pages.fact_value("/hmbi/api/export/png?view=month") == (
        '<a href="/hmbi/api/export/png?view=month" target="_blank" rel="noopener">/hmbi/api/export/png?view=month</a>')
    assert pages.fact_value("https://example.org/x").startswith('<a href="https://example.org/x"')
    for text in ("//evil.example/x", "javascript:alert(1)", "/two words", "5 min", "<b>/x</b>"):
        assert "<a " not in pages.fact_value(text), text


def test_items_are_rows_with_an_inline_field_2_10():
    """contract 2.10: one row per item, the actions at its end; a one-string action without confirm
    is the fact's field, prefilled and posted by its button; an item's `actions` limits what it offers;
    its `note` is the second line under that field."""
    from app import pages
    node = {"id": "p", "actions": [
        {"id": "accept", "label": {"en": "Accept"}, "method": "POST", "path": "a/{id}",
         "form": [{"key": "target", "type": "string", "label": "Target"}]},
        {"id": "skip", "label": {"en": "Skip"}, "method": "POST", "path": "s/{id}"},
        {"id": "undo", "label": {"en": "Undo"}, "method": "POST", "path": "u/{id}"}]}
    items = [{"id": "f1", "title": "Auto", "note": "car letters", "actions": ["accept", "skip"],
              "facts": {"files": "37", "target": "Car <x>"}},
             {"id": "f2", "title": "Scans", "actions": ["undo"], "facts": {"files": "3", "target": "Misc"}}]
    html = pages.menu_rows("demo", node, items, "open")
    open_row, done_row = html.split("<tbody>")[1].split("</tr>")[:2]
    assert '<input form="r0-accept" name="target" value="Car &lt;x&gt;"' in open_row
    assert '<form id="r0-accept" method="post"' in open_row and "filter=open" in open_row
    assert open_row.index("<input") < open_row.index('class="hmc-note">car letters')
    assert ">Skip<" in open_row and ">Undo<" not in open_row
    assert "<input" not in done_row and '<td data-key="target">Misc</td>' in done_row and ">Undo<" in done_row
    assert html.count('class="hmc-row-acts"') == 2
    # a confirm action is never inline
    node["actions"][0]["confirm"] = {"word": "go", "label": {"en": "x"}}
    assert "<input form=" not in pages.menu_rows("demo", node, items[:1])


def test_filters_link_and_group_page_2_10():
    from app import pages
    node = {"id": "p", "filters": [{"id": "open", "label": {"en": "Open 2"}}, {"id": "all", "label": {"en": "All 3"}}]}
    html = pages.menu_filters("demo", node, "")
    assert html.count("<a ") == 2 and 'filter=open" aria-current="true">Open 2<' in html
    assert 'filter=all" aria-current' in pages.menu_filters("demo", node, "all")
    assert pages.menu_filters("demo", {"id": "p"}, "") == ""
    rows = pages.app_menu_rows("demo", [{"id": "m", "title": {"en": "Migration"}, "kind": "group", "children": []},
                                        {"id": "m/ops", "title": {"en": "Go to Operations"}, "kind": "link", "href": "ops?x=1"},
                                        {"id": "m/state", "title": {"en": "State"}, "kind": "log", "read": "r"}], "/demo")
    assert 'id="menu-m"' in rows and 'id="menu-m-state"' in rows and "<details" not in rows
    assert 'href="/_hmc/apps/demo/menu/m"' in rows and 'href="/_hmc/registry/demo/menu/m/state"' in rows
    assert 'href="/demo/ops?x=1">Go to Operations<' in rows
    assert pages.app_link("/demo", ".") == pages.app_link("/demo/", "./") == "/demo/"


def test_the_plugins_card_draws_state_and_each_plugin_is_a_row_to_its_page():
    """A facts node sits on the card, server-rendered; a plugin group is one row to a page that draws
    every part at once, each in its own data-menu-node; an app's wrapper group `plugins` is unwrapped."""
    from app import pages
    tg = {"id": "plugins/telegram", "title": {"en": "Telegram"}, "kind": "group", "children": [
        {"id": "plugins/telegram/state", "title": {"en": "State"}, "kind": "facts", "read": "r"},
        {"id": "plugins/telegram/token", "title": {"en": "Bot token"}, "kind": "form",
         "submit": {"method": "POST", "path": "t"}, "form": [{"key": "token", "type": "secret", "label": "Bot token"}]},
        {"id": "plugins/telegram/chats", "title": {"en": "Chats"}, "kind": "resource", "list": "c"}]}
    body = lambda n: f"<p>body of {n['id']}</p>"
    html = pages.plugin_rows("demo", [{"id": "plugins", "title": {"en": "Plugins"}, "kind": "group", "children": [
        {"id": "plugins/state", "title": {"en": "State"}, "kind": "facts", "read": "s"}, tg,
        {"id": "plugins/mail", "title": {"en": "Mail"}, "kind": "resource", "list": "m"},
        {"id": "plugins/smb", "title": {"en": "SMB share"}, "kind": "facts", "read": "b"}]}], "", body)
    assert ">Plugins<" not in html and 'id="menu-plugins"' not in html
    assert html.startswith('<section class="hmc-part" id="menu-plugins-state">') and "body of plugins/state" in html
    assert "<details" not in html and "data-panel-src" not in html and "hmc-lazy" not in html
    for ident, page in (("plugins/telegram", "/_hmc/apps/demo/menu/plugins/telegram"),
                        ("plugins/mail", "/_hmc/registry/demo/menu/plugins/mail"),
                        ("plugins/smb", "/_hmc/registry/demo/menu/plugins/smb")):
        assert f'class="foldsec foldlink" data-node="{ident}"' in html and f'href="{page}"' in html
    assert "body of plugins/telegram" not in html                     # a plugin's parts are on its page
    part = pages.plugin_part("demo", tg, "", body)
    assert part.count('class="hmc-part"') == 4 and part.count("<div data-menu-node>") == 3
    assert "data-panel-src" not in part and "body of plugins/telegram/chats" in part


def test_a_tree_set_nests_its_paths_and_opens_where_something_is_ticked():
    """contract 2.16: each path under the longest other choice it starts with; a branch has a twist,
    open only when something under it is ticked; a label names its node alone."""
    from app import pages
    x = {"key": "folders", "type": "set", "tree": True, "label": "Folders",
         "choices": ["A", "A/B", "A/B/C", "A/BB", "D"], "choices_labels": {"A/B/C": "C (2)"}}
    html = pages._menu_input(x, ["A/B/C"], "f")
    assert html.count('<input type="checkbox"') == 5 and html.count('class="hmc-tree__twist"') == 2
    a = html.index('value="A"'); b = html.index('value="A/B"'); c = html.index('value="A/B/C"')
    assert a < b < c and html.index('value="A/BB"') > c and html.index('value="D"') > c
    assert html[c:].startswith('value="A/B/C" checked> C (2)</label>')
    assert html.count("hmc-tree--open") == 2                      # A and A/B, the way to the ticked one
    assert '> BB</label>' in html                                  # no label: the last segment
    assert pages._menu_input({**x, "tree": False}, [], "f").count("hmc-tree") == 0
    # a path whose folder is no choice hangs from the nearest one that is
    gap = pages._menu_input({**x, "choices": ["A", "A/B/C/f.pdf"]}, [], "f")
    assert gap.count('class="hmc-tree__twist"') == 1 and gap.index('value="A/B/C/f.pdf"') > gap.index("<ul>", gap.index('value="A"'))


def test_scoped_ids_keep_an_inline_field_on_its_form():
    from app import pages
    html = pages.scope_ids('<input form="r0-a" name="t"><form id="r0-a"></form>', "demo-menu")
    assert 'form="demo-menu-r0-a"' in html and 'id="demo-menu-r0-a"' in html


def test_a_facts_node_draws_its_lists_2_10():
    """contract 2.10: a facts node's children sit in its card under a rule and their title; their
    filters open the facts node's page; a child's id finds its parent."""
    from app import pages
    child = {"id": "m/p", "title": {"en": "Proposed layout"}, "kind": "resource", "list": "l",
             "filters": [{"id": "open", "label": {"en": "Open"}}, {"id": "all", "label": {"en": "All"}}]}
    node = {"id": "m", "title": {"en": "Migration"}, "kind": "facts", "read": "r",
            "fields": [{"key": "state", "label": {"en": "State"}}], "children": [child]}
    row = {"app": "demo", "base_path": "/demo"}
    html = pages.app_menu_node(None, row, node, {"values": {"state": "ready"}}, embedded=True,
                               kids=[(child, {"items": [{"id": "a", "title": "Auto", "facts": {}}]}, "")])
    assert html.index("ready") < html.index('<hr class="hmc-rule">') < html.index(">Proposed layout<") < html.index("Auto")
    assert "/menu/m?filter=all" in html and "/menu/m/p?filter" not in html
    assert appmenu.parent("demo", {"children": [node]}, "m/p") is node
    assert appmenu.parent("demo", {"children": [node]}, "m") is None


def test_a_slow_apps_own_status_is_filled_in_after_the_page(monkeypatch):
    # hmfoto takes 1.7 s to say how it is (HMC#735)
    monkeypatch.setattr(web, "PATIENCE", 0.05)
    nodes = [{"id": "hmx/ok", "title": {"en": "Items"}}, {"id": "hmx/disk", "title": {"en": "Disk"}}]

    def ask(node):
        if node["id"] == "hmx/disk":
            time.sleep(0.4)
        return "<p>12</p>"
    get = web._patient("hmx", nodes, ask)
    began = time.monotonic()
    assert get(nodes[0]) == "<p>12</p>"
    late = get(nodes[1])
    assert time.monotonic() - began < 0.3
    assert 'data-panel-src="/_hmc/registry/hmx/menu/hmx/disk?fragment=1"' in late and "Disk" in late


def test_status_facts_leave_out_the_version_hmc_shows():
    f = [{"key": k, "label": k} for k in ("version", "queue")]
    got = appmenu.own_facts([{"id": "status", "kind": "facts", "place": "status", "fields": f},
                             {"id": "engine", "kind": "facts", "fields": f}])
    assert [[x["key"] for x in n["fields"]] for n in got] == [["queue"], ["version", "queue"]]


def test_an_apps_form_draws_as_hmcs_own():
    """A yes/no is a switch, and a button that would repeat the page's title says Save, or Upload with
    a file; a confirmed form keeps its name (#732)."""
    from app import pages
    row = {"app": "demo", "base_path": "/demo"}
    draw = lambda **kw: pages.app_menu_node(None, row, {"id": "n", "title": {"en": "Mail"}, "kind": "form",
                                            "submit": {"method": "POST", "path": "m"}, **kw}, None, embedded=True)
    html = draw(form=[{"key": "accept", "type": "bool", "label": "Accept mail"}])
    assert 'type="checkbox" role="switch" name="accept"' in html and ">Save</button>" in html
    assert ">Upload</button>" in draw(form=[{"key": "file", "type": "file", "label": "Archive"}])
    assert ">Mail</button>" in draw(form=[], confirm={"word": "mail"})
