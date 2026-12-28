"""HMC#439: a routing rule that labels inside its own app (contract 1.48, 1.49).

Synthetic apps and a stubbed transport; no deployed app or person's data.
"""
import json

import pytest

from app import config, db, jobs, menu, routing

ACTOR = 'synthetic'
MODEL = 'synthetic-model'
BASIS = {'art': {'model': MODEL, 'method': 'zero-shot', 'scales': {}}}
INGEST = {'url': 'ingest', 'accepts': ['image/*'], 'hints': ['food', 'note'], 'labels': ['food']}


def sha(i):
    return f'{i:064x}'


def item(app, i, score, labels=None):
    out = {'from': {'app': app, 'uri': f'hm://{app}/photo/{i}', 'label': f'Synthetic {i}'},
           'sha256': sha(i if app == 'foto' else 1000 + i), 'scores': {'art': score}}
    return {**out, 'labels': labels} if labels else out


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA', tmp_path)
    db.init()
    con = db.connect()
    for app in ('foto', 'stress'):
        doc = {'classify': 'classify', 'resolve': 'resolve', 'ingest': INGEST}
        con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                    "VALUES (?,?,?,?,?,'enrolled','{}',0)",
                    (app, app, f'http://{app}.invalid/', '/' + app, json.dumps(doc)))
        con.execute("INSERT INTO access(app,handle,level,at) VALUES (?,?,'user',0)", (app, ACTOR))
    yield con
    con.close()


def rule(**k):
    return {'id': 'art', 'source': 'foto', 'target': 'foto', 'prompts': ['a plate of food'], **k}


def test_a_label_rule_needs_a_label_of_its_own_app(store):
    assert 'labels' in routing.save_ruleset(store, ACTOR, rule())
    assert 'labels' in routing.save_ruleset(store, ACTOR, rule(hint='note'))     # a hint, not a label
    assert 'does not take' in routing.save_ruleset(store, ACTOR, rule(hint='cake'))
    assert routing.save_ruleset(store, ACTOR, rule(hint='food')) is None
    rs = routing.get_ruleset(store, 'art')
    assert rs['hint'] == 'food' and routing.route_text(rs) == 'foto → foto · food'
    assert menu.rule_facts(store, rs)['route'] == 'foto → foto · food'
    # a copy to another app may still name a plain hint, or none
    assert routing.save_ruleset(store, ACTOR, rule(id='other', target='stress', hint='note')) is None
    assert routing.route_text(routing.get_ruleset(store, 'other')) == 'foto → stress · note'


def test_a_label_rule_measures_from_the_items_already_labelled(store, monkeypatch):
    assert routing.save_ruleset(store, ACTOR, rule(hint='food')) is None
    pools = {'foto': [item('foto', i, .8 if i % 2 else .9, ['food']) for i in range(1, 21)]
                     + [item('foto', i, .85 if i == 21 else .1) for i in range(21, 41)],
             'stress': [item('stress', i, .2) for i in range(1, 7)]}
    asked = []

    def call(method, url, token, body=None, ctype=None, **kwargs):
        app = url.split('//', 1)[1].split('.', 1)[0]
        asked.append(app)
        request = json.loads(body)
        after = int(request.get('after') or 0)
        page = [i for i in pools[app] if int(i['from']['uri'].rsplit('/', 1)[1]) > after]
        return 200, {'model': MODEL, 'basis': request.get('basis', BASIS), 'items': page, 'next': None,
                     'total': len(pools[app]), 'scored': len(pools[app]), 'missing': 0}
    monkeypatch.setattr(routing, '_call', call)
    jid = routing.request_measure(store, ACTOR, 'art')
    assert jobs.run_one(lambda _: 'synthetic-governor')
    job = jobs.get(store, jid)
    assert job['state'] == 'succeeded', (job.get('error'), job.get('result'))
    result = job['result']
    assert sorted(set(asked)) == ['foto', 'stress']          # one pool for the source and the destination
    assert result['source_count'] == 40 and result['source_positive'] == 20
    assert result['prevalence'] == .5 and result['threshold'] == .8
    # what it would label: the unlabelled item scoring over the threshold, not nothing
    assert result['would_copy'] == 1 and [p['uri'] for p in result['preview']] == ['hm://foto/photo/21']


def live(store):
    m = {'job_id': 'm1', 'model': MODEL, 'basis': BASIS, 'threshold': .5, 'revision': 1,
         'estimates': [{'name': 'source', 'precision': .99}, {'name': 'stress', 'precision': .99}]}
    store.execute("UPDATE rulesets SET state='Live', threshold=.5, readiness=? WHERE id='art'", (json.dumps(m),))


def test_a_label_copy_is_labelled_and_its_undo_takes_only_the_label(store, monkeypatch):
    assert routing.save_ruleset(store, ACTOR, rule(hint='food')) is None
    live(store)
    hints, deletes = [], []
    original = routing.multipart_file

    def multipart(fields, *a, **k):
        hints.append(fields.get('hint'))
        return original(fields, *a, **k)

    def call(method, url, token, body=None, ctype=None, **kwargs):
        frm = {'app': 'foto', 'uri': 'hm://foto/photo/7', 'label': 'Synthetic 7'}
        if method == 'DELETE':
            deletes.append(url)
            return 204, None
        if url.endswith('classify'):
            return 200, {'model': MODEL, 'basis': BASIS, 'scores': {'art': .99}}
        if len(hints) == 1:
            return 201, {'from': frm, 'duplicate': False}
        return 200, {'from': frm, 'duplicate': True, 'labelled': True}
    monkeypatch.setattr(routing, 'multipart_file', multipart)
    monkeypatch.setattr(routing, '_call', call)
    sp = routing.spool(store, ACTOR, 'p.jpg', 'image/jpeg', b'synthetic photo')
    [upload] = routing.send(store, lambda _: 't', ACTOR, sp['id'], [{'app': 'foto'}])
    copy = store.execute("SELECT * FROM receipts WHERE parent=?", (upload,)).fetchone()
    assert hints == [None, 'food']                           # the rule's hint goes with its copy
    assert (copy['via'], copy['result'], copy['labelled'], copy['detail']) == ('auto', 'delivered', 1, 'labelled food')
    assert routing.undo(store, lambda _: 't', ACTOR, copy['id']) == (200, 'undone')
    assert deletes == ['http://foto.invalid/resolve?uri=hm%3A%2F%2Ffoto%2Fphoto%2F7&hint=food']


def test_a_labelled_upload_is_not_routed_again_and_a_plain_duplicate_stays(store, monkeypatch):
    assert routing.save_ruleset(store, ACTOR, rule(hint='food')) is None
    live(store)
    replies = [(200, {'duplicate': True, 'labelled': True}), (200, {'duplicate': True})]
    asked = []

    def call(method, url, token, body=None, ctype=None, **kwargs):
        asked.append(url)
        st, b = replies.pop(0)
        return st, {'from': {'app': 'foto', 'uri': 'hm://foto/photo/7', 'label': 'x'}, **b}
    monkeypatch.setattr(routing, '_call', call)
    for want in (('delivered', 1), ('duplicate', 0)):
        sp = routing.spool(store, ACTOR, 'p.jpg', 'image/jpeg', b'synthetic photo')
        [rid] = routing.send(store, lambda _: 't', ACTOR, sp['id'], [{'app': 'foto', 'hint': 'food'}])
        r = store.execute("SELECT result, labelled FROM receipts WHERE id=?", (rid,)).fetchone()
        assert tuple(r) == want
    assert not any(u.endswith('classify') for u in asked)
    assert routing.undo(store, lambda _: 't', ACTOR, rid)[0] == 409   # a plain duplicate is never touched


def test_a_label_rule_says_labelling_and_asks_about_its_label(store):
    from app import pages
    assert routing.save_ruleset(store, ACTOR, rule(hint='food')) is None
    live(store)
    store.execute("UPDATE rulesets SET state='Trying' WHERE id='art'")
    rs = next(r for r in routing.rule_views(store) if r['id'] == 'art')
    card = pages._rule_card(rs)
    assert 'Would be labelled food' in card and 'Would go to' not in card and 'copy' not in card.lower()
    page = pages.label_page({'is_admin': True, 'handle': ACTOR, 'name': ACTOR, 'display': ACTOR}, rs, [{'uri': 'hm://foto/photo/1', 'label': 'Synthetic 1', 'belongs': None}],
                            {'uri': 'hm://foto/photo/1', 'label': 'Synthetic 1'}, None, 30)
    assert 'Is this foto item food?' in page and '>Food</button>' in page and '>Not food</button>' in page
    assert 'Belongs in' not in page
    titles = [n['title']['en'] if isinstance(n['title'], dict) else n['title'] for n in menu.rule_nodes(store, 'art')]
    assert 'Would be labelled food' in str(titles) and 'Would go to' not in str(titles)
