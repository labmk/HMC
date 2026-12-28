"""Routing per person (HMC#670 phase 3): a rule, a workflow, the default target and the phone's photo
library name a product, and each person's item goes to their own instance of it. Synthetic apps,
synthetic people and a stubbed transport; no deployed app or person's data."""
import json

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import appstate, db, instances, jobs, menu, routing, settings, syncboard
from conftest import ADMIN, login
from test_kind_rules import ACTOR, TARGET, Apps, event, issue, live, store, sync  # noqa: F401  (store is a fixture)
from test_menu import nodes
from test_person_api import H, _bearer

PHOTO = {"contract": "1.66", "app": "hmfoto", "photo_sync": {"path": "api/hm/photo-sync",
                                                             "rows": {"new_items": ["to_hmfoto"]}}}


def instance(con, app, product, doc, label=None):
    con.execute("INSERT INTO apps(app,name,label,upstream,base_path,contract,state,gate,enrolled_at,product) "
                "VALUES (?,?,?,?,?,?,'enrolled','{}',0,?)",
                (app, app, label, f'http://{app}.invalid/', '/' + app, json.dumps(doc), product))


def ids(con):
    return {n["id"] for n in nodes(menu.menu(con, {"handle": ADMIN, "is_admin": False})["sections"])}


def grant(con, app, handle, level='user'):
    con.execute("INSERT OR REPLACE INTO access(app,handle,level,at) VALUES (?,?,?,0)", (app, handle, level))


def test_resolve_picks_the_only_then_the_chosen_then_the_administered_then_the_named(store):
    instance(store, 'targetanna', 'target', TARGET)
    instance(store, 'targetbo', 'target', TARGET)
    assert instances.resolve(store, 'target', 'nobody') is None
    grant(store, 'targetanna', 'anna')
    assert instances.resolve(store, 'target', 'anna')['app'] == 'targetanna'        # the only one
    assert instances.resolve(store, 'targetbo', 'anna')['app'] == 'targetanna'      # any name of the product
    grant(store, 'target', 'anna')
    grant(store, 'targetbo', 'anna')
    assert instances.resolve(store, 'target', 'anna')['app'] == 'target'            # the named one
    assert instances.resolve(store, 'targetbo', 'anna')['app'] == 'targetbo'
    grant(store, 'targetanna', 'anna', 'admin')
    assert instances.resolve(store, 'target', 'anna')['app'] == 'targetanna'        # the one they administer
    assert instances.choose(store, 'anna', 'target', 'targetbo') is None
    assert instances.resolve(store, 'target', 'anna')['app'] == 'targetbo'          # their choice
    assert instances.choose(store, 'anna', 'target', 'other')                       # not an instance of it
    assert instances.choose(store, 'bo', 'target', 'targetbo')                      # not one they open
    assert [c['product'] for c in instances.choices(store, 'anna')] == ['target']
    assert instances.choices(store, 'anna')[0]['app'] == 'targetbo'
    # a narrowed candidate list skips a choice that does not take the item
    assert instances.resolve(store, 'target', 'anna', [routing.registry.get(store, 'target')])['app'] == 'target'


def test_a_kind_rule_copies_into_the_persons_own_instance(store, monkeypatch):
    apps = Apps(monkeypatch)
    sync(store)
    live(store, 'k-statement-target')
    instance(store, 'targetsyn', 'target', TARGET)
    grant(store, 'targetsyn', ACTOR, 'admin')
    assert event(store, 1, 'statement') == 1
    assert apps.sent == ['http://targetsyn.invalid/ingest']
    assert store.execute("SELECT app FROM receipts WHERE via='auto'").fetchone()[0] == 'targetsyn'
    # the base taken away, the rule still reaches the person's instance
    store.execute("DELETE FROM access WHERE app='target'")
    assert event(store, 2, 'statement') == 1 and apps.sent[-1] == 'http://targetsyn.invalid/ingest'


def test_a_link_to_a_product_waits_only_until_some_instance_takes_uploads(store, monkeypatch):
    store.execute("DELETE FROM apps WHERE app='target'")
    Apps(monkeypatch)
    assert sync(store) == 0
    instance(store, 'targetanna', 'target', TARGET)
    assert sync(store) == 1 and [r['target'] for r in routing.rulesets(store) if r['kind']] == ['target']


def test_the_default_target_is_the_persons_instance_of_the_product(store):
    instance(store, 'targetanna', 'target', TARGET)
    grant(store, 'targetanna', 'anna', 'admin')
    grant(store, 'target', 'anna')
    settings.put(store, ADMIN, "routing.default_app", "target")
    assert routing.auto_picks(store, 'anna', 'a.pdf', 'application/pdf', b'%PDF') == [{'app': 'targetanna', 'hint': None}]
    assert routing.auto_picks(store, ACTOR, 'a.pdf', 'application/pdf', b'%PDF')[0]['app'] == 'target'


def test_each_person_s_photo_board_names_their_own_instance(store):
    instance(store, 'hmfoto', None, PHOTO)
    instance(store, 'hmfotoanna', 'hmfoto', PHOTO)
    grant(store, 'hmfoto', ACTOR, 'admin')
    grant(store, 'hmfoto', 'anna')
    grant(store, 'hmfotoanna', 'anna', 'admin')
    assert syncboard.read(store, 'anna')['app'] == 'hmfotoanna'
    assert syncboard.read(store, ACTOR)['app'] == 'hmfoto'
    assert syncboard.read(store, 'nobody')['app'] == 'hmfoto'                       # no grant: the first
    for h in ('anna', ACTOR):
        assert syncboard.save(store, h, '"0"', {"sync": True})[0] == 200
    boards = {a: appstate.state(store, routing.registry.get(store, a))["sync_boards"] for a in ('hmfoto', 'hmfotoanna')}
    assert set(boards['hmfoto']) == {ACTOR} and set(boards['hmfotoanna']) == {'anna'}


def test_account_offers_the_choice_only_where_there_is_one(admin):
    tok = _bearer(admin)
    con = db.connect()
    try:
        instance(con, 'target', None, TARGET, 'Target')
        con.commit()
        assert admin.get("/_hmc/api/account/routing", headers=H(tok)).json() == {}
        assert 'account/routing' not in ids(con)
        instance(con, 'targetanna', 'target', TARGET, 'Target · Anna')
        grant(con, 'target', ADMIN)
        grant(con, 'targetanna', ADMIN)
        con.commit()
        assert 'account/routing' in ids(con)
    finally:
        con.close()
    assert admin.get("/_hmc/api/account/routing", headers=H(tok)).json() == {"target": "target"}
    r = admin.put("/_hmc/api/account/routing", headers=H(tok), json={"target": "targetanna"})
    assert r.status_code == 200 and r.json() == {"target": "targetanna"}
    assert admin.put("/_hmc/api/account/routing", headers=H(tok), json={"target": "nope"}).status_code == 400
    login(admin)                                    # _bearer dropped the session cookie
    page = admin.get("/_hmc/account").text
    assert 'action="/_hmc/account/routing"' in page and '<option value="targetanna" selected>' in page
    r = admin.post("/_hmc/account/routing", data={"target": "target"}, follow_redirects=False)
    assert r.status_code == 303
    assert admin.get("/_hmc/api/account/routing", headers=H(tok)).json() == {"target": "target"}


def test_copy_existing_copies_into_the_runners_own_instance(store, monkeypatch):
    apps = Apps(monkeypatch)
    sync(store)
    live(store, 'k-statement-target')
    instance(store, 'targetsyn', 'target', TARGET)
    grant(store, 'targetsyn', ACTOR, 'admin')
    rev = routing.get_ruleset(store, 'k-statement-target')['revision']
    assert routing.request_backfill(store, ACTOR, 'k-statement-target', rev) is None
    assert jobs.run_one(issue)
    assert jobs.latest(store, 'backfill', 'k-statement-target')['result']['copied'] == 9
    assert set(apps.sent) == {'http://targetsyn.invalid/ingest'}
