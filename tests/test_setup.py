"""A CLI-only product's settings form (S7a D5a, app/setup.py): the entry's `setup`, the form
read through the agent's `run`, a save and a pairing posted back, refusals shown as they are,
and the API key never shown."""
import json

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import agent, catalogue, setup
from conftest import ADMIN
from test_catalogue_install import house  # noqa: F401  (the fixture)

FORM = {"fields": [
    {"name": "devices", "kind": "list", "label": "Paired TVs", "remove": "remove",
     "items": [{"id": "scr1", "label": "Living room"}], "empty": "None."},
    {"name": "pair", "kind": "action", "label": "Pair a TV", "input": "TV code", "button": "Pair",
     "pattern": "[0-9 ]{12,15}"},
    {"name": "skip_categories", "kind": "choices", "label": "Skip",
     "options": [["sponsor", "Sponsor"], ["intro", "Intro"]], "value": ["sponsor"]},
    {"name": "mute_ads", "kind": "toggle", "label": "Mute ads", "value": True},
    {"name": "channel_whitelist", "kind": "lines", "label": "Never skip", "value": ["UCx"]},
    {"name": "apikey", "kind": "secret", "label": "YouTube API key", "set": True},
]}


class Box:
    """The agent as the page sees it: tvblock deployed and stopped, the script answering."""
    def __init__(self):
        self.calls, self.answers = [], {}

    def __call__(self, who, verb, app=None, **kw):
        self.calls.append((verb, app, kw))
        if verb == "status":
            return {"app": app, "owner": "hmc", "image": "x", "rootful": False, "unit": "failed"}
        if verb == "logs":
            return {"lines": []}
        if verb == "restart":
            return {"restarted": True}
        if verb == "run":
            req = json.loads(kw["stdin"])
            out = self.answers.get(req["op"], {"ok": True, "message": "Saved.", "restart": True})
            if req["op"] == "read":
                out = self.answers.get("read", FORM)
            return {"exit": 0, "stdout": json.dumps(out) if isinstance(out, dict) else out,
                    "stderr": "Traceback\nValueError: boom"}
        raise agent.Error(f"unexpected {verb}")

    def sent(self, op):
        return [json.loads(kw["stdin"]) for v, _, kw in self.calls
                if v == "run" and json.loads(kw["stdin"])["op"] == op]


@pytest.fixture
def box(house, monkeypatch):
    catalogue.install_entry("tvblock", ADMIN)
    b = Box()
    monkeypatch.setattr(agent, "call", b)
    monkeypatch.setattr(agent, "read", b)
    return b, house["client"]


def test_the_entry_runs_its_script_by_text():
    a = setup.entry("tvblock")
    argv = catalogue.setup_argv(a)
    assert argv[:2] == ["python3", "-c"] and "def pair(" in argv[2]
    assert setup.entry("grafana") is None


@pytest.mark.parametrize("st, why", [
    ({"script": "nope.setup.py", "run": ["python3", "-c", "{script}"]}, "missing"),
    ({"script": "../x.setup.py", "run": ["python3", "-c", "{script}"]}, "<name>.setup.py"),
    ({"script": "tvblock.setup.py", "run": ["python3", "x"]}, "{script} once"),
    ({"script": "tvblock.setup.py", "run": ["{script}", "x"]}, "{script} once"),
    ({"script": "tvblock.setup.py"}, "exactly run and script"),
])
def test_entry_refuses_a_bad_setup(st, why):
    assert any(why in x for x in catalogue._setup_errors("$.apps[0]", {"setup": st}))


def test_the_page_shows_the_form_from_the_script_and_never_the_key(box):
    b, c = box
    # asked when its row is opened (HMC#735): the app's page waits for no script
    page = c.get("/_hmc/ops/tvblock").text
    assert 'href="/_hmc/ops/tvblock/setup">Settings' in page and "Living room" not in page and not [x for x in b.calls if x[0] == "run"]
    page = c.get("/_hmc/ops/tvblock/setup?fragment=1").text
    assert "<html" not in page and "Living room" in page and 'value="scr1"' in page
    assert 'name="skip_categories" value="sponsor" checked' in page
    assert 'name="skip_categories" value="intro">' in page
    assert ">UCx</textarea>" in page and "leave empty to keep" in page
    assert "<html" in c.get("/_hmc/ops/tvblock/setup").text      # no script: a page of its own
    # the run carries the script's text and only the read request
    v, app, kw = next(x for x in b.calls if x[0] == "run")
    assert app == "tvblock" and "def pair(" in kw["argv"][2] and json.loads(kw["stdin"]) == {"op": "read"}


def test_save_sends_every_declared_field_and_restarts(box):
    b, c = box
    r = c.post("/_hmc/ops/tvblock/setup", data={"op": "save", "skip_categories": ["intro", "bogus"],
                                                "channel_whitelist": "UCa\n\n UCb ", "apikey": "",
                                                "made_up": "x"})
    assert r.status_code == 200 and "Saved." in r.text
    assert b.sent("save")[-1]["values"] == {"skip_categories": ["intro"], "mute_ads": False,
                                            "channel_whitelist": ["UCa", "UCb"], "apikey": ""}
    assert ("restart", "tvblock", {}) in b.calls


def test_pair_and_remove_send_the_fields_op(box):
    b, c = box
    b.answers["pair"] = {"ok": True, "message": "Paired Kitchen TV.", "restart": True}
    r = c.post("/_hmc/ops/tvblock/setup", data={"op": "pair", "value": "1234 5678 9012"})
    assert "Paired Kitchen TV." in r.text and b.sent("pair") == [{"op": "pair", "value": "1234 5678 9012"}]
    c.post("/_hmc/ops/tvblock/setup", data={"op": "remove", "id": "scr1"})
    assert b.sent("remove") == [{"op": "remove", "id": "scr1"}]


def test_a_refusal_is_shown_and_nothing_restarts(box):
    b, c = box
    b.answers["pair"] = {"error": "The TV code is 12 digits."}
    r = c.post("/_hmc/ops/tvblock/setup", data={"op": "pair", "value": "1"})
    assert r.status_code == 400 and "The TV code is 12 digits." in r.text
    assert not any(v == "restart" for v, _, _ in b.calls)
    assert c.post("/_hmc/ops/tvblock/setup", data={"op": "Bad Op"}).status_code == 400


def test_a_script_that_does_not_answer_says_why(box):
    b, c = box
    b.answers["read"] = "not json"
    page = c.get("/_hmc/ops/tvblock/setup").text
    assert "The settings script did not answer: ValueError: boom" in page
    b.answers["read"] = {"fields": [{"name": "x", "kind": "html", "label": "X"}]}
    assert "a form this HMC cannot show" in c.get("/_hmc/ops/tvblock/setup").text
    assert c.get("/_hmc/ops/hmdemo/setup").status_code == 404


def test_the_tvblock_entry_offers_no_setup_to_other_apps(box):
    _, c = box
    r = c.post("/_hmc/ops/hmdemo/setup", data={"op": "save"})
    assert r.status_code in (400, 404)
