"""Kind rules (contract 2.4, hmkit#597): the source app links one of its kinds to an app and HMC
copies by that link without scoring. Sync makes and removes the rules, a Trying rule never copies, a
Live rule copies an `added` event of its kind, Copy existing pages `kinds?kind=`, and scored
auto-route leaves them alone. Synthetic apps and a stubbed transport; no deployed app or person's data."""
import json

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import accounts, config, db, jobs, menu, pages, routing
from conftest import ADMIN
from test_menu import API, nodes
from test_person_api import H, _bearer

import hmcontract

ACTOR = 'synthetic'
SOURCE = {'classify': 'classify', 'file': 'file', 'resolve': 'resolve', 'events': 'events', 'kinds': 'kinds',
          'ingest': {'url': 'ingest', 'accepts': ['application/pdf'], 'hints': ['statement']}}
TARGET = {'resolve': 'resolve', 'ingest': {'url': 'ingest', 'accepts': ['application/pdf'], 'hints': ['statement']}}
OTHER = {'resolve': 'resolve', 'ingest': {'url': 'ingest', 'accepts': ['application/pdf']}}


def sha(i):
    return f'{i:064x}'


def uri(i):
    return f'hm://source/doc/{i}'


def kinds_answer(*pairs):
    """{"kinds": [...]} for (kind, [targets]) pairs, plus an unlinked kind."""
    return {'kinds': [{'kind': k, 'suggest': ['target'], 'route': list(t)} for k, t in pairs]
            + [{'kind': 'letter', 'suggest': [], 'route': []}]}


def issue(handle):
    return 'token-' + handle


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA', tmp_path)
    db.init()
    con = db.connect()
    assert accounts.create_first_admin(con, ACTOR, 'Synthetic', 'cedar willow quartz meadow')
    for app, doc in (('source', SOURCE), ('target', TARGET), ('other', OTHER)):
        con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                    "VALUES (?,?,?,?,?,'enrolled','{}',0)", (app, app, f'http://{app}.invalid/', '/' + app, json.dumps(doc)))
        con.execute("INSERT INTO access(app,handle,level,at) VALUES (?,?,'user',0)", (app, ACTOR))
    yield con
    con.close()


class Apps:
    """The source's `kinds`, `file` and `classify`, and the targets' ingest, as one stub."""
    def __init__(self, monkeypatch, answer=None, items=None):
        self.answer = answer if answer is not None else kinds_answer(('statement', ['target']))
        self.status = 200
        self.items = items if items is not None else {'statement': list(range(1, 10)), 'letter': [20]}
        self.requests, self.sent, self.fetched, self.classified = [], [], [], []
        monkeypatch.setattr(routing, '_call', self.call)
        monkeypatch.setattr(routing, '_fetch_item', self.fetch)

    def call(self, method, url, token, body=None, ctype=None, **kwargs):
        self.requests.append((method, url))
        if method == 'DELETE':
            return 204, None
        if url.endswith('/ingest'):
            self.sent.append(url)
            return 201, {'from': {'app': 'target', 'uri': f'hm://target/doc/{len(self.sent)}', 'label': 'Synthetic'}}
        if url.endswith('/classify'):
            self.classified.append(json.loads(body))
            return 200, {'model': 'm', 'scores': {r['id']: 0 for r in json.loads(body)['rulesets']}}
        if '/kinds?' in url:
            q = dict(p.split('=', 1) for p in url.split('?', 1)[1].split('&'))
            ids = sorted(self.items[q['kind']])
            after = int(q.get('after') or 0)
            rest = [i for i in ids if i > after]
            page = rest[:int(q['limit']) if int(q['limit']) < 4 else 4]
            return 200, {'items': [{'from': {'app': 'source', 'uri': uri(i), 'label': f'Doc {i}'}, 'sha256': sha(i)}
                                   for i in page],
                         'next': str(page[-1]) if len(rest) > len(page) else None}
        if url.endswith('/kinds'):
            return self.status, self.answer
        raise AssertionError(url)

    def fetch(self, con, issue, r, row, picks):
        self.fetched.append(r['uri'])
        return routing.spool(con, r['handle'], 'synthetic.pdf', 'application/pdf', r['uri'].encode())['id']


def sync(con, apps=None):
    return routing.sync_kinds(con, issue, routing.registry.get(con, 'source'))


def kind_rules(con):
    return [r for r in routing.rulesets(con) if r['kind']]


def event(con, i, kind, via='bot'):
    return routing._event(con, 'source', {'id': f'e{i}', 'type': 'added', 'via': via, 'person': ACTOR, 'sha256': sha(i),
                                          'from': {'app': 'source', 'uri': uri(i), 'label': f'Doc {i}'}, **({'kind': kind} if kind else {})},
                          issue, True)


def live(con, rid):
    rs = routing.get_ruleset(con, rid)
    assert routing.start_copying(con, ACTOR, rid, rs['revision'], '') is None


def test_sync_makes_a_trying_rule_of_each_linked_pair_and_removes_one_whose_pair_vanished(store, monkeypatch):
    apps = Apps(monkeypatch, kinds_answer(('statement', ['target']), ('receipt', ['target', 'other'])))
    assert sync(store) == 3
    rules = {r['id']: r for r in kind_rules(store)}
    assert set(rules) == {'k-statement-target', 'k-receipt-target', 'k-receipt-other'}
    r = rules['k-statement-target']
    assert (r['source'], r['kind'], r['target'], r['state'], r['enabled'], r['threshold'], r['readiness']) == \
        ('source', 'statement', 'target', 'Trying', 1, None, None)
    assert (r['prompts'], r['examples'], r['label']) == ([], [], 'Statement to target')
    assert r['ready'] and routing.is_kind_rule(r) and not routing.is_label_rule(r)
    # the hint is the kind only where the target names it
    assert (r['hint'], rules['k-receipt-target']['hint'], rules['k-receipt-other']['hint']) == ('statement', None, None)
    assert all(__import__('re').fullmatch(r'^[a-z][a-z0-9_-]{0,31}$', i) for i in rules)
    assert [a[0] for a in store.execute("SELECT action FROM audit WHERE action LIKE 'ruleset.kind.%' ORDER BY id")] \
        == ['ruleset.kind.add'] * 3
    assert sync(store) == 0                                      # the same answer changes nothing
    # an unlinked pair goes, with its label sample; its receipts stay
    store.execute("INSERT INTO rule_label_sample(rule_id,uri,pos) VALUES ('k-receipt-other','hm://source/doc/1',0)")
    store.execute("INSERT INTO receipts(at,handle,app,uri,via,result,rule_id) "
                  "VALUES (0,?,'other','hm://other/doc/1','auto','delivered','k-receipt-other')", (ACTOR,))
    apps.answer = kinds_answer(('statement', ['target']), ('receipt', ['target']))
    assert sync(store) == 1
    assert {r['id'] for r in kind_rules(store)} == {'k-statement-target', 'k-receipt-target'}
    assert store.execute("SELECT count(*) FROM rule_label_sample").fetchone()[0] == 0
    assert store.execute("SELECT count(*) FROM receipts WHERE rule_id='k-receipt-other'").fetchone()[0] == 1
    assert store.execute("SELECT target FROM audit WHERE action='ruleset.kind.remove'").fetchone()[0] == 'k-receipt-other'


def test_a_failed_or_invalid_answer_changes_nothing_and_an_id_collision_gets_a_digit(store, monkeypatch):
    apps = Apps(monkeypatch)
    assert sync(store) == 1
    for bad in ({'kinds': [{'kind': 'Statement', 'suggest': [], 'route': []}]}, {'nope': 1}, None):
        apps.answer = bad
        assert sync(store) == 0
        assert [r['id'] for r in kind_rules(store)] == ['k-statement-target']
    apps.answer, apps.status = kinds_answer(), 503
    assert sync(store) == 0 and len(kind_rules(store)) == 1
    # a scored rule already holds the id: the new rule takes a digit, and an id never exceeds 32 characters
    store.execute("INSERT INTO rulesets(id,label,source,target) VALUES ('k-receipt-target','x','source','target')")
    long = 'a' * 32
    apps.status, apps.answer = 200, kinds_answer(('statement', ['target']), ('receipt', ['target']), (long, ['other']))
    assert sync(store) == 2
    ids = {r['id'] for r in kind_rules(store)}
    assert 'k-receipt-target2' in ids and all(len(i) <= 32 for i in ids)
    assert not routing.save_ruleset(store, ACTOR, {'id': 'k-statement-target', 'source': 'source', 'target': 'target',
                                                   'prompts': ['x']}) is None       # never saved over


def test_a_trying_rule_never_copies_and_lists_what_it_would(store, monkeypatch):
    apps = Apps(monkeypatch)
    sync(store)
    assert event(store, 1, 'statement') == 1 and event(store, 2, 'statement', via='mail') == 1
    assert event(store, 3, 'letter') == 1
    assert apps.sent == [] and apps.fetched == [] and apps.classified == []
    audit = [json.loads(a[0]) for a in store.execute("SELECT detail FROM audit WHERE action='route.kind' ORDER BY id")]
    assert [(a['rule'], a['would'], a['copied']) for a in audit] == [('k-statement-target', True, False)] * 2
    view = next(v for v in routing.rule_views(store) if v['id'] == 'k-statement-target')
    assert view['would'] == 2 and [p['uri'] for p in view['preview']] == [uri(2), uri(1)]
    # once the target holds the item it is no longer one the rule would copy
    store.execute("INSERT INTO receipts(parent,at,handle,sha256,app,uri,via,result,rule_id) "
                  "SELECT id,0,handle,sha256,'target','hm://target/doc/1','auto','delivered','k-statement-target' "
                  "FROM receipts WHERE uri=?", (uri(1),))
    assert routing.kind_preview(store, routing.get_ruleset(store, 'k-statement-target'))['count'] == 1


def test_start_copying_needs_no_measurement_only_the_revision(store, monkeypatch):
    Apps(monkeypatch)
    sync(store)
    rs = routing.get_ruleset(store, 'k-statement-target')
    assert routing.start_copying(store, ACTOR, 'k-statement-target', rs['revision'] + 1, '') \
        == 'The rule changed. Refresh before continuing.'
    assert routing.transition(store, ACTOR, 'k-statement-target', 'measure', rs['revision']) == 'A kind rule has nothing to measure.'
    assert routing.transition(store, ACTOR, 'k-statement-target', 'start', rs['revision']) is None
    assert routing.get_ruleset(store, 'k-statement-target')['state'] == 'Live'
    assert store.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    # Stop, then Start again: back to Trying, still nothing to measure
    assert routing.transition(store, ACTOR, 'k-statement-target', 'stop', rs['revision']) is None
    stopped = routing.get_ruleset(store, 'k-statement-target')
    assert stopped['state'] == 'Stopped'
    assert routing.transition(store, ACTOR, 'k-statement-target', 'resume', stopped['revision']) is None
    assert routing.get_ruleset(store, 'k-statement-target')['state'] == 'Trying'
    assert store.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0


def test_a_live_rule_copies_an_event_of_its_kind_and_not_of_another(store, monkeypatch):
    apps = Apps(monkeypatch)
    sync(store)
    live(store, 'k-statement-target')
    assert event(store, 1, 'statement') == 1 and event(store, 2, 'letter') == 1 and event(store, 3, None) == 1
    assert apps.fetched == [uri(1)] and len(apps.sent) == 1 and apps.classified == []
    [copy] = [dict(r) for r in store.execute("SELECT * FROM receipts WHERE via='auto'")]
    assert (copy['app'], copy['rule_id'], copy['measurement_id'], copy['hint'], copy['result'], copy['handle']) == \
        ('target', 'k-statement-target', None, 'statement', 'delivered', ACTOR)
    assert store.execute("SELECT uri FROM receipts WHERE id=?", (copy['parent'],)).fetchone()[0] == uri(1)
    assert json.loads(store.execute("SELECT detail FROM audit WHERE action='route.kind' ORDER BY id DESC").fetchone()[0])['copied']
    # Wrong blocks the same item next time and is the rule's, as for a scored rule
    assert routing.wrong_copy(store, issue, ACTOR, copy['id'])[0] == 200
    store.execute("DELETE FROM receipts WHERE app='source' AND event='e1'")
    assert event(store, 1, 'statement') == 1 and len(apps.sent) == 1
    # a rule that is Stopped, or whose target the person cannot reach, copies nothing
    store.execute("UPDATE rulesets SET state='Stopped', enabled=0 WHERE id='k-statement-target'")
    assert event(store, 4, 'statement') == 1 and len(apps.sent) == 1
    store.execute("UPDATE rulesets SET state='Live', enabled=1 WHERE id='k-statement-target'")
    store.execute("DELETE FROM access WHERE app='target'")
    assert event(store, 5, 'statement') == 1 and len(apps.sent) == 1


def test_an_upload_hmc_delivered_meets_the_kind_rule_once_the_app_has_read_it(store, monkeypatch):
    apps = Apps(monkeypatch)
    sync(store)
    live(store, 'k-statement-target')

    def receipt(i, via, job=None):
        return store.execute("INSERT INTO receipts(at,handle,sha256,app,uri,via,result,job_id) "
                             "VALUES (0,?,?,'source',?,?,'delivered',?)", (ACTOR, sha(i), uri(i), via, job)).lastrowid
    up = receipt(1, 'upload')
    assert event(store, 1, 'statement', via='ingest') == 0        # matched, never a second receipt
    [copy] = [dict(r) for r in store.execute("SELECT * FROM receipts WHERE rule_id='k-statement-target'")]
    assert (copy['parent'], copy['app'], copy['result']) == (up, 'target', 'delivered')
    assert event(store, 1, 'statement', via='ingest') == 0 and len(apps.sent) == 1      # the page read twice
    receipt(2, 'upload'); event(store, 2, 'letter', via='ingest')
    receipt(3, 'auto'); event(store, 3, 'statement', via='ingest')     # a rule's copy goes no further
    receipt(4, 'upload', 'job'); event(store, 4, 'statement', via='ingest')
    assert len(apps.sent) == 1


def test_polling_the_events_syncs_the_links_first(store, monkeypatch):
    apps = Apps(monkeypatch)
    real = apps.call

    def call(method, url, token, *a, **k):
        if url.endswith('/events?limit=200'):
            return 200, {'events': [], 'cursor': None}
        return real(method, url, token, *a, **k)
    monkeypatch.setattr(routing, '_call', call)
    routing.poll_events(store, issue, [routing.registry.get(store, 'source')])
    assert [r['id'] for r in kind_rules(store)] == ['k-statement-target']
    assert [u for _, u in apps.requests][:1] == ['http://source.invalid/kinds']


def test_scored_auto_route_ignores_kind_rules(store, monkeypatch):
    apps = Apps(monkeypatch)
    sync(store)
    live(store, 'k-statement-target')
    parent = store.execute("INSERT INTO receipts(at,handle,sha256,app,uri,via,result) "
                           "VALUES (0,?,?,'source',?,'bot','added')", (ACTOR, sha(1), uri(1))).lastrowid
    assert routing.auto_route(store, issue, parent) == []
    assert apps.classified == [] and apps.sent == []
    assert routing.save_ruleset(store, ACTOR, {'id': 'art', 'source': 'source', 'target': 'other', 'prompts': ['x']}) is None
    routing.auto_route(store, issue, parent)
    assert [[r['id'] for r in c['rulesets']] for c in apps.classified] == [['art']]
    assert apps.sent == []


def test_copy_existing_pages_the_kind_and_copies_each_item_once(store, monkeypatch):
    apps = Apps(monkeypatch)
    sync(store)
    rid = 'k-statement-target'
    rev = routing.get_ruleset(store, rid)['revision']
    assert routing.request_backfill(store, ACTOR, rid, rev) == 'Copy existing needs a Live rule. Start copying first.'
    live(store, rid)
    rev = routing.get_ruleset(store, rid)['revision']
    assert routing.request_backfill(store, ACTOR, rid, rev) is None
    assert jobs.run_one(issue)
    job = jobs.latest(store, 'backfill', rid)
    assert job['state'] == 'succeeded', job
    assert {k: job['result'][k] for k in ('examined', 'copied', 'had', 'failed')} == {'examined': 9, 'copied': 9, 'had': 0, 'failed': 0}
    pages_ = [u for m, u in apps.requests if '/kinds?' in u]
    assert [p.split('?', 1)[1] for p in pages_] == [
        'kind=statement&limit=200', 'kind=statement&limit=200&after=4', 'kind=statement&limit=200&after=8']
    assert apps.fetched == [uri(i) for i in range(1, 10)] and apps.classified == []
    new = [dict(r) for r in store.execute("SELECT * FROM receipts WHERE via='auto'")]
    assert len(new) == 9 and {(c['rule_id'], c['measurement_id'], c['handle']) for c in new} == {(rid, None, ACTOR)}
    # a second run finds a copy of every item
    assert routing.request_backfill(store, ACTOR, rid, rev) is None
    assert jobs.run_one(issue)
    assert jobs.latest(store, 'backfill', rid)['result']['had'] == 9
    assert store.execute("SELECT count(*) FROM receipts WHERE via='auto'").fetchone()[0] == 9


def test_the_menu_offers_a_kind_rule_only_its_controls(store, monkeypatch):
    Apps(monkeypatch)
    sync(store)
    rid = 'k-statement-target'
    top = menu.routing_nodes(store)
    assert [n['id'] for n in top] == ['settings/routing/kind-rules', 'settings/routing/overview', 'settings/routing/rules']
    assert top[2]['title'] == {'en': 'Advanced: scored rules'}
    assert hmcontract.menu_children_errors({'children': top}, 'settings/routing') == []
    assert [n['id'] for n in top[0]['children']] == [f'settings/routing/kind-rules/{rid}']

    def ids():
        nodes = menu.rule_nodes(store, rid)
        assert [n['id'].rsplit('/', 1)[1] for n in nodes] == ['readiness', 'preview']    # actions are commands on the facts
        return [c['id'] for c in nodes[0].get('commands', [])]
    assert ids() == ['start', 'stop']
    live(store, rid)
    assert ids() == ['backfill', 'stop']
    store.execute("UPDATE rulesets SET state='Stopped', enabled=0 WHERE id=?", (rid,))
    assert ids() == ['resume']
    page = {'children': menu.rule_nodes(store, rid)}
    assert hmcontract.menu_children_errors(page, f'settings/routing/kind-rules/{rid}') == []
    facts = menu.rule_facts(store, routing.get_ruleset(store, rid))
    assert (facts['kind'], facts['route'], facts['state']) == ('statement', 'source → target · statement', 'Stopped')
    # no kind rule: the menu is as it was, the scored overview and its rules
    store.execute("DELETE FROM rulesets")
    assert [n['id'] for n in menu.routing_nodes(store)] == ['settings/routing/overview', 'settings/routing/rules']


def test_each_routing_rule_is_a_page_and_a_kind_rule_has_nothing_to_measure(admin, monkeypatch):
    con = db.connect()
    for app, doc in (('source', SOURCE), ('target', TARGET)):
        con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                    "VALUES (?,?,?,?,?,'enrolled','{}',0)", (app, app, f'http://{app}.invalid/', '/' + app, json.dumps(doc)))
    Apps(monkeypatch)
    sync(con)
    con.close()
    page = admin.get('/_hmc/routing').text
    # its row on the board names the kind only (the wire says where it goes) and opens the rule's page
    assert '<a href="/_hmc/routing/rule/k-statement-target">Statement</a>' in page
    assert 'rb-panel' not in page and 'id="routing-rule-k-statement-target"' not in page
    r = admin.get('/_hmc/routing/rule/k-statement-target')
    assert r.status_code == 200 and 'href="/_hmc/routing"' in r.text and 'Set in source' in r.text
    kind = r.text
    assert '/_hmc/routing/rulesets/k-statement-target/start' in kind and '/stop' in kind
    for absent in ('/measure', 'k-statement-target/label', 'name="threshold"', 'name="prompts"', 'Measure'):
        assert absent not in kind, absent
    con = db.connect()
    assert routing.save_ruleset(con, ADMIN, {'id': 'art', 'source': 'source', 'target': 'target', 'prompts': ['x']}) is None
    con.close()
    assert 'href="/_hmc/routing/rule/art"' in admin.get('/_hmc/routing').text
    assert admin.get('/_hmc/routing/rule/new').status_code == 200
    assert admin.get('/_hmc/routing/rule/nope').status_code == 404
    # a kind rule has nothing to measure
    assert admin.post('/_hmc/routing/rulesets/k-statement-target/measure', data={'revision': '1'}).status_code == 409


def test_the_source_is_told_each_kind_rules_state_only_when_it_speaks_2_5(store, monkeypatch):
    """Contract 2.5: after each read of `kinds`, and when a person starts or stops a rule, HMC posts
    every kind rule of the source with its state; a 2.4 source is never sent one."""
    apps = Apps(monkeypatch, kinds_answer(('statement', ['target']), ('receipt', ['other'])))
    posts = []
    base = apps.call
    def call(method, url, token, body=None, ctype=None, **kw):
        if method == 'POST' and url.endswith('/kinds'):
            posts.append(json.loads(body))
            return 204, None
        return base(method, url, token, body, ctype, **kw)
    monkeypatch.setattr(routing, '_call', call)
    sync(store)
    assert posts == []                                              # no `contract`: not 2.5
    store.execute("UPDATE apps SET contract=? WHERE app='source'", (json.dumps({**SOURCE, 'contract': '2.5'}),))
    sync(store)
    assert posts[-1] == {'rules': [{'kind': 'receipt', 'app': 'other', 'state': 'trying'},
                                   {'kind': 'statement', 'app': 'target', 'state': 'trying'}]}
    assert not hmcontract.kind_states_errors(posts[-1])
    live(store, 'k-statement-target')
    routing.toggle_ruleset(store, ACTOR, 'k-receipt-other', False)
    assert routing.send_kind_states(store, issue, routing.registry.get(store, 'source'))
    assert posts[-1]['rules'] == [{'kind': 'receipt', 'app': 'other', 'state': 'stopped'},
                                  {'kind': 'statement', 'app': 'target', 'state': 'live'}]
    store.execute("UPDATE apps SET contract=? WHERE app='source'", (json.dumps({**SOURCE, 'contract': '2.4'}),))
    assert not routing.send_kind_states(store, issue, routing.registry.get(store, 'source'))
