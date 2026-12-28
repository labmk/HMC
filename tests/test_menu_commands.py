"""No page holds only a button (hmkit blocks/settings.md): an action with no input is a `command`
on the facts or resource it acts on, so no node is a `form` with an empty `form` list. Walks the
whole admin menu, and a routing rule's page, which is loaded when it opens."""
from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from test_apps_control import full, manifest, prom, stoppable  # noqa: F401  (fixtures)
from test_menu import API, nodes
from test_menu_routing import _art, NEW
from test_person_api import H, _bearer
from test_routing import api, issue  # noqa: F401  (fixtures)
from test_secrets_ui import host  # noqa: F401  (fixture)


def _empty_forms(children):
    return [n["id"] for n in nodes(children) if n["kind"] == "form" and not n.get("form")]


def test_no_menu_node_is_a_form_with_no_fields(api):
    c = api
    _art()
    tok = _bearer(c)
    doc = c.get(API + "menu", headers=H(tok)).json()
    assert _empty_forms(doc["sections"]) == []
    c.post(API + "routing/rulesets", headers=H(tok), json=NEW)
    assert _empty_forms(c.get(API + "menu/routing", headers=H(tok)).json()["children"]) == []
    page = c.get(API + "menu/routing/rules/art", headers=H(tok)).json()["children"]
    assert _empty_forms(page) == []
    assert [x["id"] for x in page[0]["commands"]] == ["measure", "stop"]
    host = next(n for n in nodes(doc["sections"]) if n["id"] == "system/host/state")
    assert {"reboot", "shutdown", "restart-hmc", "cancel"} <= {x["id"] for x in host["commands"]}


def test_the_drive_actions_are_commands_on_the_targets():
    from app import menu
    targets = next(n for n in menu._offsite() if n["id"] == "system/offsite/targets")
    cmds = {x["id"]: x for x in targets["commands"]}
    assert cmds["gdrive-client-remove"]["confirm"]["word"] == "delete"
    assert {"gdrive", "gdrive-cancel"} <= set(cmds)                  # Drive is not connected here
    assert _empty_forms(menu._offsite()) == []


def test_an_apps_page_has_no_form_with_no_fields(stoppable):
    c = stoppable.client
    tok = _bearer(c)
    for app in ("hmdemo", "hmc"):
        page = c.get(API + f"menu/apps/{app}", headers=H(tok)).json()["children"]
        assert _empty_forms(page) == [], app
    # an HM app's Backup nodes too
    from app import menu
    n = lambda leaf, title, kind, **k: {"id": leaf, "title": title, "kind": kind, **k}
    assert _empty_forms(menu._backup(n)) == []
    assert menu._backup(n)[-1]["commands"][0]["id"] == "run"
