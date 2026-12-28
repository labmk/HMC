"""Administrative search is separate from content search and follows page auth."""
from app import static


def test_admin_search_is_the_top_of_the_settings_panel_and_content_search_in_header(admin):
    page = admin.get('/_hmc/settings').text
    assert page.index('class="hmc-attn') < page.index('hmc-nav"') < page.index('data-settings-search')
    # the search is the top of the cog's panel, the four views below it
    panel = page[page.index('class="hmc-menu__list hmc-menu__list--settings"'):]
    assert panel.index('<input id="settings-search-query" type="search"') < panel.index('<nav class="hmc-menu__views"')
    assert 'data-settings-search hidden' in panel     # shown by script; the links work without it
    assert 'role="menu"' not in panel[:panel.index('</details>')]
    assert '<dialog' not in page and 'aria-haspopup' not in page[page.index('hmc-nav'):page.index('hmc-bar__tools')]
    assert 'class="hmc-search-link" href="/_hmc/search" aria-label="Search every app"' in page
    assert static.url('settings-search.js') in page
    assert static.url('settings-search.js') in static.shell()


def test_public_page_has_no_admin_search(client):
    page = client.get('/_hmc/login').text
    assert 'data-settings-search' not in page
    assert static.url('settings-search.js') not in page


def test_regular_user_keeps_content_search_only():
    from app import pages
    user = {'handle': 'reader', 'display': 'Reader', 'is_admin': 0}
    page = pages.layout('Home', '', user=user)
    assert 'data-settings-search' not in page
    assert 'aria-label="Search every app"' in page
    assert static.url('settings-search.js') not in page


def test_scoped_page_preserves_search_accessibility_references():
    from app import pages
    user = {'handle': 'admin', 'display': 'Admin', 'is_admin': 1}
    scoped = pages.scope_ids(pages.layout('App', '', user=user), 'demo-config')
    assert 'id="demo-config-settings-search-query"' in scoped
    assert 'for="demo-config-settings-search-query"' in scoped
