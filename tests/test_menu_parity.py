"""Settings and System pages render their descriptors in order and in the right groups."""
import re
from contextlib import closing

import pytest

from app import db, menu, menuweb
from conftest import section


def _tree(section):
    with closing(db.connect()) as con:
        return menu.page_nodes(con, section)


def _nodes(page, section):
    return re.findall(rf'data-node="({section}/[^"/]+)"', page)


@pytest.mark.parametrize("name,path", [("settings", "/_hmc/settings"), ("system", "/_hmc/system")])
def test_every_node_of_the_tree_is_on_a_page_and_back(admin, name, path):
    ids = [n["id"] for n in _tree(name)]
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
    for n in _tree(section):
        cap = (n.get("section") or {}).get("en")          # Settings is short enough to have none
        if cap and (not captions or captions[-1] != cap):
            captions.append(cap)
    page = admin.get(path).text
    assert re.findall(r'<h2 class="hmc-group">([^<]+)</h2>', page) == captions


def test_settings_and_system_folds_link_to_their_pages(admin):
    links = {n["id"]: n["href"] for n in _tree("system") + _tree("settings") if n["kind"] == "link"}
    assert links["system/tokens"] == "/_hmc/system/tokens"
    assert links["settings/alarms"] == "/_hmc/settings/alarms"
    page = admin.get("/_hmc/system").text
    assert 'id="menu-system-tokens"' in page and 'data-node="system/diag"' in page


def test_tagged_names_the_first_fold_once():
    html = '<details class="foldsec"><summary>A</summary></details>'
    once = menuweb.tagged(html, "system/x")
    assert once.startswith('<details class="foldsec" data-node="system/x" id="menu-system-x">')
    assert menuweb.tagged(once, "system/y") == once
