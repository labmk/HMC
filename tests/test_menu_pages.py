"""HMC#613: a menu node is a page (hmkit blocks/settings.md): Settings and System are lists of rows,
each node a page at a path built from its id, with Back to its parent; a POST answers on the node's
page, refused as that page with the error, saved as a redirect to it with the flash."""
import inspect
import re
import time

import pytest

from app import db, menu, menuweb
from conftest import section


def _nodes(name):
    con = db.connect()
    try:
        return menu.page_nodes(con, name)
    finally:
        con.close()


def _pages(admin, name):
    """(id, response) of every node of a section, not following a redirect."""
    return [(n["id"], admin.get(f"/_hmc/{n['id']}", follow_redirects=False)) for n in _nodes(name)
            if n["id"] not in ("system/web-access", "system/radio")]       # pages with a route of their own


@pytest.mark.parametrize("name", ["settings", "system"])
def test_every_node_is_a_page_with_back_or_a_row_to_its_page(admin, name):
    got = _pages(admin, name)
    assert len(got) >= 5
    for ident, r in got:
        if r.status_code == 303:                       # a node that is only a link goes to its page
            assert r.headers["location"].startswith("/_hmc/") and ident in {
                "settings/routing", "system/files", "system/audit", "system/diag"}, ident
            continue
        assert r.status_code == 200, ident
        back = re.search(r'<p class="hmc-back"><a href="([^"]+)">', r.text)
        assert back and back[1].startswith(f"/_hmc/{name}"), ident
        assert "<h1>" in r.text and "drill" not in r.text and ("data-panel-src" in r.text) == (ident == "system/offsite"), ident


def test_the_section_is_rows_grouped_by_caption_each_a_link_to_its_page(admin):
    page = admin.get("/_hmc/system").text
    main = page[page.index("<main"):]
    assert "<details" not in main
    rows = re.findall(r'<a class="foldsec foldlink" data-node="([^"]+)"[^>]*href="([^"]+)"', main)
    assert rows and all(h == f"/_hmc/{i}" or i in ("system/files", "system/audit", "system/diag") for i, h in rows)
    assert re.findall(r'<h2 class="hmc-group">([^<]+)</h2>', main) == ["Keep it running", "Access",
                                                                           "Devices and files", "Records", "Advanced"]
    # each row keeps its answer
    assert re.search(r'data-node="system/recovery"[^>]*>Passphrases and recovery<span class="fold-sub">', main)


def test_every_node_is_a_row_of_system_or_answers_with_the_page_that_holds_it(admin):
    # one list, no page between (HMC#728): each is a row of System and goes back to it
    rows = admin.get("/_hmc/system").text
    for ident in ("system/host", "system/modules", "system/operations", "system/loadtests"):
        assert f'<a class="foldsec foldlink" data-node="{ident}"' in rows and f'href="/_hmc/{ident}"' in rows, ident
        sub = admin.get(f"/_hmc/{ident}")
        assert sub.status_code == 200 and '<p class="hmc-back"><a href="/_hmc/system">' in sub.text, ident
    # a node that shares a page answers with that page, and has no row
    for ident, title in (("updates", "Version and updates"), ("updates-auto", "Version and updates"),
                         ("policy-passphrase", "Passphrases and recovery"), ("certificate", "Web Tunnels"),
                         ("declarations", "Defaults and declarations"), ("tv-package", "TVs and radio"), ("radio", "TVs and radio")):
        r = admin.get(f"/_hmc/system/{ident}")
        assert r.status_code == 200 and f"<h1>{title}</h1>" in r.text, ident
        assert f'data-node="system/{ident}"' not in rows, ident
    for kind in ("loadrun", "inflow"):
        assert "<h1>Load tests</h1>" in admin.get(f"/_hmc/admin/tasks/{kind}").text


def test_a_model_is_a_page_below_models(admin):
    page = admin.get("/_hmc/settings/models").text
    link = re.search(r'<a href="(/_hmc/settings/models/mc-[^"]+)">', page)
    assert link and "hmc-drill-only" not in page and 'data-page=' not in page
    r = admin.get(link[1])
    assert r.status_code == 200 and '<p class="hmc-back"><a href="/_hmc/settings/models">' in r.text
    assert admin.get("/_hmc/settings/models/mc-nothing").status_code == 404
    assert admin.get("/_hmc/settings/nothing").status_code == 404


def test_a_refused_post_is_the_nodes_page_with_the_error_and_what_was_typed(admin):
    data = {"attention.key_hours": "6", "attention.hour_max": "10", "quiet_start": "22:00", "quiet_end": "22:00"}
    r = admin.post("/_hmc/admin/alarms", data=data, follow_redirects=False)
    assert r.status_code == 400
    assert "<h1>Notifications</h1>" in r.text and 'role="alert"' in r.text
    assert 'name="quiet_start"' in r.text and 'value="22:00"' in r.text
    assert '<p class="hmc-back"><a href="/_hmc/settings">' in r.text
    # and the same on System, a node nested in another's fold
    r = admin.post("/_hmc/system/space/settings", data={"space.warn_pct": "x"}, follow_redirects=False)
    assert r.status_code == 400 and "<h1>Space</h1>" in r.text and 'role="alert"' in r.text


def test_a_saved_post_redirects_to_the_nodes_page_with_the_flash(admin):
    data = {"attention.key_hours": "6", "attention.hour_max": "10", "quiet_start": "22:00", "quiet_end": "07:00"}
    r = admin.post("/_hmc/admin/alarms", data=data, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/_hmc/settings/alarms?")
    page = admin.get(r.headers["location"])
    assert "<h1>Notifications</h1>" in page.text and 'class="hmc-flash"' in page.text
    assert 'class="hmc-flash"' not in admin.get(r.headers["location"]).text           # read once


def test_search_and_links_name_node_paths_not_anchors(admin):
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "app"
    hits = [str(p) for p in root.rglob("*.py") if re.search(r"/_hmc/(settings|system)#", p.read_text())]
    assert hits == []
    assert menuweb.path("settings/models") == "/_hmc/settings/models"
    assert all(n["href"] == f"/_hmc/{n['id']}" for n in _nodes("system") if n["kind"] == "link" and n["href"].startswith("/_hmc/system/"))


# --- HMC#734: only the page that is shown is built -----------------------------------------------

@pytest.fixture
def sections(admin, monkeypatch):
    """Per section page: its nodes, its registry, which pages the last answers drew, and from the
    list (inside its request, whose thread owns the database connection) each page beside its row."""
    got, answer, draw = {"drew": [], "both": {}}, menuweb.answer, menuweb._draw

    def spy(section, user, nodes, web, node=None, *a, **k):
        got[section] = (nodes, web)
        if node is None:
            got["both"] = {i: (s.draw(), s.row()) for i, s in web.items() if isinstance(s, menuweb.Section)}
        a = (node, *a)
        return answer(section, user, nodes, web, *a, **k)
    monkeypatch.setattr(menuweb, "answer", spy)
    monkeypatch.setattr(menuweb, "_draw", lambda ident, s: got["drew"].append(ident) or draw(ident, s))
    return got


@pytest.mark.parametrize("name", ["settings", "system"])
def test_system_node_builds_only_itself(admin, sections, name):
    admin.get(f"/_hmc/{name}")
    nodes, web = sections[name]
    for n in nodes:
        if not isinstance(web.get(n["id"]), (menuweb.Section, menuweb.Inside)):
            continue
        sections["drew"].clear()
        assert admin.get(f"/_hmc/{n['id']}").status_code == 200, n["id"]
        assert sections["drew"] == [menuweb.home(n["id"], web)], n["id"]


def test_the_system_list_asks_no_other_service(admin, monkeypatch):
    from app import attention, config, offsite, services
    con = db.connect()
    con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('modules', 'backup,monitoring,updates')")
    con.commit()
    con.close()

    def never(*a, **k):
        raise AssertionError("the list called another service")
    monkeypatch.setattr(services, "system_report", never)
    monkeypatch.setattr(offsite, "report", never)
    monkeypatch.setattr("app.agent.read", never)
    monkeypatch.setitem(attention.UPDATES, "hmc", ["v9991"])
    now = time.time()
    known = {"at": now, "system": {"mode": "enroll", "owned": [1, 2], "foreign": [], "volumes": []},
             "offsite": {"mode": "off", "why": "x"}}
    monkeypatch.setattr(offsite, "KNOWN", known)
    row = lambda ident: re.search(rf'data-node="{ident}"[^>]*>(.*?)</a>', admin.get("/_hmc/system").text)[1]
    assert "2 owned" in row("system/offsite") and "as of" not in row("system/offsite")
    assert f"{config.VERSION}, 1 newer" in row("system/version")
    known["at"] = now - 3 * offsite.WATCH_EVERY          # the background look has stopped: the row says how old it is
    assert "2 owned, as of 20" in row("system/offsite")


@pytest.mark.parametrize("name", ["settings", "system"])
def test_a_row_says_what_its_page_says(admin, sections, name):
    admin.get(f"/_hmc/{name}")
    nodes, web = sections[name]
    for ident, s in web.items():
        if isinstance(s, menuweb.Section) and s.state and ident not in ("system/version", "system/offsite", "system/host"):
            titles = [menuweb.units(nodes, {ident: h})[0][ident] for h in sections["both"][ident]]
            assert titles[0].summary == titles[1].summary, ident
            assert titles[0].title == titles[1].title, ident


@pytest.mark.parametrize("name", ["settings", "system"])
def test_every_form_answers_with_the_page_that_draws_it(admin, sections, name):
    admin.get(f"/_hmc/{name}")
    nodes, web = sections[name]
    seen = 0
    for ident, (html, _) in sections["both"].items():
        for action in {a for a in menuweb._actions(menuweb.Unit(ident, "", body=html)) if a.startswith("/_hmc/")}:
            assert ident in menuweb.homes(action.partition("?")[0], web), (ident, action)
            seen += 1
    assert seen >= 6


@pytest.mark.parametrize("name", ["settings", "system"])
def test_no_post_route_draws_every_section(admin, sections, name):
    """A route that answers with Settings or System is named in menuweb.POSTS, or is a node's own path."""
    from app import web as site
    admin.get(f"/_hmc/{name}")
    _, web = sections[name]
    posts = [r.path for r in site.app.routes if "POST" in (getattr(r, "methods", None) or ())
             and f"_{name}_page(" in inspect.getsource(r.endpoint)]
    assert len(posts) >= 10
    for path in posts:
        assert len(menuweb.homes(re.sub(r"\{[^}]*\}", "x", path), web)) <= 2, path
