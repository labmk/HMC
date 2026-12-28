"""An unread upload is scored again, and Copy existing copies what a Live rule's source already holds.

Synthetic apps and a stubbed transport; no deployed app or person's data.
"""
import json

import pytest

from app import accounts, config, db, jobs, menu, routing
from app import backfill as backfill_mod
from conftest import ADMIN

ACTOR = 'synthetic'
MODEL = 'synthetic-model'
BASIS = {'art': {'model': MODEL, 'method': 'zero-shot', 'scales': {}}}
DOC = {'classify': 'classify', 'file': 'file', 'resolve': 'resolve',
       'ingest': {'url': 'ingest', 'accepts': ['application/pdf'], 'hints': ['statement']}}


def sha(i):
    return f'{i:064x}'


def uri(i):
    return f'hm://source/doc/{i}'


def seed(con, actor):
    for app in ('source', 'target'):
        con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                    "VALUES (?,?,?,?,?,'enrolled','{}',0)",
                    (app, app, f'http://{app}.invalid/', '/' + app, json.dumps(DOC)))
        con.execute("INSERT INTO access(app,handle,level,at) VALUES (?,?,'user',0)", (app, actor))
    assert routing.save_ruleset(con, actor, {'id': 'art', 'source': 'source', 'target': 'target',
                                           'prompts': ['synthetic statement'], 'hint': 'statement'}) is None
    live(con)


def live(con, threshold=.8):
    """The rule as Start copying leaves it, without a measurement run."""
    m = {'job_id': 'm1', 'revision': 1, 'threshold': threshold, 'basis': BASIS, 'model': MODEL,
         'estimates': [{'name': 'source', 'precision': .99}, {'name': 'stress', 'precision': 1}]}
    con.execute("UPDATE rulesets SET state='Live', threshold=?, readiness=?, revision=1 WHERE id='art'",
                (threshold, json.dumps(m)))
    assert routing.get_ruleset(con, 'art')['ready']


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA', tmp_path)
    db.init()
    con = db.connect()
    assert accounts.create_first_admin(con, ACTOR, 'Synthetic', 'cedar willow quartz meadow')
    seed(con, ACTOR)
    yield con
    con.close()


class Apps:
    """The source's classify and file, and the target's ingest, as one stub."""
    def __init__(self, monkeypatch, scores, missing=0):
        self.scores, self.missing = scores, missing
        self.pages, self.sent, self.fetched, self.unread = [], [], [], False
        self.after_each = None
        monkeypatch.setattr(routing, '_call', self.call)
        monkeypatch.setattr(routing, '_fetch_item', self.fetch)

    def call(self, method, url, token, body=None, ctype=None, **kwargs):
        if method == 'DELETE':
            return 204, None
        if url.endswith('/ingest'):
            self.sent.append(token)
            return 201, {'from': {'app': 'target', 'uri': f'hm://target/doc/{len(self.sent)}', 'label': 'Synthetic'}}
        request = json.loads(body)
        if not request.get('all'):
            if self.unread:
                return 409, {'error': 'synthetic', 'code': 'no_vectors'}
            return 200, {'model': MODEL, 'basis': BASIS, 'scores': {'art': self.scores.get(request['uri'], .9)}}
        self.pages.append(request)
        after = int(request.get('after') or 0)
        rest = [i for i in sorted(self.scores, key=lambda u: int(u.rsplit('/', 1)[1])) if int(i.rsplit('/', 1)[1]) > after]
        page = rest[:7]
        items = [{'from': {'app': 'source', 'uri': i, 'label': f'Synthetic {i[-2:]}'},
                  'sha256': sha(int(i.rsplit('/', 1)[1])), 'scores': {'art': self.scores[i]}} for i in page]
        return 200, {'model': MODEL, 'basis': request['basis'], 'items': items, 'total': len(self.scores) + self.missing,
                     'scored': len(self.scores), 'missing': self.missing,
                     'next': page[-1].rsplit('/', 1)[1] if len(rest) > 7 else None}

    def fetch(self, con, issue, r, row, picks):
        self.fetched.append(r['uri'])
        sid = routing.spool(con, r['handle'], 'synthetic.pdf', 'application/pdf', r['uri'].encode())['id']
        if self.after_each:
            self.after_each(len(self.fetched))
        return sid


def issue(handle):
    return 'token-' + handle


def scored(n=21, high=range(1, 22)):
    return {uri(i): .9 if i in high else .1 for i in range(1, n + 1)}


def copies(con):
    return [dict(r) for r in con.execute("SELECT * FROM receipts WHERE via='auto' ORDER BY id")]


def backfill(con, actor=ACTOR):
    assert routing.request_backfill(con, actor, 'art', 1) is None
    assert jobs.run_one(issue)
    return jobs.latest(con, 'backfill', 'art')


def test_a_receipt_the_source_had_not_read_waits_and_is_scored_again(store, monkeypatch):
    apps = Apps(monkeypatch, scored())
    apps.unread = True
    parent = store.execute("INSERT INTO receipts(at,handle,sha256,app,uri,via,result) "
                           "VALUES (0,?,?,'source',?,'bot','added')", (ACTOR, sha(1), uri(1))).lastrowid
    assert routing.auto_route(store, issue, parent) == []
    wait = dict(store.execute('SELECT * FROM route_wait WHERE receipt=?', (parent,)).fetchone())
    assert wait['tries'] == 0 and wait['until'] - wait['next_at'] == routing.WAIT_FOR - 60
    # not due yet: nothing is tried; due: tried, still unread, and the gap doubles up to 30 minutes
    assert routing.retry_waiting(store, issue, wait['next_at'] - 1) == 0
    gaps, now = [], wait['next_at']
    for _ in range(8):
        assert routing.retry_waiting(store, issue, now) == 1
        nxt = store.execute('SELECT next_at FROM route_wait WHERE receipt=?', (parent,)).fetchone()[0]
        gaps.append((nxt - now) // 60)
        now = nxt
    assert gaps == [2, 4, 8, 16, 30, 30, 30, 30]
    # read at last: the retry scores it, copies it, and the wait is over
    apps.unread = False
    assert routing.retry_waiting(store, issue, now) == 1
    assert store.execute('SELECT count(*) FROM route_wait').fetchone()[0] == 0
    [copy] = copies(store)
    assert copy['parent'] == parent and copy['rule_id'] == 'art' and copy['result'] == 'delivered'


def test_a_wait_ends_after_a_day_or_with_a_copy_or_without_its_receipt(store, monkeypatch):
    apps = Apps(monkeypatch, scored())
    apps.unread = True
    ids = [store.execute("INSERT INTO receipts(at,handle,sha256,app,uri,via,result) "
                         "VALUES (0,?,?,'source',?,'bot','added')", (ACTOR, sha(i), uri(i))).lastrowid for i in (1, 2, 3)]
    for rid in ids:
        routing.auto_route(store, issue, rid)
    store.execute("INSERT INTO receipts(parent,at,handle,sha256,app,uri,via,result,rule_id) "
                  "VALUES (?,0,?,?,'target','hm://target/doc/9','auto','delivered','art')", (ids[1], ACTOR, sha(2)))
    store.execute('DELETE FROM receipts WHERE id=?', (ids[2],))
    after = store.execute('SELECT until FROM route_wait WHERE receipt=?', (ids[0],)).fetchone()[0] + 1
    assert routing.retry_waiting(store, issue, after) == 0
    assert store.execute('SELECT count(*) FROM route_wait').fetchone()[0] == 0
    audit = store.execute("SELECT target FROM audit WHERE action='route.wait_expired'").fetchall()
    assert [a[0] for a in audit] == [uri(1)]


def test_copy_existing_copies_what_scores_and_has_no_copy_as_the_person_under_a_receipt(store, monkeypatch):
    apps = Apps(monkeypatch, scored())
    # 1 and 2 have a copy by the rule (by address, by bytes), 3 was marked Wrong, 4 has a copy by
    # another rule and 5 an undone one, neither of which counts
    for i, by_uri in ((1, True), (2, False)):
        parent = store.execute("INSERT INTO receipts(at,handle,sha256,app,uri,via,result) "
                               "VALUES (0,?,?,'source',?,'bot','added')", (ACTOR, sha(i), uri(i))).lastrowid
        store.execute("INSERT INTO receipts(parent,at,handle,sha256,app,uri,via,result,rule_id) "
                      "VALUES (?,0,?,?,'target',?,'auto','delivered','art')",
                      (parent if by_uri else None, ACTOR, sha(i), f'hm://target/doc/{i}'))
    store.execute("INSERT INTO rule_corrections(receipt,rule_id,sha256,source_uri,actor,at) VALUES (1,'art',?,?,?,0)",
                  (sha(3), uri(3), ACTOR))
    store.execute("INSERT INTO receipts(at,handle,sha256,app,uri,via,result,rule_id) "
                  "VALUES (0,?,?,'target','hm://target/doc/4','auto','delivered','other')", (ACTOR, sha(4)))
    store.execute("INSERT INTO receipts(at,handle,sha256,app,uri,via,result,rule_id) "
                  "VALUES (0,?,?,'target','hm://target/doc/5','auto','undone','art')", (ACTOR, sha(5)))
    job = backfill(store)
    assert job['state'] == 'succeeded', job
    assert job['result'] | {'ruleset': 0, 'revision': 0} == {
        'examined': 21, 'copied': 18, 'had': 2, 'wrong': 1, 'skipped': 0, 'failed': 0, 'unread': 0,
        'ruleset': 0, 'revision': 0}
    assert sorted(apps.fetched, key=lambda u: int(u.rsplit('/', 1)[1])) == apps.fetched      # in order, one at a time
    assert set(apps.fetched) == {uri(i) for i in range(4, 22)}
    # as the person who pressed it, never as HMC
    assert set(apps.sent) == {'token-' + ACTOR}
    # every page carried the measured basis, and paging followed `next`
    assert all(p['basis'] == BASIS and p['all'] for p in apps.pages) and [p['after'] for p in apps.pages] == [None, '7', '14']
    new = [c for c in copies(store) if c['id'] > 6]
    assert len(new) == 18
    for c in new:
        parent = store.execute('SELECT * FROM receipts WHERE id=?', (c['parent'],)).fetchone()
        assert parent['app'] == 'source' and parent['result'] == 'added' and parent['uri'] in apps.fetched
        assert c['handle'] == ACTOR and c['rule_id'] == 'art' and c['measurement_id'] == 'm1' and c['hint'] == 'statement'
        assert c['spool'] is None
    assert store.execute('SELECT count(*) FROM ingest_spool').fetchone()[0] == 0
    # Wrong and Undo apply to a copy as to any rule copy
    assert routing.wrong_copy(store, issue, ACTOR, new[0]['id'])[0] == 200
    assert store.execute('SELECT source_uri FROM rule_corrections WHERE receipt=?', (new[0]['id'],)).fetchone()[0] \
        == store.execute('SELECT uri FROM receipts WHERE id=?', (new[0]['parent'],)).fetchone()[0]
    # a second run finds a copy of everything, a Wrong item included
    live(store)
    again = backfill(store)
    assert again['result']['copied'] == 0 and again['result']['had'] == 17 + 2 and again['result']['wrong'] == 2
    results, err = routing.undo_rule_copies(store, issue, ACTOR, 'art', 'UNDO')
    assert err is None and {r['status'] for r in results} == {200}


def test_copy_existing_keeps_an_existing_receipt_and_leaves_unread_items(store, monkeypatch):
    apps = Apps(monkeypatch, scored(8, high=[2]), missing=3)
    event = store.execute("INSERT INTO receipts(at,handle,sha256,app,uri,via,result) "
                          "VALUES (0,'someone',?,'source',?,'mail','added')", (sha(2), uri(2))).lastrowid
    job = backfill(store)
    assert job['result']['copied'] == 1 and job['result']['unread'] == 3 and job['result']['examined'] == 8
    [copy] = copies(store)
    assert copy['parent'] == event and copy['handle'] == ACTOR
    assert store.execute("SELECT count(*) FROM receipts WHERE app='source'").fetchone()[0] == 1
    assert '1 copied' in menu.backfill_text(job) and '3 not read yet' in menu.backfill_text(job)


def _commands(store, rid):
    """The ids of the commands on a rule's readiness facts (an action with no input is a command, not a page)."""
    return [c['id'] for c in menu.rule_nodes(store, rid)[0].get('commands', [])]


def test_copy_existing_is_one_per_rule_and_only_on_a_live_copy_rule(store, monkeypatch):
    Apps(monkeypatch, scored())
    assert routing.request_backfill(store, ACTOR, 'nope', 1) == 'No such rule.'
    assert 'changed' in routing.request_backfill(store, ACTOR, 'art', 2)
    assert routing.request_backfill(store, ACTOR, 'art', 1) is None
    assert 'already running' in routing.request_backfill(store, ACTOR, 'art', 1)
    assert not menu.offers_backfill(routing.get_ruleset(store, 'art'), jobs.latest(store, 'backfill', 'art'))
    assert 'backfill' not in _commands(store, 'art')
    jobs.run_one(issue)
    rs = routing.get_ruleset(store, 'art')
    assert 'backfill' in _commands(store, 'art')
    store.execute("UPDATE rulesets SET state='Trying' WHERE id='art'")
    assert 'Live' in routing.request_backfill(store, ACTOR, 'art', rs['revision'])
    assert 'backfill' not in _commands(store, 'art')
    # a label rule labels as items arrive: nothing to copy
    store.execute("UPDATE rulesets SET state='Live', target='source' WHERE id='art'")
    store.execute("UPDATE rulesets SET readiness=json_set(readiness, '$.revision', ?) WHERE id='art'", (rs['revision'],))
    assert 'label rule' in routing.request_backfill(store, ACTOR, 'art', rs['revision'])


def test_a_rule_leaving_live_stops_copy_existing(store, monkeypatch):
    apps = Apps(monkeypatch, scored())
    apps.after_each = lambda n: store.execute(
        "UPDATE rulesets SET state='Trying', revision=revision+1 WHERE id='art'") if n == 3 else None
    job = backfill(store)
    assert job['state'] == 'cancelled' and 'no longer Live' in job['error']
    assert len(apps.fetched) == 3 and len(copies(store)) == 3


def test_a_cancelled_or_failing_run_says_why(store, monkeypatch):
    apps = Apps(monkeypatch, scored())
    apps.after_each = lambda n: store.execute("UPDATE jobs SET cancel_requested=1 WHERE kind='backfill'")
    assert backfill(store)['state'] == 'cancelled' and len(copies(store)) == 1
    # a target that drops every copy ends the run after five, not after the archive
    live(store)
    apps.after_each = None
    store.execute("DELETE FROM receipts")
    monkeypatch.setattr(routing, '_call', lambda m, u, t, b=None, c=None, **k:
                        (503, None) if u.endswith('/ingest') else apps.call(m, u, t, b, c, **k))
    job = backfill(store)
    assert job['state'] == 'failed' and 'not taking the copies' in job['error']
    assert len(apps.fetched) == 1 + 5
    # a source that has read nothing, a person with no access to the target
    live(store)
    monkeypatch.setattr(routing, '_call', lambda *a, **k: (409, {'code': 'no_vectors'}))
    assert 'read none' in backfill(store)['error']
    live(store)
    store.execute("DELETE FROM access WHERE app='target'")
    assert 'no access to target' in backfill(store)['error']


def test_a_file_the_target_does_not_take_is_skipped_not_a_failing_target(store, monkeypatch):
    apps = Apps(monkeypatch, scored())
    monkeypatch.setattr(routing, '_call', lambda m, u, t, b=None, c=None, **k:
                        (415, {'error': 'unsupported'}) if u.endswith('/ingest') else apps.call(m, u, t, b, c, **k))
    job = backfill(store)
    assert job['state'] == 'succeeded', job['error']
    assert job['result']['skipped'] == 21 and job['result']['failed'] == 0


def test_the_card_and_the_api_offer_copy_existing(admin):
    con = db.connect()
    seed(con, ADMIN)
    page = admin.get('/_hmc/routing/rule/art').text
    assert '>Copy existing</button>' in page
    assert admin.post('/_hmc/routing/rulesets/art/backfill', data={'revision': 2}).status_code == 409
    assert admin.post('/_hmc/routing/rulesets/art/backfill', data={'revision': 1}, follow_redirects=False).status_code == 303
    assert admin.post('/_hmc/api/routing/rulesets/art/backfill/1', json={}).status_code == 400
    job = jobs.latest(con, 'backfill', 'art')
    assert job['state'] == 'queued' and 'Waiting for its turn' in admin.get('/_hmc/routing/rule/art').text
    assert '>Copy existing</button>' not in admin.get('/_hmc/routing/rule/art').text
    assert admin.post(f"/_hmc/jobs/{job['id']}/cancel", follow_redirects=False).headers['location'] == '/_hmc/routing'
    assert admin.get('/_hmc/api/routing/rulesets/art').json()['values']['backfill'] == 'cancelled'
    assert admin.post('/_hmc/api/routing/rulesets/art/backfill/1', json={}).json()['done'] is True
    con.close()


def test_copy_again_sends_an_undone_copy_from_its_source_item_one_or_all(store, monkeypatch):
    apps = Apps(monkeypatch, scored())
    assert backfill(store)['result']['copied'] == 21
    results, err = routing.undo_rule_copies(store, issue, ACTOR, 'art', 'UNDO')
    assert err is None and routing.rule_copies(store, 'art') == {'delivered': 0, 'pending': 0, 'undone': 21, 'not_copied': 0}
    first = copies(store)[0]
    # the receipt's ↻: from the same source receipt, as the person the copy was made for
    assert backfill_mod.copy_again(store, issue, 'stranger', first['id']) == (404, 'No rule copy to send again.')
    # Undo rule copies stopped the rule, and a stopped rule copies nothing
    assert backfill_mod.copy_again(store, issue, ACTOR, first['id'])[0] == 409
    assert routing.request_again(store, ACTOR, 'art', ['undone']) == 'Copy again needs a Live rule. Start copying first.'
    live(store)
    assert backfill_mod.copy_again(store, issue, ACTOR, first['id']) == (200, 'copied')
    new = copies(store)[-1]
    assert new['parent'] == first['parent'] and new['result'] == 'delivered' and new['rule_id'] == 'art'
    assert apps.fetched[-1] == uri(1)
    assert backfill_mod.copy_again(store, issue, ACTOR, first['id']) == (200, 'already there')
    assert backfill_mod.copy_again(store, issue, ACTOR, new['id'])[0] == 409
    # Copy all again: the filtered list's copies, the newest per source item, as a Copy existing job
    assert routing.request_again(store, ACTOR, 'art', ['undone'], 'nothing-matches') == 'Nothing here to copy again.'
    assert routing.request_again(store, ACTOR, 'art', ['undone']) is None
    assert routing.request_again(store, ACTOR, 'art', ['undone']) == 'Copy existing is already running for this rule.'
    assert jobs.run_one(issue)
    job = jobs.latest(store, 'backfill', 'art')
    assert job['state'] == 'succeeded', job['error']
    assert job['result']['again'] == 21 and job['result']['copied'] == 20 and job['result']['had'] == 1
    assert routing.rule_copies(store, 'art')['delivered'] == 21
    # Undo all: the delivered copies the filters match; the rule keeps running
    assert routing.undo_shown(store, issue, ACTOR, 'art') == (21, 21)
    assert routing.get_ruleset(store, 'art')['state'] == 'Live'


def test_the_card_links_its_copies_and_the_list_copies_again(admin, monkeypatch):
    con = db.connect()
    seed(con, ADMIN)
    Apps(monkeypatch, scored(3, range(1, 4)))
    assert routing.request_backfill(con, ADMIN, 'art', 1) is None and jobs.run_one(issue)
    routing.undo_rule_copies(con, issue, ADMIN, 'art', 'UNDO')
    live(con)
    page = admin.get('/_hmc/routing/rule/art').text
    assert 'href="/_hmc/routing/activity?rule=art&amp;result=undone">3 undone</a>' in page
    shown = admin.get('/_hmc/routing/activity?rule=art&result=undone').text
    assert shown.count('Copy to target again</button>') == 3 and 'Copy all again</button>' in shown
    assert 'Undo all</button>' not in shown
    rid = copies(con)[0]['id']
    back = '/_hmc/routing/activity?rule=art&result=undone'
    r = admin.post(f'/_hmc/receipts/{rid}/again', data={'back': back}, follow_redirects=False)
    assert r.status_code == 303 and r.headers['location'] == back + '&m=again'
    # a back that leaves the receipts list is not followed
    r = admin.post(f'/_hmc/receipts/{rid}/again', data={'back': 'https://elsewhere.invalid/'}, follow_redirects=False)
    assert r.headers['location'] == '/_hmc/routing/activity?m=again'
    r = admin.post('/_hmc/routing/rulesets/art/again', data={'result': 'undone', 'q': ''}, follow_redirects=False)
    assert r.status_code == 303 and jobs.latest(con, 'backfill', 'art')['payload']['receipts']
    assert admin.post('/_hmc/routing/rulesets/art/undo_shown', data={}).status_code == 400
    con.close()


def test_activity_copies_all_the_filters_show_by_their_rule(admin, monkeypatch):
    """Activity's Copy all: the filtered list's rule copies, one Copy existing job per rule."""
    con = db.connect()
    seed(con, ADMIN)
    Apps(monkeypatch, scored(3, range(1, 4)))
    assert routing.request_backfill(con, ADMIN, 'art', 1) is None and jobs.run_one(issue)
    routing.undo_rule_copies(con, issue, ADMIN, 'art', 'UNDO')
    first = copies(con)[0]
    item = con.execute('SELECT uri FROM receipts WHERE id=?', (first['parent'],)).fetchone()[0]
    shown = admin.get('/_hmc/routing/activity?result=undone').text
    assert 'class="hmc-filters__end"' in shown and 'Copy all again</button>' in shown
    # a stopped rule queues nothing and says why
    r = admin.post('/_hmc/routing/activity/again', data={'result': 'undone'}, follow_redirects=False)
    assert r.status_code == 409 and 'art: not Live' in r.text
    live(con)
    # File content narrows it: only the copy of the item the source's search found
    monkeypatch.setattr(routing, 'search', lambda *a, **k: iter([{
        'app': 'source', 'label': 'Source', 'status': 'ok', 'partial': False,
        'rows': [{'from': {'app': 'source', 'uri': item}}]}]))
    back = '/_hmc/routing/activity?result=undone&text=IBAN'
    r = admin.post('/_hmc/routing/activity/again', data={'result': 'undone', 'text': 'IBAN', 'back': back},
                   follow_redirects=False)
    assert r.status_code == 303 and r.headers['location'] == back + '&m=again_all'
    assert jobs.latest(con, 'backfill', 'art')['payload']['receipts'] == [first['id']]
    # the JSON twin: the same filters in the query; the job is still running, so nothing queues
    r = admin.post('/_hmc/api/receipts/again', params={'result': 'undone'})
    assert r.status_code == 409 and r.json()['skipped'] == 'art: Copy existing is already running'
    con.close()

