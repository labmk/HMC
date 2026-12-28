"""Synthetic rule journey, with arithmetic checked against explicit pool counts.

No deployed app, external benchmark, model runtime or person's data is used.
"""
import json
import sqlite3
import time

import pytest

from app import config, db, jobs, measure, routing

ACTOR = 'synthetic'
MODEL = 'synthetic-model'


def sha(i):
    return f'{i:064x}'


def basis(rid='art', model=MODEL):
    return {rid: {'model': model, 'method': 'zero-shot', 'scales': {}}}


def item(app, i, score, identity=None):
    return {'from': {'app': app, 'uri': f'hm://{app}/photo/{i}', 'label': f'Synthetic {i}'},
            'sha256': sha(i if identity is None else identity), 'scores': {'art': score}}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA', tmp_path)
    db.init()
    con = db.connect()
    seed(con)
    yield con
    con.close()


def seed(con):
    for app in ('source', 'target', 'stress'):
        doc = {'classify': 'classify', 'resolve': 'resolve', 'ingest': {'url': 'ingest', 'accepts': ['image/*']}}
        con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                    "VALUES (?,?,?,?,?,'enrolled','{}',0)",
                    (app, app, f'http://{app}.invalid/', '/' + app, json.dumps(doc)))
        con.execute("INSERT INTO access(app,handle,level,at) VALUES (?,?,'user',0)", (app, ACTOR))
    assert routing.save_ruleset(con, ACTOR, {'id': 'art', 'source': 'source', 'target': 'target',
                                           'prompts': ['synthetic painting']}) is None


@pytest.fixture
def pools(monkeypatch):
    values = {
        'source': [item('source', i, .8 if i % 2 else .9) for i in range(1, 21)]
                  + [item('source', i, .85 if i == 21 else .1) for i in range(21, 41)],
        'target': [item('target', i, .8 if i % 2 else .9) for i in range(1, 21)],
        'stress': [item('stress', i, .2, identity=1000+i) for i in range(1, 7)]}
    calls = []
    def call(method, url, token, body=None, ctype=None, **kwargs):
        app = url.split('//', 1)[1].split('.', 1)[0]
        if method == 'DELETE':
            return 204, None
        assert token == 'synthetic-governor'
        request = json.loads(body)
        calls.append((app, request, kwargs.get('timeout')))
        if not request.get('all'):
            return 200, {'model': MODEL, 'basis': request.get('basis', basis()), 'scores': {'art': .99}}
        after = int(request.get('after') or 0)
        selected = [i for i in values[app] if int(i['from']['uri'].rsplit('/', 1)[1]) > after]
        # Small pages exercise basis relay and multi-page identity collection.
        page = selected[:7]
        return 200, {'model': MODEL, 'basis': request.get('basis', basis()), 'items': page,
                     'next': page[-1]['from']['uri'].rsplit('/', 1)[1] if len(selected) > 7 else None,
                     'total': len(values[app]), 'scored': len(values[app]), 'missing': 0}
    monkeypatch.setattr(routing, '_call', call)
    return values, calls


def issue(_):
    return 'synthetic-governor'


def measured(store):
    jid = routing.request_measure(store, ACTOR, 'art')
    assert jobs.run_one(issue)
    job = jobs.get(store, jid)
    assert job['state'] == 'succeeded', job
    return job, routing.get_ruleset(store, 'art')


def test_worker_uses_source_prevalence_one_basis_and_waits_for_explicit_start(store, pools):
    job, rs = measured(store)
    result = job['result']
    assert rs['state'] == 'Trying' and rs['ready']
    assert result['source_count'] == 40 and result['source_positive'] == 20
    assert result['prevalence'] == .5 and result['threshold'] == .8 and result['recall'] == 1
    assert result['would_copy'] == 1 and result['preview'][0]['uri'] == 'hm://source/photo/21'
    estimates = {e['name']: e for e in result['estimates']}
    assert estimates['source']['precision'] == pytest.approx(1 / 1.05)
    assert estimates['stress']['precision'] == 1
    assert all(request.get('basis') == result['basis'] for _, request, _ in pools[1][1:])
    assert all(0 < timeout <= 30 for _, _, timeout in pools[1])
    assert not measure.sample_path(job['id']).exists()
    assert routing.start_copying(store, ACTOR, 'art', rs['revision'] - 1, job['id'])
    assert routing.start_copying(store, ACTOR, 'art', rs['revision'], 'obsolete')
    assert routing.start_copying(store, ACTOR, 'art', rs['revision'], job['id']) is None
    assert routing.get_ruleset(store, 'art')['state'] == 'Live'


def test_table_includes_ties_and_checks_both_precisions_at_one_threshold():
    rows = [(1., 1, 0, 0), (.9, 1, 0, 1), (.8, 2, 1, 0)]
    out = measure.choose_threshold(rows, {'positive': 4, 'source': 4, 'stress': 4}, .5)
    assert out['threshold'] == 1 and out['recall'] == .25
    assert all(e['precision'] == 1 for e in out['estimates'])
    with pytest.raises(jobs.Failure, match='No threshold'):
        measure.choose_threshold([(.5, 2, 1, 1)], {'positive': 2, 'source': 2, 'stress': 2}, .01)
    for pi in (0, 1):
        with pytest.raises(jobs.Failure, match='prevalence'):
            measure.choose_threshold(rows, {'positive': 4, 'source': 4, 'stress': 4}, pi)


@pytest.mark.parametrize('failure', ['missing', 'empty', 'model', 'basis', 'no-overlap', 'no-stress'])
def test_incomplete_or_incomparable_pools_cannot_certify(store, pools, monkeypatch, failure):
    original = routing._call
    if failure == 'no-overlap':
        for row in pools[0]['target']:
            row['sha256'] = sha(int(row['sha256'], 16) + 500)
    if failure == 'no-stress':
        store.execute("DELETE FROM apps WHERE app='stress'")
    def broken(*args, **kwargs):
        st, rep = original(*args, **kwargs)
        if 'target.invalid' in args[1]:
            if failure == 'missing':
                rep.update(missing=1, total=rep['scored']+1)
            elif failure == 'empty':
                return 409, {'code': 'no_vectors'}
            elif failure == 'model':
                rep['model'] = 'changed-model'
            elif failure == 'basis':
                rep['basis'] = basis(model='changed-model')
        return st, rep
    monkeypatch.setattr(routing, '_call', broken)
    jid = routing.request_measure(store, ACTOR, 'art')
    jobs.run_one(issue)
    assert jobs.get(store, jid)['state'] == 'failed'
    assert not routing.get_ruleset(store, 'art')['ready']
    assert routing.get_ruleset(store, 'art')['state'] == 'Trying'


def test_examples_and_wrong_labels_do_not_become_positives(store, pools):
    rs = routing.get_ruleset(store, 'art')
    routing.save_ruleset(store, ACTOR, {**rs, 'examples': ['hm://target/photo/1']})
    store.execute("INSERT INTO rule_corrections(receipt,rule_id,sha256,source_uri,actor,at) VALUES (1,'art',?,?,?,0)",
                  (sha(2), 'hm://source/photo/2', ACTOR))
    pools[0]['source'][1]['scores']['art'] = .1
    job, rs = measured(store)
    assert job['result']['counts']['positive'] == 18
    assert job['result']['source_count'] == 39
    assert job['result']['source_positive'] == 18


def test_receipt_links_establish_identity_when_destination_rewrites_bytes(store, pools):
    pools[0]['target'][0]['sha256'] = sha(501)
    parent = store.execute("INSERT INTO receipts(at,handle,app,uri,via,result) VALUES (0,?,'source','hm://source/photo/1','ui','added')",
                           (ACTOR,)).lastrowid
    store.execute("INSERT INTO receipts(parent,at,handle,app,uri,via,result) VALUES (?,0,?,'target','hm://target/photo/1','auto','delivered')",
                  (parent, ACTOR))
    job, _ = measured(store)
    assert job['result']['source_positive'] == 20


@pytest.mark.parametrize('action', ['cancel', 'edit', 'stop', 'deadline'])
def test_requests_discard_cancelled_stale_and_stopped_results(store, pools, monkeypatch, action):
    jid = routing.request_measure(store, ACTOR, 'art')
    original = routing._call
    invoked = False
    def interrupt(*args, **kwargs):
        nonlocal invoked
        rep = original(*args, **kwargs)
        if not invoked:
            invoked = True
            if action == 'cancel':
                jobs.cancel(store, ACTOR, jid)
            elif action == 'edit':
                routing.save_ruleset(store, ACTOR, {**routing.get_ruleset(store, 'art'), 'prompts': ['a sculpture']})
            elif action == 'stop':
                routing.toggle_ruleset(store, ACTOR, 'art', False)
            else:
                monkeypatch.setattr(jobs.time, 'monotonic', lambda: float('inf'))
        return rep
    monkeypatch.setattr(routing, '_call', interrupt)
    jobs.run_one(issue)
    assert jobs.get(store, jid)['state'] in ('cancelled', 'failed')
    assert not routing.get_ruleset(store, 'art')['ready']


def test_latest_request_debounces_and_restart_preserves_queued_work(store):
    first = routing.request_measure(store, ACTOR, 'art')
    second = routing.request_measure(store, ACTOR, 'art')
    assert jobs.get(store, first)['state'] == 'cancelled'
    store.execute("UPDATE jobs SET state='running' WHERE id=?", (second,))
    third = routing.request_measure(store, ACTOR, 'art')
    jobs.sweep_interrupted(store)
    assert jobs.get(store, second)['state'] == 'cancelled'
    assert jobs.get(store, third)['state'] == 'queued'
    store.execute("UPDATE jobs SET state='running' WHERE id=?", (third,))
    jobs.sweep_interrupted(store)
    assert jobs.get(store, third)['state'] == 'failed'
    assert routing.get_ruleset(store, 'art')['state'] == 'Trying'


def copy_receipt(con, i, measurement, result='delivered'):
    parent = con.execute("INSERT INTO receipts(at,handle,sha256,app,uri,via,result) VALUES (0,?,?,'source',?,'ui','added')",
                         (ACTOR, sha(100+i), f'hm://source/photo/{100+i}')).lastrowid
    return con.execute("INSERT INTO receipts(parent,at,handle,sha256,app,uri,via,result,rule_id,measurement_id) "
                       "VALUES (?,0,?,?,'target',?,'auto',?,'art',?)",
                       (parent, ACTOR, sha(100+i), f'hm://target/photo/{100+i}', result, measurement)).lastrowid


def test_wrong_is_authorized_persistent_retryable_and_pauses_three_of_twenty(store, pools, monkeypatch):
    job, rs = measured(store)
    routing.start_copying(store, ACTOR, 'art', rs['revision'], job['id'])
    ids = [copy_receipt(store, i, job['id']) for i in range(3)]
    assert routing.wrong_copy(store, issue, 'stranger', ids[0])[0] == 404
    original = routing._call
    monkeypatch.setattr(routing, '_call', lambda *a, **k: (403, None))
    assert routing.wrong_copy(store, issue, ACTOR, ids[0])[0] == 403
    assert store.execute('SELECT undo_error FROM rule_corrections WHERE receipt=?', (ids[0],)).fetchone()[0]
    monkeypatch.setattr(routing, '_call', original)
    assert routing.wrong_copy(store, issue, ACTOR, ids[0])[0] == 200
    assert routing.wrong_copy(store, issue, ACTOR, ids[0])[0] == 200
    assert routing.get_ruleset(store, 'art')['state'] == 'Live'
    for rid in ids[1:]:
        assert routing.wrong_copy(store, issue, ACTOR, rid)[0] == 200
    paused = routing.get_ruleset(store, 'art')
    assert paused['state'] == 'Trying' and not paused['ready']
    assert 'Wrong' in paused['readiness']['stale']
    assert store.execute('SELECT count(*) FROM rule_corrections').fetchone()[0] == 3
    assert jobs.latest(store, 'measure', 'art')['state'] == 'queued'


def test_wrong_excludes_old_measurements_duplicates_and_older_copies(store, pools):
    job, rs = measured(store)
    routing.start_copying(store, ACTOR, 'art', rs['revision'], job['id'])
    old = [copy_receipt(store, i, 'older-measurement') for i in range(3)]
    for rid in old:
        routing.wrong_copy(store, issue, ACTOR, rid)
    duplicate = copy_receipt(store, 9, job['id'], 'duplicate')
    assert routing.wrong_copy(store, issue, ACTOR, duplicate)[0] == 409
    recent = [copy_receipt(store, i+20, job['id']) for i in range(22)]
    for rid in recent[:3]:
        routing.wrong_copy(store, issue, ACTOR, rid)
    assert routing.get_ruleset(store, 'art')['state'] == 'Live'


def test_undo_only_attributable_new_copies_and_stop_remains_stopped(store, pools):
    job, _ = measured(store)
    new = copy_receipt(store, 1, job['id'])
    duplicate = copy_receipt(store, 2, job['id'], 'duplicate')
    legacy = copy_receipt(store, 3, None)
    store.execute('UPDATE receipts SET rule_id=NULL WHERE id=?', (legacy,))
    sp = routing.spool(store, ACTOR, 'queued.jpg', 'image/jpeg', b'synthetic pending copy')
    pending = store.execute("INSERT INTO receipts(at,handle,app,via,result,rule_id,measurement_id,spool) "
                            "VALUES (0,?,'target','auto','pending','art',?,?)", (ACTOR, job['id'], sp['id'])).lastrowid
    assert routing.undo_rule_copies(store, issue, ACTOR, 'art', '')[1]
    results, err = routing.undo_rule_copies(store, issue, ACTOR, 'art', 'UNDO')
    assert not err and [r['receipt'] for r in results] == [new]
    assert store.execute('SELECT result FROM receipts WHERE id=?', (duplicate,)).fetchone()[0] == 'duplicate'
    assert store.execute('SELECT result FROM receipts WHERE id=?', (legacy,)).fetchone()[0] == 'delivered'
    assert store.execute('SELECT result FROM receipts WHERE id=?', (pending,)).fetchone()[0] == 'refused'
    assert not (routing.spool_dir() / sp['id']).exists()
    assert routing.get_ruleset(store, 'art')['state'] == 'Stopped'
    assert routing.request_measure(store, ACTOR, 'art', automatic=True) is None


def test_fallback_requires_failed_current_job_complete_coverage_and_basis(store, pools):
    job, rs = measured(store)
    record = job['result']
    assert routing.import_readiness(store, ACTOR, record)
    store.execute("UPDATE jobs SET state='failed', error='Synthetic integrated failure' WHERE id=?", (job['id'],))
    assert routing.import_readiness(store, ACTOR, {**record, 'basis': {}})
    assert routing.import_readiness(store, ACTOR, {**record, 'threshold': float('nan')})
    assert routing.import_readiness(store, ACTOR, {**record, 'source_positive': 0})
    assert routing.import_readiness(store, ACTOR, record) is None
    assert routing.get_ruleset(store, 'art')['state'] == 'Trying'
    assert routing.start_copying(store, ACTOR, 'art', rs['revision'], job['id']) is None


def test_migration_maps_legacy_enablement_and_readiness_without_repeating(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA', tmp_path)
    con = sqlite3.connect(tmp_path / 'legacy.sqlite', isolation_level=None)
    con.row_factory = sqlite3.Row
    for statement in routing.SCHEMA:
        con.execute(statement)
    record = {'threshold': .5, 'estimates': [{'precision': .99}, {'precision': .99}]}
    for rid, enabled, readiness in [('live', 1, record), ('trying', 1, None), ('stopped', 0, record)]:
        con.execute("INSERT INTO rulesets(id,label,source,target,threshold,enabled,readiness) VALUES (?,?,'source','target',.5,?,?)",
                    (rid, rid, enabled, json.dumps(readiness) if readiness else None))
    routing.init(con)
    assert dict(con.execute('SELECT id,state FROM rulesets')) == {'live': 'Live', 'trying': 'Trying', 'stopped': 'Stopped'}
    con.execute("UPDATE rulesets SET state='Stopped' WHERE id='live'")
    routing.init(con)
    assert con.execute("SELECT state FROM rulesets WHERE id='live'").fetchone()[0] == 'Stopped'
    con.close()


def test_web_create_measure_start_wrong_pause_measure_stop_and_undo(admin, pools, monkeypatch):
    from app import web
    monkeypatch.setattr(web, '_issue', issue)
    con = db.connect()
    seed(con)
    con.execute("DELETE FROM rulesets WHERE id='art'")
    response = admin.put('/_hmc/api/routing/rulesets/art', json={
        'source': 'source', 'target': 'target', 'prompts': ['synthetic painting']})
    assert response.status_code == 200 and response.json()['state'] == 'Trying'
    revision = response.json()['revision']
    assert 'Fallback import' not in admin.get('/_hmc/routing').text
    assert admin.post('/_hmc/routing/rulesets/art/start', data={
        'revision': revision, 'measurement': 'missing'}).status_code == 409
    assert admin.post('/_hmc/routing/rulesets/art/measure', data={'revision': revision}, follow_redirects=False).status_code == 303
    job = jobs.latest(con, 'measure', 'art')
    assert admin.get('/_hmc/api/jobs/' + job['id']).json()['state'] == 'queued'
    assert 'Waiting for its turn' in admin.get('/_hmc/routing/rule/art').text
    jobs.run_one(issue)
    rs = routing.get_ruleset(con, 'art')
    page = admin.get('/_hmc/routing/rule/art').text
    assert '>Start copying</button>' in page and 'Would copy' in page
    assert admin.post('/_hmc/routing/rulesets/art/start', data={
        'revision': revision, 'measurement': job['id']}).status_code == 409
    assert admin.post('/_hmc/routing/rulesets/art/start', data={
        'revision': rs['revision'], 'measurement': job['id']}, follow_redirects=False).status_code == 303
    for i in range(3):
        rid = copy_receipt(con, i, job['id'])
        assert admin.post(f'/_hmc/receipts/{rid}/wrong', follow_redirects=False).status_code == 303
    assert routing.get_ruleset(con, 'art')['state'] == 'Trying'
    jobs.run_one(issue)
    rs = routing.get_ruleset(con, 'art')
    assert rs['ready'] and rs['state'] == 'Trying'
    assert admin.post('/_hmc/routing/rulesets/art/stop', data={'revision': rs['revision']}, follow_redirects=False).status_code == 303
    assert admin.post('/_hmc/routing/rulesets/art/undo', data={'confirm': ''}).status_code == 409
    assert admin.post('/_hmc/api/routing/rulesets/art/undo', json={'confirm': ''}).status_code == 409
    assert admin.post('/_hmc/api/routing/rulesets/nope/undo', json={'confirm': 'UNDO'}).status_code == 404
    assert admin.post('/_hmc/routing/rulesets/art/undo', data={'confirm': 'UNDO'}).status_code == 200
    assert routing.get_ruleset(con, 'art')['state'] == 'Stopped'
    assert 'results' in admin.post('/_hmc/api/routing/rulesets/art/undo', json={'confirm': 'UNDO'}).json()
    con.close()


def test_measure_controls_are_admin_only_and_fallback_reports_failed_job(admin, pools, monkeypatch):
    from conftest import ADMIN
    con = db.connect()
    seed(con)
    jid = routing.request_measure(con, ACTOR, 'art')
    con.execute("UPDATE jobs SET state='failed', error='Synthetic failure' WHERE id=?", (jid,))
    page = admin.get('/_hmc/routing').text + admin.get('/_hmc/routing/rule/art').text
    assert 'Fallback import' in page and 'Synthetic failure' in page
    con.execute('UPDATE users SET is_admin=0 WHERE handle=?', (ADMIN,))
    assert admin.get('/_hmc/api/jobs/' + jid).status_code == 404
    for action in ('measure', 'start', 'stop', 'undo'):
        assert admin.post('/_hmc/routing/rulesets/art/' + action).status_code == 404
    assert admin.post('/_hmc/jobs/' + jid + '/cancel').status_code == 404
    con.close()


def test_job_errors_never_persist_upstream_credentials(store, monkeypatch):
    def failure(*args, **kwargs):
        raise ValueError('synthetic-private-password-in-an-upstream-exception')
    monkeypatch.setattr(routing, '_call', failure)
    jid = routing.request_measure(store, ACTOR, 'art')
    jobs.run_one(issue)
    job = jobs.get(store, jid)
    assert job['state'] == 'failed' and 'synthetic-private' not in json.dumps(job)
    with pytest.raises(ValueError, match='payload'):
        jobs.enqueue(store, 'measure', 'art', ACTOR, {'revision': 1, 'token': 'synthetic'})


def test_live_single_calls_reuse_basis_attribute_copy_and_stop_pending_retries(store, pools, monkeypatch):
    job, rs = measured(store)
    routing.start_copying(store, ACTOR, 'art', rs['revision'], job['id'])
    original = routing._call
    serial = iter(range(2000, 2100))
    def deliver(method, url, token, body=None, ctype=None, **kwargs):
        if url.endswith('/ingest'):
            app = url.split('//', 1)[1].split('.', 1)[0]
            return 201, {'from': {'app': app, 'uri': f'hm://{app}/photo/{next(serial)}', 'label': 'Synthetic upload'}}
        return original(method, url, token, body, ctype, **kwargs)
    monkeypatch.setattr(routing, '_call', deliver)
    sp = routing.spool(store, ACTOR, 'synthetic.jpg', 'image/jpeg', b'synthetic image')
    [parent] = routing.send(store, issue, ACTOR, sp['id'], [{'app': 'source'}])
    copy = dict(store.execute('SELECT * FROM receipts WHERE parent=?', (parent,)).fetchone())
    assert copy['rule_id'] == 'art' and copy['measurement_id'] == job['id']
    assert pools[1][-1][1]['basis'] == rs['readiness']['basis']
    assert routing.wrong_copy(store, issue, ACTOR, copy['id'])[0] == 200
    routing.toggle_ruleset(store, ACTOR, 'art', False)
    store.execute("UPDATE receipts SET result='pending' WHERE id=?", (copy['id'],))
    monkeypatch.setattr(routing, '_call', lambda *a, **k: pytest.fail('Stopped must not call classify'))
    assert routing.attempt(store, issue, copy['id']) == 'refused'
    assert routing.auto_route(store, issue, parent) == []


def test_revision_guard_and_stale_preview_are_atomic_domain_decisions(store, pools):
    job, rs = measured(store)
    assert routing.rule_views(store)[0]['preview']
    assert routing.transition(store, ACTOR, 'art', 'measure', rs['revision']) is None
    assert routing.transition(store, ACTOR, 'art', 'stop', rs['revision'])
    assert routing.get_ruleset(store, 'art')['state'] == 'Trying'
    assert routing.rule_views(store)[0]['preview'] == []
    assert jobs.latest(store, 'measure', 'art')['state'] == 'queued'


@pytest.mark.parametrize('status', [200, 201])
def test_stop_during_a_new_copy_compensates_but_does_not_delete_duplicates(store, pools, monkeypatch, status):
    job, rs = measured(store)
    routing.start_copying(store, ACTOR, 'art', rs['revision'], job['id'])
    calls = []
    def stop_during_ingest(method, url, token, body=None, ctype=None, **kw):
        calls.append(method)
        if method == 'DELETE':
            return 204, None
        routing.toggle_ruleset(store, ACTOR, 'art', False)
        return status, {'from': {'app': 'target', 'uri': 'hm://target/photo/new', 'label': 'Synthetic'}}
    monkeypatch.setattr(routing, '_call', stop_during_ingest)
    sp = routing.spool(store, ACTOR, 'synthetic.jpg', 'image/jpeg', b'synthetic bytes')
    parent = store.execute("INSERT INTO receipts(at,handle,app,uri,via,result) VALUES (0,?,'source','hm://source/photo/100','ui','added')",
                           (ACTOR,)).lastrowid
    [rid] = routing.send(store, issue, ACTOR, sp['id'], [{'app': 'target', 'rule_id': 'art', 'measurement_id': job['id']}],
                         via='auto', parent=parent)
    assert calls == (['POST', 'DELETE'] if status == 201 else ['POST'])
    assert store.execute('SELECT result FROM receipts WHERE id=?', (rid,)).fetchone()[0] == ('undone' if status == 201 else 'duplicate')


def test_classify_transport_bounds_real_http_replies_and_error_bodies():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            body = json.dumps({'error' if self.path == '/error' else 'ok': True}).encode()
            self.send_response(409 if self.path == '/error' else 200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f'http://127.0.0.1:{server.server_port}'
        assert routing._call('GET', url, 'synthetic', timeout=1, max_reply=100) == (200, {'ok': True})
        assert routing._call('GET', url + '/error', 'synthetic', timeout=1, max_reply=100) == (409, {'error': True})
        assert routing._call('GET', url, 'synthetic', timeout=1, max_reply=2)[0] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_fallback_upload_larger_than_old_limit_and_rejects_oversize(admin, pools):
    con = db.connect()
    seed(con)
    job, _ = measured(con)
    con.execute("UPDATE jobs SET state='failed',error='Synthetic failure' WHERE id=?", (job['id'],))
    record = {**job['result'], 'padding': 'synthetic' * 9000}
    raw = json.dumps(record).encode()
    assert len(raw) > 65536
    result = admin.post('/_hmc/routing/readiness', files={'file': ('readiness.json', raw, 'application/json')}, follow_redirects=False)
    assert result.status_code == 303
    assert routing.get_ruleset(con, 'art')['readiness']['fallback']
    result = admin.post('/_hmc/routing/readiness', files={'file': ('large.json', b' ' * (2 * 1024 * 1024 + 1), 'application/json')})
    assert result.status_code == 400 and 'exceeds 2 MiB' in result.text
    con.close()


@pytest.mark.parametrize('code,state', [('no_vectors', 'Live'), (None, 'Live'), ('basis_model_mismatch', 'Trying')])
def test_only_a_changed_model_stops_a_live_rule(store, pools, monkeypatch, code, state):
    job, rs = measured(store)
    routing.start_copying(store, ACTOR, 'art', rs['revision'], job['id'])
    original = routing._call
    def deliver(method, url, token, body=None, ctype=None, **kwargs):
        if url.endswith('/ingest'):
            return 201, {'from': {'app': 'source', 'uri': 'hm://source/photo/3001', 'label': 'Synthetic upload'}}
        if url.endswith('/classify'):
            return 409, ({'error': 'synthetic', 'code': code} if code else {'error': 'synthetic'})
        return original(method, url, token, body, ctype, **kwargs)
    monkeypatch.setattr(routing, '_call', deliver)
    sp = routing.spool(store, ACTOR, 'synthetic.jpg', 'image/jpeg', b'synthetic image 409')
    routing.send(store, issue, ACTOR, sp['id'], [{'app': 'source'}])
    assert routing.get_ruleset(store, 'art')['state'] == state


def hidden_food(monkeypatch, pools):
    """Identity sees 2 of 100 source items in the destination; 38 more belong there unlinked."""
    values, _ = pools
    values['source'] = ([item('source', i, .9) for i in range(1, 41)]
                        + [item('source', i, .1) for i in range(41, 101)])
    values['target'] = [item('target', i, .9, identity=i if i <= 2 else 500 + i) for i in range(1, 21)]
    return values


def label_all(store, food=range(1, 41)):
    for s in routing.label_sample(store, 'art'):
        n = int(s['uri'].rsplit('/', 1)[1])
        assert routing.set_label(store, ACTOR, 'art', s['uri'], n in food)


def test_a_labelled_sample_finds_what_identity_cannot_see(store, pools, monkeypatch):
    hidden_food(monkeypatch, pools)
    jid = routing.request_measure(store, ACTOR, 'art')
    jobs.run_one(issue)
    # Identity alone: 2 % prevalence, and 38 unlinked matches read as false copies.
    assert jobs.get(store, jid)['state'] == 'failed'
    sample = routing.label_sample(store, 'art')
    assert len(sample) == 98 and all(s['belongs'] is None for s in sample)
    assert routing.set_label(store, ACTOR, 'art', 'hm://source/photo/1', True) is False  # linked, not drawn
    label_all(store)
    job, rs = measured(store)
    result = job['result']
    assert result['labels'] == {'sample': 98, 'labelled': 98, 'belongs': 38, 'used': True, 'min': measure.LABEL_MIN}
    assert result['prevalence'] == pytest.approx(.4) and result['threshold'] == .9 and rs['ready']


def test_a_partial_sample_corrects_the_unlabelled_rest(store, pools, monkeypatch):
    hidden_food(monkeypatch, pools)
    monkeypatch.setattr(measure, 'LABEL_SAMPLE', 49)
    routing.request_measure(store, ACTOR, 'art')
    jobs.run_one(issue)
    label_all(store)
    job, _ = measured(store)
    labels = job['result']['labels']
    share = labels['belongs'] / 49
    assert labels['labelled'] == 49 and 0 < labels['belongs'] < 38
    assert job['result']['prevalence'] == pytest.approx((2 + share * 98) / 100)
    # The unlabelled matches are expected positives, not false copies.
    assert {e['name']: e['precision'] for e in job['result']['estimates']}['source'] >= routing.READY_PRECISION


def test_too_few_labels_do_not_count_and_a_new_pair_of_apps_clears_them(store, pools, monkeypatch):
    hidden_food(monkeypatch, pools)
    routing.request_measure(store, ACTOR, 'art')
    jobs.run_one(issue)
    for s in routing.label_sample(store, 'art')[:measure.LABEL_MIN - 1]:
        routing.set_label(store, ACTOR, 'art', s['uri'], True)
    jid = routing.request_measure(store, ACTOR, 'art')
    jobs.run_one(issue)
    assert jobs.get(store, jid)['state'] == 'failed'
    store.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                  "VALUES ('other','other','http://other.invalid/','/other','{}','enrolled','{}',0)")
    assert routing.save_ruleset(store, ACTOR, {'id': 'art', 'source': 'source', 'target': 'other',
                                               'prompts': ['synthetic painting']}) is None
    assert routing.label_sample(store, 'art') == []
    assert store.execute("SELECT count(*) FROM rule_labels").fetchone()[0] == 0


def test_web_label_page_shows_the_picture_and_takes_answers(admin, pools, monkeypatch):
    from app import web
    from conftest import ADMIN
    monkeypatch.setattr(web, '_issue', issue)
    con = db.connect()
    seed(con)
    con.execute("INSERT OR IGNORE INTO access(app,handle,level,at) VALUES ('source',?,'user',0)", (ADMIN,))
    hidden_food(monkeypatch, pools)
    call = routing._call
    def resolving(method, url, token, body=None, ctype=None, **kwargs):
        if method == 'GET' and '/resolve?uri=' in url:
            n = url.rsplit('%2F', 1)[1]
            return 200, {'uri': f'hm://source/photo/{n}', 'label': f'Synthetic {n}', 'url': f'#meme/{n}',
                         'kind': 'photo', 'thumb': f'api/memes/{n}/thumbnail'}
        return call(method, url, token, body, ctype, **kwargs)
    monkeypatch.setattr(routing, '_call', resolving)
    assert 'Label a sample' not in admin.get('/_hmc/routing/rule/art').text
    routing.request_measure(con, ACTOR, 'art')
    jobs.run_one(issue)
    assert 'Label a sample</a> <span class="num">0 / 98</span>' in admin.get('/_hmc/routing/rule/art').text
    first = routing.label_sample(con, 'art')[0]
    n = first['uri'].rsplit('/', 1)[1]
    page = admin.get('/_hmc/routing/rulesets/art/label').text
    assert f'src="/source/api/memes/{n}/thumbnail"' in page and '0 / 98' in page
    r = admin.post('/_hmc/routing/rulesets/art/label', data={'uri': first['uri'], 'belongs': '1'},
                   follow_redirects=False)
    assert r.status_code == 303 and r.headers['location'] == '/_hmc/routing/rulesets/art/label'
    page = admin.get('/_hmc/routing/rulesets/art/label').text
    assert '1 / 98' in page and 'Answered <span class="num">1</span>' in page
    assert admin.post('/_hmc/routing/rulesets/art/label', data={'uri': 'hm://source/photo/1', 'belongs': '1'}).status_code == 404
    admin.post('/_hmc/routing/rulesets/art/label', data={'uri': first['uri'], 'belongs': '0'})
    assert routing.label_sample(con, 'art')[0]['belongs'] == 0
    got = admin.get('/_hmc/api/routing/rulesets/art/label').json()                # HMC#554, the same as JSON
    assert len(got['sample']) == 98 and got['label_min'] > 0 and got['next']['uri'] != first['uri'] and got['next']['seen']['label']
    got = admin.put('/_hmc/api/routing/rulesets/art/label', json={'uri': first['uri'], 'belongs': True}).json()
    assert got['sample'][0]['belongs'] == 1
    assert admin.put('/_hmc/api/routing/rulesets/art/label', json={'uri': 'hm://source/photo/1', 'belongs': True}).status_code == 404
    assert admin.put('/_hmc/api/routing/rulesets/art/label', json={'uri': first['uri'], 'belongs': 'yes'}).status_code == 400
    con.execute('UPDATE users SET is_admin=0 WHERE handle=?', (ADMIN,))
    assert admin.get('/_hmc/routing/rulesets/art/label').status_code == 404
    assert admin.get('/_hmc/api/routing/rulesets/art/label').status_code == 404
    con.close()


def test_resolve_keeps_only_a_relative_picture(store, monkeypatch):
    for thumb, kept in (('api/memes/3/thumbnail', '/source/api/memes/3/thumbnail'), ('https://x.invalid/p', None),
                        ('/etc/p', None), ('../p', None), ('a/../../p', None), (7, None)):
        monkeypatch.setattr(routing, '_call', lambda *a, **k: (200, {'url': '#m', 'label': 'x', 'thumb': thumb}))
        st, body = routing.resolve(store, issue, ACTOR, 'hm://source/photo/3')
        assert st == 200 and body.get('thumb') == kept


def test_api_job_cancel_and_receipt_wrong(admin, pools, monkeypatch):
    """HMC#554: the job page's Cancel and the receipt's Wrong as JSON, for a native app."""
    from app import web
    from conftest import ADMIN
    monkeypatch.setattr(web, '_issue', issue)
    con = db.connect()
    seed(con)
    jid = routing.request_measure(con, ACTOR, 'art')
    r = admin.post('/_hmc/api/jobs/' + jid + '/cancel')
    assert r.status_code == 200 and r.json()['state'] == 'cancelled'
    assert admin.post('/_hmc/api/jobs/nope/cancel').status_code == 404
    rid = copy_receipt(con, 0, jid)
    r = admin.post(f'/_hmc/api/receipts/{rid}/wrong')
    assert r.status_code == 200, r.text
    assert con.execute('SELECT count(*) FROM rule_corrections WHERE receipt=?', (rid,)).fetchone()[0] == 1
    assert admin.post('/_hmc/api/receipts/x/wrong').status_code == 404
    con.execute('UPDATE users SET is_admin=0 WHERE handle=?', (ADMIN,))
    assert admin.post('/_hmc/api/jobs/' + jid + '/cancel').status_code == 404
    con.close()


def enrol(con, app):
    doc = {'classify': 'classify', 'resolve': 'resolve', 'ingest': {'url': 'ingest', 'accepts': ['text/*']}}
    con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                "VALUES (?,?,?,?,?,'enrolled','{}',0)", (app, app, f'http://{app}.invalid/', '/' + app, json.dumps(doc)))


def other_model(monkeypatch, pools, app):
    """`app` scores with another embedding model: it refuses the relayed basis."""
    call = routing._call
    def refusing(method, url, token, body=None, ctype=None, **kwargs):
        if url.split('//', 1)[1].split('.', 1)[0] == app and json.loads(body).get('basis'):
            return 409, {'error': 'basis model differs', 'code': 'basis_model_mismatch'}
        return call(method, url, token, body, ctype, **kwargs)
    monkeypatch.setattr(routing, '_call', refusing)


def test_a_stress_app_on_another_model_is_left_out(store, pools, monkeypatch):
    enrol(store, 'texts')
    other_model(monkeypatch, pools, 'texts')
    job, _ = measured(store)
    assert {e['name']: e for e in job['result']['estimates']}['stress']['n'] == 6


def test_no_stress_app_on_the_same_model_fails_clearly(store, pools, monkeypatch):
    other_model(monkeypatch, pools, 'stress')
    jid = routing.request_measure(store, ACTOR, 'art')
    assert jobs.run_one(issue)
    job = jobs.get(store, jid)
    assert job['state'] == 'failed' and 'same embedding model' in job['error']
