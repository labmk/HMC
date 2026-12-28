"""Synthetic domain, job and administrator tests; no host, forge or private archive."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import accounts, agent, attention, config, db, jobs, loadrun, routing, s5verify, settings, tasks
from test_agent import A, env  # noqa: F401
from test_loadrun import stub  # noqa: F401

ACTOR = 'operator'
PERSON = 'hmobile-test'
PW = 'synthetic amber river stone'


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA', tmp_path)
    monkeypatch.setattr(config, 'SECRETS_KEY', b'k'*32)
    db.init()
    con = db.connect()
    accounts.create_first_admin(con, ACTOR, 'Synthetic operator', PW)
    accounts.create(con, ACTOR, PERSON, 'Synthetic test', PW)
    for app in ('photos','art','docs'):
        contract = {'ingest': {'url':'ingest','accepts':['image/*','application/pdf']}, 'resolve':'resolve', 'search':'search'}
        con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) VALUES (?,?,?,?,?,'enrolled','{}',0)",
                    (app, app, 'http://'+app+'.invalid/', '/'+app, json.dumps(contract)))
        con.execute("INSERT INTO access(app,handle,level,at) VALUES (?,?,'user',0)", (app,PERSON))
    yield con
    con.close()


def check_payload():
    return {'person': PERSON, 'photos':'photos', 'art':'art', 'docs':'docs'}


def running(con, kind='loadrun'):
    payload, subject = ({'when':'now','minutes':1,'clients':1}, PERSON) if kind == 'loadrun' else (check_payload(), PERSON)
    jid = jobs.enqueue(con, kind, subject, ACTOR, payload)
    con.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,))
    return jobs.Context(con, jobs.get(con, jid), lambda person: 'synthetic-token')


def test_payload_schemas_reject_secrets_extra_fields_and_bounds(store):
    for kind,subject,payload in [
        ('loadrun', PERSON, {'when':'now','minutes':31,'clients':1}),
        ('loadrun', PERSON, {'when':'now','minutes':1,'clients':5}),
        ('loadrun', PERSON, {'when':'now','minutes':True,'clients':1}),
        ('loadrun', 'Not a handle', {'when':'now','minutes':1,'clients':1}),
        ('loadrun', PERSON, {'when':'now','minutes':1,'clients':1,'passphrase':PW}),
        ('loadrun', PERSON, {'when':'24:00','minutes':1,'clients':1}),
        ('check', PERSON, check_payload() | {'token':'secret'}),
        ('publish', 'android', {'release':1,'asset':1,'sha256':'f'*64,'token':'secret'}),
    ]:
        with pytest.raises(ValueError):
            jobs.enqueue(store,kind,subject,ACTOR,payload)
    jobs.secret_save(store, ACTOR, PERSON, PW)
    assert jobs.secret_get(store, PERSON) == PW
    text = '\n'.join(store.iterdump())
    assert PW not in text and 'synthetic-token' not in text
    with pytest.raises(ValueError):
        jobs.secret_save(store, ACTOR, PERSON, 'not their passphrase')


def test_worker_checks_are_thread_safe_and_account_revoke_cancels(store):
    ctx = running(store)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: ctx.check(), range(4))) == [None]*4
    store.execute('UPDATE users SET is_admin=1 WHERE handle=?', (PERSON,))
    with pytest.raises(jobs.Cancelled):
        ctx.check()
    jobs.sweep_interrupted(store)
    assert jobs.get(store,ctx.job['id'])['state'] == 'failed'


def test_load_requests_auth_refresh_and_refuse_off_origin(store, stub, monkeypatch):
    ctx = running(store)
    monkeypatch.setattr(config, 'ORIGIN', stub)
    rec = loadrun.Recorder(0)
    client = loadrun.ServiceClient(ctx, 'pw', rec)
    client.login()
    client.expires = 0  # Exercise refresh without depending on elapsed wall time.
    profiles = loadrun.discover(client, stub, None, {})
    assert {p.app for p in profiles} == {'hmfoto','hmtrip','hmbi'}
    assert rec.auths and all(a['ok'] for a in rec.auths)
    for url in ['https://outside.invalid/hmfoto/', stub+'/ungranted/', stub+'/hmfoto/../private/', '//outside.invalid/x']:
        with pytest.raises(jobs.Failure):
            client.get(url)


def test_health_judging_includes_restarts_oom_memory_and_unknown():
    before = {'photos': {'unit':'active','containers':[{'name':'app','restarts':0,'oom':False,'memory':100000000}]}}
    after = {'photos': {'unit':'active','containers':[{'name':'app','restarts':1,'oom':True,'memory':300000000}]}}
    checks = loadrun.health_checks(before,after)
    assert sum(c['result']=='fail' for c in checks) == 3
    assert all(c['result']=='n/a' for c in loadrun.health_checks({'a':{'unavailable':True}}, {'a':{'unavailable':True}}))


def test_check_results_show_stages_cleanup_and_fold_older_jobs(store):
    for name in ('Earlier stage','Latest stage'):
        jid = jobs.enqueue(store,'check',PERSON,ACTOR,check_payload())
        result = {'checks':[{'stage':name,'pass':name=='Latest stage'}],
                  'cleanup':[{'receipt':1,'state':'removed','status':404}]}
        store.execute("UPDATE jobs SET state='succeeded',result=? WHERE id=?",(json.dumps(result),jid))
    page = tasks.render(store,accounts.active(store,ACTOR),'check')
    latest,older = page.split('<details class="foldsec"><summary>Older jobs</summary>',1)
    assert 'Latest stage: <strong>Pass</strong>' in latest
    assert 'Earlier stage' not in latest
    assert 'Earlier stage: <strong>Fail</strong>' in older
    assert 'Receipt 1: removed' in latest
    assert '<pre' not in page


@pytest.mark.parametrize('failure',['login','discovery','cancel'])
def test_load_failure_and_cancel_do_not_kill_the_shared_worker(store,monkeypatch,failure):
    jobs.secret_save(store,ACTOR,PERSON,PW)
    def login(client):
        if failure=='cancel':
            raise jobs.Cancelled('Cancelled.')
        if failure=='login':
            raise OSError('synthetic authentication failure')
        client._take({'access_token':'synthetic-access','refresh_token':'synthetic-refresh'})
    monkeypatch.setattr(loadrun.ServiceClient,'login',login)
    monkeypatch.setattr(loadrun.ServiceClient,'ensure',lambda self:None)
    monkeypatch.setattr(loadrun.ServiceClient,'get',lambda self,url:(401,0,b'{}'))
    jid = tasks.start(store,ACTOR,'loadrun',{'minutes':1,'clients':2})
    assert jobs.run_one(lambda _:None)
    job = jobs.get(store,jid)
    assert job['state']==('cancelled' if failure=='cancel' else 'failed'),job
    assert not jobs.run_one(lambda _:None)
    assert 'synthetic-access' not in json.dumps(job)


def test_load_run_takes_its_person_and_waits_for_its_hour(store):
    other='zed'
    accounts.create(store,ACTOR,other,'Synthetic other',PW)
    with pytest.raises(jobs.Failure,match='not an administrator'):
        tasks.start(store,ACTOR,'loadrun',{'person':ACTOR,'passphrase':PW,'minutes':1,'clients':1})
    plan={'when':'00:00','person':other,'passphrase':PW,'minutes':1,'clients':1}
    jid=tasks.start(store,ACTOR,'loadrun',plan)
    job=jobs.get(store,jid)
    assert job['subject']==other and PW not in json.dumps(job) and job['progress']['phase'].startswith('Planned at ')
    with pytest.raises(ValueError,match='already queued'):      # and the waiting run keeps its passphrase
        tasks.start(store,ACTOR,'loadrun',plan | {'person':PERSON})
    assert jobs.secret_person(store)==other
    due=job['not_before']
    assert jobs._pick(store,'main',due-1) is None
    check=jobs.enqueue(store,'check',PERSON,ACTOR,check_payload())
    assert jobs._pick(store,'main',due-1)['id']==check          # a planned run holds up nothing
    store.execute('DELETE FROM jobs WHERE id=?',(check,))
    assert jobs._pick(store,'main',due)['id']==jid
    assert jobs._pick(store,'main',due+jobs.LATE+1) is None
    assert jobs.get(store,jid)['state']=='failed'
    again=jobs.get(store,tasks.retry(store,ACTOR,jid))
    assert (again['subject'],again['payload']['when'])==(other,'00:00')


def synthetic_routes(monkeypatch,store,cancel=False,copy=True,unknown=False):
    counter, live, deleted = [0], set(), []
    def call(method,url,token,body=None,ctype=None,**kw):
        assert token=='synthetic-token'
        if method=='POST':
            counter[0]+=1
            if unknown:
                return 0,None
            app=url.split('//')[1].split('.')[0]
            uri=f'hm://{app}/synthetic/{counter[0]}'
            live.add(uri)
            if cancel:
                jid=store.execute("SELECT id FROM jobs WHERE state='running'").fetchone()[0]
                jobs.cancel(store,ACTOR,jid)
            return 201,{'from':{'app':app,'uri':uri,'label':'synthetic item'}}
        from urllib.parse import parse_qs,urlsplit
        uri=parse_qs(urlsplit(url).query)['uri'][0]
        if method=='DELETE':
            deleted.append(uri);live.discard(uri)
            return 204,None
        return (200,{'from':{'uri':uri}}) if uri in live else (404,None)
    monkeypatch.setattr(routing,'_call',call)
    def automatic(con,issue,rid):
        row=con.execute('SELECT * FROM receipts WHERE id=?',(rid,)).fetchone()
        if row['app']=='photos' and copy:
            return routing.send(con,issue,PERSON,row['spool'],[{'app':'art'}],via='auto',parent=rid)
        return []
    monkeypatch.setattr(routing,'auto_route',automatic)
    def search(con,issue,person,tag):
        return [{'app':a,'rows':[{'from':{'uri':r[0]}} for r in con.execute('SELECT uri FROM receipts WHERE job_id IS NOT NULL AND app=?',(a,))]} for a in ('photos','art','docs')]
    monkeypatch.setattr(routing,'search',search)
    return deleted


@pytest.mark.parametrize('cancel,copy',[(False,True),(False,False),(True,True)])
def test_check_tracks_all_new_receipts_and_cleans_on_success_failure_cancel(store,monkeypatch,cancel,copy):
    deleted=synthetic_routes(monkeypatch,store,cancel,copy)
    jid=tasks.start(store,ACTOR,'check',check_payload())
    jobs.run_one(lambda _: 'synthetic-token')
    job=jobs.get(store,jid)
    assert job['state']==('cancelled' if cancel else 'succeeded' if copy else 'failed'),job
    assert deleted and not s5verify.cleanup_pending(store)
    assert all(r['state']=='removed' for r in job['result']['cleanup'])
    assert store.execute('SELECT count(*) FROM rulesets').fetchone()[0]==0  # service never forces Live


def test_interrupted_delivery_remains_visible_and_cleanup_can_retry(store,monkeypatch):
    synthetic_routes(monkeypatch,store,unknown=True)
    jid=tasks.start(store,ACTOR,'check',check_payload())
    jobs.run_one(lambda _: 'synthetic-token')
    assert jobs.get(store,jid)['state']=='failed'
    assert s5verify.cleanup_pending(store)
    with pytest.raises(ValueError,match='cleanup'):
        tasks.start(store,ACTOR,'check',check_payload())
    deleted=synthetic_routes(monkeypatch,store,copy=False)
    result=s5verify.cleanup_job(store,lambda _:'synthetic-token',jid,recover=True)
    assert deleted and result[0]['state']=='removed'
    assert not s5verify.cleanup_pending(store)


def test_button_pages_and_jobs_are_admin_only_and_secret_is_never_reflected(admin,monkeypatch):
    con=db.connect()
    accounts.create(con,'mikolas',PERSON,'Synthetic',PW)
    monkeypatch.setattr(config,'SECRETS_KEY',b'k'*32)
    form={'when':'at','at':'23:00','person':PERSON,'minutes':'1','clients':'1'}
    page=admin.get('/_hmc/admin/tasks/loadrun').text
    assert 'name="person"' in page and 'type="password"' in page
    refused=admin.post('/_hmc/admin/tasks/loadrun/start',data=form)
    assert refused.status_code==400 and 'Enter the passphrase' in refused.text
    refused=admin.post('/_hmc/admin/tasks/loadrun/start',data=form|{'passphrase':'not their passphrase'})
    assert refused.status_code==400 and 'do not match' in refused.text
    response=admin.post('/_hmc/admin/tasks/loadrun/start',data=form|{'passphrase':PW},follow_redirects=False)
    assert response.status_code==303
    page=admin.get('/_hmc/admin/tasks/loadrun').text
    assert PW not in page and 'Planned at ' in page and '23:00' in page
    planned=con.execute("SELECT id FROM jobs WHERE kind='loadrun'").fetchone()[0]
    assert admin.post('/_hmc/jobs/'+planned+'/cancel',follow_redirects=False).status_code==303
    page=admin.get('/_hmc/admin/tasks/loadrun').text
    assert PW not in page and 'Kept for '+PERSON in page
    assert admin.post('/_hmc/api/tasks/loadrun',json={'minutes':31,'clients':1}).status_code==400
    response=admin.post('/_hmc/api/tasks/loadrun',json={'minutes':1,'clients':1})
    assert response.status_code==202,response.text
    jid=response.json()['job']
    assert admin.post('/_hmc/jobs/'+jid+'/cancel',follow_redirects=False).headers['location'].endswith('/loadtests')
    assert PW not in admin.get('/_hmc/api/jobs/'+jid).text
    admin.cookies.clear()
    assert admin.post('/_hmc/api/login',json={'user':PERSON,'passphrase':PW}).status_code==200
    for kind in tasks.KINDS:
        assert admin.get('/_hmc/admin/tasks/'+kind).status_code==404
        assert admin.post('/_hmc/api/tasks/'+kind,json={}).status_code in (403,404)
    con.close()


def test_bootstrap_drift_unreachable_and_current_are_derived(store,monkeypatch):
    root=config.ROOT
    expected={'hmc_agent.py':hashlib.sha256((root/'agent/hmc_agent.py').read_bytes()).hexdigest(),
              'VERSION':hashlib.sha256((root/'VERSION').read_bytes()).hexdigest(),
              'hmc-agent.service':hashlib.sha256((root/'agent/hmc-agent.service').read_bytes()).hexdigest()}
    expected.update({'driver/'+p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (root/'agent/driver').glob('*.py')})
    monkeypatch.setattr(agent,'call',lambda *a,**kw:{'files':expected})
    attention.refresh_bootstrap()
    assert attention.BOOTSTRAP['state']=='current'
    expected['VERSION']='0'*64
    attention.refresh_bootstrap()
    assert attention.BOOTSTRAP['state']=='current'      # one check is a self-update's window
    attention.refresh_bootstrap()
    assert attention.BOOTSTRAP['state']=='drift'
    item=next(i for i in attention.items(store) if i['key']=='bootstrap:agent')
    assert item['reason']!=item['text']
    assert {f['label']:f['value'] for f in item['facts']}['Files']=='VERSION'
    monkeypatch.setattr(agent,'call',lambda *a,**kw:(_ for _ in ()).throw(agent.Unreachable('synthetic unavailable')))
    attention.refresh_bootstrap()
    assert attention.BOOTSTRAP['state']=='drift'
    attention.refresh_bootstrap()
    assert attention.BOOTSTRAP['state']=='unreachable'


def test_bootstrap_self_update_window_raises_nothing(store,monkeypatch):
    """2.20.0's update: the new HMC's first tick read the old agent, then its restart; the next
    tick found every file current. None of it may light the agent item."""
    root=config.ROOT
    good={'hmc_agent.py':hashlib.sha256((root/'agent/hmc_agent.py').read_bytes()).hexdigest(),
          'VERSION':hashlib.sha256((root/'VERSION').read_bytes()).hexdigest(),
          'hmc-agent.service':hashlib.sha256((root/'agent/hmc-agent.service').read_bytes()).hexdigest()}
    good.update({'driver/'+p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (root/'agent/driver').glob('*.py')})
    old={**good,'VERSION':'0'*64,'hmc_agent.py':'1'*64}
    def down(*a,**kw):
        raise agent.Unreachable('restarting')
    for answer in (lambda *a,**kw:{'files':old}, down, lambda *a,**kw:{'files':good}):
        monkeypatch.setattr(agent,'call',answer)
        attention.refresh_bootstrap()
        assert not any(i['key']=='bootstrap:agent' for i in attention.items(store))
    assert attention.BOOTSTRAP['state']=='current'


def test_task_page_and_buttons_as_json(admin,monkeypatch):
    """HMC#554: a task page's state and its after-Start buttons for a native app; the stored
    passphrase is never answered back, and a member gets 404."""
    con=db.connect()
    accounts.create(con,'mikolas',PERSON,'Synthetic',PW)
    monkeypatch.setattr(config,'SECRETS_KEY',b'k'*32)
    got=admin.get('/_hmc/api/tasks/loadrun').json()
    assert (got['kind'],got['secret_set'],got['jobs'])==('loadrun',False,[])
    response=admin.post('/_hmc/api/tasks/loadrun',json={'when':'23:00','person':PERSON,'passphrase':PW,'minutes':1,'clients':1})
    assert response.status_code==202 and PW not in response.text
    got=admin.get('/_hmc/api/tasks/loadrun')
    assert (got.json()['secret_set'],got.json()['person'])==(True,PERSON) and PW not in got.text
    assert PERSON in admin.get('/_hmc/api/tasks/check').json()['people']
    assert admin.post('/_hmc/api/tasks/check/retry',json={'job':'nope'}).json()=={'error':'No matching job.'}
    assert admin.post('/_hmc/api/tasks/check/apply',json={'job':'x'}).status_code==404
    assert admin.post('/_hmc/api/tasks/check/start',json={}).status_code==404
    assert admin.get('/_hmc/api/tasks/nope').status_code==404
    admin.cookies.clear()
    assert admin.post('/_hmc/api/login',json={'user':PERSON,'passphrase':PW}).status_code==200
    assert admin.get('/_hmc/api/tasks/check').status_code==404
    assert admin.post('/_hmc/api/tasks/check/retry',json={'job':'x'}).status_code==404
    con.close()


def test_a_planned_job_says_when_and_only_a_running_one_has_a_bar(admin, monkeypatch):
    """a bar on a planned job reads as running, so planning looked failed."""
    from app import attention, pages
    monkeypatch.setitem(pages._TZ, "until", 0)
    monkeypatch.setattr(attention, "_household_tz", lambda c: __import__("zoneinfo").ZoneInfo("Europe/Berlin"))
    job = {"id": "j1", "kind": "inflow", "state": "queued", "not_before": 4102444800,   # 2100-01-01 00:00 UTC
           "progress": {"phase": "x", "completed": 0, "total": None}, "error": None}
    html = pages._job_html(job)
    assert "Planned at 2100-01-01 01:00" in html and "<progress" not in html and "/cancel" in html
    html = pages._job_html({**job, "not_before": None})
    assert "Waiting for its turn" in html and "<progress" not in html
    html = pages._job_html({**job, "state": "running", "progress": {"phase": "Feeding", "completed": 2, "total": 5}})
    assert "Feeding 2 / 5" in html and 'value="2"' in html
    pages._TZ["until"] = 0


def test_the_schedules_know_their_next_time():
    import datetime
    from app import modelreview, space
    at = lambda s: datetime.datetime.fromisoformat(s).timestamp()
    now = at("2026-12-23 14:00")                                                       # a Wednesday
    assert space.next_at("daily", now) == at("2026-12-24 03:00") and space.next_at("weekly", now) == at("2026-12-27 03:00")
    assert space.next_at("off", now) is None and modelreview.next_at("off", "weekly", now) is None
    assert modelreview.next_at("on", "weekly", now) == at("2026-12-28 04:00")
    assert modelreview.next_at("on", "monthly", now) == at("2027-01-01 04:00")
    assert modelreview.next_at("on", "quarterly", now) == at("2027-01-01 04:00")
