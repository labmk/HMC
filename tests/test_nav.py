"""HMC navigation: the two-row bar, bounded section depth, and working old URLs."""
import re
from html.parser import HTMLParser

from conftest import login, section

PAGES = ["/_hmc/", "/_hmc/people", "/_hmc/registry", "/_hmc/settings", "/_hmc/system",
         "/_hmc/attention", "/_hmc/account"]


class Folds(HTMLParser):
    """Counts the folds in <main> and the deepest fold-in-fold."""
    def __init__(self):
        super().__init__()
        self.stack, self.top, self.deepest, self.in_main = [], 0, 0, False

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.in_main = True
        if tag == "details" and self.in_main:
            fold = "foldsec" in (dict(attrs).get("class") or "")
            depth = sum(self.stack) + fold
            if fold and depth == 1:
                self.top += 1
            self.deepest = max(self.deepest, depth)
            self.stack.append(fold)

    def handle_endtag(self, tag):
        if tag == "details" and self.in_main and self.stack:
            self.stack.pop()
        if tag == "main":
            self.in_main = False


def test_the_settings_menu_holds_the_four_views(admin):
    """HMC#298: the views are a Settings menu on the bar's second row, beside Upload."""
    page = admin.get("/_hmc/people").text
    menu = page[page.index('<details class="hmc-menu hmc-nav"'):]
    menu = menu[:menu.index("</details>")]
    words = re.findall(r'<a href="[^"]+"[^>]*>([^<]+)</a>', menu[menu.index('<nav class="hmc-menu__views"'):])
    assert words == ["People", "Apps", "Settings", "System"]
    assert 'href="/_hmc/people" aria-current="page"' in menu and "data-current" in menu
    assert 'type="search"' in menu and menu.index('type="search"') < menu.index('<nav class="hmc-menu__views"')
    assert 'aria-label="Home"' in page


def test_the_header_reads_like_the_native_home(admin):
    page = admin.get("/_hmc/").text
    head = page[page.index('<header class="hmc-bar"'):page.index("</header>")]
    order = [head.index(x) for x in ('class="hmc-mark"', 'class="hmc-search-link"', 'class="wordmark"',
                                     'class="hmc-attn"', 'class="hmc-menu"', 'class="hmc-bar__tools"')]
    assert order == sorted(order)
    tools = head[head.index('class="hmc-bar__tools"'):]
    assert tools.index("hmc-nav") < tools.index('href="/_hmc/upload"')
    assert 'class="hmc-search"' not in page and 'class="btn btn-primary" href="/_hmc/upload"' not in page


def test_a_member_gets_upload_but_no_settings_menu(admin):
    admin.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    admin.post("/_hmc/logout")
    login(admin, "marta", "maple river onyx tulip")
    page = admin.get("/_hmc/").text
    head = page[page.index('<header class="hmc-bar"'):page.index("</header>")]
    assert 'href="/_hmc/upload"' in head and "hmc-nav" not in head and "/_hmc/people" not in head
    assert 'class="hmc-search-link"' in head


def test_every_page_has_at_most_ten_sections_three_levels_deep(admin):
    for path in PAGES:
        p = Folds()
        p.feed(admin.get(path).text)
        assert p.top <= 10, (path, p.top)
        assert p.deepest <= 3, (path, p.deepest)


def test_settings_and_system_split_the_old_page(admin):
    settings = admin.get("/_hmc/settings").text
    system = admin.get("/_hmc/system").text
    for word in ("Household", "AI tokens", "Models", "Notifications"):
        assert word in settings and word not in system, word
    for word in ("Version", "Host policy", "Passphrases and recovery", "Web Tunnels", "API tokens", 'href="/_hmc/audit">Audit'):
        assert word in system and word not in settings, word


def test_old_urls_go_to_their_new_home(admin):
    r = admin.get("/_hmc/admin/refs?msg=x", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/_hmc/settings?msg=x"
    # /_hmc/audit was a fold on System until HMC#76 made it the audit trail's own page again
    r = admin.get("/_hmc/audit", follow_redirects=False)
    assert r.status_code == 200 and "Download JSONL" in r.text


def _summaries(page: str) -> list[str]:
    import re
    return re.findall(r'<details class="foldsec"[^>]*><summary>([^<]+)', page)


def test_an_enrolled_app_is_one_page(admin):
    import json
    import time
    from app import db
    contract = {"contract": "1.1", "app": "appx", "name": "HMappx", "version": "0.1.0", "base_path": "/appx",
                "health": "healthz", "managed_by": "hmc", "anonymous": False,
                "admin": {"config": "api/admin/config"}}
    con = db.connect()
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES (?,?,?,?,?,?,?,?)", ("appx", "HMappx", "http://127.0.0.1:9/appx/", "/appx",
                                              json.dumps(contract), "enrolled", "{}", int(time.time())))
    con.commit()
    con.close()
    page = admin.get("/_hmc/registry/appx").text
    rows = re.findall(r'class="foldsec foldlink" id="part-(\w+)"', page)
    assert _summaries(page) == [] and rows[:2] == ["status", "deployment"] and rows[-1] == "settings", rows
    settings = section(admin, "settings")
    assert 'href="/_hmc/admin/apps/appx"' not in settings
    assert "Unenroll" not in page and "Enroll" not in page                  # an app leaves by Uninstall
    r = admin.get("/_hmc/ops/appx?m=started", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/_hmc/registry/appx/status?m=started"


def test_an_apps_configuration_goes_back_to_apps():
    """HMC#287: app configuration is reached from the app's page."""
    from app import pages
    row = {"app": "appx", "name": "HMappx", "label": "", "contract": "{}"}
    page = pages.central_app({"handle": "a", "display": "A", "is_admin": 1}, row, {"settings": []}, {}, {})
    assert '<p class="hmc-back"><a href="/_hmc/registry/appx">' in page


def test_menus_are_pages_not_sliding_folds(admin):
    """HMC#613: a menu is a list of rows, each a link to its node's page (hmkit blocks/settings.md,
    "A menu node is a page"); nothing slides, so no script and no stylesheet rule for it."""
    page = admin.get("/_hmc/settings").text
    assert "drill" not in page and "<details" not in page[page.index("<main"):]
    assert page.count('<a class="foldsec foldlink"') == 5
    ua = {"User-Agent": "Mozilla/5.0 (iPhone) AppleWebKit/605.1.15 HMobile/1.4.0"}
    assert "drill" not in admin.get("/_hmc/settings", headers=ua).text
    from pathlib import Path
    static = Path(__file__).resolve().parents[1] / "app/static"
    assert not (static / "drill.js").exists()
    assert ".drill" not in (static / "primitives.css").read_text() + (static / "hmc.css").read_text()


def test_an_apps_setting_groups_are_sections_not_folds():
    """HMC#314: an always-open fold only grouped; a group of rows is not a fold to open."""
    from app import pages
    row = {"app": "appx", "name": "HMappx"}
    schema = {"settings": [{"key": "k", "layer": "instance", "label": "K", "type": "string", "group": "Look"}]}
    page = pages.central_app({"handle": "a", "display": "A", "is_admin": 1}, row, schema, {"k": {"value": "v"}}, {})
    assert '<section class="subsec"><h2>Look</h2>' in page and "foldsec" not in page


def test_a_yes_no_is_a_switch(admin):
    """HMC#314: a yes/no setting draws as a switch; a pick from a list stays a box."""
    page = admin.get("/_hmc/people").text
    assert '<input type="checkbox" role="switch" name="is_admin"' in page


def test_the_document_scrolls_so_ios_leaves_the_bar_clear(admin):
    """iOS 26 dimmed the bar's first row while a fixed frame scrolled under it; two fixed strips
    did not stop it. The operator's phone picked layout D of 2.49.1's top bar test (2026-11-11):
    the page scrolls and the bar is sticky. The test page went with the fix."""
    import re
    from pathlib import Path
    css = (Path(__file__).resolve().parents[1] / "app/static/hmc.css").read_text()
    frame = re.search(r"\.app-frame\.hmc \{[^}]*\}", css).group(0)
    assert "position: static" in frame and "overflow: visible" in frame and "overflow-y" not in frame
    assert "hmc-statusbar" not in css
    page = admin.get("/_hmc/").text
    assert "hmc-statusbar" not in page and "edge-test" not in page
    assert admin.get("/_hmc/edge-test").status_code == 404
