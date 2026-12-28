"""Conservative host-file adoption; all files and the agent driver are synthetic."""
import copy
import json
from pathlib import Path

import pytest
import yaml

from test_agent import A, env  # noqa: F401
from app import agent, db


def seed(cfg):
    directory=Path(cfg['traefik_dir'])
    documents={
        'net.yml':{'http':{'middlewares':{
            'intranet':{'ipAllowList':{'sourceRange':['192.168.0.0/16','fd7a::/48']}},
            'auth':{'basicAuth':{'users':['synthetic:hash']}}}}},
        'routes.yml':{'http':{'routers':{
            'forge':{'rule':'Host(`forge.example.org`)','middlewares':['intranet@file','auth@file'],
                     'service':'forge','tls':{'certResolver':'dns'}},
            'public':{'rule':'Host(`public.example.org`)','service':'public','middlewares':['auth@file']}},
            'services':{'forge':{'loadBalancer':{'servers':[{'url':'http://127.0.0.1:3000'}]}}}}}}
    for name,document in documents.items():
        (directory/name).write_text(yaml.safe_dump(document,sort_keys=False))
    return directory,documents


def test_preview_apply_preserves_auth_cidrs_services_and_public_routes(env):
    cfg,drv,call,_=env
    directory,docs=seed(cfg)
    before={p.name:p.read_bytes() for p in directory.iterdir()}
    preview=call('web_access.adopt')['out']
    assert preview['state']=='preview' and len(preview['edits'])==1
    assert before=={p.name:p.read_bytes() for p in directory.iterdir()}
    # safe_dump uses a supported indentation for scalar sequences; no unknown policy syntax.
    result=call('web_access.adopt',apply=True,revision=preview['revision'])
    assert result['ok'],result
    expected=copy.deepcopy(docs['routes.yml'])
    expected['http']['routers']['forge']['middlewares']=['hmc-access-forge','auth@file']
    assert yaml.safe_load((directory/'routes.yml').read_text())==expected
    policy=yaml.safe_load((directory/'hmc-access-forge.yml').read_text())
    assert policy['http']['middlewares']['hmc-access-forge']['ipAllowList']['sourceRange']==['192.168.0.0/16','fd7a::/48']
    assert (directory/'net.yml').read_bytes()==before['net.yml']
    assert (A.state_dir(cfg,'hmc')/'web-access-adoption/previous.json').is_file()
    assert not call('web_access.adopt',apply=True,revision=preview['revision'])['ok']


def test_adoption_health_failure_restores_every_file_and_removes_new_policy(env):
    cfg,drv,call,_=env
    directory,_=seed(cfg)
    before={p.name:p.read_bytes() for p in directory.iterdir()}
    preview=call('web_access.adopt')
    assert preview['ok'],preview
    drv.fail.add('web_access_health')
    result=call('web_access.adopt',apply=True,revision=preview['out']['revision'])
    assert not result['ok'] and 'restored' in result['error']
    assert before=={p.name:p.read_bytes() for p in directory.iterdir()}


@pytest.mark.parametrize('change',['ambiguous','alias','duplicate','symlink','ipstrategy','extra-path','filename'])
def test_adoption_refuses_ambiguity_and_arbitrary_paths_before_writes(env,change):
    cfg,drv,call,root=env
    directory,docs=seed(cfg)
    if change=='ambiguous':
        docs['routes.yml']['http']['routers']['forge']['rule']='Host(`a.example`) || Host(`b.example`)'
        (directory/'routes.yml').write_text(yaml.safe_dump(docs['routes.yml'],sort_keys=False))
    elif change=='alias': (directory/'routes.yml').write_text('http: &anchor\n  routers: *anchor\n')
    elif change=='duplicate': (directory/'routes.yml').write_text('http: {}\nhttp: {}\n')
    elif change=='filename': (directory/'routes.yml').rename(directory/'routes with spaces.yml')
    elif change=='symlink':
        (directory/'routes.yml').rename(root/'outside')
        (directory/'routes.yml').symlink_to(root/'outside')
    elif change=='ipstrategy':
        docs['net.yml']['http']['middlewares']['intranet']['ipAllowList']['ipStrategy']={'depth':1}
        (directory/'net.yml').write_text(yaml.safe_dump(docs['net.yml'],sort_keys=False))
    before={p.name:p.read_bytes() for p in directory.iterdir()}
    result=call('web_access.adopt',**({'path':'/tmp/elsewhere'} if change=='extra-path' else {}))
    assert not result['ok'],result
    assert before=={p.name:p.read_bytes() for p in directory.iterdir()}


def test_pending_transaction_restores_after_agent_restart(env):
    cfg,drv,call,_=env
    directory,_=seed(cfg)
    from driver import webaccess
    revision,edits,original,changed=webaccess.plan(directory)
    transaction={name:{'old':original.get(name),'new':text,'mode':0o644} for name,text in changed.items()}
    for name,text in changed.items():
        (directory/name).write_text(text)
    pending=A.state_dir(cfg,'hmc')/'web-access-adoption/pending.json'
    A._write(pending,json.dumps(transaction),0o600)
    result=call('web_access.adopt')
    assert result['ok'] and result['out']['recovered'],result
    assert original=={p.name:p.read_text() for p in directory.iterdir()}
    assert not pending.exists()


def test_adoption_web_api_and_no_js_controls_share_revision_checks(admin,env,monkeypatch):
    cfg,drv,call,_=env
    seed(cfg)
    monkeypatch.setattr(agent,'transport',lambda req,timeout:call(req['verb'],**{k:v for k,v in req.items() if k!='verb'}))
    page=admin.get('/_hmc/system/web-access/adoption')
    assert page.status_code==200 and 'name="revision"' in page.text and '>Apply<' in page.text
    response=admin.post('/_hmc/api/system/web-access/adopt',json={})
    assert response.status_code==200
    revision=response.json()['revision']
    assert admin.post('/_hmc/api/system/web-access/adopt',json={'path':'/tmp'}).status_code==400
    assert admin.post('/_hmc/system/web-access/adoption',data={'revision':'0'*64}).status_code==409
    assert admin.post('/_hmc/api/system/web-access/adopt',json={'revision':revision}).status_code==200
    admin.cookies.clear()
    assert admin.get('/_hmc/system/web-access/adoption',follow_redirects=False).status_code==303
    assert admin.post('/_hmc/api/system/web-access/adopt',json={}).status_code==401
