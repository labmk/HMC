"""One menu tree (HMC#616): the web Settings and System pages are drawn from the hm-menu/1 tree the
native clients read, so the two name the same nodes in the same order and groups."""
import re

import pytest

from app import menuweb
from conftest import section


def _tree(admin, section):
    menu = admin.get("/_hmc/api/menu").json()
    return next(s for s in menu["sections"] if s["id"] == section)["children"]


def _nodes(page, section):
    return re.findall(rf'data-node="({section}/[^"/]+)"', page)


@pytest.mark.parametrize("name,path", [("settings", "/_hmc/settings"), ("system", "/_hmc/system")])
def test_every_node_of_the_tree_is_on_a_page_and_back(admin, name, path):
    ids = [n["id"] for n in _tree(admin, name)]
    rows = re.findall(rf'<a class="foldsec foldlink" data-node="({name}/[^"]+)"', admin.get(path).text)
    assert ids and len(rows) == len(set(rows)), rows
    # a node drawn inside another's fold is a row on that node's page, so the pages together name each
    on_pages = set(_nodes(section(admin, name), name))
    missing = [i for i in ids if i not in on_pages and menuweb.WITHIN.get(i) not in on_pages]
    assert not missing
    assert on_pages <= set(ids), on_pages - set(ids)
    # the section page keeps the tree's order
    assert rows == [i for i in ids if i in rows]


@pytest.mark.parametrize("section,path", [("settings", "/_hmc/settings"), ("system", "/_hmc/system")])
def test_the_page_groups_are_the_trees_captions(admin, section, path):
    captions = []
    for n in _tree(admin, section):
        cap = (n.get("section") or {}).get("en")          # Settings is short enough to have none
        if cap and (not captions or captions[-1] != cap):
            captions.append(cap)
    page = admin.get(path).text
    assert re.findall(r'<h2 class="hmc-group">([^<]+)</h2>', page) == captions


def test_a_web_only_fold_is_a_link_a_native_client_opens(admin):
    links = {n["id"]: n["href"] for n in _tree(admin, "system") + _tree(admin, "settings") if n["kind"] == "link"}
    assert links["system/tokens"] == "/_hmc/system/tokens"
    assert links["settings/alarms"] == "/_hmc/settings/alarms"
    page = admin.get("/_hmc/system").text
    assert 'id="menu-system-tokens"' in page and 'data-node="system/diag"' in page


def test_tagged_names_the_first_fold_once():
    html = '<details class="foldsec"><summary>A</summary></details>'
    once = menuweb.tagged(html, "system/x")
    assert once.startswith('<details class="foldsec" data-node="system/x" id="menu-system-x">')
    assert menuweb.tagged(once, "system/y") == once
