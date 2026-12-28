"""A catalogue app's Settings in the native menu (HMC#301, contract 1.36): the setup script's
form as nodes (`set`, `lines`, `bool`, `secret`, a resource, an action form) that validate with
hmkit's checker, and the JSON submits that send the script the very request the web Settings
form sends, refuse a wrong shape with 400 and write nothing."""
import json

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import setup
from test_menu import API, member, nodes
from test_person_api import H, _bearer
from test_catalogue_install import house  # noqa: F401  (the fixture)
from test_setup import box  # noqa: F401  (tvblock deployed, the script answering)

import hmcontract

BASE = "apps/catalogue/tvblock/app/settings"


def tok_of(c):
    tok = _bearer(c)
    c.cookies.clear()
    return tok


def children(c, tok):
    r = c.get(API + "menu/apps/tvblock/settings", headers=H(tok))
    assert r.status_code == 200, r.text
    return r.json()


def test_the_app_group_declares_settings_and_it_validates(box):
    b, c = box
    tok = tok_of(c)
    app = c.get(API + "menu/apps/tvblock", headers=H(tok)).json()
    assert hmcontract.menu_children_errors(app, "apps/catalogue/tvblock") == []
    node = next(n for n in app["children"] if n["id"] == BASE)   # the app's own card, top level (2.9)
    assert node["kind"] == "group" and node["load"] == "menu/apps/{app}/settings"
    # the menu names the group only: the script is asked when it opens, not for the menu
    assert not any(v == "run" for v, _, _ in b.calls)

    body = children(c, tok)
    assert hmcontract.menu_children_errors(body, BASE) == []
    by = {n["id"][len(BASE) + 1:]: n for n in body["children"]}
    assert list(by) == ["devices", "pair", "options"]
    assert by["devices"]["kind"] == "resource" and by["devices"]["list"] == "ops/apps/{app}/setup/devices"
    assert by["devices"]["actions"][0]["path"] == "ops/apps/{app}/setup/devices/{id}"
    assert by["pair"]["kind"] == "form" and by["pair"]["form"] == [
        {"key": "value", "type": "string", "label": "TV code"}]
    form = {x["key"]: x for x in by["options"]["form"]}
    assert form["skip_categories"] == {
        "key": "skip_categories", "type": "set", "label": "Skip", "choices": ["sponsor", "intro"],
        "choices_labels": {"sponsor": "Sponsor", "intro": "Intro"}, "default": ["sponsor"]}
    assert form["mute_ads"]["type"] == "bool" and form["mute_ads"]["default"] is True
    assert form["channel_whitelist"]["type"] == "lines" and form["channel_whitelist"]["default"] == ["UCx"]
    assert form["channel_whitelist"]["max"] == setup.LINES_MAX
    assert form["apikey"]["type"] == "secret" and "default" not in form["apikey"]
    assert "leave empty" in form["apikey"]["help"].lower()
    assert by["options"]["submit"] == {"method": "POST", "path": "ops/apps/{app}/setup"}

    # the list answers as a resource, and every route the nodes name is admin only
    items = c.get(API + "ops/apps/tvblock/setup/devices", headers=H(tok)).json()["items"]
    assert items == [{"id": "scr1", "title": "Living room", "facts": {}}]
    itok = member(c, tok)
    assert c.get(API + "menu/apps/tvblock/settings", headers=H(itok)).status_code == 404
    assert c.get(API + "ops/apps/tvblock/setup/devices", headers=H(itok)).status_code == 404
    assert c.post(API + "ops/apps/tvblock/setup", headers=H(itok), json={"mute_ads": False}).status_code == 404
    assert c.get(API + "menu/apps/tvblock/settings").status_code == 401


def test_an_app_without_a_setup_has_no_settings_node(box):
    _, c = box
    tok = tok_of(c)
    assert c.get(API + "menu/apps/hmdemo/settings", headers=H(tok)).status_code == 404
    assert c.post(API + "ops/apps/hmdemo/setup", headers=H(tok), json={"mute_ads": True}).status_code == 404


def test_a_failing_script_fails_the_node_not_the_menu(box):
    b, c = box
    tok = tok_of(c)
    b.answers["read"] = "not json"
    r = c.get(API + "menu/apps/tvblock/settings", headers=H(tok))
    assert r.status_code == 502 and "did not answer" in r.json()["error"]
    assert c.get(API + "menu", headers=H(tok)).status_code == 200
    assert c.get(API + "menu/apps/tvblock", headers=H(tok)).status_code == 200


def test_save_sends_what_the_web_form_sends(box):
    b, c = box
    tok = tok_of(c)
    r = c.post(API + "ops/apps/tvblock/setup", headers=H(tok), json={
        "skip_categories": ["sponsor", "intro"], "mute_ads": False, "channel_whitelist": [" UCa ", "UCb"],
        "apikey": ""})
    assert r.status_code == 200 and r.json() == {"ok": True, "message": "Saved."}
    assert b.sent("save")[-1] == {"op": "save", "values": {
        "skip_categories": ["sponsor", "intro"], "mute_ads": False, "channel_whitelist": ["UCa", "UCb"],
        "apikey": ""}}
    assert ("restart", "tvblock", {}) in b.calls
    # a field left out keeps what the script holds; a secret left out keeps the key
    b.calls.clear()
    assert c.post(API + "ops/apps/tvblock/setup", headers=H(tok), json={"mute_ads": False}).status_code == 200
    assert b.sent("save")[-1]["values"] == {"skip_categories": ["sponsor"], "mute_ads": False,
                                            "channel_whitelist": ["UCx"], "apikey": ""}


@pytest.mark.parametrize("body,why", [
    ({"skip_categories": ["bogus"]}, "choice this setting does not offer"),
    ({"skip_categories": ["intro", "sponsor"]}, "order offered"),
    ({"skip_categories": ["sponsor", "sponsor"]}, "order offered"),
    ({"skip_categories": "sponsor"}, "list of choices"),
    ({"mute_ads": "on"}, "true or false"),
    ({"channel_whitelist": ["UCa\nUCb"]}, "one line"),
    ({"channel_whitelist": ["UCa", ""]}, "non-empty"),
    ({"channel_whitelist": "UCa"}, "list of texts"),
    ({"channel_whitelist": [f"UC{i}" for i in range(setup.LINES_MAX + 1)]}, "at most"),
    ({"apikey": 5}, "a text"),
    ({"made_up": "x"}, "not a setting"),
    ({}, "expected"),
])
def test_a_wrong_save_is_400_and_writes_nothing(box, body, why):
    b, c = box
    tok = tok_of(c)
    r = c.post(API + "ops/apps/tvblock/setup", headers=H(tok), json=body)
    assert r.status_code == 400 and why in r.json()["error"], r.text
    assert b.sent("save") == [] and not any(v == "restart" for v, _, _ in b.calls)


def test_the_scripts_refusal_is_400(box):
    b, c = box
    tok = tok_of(c)
    b.answers["save"] = {"error": "The key is not accepted."}
    r = c.post(API + "ops/apps/tvblock/setup", headers=H(tok), json={"apikey": "k"})
    assert r.status_code == 400 and r.json() == {"error": "The key is not accepted."}
    assert not any(v == "restart" for v, _, _ in b.calls)


def test_pair_and_remove_send_the_fields_op(box):
    b, c = box
    tok = tok_of(c)
    b.answers["pair"] = {"ok": True, "message": "Paired Kitchen TV.", "restart": True}
    r = c.post(API + "ops/apps/tvblock/setup/pair", headers=H(tok), json={"value": "1234 5678 9012"})
    assert r.status_code == 200 and r.json()["message"] == "Paired Kitchen TV."
    assert b.sent("pair") == [{"op": "pair", "value": "1234 5678 9012"}]
    r = c.post(API + "ops/apps/tvblock/setup/devices/scr1", headers=H(tok), json={})
    assert r.status_code == 200 and b.sent("remove") == [{"op": "remove", "id": "scr1"}]
    # nothing the script did not offer: a list is not an action, an unknown item or field is 404
    assert c.post(API + "ops/apps/tvblock/setup/devices", headers=H(tok), json={"value": "x"}).status_code == 404
    assert c.post(API + "ops/apps/tvblock/setup/devices/nosuch", headers=H(tok), json={}).status_code == 404
    assert c.post(API + "ops/apps/tvblock/setup/nosuch", headers=H(tok), json={"value": "x"}).status_code == 404
    assert c.post(API + "ops/apps/tvblock/setup/pair", headers=H(tok), json={"value": ""}).status_code == 400
    assert len(b.sent("remove")) == 1 and len(b.sent("pair")) == 1


def test_every_node_validates_in_the_whole_menu(box):
    _, c = box
    tok = tok_of(c)
    doc = c.get(API + "menu", headers=H(tok)).json()
    assert hmcontract.menu_errors(doc) == []
    for n in nodes(children(c, tok)["children"]):
        for k in ("load", "list"):
            if isinstance(n.get(k), str):
                assert c.get(API + n[k].replace("{app}", "tvblock"), headers=H(tok)).status_code == 200, n[k]
