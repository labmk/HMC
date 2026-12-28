"""Settings › Routing for native clients (HMC#336): the journey of docs/architecture.md as
hm-menu nodes. Every node validates with hmkit's checker; an admin reads every node and a member
gets 404 for each read and write; GET menu reads no rule; a rule's page offers what the web card
offers (Start copying only while the rule qualifies); each action round-trips through the path its
node declares; a refused or stale submit is 400 and writes nothing; the preview is bounded.
Synthetic apps from the vendored mock (test_routing's `api`); no live configuration."""
import json

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import db, jobs, menu, routing
from conftest import ADMIN
from test_menu import API, member, nodes, reads
from test_person_api import H, _bearer
from test_routing import api, issue, readiness  # noqa: F401  (fixtures)

import hmcontract


def _art():
    c = db.connect()
    c.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
              "SELECT 'art', 'Art', upstream, '/art', contract, state, gate, 0 FROM apps WHERE app='demo'")
    c.close()


def _snapshot():
    c = db.connect()
    try:
        return ([dict(r) for r in c.execute("SELECT * FROM rulesets ORDER BY id")],
                c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
                c.execute("SELECT COUNT(*) FROM audit WHERE action LIKE 'ruleset.%'").fetchone()[0])
    finally:
        c.close()


def _node(children, nid):
    return next(n for n in nodes(children) if n["id"] == nid)


def _rule(c, tok, rid="art"):
    body = c.get(API + f"menu/routing/rules/{rid}", headers=H(tok)).json()
    assert hmcontract.menu_children_errors(body, f"settings/routing/rules/{rid}") == []
    page = {n["id"].rsplit("/", 1)[1]: n for n in body["children"]}
    # an action is a command on the readiness facts (no page holds only a button); seen here as the
    # form node it was, keyed by its id, so a write is `_submit` of it
    for c_ in page["readiness"].get("commands", []):
        page[c_["id"]] = {"id": c_["id"], "title": c_["label"], "kind": "form", "form": c_["form"],
                          "submit": {"method": c_["method"], "path": c_["path"]}}
    return page


def _submit(c, tok, node, body=None):
    s = node["submit"]
    return c.request(s["method"], API + s["path"], headers=H(tok), json=body if body is not None else {})


def _measured(rid, precisions=(0.97, 0.96), preview=None):
    """A finished measurement of the rule's current revision, left Trying (no Start copying)."""
    c = db.connect()
    rs = routing.get_ruleset(c, rid)
    jid = jobs.enqueue(c, "measure", rid, ADMIN, {"revision": rs["revision"]})
    value = {**readiness(rid, 0.5, precisions=precisions), "revision": rs["revision"], "job_id": jid,
             "recall": 0.7, "would_copy": 12, "source_count": 103,
             "preview": preview if preview is not None else [{"uri": "hm://demo/photo/1", "label": "Plums"}],
             "basis": {rid: {"model": "siglip2-vit-b16", "method": "zero-shot", "scales": {}}}}
    c.execute("UPDATE jobs SET state='succeeded', result=? WHERE id=?", (json.dumps(value), jid))
    c.execute("UPDATE rulesets SET readiness=?, threshold=0.5 WHERE id=?", (json.dumps(value), rid))
    c.close()
    return jid


NEW = {"id": "art", "label": "Paintings", "source": "demo", "target": "art",
       "prompts": ["a painting", "a drawing"], "examples": ["hm://demo/photo/7"]}


def test_the_nodes_validate_load_lazily_and_members_get_404(api):
    c = api
    _art()
    tok = _bearer(c)
    doc = c.get(API + "menu", headers=H(tok)).json()
    assert hmcontract.menu_errors(doc) == []
    settings = next(s for s in doc["sections"] if s["id"] == "settings")
    node = _node(settings["children"], "settings/routing")
    assert node["load"] == "menu/routing" and "children" not in node            # read when it opens
    body = c.get(API + "menu/routing", headers=H(tok)).json()
    assert hmcontract.menu_children_errors(body, "settings/routing") == []
    create = _node(body["children"], "settings/routing/overview")["create"]
    assert [f["key"] for f in create["form"]] == ["id", "label", "source", "target", "hint", "prompts", "examples"]
    assert {f["key"]: f["type"] for f in create["form"]}["prompts"] == "lines"
    assert create["submit"] == {"method": "POST", "path": "routing/rulesets"}
    assert _submit(c, tok, create, NEW).status_code == 200
    body = c.get(API + "menu/routing", headers=H(tok)).json()
    assert hmcontract.menu_children_errors(body, "settings/routing") == []
    rule = _node(body["children"], "settings/routing/rules/art")
    assert rule["title"] == {"en": "Paintings"} and rule["load"] == "menu/routing/rules/art"
    _measured("art", preview=[{"uri": "hm://demo/photo/1", "label": "Secret plums"}])
    page = c.get(API + "menu/routing/rules/art", headers=H(tok)).json()
    # no instruction, example, item or score in any metadata a search could index
    text = json.dumps([doc, body, page])
    for word in ("a painting", "a drawing", "photo/7", "Secret plums", "photo/1", "0.5"):
        assert word not in text, word
    itok = member(c, tok)
    paths = [p for n in nodes(body["children"] + page["children"]) for p in reads(n)] + ["menu/routing"]
    assert "routing/rulesets/art/preview" in paths and "routing/rulesets" in paths
    for p in paths:
        assert c.get(API + p, headers=H(tok)).status_code == 200, p
        assert c.get(API + p, headers=H(itok)).status_code == 404, p
    assert [s["id"] for s in c.get(API + "menu", headers=H(itok)).json()["sections"]] == ["account"]
    before = _snapshot()
    writes = ([{"submit": {"method": c_["method"], "path": c_["path"]}} for n in nodes(page["children"])
               for c_ in n.get("commands", [])] + [{"submit": create["submit"]}])
    for n in writes:
        assert _submit(c, itok, n, {**NEW, "id": "bad"}).status_code == 404, n["submit"]
    assert _snapshot() == before


def test_reading_every_node_writes_nothing(api):
    """Cancel sends nothing: opening Routing, a rule and its preview, and closing them, leaves
    every rule, job and audit line as it was."""
    c = api
    _art()
    tok = _bearer(c)
    assert c.post(API + "routing/rulesets", headers=H(tok), json=NEW).status_code == 200
    _measured("art")
    before = _snapshot()
    for p in ("menu", "menu/routing", "menu/routing/rules/art", "routing/rulesets", "routing/rulesets/art",
              "routing/rulesets/art/preview"):
        assert c.get(API + p, headers=H(tok)).status_code == 200, p
    assert _snapshot() == before
    assert c.get(API + "menu/routing/rules/nope", headers=H(tok)).status_code == 404
    assert c.get(API + "routing/rulesets/nope", headers=H(tok)).status_code == 404


def test_create_round_trips_and_a_refusal_writes_nothing(api):
    c = api
    _art()
    tok = _bearer(c)
    r = c.post(API + "routing/rulesets", headers=H(tok), json=NEW)
    assert r.status_code == 200 and r.json()["values"]["state"] == "Trying"
    assert r.json()["values"]["readiness"] == "Not measured" and r.json()["values"]["route"] == "demo → art"
    cc = db.connect()
    rs = routing.get_ruleset(cc, "art")
    cc.close()
    assert rs["label"] == "Paintings" and rs["prompts"] == NEW["prompts"] and rs["examples"] == NEW["examples"]
    items = c.get(API + "routing/rulesets", headers=H(tok)).json()["items"]
    assert items == [{"id": "art", "title": "Paintings",
                      "facts": {"state": "Trying", "readiness": "Not measured", "route": "demo → art"}}]
    before = _snapshot()
    for bad in ({**NEW, "label": "Overwritten"},                       # an id in use: never overwritten
                {**NEW, "id": "food", "examples": ["not an address"]},
                {**NEW, "id": "food", "prompts": ["two\nlines"]},
                {**NEW, "id": "food", "prompts": "a painting"},
                {**NEW, "id": "food", "prompts": [], "examples": []},
                {**NEW, "id": "food", "source": "nope"},
                {**NEW, "id": "Food"}):
        r = c.post(API + "routing/rulesets", headers=H(tok), json=bad)
        assert r.status_code == 400 and r.json()["error"], bad
    assert _snapshot() == before


def test_measure_stop_and_start_round_trip_through_their_nodes(api):
    c = api
    _art()
    tok = _bearer(c)
    c.post(API + "routing/rulesets", headers=H(tok), json=NEW)
    page = _rule(c, tok)
    assert page["measure"]["title"] == {"en": "Measure"} and "start" not in page and "stop" in page
    old = page["measure"]
    r = _submit(c, tok, old)
    assert r.status_code == 200 and r.json()["values"]["measurement"].lower().startswith("waiting for its turn")
    page = _rule(c, tok)
    assert "measure" not in page and "start" not in page                    # a measurement is running
    before = _snapshot()
    r = _submit(c, tok, old)                                               # its revision is gone
    assert r.status_code == 400 and "changed" in r.json()["error"]
    assert _snapshot() == before
    cc = db.connect()
    cc.execute("UPDATE jobs SET state='failed', error='A measurement pool has missing or stale vectors.'")
    cc.close()
    page = _rule(c, tok)
    assert page["measure"]["title"] == {"en": "Retry"}
    facts = c.get(API + page["readiness"]["read"], headers=H(tok)).json()["values"]
    assert facts["measurement"] == "failed: A measurement pool has missing or stale vectors."
    # a measurement that qualifies: Start copying, then Live
    jid = _measured("art")
    page = _rule(c, tok)
    assert page["measure"]["title"] == {"en": "Measure again"}
    assert page["start"]["submit"]["path"].endswith(f"/start/{routing_rev()}/{jid}")
    facts = c.get(API + page["readiness"]["read"], headers=H(tok)).json()["values"]
    assert facts["readiness"] == "100%" and facts["threshold"] == "0.5" and facts["recall"] == "70.0%"
    assert facts["would_copy"] == "12 of 103" and facts["measurement"] == "succeeded"
    r = _submit(c, tok, page["start"])
    assert r.status_code == 200 and r.json()["values"]["state"] == "Live"
    page = _rule(c, tok)
    assert "start" not in page and "stop" in page
    r = _submit(c, tok, page["stop"])
    assert r.status_code == 200 and r.json()["values"]["state"] == "Stopped"
    page = _rule(c, tok)
    assert "stop" not in page and "start" not in page and page["measure"]["title"] == {"en": "Measure again"}
    r = _submit(c, tok, page["measure"])                                    # Measure resumes into Trying
    assert r.status_code == 200 and r.json()["values"]["state"] == "Trying"


def routing_rev(rid="art"):
    c = db.connect()
    try:
        return routing.get_ruleset(c, rid)["revision"]
    finally:
        c.close()


def test_start_copying_is_refused_while_the_rule_does_not_qualify(api):
    c = api
    _art()
    tok = _bearer(c)
    c.post(API + "routing/rulesets", headers=H(tok), json=NEW)
    jid = _measured("art", precisions=(0.97, 0.80))                        # one estimate below 0.95
    page = _rule(c, tok)
    assert "start" not in page
    assert c.get(API + "routing/rulesets/art", headers=H(tok)).json()["values"]["readiness"] != "100%"
    before = _snapshot()
    path = f"routing/rulesets/art/start/{routing_rev()}/{jid}"
    r = c.post(API + path, headers=H(tok), json={})
    assert r.status_code == 400 and r.json()["error"]
    # a qualifying measurement, but a start naming another measurement or an old revision
    jid = _measured("art")
    assert "start" in _rule(c, tok)
    before = _snapshot()
    for p in (f"routing/rulesets/art/start/{routing_rev()}/{jid}x", f"routing/rulesets/art/start/{routing_rev() - 1}/{jid}",
              f"routing/rulesets/art/start/x/{jid}"):
        r = c.post(API + p, headers=H(tok), json={})
        assert r.status_code == 400, p
    assert c.post(API + f"routing/rulesets/art/measure/{routing_rev()}/{jid}", headers=H(tok), json={}).status_code == 404
    assert c.post(API + f"routing/rulesets/art/undo/{routing_rev()}", headers=H(tok), json={}).status_code == 404
    assert c.post(API + f"routing/rulesets/nope/stop/1", headers=H(tok), json={}).status_code == 404
    assert c.post(API + f"routing/rulesets/art/stop/{routing_rev()}", headers=H(tok), content=b"[]").status_code == 400
    assert _snapshot() == before
    cc = db.connect()
    assert routing.get_ruleset(cc, "art")["state"] == "Trying"
    cc.close()


def test_the_preview_is_bounded_and_current(api):
    c = api
    _art()
    tok = _bearer(c)
    c.post(API + "routing/rulesets", headers=H(tok), json=NEW)
    many = [{"uri": f"hm://demo/photo/{i}", "label": f"Item {i}"} for i in range(9)]
    _measured("art", preview=many)
    items = c.get(API + "routing/rulesets/art/preview", headers=H(tok)).json()["items"]
    assert len(items) == menu.PREVIEW_MAX == 5
    assert items[0] == {"id": "1", "title": "Item 0", "facts": {"address": "hm://demo/photo/0"}}
    # an edit of the words makes the measurement stale: no preview, no figures, no Start copying
    assert c.put(API + "routing/rulesets/art", headers=H(tok), json={**NEW, "prompts": ["a sculpture"]}).status_code == 200
    assert c.get(API + "routing/rulesets/art/preview", headers=H(tok)).json()["items"] == []
    facts = c.get(API + "routing/rulesets/art", headers=H(tok)).json()["values"]
    assert facts["readiness"] == "Check again" and facts["threshold"] == "" and facts["would_copy"] == ""
    assert "start" not in _rule(c, tok)
